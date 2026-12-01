"""Conservative later-turn silence detection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


STALL_AFTER_S = 600.0
MAX_CAPTURE_GAP_S = 120.0
EVENT_TAIL_LIMIT = 512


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


def _codex_pending(rows: list[dict], truncated: bool, session: str) -> TurnEvidence:
    # A matching native terminal fences a finished prefix, including an
    # overlapping input whose ownership could not be resolved at the time.
    start = 0
    open_turns: set[str] = set()
    for index, event in enumerate(rows):
        turn = _turn_id(event)
        if _raw(event).get("native_turn_state") == "task_started" and turn:
            open_turns.add(turn)
        elif _terminal(event) and turn:
            if open_turns and turn not in open_turns:
                continue
            open_turns.discard(turn)
            if not open_turns:
                start = index + 1

    # An older unfinished turn can be just outside the retained page.
    if truncated and not start:
        return TurnEvidence("unknown")

    input_id = turn_id = progress = ""
    origin = ""
    for event in rows[start:]:
        seq = str(event["daemon_seq"])
        if event.get("kind") in {"USER", "TELL"}:
            origin = _input_origin(event)
            if origin not in {"admitted", "service"} or input_id:
                return TurnEvidence("unknown")
            input_id = progress = seq
        elif _raw(event).get("native_turn_state") == "task_started":
            if turn_id or not _turn_id(event):
                return TurnEvidence("unknown")
            turn_id, progress = _turn_id(event), seq
        elif _terminal(event):
            return TurnEvidence("unknown")
        elif _progress(event) and (turn_id or input_id):
            if _turn_id(event) and _turn_id(event) != turn_id:
                return TurnEvidence("unknown")
            progress = seq
    if origin == "service":
        return TurnEvidence("idle")
    if input_id and turn_id:
        return TurnEvidence("pending", input_id, turn_id, progress, session)
    if input_id or turn_id:
        return TurnEvidence("unknown")
    return TurnEvidence("idle")


def _claude_pending(rows: list[dict], truncated: bool, session: str) -> TurnEvidence:
    chain: set[str] = set()
    input_id = progress = ""
    boundary = not truncated
    for event in rows:
        raw = _raw(event)
        if raw.get("is_sidechain") is True:
            continue
        seq = str(event["daemon_seq"])
        if event.get("kind") in {"USER", "TELL"}:
            origin = _input_origin(event)
            if origin == "service" and not chain:
                continue
            if (origin != "admitted" or chain or not _claude_uuid(event)
                    or raw.get("is_sidechain") is not False):
                return TurnEvidence("unknown")
            chain.add(_claude_uuid(event))
            input_id = progress = seq
        elif chain and (_progress(event) or _terminal(event)):
            parent = raw.get("parent_uuid")
            if (raw.get("is_sidechain") is not False or not _claude_uuid(event)
                    or not isinstance(parent, str) or parent not in chain):
                return TurnEvidence("unknown")
            if _terminal(event):
                boundary = True
                chain.clear()
            else:
                chain.add(_claude_uuid(event))
                progress = seq
    if not boundary:
        return TurnEvidence("unknown")
    if chain:
        return TurnEvidence("pending", input_id, "", progress, session)
    return TurnEvidence("idle")


def pending_turn(
    events: Iterable[dict[str, Any]], *, limit: int = EVENT_TAIL_LIMIT,
    provider: str | None = None,
) -> TurnEvidence:
    """Find one admitted, ordered unfinished turn on one native session chain."""
    rows = list(events)
    if limit <= 0:
        return TurnEvidence("unknown")
    truncated = len(rows) > limit
    rows = rows[-limit:]
    if not rows:
        return TurnEvidence("idle")
    previous = 0
    session = ""
    for event in rows:
        seq = event.get("daemon_seq") if isinstance(event, dict) else None
        if type(seq) is not int or seq <= previous:
            return TurnEvidence("unknown")
        previous = seq
        raw = _raw(event)
        relevant = (_progress(event) or _terminal(event) or event.get("kind") in {"USER", "TELL"}
                    or raw.get("native_turn_state") == "task_started")
        if not relevant:
            continue
        family = event.get("provider") or raw.get("provider")
        if family not in {"claude", "codex"} or (provider and family != provider):
            return TurnEvidence("unknown")
        provider = family
        if family == "claude" and raw.get("is_sidechain") is True:
            continue
        native = _native_session_id(event)
        if not native or (session and session != native):
            return TurnEvidence("unknown")
        session = native
    if provider == "codex":
        return _codex_pending(rows, truncated, session)
    return _claude_pending(rows, truncated, session)


@dataclass
class _Observation:
    input_id: str
    progress_id: str
    native_session_id: str
    quiet_since: float | None
    last_capture: float
    reader: tuple = ()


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
        spinner: bool, suppressed: bool, reader: tuple = (),
    ) -> str:
        key = (stream_id, generation)
        if evidence.state == "idle":
            self._states.pop(key, None)
            return "idle"
        if evidence.state != "pending":
            self._states.pop(key, None)
            return "unknown"

        state = self._states.get(key)
        if (state is None or state.reader != reader or state.input_id != evidence.input_id
                or state.progress_id != evidence.progress_id
                or state.native_session_id != evidence.native_session_id):
            state = _Observation(
                evidence.input_id, evidence.progress_id, evidence.native_session_id,
                None, now, reader=reader,
            )
            self._states[key] = state
        elif now < state.last_capture or now - state.last_capture > self.max_gap_s:
            state.quiet_since = None
            state.last_capture = now
        else:
            state.last_capture = now

        if spinner or suppressed:
            state.quiet_since = None
            return "working" if spinner else "observing"
        if state.quiet_since is None:
            state.quiet_since = now
            return "observing"
        return "stalled" if now - state.quiet_since >= self.stall_after_s else "observing"
