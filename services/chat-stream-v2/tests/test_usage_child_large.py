"""Forward capture with a real Claude directory containing more than 64 agents."""
import asyncio
import json
import sqlite3
import time as real_time
from datetime import datetime, timezone

from test_usage_ac10_journeys import HOST, PANE, SID, _journey, _now, _reply
from satellite import _DiscoveredPane


def _old_agents(root):
    folder = root / SID / 'subagents'
    folder.mkdir(parents=True)
    for index in range(70):
        agent = f'{index:03d}'
        record = {**_reply('old-' + agent, _now(-10), 1), 'isSidechain': True, 'agentId': agent}
        (folder / f'agent-{agent}.jsonl').write_text(json.dumps(record) + '\n')
        (folder / f'agent-{agent}.meta.json').write_text('{}')
    return folder


def _new_agent(folder, stamp):
    record = {**_reply('forward-large', stamp, 7), 'isSidechain': True, 'agentId': 'late'}
    (folder / 'agent-late.jsonl').write_text(json.dumps(record) + '\n')
    (folder / 'agent-late.meta.json').write_text('{}')


def test_large_local_directory_activates_and_captures_new_agent(tmp_path, monkeypatch):
    from ingest import _close_stream
    from store import Store
    from test_ingest_provider_root_binding import Harness
    import usage_child_local as local_module

    async def run():
        root = tmp_path / 'account' / 'projects'; root.mkdir(parents=True)
        parent = root / f'{SID}.jsonl'; parent.write_text(json.dumps(_reply('parent-large', _now(), 9)) + '\n')
        folder = _old_agents(root)
        db = tmp_path / 'large.db'; store = Store(str(db)); store.start()
        h = Harness(store, monkeypatch, parent, provider='claude')
        account = {'provider': 'claude', 'host': 'h', 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path / 'account'), 'transcript_root': str(root)}
        ing = None
        try:
            await h.open(account)
            wall = [real_time.time() + 1]
            monkeypatch.setattr(local_module, 'time', lambda: wall[0])
            ing = h.ingest(); feature = local_module.LocalChildUsage(store, h.sessions, ing, local_host='h')
            feature.reader.clock = lambda: wall[0]
            ing.hooks.on_child_usage_ready = feature.wake
            await ing.run_pass()
            for _ in range(4): await feature.run_once()
            stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
            wall[0] += 1; _new_agent(folder, stamp)
            for _ in range(8): await feature.run_once()
            with sqlite3.connect(db) as conn:
                keys = {row[0] for row in conn.execute('SELECT record_key FROM v2_usage_records')}
                status = conn.execute("SELECT status FROM v2_usage_child_coverage WHERE stream_id='h:v2-root'").fetchall()
            assert 'parent-large' in keys
            assert 'forward-large' in keys, 'large local child directory starves forward capture'
            assert not any(key.startswith('old-') for key in keys)
            assert status and any(row[0] == 'unknown' for row in status)
        finally:
            if ing:
                for state in ing._streams.values(): _close_stream(state)
            store.stop()
    asyncio.run(run())


def test_large_satellite_directory_activates_and_captures_new_agent(tmp_path, monkeypatch):
    import event_push as event_push_module
    import satellite as satellite_module
    import usage_child_remote as remote_module

    async def body(j):
        wall = [real_time.time()]
        class Clock:
            def time(self): return wall[0]
            def __getattr__(self, name): return getattr(real_time, name)
        monkeypatch.setattr(event_push_module, 'time', Clock())
        monkeypatch.setattr(satellite_module, 'time', Clock())
        monkeypatch.setattr(remote_module, 'time', Clock())
        j.sat._child_reader.clock = lambda: wall[0]
        remote = remote_module.RemoteChildUsage(j.store, j.ws.ep.sessions)
        j.ws.ep.hooks.on_child_usage = remote.offer
        await j.stats()
        account = {'provider': 'claude', 'host': HOST, 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path), 'transcript_root': str(tmp_path)}
        await j.ws.ep.sessions.open(HOST, 'v2-large', provider='claude', pane_pid=PANE,
            session_generation='gen-a', created_at=_now(-1),
            observer_binding={'executable': '/usr/bin/claude', 'pane_pid': PANE, 'pane_started_at': 'x'},
            account_binding=account)
        wall[0] = real_time.time() + 1
        await j.stats()
        parent = tmp_path / f'{SID}.jsonl'; parent.write_text(json.dumps(_reply('parent-large', _now(), 9)) + '\n')
        folder = _old_agents(tmp_path)
        panes = {'v2-large': _DiscoveredPane('v2-large', 'claude', str(parent), pane_pid=int(PANE))}
        async def cycle():
            ack = await j.cycle(panes)
            if (ack.get('usage_child') or {}).get('pending'):
                await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
            return ack
        for _ in range(5): await cycle()
        stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
        wall[0] += 1; _new_agent(folder, stamp)
        for _ in range(10): await cycle()
        with sqlite3.connect(j.db) as conn:
            keys = {row[0] for row in conn.execute('SELECT record_key FROM v2_usage_records')}
            status = conn.execute('SELECT status FROM v2_usage_child_coverage WHERE stream_id=?',
                                  (f'{HOST}:v2-large',)).fetchall()
        assert 'parent-large' in keys
        assert 'forward-large' in keys, 'large satellite child directory starves forward capture'
        assert not any(key.startswith('old-') for key in keys)
        assert status and any(row[0] == 'unknown' for row in status)
    _journey(tmp_path, monkeypatch, body)


def test_metadata_does_not_create_gap(tmp_path):
    from usage_child_reader import ChildReader
    parent = tmp_path / f'{SID}.jsonl'
    parent.touch()
    folder = tmp_path / SID / 'subagents'
    folder.mkdir(parents=True)
    (folder / 'agent-fixture.meta.json').write_text('{}')
    reader = ChildReader(clock=lambda: 100.0)
    try:
        result = reader.poll(str(parent), SID, 'g', not_before=99.0)
        assert result['activation'] == 100.0
        assert not result['gap']
    finally:
        reader.close()
