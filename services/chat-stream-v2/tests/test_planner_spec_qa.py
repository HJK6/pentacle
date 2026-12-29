"""Planner SPEC-QA through real daemon admission; only provider/tmux is fake."""
import asyncio
import pytest
from sessions import VerbError
from test_qa_dispatch_counter import LEAD, SPEC, TOKEN, issue, report_msg, send_msg, state


def test_planner_spec_send_adjudicate_diagnose(monkeypatch):
    async def run():
        store, _, tmux, comms, ledger, server = await state()
        try:
            await store.update_session('localhost', 'lead', role='planner')
            for name in ('qa1', 'qa2', 'qa3'):
                await store.update_session('localhost', name, phase='spec')
            for name in ('qa1', 'qa2'):
                assert (await comms.send(send_msg(name)))['delivery'] == 'landed'
                await ledger.ingest(report_msg(name))
                result = await issue(server, 'adjudicate', report_id=f'reject-{name}',
                                     adjudicated_valid=True, reason='Spec acceptance defect')
                assert result['type'].endswith('.ok'), result
            before = len(tmux.pastes)
            with pytest.raises(VerbError) as exc:
                await comms.send(send_msg('qa3'))
            assert exc.value.code == 'qa_dispatch_reject_limit'
            assert len(tmux.pastes) == before
            params = dict(diagnosis_id='planner-pivot', diagnosis='Review exposed a missing assumption',
                          pivot='Correct the assumption before review')
            result = await issue(server, 'diagnose', **params)
            assert result['next_cycle'] == 2, result
            assert (await issue(server, 'diagnose', **params))['next_cycle'] == 2
            assert (await comms.send(send_msg('qa3', qa_cycle=2)))['delivery'] == 'landed'
            assert all(row['phase'] == 'spec' for row in (await issue(server, 'show'))['commissions'])
        finally:
            store.stop()
    asyncio.run(run())


def test_planner_spec_spawn(monkeypatch):
    from spawnctl import SpawnCtl
    from test_spec_binding_provenance import SpawnTmux
    class Catalog:
        def resolution_for(self, value):
            return 'resolved' if value == SPEC else 'zero_matches'
        def canonical_spec_identity(self, value):
            return value if value == SPEC else None
    async def run():
        store, sessions, _, _, _, server = await state()
        tmux = SpawnTmux()
        ctl = SpawnCtl(store, sessions, tmux=tmux, specs=Catalog())
        try:
            await store.update_session('localhost', 'lead', role='planner')
            result = await ctl.spawn({
                'objective': 'Review the assigned spec', 'command': 'provider',
                'session_name': 'planner-spec-review', 'request_id': 'planner-spec-spawn',
                'parent_stream_id': LEAD, 'from_stream_id': LEAD, 'stream_token': TOKEN,
                'role': 'qa', 'phase': 'spec', 'spec_id': SPEC,
                'qa_spec_id': SPEC, 'qa_surface': 'admission', 'qa_cycle': 1,
            }, 'localhost')
            assert result['type'].endswith('.ok'), result
            assert (await issue(server, 'show'))['commissions'][0]['phase'] == 'spec'
        finally:
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            for name in tuple(tmux.live):
                await tmux.kill_session(name)
            store.stop()
    asyncio.run(run())


