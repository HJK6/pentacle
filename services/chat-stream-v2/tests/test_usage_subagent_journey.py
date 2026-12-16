"""Child usage reaches the ledger through satellite discovery and event.push.

Boundary: a known, fenced parent transcript and its child file; no live service.
"""
import json
import sqlite3

from test_usage_ac10_journeys import HOST, PANE, SID, _journey, _now, _reply
from satellite import _DiscoveredPane


def test_known_child_record_reaches_parent_generation(tmp_path, monkeypatch):
    async def body(j):
        from datetime import datetime, timezone
        import event_push as event_push_module
        import satellite as satellite_module
        import time as real_time
        wall = [real_time.time()]
        class Clock:
            def time(self): return wall[0]
            def __getattr__(self, name): return getattr(real_time, name)
        monkeypatch.setattr(event_push_module, 'time', Clock())
        monkeypatch.setattr(satellite_module, 'time', Clock())
        if hasattr(j.sat, '_child_reader'):
            j.sat._child_reader.clock = lambda: wall[0]
        await j.stats()
        account = {'provider': 'claude', 'host': HOST, 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path), 'transcript_root': str(tmp_path)}
        await j.ws.ep.sessions.open(HOST, 'v2-child-usage', provider='claude', pane_pid=PANE,
                                    session_generation='gen-a', created_at=_now(-1),
                                    observer_binding={'executable': '/usr/bin/claude', 'pane_pid': PANE,
                                                      'pane_started_at': 'x'}, account_binding=account)
        wall[0] = real_time.time() + 1
        await j.stats()
        j.write('v2-child-usage', [_reply('parent', _now(), 20)])
        parent = tmp_path / f'{SID}.jsonl'
        (tmp_path / 'v2-child-usage.jsonl').rename(parent)
        panes = {'v2-child-usage': _DiscoveredPane('v2-child-usage', 'claude', str(parent), pane_pid=int(PANE))}
        await j.cycle(panes)
        await j.cycle(panes)  # baseline established before the new child appears
        stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
        wall[0] += 1
        child_dir = tmp_path / SID / 'subagents'
        child_dir.mkdir(parents=True)
        child = {**_reply('child', stamp, 7), 'isSidechain': True, 'agentId': 'child'}
        bad = {**_reply('invalid-child', stamp, 7), 'isSidechain': True, 'agentId': 'child'}
        bad['message']['usage']['input_tokens'] = -1
        (child_dir / 'agent-child.jsonl').write_text(json.dumps(child) + '\n' + json.dumps(bad) + '\n')
        for _ in range(3):
            await j.cycle(panes)
        with sqlite3.connect(j.db) as conn:
            rows = conn.execute("SELECT record_key FROM v2_usage_records WHERE stream_id=? AND generation=?",
                                (f'{HOST}:v2-child-usage', 'gen-a')).fetchall()
            before = conn.execute("SELECT tokens FROM v2_usage_state WHERE stream_id=? AND generation=?",
                                  (f'{HOST}:v2-child-usage', 'gen-a')).fetchone()[0]
        assert ('parent',) in rows
        assert ('child',) in rows, 'known child usage is absent from ledger'
        frame = next(frame for frame in j.ws.frames if (frame.get('usage_child') or {}).get('item', {}).get('records'))
        reply = await j.ws.ep.handle_push(frame)
        assert reply['usage_child']['accepted'] is True
        item = frame['usage_child']['item']
        current = await j.store.fetch_session(HOST, 'v2-child-usage')
        local = await j.store.record_usage_checked(
            current, item['records'], native_session_id=SID, collection_host=HOST,
            source_file_identity_digest=item['parent_digest'], child_digest=item['child_digest'],
            source_class='child', source_origin='local',
            timing={'clock': frame['clock'], 'receipt_now': wall[0]})
        assert local['merge_outcomes'] == ['replayed']
        from copy import deepcopy
        forged = deepcopy(frame)
        forged_item = forged['usage_child']['item']
        forged_item['parent_digest'] = 'f' * 64
        forged_item['records'][0]['message']['id'] = 'unproven-child'
        refused = await j.ws.ep.handle_push(forged)
        assert refused['usage_child']['error'] in ('child_parent_unproven', 'source_identity_mismatch')
        with sqlite3.connect(j.db) as conn:
            after = conn.execute("SELECT tokens FROM v2_usage_state WHERE stream_id=? AND generation=?",
                                 (f'{HOST}:v2-child-usage', 'gen-a')).fetchone()[0]
            owner = conn.execute("SELECT host,source_class FROM v2_usage_source_class WHERE record_key='child'").fetchone()
            assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='unproven-child'").fetchone()[0] == 0
            assert conn.execute("SELECT status FROM v2_usage_child_coverage WHERE stream_id=?",
                                (f'{HOST}:v2-child-usage',)).fetchone()[0] == 'unknown'
            assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='invalid-child'").fetchone()[0] == 0
        assert before == after
        assert owner == (HOST, 'child')
    _journey(tmp_path, monkeypatch, body)


