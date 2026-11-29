"""A committed row whose live broadcast raised: its stream's subscribers close (1011) and refetch it."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

import server as server_module
from comms import Comms
from event_push import EventPush
from ingest import Ingest, IngestConfig, append_ingested_event
from sessions import Sessions
from main import assemble_server, assemble_sessions
from spawnctl import SpawnCtl
from store import Store
from test_codex_event_tail_restart import _write_rollout
from test_event_push import _Alerts, _ev, _push
from test_send_image import FakeBlobStore, FakeTmux, _att

async def _commit(site, store, sessions, broadcast, tmp_path):
    if site in ("ingest", "event_push"):
        await store.open_session("host-n", "v2-abc", visibility="visible")
        await sessions.refresh()
    if site == "ingest":
        with contextlib.suppress(RuntimeError):
            await append_ingested_event(store, broadcast, _ev(f"u{tmp_path.name}", stream_id="host-n:v2-abc"), recent_limit=500, sessions=sessions)
        return "host-n:v2-abc"
    if site == "event_push":
        ep = EventPush(store, broadcast, _Alerts(), recent_limit=500, sessions=sessions)
        ep._secret = lambda: asyncio.sleep(0, "s3cret")
        await ep.handle_push(_push(ep, [_ev("u1", stream_id="host-n:v2-abc")], host="host-n"))
        return "host-n:v2-abc"
    if site == "send_image":
        await sessions.open("localhost", "img-seat", provider="claude")
        comms = Comms(store, sessions, SpawnCtl(store, sessions, tmux=FakeTmux()), hosts=None, blob_store=FakeBlobStore())
        with contextlib.suppress(RuntimeError):
            await comms.post_self_image(stream_id="localhost:img-seat", raw_attachments=[_att()], caption="c",
                                        request_id="r1", broadcast=broadcast, recent_limit=500)
        return "localhost:img-seat"
    _write_rollout(roll := tmp_path / "rollout.jsonl", range(1))
    await store.open_session("h", "v2-codex", visibility="visible", provider="codex", pane_pid="8123",
                             jsonl_path=str(roll), created_at="2026-09-04T19:00:00Z")
    await sessions.refresh()
    await Ingest(store, sessions, None, broadcast, local_host="h", recent_limit=500,
                 config=IngestConfig(max_events_per_pass=3)).run_pass()
    return "h:v2-codex"


async def _until_sentinel(ws):
    rows = []
    try:
        async with asyncio.timeout(5):
            while (frame := json.loads(await ws.recv())).get("event", {}).get("text") != "sentinel":
                rows += [frame["event"]] if frame.get("type") == "chat.event" else []
    except ConnectionClosed:
        return rows, ws.close_code
    return rows, None


async def _subscriber(daemon, **subscribe):
    ws = await connect(f"ws://127.0.0.1:{daemon.port}")
    assert json.loads(await ws.recv())["type"] == "welcome"
    await ws.send(json.dumps({"type": "hello", "client": "pentacle", "subscribe": {
        "snapshot": False, "include_subagents": True, "events_mode": "full", **subscribe}}))
    assert json.loads(await ws.recv())["type"] == "ready"
    return ws


async def _run(site, tmp_path, *, fail=True, clock=None):
    store = Store(":memory:"); store.start()
    sessions, facts = assemble_sessions(store, local_host="h"), []
    daemon = assemble_server(port=0, store=store, sessions=sessions, local_host="h")
    daemon.error_alerts = type("Sink", (), {"emit": lambda self, fact: asyncio.sleep(0, facts.append(fact))})()
    async def failing(frame):
        if frame.get("type") == "chat.event":
            raise RuntimeError("injected broadcast fault")
        await daemon.broadcast(frame)
    try:
        await daemon.bind()
        subscriber, unrelated = await _subscriber(daemon), await _subscriber(daemon, opened_by_host_ids=["elsewhere"])
        stream_id = await _commit(site, store, sessions, failing if fail else daemon.broadcast, tmp_path)
        sentinel = {"type": "chat.event", "event": {"stream_id": "x:unregistered", "text": "sentinel"}}
        if clock:  # A later subscriber; a different stream fails inside the 60 s bound, then once it passes.
            later = await _subscriber(daemon)
            await _commit("send_image", store, sessions, failing, tmp_path)
            await daemon.broadcast(sentinel)
            kept = await _until_sentinel(later)
            clock[0] += 60
            await _commit(site, store, sessions, failing, tmp_path / "rearmed")
        await daemon.broadcast(sentinel)
        seen = [await _until_sentinel(ws) for ws in (subscriber, unrelated)]
        seen += [kept, await _until_sentinel(later)] if clock else []
        async with connect(f"ws://127.0.0.1:{daemon.port}") as ws:
            await ws.send(json.dumps({"type": "request_stream_events", "stream_id": stream_id, "request_id": "r"}))
            async with asyncio.timeout(5):
                while (frame := json.loads(await ws.recv())).get("request_id") != "r": pass
        return stream_id, seen, frame, facts
    finally:
        await daemon.close()
        store.stop()


@pytest.mark.parametrize("site", ["ingest", "event_push", "send_image", "codex_batch"])
def test_failed_broadcast_after_commit_closes_only_that_streams_subscribers(site, tmp_path, caplog):
    stream_id, ((rows, code), unrelated), refetch, facts = asyncio.run(_run(site, tmp_path))
    assert rows == [] and code == 1011, f"subscriber kept open without the row: {rows=} {code=}"
    assert unrelated == ([], None), "a subscriber that cannot see the stream must stay connected"
    assert [e["stream_id"] for e in refetch["events"]] == [stream_id], refetch
    assert [f.code for f in facts] == ["broadcast_failed"] and any(
        r.levelno == logging.ERROR and stream_id in r.getMessage() for r in caplog.records)


def test_other_stream_failure_within_bound_alerts_without_closing_then_rearms(tmp_path, caplog, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(server_module, "_monotonic", lambda: clock[0])
    _, ((_, code), _, (_, kept_code), (_, rearmed_code)), _, facts = asyncio.run(_run("ingest", tmp_path, clock=clock))
    assert code == 1011 and kept_code is None and rearmed_code == 1011
    assert [f.code for f in facts] == ["broadcast_failed"] * 3
    assert any(r.levelno == logging.ERROR and "localhost:img-seat" in r.getMessage() for r in caplog.records)


def test_normal_broadcast_closes_nothing(tmp_path):
    stream_id, ((rows, code), unrelated), _, facts = asyncio.run(_run("ingest", tmp_path, fail=False))
    assert [r["stream_id"] for r in rows] == [stream_id] and code is None
    assert unrelated == ([], None) and facts == []