def test_planner_explicit_account_keeps_spec_phase_admission(tmp_path, monkeypatch):
    from dataclasses import replace
    import launch
    from account_runtime import AccountRuntime
    from spawnctl import SpawnCtl
    from test_account_rotation import binding
    from test_spec_binding_provenance import SpawnTmux
    from test_provider_cli_pin import artifact_executor
    from provider_cli_fixtures import seed_pin
    from work_lane_link import link_specs
    from test_window_schedule_contract import spec_tree
    class Catalog:
        memory_root = spec_tree(tmp_path, SPEC)
        def read_spec_status(self, value):
            assert value == SPEC
            return 'in_progress'
        def resolution_for(self, value):
            return 'resolved' if value == SPEC else 'zero_matches'
        def canonical_spec_identity(self, value):
            return value if value == SPEC else None
    class ProviderTmux(SpawnTmux):
        async def new_session(self, name, command, cwd=None, env=None):
            self.nonce = (env or {}).get('PENTACLE_SPAWN_NONCE', '')
            await super().new_session(name, command, cwd=cwd, env=env)
        async def run(self, *_args, **_kwargs):
            return 0, f'PENTACLE_SPAWN_NONCE={self.nonce}\n'
        async def stage_text(self, *_args): pass
        async def pretrust_codex_cwd(self, path, **kwargs):
            assert kwargs.get('code_home') == str(tmp_path/'spare'), 'pretrust lost selected account home'
    async def run():
        store, sessions, _, comms, _, server = await state()
        tmux = ProviderTmux()
        ctl = SpawnCtl(store, sessions, tmux=tmux, specs=Catalog(),
            machine=launch.local_machine('localhost', cwd=str(tmp_path), codex_bin='/bin/echo'))
        runtime = AccountRuntime(store, sessions, policy={'enabled': True})
        runtime.attach(server, ctl, comms)
        try:
            await store.update_session('localhost', 'lead', role='planner')
            await link_specs(store, SPEC)
            for alias in ('primary', 'spare'):
                account = replace(binding(alias, host='localhost'), home=str(tmp_path/alias))
                await runtime.run(lambda a, account=account: a.register(account))
            await runtime.run(lambda a: a.set_default(host='localhost', provider='codex', alias='primary'))
            await seed_pin(runtime)
            await artifact_executor(runtime)
            owner = await store.fetch_session('localhost', 'lead')
            result = await ctl.spawn({
                'provider': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'account': 'spare',
                'objective': 'Review the assigned spec', 'visibility': 'hidden',
                'ready_marker': 'READY',
                'session_name': 'account-spec-review', 'request_id': 'account-spec-spawn',
                'parent_stream_id': LEAD, 'from_stream_id': LEAD, 'stream_token': TOKEN,
                'role': 'qa', 'phase': 'spec', 'spec_id': SPEC,
                'qa_spec_id': SPEC, 'qa_surface': 'admission', 'qa_cycle': 1,
                '_auth_context': {'token_verified': True, 'stream_id': LEAD,
                                  'session_generation': owner['session_generation']},
            }, 'localhost')
            assert result['type'] == 'spawn.ok', result
            row = await store.fetch_session('localhost', 'account-spec-review')
            assert row['account_binding']['alias'] == 'spare'
            assert (await issue(server, 'show'))['commissions'][0]['phase'] == 'spec'
            assert (await runtime.run(lambda a: a.defaults()))[0]['alias'] == 'primary'
        finally:
            for task in tuple(ctl._background_spawns): task.cancel()
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            for name in tuple(tmux.live): await tmux.kill_session(name)
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['closed', 'forged', 'self_review'])
def test_planner_admission_boundaries(monkeypatch, case):
    async def run():
        store, _, tmux, comms, _, server = await state()
        try:
            await store.update_session('localhost', 'lead', role='planner')
            await store.update_session('localhost', 'qa1', phase='spec')
            msg = send_msg('qa1')
            if case == 'closed':
                await store.update_session('localhost', 'lead', status='closed')
            elif case == 'forged':
                msg['from_stream_id'] = 'localhost:qa2'
            elif case == 'self_review':
                msg['stream_id'] = LEAD
            with pytest.raises(VerbError) as exc:
                await comms.send(msg)
            assert exc.value.code in ('qa_unauthorized', 'qa_spec_mismatch', 'invalid_session',
                                      'caller_stream_mismatch'), exc.value.code
            assert not tmux.pastes
            assert not (await issue(server, 'show'))['commissions']
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('original_phase', ['implementation', None])
def test_planner_cannot_upgrade_existing_commission(monkeypatch, original_phase):
    async def run():
        store, _, _, comms, ledger, server = await state()
        try:
            await store.update_session('localhost', 'qa1', phase=original_phase)
            await comms.send(send_msg('qa1'))  # Lead retains all phases.
            await ledger.ingest(report_msg('qa1'))
            await store.update_session('localhost', 'lead', role='planner')
            await store.update_session('localhost', 'qa1', phase='spec')
            result = await issue(server, 'adjudicate', report_id='reject-qa1',
                                 adjudicated_valid=True, reason='Attempt upgrade')
            assert result['error_code'] == 'qa_unauthorized', result
            assert (await comms.send(send_msg('qa1')))['delivery'] == 'landed'
            assert (await issue(server, 'show'))['commissions'][0]['phase'] == original_phase
        finally:
            store.stop()
    asyncio.run(run())


