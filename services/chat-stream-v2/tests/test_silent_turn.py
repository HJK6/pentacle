from __future__ import annotations

from dataclasses import replace

import pytest

from silent_turn import SilentTurnTracker, pending_turn


def event(seq, kind, *, provider="codex", session="native-a", **raw):
    raw.setdefault("provider", provider)
    raw.setdefault("source_session_identity", session)
    if kind in {"USER", "TELL"}:
        raw.setdefault("input_provenance", {"kind": "operator", "verified": True})
    return {"daemon_seq": seq, "kind": kind, "provider": provider, "raw": raw}


def test_pending_turn_uses_verified_input_and_matching_native_turn():
    events = [
        event(1, "USER"),
        event(2, "SYSTEM", native_turn_state="task_started", turn_id="turn-a"),
        event(3, "TOOL_USE"),
    ]
    evidence = pending_turn(events)
    assert evidence.state == "pending"
    assert (evidence.input_id, evidence.turn_id, evidence.progress_id) == ("1", "turn-a", "3")
    assert evidence.native_session_id == "native-a"
    assert pending_turn(events + [event(
        4, "SYSTEM", native_turn_state="task_complete", turn_id="turn-a",
    )]).state == "idle"


def test_service_and_unverified_inputs_cannot_arm_a_turn():
    service = event(1, "USER", daemon_notice=True)
    started = event(2, "SYSTEM", native_turn_state="task_started", turn_id="service")
    assert pending_turn([service, started]).state == "idle"
    assert pending_turn([service, started, event(3, "USER")]).state == "unknown"
    assert pending_turn([event(1, "USER", daemon_notice=True)]).state == "idle"
    assert pending_turn([event(
        1, "TELL", input_provenance={"kind": "service", "verified": True},
    )]).state == "idle"
    assert pending_turn([event(
        1, "USER", input_provenance={"kind": "unknown", "verified": False},
    )]).state == "unknown"
    assert pending_turn([event(
        1, "USER", input_provenance={"kind": "operator", "verified": False},
    )]).state == "unknown"


def test_peer_tell_is_admitted_but_competing_or_cross_session_turns_are_unknown():
    peer = event(1, "TELL", input_provenance={"kind": "peer", "verified": True})
    assert pending_turn([peer, event(2, "SYSTEM", native_turn_state="task_started", turn_id="one")]).state == "pending"
    assert pending_turn([event(1, "USER"), event(2, "TELL")]).state == "unknown"
    assert pending_turn([event(1, "USER"), event(2, "ASSIST_TEXT", session="native-b")]).state == "unknown"
    assert pending_turn([event(
        1, "USER"), event(2, "SYSTEM", native_turn_state="task_started", turn_id="turn-a"),
        event(3, "ASSIST_TEXT", turn_id="turn-b"),
    ]).state == "unknown"
    assert pending_turn([{"kind": "USER", "raw": {}}]).state == "unknown"


def test_sidechain_terminal_cannot_clear_a_main_turn():
    events = [
        event(1, "USER", provider="claude", uuid="u1", is_sidechain=False),
        event(2, "ASSIST_TEXT", provider="claude", uuid="a1", parent_uuid="u1", is_sidechain=False),
        event(3, "ASSIST_TEXT", provider="claude", uuid="sub-a", parent_uuid="other",
              is_sidechain=True, stop_reason="end_turn"),
    ]
    result = pending_turn(events, provider="claude")
    assert result.state == "pending"
    assert result.progress_id == "2"


def test_claude_turn_requires_main_chain_parent_uuid_and_matching_session():
    events = [
        event(1, "USER", provider="claude", uuid="u1", is_sidechain=False),
        event(2, "ASSIST_TEXT", provider="claude", uuid="a1", parent_uuid="u1", is_sidechain=False),
        event(3, "ASSIST_TEXT", provider="claude", uuid="a2", parent_uuid="a1",
              is_sidechain=False, stop_reason="end_turn"),
    ]
    assert pending_turn(events, provider="claude").state == "idle"
    sidechain = events[:2] + [event(
        3, "ASSIST_TEXT", provider="claude", uuid="sub-a", parent_uuid="other",
        is_sidechain=True, stop_reason="end_turn",
    )]
    assert pending_turn(sidechain, provider="claude").state == "pending"
    ambiguous = events[:2] + [event(
        3, "ASSIST_TEXT", provider="claude", uuid="a2", parent_uuid="other",
        is_sidechain=False, stop_reason="end_turn",
    )]
    assert pending_turn(ambiguous, provider="claude").state == "unknown"
    missing_identity = [event(1, "USER", provider="claude", is_sidechain=False)]
    assert pending_turn(missing_identity, provider="claude").state == "unknown"


