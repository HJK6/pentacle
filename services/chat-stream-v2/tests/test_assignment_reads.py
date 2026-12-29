"""A full sweep must not stand between a seat and a fresh assignment observation."""
import asyncio
import json
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from _shared.specs_service import spec_resolution_view
from sessions import VerbError
from spawnctl import SpawnCtl
from store_work_index import _state_conn
from test_lead_close_gate import HOST, environment, request
from test_work_lane_goals import scanner, write_item
from uiverbs import UIVerbs
from work_lanes_projection import WorkLanesInventory

ITEM = 'spec_demo__item_00'
NEXT = 'spec_demo__other'
pytestmark = pytest.mark.asyncio


async def rig(root, status='completed'):
    first = write_item(root, 'item_00', status=status, epic=None)
    second = write_item(root, 'other', status='in_progress', epic=None)
    store, sessions, server, tmux, row = await environment(spec_id=ITEM, spec_ids=[ITEM])
    specs = scanner(root)
    inv = WorkLanesInventory(store, sessions, server.broadcast, specs=specs, settle_s=0)
    sessions.refresh_work_for_close = inv.observe_for_close
    sessions.refresh_work_items = getattr(inv, 'observe_items', None)
    ctl = SimpleNamespace(store=store, specs=specs)
    ctl.work_checkpoint_warning = SpawnCtl.work_checkpoint_warning.__get__(ctl)
    verbs = UIVerbs(store, sessions, ctl, specs=specs)
    await inv.reconcile_index(force_sweep=True)
    return SimpleNamespace(**locals())


async def command(r, verb):
    name = r.row['session_name']
    if verb == 'close':
        return await r.server._on_close(request(r.row))
    if verb == 'role':
        return await r.sessions.set_role(HOST, name, 'worker', auth_context={'operator_authenticated': True})
    return await r.verbs.session_spec_update(dict(type='session.spec_update', action=verb, host=HOST,
        session_name=name, spec_id=NEXT if verb == 'assign' else ITEM,
        _auth_context=request(r.row)['_auth_context']))


@pytest.mark.parametrize('verb', ['unassign', 'role', 'close', 'assign', 'detach'])
@pytest.mark.parametrize('edited', [False, True])
async def test_command_finishes_during_full_scan(tmp_path, verb, edited):
    r = await rig(tmp_path)
    if edited:
        for folder in [r.first, r.second]:
            with (folder/'spec.md').open('a') as f:
                f.write('\nAn edit after the last accepted full pass.\n')
    try:
        async with r.inv._index_lock:
            await asyncio.wait_for(command(r, verb), 1)
        row = await r.store.fetch_session(HOST, r.row['session_name'])
        if verb == 'role':
            assert row['role'] == 'worker'
        elif verb == 'close':
            assert row['status'] == 'closed'
        elif verb == 'assign':
            assert row['assigned_spec_id'] == NEXT
        else:
            assert row['assigned_spec_id'] != ITEM
    finally:
        r.store.stop()


async def test_changed_last_owner_cannot_leave(tmp_path):
    r = await rig(tmp_path)
    try:
        target = tmp_path/'work'/'in_progress'/r.first.name
        target.parent.mkdir(exist_ok=True)
        r.first.rename(target)
        async with r.inv._index_lock:
            with pytest.raises(VerbError, match='.') as hit:
                await asyncio.wait_for(command(r, 'close'), 1)
        assert hit.value.code == 'work_last_owner'
        assert r.tmux.kills == 0
    finally:
        r.store.stop()