def test_local_ingest_child_record_reaches_ledger(tmp_path, monkeypatch):
    """Known, provider-bound local parent -> ingest -> ledger with child layout."""
    import asyncio
    from ingest import _close_stream
    from store import Store
    from test_ingest_provider_root_binding import Harness

    async def run():
        root = tmp_path / 'account' / 'projects'
        root.mkdir(parents=True)
        parent = root / f'{SID}.jsonl'
        parent.write_text(json.dumps(_reply('local-parent', _now(), 20)) + '\n')
        db = tmp_path / 'local.db'
        store = Store(str(db)); store.start()
        h = Harness(store, monkeypatch, parent, provider='claude')
        account = {'provider': 'claude', 'host': 'h', 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path / 'account'), 'transcript_root': str(root)}
        ingest = None
        try:
            await h.open(account)
            import ingest as ingest_module
            import time as real_time
            wall = [real_time.time()]
            monkeypatch.setattr(ingest_module, 'time', lambda: wall[0], raising=False)
            initial_wall = wall[0]
            monkeypatch.setattr(ingest_module, 'monotonic', lambda: real_time.monotonic() + wall[0] - initial_wall)
            ingest = h.ingest()
            await ingest.run_pass()
            child_dir = root / SID / 'subagents'
            child_dir.mkdir(parents=True)
            from datetime import datetime, timezone
            stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
            wall[0] += 1
            child = {**_reply('local-child-record', stamp, 7), 'isSidechain': True, 'agentId': 'child'}
            (child_dir / 'agent-child.jsonl').write_text(json.dumps(child) + '\n')
            for _ in range(3):
                await ingest.run_pass()
            with sqlite3.connect(db) as conn:
                rows = conn.execute('SELECT record_key FROM v2_usage_records WHERE stream_id=?',
                                    ('h:v2-root',)).fetchall()
            assert ('local-parent',) in rows
            assert ('local-child-record',) in rows, 'known local child usage is absent from ledger'
            with sqlite3.connect(db) as conn:
                child = conn.execute('SELECT source_class,child_digest FROM v2_usage_source_class '
                                     'WHERE record_key=?', ('local-child-record',)).fetchone()
                provenance = conn.execute('SELECT observed_at,model FROM v2_usage_provenance '
                                          'WHERE record_key=?', ('local-child-record',)).fetchone()
            assert child and child[0] == 'child' and len(child[1]) == 64
            assert provenance and provenance[0] and provenance[1] == 'claude-opus-5-5'
        finally:
            if ingest:
                for state in ingest._streams.values():
                    _close_stream(state)
            store.stop()
    asyncio.run(run())


def test_local_child_failure_does_not_block_parent(tmp_path, monkeypatch):
    import asyncio
    from ingest import _close_stream
    from store import Store
    from test_ingest_provider_root_binding import Harness

    async def run():
        root = tmp_path / 'account' / 'projects'; root.mkdir(parents=True)
        parent = root / f'{SID}.jsonl'
        parent.write_text(json.dumps(_reply('parent-one', _now(), 20)) + '\n')
        db = tmp_path / 'local.db'; store = Store(str(db)); store.start()
        h = Harness(store, monkeypatch, parent, provider='claude')
        account = {'provider': 'claude', 'host': 'h', 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path / 'account'), 'transcript_root': str(root)}
        ingest = None
        try:
            import ingest as ingest_module
            import time as real_time
            offset = [0.0]
            monkeypatch.setattr(ingest_module, 'monotonic', lambda: real_time.monotonic() + offset[0])
            await h.open(account); ingest = h.ingest(); await ingest.run_pass()
            offset[0] = 2.0
            def fail(*_args, **_kwargs):
                raise OSError('unavailable')
            monkeypatch.setattr(ingest._child_reader, 'poll', fail)
            with parent.open('a') as f:
                f.write(json.dumps(_reply('parent-two', _now(), 9)) + '\n')
            await ingest.run_pass()
            with sqlite3.connect(db) as conn:
                rows = conn.execute('SELECT record_key FROM v2_usage_records').fetchall()
                coverage = conn.execute('SELECT status FROM v2_usage_child_coverage').fetchall()
            assert ('parent-two',) in rows
            assert ('unknown',) in coverage
            assert ingest._streams['h:v2-root'].offset == parent.stat().st_size
        finally:
            if ingest:
                for state in ingest._streams.values(): _close_stream(state)
            store.stop()
    asyncio.run(run())