def test_legacy_commission_migration_is_idempotent_and_preserves_authority(tmp_path, monkeypatch):
    import sqlite3
    from server import Server
    from main import assemble_server
    from store import Store
    path = tmp_path / 'legacy.db'
    async def run():
        store, _, _, comms, ledger, _ = await state(path)
        await comms.send(send_msg('qa1'))
        await ledger.ingest(report_msg('qa1'))
        store.stop()
        with sqlite3.connect(path) as conn:
            if 'phase' in {row[1] for row in conn.execute('PRAGMA table_info(v2_qa_commissions)')}:
                conn.execute('ALTER TABLE v2_qa_commissions DROP COLUMN phase')
            before = conn.execute('SELECT * FROM v2_qa_commissions').fetchall()
        for _ in range(2):
            store = Store(str(path))
            store.set_spec_identity_resolver(lambda value: value if value == SPEC else None)
            store.start()
            try:
                server = assemble_server(store=store)
                commissions = (await issue(server, 'show'))['commissions']
                assert len(commissions) == 1 and commissions[0]['phase'] is None
                with sqlite3.connect(path) as conn:
                    cols = [r[1] for r in conn.execute('PRAGMA table_info(v2_qa_commissions)') if r[1] != 'phase']
                    assert conn.execute('SELECT '+','.join(cols)+' FROM v2_qa_commissions').fetchall() == before
                result = await issue(server, 'adjudicate', report_id='reject-qa1',
                                     adjudicated_valid=True, reason='Legacy lead review')
                assert result['type'].endswith('.ok'), result
                await store.update_session('localhost', 'lead', role='planner')
                result = await issue(server, 'adjudicate', report_id='reject-qa1',
                                     adjudicated_valid=False, reason='Legacy planner refuses')
                assert result['error_code'] == 'qa_unauthorized', result
                await store.update_session('localhost', 'lead', role='lead')
                await issue(server, 'adjudicate', report_id='reject-qa1',
                            adjudicated_valid=False, reason='Restore legacy lead review')
                with sqlite3.connect(path) as conn:
                    before = conn.execute('SELECT '+','.join(cols)+' FROM v2_qa_commissions').fetchall()
            finally:
                store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('change', ['assignment', 'phase'])
def test_admission_uses_current_scope_after_resolution(monkeypatch, change):
    async def run():
        store, _, _, comms, _, _ = await state()
        try:
            await store.update_session('localhost', 'lead', role='planner')
            await store.update_session('localhost', 'qa1', phase='spec')
            original = store._resolve_spec_inputs
            raced = False
            async def lookup(*args, **kwargs):
                nonlocal raced
                result = await original(*args, **kwargs)
                if not raced:
                    raced = True
                    if change == 'assignment':
                        await store.update_session('localhost', 'lead', assigned_spec_id='')
                    else:
                        await store.update_session('localhost', 'qa1', phase='implementation')
                return result
            monkeypatch.setattr(store, '_resolve_spec_inputs', lookup)
            assert (await comms.send(send_msg('qa1')))['delivery'] == 'landed'
            record = await store.submit(lambda conn: conn.execute(
                "SELECT spec_id,phase FROM v2_qa_commissions WHERE reviewer=?", ('localhost:qa1',)).fetchone())
            assert raced and record[0] == SPEC
            assert record[1] == ('implementation' if change == 'phase' else 'spec')
        finally:
            store.stop()
    asyncio.run(run())