async def test_late_scan_cannot_undo_newer_observation(tmp_path):
    r = await rig(tmp_path)
    try:
        started, release = asyncio.Event(), asyncio.Event()
        reconcile = r.store.reconcile_work_observations
        async def held(*a, **kw):
            # Hold the full sweep only. Item reads now use the same writer.
            if kw.get("targeted") is None:
                started.set()
                await release.wait()
            return await reconcile(*a, **kw)
        r.store.reconcile_work_observations = held
        full = asyncio.create_task(r.inv.reconcile_index(force_scan=True))
        await asyncio.wait_for(started.wait(), 2)
        def read(conn):
            return {k: json.loads(v) for k, v in conn.execute(
                'SELECT spec_id,record_json FROM v2_work_item_observations')}, _state_conn(conn)
        rows, old = await r.store.submit(read)
        (r.first/'summary.md').write_text('**Status** — The changed item is ready for delivery.\n')
        try:
            assert await asyncio.wait_for(r.inv.observe_items({ITEM}), 1) == {ITEM}
            updated, state = await r.store.submit(read)
            assert updated[NEXT] == rows[NEXT]
            assert updated[ITEM]['source_hash'] != rows[ITEM]['source_hash']
            assert state['snapshot_at'] == old['snapshot_at']
        finally:
            release.set()
            await full
        final, _ = await r.store.submit(read)
        assert final[ITEM] == updated[ITEM]
        assert r.inv._index_dirty
    finally:
        r.store.stop()


@pytest.mark.parametrize('edit', ['summary', 'spec', 'duplicate', 'none'])
async def test_assignment_warns_from_the_current_pair(tmp_path, monkeypatch, edit):
    from _shared.work_checkpoint import work_checkpoint
    from _shared.specs_service import SpecsSubsystem
    r = await rig(tmp_path)
    original = r.ctl.work_checkpoint_warning
    walks = []
    capture = SpecsSubsystem._scan_folders_by_id
    def record(*args, **kw):
        walks.append(kw.get("identity_only"))
        return capture(*args, **kw)
    async def change(*args, **kw):
        if edit == 'duplicate':
            write_item(tmp_path, 'other', status='backlog', epic=None)
        elif edit != 'none':
            with (r.second / (edit + '.md')).open('a') as fh:
                fh.write('\nA later publication.\n')
        return await original(*args, **kw)
    monkeypatch.setattr(SpecsSubsystem, '_scan_folders_by_id', record)
    r.ctl.work_checkpoint_warning = change
    try:
        response = await command(r, 'assign')
        if edit in ('summary', 'none'):
            assert True not in walks
        assert response['work_checkpoint'] == work_checkpoint(NEXT, root=tmp_path)
    finally:
        r.store.stop()


@pytest.mark.parametrize('cause', ['boot', 'duplicate', 'missing', 'goal', 'conflict', 'unreadable',
                                   'moved', 'unknown', 'pending', 'restarted', 'expired', 'quiet',
                                   'config', 'no_good', 'backfill', 'pending_goal', 'alias'])
async def test_uncertainty_requires_a_full_read(tmp_path, cause):
    from test_work_lane_goals import write_goal
    r = await rig(tmp_path)
    try:
        visits = []
        async def fallback():
            visits.append(True)
        r.inv.observe_for_close = fallback
        if cause == 'boot':
            r.inv._item_memo = None
        elif cause == 'duplicate':
            write_item(tmp_path, 'item_00', status='backlog', epic=None)
        elif cause == 'missing':
            (r.first/'summary.md').unlink()
        elif cause == 'goal':
            write_goal(tmp_path, 'another')
        elif cause == 'conflict':
            (r.first/'spec.sync-conflict-20260101-111111-ABCDEFG.md').touch()
        elif cause == 'unreadable':
            (r.first/'spec.md').write_text('---\nid: [\n---\n')
        elif cause == 'moved':
            write_item(tmp_path, 'item_00', status='completed', epic='epic_other')
        elif cause == 'unknown':
            write_item(tmp_path, 'new', status='completed', epic=None)
        elif cause == 'pending':
            await r.store.mark_work_index_pending()
        elif cause == 'restarted':
            r.inv._epoch += 1
        elif cause == 'expired':
            r.inv._item_memo = r.inv._item_memo._replace(started=-601)
        elif cause == 'quiet':
            r.specs.debounce_s = 3600
        elif cause == 'config':
            (tmp_path/'work'/'statuses.json').write_text('{')
        elif cause == 'alias':
            (tmp_path/'work'/'completed'/'demo__alias').symlink_to(r.first)
        else:
            def corrupt(conn):
                with conn:
                    row = conn.execute('SELECT record_json FROM v2_work_item_observations WHERE spec_id=?',
                                       (ITEM,)).fetchone()
                    record = json.loads(row[0])
                    if cause == 'no_good':
                        record.pop('last_good')
                    elif cause == 'backfill':
                        record.pop('progress_at')
                    elif cause == 'pending_goal':
                        from store_work_index import save_index_conn
                        write_item(tmp_path, 'item_00', status='completed', epic='epic_fixture')
                        record['last_good']['_epic'] = 'epic_fixture'
                        state = _state_conn(conn)
                        state['goal_observations'] = {'epic_fixture': {
                            'quality': 'error', 'facts': {'lane_id': None}, 'pending': {'facts': {}}}}
                        save_index_conn(conn, state)
                    conn.execute('UPDATE v2_work_item_observations SET record_json=? WHERE spec_id=?',
                                 (json.dumps(record), ITEM))
            await r.store.submit(corrupt)
        ids = {'spec_demo__new'} if cause == 'unknown' else {ITEM}
        assert await r.inv.observe_items(ids) is True
        assert visits == [True]
    finally:
        r.store.stop()


