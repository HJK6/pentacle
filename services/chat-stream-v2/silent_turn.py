"""Conservative later-turn silence detection and its durable parent notice."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
import time
from typing import Any, Iterable


STALL_AFTER_S = 600.0
MAX_CAPTURE_GAP_S = 120.0
EVENT_TAIL_LIMIT = 512
NOTICE_KIND = "silent_turn_stalled"


@dataclass(frozen=True)
class TurnEvidence:
    state: str
    input_id: str = ""
    turn_id: str = ""
    progress_id: str = ""
    native_session_id: str = ""


def _raw(event: dict[str, Any]) -> dict[str, Any]:
    value = event.get("raw")
    return value if isinstance(value, dict) else {}


def _turn_id(event: dict[str, Any]) -> str:
    value = _raw(event).get("turn_id")
    return str(value).strip() if isinstance(value, str) else ""


def _native_session_id(event: dict[str, Any]) -> str:
    raw = _raw(event)
    value = raw.get("source_session_identity") or raw.get("session_id") or event.get("session_id")
    return str(value).strip() if isinstance(value, str) else ""


def _input_origin(event: dict[str, Any]) -> str:
    raw = _raw(event)
    if raw.get("daemon_notice") is True:
        return "service"
    provenance = raw.get("input_provenance")
    if not isinstance(provenance, dict) or provenance.get("verified") is not True:
        return "unknown"
    kind = provenance.get("kind")
    if kind == "service":
        return "service"
    if kind in {"operator", "peer"}:
        return "admitted"
    return "unknown"


def _claude_uuid(event: dict[str, Any]) -> str:
    raw = _raw(event)
    value = raw.get("jsonl_record_uuid") or raw.get("uuid")
    return str(value).strip() if isinstance(value, str) else ""


def _terminal(event: dict[str, Any]) -> bool:
    raw = _raw(event)
    if raw.get("native_turn_state") in {"task_complete", "turn_aborted"}:
        return True
    return raw.get("stop_reason") in {"end_turn", "max_tokens", "stop_sequence"}


def _progress(event: dict[str, Any]) -> bool:
    return str(event.get("kind") or "").upper() in {
        "ASSIST_TEXT", "THINKING", "TOOL_USE", "TOOL_RESULT",
    }


def pending_turn(
    events: Iterable[dict[str, Any]], *, limit: int = EVENT_TAIL_LIMIT,
    provider: str | None = None,
) -> TurnEvidence:
    """Find one admitted, ordered unfinished turn on one native session chain."""
    rows = list(events)
    if limit <= 0:
        return TurnEvidence("unknown")
    truncated = len(rows) > limit
    if truncated:
        rows = rows[-limit:]
        first = rows[0] if rows and isinstance(rows[0], dict) else {}
        first_kind = str(first.get("kind") or "").upper()
        first_raw = _raw(first)
        inferred_provider = str(provider or first.get("provider") or first_raw.get("provider") or "").lower()
        boundary_input = first_kind in {"USER", "TELL"} and _input_origin(first) == "admitted"
        boundary_terminal = _terminal(first) and bool(_native_session_id(first)) and (
            inferred_provider != "codex" or bool(_turn_id(first))
        )
        if not (boundary_input or boundary_terminal):
            return TurnEvidence("unknown")
    previous = 0
    for event in rows:
        seq = event.get("daemon_seq") if isinstance(event, dict) else None
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= previous:
            return TurnEvidence("unknown")
        previous = seq

    pending: dict[str, Any] | None = None
    progress_id = ""
    for event in rows:
        if not isinstance(event, dict):
            return TurnEvidence("unknown")
        kind = str(event.get("kind") or "").upper()
        seq = str(event["daemon_seq"])
        raw = _raw(event)
        native_state = raw.get("native_turn_state")
        turn_id = _turn_id(event)
        observed_provider = str(event.get("provider") or raw.get("provider") or "").lower()
        event_provider = str(provider or observed_provider).lower()
        if provider and observed_provider and observed_provider != provider.lower():
            return TurnEvidence("unknown")
        if event_provider == "claude" and raw.get("is_sidechain") is True:
            continue
        if kind in {"USER", "TELL"}:
            origin = _input_origin(event)
            if origin == "service":
                if pending is not None:
                    return TurnEvidence("unknown")
                continue
            if origin != "admitted":
                return TurnEvidence("unknown")
            if pending is not None:
                return TurnEvidence("unknown")
            session_id = _native_session_id(event)
            if not session_id:
                return TurnEvidence("unknown")
            chain: set[str] = set()
            if event_provider == "claude":
                if raw.get("is_sidechain") is not False:
                    return TurnEvidence("unknown")
                record_id = _claude_uuid(event)
                if not record_id:
                    return TurnEvidence("unknown")
                chain.add(record_id)
            pending = {
                "input_id": seq, "turn_id": "", "session_id": session_id,
                "chain": chain, "provider": event_provider,
            }
            progress_id = seq
            continue
        if pending is None:
            continue
        if not (_terminal(event) or _progress(event) or native_state == "task_started"):
            continue
        session_id = _native_session_id(event)
        if not session_id or session_id != pending["session_id"]:
            return TurnEvidence("unknown")
        if pending["provider"] == "claude":
            if raw.get("is_sidechain") is not False:
                return TurnEvidence("unknown")
            record_id = _claude_uuid(event)
            parent_id = raw.get("parent_uuid")
            if (not record_id or not isinstance(parent_id, str) or not parent_id
                    or parent_id not in pending["chain"]):
                return TurnEvidence("unknown")
            pending["chain"].add(record_id)
        if native_state == "task_started":
            if not turn_id or (pending["turn_id"] and turn_id != pending["turn_id"]):
                return TurnEvidence("unknown")
            pending["turn_id"] = turn_id
            progress_id = seq
            continue
        if _terminal(event):
            if pending["turn_id"] and turn_id != pending["turn_id"]:
                return TurnEvidence("unknown")
            if turn_id and not pending["turn_id"]:
                return TurnEvidence("unknown")
            pending = None
            progress_id = ""
            continue
        if _progress(event):
            if turn_id and pending["turn_id"] and turn_id != pending["turn_id"]:
                return TurnEvidence("unknown")
            if turn_id and not pending["turn_id"]:
                return TurnEvidence("unknown")
            progress_id = seq

    if pending is None:
        return TurnEvidence("idle")
    return TurnEvidence(
        "pending", pending["input_id"], pending["turn_id"], progress_id,
        pending["session_id"],
    )


@dataclass
class _Observation:
    input_id: str
    progress_id: str
    native_session_id: str
    quiet_since: float | None
    last_capture: float
    stalled: bool = False
    notice_enqueued: bool = False


class SilentTurnTracker:
    """Track only uninterrupted fresh observations for one pending input."""

    def __init__(self, *, stall_after_s: float = STALL_AFTER_S,
                 max_gap_s: float = MAX_CAPTURE_GAP_S) -> None:
        self.stall_after_s = max(0.001, float(stall_after_s))
        self.max_gap_s = max(0.001, float(max_gap_s))
        self._states: dict[tuple[str, str], _Observation] = {}

    def drop(self, stream_id: str, generation: str | None = None) -> None:
        for key in list(self._states):
            if key[0] == stream_id and (generation is None or key[1] == generation):
                self._states.pop(key, None)

    def retain(self, active: dict[str, tuple[str, str]]) -> None:
        for sid, generation in list(self._states):
            if active.get(sid) != (sid, generation):
                self._states.pop((sid, generation), None)

    def observe(
        self, stream_id: str, generation: str, evidence: TurnEvidence, now: float, *,
        spinner: bool, suppressed: bool,
    ) -> tuple[str, _Observation | None]:
        key = (stream_id, generation)
        if evidence.state == "idle":
            self._states.pop(key, None)
            return "idle", None
        if evidence.state != "pending":
            self._states.pop(key, None)
            return "unknown", None

        state = self._states.get(key)
        if (state is None or state.input_id != evidence.input_id
                or state.progress_id != evidence.progress_id
                or state.native_session_id != evidence.native_session_id):
            state = _Observation(
                evidence.input_id, evidence.progress_id, evidence.native_session_id,
                None, now,
            )
            self._states[key] = state
        elif now < state.last_capture or now - state.last_capture > self.max_gap_s:
            state.quiet_since = None
            state.last_capture = now
            state.stalled = False
        else:
            state.last_capture = now

        if spinner or suppressed:
            state.quiet_since = None
            state.stalled = False
            return ("working" if spinner else "observing"), state
        if state.quiet_since is None:
            state.quiet_since = now
            return "observing", state
        if now - state.quiet_since >= self.stall_after_s:
            state.stalled = True
        return ("stalled" if state.stalled else "observing"), state


def register_stall_notice(outbound: Any, sessions: Any) -> None:
    """Fence first notice input with the recipient lifecycle lock."""
    from outbound_notices import NoticeDecision
    comms = getattr(outbound, "comms", None)

    def tmux_for(host: str):
        hosts = getattr(comms, "hosts", None)
        if hosts is not None:
            return hosts.tmux_for(host)
        spawnctl = getattr(comms, "spawnctl", None)
        return getattr(spawnctl, "tmux", None)

    @asynccontextmanager
    async def delivery_lock(row: dict[str, Any]):
        try:
            host, name = sessions.split(str(row.get("recipient_stream_id") or ""))
        except Exception:
            yield
            return
        async with sessions._lifecycle_lock(host, name):
            yield

    async def guard(row: dict[str, Any]):
        try:
            metadata = row.get("metadata") or "{}"
            metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
            generation = str(metadata.get("parent_generation") or "")
            target = str(row.get("recipient_stream_id") or "")
            host, name = sessions.split(target)
        except Exception:
            return NoticeDecision.terminal("silent_turn_parent_unverifiable", "inspect the original parent")
        current = sessions.get(target) or await sessions.store.fetch_session(host, name)
        if current is None or current.get("status") != "open":
            return NoticeDecision.terminal("silent_turn_parent_retired", "inspect the original parent")
        if not generation or current.get("session_generation") != generation:
            return NoticeDecision.terminal("silent_turn_parent_generation_changed", "inspect the original parent")
        expected_pid = str(metadata.get("parent_pane_pid") or "")
        expected_pane_id = str(metadata.get("parent_pane_id") or "")
        if metadata.get("parent_pane_mismatch") is True:
            return NoticeDecision.terminal("silent_turn_parent_pane_changed", "inspect the original parent")
        if not expected_pid:
            return NoticeDecision.terminal("silent_turn_parent_pane_unproven", "inspect the original parent")
        if str(current.get("pane_pid") or "") != expected_pid:
            return NoticeDecision.terminal("silent_turn_parent_pane_changed", "inspect the original parent")
        if current.get("online") is False or current.get("pane_status") == "pane_dead":
            return NoticeDecision.defer("silent_turn_parent_unavailable", "wait for the original parent pane")
        if current.get("pane_status") != "pane_alive":
            return NoticeDecision.defer("silent_turn_parent_pane_unverified", "wait for the original parent pane")
        if current.get("bootstrap_state") not in (None, "ready"):
            return NoticeDecision.defer("silent_turn_parent_not_ready", "wait for the original parent pane")
        if current.get("provider") not in {"claude", "codex"}:
            return NoticeDecision.terminal("silent_turn_parent_provider_unsupported", "inspect the original parent")
        if not expected_pane_id or not (
            expected_pane_id.startswith("%") and expected_pane_id[1:].isascii()
            and expected_pane_id[1:].isdigit()
        ):
            return NoticeDecision.defer("silent_turn_parent_pane_unverified", "wait for the original parent pane")
        try:
            tmux = tmux_for(host)
            identity_reader = getattr(tmux, "pane_identity", None)
            identity = await identity_reader(name, expected_pane_id=expected_pane_id) if callable(identity_reader) else None
        except Exception:
            identity = None
        if identity is None:
            return NoticeDecision.defer("silent_turn_parent_pane_unverified", "wait for the original parent pane")
        if (identity.get("pane_id") != expected_pane_id
                or str(identity.get("pane_pid") or "") != expected_pid
                or identity.get("session_name") != name):
            return NoticeDecision.terminal("silent_turn_parent_pane_changed", "inspect the original parent")
        return None

    outbound.register_kind(NOTICE_KIND, guard=guard, lock_factory=delivery_lock)


def notice_identity(stream_id: str, generation: str, input_id: str) -> str:
    digest = hashlib.sha256(
        json.dumps([stream_id, generation, input_id], separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return "silent-turn-stalled:" + digest


async def enqueue_stall_notice(outbound: Any, sessions: Any, row: dict[str, Any],
                               generation: str, input_id: str, progress_id: str, *,
                               hosts: Any = None) -> bool:
    parent_id = str(row.get("parent_stream_id") or "")
    if not parent_id:
        return False
    notice_id = notice_identity(str(row.get("stream_id") or ""), generation, input_id)
    # An existing durable row is authoritative across a daemon restart: reuse
    # its pinned recipient generation instead of observing a later replacement.
    prior = await outbound.store.outbound_notice_for_dedupe(notice_id)
    if prior is not None:
        return True
    try:
        parent_host, parent_name = sessions.split(parent_id)
        parent = sessions.get(parent_id) or await sessions.store.fetch_session(parent_host, parent_name)
    except Exception:
        return False
    parent_generation = str((parent or {}).get("session_generation") or "")
    parent_pane_pid = str((parent or {}).get("pane_pid") or "")
    parent_pane_id = ""
    parent_pane_mismatch = False
    if parent_pane_pid and hosts is not None:
        try:
            tmux = hosts.tmux_for(parent_host)
            identity_reader = getattr(tmux, "pane_identity", None)
            identity = await identity_reader(parent_name, expected_pid=parent_pane_pid) if callable(identity_reader) else None
            if identity is not None:
                if (str(identity.get("pane_pid") or "") == parent_pane_pid
                        and identity.get("session_name") == parent_name):
                    parent_pane_id = str(identity.get("pane_id") or "")
                else:
                    parent_pane_mismatch = True
            elif callable(identity_reader):
                current_identity = await identity_reader(parent_name)
                parent_pane_mismatch = bool(
                    current_identity and str(current_identity.get("pane_pid") or "") != parent_pane_pid
                )
        except Exception:
            # A missing live proof is durably visible but cannot authorize input.
            parent_pane_id = ""
    try:
        await outbound.enqueue(
            kind=NOTICE_KIND, dedupe_key=notice_id,
            recipient_stream_id=parent_id, tell_id=notice_id,
            source_stream_id=str(row.get("stream_id") or ""),
            episode_id=input_id,
            body=f"Child {row.get('stream_id')} stalled after 10 minutes without output or a spinner.",
            metadata={"child_stream_id": str(row.get("stream_id") or ""),
                      "child_generation": generation, "input_id": input_id,
                      "progress_id": progress_id, "parent_generation": parent_generation,
                      "parent_pane_pid": parent_pane_pid,
                      "parent_pane_id": parent_pane_id,
                      "parent_pane_mismatch": parent_pane_mismatch},
        )
        return True
    except Exception:
        return False
