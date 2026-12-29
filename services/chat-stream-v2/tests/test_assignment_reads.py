"""A full sweep must not stand between a seat and a fresh assignment observation."""
import asyncio
import json
from types import SimpleNamespace

import pytest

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
    second = write_item(root, 'other', status='completed', epic=None)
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
async def test_command_finishes_during_full_scan(tmp_path, verb):
    r = await rig(tmp_path)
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