@pytest.mark.parametrize('file_store', [False, True])
async def test_twin_stores_match_and_late_pass_emits_only_once(tmp_path, file_store):
    import time
    from store_work_index import effective_membership_ids_conn, observation_order, observed_at, timestamp
    from test_work_lanes import run, synthetic_epic, ASSISTANT
    from test_work_lane_goals import write_goal, derive_lane_id

    root = tmp_path/'board'
    epic = synthetic_epic('stream:x')
    lane = derive_lane_id(ASSISTANT, 'stream:x')
    write_goal(root, lane, name=epic.removeprefix('epic_'))
    path = write_item(root, 'item_00', status='blocked', epic=epic)
    write_item(root, 'other', status='backlog', epic=None)
    specs = scanner(root)
    t = time.time() + 2
    before = specs.scan_work_observations(now=t)
    moved = root/'work'/'in_progress'/path.name
    moved.parent.mkdir()
    path.rename(moved)
    with (moved/'spec.md').open('a') as f:
        f.write('\n- [x] New check.\n')
    (moved/'summary.md').write_text(f'---\nepic: {epic}\n---\n**Status** — Started delivery.\n')
    after = specs.scan_work_observations(now=t+2)
    results = []

    def capture(conn):
        snapshot = effective_membership_ids_conn(conn)
        rows = dict(conn.execute('SELECT spec_id,record_json FROM v2_work_item_observations'))
        links = [tuple(row) for row in conn.execute('SELECT * FROM v2_work_slice_links')]
        waiting = list(conn.execute('SELECT spec_id FROM v2_work_item_deferrals'))
        return rows, snapshot['membership'], snapshot['assigned'], links, waiting, snapshot['state']

    async def body(env):
        store = env.store
        await env.adopt(state='paused', lead=False, owner='operator', members=[ITEM])
        async def full(scan):
            return await store.reconcile_work_observations(scan, settle_s=0, sweep=True)
        await full(before)
        def defer(conn):
            with conn:
                conn.execute("INSERT INTO v2_work_item_deferrals(spec_id,until_at,deferred_by,reason) "
                             "VALUES (?, '2099-01-01', 'fixture', 'release')", (ITEM,))
        await store.submit(defer)
        initial = await store.submit(capture)
        if targeted:
            late = dict(before, scanned_at=t+1, _read_order=observation_order())
            change = dict(after, candidates={ITEM: after['candidates'][ITEM]})
            assert await store.observe_work_items(change, order=observation_order(), full_read=store._full_read,
                settle_s=0, current=lambda: True) == 'applied'
            partial = await store.submit(capture)
            assert partial[0][NEXT] == initial[0][NEXT]
            assert partial[5]['snapshot_at'] == initial[5]['snapshot_at']
            assert partial[5]['goal_observations'] == initial[5]['goal_observations']
            assert (await full(late))['skipped'] == [ITEM]
            assert observed_at((await store.submit(capture))[5], ITEM) == timestamp(t+2)
        else:
            await full(after)
        now = await store.submit(capture)
        assert not now[4] and now[2][ITEM] == lane
        await full(dict(after, scanned_at=t+3))
        final = await store.submit(capture)
        assert '_targeted' not in final[5]
        shown = await store.get_work_lane(lane)
        events = [e for e in shown['events'] if e['operation'] == 'item_change']
        assert len(events) == 1
        results.append((now[:5], final[:5], final[5]['goal_observations'], events))

    for targeted in (False, True):
        directory = tmp_path/str(targeted)
        directory.mkdir()
        db = str(directory/'memory.sqlite') if file_store else ':memory:'
        await asyncio.to_thread(run, body, db)
    assert results[0] == results[1]


