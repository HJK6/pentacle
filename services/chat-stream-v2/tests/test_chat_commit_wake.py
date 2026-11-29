"""A durable chat append wakes a generic observer with no connected clients."""

import asyncio
import json

from commit_wake import CommitWake
from ingest import append_ingested_event
from server import Server
from main import assemble_server
from store import Store
from queued_send_now import PREFIX
from test_queued_send_now import GEN, SID, finish, setup


def test_committed_chat_event_wakes_observer_without_clients():
    async def run():
        store = Store(":memory:")
        store.start()
        try:
            server = assemble_server()
            wake = CommitWake()
            server.chat_commit_wake = wake
            await wake.wait(float("inf"))  # Consume boot before appending.
            await store.open_session("fixture", "session", visibility="visible")
            event = {"stream_id": "fixture:session", "provider": "claude", "kind": "ASSIST_TEXT",
                     "text": "one committed event", "timestamp": "2026-01-01T00:00:00Z",
                     "raw": {"jsonl_record_uuid": "one-event", "jsonl_event_index": 0}}

            seq = await append_ingested_event(store, server.broadcast, event, recent_limit=500)
            assert isinstance(seq, int)
            try:
                await asyncio.wait_for(wake.wait(float("inf")), timeout=5)
            except TimeoutError:
                raise AssertionError("one committed chat event did not wake its observer") from None
            [stored] = await store.fetch_session_event_tail("fixture:session", limit=5)
            assert (stored["daemon_seq"], stored["text"]) == (seq, event["text"])
        finally:
            store.stop()

    asyncio.run(run())


def test_chat_commit_runs_queued_send_drain_without_a_periodic_tick(monkeypatch):
    async def run():
        harness = await setup(provider="claude")
        controller = harness.controller
        try:
            key = controller.operation_key(SID, GEN, "selected")
            operation = {"key": key, "stream_id": SID, "generation": GEN,
                         "original_request_id": "selected", "state": "dispatch_claimed",
                         "owner": "stopped-owner", "route": "claude-native"}

            def seed(conn):
                with conn:
                    conn.execute("UPDATE kv SET v=? WHERE k=?", (json.dumps(operation), PREFIX + key))

            await harness.store.submit(seed)
            waiting = asyncio.Event()
            drained = asyncio.Event()
            tick = controller.tick

            def observe_wait(deadline):
                waiting.set()
                return asyncio.timeout_at(deadline)

            async def observe_tick():
                await tick()
                drained.set()

            monkeypatch.setattr("commit_wake.timeout_at", observe_wait)
            monkeypatch.setattr(controller, "tick", observe_tick)
            server = assemble_server()
            server.chat_commit_wake = controller.commit_wake
            controller.start()
            await asyncio.wait_for(waiting.wait(), timeout=5)
            assert not drained.is_set()
            event = {"stream_id": SID, "provider": "claude", "kind": "ASSIST_TEXT",
                     "text": "committed while no clients were connected",
                     "timestamp": "2026-01-01T00:00:00Z",
                     "raw": {"jsonl_record_uuid": "observer-event", "jsonl_event_index": 0}}
            assert await append_ingested_event(harness.store, server.broadcast, event, recent_limit=500)
            await asyncio.wait_for(drained.wait(), timeout=5)
            saved, _ = await controller._record(key)
            assert saved["state"] == "indeterminate"
            assert saved["reason"] == "key_dispatch_crash"
        finally:
            await finish(harness)

    asyncio.run(run())
