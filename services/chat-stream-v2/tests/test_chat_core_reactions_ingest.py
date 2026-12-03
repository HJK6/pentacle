"""Local transcript ingest names no feature to tell it about an appended row
(D5 reactions P9); `main.py` attaches the reactions.

The chat-path order tests come first. Per local Codex batch: routing, then each
row's `chat.event` and mirror, then the capacity refresh and inventory, then the
offset, exactly as before the move. Inventory fanout stays in core (ruling).
"""

import asyncio
import re
from pathlib import Path

import pytest

import ingest as module
import store_capacity_retry
import usage_accounting
from ingest import _StreamIngest
from test_ingest import FIXTURES, _codex_ingest, _codex_row, _open_store

ROOT = Path(__file__).resolve().parents[1]
ROLLOUT = FIXTURES / "codex_rollout_first_turn.jsonl"
SID = "h:v2-codex"


class _Routing:
    def __init__(self, calls):
        self.calls = calls

    async def observe_claude_event(self, event):
        self.calls.append(("routing", event["kind"]))

    async def observe_context(self, *args, **kwargs):
        return None


class _Inventory:
    def __init__(self, calls):
        self.calls = calls

    async def emit_if_changed(self):
        self.calls.append(("inventory",))


async def _recorded_ingest(store, monkeypatch, calls, state, *, capacity_fail=False):
    from main import attach_ingest_reactions

    async def broadcast(frame):
        calls.append((frame["type"],))
    ingest = _codex_ingest(store, broadcast)
    ingest.routing_integrity = _Routing(calls)
    ingest.inventory_emitter = _Inventory(calls)

    async def mirror(store, broadcast, seq, **kwargs):
        calls.append(("mirror",))
    monkeypatch.setattr(module, "broadcast_assistant_mirror", mirror)

    async def capacity(store, sessions, sid):
        calls.append(("capacity", sid, state.offset))
        if capacity_fail:
            raise RuntimeError("capacity refresh unavailable")
    monkeypatch.setattr(store_capacity_retry, "refresh_after_broadcast", capacity)
    return attach_ingest_reactions(ingest)


def test_codex_batch_reacts_in_chat_path_order(monkeypatch):
    async def go():
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            calls, state = [], _StreamIngest()
            ingest = await _recorded_ingest(store, monkeypatch, calls, state)
            appended = await ingest._ingest_stream(await _codex_row(store, ROLLOUT), state, 500)
            expected_kinds = ("SYSTEM", "SYSTEM", "USER", "THINKING", "TOOL_USE",
                              "TOOL_RESULT", "ASSIST_TEXT", "USER", "USER")
            assert appended == len(expected_kinds)
            routing = [("routing", kind) for kind in expected_kinds]
            frames = [("chat.event",), ("mirror",)] * appended
            assert calls == routing + frames + [("capacity", SID, 0), ("inventory",)]
            assert state.offset > 0, "the offset advances only after every reaction"
        finally:
            store.stop()
    asyncio.run(go())


def test_capacity_raise_holds_the_offset(monkeypatch):
    async def go():
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            calls, state = [], _StreamIngest()
            ingest = await _recorded_ingest(store, monkeypatch, calls, state, capacity_fail=True)
            assert await ingest._ingest_stream(await _codex_row(store, ROLLOUT), state, 500) == 0
            assert ("capacity", SID, 0) in calls and ("inventory",) not in calls
            assert state.offset == 0 and state.checkpoint_hold == "projection_publication"
        finally:
            store.stop()
    asyncio.run(go())


class _Store:
    def __init__(self, row):
        self.row = row

    async def fetch_session(self, host, name):
        return self.row


class _Alerts:
    def __init__(self, ref):
        self.ref, self.facts = ref, []

    async def error(self, fact):
        self.facts.append(fact)
        return self.ref


@pytest.mark.parametrize("ref", ["fact-ref", None])
def test_identity_alert_ref_drives_the_incident_id(monkeypatch, ref):
    from main import attach_ingest_reactions

    binding = {"generation": "g1", "pane_pid": "8123"}
    row = {"stream_id": "h:v2-root", "host": "h", "session_name": "v2-root", "status": "open",
           "session_generation": "g1", "observer_binding": binding, "pane_pid": "8123"}
    monkeypatch.setattr(module, "pid_alive", lambda pid: True)
    clock = [0.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    ingest = _codex_ingest(_Store(row))
    ingest.alerts = _Alerts(ref)
    attach_ingest_reactions(ingest)
    state = _StreamIngest()
    observation = {"start": "", "reason": "proof_unavailable"}

    async def go():
        for now in (0.0, 5.0, 20.0):  # the third attempt, 10s on, raises the incident
            clock[0] = now
            await ingest._record_identity_blocked(row, state, observation, completed_attempt=True)
    asyncio.run(go())
    [fact] = ingest.alerts.facts
    assert (fact.family, fact.code, fact.stage) == ("integrity", "ingest_identity_blocked", "proof_unavailable")
    assert fact.episode_id.startswith("ingest_identity_blocked:")
    assert state.identity_incident_id == (fact.episode_id if ref else None)


def test_provenance_align_runs_before_the_checkpoint(monkeypatch):
    from main import attach_ingest_reactions

    class Sink:
        async def admit(self, host, payload):
            return {}

    async def go():
        store = _open_store()
        try:
            await store.open_session("h", "v2-codex", visibility="visible", pane_pid="8123")
            order, state = [], _StreamIngest()
            ingest = attach_ingest_reactions(_codex_ingest(store))
            ingest.provenance = Sink()
            real = usage_accounting.native_provenance

            def native_provenance(provider, records, **kwargs):
                order.append(("provenance", len(records)))
                return real(provider, records, **kwargs)
            monkeypatch.setattr(usage_accounting, "native_provenance", native_provenance)
            finish = ingest._finish_position

            async def finish_position(row, st):
                order.append(("checkpoint", st.offset))
                await finish(row, st)
            ingest._finish_position = finish_position
            assert await ingest._ingest_stream(await _codex_row(store, ROLLOUT), state, 1) == 1
            # The whole span is recorded, then the capped pass realigns to its consumed prefix.
            [(first, span), (realign, consumed), (last, offset)] = order
            assert (first, realign, last) == ("provenance", "provenance", "checkpoint")
            assert 0 < consumed < span and offset > 0
        finally:
            store.stop()
    asyncio.run(go())


MOVED = {
    "from usage_accounting import native_provenance": "IngestHooks.on_provenance",
    "import ErrorFact": "main.attach_ingest_reactions builds the identity fact",
    r"ErrorFact\(": "main.attach_ingest_reactions",
    r"\.alerts\.(emit|record|error)\(": "main.attach_ingest_reactions",
    r"native_provenance\(provider, consumed": "IngestHooks.on_span_partly_consumed",
    r"refresh_after_broadcast": "IngestHooks.on_batch_broadcast",
}


def test_ingest_names_no_moved_reaction():
    source = (ROOT / "ingest.py").read_text()
    hits = [f"ingest.py:{number}: {line.strip()}" for number, line in enumerate(source.splitlines(), 1)
            if any(re.search(pattern, line) for pattern in MOVED)]
    assert hits == []
