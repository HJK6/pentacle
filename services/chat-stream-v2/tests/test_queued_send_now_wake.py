"""Drive the reconciler callback against a real Store and a fake clock."""
import asyncio
import json

from queued_send_now import PREFIX, QueuedSendNow
from test_queued_send_now import GEN, Harness, SID, finish, setup


def track_scans(h, monkeypatch):
    submitted = []
    submit, read_feature = h.store.submit, h.store.read_feature

    async def tracked(operation, **kwargs):
        submitted.append(operation.__name__)
        return await submit(operation, **kwargs)

    async def tracked_read(operation, **kwargs):
        submitted.append(operation.__name__)
        return await read_feature(operation, **kwargs)

    monkeypatch.setattr(h.store, 'submit', tracked)
    monkeypatch.setattr(h.store, 'read_feature', tracked_read)
    h.controller.clock = lambda: h.now
    return submitted


def test_idle_ticks_skip_store_after_first_tick(monkeypatch, tmp_path):
    async def run():
        h = Harness(tmp_path / 'sessions.db')
        h.controller = QueuedSendNow(h.store, h.sessions, h.comms, h.tmux)
        submitted = track_scans(h, monkeypatch)
        try:
            await h.controller.tick()
            assert submitted == ['retire_codex', 'pending']
            h.now += 1
            await h.controller.tick()
            assert submitted == ['retire_codex', 'pending']
        finally:
            await finish(h)

    asyncio.run(run())


def test_idle_hour_scans_at_most_120_times(monkeypatch, tmp_path):
    async def run():
        h = Harness(tmp_path / 'sessions.db')
        h.controller = QueuedSendNow(h.store, h.sessions, h.comms, h.tmux)
        submitted = track_scans(h, monkeypatch)
        try:
            for _ in range(3600):
                await h.controller.tick()
                h.now += 1
            assert submitted.count('pending') <= 120
        finally:
            await finish(h)

    asyncio.run(run())


def test_bind_queued_receipt_wakes_the_next_tick(monkeypatch):
    async def run():
        h = await setup()
        submitted = track_scans(h, monkeypatch)
        try:
            await h.controller.tick()
            submitted.clear()
            h.now += 1
            _, created = await h.controller.bind_receipt_locked(SID, GEN, 'another', 'another-receipt')
            assert created
            await h.controller.tick()
            assert submitted.count('pending') == 1
            await h.controller.tick()
            assert submitted.count('pending') == 1
        finally:
            await finish(h)

    asyncio.run(run())


def test_fallback_finds_foreign_dispatch_claim_without_a_wake(monkeypatch):
    async def run():
        h = await setup(provider='claude')
        submitted = track_scans(h, monkeypatch)
        try:
            await h.controller.tick()
            key = h.controller.operation_key(SID, GEN, 'selected')
            operation = {'key': key, 'stream_id': SID, 'generation': GEN,
                         'original_request_id': 'selected', 'state': 'dispatch_claimed',
                         'owner': 'stopped-owner', 'route': 'claude-native'}

            def external_write(conn):
                with conn:
                    conn.execute('UPDATE kv SET v=? WHERE k=?', (json.dumps(operation), PREFIX + key))

            await h.store.submit(external_write)
            submitted.clear()
            h.now += 29
            await h.controller.tick()
            assert submitted == []
            h.now += 1
            await h.controller.tick()
            saved, _ = await h.controller._record(key)
            assert saved['state'] == 'indeterminate'
            assert saved['reason'] == 'key_dispatch_crash'
        finally:
            await finish(h)

    asyncio.run(run())