@pytest.mark.parametrize('other', ['target', 'full'])
async def test_overlapping_reader_rechecks_newer_write(tmp_path, other):
    r = await rig(tmp_path)
    try:
        real = r.store.observe_work_items
        calls = []
        async def commit(scan, **kw):
            calls.append(scan)
            if len(calls) == 1:
                with (r.first/'spec.md').open('a') as f:
                    f.write('\nNewer change.\n')
                if other == 'full':
                    await r.inv.reconcile_index(force_scan=True)
                else:
                    await r.inv.observe_items({ITEM})
            return await real(scan, **kw)
        r.store.observe_work_items = commit
        assert await r.inv.observe_items({ITEM}) == {ITEM}
        assert len(calls) == (2 if other == 'full' else 3)
        assert calls[0]['candidates'][ITEM] != calls[-1]['candidates'][ITEM]
    finally:
        r.store.stop()


async def test_rollback_does_not_backdate_a_partial_read(tmp_path):
    r = await rig(tmp_path)
    try:
        from store_work_index import observation_order
        state = await r.store.submit(_state_conn)
        later = state['_last_scan_at'] + 10
        scan = r.specs.scan_work_observations(now=later)
        assert await r.store.observe_work_items(scan, order=observation_order(), full_read=r.store._full_read,
            settle_s=0, current=lambda: True) == 'applied'
        result = await r.store.reconcile_work_observations(dict(scan, scanned_at=later-1), settle_s=0, sweep=True)
        assert result.get('stale_scan')
    finally:
        r.store.stop()


@pytest.mark.parametrize('verb', ['unassign', 'role', 'close', 'detach', 'assign'])
async def test_grant_added_during_observation_is_checked(tmp_path, verb):
    from store_qa import SpecInputsUnavailable
    r = await rig(tmp_path)
    try:
        calls = []
        async def change(ids, **kwargs):
            calls.append(ids)
            available = await r.inv.observe_items(ids, **kwargs)
            if len(calls) == 1:
                await r.store.update_session(HOST, r.row['session_name'],
                    spec_ids=[ITEM, NEXT], assigned_spec_id=NEXT)
            return available
        r.sessions.refresh_work_items = change
        if verb in ('assign', 'detach'):
            # These commands retry once under the new source binding.
            await command(r, verb)
            assert len(calls) == 2 and NEXT in calls[1]
        else:
            with pytest.raises((VerbError, SpecInputsUnavailable)):
                await command(r, verb)
        if verb == 'close':
            assert NEXT in calls[-1] and len(calls) == 2
        updated = await r.store.fetch_session(HOST, r.row['session_name'])
        assert updated['status'] == 'open' and updated['role'] == 'lead'
        assert updated['assigned_spec_id'] == NEXT and r.tmux.kills == 0
    finally:
        r.store.stop()


async def test_targeted_read_cannot_authorize_a_changed_identity(tmp_path):
    r = await rig(tmp_path)
    try:
        async def edit(ids, **kw):
            with (r.second/'spec.md').open('a') as f:
                f.write('\nChanged while reading.\n')
            return await r.inv.observe_items(ids, **kw)
        r.sessions.refresh_work_items = edit
        with pytest.raises(VerbError) as moved:
            await command(r, 'assign')
        assert moved.value.code == 'spec_unavailable'
        assert (await r.store.fetch_session(HOST, r.row['session_name']))['assigned_spec_id'] == ITEM
    finally:
        r.store.stop()


