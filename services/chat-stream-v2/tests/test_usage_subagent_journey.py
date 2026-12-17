"""Child usage reaches the ledger through satellite discovery and event.push.

Boundary: a known, fenced parent transcript and its child file; no live service.
"""
import json
import sqlite3
from pathlib import Path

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
        try:
            import usage_child_remote as remote_module
        except ModuleNotFoundError:
            remote_module = None
        remote = remote_module.RemoteChildUsage(j.store, j.ws.ep.sessions) if remote_module else None
        if remote:
            monkeypatch.setattr(remote_module, 'time', Clock())
            j.ws.ep.hooks.on_child_usage = remote.offer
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
        import asyncio
        for _ in range(20):
            ack = await j.cycle(panes)
            if remote and (ack.get('usage_child') or {}).get('pending'):
                await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
            if (f'{HOST}:v2-child-usage', 'gen-a') in j.sat._child_marked:
                break
            await asyncio.sleep(.01)
        assert (f'{HOST}:v2-child-usage', 'gen-a') in j.sat._child_marked
        stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
        wall[0] += 1
        child_dir = tmp_path / SID / 'subagents'
        child_dir.mkdir(parents=True)
        child = {**_reply('child', stamp, 7), 'isSidechain': True, 'agentId': 'child'}
        bad = {**_reply('invalid-child', stamp, 7), 'isSidechain': True, 'agentId': 'child'}
        bad['message']['usage']['input_tokens'] = -1
        (child_dir / 'agent-child.jsonl').write_text(json.dumps(child) + '\n' + json.dumps(bad) + '\n')
        for _ in range(20):
            ack = await j.cycle(panes)
            if remote and (ack.get('usage_child') or {}).get('pending'):
                await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
            if any((frame.get('usage_child') or {}).get('item', {}).get('records') for frame in j.ws.frames):
                await j.cycle(panes)
                break
            await asyncio.sleep(.01)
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
        if (refused.get('usage_child') or {}).get('pending'):
            import asyncio
            await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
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
            import time as real_time
            wall = [real_time.time()]
            ingest = h.ingest()
            try:
                import usage_child_local as local_module
            except ModuleNotFoundError:
                local_module = None
            feature = local_module.LocalChildUsage(store, h.sessions, ingest, local_host='h') if local_module else None
            if feature:
                monkeypatch.setattr(local_module, 'time', lambda: wall[0])
                feature.reader.clock = lambda: wall[0]
                ingest.hooks.on_child_usage_ready = feature.wake
                await feature.run_once()
                assert feature.reader.parents == {}
            await ingest.run_pass()
            if feature: await feature.run_once()
            child_dir = root / SID / 'subagents'
            child_dir.mkdir(parents=True)
            from datetime import datetime, timezone
            stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
            wall[0] += 1
            child = {**_reply('local-child-record', stamp, 7), 'isSidechain': True, 'agentId': 'child'}
            bad = {**_reply('invalid-local-child', stamp, 7), 'isSidechain': True, 'agentId': 'child'}
            bad['message']['usage']['input_tokens'] = -1
            (child_dir / 'agent-child.jsonl').write_text(json.dumps(child) + '\n' + json.dumps(bad) + '\n')
            for _ in range(3):
                await ingest.run_pass()
                if feature: await feature.run_once()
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
                assert conn.execute("SELECT status FROM v2_usage_child_coverage WHERE stream_id='h:v2-root'").fetchone()[0] == 'unknown'
                assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='invalid-local-child'").fetchone()[0] == 0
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
            from usage_child_local import LocalChildUsage
            await h.open(account); ingest = h.ingest()
            feature = LocalChildUsage(store, h.sessions, ingest, local_host='h')
            ingest.hooks.on_child_usage_ready = feature.wake
            await ingest.run_pass(); await feature.run_once()
            def fail(*_args, **_kwargs):
                raise OSError('unavailable')
            monkeypatch.setattr(feature.reader, 'poll', fail)
            with parent.open('a') as f:
                f.write(json.dumps(_reply('parent-two', _now(), 9)) + '\n')
            await ingest.run_pass()
            await feature.run_once()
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
        j.ws.ep.hooks.on_child_usage = lambda _msg, _host: None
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
    import usage_child_remote as remote_module
    import usage_child_local as local_module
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
            monkeypatch.setattr(remote_module, 'time', Clock())
            monkeypatch.setattr(satellite_module, 'time', Clock())
            monkeypatch.setattr(local_module, 'time', lambda: wall[0])
            ing = h.ingest()
            feature = local_module.LocalChildUsage(store, h.sessions, ing, local_host='h')
            feature.reader.clock = lambda: wall[0]
            ing.hooks.on_child_usage_ready = feature.wake
            await ing.run_pass(); await feature.run_once()
            async def stats_handler(_host, _stats): return None
            async def secret(): return 'secret'
            ep = EventPush(store, lambda _f: asyncio.sleep(0), _Alerts(), recent_limit=20,
                           sessions=h.sessions, host_secrets={'h': 'host-secret'}, host_stats_handler=stats_handler)
            ep._secret = secret
            remote = remote_module.RemoteChildUsage(store, h.sessions)
            ep.hooks.on_child_usage = remote.offer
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
            for _ in range(20):
                ack = await cycle()
                if (ack.get('usage_child') or {}).get('pending'):
                    await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
                if ('h:v2-root', 'gen-a') in sat._child_marked:
                    break
                await asyncio.sleep(.01)
            assert ('h:v2-root', 'gen-a') in sat._child_marked
            stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
            wall[0] += 1
            child_dir = root / SID / 'subagents'; child_dir.mkdir(parents=True)
            (child_dir / 'agent-child.jsonl').write_text(json.dumps({**_reply('dual-child', stamp, 7),
                'isSidechain': True, 'agentId': 'child'}) + '\n')
            await ing.run_pass(); await feature.run_once()
            acks = []
            for _ in range(20):
                ack = await cycle(); acks.append(ack)
                if (ack.get('usage_child') or {}).get('pending'):
                    await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
                if any((frame.get('usage_child') or {}).get('item', {}).get('records') for frame in ws.frames):
                    acks.append(await cycle())
                    break
                await asyncio.sleep(.01)
            assert any((ack.get('usage_child') or {}).get('accepted') is True for ack in acks)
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
        from usage_child_remote import RemoteChildUsage
        remote = RemoteChildUsage(j.store, j.ws.ep.sessions)
        j.ws.ep.hooks.on_child_usage = remote.offer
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


