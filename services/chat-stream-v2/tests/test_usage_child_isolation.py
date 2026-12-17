"""Parent continuity and fairness under hostile child sources."""
import asyncio
import json
import os
import sqlite3
import threading
import pytest
import time
from pathlib import Path

from test_usage_ac10_journeys import SID, HOST, PANE, _journey, _now, _reply
from test_ingest_provider_root_binding import Harness
from ingest import _close_stream
from satellite import _DiscoveredPane
from store import Store
from usage_child_local import LocalChildUsage
from usage_child_remote import RemoteChildUsage


def append(path, name, agent=None):
    record = _reply(name, _now())
    if agent:
        record.update(isSidechain=True, agentId=agent)
    with path.open('a') as stream:
        stream.write(json.dumps(record) + '\n')


def has(db, name):
    with sqlite3.connect(db) as conn:
        return bool(conn.execute('SELECT 1 FROM v2_usage_records WHERE record_key=?', (name,)).fetchone())


def account(root, host):
    return {'provider': 'claude', 'host': host, 'alias': 'test', 'generation': 'test',
            'home': str(root.parent), 'transcript_root': str(root)}


@pytest.mark.parametrize('launch_path', [False, True], ids=['descriptor', 'launch-path'])
def test_child_commit_preserves_parent_across_restart(tmp_path, monkeypatch, launch_path):
    async def run():
        root = tmp_path.resolve() / 'account' / 'projects'; root.mkdir(parents=True)
        parent = root / f'{SID}.jsonl'; append(parent, 'parent-first')
        db = tmp_path / 'store.db'; store = Store(str(db)); store.start()
        h = Harness(store, monkeypatch, parent, provider='claude'); await h.open(account(root, 'h'))
        if launch_path:
            await store.update_session('h', 'v2-root', jsonl_path=str(parent), claude_session_id=SID)
            await h.sessions.refresh()
        ing = h.ingest(); feature = LocalChildUsage(store, h.sessions, ing, local_host='h')
        ing.hooks.on_child_usage_ready = feature.wake
        try:
            await ing.run_pass(); await feature.run_once()
            original = (await store.fetch_session('h', 'v2-root'))['observer_binding']
            folder = root / SID / 'subagents'; folder.mkdir(parents=True)
            await asyncio.sleep(.03); append(folder / 'agent-test.jsonl', 'child-first', 'test')
            await feature.run_once(); assert has(db, 'child-first')
            after = (await store.fetch_session('h', 'v2-root'))['observer_binding']
            for state in ing._streams.values(): _close_stream(state)
            feature.reader.close(); store.stop()
            store = Store(str(db)); store.start()
            from main import assemble_sessions
            h.store = store; h.sessions = assemble_sessions(store, local_host='h'); await h.sessions.refresh()
            ing = h.ingest()
            append(parent, 'parent-second')
            for _ in range(4): await ing.run_pass()
            assert has(db, 'parent-second')
            assert 'parent-second' in repr(await store.fetch_session_event_tail('h:v2-root', limit=500))
            assert after == original
        finally:
            feature.reader.close()
            for state in ing._streams.values(): _close_stream(state)
            store.stop()
    asyncio.run(run())


def test_fifo_rejected_without_opening_or_blocking(tmp_path):
    from usage_child_reader import ChildReader
    parent = tmp_path / f'{SID}.jsonl'; parent.touch()
    folder = tmp_path / SID / 'subagents'; folder.mkdir(parents=True)
    reader = ChildReader(); reader.poll(str(parent), SID, 'g', not_before=0)
    fifo = folder / 'agent-fifo.jsonl'; os.mkfifo(fifo)
    done = threading.Event(); result = []
    def poll():
        result.append(reader.poll(str(parent), SID, 'g', not_before=0)); done.set()
    thread = threading.Thread(target=poll, daemon=True); thread.start()
    timely = done.wait(.3)
    if not timely:
        fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK); done.wait(2); os.close(fd)
    thread.join(2); reader.close()
    assert timely, 'FIFO blocked child scanning'
    assert result[0]['gap']


def test_satellite_fairness_two_live_children(tmp_path, monkeypatch):
    async def body(j):
        remote = RemoteChildUsage(j.store, j.ws.ep.sessions); j.ws.ep.hooks.on_child_usage = remote.offer
        await j.stats()
        await j.ws.ep.sessions.open(HOST, 'v2-probe', provider='claude', pane_pid=PANE,
            session_generation='gen-a', created_at=_now(-2),
            observer_binding={'executable':'/usr/bin/claude','pane_pid':PANE,'pane_started_at':'x'},
            account_binding=account(tmp_path.resolve(), HOST))
        await j.stats()
        parent = tmp_path.resolve() / f'{SID}.jsonl'; append(parent, 'sat-parent')
        panes = {'v2-probe': _DiscoveredPane('v2-probe', 'claude', str(parent), pane_pid=int(PANE))}
        async def cycle():
            ack = await j.cycle(panes)
            if (ack.get('usage_child') or {}).get('pending'):
                await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
            await asyncio.sleep(.01)
        for _ in range(6): await cycle()
        folder = tmp_path / SID / 'subagents'; folder.mkdir(parents=True)
        for agent in ('alpha', 'beta'): (folder / f'agent-{agent}.jsonl').touch()
        first, second = [p.stem[6:] for p in folder.iterdir()]
        await asyncio.sleep(.03)
        for i in range(16):
            append(folder / f'agent-{first}.jsonl', f'first-{i}', first)
            append(folder / f'agent-{second}.jsonl', f'second-{i}', second)
            await cycle()
        assert has(j.db, 'first-0')
        assert has(j.db, 'second-0'), 'active first child starved sibling'
    _journey(tmp_path.resolve(), monkeypatch, body)