async def test_initial_admission_can_reuse_only_identical_parses(tmp_path, monkeypatch):
    from _shared import specs_service
    r = await rig(tmp_path)
    try:
        with (r.second/'spec.md').open('a') as f:
            f.write('\nOne changed body.\n')
        reads = []
        parse = specs_service._parse_identity_bytes
        def track(path, content):
            reads.append(path.parent)
            return parse(path, content)
        monkeypatch.setattr(specs_service, '_parse_identity_bytes', track)
        await command(r, 'assign')
        assert r.second in reads and r.first not in reads
    finally:
        r.store.stop()


async def test_duplicate_created_during_admission_refuses_assignment(tmp_path):
    r = await rig(tmp_path)
    try:
        async def edit(ids, **kw):
            write_item(tmp_path, 'other', status='backlog', epic=None)
            return await r.inv.observe_items(ids, **kw)
        r.sessions.refresh_work_items = edit
        with pytest.raises(VerbError) as duplicate:
            await command(r, 'assign')
        assert duplicate.value.code in ('spec_unavailable', 'spec_unresolved')
        assert (await r.store.fetch_session(HOST, r.row['session_name']))['assigned_spec_id'] == ITEM
    finally:
        r.store.stop()


@pytest.mark.parametrize('stop', [True, False])
async def test_abandoned_refresh_does_not_commit(tmp_path, stop):
    r = await rig(tmp_path)
    try:
        started = asyncio.Event()
        release = asyncio.Event()
        commit = r.store.observe_work_items
        async def hold(*args, **kw):
            started.set()
            await release.wait()
            return await commit(*args, **kw)
        r.store.observe_work_items = hold
        task = asyncio.create_task(r.inv.observe_items({ITEM}))
        await asyncio.wait_for(started.wait(), 2)
        if stop:
            await r.inv.stop()
        else:
            task.cancel()
        release.set()
        with pytest.raises(RuntimeError if stop else asyncio.CancelledError):
            await task
        assert '_targeted' not in await r.store.submit(_state_conn)
    finally:
        r.store.stop()


async def test_targeted_failure_is_atomic(tmp_path):
    r = await rig(tmp_path)
    try:
        before = await r.store.submit(_state_conn)
        with (r.first/'spec.md').open('a') as f:
            f.write('\nNew facts.\n')
        def fail():
            raise RuntimeError('writer fault')
        r.store._work_index_fault = fail
        with pytest.raises(RuntimeError, match='writer fault'):
            await r.inv.observe_items({ITEM})
        assert before == await r.store.submit(_state_conn)
        r.store._work_index_fault = None
        assert await r.inv.observe_items({ITEM}) == {ITEM}
    finally:
        r.store.stop()


async def test_second_status_change_uses_previous_item_read_as_lower_bound(tmp_path):
    r = await rig(tmp_path)
    try:
        await r.inv.observe_items({ITEM})
        state = await r.store.submit(_state_conn)
        (r.first/'summary.md').write_text('**Status** — Delivered the change.\n')
        await r.inv.observe_items({ITEM})
        row = await r.store.submit(lambda c: c.execute(
            "SELECT record_json FROM v2_work_item_observations WHERE spec_id=?", (ITEM,)).fetchone())
        assert json.loads(row[0])['status_change']['after'] == state['_targeted'][ITEM][1]
    finally:
        r.store.stop()


async def test_close_history_is_not_global_success(tmp_path):
    from work_owed import observation_covers
    for coverage in (frozenset(), frozenset({ITEM})):
        with pytest.raises(VerbError) as exc:
            observation_covers(coverage, NEXT)
        assert exc.value.code == 'work_observation_changed'
    r = await rig(tmp_path, status="in_progress")
    try:
        # The old item remains in the generation's disposition history.
        await r.store.update_session(HOST, r.row['session_name'], assigned_spec_id=NEXT, spec_ids=[NEXT], spec_id=NEXT)
        seen = await r.sessions._close_attendance_ids(request(r.row)['stream_id'],
                                                     r.row['session_generation'], 'session_close')
        assert {ITEM, NEXT} <= seen
    finally:
        r.store.stop()


