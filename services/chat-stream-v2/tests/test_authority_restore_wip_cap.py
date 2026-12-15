"""Authority restore is continuity, not a new lead commission.

Episode 11 on Thoth: the advisor seat (role lead, assigned an item outside
in_progress) died while the repo was at its WIP cap. Each restore attempt was
refused wip_cap_exceeded, because check_lead_spawn counts the candidate item as
if it were starting. The daemon's own restore payload now carries a mark that
skips that check; only a service-authenticated restore can carry it.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from _shared.specs_service import SpecsSubsystem
from assistant_restore import SERVICE_ACTOR
from sessions import VerbError
from store import Store
from test_assistant_lane_rulings import ADVISOR, ROOT, _rulings_rig, _set_seat
from test_spawn_wip_cap import HOST, ROWS, CountingTmux, cleanup, materialize, message, setup

OVER_CAP = next(row for row in ROWS if row['id'] == 'over_cap')
IN_PROGRESS = 'spec_' + OVER_CAP['in_progress'][0]


@pytest.fixture
def capped_root(tmp_path, monkeypatch):
    """Repo alpha at cap 8 with the candidate item in ready_for_dev (E_R would be 9)."""
    root = tmp_path / 'memory'
    spec_id = materialize(root, OVER_CAP)
    monkeypatch.setenv('PENTACLE_MEMORY_ROOT', str(root))
    return root, spec_id


async def _restore(store, tmp_path, monkeypatch, root, *, advisor_spec, root_specs=None):
    """Drive a real AuthorityRestore through a real SpawnCtl until the attempt settles."""
    from assistant_authority_restore import AuthorityRestore
    from spawnctl import SpawnCtl
    from test_spawn_error_no_phantom_row import BootReadyTmux
    from test_work_owed import observe
    primary, advisor, server, _ = await _rulings_rig(store)
    server.local_host = 'fixture-advisor'
    tmux = BootReadyTmux()
    server.sessions.tmux = tmux
    server.sessions.local_host = 'fixture-advisor'
    specs = SpecsSubsystem(memory_root=root, session_summaries=lambda: [], changed_callback=lambda _: None)
    ctl = SpawnCtl(store, server.sessions, tmux=tmux, specs=specs)
    for path in sorted((root / 'work' / 'ready_for_dev').glob('*/spec.md')):
        identity = 'spec_' + path.parent.name
        await observe(store, 'ready_for_dev', 'literal-fixture-' + identity, 100, identity=identity)

    async def launch(msg, host, name):
        return 'run', {}, {'provider': 'codex'}

    async def delivery(*args, **kwargs):
        return True
    ctl._resolve_launch = launch
    monkeypatch.setattr(SpawnCtl, '_confirm_brief_delivery', delivery)
    server.spawnctl = ctl
    # The bound advisor is a lead on its item; the shape copies role and spec_id at bind.
    await _set_seat(store, 'astra', role='lead', spec_id=advisor_spec,
                    spec_ids=json.dumps([advisor_spec] if advisor_spec else []),
                    assigned_spec_id=advisor_spec)
    if root_specs:
        def portfolio(conn):
            conn.execute("UPDATE sessions SET spec_id=?, spec_ids=?, spec_binding_provenance=? "
                         "WHERE host='fixture-root' AND session_name='primary'",
                         (root_specs[0], json.dumps(root_specs), json.dumps([
                             {'spec_id': s, 'provenance': 'spawn_explicit', 'granting_principal': 'operator',
                              'granted_at': '2026-12-15T00:00:00Z'} for s in root_specs])))
            conn.commit()
        await store.submit(portfolio)
    brief = tmp_path / 'advisor-brief'
    brief.write_text('advisor brief')
    await server.lane_rulings.configure(ADVISOR, actor_stream_id=ROOT,
                                        actor_generation=primary['session_generation'], brief_file=str(brief))
    shape = await AuthorityRestore(server, inhibit_path=None).shape()
    assert (shape['role'], shape['spec_id']) == ('lead', advisor_spec)
    clock = [1000.]
    restore = AuthorityRestore(server, inhibit_path=None, clock=lambda: clock[0])
    server.authority_restore = restore
    await restore.initialize()
    await _set_seat(store, 'astra', pane_status='pane_dead')
    dead = await store.fetch_session('fixture-advisor', 'astra')
    await restore.observe(ADVISOR, advisor['session_generation'], 'pane_dead', dead)
    clock[0] += 61
    await restore.observe(ADVISOR, advisor['session_generation'], 'pane_dead', dead)
    if restore.task:
        await restore.task
    await restore.run()
    episode = await restore.current(ADVISOR, advisor['session_generation'])
    status = await ctl.spawn_status({'target': episode['spawn_key'], 'host': 'fixture-advisor'}, 'fixture-advisor')
    return episode, status, ctl


def test_episode_11_restore_of_capped_lead_authority_is_admitted(tmp_path, monkeypatch, capped_root):
    root, spec_id = capped_root

    async def run():
        store = Store(':memory:'); store.start()
        try:
            episode, status, _ = await _restore(store, tmp_path, monkeypatch, root, advisor_spec=spec_id)
            assert episode['last_error'] != 'wip_cap_exceeded', episode['errors']
            assert json.loads(episode['errors']) == []
            assert status['outcomes'][0]['state'] == 'delivered'
            assert episode['state'] == 'restored'
            host, name = status['outcomes'][0]['stream_id'].split(':', 1)
            seat = await store.fetch_session(host, name)
            assert (seat['role'], seat['spec_id'], seat['assigned_spec_id']) == ('lead', spec_id, spec_id)
            # The restore starts no work: the item stays where it was.
            assert (root / 'work/ready_for_dev/alpha__candidate/spec.md').is_file()
        finally:
            store.stop()
    asyncio.run(run())


def test_unassigned_restore_does_not_inherit_parent_portfolio(tmp_path, monkeypatch, capped_root):
    root, _ = capped_root

    async def run():
        store = Store(':memory:'); store.start()
        try:
            episode, status, _ = await _restore(store, tmp_path, monkeypatch, root, advisor_spec=None,
                                                root_specs=[IN_PROGRESS])
            assert status['outcomes'][0]['state'] == 'delivered'
            host, name = status['outcomes'][0]['stream_id'].split(':', 1)
            seat = await store.fetch_session(host, name)
            assert seat['spec_id'] is None and json.loads(seat['spec_ids'] or '[]') == []
            assert not seat['assigned_spec_id']
            assert episode['state'] == 'restored'
        finally:
            store.stop()
    asyncio.run(run())


SERVICE = {'service_authenticated': True, 'service_actor': SERVICE_ACTOR}


@pytest.mark.parametrize('auth,marked', [
    ({}, False),                                                        # ordinary lead spawn
    ({}, True),                                                         # anonymous caller with the mark
    ({'token_verified': True, 'stream_id': 'fixture:caller', 'session_generation': 'g'}, True),
    ({'operator_authenticated': True}, True),
    (SERVICE, False),                                                   # service restore without the mark
    ({'service_authenticated': True, 'service_actor': 'fixture:producer'}, True),
    ({'service_authenticated': False, 'service_actor': SERVICE_ACTOR}, True),
], ids=['ordinary', 'anonymous-mark', 'seat-mark', 'operator-mark', 'service-unmarked',
        'other-service-mark', 'unauthenticated-actor-mark'])
def test_cap_still_refuses_every_other_lead_spawn(tmp_path, monkeypatch, capped_root, auth, marked):
    root, spec_id = capped_root

    async def go():
        store = Store(':memory:'); store.start()
        ctl, sessions, tmux = await setup(root, store, monkeypatch)
        msg = message(spec_id)
        if auth:
            msg['_auth_context'] = dict(auth)
        if marked:
            msg['_authority_restore'] = True
        try:
            with pytest.raises(VerbError) as exc:
                await ctl.spawn(msg, HOST)
            assert exc.value.code == 'wip_cap_exceeded'
            assert tmux.created == 0
            assert await store.list_sessions('open') == []
        finally:
            try:
                await cleanup(store, sessions, tmux)
            finally:
                store.stop()
    asyncio.run(go())


def test_wire_client_cannot_supply_the_mark_or_service_auth():
    """server._dispatch_inner drops every `_` field from a wire frame and derives
    `_auth_context` from the connection, so the mark only exists in-process."""
    from main import assemble_server
    from test_remote_rpc_admission import Peer

    async def run():
        daemon = assemble_server()
        calls = []

        async def handler(msg):
            calls.append(msg)
            return {'type': 'spawn.ok'}
        daemon.handlers['spawn'] = handler
        await daemon._dispatch(json.dumps({
            'type': 'spawn', 'request_id': 'forged', 'client': 'pentacle', 'role': 'lead',
            'spec_id': 'spec_alpha__candidate', '_authority_restore': True,
            '_auth_context': {'service_authenticated': True, 'service_actor': SERVICE_ACTOR},
        }), websocket=Peer('127.0.0.1'))
        assert len(calls) == 1
        assert '_authority_restore' not in calls[0]
        assert calls[0]['_auth_context'].get('service_authenticated') is False
        assert calls[0]['_auth_context'].get('service_actor') == ''
    asyncio.run(run())
