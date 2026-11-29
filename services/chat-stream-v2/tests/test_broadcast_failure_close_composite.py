"""Composite rows whose live broadcast raised after commit: a composite-only subscriber closes (1011) and refetches."""
from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest
import server as server_module
from assistant_composite import AssistantComposite
from assistant_lane_rulings import AssistantLaneRulings
from sessions import Sessions
from store import Store
from test_assistant_dispatch_turn_final import Harness
from test_assistant_prose_mirror import ASSISTANT, _config
from test_broadcast_failure_close import _subscriber, _until_sentinel
from test_work_lanes import Env


async def _commit(site, h, broadcast):
    if site == "assistant_input":
        h.composite.broadcast = broadcast
        with contextlib.suppress(RuntimeError):
            await h.composite.accept_input({"message": "Operator question", "msg_id": "in-1", "request_id": "in-1"},
                                           operator_principal="operator:fixture")
        return "Operator question"
    if site == "work_lane":
        env = Env(h.store, h.composite, h.generation)
        lane = (await env.adopt(state="paused", lead=False, owner="operator"))["lane"]
        h.composite.broadcast = broadcast
        with contextlib.suppress(RuntimeError):
            await env.op("set_state", {"to": "blocked", "blocker": "Need keys", "reason": "Test override",
                                       "next_action": "Resume after the keys arrive"},
                         lane=lane["lane_id"], version=lane["version"])
        return "Need keys"
    route = await h.route("in-2", delivery="failed" if site == "assistant_mirror" else "landed")
    if site == "unanswered":
        landed = json.loads(route["route_json"])["timings"]["landed_at"].replace("Z", "+00:00")
        rulings = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=broadcast))
        with contextlib.suppress(RuntimeError):
            await rulings._mark_unanswered(datetime.fromisoformat(landed).timestamp() + 301)
        return "No reply from"
    await h.dispatch_user(route, "in-2-user")
    h.broadcast = broadcast  # The source row broadcasts; only its composite mirror fails.
    with contextlib.suppress(RuntimeError):
        await h.ingest("ASSIST_TEXT", "Mirrored final.", "in-2-final", final=True)
    return "Mirrored final."


async def _run(site, *, fail=True):
    store = Store(":memory:"); store.start()
    root = await store.open_session("fixture-root", "visible", provider="claude", pane_pid="4242", visibility="hidden")
    dispatch = lambda _route: asyncio.sleep(0, {"delivery": "landed"})  # noqa: E731
    config = replace(_config(root["session_generation"]), strict_publication_default=site == "unanswered")
    composite = AssistantComposite(store, config=config, dispatch=dispatch)
    sessions, facts = Sessions(store, local_host="fixture-chat"), []
    daemon = server_module.Server(port=0, store=store, sessions=sessions, local_host="fixture-chat")
    daemon.assistant_composite = composite
    daemon.error_alerts = type("Sink", (), {"emit": lambda self, fact: asyncio.sleep(0, facts.append(fact))})()
    async def failing(frame):
        if frame.get("type") == "chat.event" and frame["event"].get("stream_id") == ASSISTANT:
            raise RuntimeError("injected broadcast fault")
        await daemon.broadcast(frame)
    try:
        await composite.ensure_projection()
        await sessions.refresh()
        await daemon.bind()
        composite_v1 = {"capabilities": {"assistant_composite_v1": True}}
        client = await _subscriber(daemon, include_subagents=False, **composite_v1)  # Not its hidden source.
        text = await _commit(site, Harness(store, composite, root["session_generation"]),
                             failing if fail else daemon.broadcast)
        await daemon.broadcast({"type": "chat.event", "event": {"stream_id": "x:unregistered", "text": "sentinel"}})
        seen = await _until_sentinel(client)
        ws = await _subscriber(daemon, **composite_v1)
        await ws.send(json.dumps({"type": "request_stream_events", "stream_id": ASSISTANT, "request_id": "r"}))
        async with asyncio.timeout(5):
            while (frame := json.loads(await ws.recv())).get("request_id") != "r": pass
        await ws.close()
        return text, seen, frame, facts
    finally:
        await composite.stop()
        await daemon.close()
        store.stop()


@pytest.mark.parametrize("site", ["assistant_input", "work_lane", "unanswered", "assistant_mirror"])
def test_failed_composite_broadcast_after_commit_closes_composite_subscriber(site):
    text, (rows, code), refetch, facts = asyncio.run(_run(site))
    assert code == 1011 and not any(text in str(r.get("text")) for r in rows), f"kept open without the row: {rows=} {code=}"
    assert any(text in str(e.get("text")) for e in refetch["events"]), refetch
    assert facts and facts[0].stage == site and {f.code for f in facts} == {"broadcast_failed"}


def test_normal_composite_broadcast_closes_nothing():
    text, (rows, code), _, facts = asyncio.run(_run("assistant_mirror", fail=False))
    assert code is None and facts == [] and {r["stream_id"] for r in rows} == {ASSISTANT}
    assert any(text in str(r.get("text")) for r in rows)