@pytest.mark.parametrize("extra", ["body", "identity", "other", "expiry", "duplicate"])
async def test_same_declared_target_edit_requires_a_complete_probe(tmp_path, monkeypatch, extra):
    r = await rig(tmp_path)
    try:
        await command(r, 'assign')
        seal = r.specs._admission_seal
        captures = []
        strict = r.specs._strict_capture
        def record(**kwargs):
            captures.append(True)
            return strict(**kwargs)
        monkeypatch.setattr(r.specs, '_strict_capture', record)
        with (r.second/'spec.md').open('a') as f:
            f.write('\nNew target body.\n')
        if extra == 'expiry':
            monkeypatch.setattr(r.specs, '_monotonic', lambda: seal.captured_at + 601)
        if extra == 'other':
            with (r.first/'spec.md').open('a') as f:
                f.write('\nAnother change.\n')
        if extra == 'identity':
            (r.second/'spec.md').write_text('---\nid: spec_demo__changed\n---\n')
        if extra == 'duplicate':
            write_item(tmp_path, 'other', status='backlog', epic=None)
        if extra in ('identity', 'duplicate'):
            with pytest.raises(VerbError):
                await command(r, 'assign')
        else:
            response = await command(r, 'assign')
            from _shared.work_checkpoint import work_checkpoint
            assert response['work_checkpoint'] == work_checkpoint(NEXT, root=tmp_path)
        assert bool(captures) == (extra != 'body')
        if extra == 'body':
            assert r.specs._admission_seal.captured_at == seal.captured_at
    finally:
        r.store.stop()


@pytest.mark.parametrize('verb', ['close', 'unassign'])
@pytest.mark.parametrize('future_item', [ITEM, NEXT])
async def test_stale_full_fallback_keeps_the_only_owner(tmp_path, monkeypatch, verb, future_item):
    import time
    from _shared import specs_service

    r = await rig(tmp_path)
    try:
        # Only the scanner clock jumps forward for one accepted item read.
        # The durable row still says completed when the clock returns.
        with monkeypatch.context() as clock:
            clock.setattr(specs_service, 'time', SimpleNamespace(time=lambda: time.time() + 10))
            assert await r.inv.observe_items({future_item}) == {future_item}
        r.first.rename(tmp_path/'work'/'in_progress'/r.first.name)
        if future_item == NEXT:
            r.inv._item_memo = None  # force fallback with an unrelated later timestamp

        outcomes = []
        apply = r.store.reconcile_work_observations
        async def record(scan, **kwargs):
            result = await apply(scan, **kwargs)
            if kwargs.get('targeted') is None:
                outcomes.append((scan['candidates'][ITEM][0]['facts']['status'], result['stale_scan']))
            return result
        r.store.reconcile_work_observations = record
        from unittest.mock import Mock
        refresh = Mock(wraps=r.inv.refresh)
        monkeypatch.setattr(r.inv, 'refresh', refresh)

        with pytest.raises(VerbError) as refused:
            await asyncio.wait_for(command(r, verb), 2)
        assert refused.value.code == 'work_observation_changed'
        assert outcomes == [('in_progress', True)] and r.inv._index_dirty
        refresh.assert_not_called()
        row = await r.store.fetch_session(HOST, r.row['session_name'])
        assert row['status'] == 'open' and row['assigned_spec_id'] == ITEM and not r.tmux.kills

        # Once time catches up the ordinary full path can prove the actual
        # last-owner refusal again, without sleeping or resetting the store.
        with monkeypatch.context() as clock:
            clock.setattr(specs_service, 'time', SimpleNamespace(time=lambda: time.time() + 20))
            r.inv._item_memo = None
            with pytest.raises(VerbError) as active:
                await asyncio.wait_for(command(r, verb), 2)
        assert active.value.code == 'work_last_owner'
        assert outcomes == [('in_progress', True), ('in_progress', False)]
        assert not r.inv._index_dirty and not r.tmux.kills
    finally:
        r.store.stop()


