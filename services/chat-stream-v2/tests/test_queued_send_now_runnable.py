"""The drain reads only runnable Queued Send now rows through a partial index."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import queued_send_now
from queued_send_now import PREFIX, TERMINAL
from store import Store
from test_queued_send_now import GEN, SID, finish, setup
from test_queued_send_now_wake import track_scans


def base_filter(values):
    # The pre-index Python filter, kept verbatim as the parity oracle.
    return [v for v in values if v["state"] not in TERMINAL | {"queued"}
            or (v["state"] == "indeterminate" and v.get("reason") in {"key_dispatch_uncertain", "key_dispatch_crash"})]


def row(key, state=None, *, stream_id='fixture:gone', **extra):
    value = {'key': key, 'stream_id': stream_id, 'generation': GEN, 'next_retry_at': 0, **extra}
    return value if state is None else {**value, 'state': state}


async def seed(h, rows, raw=()):
    def operation(conn):
        with conn:
            conn.executemany('INSERT INTO kv(k,v) VALUES(?,?)', [(PREFIX + v['key'], json.dumps(v)) for v in rows] + list(raw))
    await h.store.submit(operation)


def test_drain_matches_base_filter_decodes_only_runnable_rows_and_uses_indexes(monkeypatch):
    async def run():
        h = await setup()
        probe, submit, read_feature, loads = {'loads': 0, 'sql': []}, h.store.submit, h.store.read_feature, json.loads

        def counting(text):
            probe['loads'] += 1
            return loads(text)

        def tracked(runner):
            async def run_traced(operation, **kwargs):
                def traced(conn):
                    conn.set_trace_callback(lambda sql: probe['sql'].append((operation.__name__, sql)))
                    before = probe['loads']
                    try:
                        return operation(conn)
                    finally:
                        conn.set_trace_callback(None)
                        probe[operation.__name__] = probe['loads'] - before
                result = await runner(traced, **kwargs)
                probe[operation.__name__ + '_rows'] = result
                return result
            return run_traced

        async def plan(name):
            sql = next(s for n, s in probe['sql'] if n == name and 'FROM kv' in s and 'k=' not in s)
            return await submit(lambda conn: [r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql)])

        monkeypatch.setattr(queued_send_now, 'json', SimpleNamespace(loads=counting, dumps=json.dumps))
        monkeypatch.setattr(h.store, 'submit', tracked(submit))
        monkeypatch.setattr(h.store, 'read_feature', tracked(read_feature))
        try:
            rows = [row(f's-{state}', state) for state in (
                'queued', 'dispatch_claimed', 'wait_interrupt', 'continue_claimed', 'continue_retry_wait',
                'continue_pending_proof', 'completed', 'cancelled', 'future_state')]
            rows += [row(f'i-{reason}', 'indeterminate', **({'reason': reason} if reason else {}))
                     for reason in ('key_dispatch_uncertain', 'key_dispatch_crash', 'continue_not_landed', None)]
            history = [row(f'old{i}', state) for i, state in enumerate(('queued', 'completed', 'cancelled') * 10)]
            # No writer stores a row without a state; it is excluded, not a drain failure.
            await seed(h, rows + history + [row('no-state')], [('other.ns', json.dumps({'state': 'dispatch_claimed'}))])
            await h.controller.tick()
            expected = sorted(v['key'] for v in base_filter(rows))
            assert sorted(v['key'] for v in probe['pending_rows']) == expected
            assert probe['pending'] == len(expected)
            details = await plan('pending')
            assert any('USING INDEX idx_kv_queued_send_now_runnable' in d for d in details) and 'SCAN kv' not in details, details
            await h.controller.cancel_locked(SID, GEN)
            assert (await plan('operation'))[0].startswith('SEARCH kv USING INDEX sqlite_autoindex_kv_1')
        finally:
            await finish(h)

    asyncio.run(run())


def test_existing_kv_with_non_json_values_opens_and_builds_the_index(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)')
        conn.executemany('INSERT INTO kv VALUES(?,?)', [('plain-legacy', 'not json'), (PREFIX + 'legacy', 'not json')])

    async def run():
        store = Store(str(path))
        store.start()
        try:
            await store.put('plain-key', 'not json')
            assert (await store.get('plain-key'), await store.get('plain-legacy')) == ('not json', 'not json')
        finally:
            store.stop()

    asyncio.run(run())
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_kv_queued_send_now_runnable'").fetchone()


def test_retry_horizon_is_the_minimum_beyond_the_first_eight(monkeypatch):
    async def run():
        h = await setup()
        submitted = track_scans(h, monkeypatch)
        try:
            await seed(h, [row(f'r{i}', 'continue_retry_wait', stream_id=SID, next_retry_at=h.now + 100)
                           for i in range(9)] + [row('r9', 'continue_retry_wait', next_retry_at=h.now + 7)])
            await h.controller.tick()
            submitted.clear()
            h.now += 6
            await h.controller.tick()
            assert submitted == []
            h.now += 1
            await h.controller.tick()
            assert submitted[0] == 'pending'
        finally:
            await finish(h)

    asyncio.run(run())


def test_legacy_codex_retry_rows_are_cancelled_once_and_never_send(monkeypatch):
    async def run():
        h = await setup()
        submitted = track_scans(h, monkeypatch)
        try:
            await h.store.open_session('fixture', 'retired', provider='codex', session_generation=GEN)
            samples = [
                row('provider-only', 'continue_retry_wait', provider='codex'),
                row('route-only', 'continue_retry_wait', route='codex-continue'),
                row('history-only', 'continue_retry_wait', stream_id='fixture:retired'),
            ]
            await seed(h, samples)
            submitted.clear()
            await h.controller.tick()
            await h.controller.tick()
            assert submitted.count('operation') == 1
            for sample in samples:
                saved, _ = await h.controller._record(sample['key'])
                assert saved['state'] == 'cancelled'
                assert saved['reason'] == 'codex_send_now_retired'
            assert h.tmux.keys == h.tmux.pastes == []
        finally:
            await finish(h)

    asyncio.run(run())