def test_local_wake_follows_parent_usage_and_never_waits_for_feature(tmp_path, monkeypatch):
    """A stalled feature observes committed parent usage without delaying its offset."""
    import asyncio
    from commit_wake import CommitWake
    from ingest import _close_stream
    from store import Store
    from test_ingest_provider_root_binding import Harness
    from usage_child_local import LocalChildUsage

    async def run():
        root = tmp_path / 'account' / 'projects'; root.mkdir(parents=True)
        parent = root / f'{SID}.jsonl'
        parent.write_text(json.dumps(_reply('parent-wake', _now(), 17)) + '\n')
        store = Store(str(tmp_path / 'wake.db')); store.start()
        h = Harness(store, monkeypatch, parent, provider='claude')
        account = {'provider': 'claude', 'host': 'h', 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path / 'account'), 'transcript_root': str(root)}
        ing = None; task = None
        try:
            await h.open(account); ing = h.ingest()
            feature = LocalChildUsage(store, h.sessions, ing, local_host='h')
            feature.signal = CommitWake(boot=False)
            started, release = asyncio.Event(), asyncio.Event()
            async def stalled_feature():
                row = await store.fetch_session('h', 'v2-root')
                assert row['usage']['tokens']['output'] == 17
                started.set()
                await release.wait()
            monkeypatch.setattr(feature, 'run_once', stalled_feature)
            ing.hooks.on_child_usage_ready = feature.wake
            task = asyncio.create_task(feature.run_forever())
            await asyncio.wait_for(ing.run_pass(), timeout=3)
            await asyncio.wait_for(started.wait(), timeout=3)
            assert ing._streams['h:v2-root'].offset == parent.stat().st_size
            assert not task.done()
        finally:
            if task:
                task.cancel()
                try: await task
                except asyncio.CancelledError: pass
            if ing:
                for state in ing._streams.values(): _close_stream(state)
            store.stop()
    asyncio.run(run())


