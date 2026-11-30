"""The event.push sink names no feature to tell it about an appended row
(D5 reactions P7); `main.py` attaches the reactions.

The chat-path order tests come first: per push, presence, routing, `chat.event`,
mirror, capacity, inventory, then the ack, exactly as before the move.
"""

import re
from pathlib import Path

import pytest

import event_push
import store_capacity_retry
from main import assemble_sessions
from store import Store
from test_event_push import CURRENT_CODEX_ROLLOUT, _proven_codex_ev, _push as _host_push, _run, _sink

ROOT = Path(__file__).resolve().parents[1]
HOST = "hostx"
SID = f"{HOST}:v2-codex-live"


def _push(ep, events):
    return _host_push(ep, events, host=HOST)


class _Presence:
    def __init__(self, calls):
        self.calls = calls

    def record_admitted_activity(self, stream_id, *, generation, now_ms):
        self.calls.append(("presence", stream_id))


class _Routing:
    def __init__(self, calls, fail=False):
        self.calls, self.fail = calls, fail

    async def observe_claude_event(self, event):
        self.calls.append(("routing", event["stream_id"]))
        if self.fail:
            raise RuntimeError("observer unavailable")


class _Inventory:
    def __init__(self, calls, fail=False):
        self.calls, self.fail = calls, fail

    async def emit_if_changed(self):
        self.calls.append(("inventory",))
        if self.fail:
            raise RuntimeError("fanout unavailable")


async def _recorded_sink(store, monkeypatch, calls, *, routing_fail=False, inventory_fail=False):
    from main import attach_event_push_reactions

    await store.open_session(HOST, "v2-codex-live", visibility="visible", provider="codex", pane_pid="8123")
    sessions = assemble_sessions(store, local_host=HOST)
    ep, _casts, _alerts = _sink(store, sessions=sessions, presence=_Presence(calls),
                                routing_integrity=_Routing(calls, routing_fail))
    ep.inventory_emitter = _Inventory(calls, inventory_fail)

    async def broadcast(frame):
        calls.append((frame["type"],))
    ep.broadcast = broadcast

    async def mirror(store, broadcast, seq, **kwargs):
        calls.append(("mirror", seq is not None))
    monkeypatch.setattr(event_push, "broadcast_assistant_mirror", mirror)

    async def capacity(store, sessions, sid):
        calls.append(("capacity", sid))
    monkeypatch.setattr(store_capacity_retry, "refresh_after_broadcast", capacity)
    return attach_event_push_reactions(ep)


def test_admitted_row_reacts_in_chat_path_order(monkeypatch):
    async def go():
        store = Store(":memory:"); store.start()
        try:
            calls = []
            ep = await _recorded_sink(store, monkeypatch, calls)
            result = await ep.handle_push(_push(ep, [_proven_codex_ev(CURRENT_CODEX_ROLLOUT, 1, stream_id=SID)]))
            assert result["type"] == "event.push.ok" and result["inserted"] == 1
            assert calls == [("presence", SID), ("routing", SID), ("chat.event",), ("mirror", True),
                             ("capacity", SID), ("inventory",)]
        finally:
            store.stop()
    _run(go())


def test_replayed_and_dropped_rows_reach_only_what_base_reached(monkeypatch):
    async def go():
        store = Store(":memory:"); store.start()
        try:
            calls = []
            ep = await _recorded_sink(store, monkeypatch, calls)
            row = _proven_codex_ev(CURRENT_CODEX_ROLLOUT, 1, stream_id=SID)
            await ep.handle_push(_push(ep, [row]))
            calls.clear()
            # A replay (seq None): no presence, frame, mirror or inventory. As on
            # base, the routing observer still sees it and the lifecycle stream's
            # capacity projection is still refreshed.
            replay = await ep.handle_push(_push(ep, [row]))
            assert replay["type"] == "event.push.ok" and replay["inserted"] == 0
            assert calls == [("routing", SID), ("capacity", SID)]
            calls.clear()
            # An admission drop never reaches a reaction.
            dropped = await ep.handle_push(_push(ep, [
                _proven_codex_ev(CURRENT_CODEX_ROLLOUT, 2, stream_id=f"{HOST}:v2-unknown", pane_pid="7001")]))
            assert dropped["type"] == "event.push.ok" and dropped["dropped"]
            assert calls == []
        finally:
            store.stop()
    _run(go())


def test_routing_raise_is_logged_and_the_push_still_acks(monkeypatch, caplog):
    async def go():
        store = Store(":memory:"); store.start()
        try:
            calls = []
            ep = await _recorded_sink(store, monkeypatch, calls, routing_fail=True)
            result = await ep.handle_push(_push(ep, [_proven_codex_ev(CURRENT_CODEX_ROLLOUT, 1, stream_id=SID)]))
            assert result["type"] == "event.push.ok" and result["inserted"] == 1
            assert ("chat.event",) in calls and calls[-1] == ("inventory",)
            assert any("observation failed" in r.getMessage() for r in caplog.records)
        finally:
            store.stop()
    _run(go())


def test_inventory_raise_returns_ingest_failed(monkeypatch):
    async def go():
        store = Store(":memory:"); store.start()
        try:
            calls = []
            ep = await _recorded_sink(store, monkeypatch, calls, inventory_fail=True)
            result = await ep.handle_push(_push(ep, [_proven_codex_ev(CURRENT_CODEX_ROLLOUT, 1, stream_id=SID)]))
            assert result.get("error") == "ingest_failed" or result.get("code") == "ingest_failed", result
        finally:
            store.stop()
    _run(go())


#: Per chat-core file, the reaction calls that moved to assembly.
MOVED = {
    "event_push.py": (r"record_admitted_activity", r"routing_integrity\.observe_claude_event",
                      r"refresh_after_broadcast", r"_error_rows", r"\.alerts\.(emit|record|error)\("),
}


def test_event_push_core_names_no_moved_reaction():
    found = [f"{name}:{number}: {line.strip()}"
             for name, patterns in MOVED.items()
             for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
             if any(re.search(pattern, line) for pattern in patterns)]
    assert found == []