@asynccontextmanager
async def held_reader(r, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    strict = r.specs._strict_capture

    def hold(**kwargs):
        entered.set()
        assert release.wait(8)
        return strict(**kwargs)

    await spec_resolution_view(r.specs, admission=True)
    monkeypatch.setattr(r.specs, '_strict_capture', hold)
    reader = asyncio.create_task(spec_resolution_view(r.specs))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        yield r.specs._admission_seal
    finally:
        release.set()
        await reader


@pytest.mark.parametrize('verb', ['assign', 'detach'])
@pytest.mark.parametrize('edited', [False, True])
async def test_assignment_finishes_during_strict_capture(tmp_path, monkeypatch, verb, edited):
    r = await rig(tmp_path)
    try:
        async with held_reader(r, monkeypatch) as seal:
            if edited:
                folder = r.second if verb == 'assign' else r.first
                with (folder / 'spec.md').open('a') as f:
                    f.write('\nNew target body.\n')
            reply = await asyncio.wait_for(command(r, verb), 2)
            row = await r.store.fetch_session(HOST, r.row['session_name'])
            if verb == 'assign':
                assert row['assigned_spec_id'] == NEXT
                assert 'work_checkpoint' in reply
            else:
                assert ITEM not in row['spec_ids']
            assert r.specs._admission_seal is seal
    finally:
        r.store.stop()


@pytest.mark.parametrize('change', ['expiry', 'duplicate', 'identity', 'invalidate', 'config'])
async def test_uncertain_assignment_waits_for_strict_capture(tmp_path, monkeypatch, change):
    r = await rig(tmp_path)
    if change == 'expiry':
        # Use an exact start so adding 600 then subtracting the start cannot round down.
        monkeypatch.setattr(r.specs, '_monotonic', lambda: 100.0)
    queued = asyncio.Event()
    enqueue, probe = r.specs._request_capture, r.specs._probe_folders

    def record(**kwargs):
        if kwargs['admission']:
            queued.set()
        return enqueue(**kwargs)

    def alter(*args):
        probe(*args)
        if change == 'expiry':
            monkeypatch.setattr(r.specs, '_monotonic', lambda: seal.captured_at + 600)
        elif change == 'config':
            (tmp_path / 'work/statuses.json').write_text(json.dumps({'statuses': r.specs._statuses}))
        else:
            r.specs._discard_admission_seal(seal)

    try:
        async with held_reader(r, monkeypatch) as seal:
            monkeypatch.setattr(r.specs, '_request_capture', record)
            if change == 'duplicate':
                write_item(tmp_path, 'other', status='backlog', epic=None)
            elif change == 'identity':
                (r.second / 'spec.md').write_text('---\nid: spec_demo__changed\n---\n')
            else:
                monkeypatch.setattr(r.specs, '_probe_folders', alter)
            update = asyncio.create_task(command(r, 'assign'))
            await asyncio.wait_for(queued.wait(), 2)
            assert not update.done()
            monkeypatch.setattr(r.specs, '_probe_folders', probe)
        if change in ('duplicate', 'identity'):
            with pytest.raises(VerbError) as refused:
                await update
            assert refused.value.code == 'spec_unresolved'
            row = await r.store.fetch_session(HOST, r.row['session_name'])
            assert row['assigned_spec_id'] != NEXT
        else:
            await update
            assert r.specs._admission_seal is not seal
    finally:
        r.store.stop()


async def test_cancelled_assignment_probe_cannot_grant(tmp_path, monkeypatch):
    r = await rig(tmp_path)
    entered, release = threading.Event(), threading.Event()
    probe = r.specs._probe_folders

    def hold(*args):
        entered.set()
        assert release.wait(5)
        return probe(*args)

    try:
        async with held_reader(r, monkeypatch):
            monkeypatch.setattr(r.specs, '_probe_folders', hold)
            update = asyncio.create_task(command(r, 'assign'))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                update.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await update
            finally:
                release.set()
        row = await r.store.fetch_session(HOST, r.row['session_name'])
        assert row['assigned_spec_id'] != NEXT
    finally:
        r.store.stop()