def test_planner_cannot_diagnose_mixed_phases(monkeypatch):
    async def run():
        store, _, _, comms, ledger, server = await state()
        try:
            for name, phase in (('qa1', 'spec'), ('qa2', 'implementation')):
                await store.update_session('localhost', name, phase=phase)
                await comms.send(send_msg(name))
                await ledger.ingest(report_msg(name))
                result = await issue(server, 'adjudicate', report_id=f'reject-{name}',
                                     adjudicated_valid=True, reason='Substantive defect')
                assert result['type'].endswith('.ok'), result
            await store.update_session('localhost', 'lead', role='planner')
            params = dict(diagnosis_id='mixed-pivot', diagnosis='Different phases share counter',
                          pivot='Coordinator owns mixed-phase diagnosis')
            result = await issue(server, 'diagnose', **params)
            assert result['error_code'] == 'qa_unauthorized', result
            assert (await issue(server, 'show'))['cycle'] == 1
            await store.update_session('localhost', 'lead', role='lead')
            assert (await issue(server, 'diagnose', **params))['next_cycle'] == 2
        finally:
            store.stop()
    asyncio.run(run())


def test_shared_spec_planner_cannot_adjudicate_unowned_commission(monkeypatch):
    import hashlib
    async def run():
        store, sessions, _, comms, ledger, server = await state()
        try:
            await store.update_session('localhost', 'qa1', phase='SPEC')
            await comms.send(send_msg('qa1'))
            await ledger.ingest(report_msg('qa1'))
            await sessions.open('localhost', 'other-planner', role='planner', spec_id=SPEC,
                                token_hash=hashlib.sha256(b'other-token').hexdigest(),
                                token_hash_version='sha256:v1')
            result = await issue(server, 'adjudicate', report_id='reject-qa1',
                                 adjudicated_valid=True, reason='Unrelated planner',
                                 from_stream_id='localhost:other-planner', stream_token='other-token')
            assert result['error_code'] == 'qa_unauthorized', result
            assert (await issue(server, 'show'))['commissions'][0]['adjudicated_valid'] == 0
        finally:
            store.stop()
    asyncio.run(run())


# -- Final-phase adjudication reachability (daemon authority parity B5) -------

import hashlib as _hashlib

LANE_LEAD = 'localhost:lanelead'
LANE_TOKEN = 'qa-lane-lead-token'
DESK = 'localhost:desk'
DESK_TOKEN = 'qa-desk-token'


async def _commissioned_reject(store, sessions, comms, ledger, *, phase, coordinator_role='lead'):
    """One counted reject on a commission of `phase`, coordinated by LEAD."""
    await store.update_session('localhost', 'lead', role=coordinator_role)
    await store.update_session('localhost', 'qa1', phase=phase)
    assert (await comms.send(send_msg('qa1')))['delivery'] == 'landed'
    await ledger.ingest(report_msg('qa1'))
    for name, token, role, specs in ((LANE_LEAD, LANE_TOKEN, 'lead', [SPEC]), (DESK, DESK_TOKEN, 'nexus', [])):
        await sessions.open('localhost', name.split(':')[1], role=role, spec_ids=specs,
                            spec_id=specs[0] if specs else None,
                            token_hash=_hashlib.sha256(token.encode()).hexdigest(),
                            token_hash_version='sha256:v1')


async def _bind_lane_lead(store, stream_id=LANE_LEAD):
    from work_lane_link import FIXTURE_LANE_ID, link_specs_conn
    host, name = stream_id.split(':', 1)
    generation = (await store.fetch_session(host, name))['session_generation']

    def seed(conn):
        link_specs_conn(conn, SPEC)
        conn.execute("UPDATE v2_assistant_composite_lanes SET bound_stream_id=?,bound_generation=?,"
                     "bound_backend_kind='lead' WHERE lane_id=?", (stream_id, generation, FIXTURE_LANE_ID))
        conn.commit()
    await store.submit(seed)


def _bind_desk(store, stream_id=DESK):
    async def holder(candidate, generation):
        return candidate == stream_id
    store.lifecycle_authority_holder = holder


async def _adjudicate(server, *, as_stream, token, **fields):
    return await issue(server, 'adjudicate', from_stream_id=as_stream, stream_token=token,
                       report_id='reject-qa1', **fields)