def test_old_daemon_ignores_probe_without_blocking_parent(tmp_path, monkeypatch):
    """An old peer never grants child capability; parent delivery still works."""
    async def body(j):
        async def old_peer(_msg, _host):
            return None
        monkeypatch.setattr(j.ws.ep, '_record_child_usage', old_peer)
        await j.stats()
        await j.open('v2-old-peer', 'gen-a')
        await j.stats()
        j.write('v2-old-peer', [_reply('parent-old-peer', _now())])
        for _ in range(2):
            await j.cycle(j.panes('v2-old-peer'))
        assert j.state(f'{HOST}:v2-old-peer', 'gen-a')['output'] == 20
        assert j.sat._child_token is None
    _journey(tmp_path, monkeypatch, body)


def test_local_and_satellite_share_child_identity(tmp_path, monkeypatch):
    """Both live producers read one child; the shared store credits it once."""
    import asyncio
    import time as real_time
    from datetime import datetime, timezone
    import event_push as event_push_module
    import ingest as ingest_module
    import satellite as satellite_module
    from event_push import EventPush
    from ingest import _close_stream
    from satellite import Satellite, SatelliteConfig
    from store import Store
    from test_ingest_provider_root_binding import Harness, PID
    from test_usage_ac10_journeys import _Alerts, _Loop

    async def run():
        monkeypatch.setenv('HOME', str(tmp_path))
        root = tmp_path / 'account' / 'projects'; root.mkdir(parents=True)
        parent = root / f'{SID}.jsonl'
        parent.write_text(json.dumps(_reply('dual-parent', _now(), 20)) + '\n')
        db = tmp_path / 'dual.db'; store = Store(str(db)); store.start()
        h = Harness(store, monkeypatch, parent, provider='claude')
        account = {'provider': 'claude', 'host': 'h', 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path / 'account'), 'transcript_root': str(root)}
        ing = None
        try:
            await h.open(account)
            wall = [real_time.time() + 1]
            class Clock:
                def time(self): return wall[0]
                def __getattr__(self, name): return getattr(real_time, name)
            monkeypatch.setattr(event_push_module, 'time', Clock())
            monkeypatch.setattr(satellite_module, 'time', Clock())
            monkeypatch.setattr(ingest_module, 'time', lambda: wall[0])
            initial_wall = wall[0]
            monkeypatch.setattr(ingest_module, 'monotonic', lambda: real_time.monotonic() + wall[0] - initial_wall)
            ing = h.ingest()
            ing._child_reader.clock = lambda: wall[0]
            await ing.run_pass()
            async def stats_handler(_host, _stats): return None
            async def secret(): return 'secret'
            ep = EventPush(store, lambda _f: asyncio.sleep(0), _Alerts(), recent_limit=20,
                           sessions=h.sessions, host_secrets={'h': 'host-secret'}, host_stats_handler=stats_handler)
            ep._secret = secret
            ws = _Loop(ep)
            sat = Satellite(SatelliteConfig(host='h', checkout=str(tmp_path), host_secret='host-secret',
                                            push_secret='secret', history_bytes=-1))
            sat.sha = 'a' * 40
            sat._child_reader.clock = lambda: wall[0]
            await sat._send_host_stats(ws)
            panes = {'v2-root': _DiscoveredPane('v2-root', 'claude', str(parent), pane_pid=int(PID))}
            async def cycle():
                events, high_water, _ = sat._collect(panes)
                ack = await sat._push(ws, events, high_water)
                sat._apply_ack(ack, high_water)
                return ack
            await cycle(); await cycle()
            stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
            wall[0] += 1
            child_dir = root / SID / 'subagents'; child_dir.mkdir(parents=True)
            (child_dir / 'agent-child.jsonl').write_text(json.dumps({**_reply('dual-child', stamp, 7),
                'isSidechain': True, 'agentId': 'child'}) + '\n')
            await ing.run_pass()
            first_ack = await cycle(); second_ack = await cycle()
            assert any((ack.get('usage_child') or {}).get('accepted') is True for ack in (first_ack, second_ack))
            assert any((frame.get('usage_child') or {}).get('item', {}).get('records') for frame in ws.frames)
            with sqlite3.connect(db) as conn:
                rows = conn.execute("SELECT host,record_key FROM v2_usage_records WHERE record_key='dual-child'").fetchall()
                data = conn.execute("SELECT tokens FROM v2_usage_state WHERE stream_id='h:v2-root'").fetchone()[0]
            assert rows == [('h', 'dual-child')]
            assert json.loads(data)['output'] == 27
        finally:
            if ing:
                for state in ing._streams.values(): _close_stream(state)
            store.stop()
    asyncio.run(run())