def test_remote_child_interruption_after_parent_ack_marks_unknown(tmp_path, monkeypatch):
    """A lost in-flight child becomes unknown while the parent ACK remains valid."""
    async def body(j):
        import asyncio
        import time as real_time
        from datetime import datetime, timezone
        import event_push as event_push_module
        import satellite as satellite_module
        import usage_child_remote as remote_module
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
        await j.ws.ep.sessions.open(HOST, 'v2-interrupt-child', provider='claude', pane_pid=PANE,
            session_generation='gen-a', created_at=_now(-1),
            observer_binding={'executable': '/usr/bin/claude', 'pane_pid': PANE, 'pane_started_at': 'x'},
            account_binding=account)
        wall[0] = real_time.time() + 1
        await j.stats()
        parent = tmp_path / f'{SID}.jsonl'
        parent.write_text(json.dumps(_reply('before-interruption', _now(), 10)) + '\n')
        panes = {'v2-interrupt-child': _DiscoveredPane('v2-interrupt-child', 'claude', str(parent), pane_pid=int(PANE))}
        for _ in range(20):
            ack = await j.cycle(panes)
            if (ack.get('usage_child') or {}).get('pending'):
                await asyncio.wait_for(next(iter(remote.jobs.values()))[1], 3)
            if (f'{HOST}:v2-interrupt-child', 'gen-a') in j.sat._child_marked:
                break
            await asyncio.sleep(.01)
        assert (f'{HOST}:v2-interrupt-child', 'gen-a') in j.sat._child_marked
        started, release = asyncio.Event(), asyncio.Event()
        async def stalled(*_args):
            started.set()
            await release.wait()
            return {'version': 1, 'accepted': True}
        monkeypatch.setattr(remote, '_admit', stalled)
        stamp = datetime.fromtimestamp(wall[0] + .5, timezone.utc).isoformat(timespec='milliseconds')
        wall[0] += 1
        child_dir = tmp_path / SID / 'subagents'; child_dir.mkdir(parents=True)
        (child_dir / 'agent-child.jsonl').write_text(json.dumps({**_reply('interrupted-child', stamp, 7),
            'isSidechain': True, 'agentId': 'child'}) + '\n')
        with parent.open('a') as f:
            f.write(json.dumps(_reply('parent-acked', stamp, 9)) + '\n')
        for _ in range(20):
            ack = await asyncio.wait_for(j.cycle(panes), 3)
            if started.is_set():
                break
            await asyncio.sleep(.01)
        assert started.is_set()
        assert ack['type'] == 'event.push.ok' and ack['usage_child']['pending'] is True
        with sqlite3.connect(j.db) as conn:
            assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='parent-acked'").fetchone()[0] == 1
            assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='interrupted-child'").fetchone()[0] == 0
        task = next(iter(remote.jobs.values()))[1]
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
        restarted = remote_module.RemoteChildUsage(j.store, j.ws.ep.sessions)
        j.ws.ep.hooks.on_child_usage = restarted.offer
        retry = await j.cycle(panes)
        assert retry['usage_child']['error'] == 'child_capability_missing'
        marker = tmp_path / '.local' / 'state' / 'pentacle-satellite' / 'child_usage.json'
        for _ in range(100):
            if marker.exists() and json.loads(marker.read_text())['status'] == 'unknown':
                break
            await asyncio.sleep(.01)
        assert json.loads(marker.read_text())['status'] == 'unknown'
        with sqlite3.connect(j.db) as conn:
            assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='interrupted-child'").fetchone()[0] == 0
    _journey(tmp_path, monkeypatch, body)