def test_planner_still_limited_to_spec_phase(monkeypatch):
    async def run():
        store, sessions, _, comms, ledger, server = await state()
        try:
            await _commissioned_reject(store, sessions, comms, ledger, phase='final')
            await store.update_session('localhost', 'lead', role='planner', assigned_spec_id=SPEC)
            result = await _adjudicate(server, as_stream=LEAD, token=TOKEN,
                                       adjudicated_valid=True, reason='planner on final phase')
            assert result['type'].endswith('.error'), result
            assert result['error_code'] == 'qa_unauthorized'
        finally:
            store.stop()
    asyncio.run(run())


def test_desk_adjudicates_with_ruling_same_verdict_one_row(monkeypatch):
    async def run():
        store, sessions, _, comms, ledger, server = await state()
        try:
            await _commissioned_reject(store, sessions, comms, ledger, phase='final')
            first = await _adjudicate(server, as_stream=LEAD, token=TOKEN,
                                      adjudicated_valid=True, reason='coordinator ruling')
            assert first['type'].endswith('.ok'), first
            commission_before = (await issue(server, 'show'))['commissions']
            # Without a ruling id the desk carries no spec and is refused.
            _bind_desk(store)
            refused = await _adjudicate(server, as_stream=DESK, token=DESK_TOKEN,
                                        adjudicated_valid=True, reason='desk without ruling')
            assert refused['type'].endswith('.error') and refused['error_code'] == 'qa_spec_mismatch', refused
            ruled = await _adjudicate(server, as_stream=DESK, token=DESK_TOKEN, ruling_id='e4428cad-test',
                                      adjudicated_valid=True, reason='front-desk ruling e4428cad')
            assert ruled['type'].endswith('.ok'), ruled
            assert ruled['changed'] is False
            assert ruled['ruling_id'] == 'e4428cad-test'
            rows = await store.submit(lambda conn: [dict(r) for r in conn.execute(
                "SELECT * FROM v2_qa_adjudications WHERE ruling_id=?", ('e4428cad-test',))])
            assert len(rows) == 1 and rows[0]['report_id'] == 'reject-qa1' and rows[0]['actor'] == DESK
            assert (await issue(server, 'show'))['commissions'] == commission_before
            # A ruling from a seat that is not the bound desk is refused.
            store.lifecycle_authority_holder = _never
            stranger = await _adjudicate(server, as_stream=DESK, token=DESK_TOKEN, ruling_id='e4428cad-other',
                                         adjudicated_valid=False, reason='not the desk')
            assert stranger['type'].endswith('.error') and stranger['error_code'] == 'qa_unauthorized', stranger
        finally:
            store.stop()
    asyncio.run(run())


async def _never(*_):
    return False


def test_desk_ruling_replay_inserts_nothing_and_show_projects_ruling_id(monkeypatch):
    async def run():
        store, sessions, _, comms, ledger, server = await state()
        try:
            await _commissioned_reject(store, sessions, comms, ledger, phase='final')
            _bind_desk(store)
            params = dict(ruling_id='e4428cad-replay', adjudicated_valid=True, reason='front-desk ruling')
            first = await _adjudicate(server, as_stream=DESK, token=DESK_TOKEN, **params)
            assert first['type'].endswith('.ok'), first
            count = lambda: store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_qa_adjudications").fetchone()[0])
            before = await count()
            replay = await _adjudicate(server, as_stream=DESK, token=DESK_TOKEN, **params)
            assert replay['type'].endswith('.ok'), replay
            assert replay['replayed'] is True and replay['ruling_id'] == 'e4428cad-replay'
            assert await count() == before
            # The operator may rule too, on the same path.
            operator = await server._on_qa_issue({
                'type': 'coordination.spec_issue.adjudicate', 'spec_id': SPEC, 'surface': 'admission',
                'cycle': 1, 'report_id': 'reject-qa1', 'ruling_id': 'operator-ruling',
                'adjudicated_valid': True, 'reason': 'operator ruling',
                '_auth_context': {'operator_authenticated': True, 'operator_principal': 'operator:TEST'}})
            assert operator['ruling_id'] == 'operator-ruling', operator
            shown = await issue(server, 'show')
            rulings = [row['ruling_id'] for row in shown['adjudications']]
            assert rulings.count('e4428cad-replay') == 1 and 'operator-ruling' in rulings, shown
        finally:
            store.stop()
    asyncio.run(run())