def test_bounded_event_tail_accepts_a_proven_boundary_and_rejects_truncation_without_one():
    exactly_full = [event(1, "USER"), event(2, "SYSTEM", native_turn_state="task_started", turn_id="one")] + [event(i, "ASSIST_TEXT") for i in range(3, 513)]
    assert len(exactly_full) == 512
    assert pending_turn(exactly_full, limit=512).state == "pending"

    truncated = [event(1, "SYSTEM")] + [event(2, "USER"), event(3, "SYSTEM", native_turn_state="task_started", turn_id="one")] + [
        event(i, "ASSIST_TEXT") for i in range(4, 514)
    ]
    assert len(truncated) == 513
    # Even an admitted USER at the edge cannot prove an older turn finished.
    assert pending_turn(truncated, limit=512).state == "unknown"
    no_boundary = [event(i, "ASSIST_TEXT") for i in range(1, 514)]
    assert pending_turn(no_boundary, limit=512).state == "unknown"


def test_quiet_clock_starts_at_first_spinner_free_capture_and_resets_on_gaps_progress_and_work():
    tracker = SilentTurnTracker()
    pending = pending_turn([event(1, "USER"), event(2, "SYSTEM", native_turn_state="task_started", turn_id="one")])

    def observe(now, *, progress="1", spinner=False, suppressed=False):
        return tracker.observe(
            "host:child", "generation", replace(pending, progress_id=progress), now,
            spinner=spinner, suppressed=suppressed,
        )

    assert observe(0, spinner=True) == "working"
    assert observe(60) == "observing"
    for now in range(120, 601, 60):
        assert observe(float(now)) == "observing"
    assert observe(659) == "observing"
    assert observe(660) == "stalled"

    assert observe(720, progress="2") == "observing"
    assert observe(840, progress="2") == "observing"  # exactly the maximum gap
    assert observe(961, progress="2") == "observing"  # 121 seconds breaks continuity
    for now in range(1081, 1560, 120):
        assert observe(float(now), progress="2") == "observing"
    assert observe(1560, progress="2") == "observing"
    assert observe(1561, progress="2") == "stalled"

    assert observe(1620, progress="2", spinner=True) == "working"
    assert observe(1680, progress="2") == "observing"
    for now in range(1740, 2221, 60):
        assert observe(float(now), progress="2") == "observing"
    assert observe(2279, progress="2") == "observing"
    assert observe(2280, progress="2") == "stalled"
    assert observe(2340, progress="2", suppressed=True) == "observing"
    assert observe(2400, progress="2") == "observing"
    assert tracker.observe("host:child", "generation", pending_turn([]), 2401,
                          spinner=False, suppressed=False) == "idle"


@pytest.mark.parametrize("start_first", [True, False])
def test_recovers_later_bound_turn_after_overlap_in_truncated_history(start_first):
    def start(index, turn):
        return event(index, "SYSTEM", native_turn_state="task_started", turn_id=turn)

    def end(index, turn):
        return event(index, "SYSTEM", native_turn_state="task_complete", turn_id=turn)

    rows = [event(i, "SYSTEM") for i in range(1, 601)]
    rows.extend([start(601, "a"), event(602, "USER"), event(603, "USER"), end(604, "a")])
    if start_first:
        rows.extend([start(605, "b"), event(606, "USER")])
    else:
        rows.extend([event(605, "USER"), start(606, "b")])
    evidence = pending_turn(rows)
    assert (evidence.state, evidence.turn_id, evidence.progress_id) == ("pending", "b", "606")
    assert pending_turn(rows + [end(607, "foreign")]).state == "unknown"
    assert pending_turn(rows + [end(607, "b")]).state == "idle"

@pytest.mark.parametrize("finished", [False, True])
def test_capped_mid_turn_history_needs_a_terminal_before_a_later_pair(finished):
    rows = [event(1, "SYSTEM", native_turn_state="task_started", turn_id="a"), event(2, "USER")]
    rows.extend(event(i, "ASSIST_TEXT") for i in range(3, 514))
    if finished:
        rows.append(event(514, "SYSTEM", native_turn_state="task_complete", turn_id="a"))
    rows.extend([event(515, "SYSTEM", native_turn_state="task_started", turn_id="b"), event(516, "USER")])

    expected = "pending" if finished else "unknown"
    assert pending_turn(rows, limit=len(rows)).state == expected
    evidence = pending_turn(rows[-513:])
    assert evidence.state == expected
    tracker = SilentTurnTracker()
    for second in (0, 120, 240, 360, 480, 599, 600):
        status = tracker.observe("host:child", "generation", evidence, second, spinner=False, suppressed=False)
    assert status == ("stalled" if finished else "unknown")


def test_capped_claude_history_recovers_after_a_matched_main_chain_terminal():
    def main(seq, kind, **raw):
        return event(seq, kind, provider="claude", uuid=str(seq), is_sidechain=False, **raw)

    rows = [main(i, "ASSIST_TEXT", parent_uuid=str(i - 1)) for i in range(1, 514)]
    rows += [main(514, "USER"), main(515, "ASSIST_TEXT", parent_uuid="514")]
    assert pending_turn(rows[-513:]).state == "unknown"
    rows += [main(516, "ASSIST_TEXT", parent_uuid="515", stop_reason="end_turn"), main(517, "USER")]
    assert pending_turn(rows[-513:]).state == "pending"