def _killed_child_admission_server(db_path, signal):
    """Subprocess fixture: commit a parent, ACK pending child, then stall child."""
    import asyncio
    import hashlib
    import hmac
    from event_push import EventPush
    from main import assemble_sessions
    from satellite import Satellite
    from store import Store
    from test_usage_ac10_journeys import _Alerts
    from usage_child_reader import sanitize_record
    from usage_child_remote import RemoteChildUsage

    async def run():
        store = Store(db_path); store.start()
        sessions = assemble_sessions(store, local_host='lab')
        await sessions.open('lab', 'parent', provider='claude', pane_pid='4242', session_generation='g',
            created_at=_now(-1), observer_binding={'executable': '/usr/bin/claude', 'pane_pid': '4242',
                                                     'pane_started_at': 'x'})
        ep = EventPush(store, lambda _f: asyncio.sleep(0), _Alerts(), recent_limit=20,
                       sessions=sessions, host_secrets={'lab': 'fixture-host'})
        async def secret(): return 'fixture-push'
        ep._secret = secret
        remote = RemoteChildUsage(store, sessions); ep.hooks.on_child_usage = remote.offer
        proof = hmac.new(b'fixture-host', (f"event.push.v1\0lab\0{'a' * 40}\0" + "12345").encode(), hashlib.sha256).hexdigest()
        common = {'type': 'event.push', 'host': 'lab', 'push_secret': 'fixture-push', 'satellite_sha': 'a' * 40,
                  'satellite_pid': 12345, 'satellite_incarnation': 'fixture', 'source_host_proof': proof,
                  'wire_version': 1, 'events': []}
        probe = await ep.handle_push({**common, 'request_id': 1, 'usage_child': {'version': 1, 'probe': True}})
        token = probe['usage_child']['token']
        started = asyncio.Event()
        async def stalled(*_args):
            started.set()
            await asyncio.Event().wait()
        remote._admit = stalled
        parent = Satellite._sanitize_usage_records('claude', [_reply('kill-parent', _now(), 17)])
        item = {'stream_id': 'lab:parent', 'provider': 'claude', 'session_generation': 'g',
                'source_pane_pid': '4242', 'native_session_id': SID,
                'source_file_identity_digest': 'b' * 64, 'records': parent}
        child_record = {**_reply('interrupted-child', _now(), 7), 'isSidechain': True, 'agentId': 'child'}
        child = {'version': 1, 'token': token, 'item': {
            'stream_id': 'lab:parent', 'session_generation': 'g', 'native_session_id': SID,
            'source_pane_pid': '4242', 'parent_digest': 'b' * 64, 'child_digest': 'c' * 64,
            'agent_id': 'child', 'records': [sanitize_record(child_record)], 'gap': False}}
        ack = await ep.handle_push({**common, 'request_id': 2, 'usage': [item], 'usage_child': child})
        await started.wait()
        signal.send({'parent_ok': ack['type'] == 'event.push.ok',
                     'parent_recorded': ack['usage_recorded'],
                     'pending': ack['usage_child'].get('pending'), 'token': token})
        await asyncio.Event().wait()
    asyncio.run(run())


