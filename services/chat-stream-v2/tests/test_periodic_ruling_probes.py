"""Periodic probes and the inline unfreeze path through the real ruling service."""
import asyncio
import json
import sqlite3
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import assistant_lane_rulings as rulings_module
import store_host_transfer
import test_advisor_sessions
from assistant_composite import AssistantComposite
from assistant_lane_rulings import AssistantLaneRulings
from store import FeatureReadTimeout, Store
from test_assistant_dispatch_turn_final import Harness
from test_assistant_lane_rulings_loop import ManualTimeouts
from test_assistant_prose_mirror import ASSISTANT, ROOT, _config

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ruling_spec_root")]
OUTCOMES = ["no", "yes", sqlite3.OperationalError, FeatureReadTimeout]


class RecordingStore(Store):
    def __init__(self, path):
        super().__init__(str(path))
        self.reads, self.writes, self.locks = [], [], ()
        self.failure = None

    async def submit(self, fn, **kwargs):
        self.writes.append(fn.__qualname__)
        return await super().submit(fn, **kwargs)

    async def read_feature(self, fn, **kwargs):
        assert not any(lock.locked() for lock in self.locks)
        name = fn.__qualname__
        self.reads.append(name)
        if self.failure and name.startswith(self.failure[0]):
            raise self.failure[1]("injected reader failure")
        return await super().read_feature(fn, **kwargs)


async def periodic_pass(rulings, monkeypatch):
    timeouts = ManualTimeouts()
    monkeypatch.setattr(rulings_module, "asyncio", timeouts)
    rulings._wake.set()
    worker = asyncio.create_task(rulings._run())
    try:
        await timeouts.next_wait()
        await timeouts.next_wait()
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_periodic_advisor_probe_gates_writer_work(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(test_advisor_sessions, "Store", lambda _: RecordingStore(tmp_path / "advisor.db"))
    async with test_advisor_sessions.session_rig(monkeypatch) as h:
        stage = "AdvisorSessions.tick."
        if outcome != "no":
            await h.request("candidate")
        h.store.locks = (h.r.advisor_sessions.lock, h.r._authority_lock, h.server.sessions.assistant.authority_lock)
        if isinstance(outcome, type):
            h.store.failure = (stage, outcome)
        h.store.writes.clear()
        await periodic_pass(h.r, monkeypatch)
        assert sum(name.startswith(stage) for name in h.store.reads) == 1
        assert any(name.startswith(stage) for name in h.store.writes) == (outcome != "no")
        assert bool(h.r.advisor_sessions.tasks) == (outcome != "no")


@pytest.mark.parametrize("outcome", [*OUTCOMES, "published"])
async def test_periodic_marker_probe_gates_writer_and_rechecks_candidate(tmp_path, monkeypatch, outcome):
    store = RecordingStore(tmp_path / "marker.db")
    store.start()
    composite = None
    try:
        root = await store.open_session("fixture-root", "visible", provider="claude", pane_pid="4242")

        async def dispatch(_route):
            return {"delivery": "landed"}

        config = replace(_config(root["session_generation"]), strict_publication_default=True)
        composite = AssistantComposite(store, config=config, dispatch=dispatch)
        await composite.ensure_projection()
        h = Harness(store, composite, root["session_generation"])
        route = await h.route("marker-candidate")
        await h.dispatch_user(route, "fixture-user")
        landed = datetime.fromisoformat(json.loads(route["route_json"])["timings"]["landed_at"])
        clock = Mock(wraps=rulings_module.time)
        clock.time.return_value = landed.timestamp() + (299 if outcome == "no" else 301)
        monkeypatch.setattr(rulings_module, "time", clock)
        rulings = AssistantLaneRulings(SimpleNamespace(store=store, assistant_composite=composite, broadcast=None))
        monkeypatch.setattr(rulings.advisor_sessions, "tick", AsyncMock(return_value=False))
        stage = "AssistantLaneRulings._mark_unanswered."
        if isinstance(outcome, type):
            store.failure = (stage, outcome)
        if outcome == "published":
            reader = store.read_feature

            async def publish_after_probe(fn):
                assert await reader(fn) is True
                await composite.publish({"request_id": "publish:" + route["dispatch_id"],
                    "composite_stream_id": ASSISTANT, "dispatch_id": route["dispatch_id"],
                    "reply_to_message_id": "marker-candidate", "publish_kind": "prose",
                    "response_state": "final", "message": "Published"}, actor_stream_id=ROOT)
                return True

            monkeypatch.setattr(store, "read_feature", publish_after_probe)
        store.writes.clear()
        await periodic_pass(rulings, monkeypatch)
        assert sum(name.startswith(stage) for name in store.reads) == 1
        assert any(name.startswith(stage) for name in store.writes) == (outcome != "no")
        markers = [event for event in await h.answers() if event["publish_kind"] == "unanswered"]
        assert len(markers) == (0 if outcome in ("no", "published") else 1)
    finally:
        if composite is not None:
            await composite.stop()
        store.stop()


async def test_unfreeze_awaits_writer_tick_under_actor_lock_after_idle_periodic_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(test_advisor_sessions, "Store", lambda _: RecordingStore(tmp_path / "unfreeze.db"))
    async with test_advisor_sessions.session_rig(monkeypatch) as h:
        h.store.writes.clear()
        await periodic_pass(h.r, monkeypatch)
        assert len(h.store.reads) == 2
        assert not any(name.startswith(("AdvisorSessions.tick.", "AssistantLaneRulings._mark_unanswered."))
                       for name in h.store.writes)
        actor = (h.server.assistant_composite.config.direct_primary_stream_id, h.root["session_generation"])
        lock = h.server.host_transfer.actor_lock(actor)
        reader = AsyncMock(side_effect=AssertionError("feature read during unfreeze"))
        monkeypatch.setattr(h.store, "read_feature", reader)
        h.server.spawnctl.clear_spawn_freeze = AsyncMock(return_value={"type": "spawn.unfreeze.ok"})
        h.store.writes.clear()
        async with lock:
            reset = store_host_transfer.actor_context.set(actor)
            try:
                reply = await h.server._on_spawn_unfreeze({"host": "fixture-chat"})
            finally:
                store_host_transfer.actor_context.reset(reset)
        assert reply == {"type": "spawn.unfreeze.ok"}
        assert any(name.startswith("AssistantLaneRulings.tick.") for name in h.store.writes)
        reader.assert_not_awaited()