def test_legacy_parent_replay_through_event_push_stays_unclassified(tmp_path, monkeypatch):
    """Pre-upgrade ledger rows retain the original live replay behavior."""
    async def body(j):
        await j.stats(); await j.open('v2-legacy-parent', 'gen-a'); await j.stats()
        j.write('v2-legacy-parent', [_reply('legacy-parent', _now(), 20)])
        await j.cycle(j.panes('v2-legacy-parent'))
        frame = next(frame for frame in j.ws.frames if frame.get('usage'))
        with sqlite3.connect(j.db) as conn:
            conn.execute("DELETE FROM v2_usage_source_class WHERE record_key='legacy-parent'")
            before = conn.execute("SELECT tokens,reasons FROM v2_usage_state WHERE stream_id=?",
                                  (f'{HOST}:v2-legacy-parent',)).fetchone()
        ack = await j.ws.ep.handle_push(frame)
        assert ack['type'] == 'event.push.ok'
        with sqlite3.connect(j.db) as conn:
            after = conn.execute("SELECT tokens,reasons FROM v2_usage_state WHERE stream_id=?",
                                 (f'{HOST}:v2-legacy-parent',)).fetchone()
            assert conn.execute("SELECT count(*) FROM v2_usage_source_class WHERE record_key='legacy-parent'").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM v2_usage_unplaced WHERE record_key='legacy-parent'").fetchone()[0] == 0
        assert after == before
    _journey(tmp_path, monkeypatch, body)


def test_bad_child_block_cannot_reject_parent_delivery(tmp_path, monkeypatch):
    """Child protocol failures remain isolated from the parent event and usage."""
    async def body(j):
        await j.stats(); await j.open('v2-bad-child', 'gen-a'); await j.stats()
        original_send = j.ws.send
        async def send(raw):
            frame = json.loads(raw)
            if frame.get('type') == 'event.push':
                frame['usage_child'] = {'version': 999}
            await original_send(json.dumps(frame))
        monkeypatch.setattr(j.ws, 'send', send)
        j.write('v2-bad-child', [_reply('parent-with-bad-child', _now(), 11)])
        ack = await j.cycle(j.panes('v2-bad-child'))
        assert ack['type'] == 'event.push.ok'
        assert ack['usage_child']['error'] == 'bad_child_block'
        assert j.state(f'{HOST}:v2-bad-child', 'gen-a')['output'] == 11
    _journey(tmp_path, monkeypatch, body)


def test_satellite_child_exception_does_not_block_parent(tmp_path, monkeypatch):
    async def body(j):
        await j.stats(); await j.open('v2-child-failure', 'gen-a'); await j.stats()
        def fail(): raise RuntimeError('fixture child failure')
        monkeypatch.setattr(j.sat, '_collect_child_usage', fail)
        j.write('v2-child-failure', [_reply('parent-child-failure', _now(), 13)])
        ack = await j.cycle(j.panes('v2-child-failure'))
        assert ack['type'] == 'event.push.ok'
        assert j.state(f'{HOST}:v2-child-failure', 'gen-a')['output'] == 13
    _journey(tmp_path, monkeypatch, body)