def test_process_kill_after_parent_ack_leaves_child_gap_unknown(tmp_path, monkeypatch):
    """Kill the actual admission process after parent ACK and before child commit."""
    import multiprocessing
    import threading
    import time
    from satellite import Satellite, SatelliteConfig
    from usage_child_reader import ChildCoverageFile
    from usage_child_remote import RemoteChildUsage
    monkeypatch.setenv('HOME', str(tmp_path))
    # Spawn imports this module by its package name, even when pytest was
    # started from a different working directory by the isolated gate.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent))
    db = tmp_path / 'kill.db'
    ctx = multiprocessing.get_context('spawn')
    receive, send = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_killed_child_admission_server, args=(str(db), send))
    process.start(); send.close()
    try:
        assert receive.poll(15), 'server did not acknowledge the parent in time'
        proof = receive.recv()
        assert proof['parent_ok'] and proof['parent_recorded'] == 1 and proof['pending'] is True
        # Share the existing shutdown budget with the asynchronous marker write.
        deadline = time.monotonic() + 5
        process.kill(); process.join(5)
        assert not process.is_alive() and process.exitcode != 0
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='kill-parent'").fetchone()[0] == 1
            assert conn.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='interrupted-child'").fetchone()[0] == 0
        marker = ChildCoverageFile()
        marker.write(activated_at='2026-01-01T00:00:00Z', status='active_unknown')
        sat = Satellite(SatelliteConfig(host='lab', checkout=str(tmp_path), host_secret='fixture-host'))
        sat._child_token = proof['token']
        sat._child_pending = {'item': {}, 'path': '', 'generation': 'g', 'span': None, 'marker': ('lab:parent', 'g')}
        restarted = RemoteChildUsage(None)
        reply = restarted.offer({'satellite_pid': 12345, 'satellite_incarnation': 'fixture',
                                  'usage_child': {'version': 1, 'token': proof['token'], 'item': {}}}, 'lab')
        assert reply['error'] == 'child_capability_missing'
        written = threading.Event()
        write = ChildCoverageFile.write

        def record_write(self, **fields):
            write(self, **fields)
            written.set()

        monkeypatch.setattr(ChildCoverageFile, 'write', record_write)
        sat._apply_ack({'type': 'event.push.ok', 'usage_child': reply}, {})
        assert written.wait(deadline - time.monotonic()), 'child coverage write did not finish'
        assert json.loads(Path(marker.path).read_text())['status'] == 'unknown'
    finally:
        if process.is_alive(): process.kill(); process.join(5)
        receive.close()


def test_legacy_parent_duplicate_through_local_ingest_stays_unclassified(tmp_path, monkeypatch):
    """A live duplicate of a pre-upgrade parent keeps the original ledger behavior."""
    import asyncio
    from ingest import _close_stream
    from store import Store
    from test_ingest_provider_root_binding import Harness

    async def run():
        root = tmp_path / 'account' / 'projects'; root.mkdir(parents=True)
        parent = root / f'{SID}.jsonl'
        parent.write_text(json.dumps(_reply('legacy-local', _now(), 19)) + '\n')
        db = tmp_path / 'legacy.db'; store = Store(str(db)); store.start()
        h = Harness(store, monkeypatch, parent, provider='claude')
        account = {'provider': 'claude', 'host': 'h', 'alias': 'test', 'generation': 'account-gen',
                   'home': str(tmp_path / 'account'), 'transcript_root': str(root)}
        ing = None
        try:
            await h.open(account); ing = h.ingest(); await ing.run_pass()
            with sqlite3.connect(db) as conn:
                conn.execute("DELETE FROM v2_usage_source_class WHERE record_key='legacy-local'")
                before = conn.execute("SELECT tokens,reasons FROM v2_usage_state WHERE stream_id='h:v2-root'").fetchone()
            with parent.open('a') as f:
                f.write(json.dumps(_reply('legacy-local', _now(), 19)) + '\n')
            await ing.run_pass()
            with sqlite3.connect(db) as conn:
                after = conn.execute("SELECT tokens,reasons FROM v2_usage_state WHERE stream_id='h:v2-root'").fetchone()
                assert conn.execute("SELECT count(*) FROM v2_usage_source_class WHERE record_key='legacy-local'").fetchone()[0] == 0
                assert conn.execute("SELECT count(*) FROM v2_usage_unplaced WHERE record_key='legacy-local'").fetchone()[0] == 0
            assert before == after
        finally:
            if ing:
                for state in ing._streams.values(): _close_stream(state)
            store.stop()
    asyncio.run(run())