PRINCIPALS = ('lane_lead', 'planner', 'desk_ruling')


@pytest.mark.parametrize('phase', ['spec', 'qa', 'final', None])
def test_every_commission_phase_has_a_reachable_adjudicator(monkeypatch, phase):
    """Each commission phase class store_qa distinguishes (SPEC vs every other
    phase, including unset) has at least one open principal that passes the full
    adjudicate authority check when the coordinator is out of reach."""
    async def attempt(principal):
        store, sessions, _, comms, ledger, server = await state()
        try:
            await _commissioned_reject(store, sessions, comms, ledger, phase=phase or '')
            if principal == 'lane_lead':
                await _bind_lane_lead(store)
                actor, token, extra = LANE_LEAD, LANE_TOKEN, {}
            elif principal == 'planner':
                await sessions.open('localhost', 'planner', role='planner', spec_id=SPEC, spec_ids=[SPEC],
                                    assigned_spec_id=SPEC, token_hash=_hashlib.sha256(b'planner').hexdigest(),
                                    token_hash_version='sha256:v1')
                await store.update_session('localhost', 'lead', parent_stream_id='localhost:planner')
                actor, token, extra = 'localhost:planner', 'planner', {}
            else:
                _bind_desk(store)
                actor, token, extra = DESK, DESK_TOKEN, {'ruling_id': f'reach-{phase}'}
            result = await _adjudicate(server, as_stream=actor, token=token, adjudicated_valid=True,
                                       reason='reachability', **extra)
            return result['type'].endswith('.ok')
        finally:
            store.stop()

    async def run():
        reachable = [p for p in PRINCIPALS if await attempt(p)]
        assert reachable, f'no reachable adjudicator for phase {phase!r}'
        if phase == 'spec':
            assert 'planner' in reachable
        assert {'lane_lead', 'desk_ruling'} <= set(reachable), reachable
    asyncio.run(run())


@pytest.mark.parametrize('valid', [True, False])
def test_planner_settles_own_review_without_reviewer_phase(valid):
    async def run():
        store, _, _, comms, ledger, server = await state()
        try:
            await store.update_session('localhost', 'lead', role='planner')
            assert (await comms.send(send_msg('qa1')))['delivery'] == 'landed'
            await ledger.ingest(report_msg('qa1'))
            result = await issue(server, 'adjudicate', report_id='reject-qa1',
                                 adjudicated_valid=valid, reason='Checked the plan')
            assert result['type'].endswith('.ok'), result
            commission, = (await issue(server, 'show'))['commissions']
            assert commission['phase'] == 'spec'
            assert bool(commission['adjudicated_valid']) is valid
            assert not (await store.fetch_session('localhost', 'qa1'))['phase']
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('caller_phase,reviewer_phase,assignment', [
    ('implementation', None, SPEC), (None, 'qa', SPEC), (None, None, ''),
])
def test_planner_cannot_reclassify_other_reviews(caller_phase, reviewer_phase, assignment):
    async def run():
        store, _, _, comms, ledger, server = await state()
        try:
            await store.update_session('localhost', 'lead', role='planner', phase=caller_phase,
                                       assigned_spec_id=assignment)
            await store.update_session('localhost', 'qa1', phase=reviewer_phase)
            await comms.send(send_msg('qa1'))
            await ledger.ingest(report_msg('qa1'))
            await store.update_session('localhost', 'lead', phase='spec', assigned_spec_id=SPEC)
            result = await issue(server, 'adjudicate', report_id='reject-qa1',
                                 adjudicated_valid=True, reason='Outside plan scope')
            assert result['error_code'] == 'qa_unauthorized'
        finally:
            store.stop()
    asyncio.run(run())