def test_stalled_child_reader_does_not_hold_satellite_parent(tmp_path, monkeypatch):
    import satellite as satellite_module
    monkeypatch.setattr(satellite_module, 'CHILD_SCAN_TIMEOUT_S', .01)
    monkeypatch.setenv('HOME', str(tmp_path))
    async def body(j):
        remote = RemoteChildUsage(j.store, j.ws.ep.sessions); j.ws.ep.hooks.on_child_usage = remote.offer
        await j.stats()
        await j.ws.ep.sessions.open(HOST, 'v2-probe', provider='claude', pane_pid=PANE,
            session_generation='gen-a', created_at=_now(-2),
            observer_binding={'executable':'/usr/bin/claude','pane_pid':PANE,'pane_started_at':'x'},
            account_binding=account(tmp_path.resolve(), HOST))
        await j.stats()
        parent = tmp_path.resolve() / f'{SID}.jsonl'; append(parent, 'parent-before-stall')
        panes = {'v2-probe': _DiscoveredPane('v2-probe', 'claude', str(parent), pane_pid=int(PANE))}
        for _ in range(8):
            ack = await j.cycle(panes)
            if (ack.get('usage_child') or {}).get('pending'):
                await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
            await asyncio.sleep(.01)
        entered, release = threading.Event(), threading.Event()
        original = j.sat._child_reader.poll
        def stalled(*args, **kwargs):
            entered.set(); release.wait(5)
            return original(*args, **kwargs)
        monkeypatch.setattr(j.sat._child_reader, 'poll', stalled)
        append(parent, 'parent-during-stall')
        task = asyncio.create_task(asyncio.to_thread(j.sat._collect, panes))
        await asyncio.to_thread(entered.wait, 1)
        done, _ = await asyncio.wait({task}, timeout=.3)
        timely = bool(done)
        if timely:
            await asyncio.sleep(.02)
            await asyncio.to_thread(j.sat._collect, panes)
            marker = tmp_path / '.local/state/pentacle-satellite/child_usage.json'
            for _ in range(100):
                if marker.exists() and json.loads(marker.read_text())['status'] == 'unknown':
                    break
                await asyncio.sleep(.01)
            assert json.loads(marker.read_text())['status'] == 'unknown'
            # Reconnects cannot create new stalled workers while this one lives.
            j.sat._reset_child_reader()
            extra_started = threading.Event()
            new_poll = j.sat._child_reader.poll
            def extra(*args, **kwargs):
                extra_started.set()
                return new_poll(*args, **kwargs)
            monkeypatch.setattr(j.sat._child_reader, 'poll', extra)
            await asyncio.to_thread(j.sat._collect, panes)
            assert not extra_started.is_set()
        release.set()
        events, high_water, _ = await asyncio.wait_for(task, 3)
        ack = await j.sat._push(j.ws, events, high_water); j.sat._apply_ack(ack, high_water)
        assert entered.is_set()
        assert timely, 'stalled child reader held parent collection'
        assert has(j.db, 'parent-during-stall')
    _journey(tmp_path.resolve(), monkeypatch, body)


def test_satellite_fifo_keeps_parent_delivery_and_marks_unknown(tmp_path, monkeypatch):
    async def body(j):
        remote = RemoteChildUsage(j.store, j.ws.ep.sessions); j.ws.ep.hooks.on_child_usage = remote.offer
        await j.stats()
        await j.ws.ep.sessions.open(HOST, 'v2-probe', provider='claude', pane_pid=PANE,
            session_generation='gen-a', created_at=_now(-2),
            observer_binding={'executable':'/usr/bin/claude','pane_pid':PANE,'pane_started_at':'x'},
            account_binding=account(tmp_path.resolve(), HOST))
        await j.stats()
        parent = tmp_path.resolve() / f'{SID}.jsonl'; append(parent, 'parent-before-fifo')
        panes = {'v2-probe': _DiscoveredPane('v2-probe', 'claude', str(parent), pane_pid=int(PANE))}
        async def cycle():
            ack = await j.cycle(panes)
            if (ack.get('usage_child') or {}).get('pending'):
                await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
            await asyncio.sleep(.01)
        for _ in range(12): await cycle()
        folder = tmp_path / SID / 'subagents'; folder.mkdir(parents=True)
        os.mkfifo(folder / 'agent-fifo.jsonl')
        append(parent, 'parent-after-fifo')
        await asyncio.wait_for(cycle(), 1)
        assert has(j.db, 'parent-after-fifo')
        for _ in range(20):
            await asyncio.wait_for(cycle(), 1)
            with sqlite3.connect(j.db) as conn:
                unknown = conn.execute("SELECT 1 FROM v2_usage_child_coverage WHERE status='unknown'").fetchone()
            if unknown: break
        assert unknown
    _journey(tmp_path.resolve(), monkeypatch, body)
