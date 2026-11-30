"""Composite rows whose live broadcast raised after commit: a composite-only subscriber closes (1011) and refetches."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest
import server as server_module
from assistant_composite import AssistantComposite
from assistant_lane_rulings import AssistantLaneRulings
from sessions import Sessions
from main import assemble_server, assemble_sessions
from store import Store
from mirror_fixtures import _file_db_dir, file_db, mirror_fate_agreement  # noqa: F401
from event_push import EventPush
from ingest import Ingest, report_broadcast_failure
from test_assistant_dispatch_turn_final import Harness
from test_assistant_prose_mirror import ASSISTANT, ROOT, _config, _operator_trigger
from test_broadcast_failure_close import _subscriber, _until_sentinel
from test_codex_event_tail_restart import _SESSION_META
from test_event_push import _Alerts, _push
from test_work_lanes import Env

TEXTS = [f"Batch row {i}." for i in range(3)]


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
    route = await h.route("in-2", delivery="failed" if site in ("assistant_mirror", "ingest") else "landed")
    if site == "unanswered":
        landed = json.loads(route["route_json"])["timings"]["landed_at"].replace("Z", "+00:00")
        rulings = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=broadcast))
        with contextlib.suppress(RuntimeError):
            await rulings._mark_unanswered(datetime.fromisoformat(landed).timestamp() + 301)
        return "No reply from"
    await h.dispatch_user(route, "in-2-user")
    h.broadcast = broadcast  # Only its composite mirror fails, or ("ingest") the source send fails first.
    with contextlib.suppress(RuntimeError):
        await h.ingest("ASSIST_TEXT", "Mirrored final.", "in-2-final", final=True)
    return "Mirrored final."


async def _run(site, *, fail=True):
    store = Store(file_db()); store.start()
    root = await store.open_session("fixture-root", "visible", provider="claude", pane_pid="4242", visibility="hidden")
    dispatch = lambda _route: asyncio.sleep(0, {"delivery": "landed"})  # noqa: E731
    config = replace(_config(root["session_generation"]), strict_publication_default=site == "unanswered")
    composite = AssistantComposite(store, config=config, dispatch=dispatch)
    sessions, facts = assemble_sessions(store, local_host="fixture-chat"), []
    daemon = assemble_server(port=0, store=store, sessions=sessions, local_host="fixture-chat")
    daemon.assistant_composite = composite
    daemon.error_alerts = type("Sink", (), {"emit": lambda self, fact: asyncio.sleep(0, facts.append(fact))})()
    async def failing(frame):
        if frame.get("type") == "chat.event" and frame["event"].get("stream_id") == (ROOT if site == "ingest" else ASSISTANT):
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


@pytest.mark.parametrize("site", ["assistant_input", "work_lane", "unanswered", "assistant_mirror", "ingest"])
def test_failed_composite_broadcast_after_commit_closes_composite_subscriber(site):
    text, (rows, code), refetch, facts = asyncio.run(_run(site))
    assert code == 1011 and not any(text in str(r.get("text")) for r in rows), f"kept open without the row: {rows=} {code=}"
    assert any(text in str(e.get("text")) for e in refetch["events"]), refetch
    assert facts and facts[0].stage == site and {f.code for f in facts} == {"broadcast_failed"}


def test_normal_composite_broadcast_closes_nothing():
    text, (rows, code), _, facts = asyncio.run(_run("assistant_mirror", fail=False))
    assert code is None and facts == [] and {r["stream_id"] for r in rows} == {ASSISTANT}
    assert any(text in str(r.get("text")) for r in rows)


def _row(i, *, pushed):
    """One assistant row of a three-row batch, as a rollout line or as a pushed Codex event."""
    stamp = f"2026-09-04T20:0{i}:00.000Z"
    if pushed:
        return {"stream_id": ROOT, "provider": "codex", "session_id": "session-public-1", "source_pane_pid": "4242",
                "kind": "ASSIST_TEXT", "text": TEXTS[i], "timestamp": stamp,
                "raw": {"jsonl_record_uuid": f"batch-{i}", "jsonl_event_index": 0,
                        "source_session_identity": "session-public-1"}}
    return json.dumps({"timestamp": stamp, "type": "response_item", "ordinal": 10 + i, "payload": {
        "type": "message", "id": f"batch-{i}", "role": "assistant",
        "content": [{"type": "output_text", "text": TEXTS[i]}]}})


async def _batch(site, tmp_path, *, fail="mirror"):
    """Every row of one batch mirrors to the composite stream; row 0's mirror send, or row 1's source send, fails."""
    (rollout := tmp_path / "rollout.jsonl").write_text("\n".join([_SESSION_META, *(_row(i, pushed=False) for i in range(3))]) + "\n")
    store = Store(file_db()); store.start()
    root = await store.open_session("fixture-root", "visible", provider="codex", pane_pid="4242",
                                    visibility="hidden", jsonl_path=str(rollout))
    composite = AssistantComposite(store, config=_config(root["session_generation"]),
                                   dispatch=lambda _route: asyncio.sleep(0, {"delivery": "landed"}))
    sessions, facts = assemble_sessions(store, local_host="fixture-chat"), []
    daemon = assemble_server(port=0, store=store, sessions=sessions, local_host="fixture-chat")
    daemon.assistant_composite = composite
    daemon.error_alerts = type("Sink", (), {"emit": lambda self, fact: asyncio.sleep(0, facts.append(fact))})()
    lookups, lookup, parked = [], store.assistant_mirror_event_for_source, asyncio.Event()
    async def counted(source_event_id):
        lookups.append(source_event_id)
        if fail == "lookup" and len(lookups) > 1:
            raise RuntimeError("injected lookup fault")
        if fail == "cancel" and len(lookups) > 1:
            parked.set()
            await asyncio.Event().wait()  # Held until the test cancels the push.
        return await lookup(source_event_id)
    store.assistant_mirror_event_for_source = counted
    fetch = store.assistant_mirror_event
    async def fetched(event_id):  # A mirror the append reported is fetched by id.
        lookups.append(event_id)
        return await fetch(event_id)
    store.assistant_mirror_event = fetched
    if fail in {"lookup", "cancel"}:  # A store that reports no fates: the repair looks the mirrors up by source.
        append = store.append_session_events_lifecycle_cas
        async def unreported(entries, **kwargs):
            kwargs.pop("mirror_fates", None)
            return await append(entries, **kwargs)
        store.append_session_events_lifecycle_cas = unreported
    async def failing(frame):
        event = frame.get("event") or {}
        if frame.get("type") == "chat.event" and ((event.get("stream_id") == ASSISTANT) if fail == "mirror"
                                                  else (event.get("stream_id"), event.get("text")) == (ROOT, TEXTS[1])):
            raise RuntimeError("injected broadcast fault")
        await daemon.broadcast(frame)
    sink = failing if fail else daemon.broadcast
    try:
        await composite.ensure_projection()
        await _operator_trigger(store, composite, session="session-public-1")
        await sessions.refresh()
        await daemon.bind()
        v1 = {"capabilities": {"assistant_composite_v1": True}}
        clients = [await _subscriber(daemon), await _subscriber(daemon, include_subagents=False, **v1)]
        if site == "event_push":
            ep = EventPush(store, sink, _Alerts(), recent_limit=500, sessions=sessions)
            ep._secret = lambda: asyncio.sleep(0, "s3cret")
            push = asyncio.ensure_future(ep.handle_push(_push(ep, [_row(i, pushed=True) for i in range(3)], host="fixture-root")))
        else:
            push = asyncio.ensure_future(Ingest(store, sessions, None, sink, local_host="fixture-root", recent_limit=500).run_pass())
        if fail == "cancel":
            await parked.wait()
            push.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await push
        if fail:  # An unrelated failure inside the same 60 s bound.
            clients.append(await _subscriber(daemon, **v1))
            await report_broadcast_failure(daemon.broadcast, [{"stream_id": "fixture-other:seat"}], "unrelated")
        await daemon.broadcast({"type": "chat.event", "event": {"stream_id": "x:unregistered", "text": "sentinel"}})
        seen, refetch = [await _until_sentinel(ws) for ws in clients], {}
        ws = await _subscriber(daemon, **v1)
        for stream_id in (ROOT, ASSISTANT):
            await ws.send(json.dumps({"type": "request_stream_events", "stream_id": stream_id, "request_id": stream_id}))
            async with asyncio.timeout(5):
                while (frame := json.loads(await ws.recv())).get("request_id") != stream_id: pass
            refetch[stream_id] = [e["text"] for e in frame["events"] if str(e.get("text")).startswith("Batch row")]
        await ws.close()
        return seen, refetch, facts, lookups
    finally:
        await composite.stop()
        await daemon.close()
        store.stop()


@pytest.mark.parametrize("site", ["event_push", "codex_batch"])
def test_batch_mirror_failure_closes_source_and_composite_subscribers_in_one_tick(site, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(server_module, "_monotonic", lambda: 1000.0)
    ((source_rows, source_code), (_, composite_code), (_, later_code)), refetch, facts, _ = asyncio.run(_batch(site, tmp_path))
    assert source_code == composite_code == 1011, f"kept open without rows 1-2: {source_rows=} {source_code=} {composite_code=}"
    assert later_code is None and [f.stage for f in facts] == [site, "unrelated"]
    assert refetch == {ROOT: TEXTS, ASSISTANT: TEXTS}
    assert any(r.levelno == logging.ERROR and "fixture-other:seat" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("site", ["event_push", "codex_batch"])
def test_normal_batch_closes_nothing(site, tmp_path):
    ((source_rows, source_code), (composite_rows, composite_code)), _, facts, lookups = asyncio.run(_batch(site, tmp_path, fail=False))
    assert source_code is None and composite_code is None and facts == [] and len(lookups) == len(TEXTS)
    assert [r["text"] for r in source_rows if r["stream_id"] == ROOT] == TEXTS
    assert [r["text"] for r in composite_rows if r["stream_id"] == ASSISTANT and r["text"] in TEXTS] == TEXTS


@pytest.mark.parametrize("site", ["event_push", "codex_batch"])
def test_batch_source_failure_closes_composite_subscriber_for_unsent_tail_mirrors(site, tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "_monotonic", lambda: 1000.0)
    ((_, source_code), (composite_rows, composite_code), (_, later_code)), refetch, facts, _ = asyncio.run(
        _batch(site, tmp_path, fail="source"))
    assert source_code == composite_code == 1011, f"kept open without rows 1-2: {composite_rows=} {composite_code=}"
    assert later_code is None and [f.stage for f in facts] == [site, "unrelated"]
    assert refetch == {ROOT: TEXTS, ASSISTANT: TEXTS}


@pytest.mark.parametrize("site", ["event_push", "codex_batch"])
def test_batch_source_failure_with_failing_mirror_lookup_still_closes_source_subscriber(site, tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "_monotonic", lambda: 1000.0)
    ((_, source_code), _, (_, later_code)), _, facts, lookups = asyncio.run(_batch(site, tmp_path, fail="lookup"))
    assert source_code == 1011 and later_code is None and [f.stage for f in facts] == [site, "unrelated"]
    assert len(lookups) == 2  # Row 0 on the normal path, then the first tail lookup raised.


@pytest.mark.parametrize("site", ["event_push", "codex_batch"])
def test_batch_source_failure_cancelled_during_mirror_lookup_still_closes_source_subscriber(site, tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "_monotonic", lambda: 1000.0)
    ((_, source_code), _, (_, later_code)), _, facts, _ = asyncio.run(_batch(site, tmp_path, fail="cancel"))
    assert [f.stage for f in facts] == [site, "unrelated"] and source_code == 1011 and later_code is None
