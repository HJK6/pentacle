from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from comms import Comms
from sessions import VerbError
from silent_turn import SilentTurnTracker, pending_turn


def event(seq, kind, **raw):
    return {"daemon_seq": seq, "kind": kind, "raw": raw}


def test_pending_turn_requires_one_ordered_input_and_clears_on_matching_terminal():
    events = [
        event(1, "USER"),
        event(2, "SYSTEM", native_turn_state="task_started", turn_id="turn-a"),
        event(3, "TOOL_USE", turn_id="turn-a"),
    ]
    assert pending_turn(events) == pending_turn(events).__class__(
        "pending", input_id="1", turn_id="turn-a", progress_id="3",
    )
    assert pending_turn(events + [event(
        4, "SYSTEM", native_turn_state="task_complete", turn_id="turn-a",
    )]).state == "idle"


def test_pending_turn_rejects_overlapping_inputs_missing_order_and_unmatched_tagged_progress():
    assert pending_turn([event(1, "USER"), event(2, "TELL")]).state == "unknown"
    assert pending_turn([{"kind": "USER", "raw": {}}]).state == "unknown"
    assert pending_turn([
        event(1, "USER"), event(2, "SYSTEM", native_turn_state="task_started", turn_id="a"),
        event(3, "ASSIST_TEXT", turn_id="b"),
    ]).progress_id == "2"
    assert pending_turn([
        event(1, "USER"), event(2, "ASSIST_TEXT", turn_id="b"),
    ]).state == "unknown"


def test_claude_final_output_clears_only_on_a_native_terminal_stop_reason():
    assert pending_turn([event(1, "USER"), event(2, "ASSIST_TEXT", stop_reason="end_turn")]).state == "idle"
    assert pending_turn([event(1, "USER"), event(2, "ASSIST_TEXT", stop_reason="tool_use")]).state == "pending"


def test_stall_boundary_spinner_progress_and_capture_gap_are_conservative():
    tracker = SilentTurnTracker()
    pending = pending_turn([event(1, "USER")])

    def observe(now, *, progress="1", spinner=False, suppressed=False):
        from dataclasses import replace
        return tracker.observe(
            "host:child", "generation", replace(pending, progress_id=progress), now,
            spinner=spinner, suppressed=suppressed,
        )[0]

    assert observe(0) == "observing"
    for now in range(60, 541, 60):
        assert observe(now) == "observing"
    assert observe(599) == "observing"
    assert observe(600) == "stalled"

    assert observe(660, spinner=True) == "working"
    for now in range(720, 1201, 60):
        assert observe(now) == "observing"
    assert observe(1259) == "observing"
    assert observe(1260) == "stalled"

    assert observe(1320, progress="2") == "observing"
    assert observe(1441, progress="2") == "observing", "a 121 s gap starts a new grace interval"
    assert observe(1500, progress="2", suppressed=True) == "observing"
    for now in range(1560, 2041, 60):
        assert observe(now, progress="2") == "observing"
    assert observe(2099, progress="2") == "observing"
    assert observe(2100, progress="2") == "stalled"
    assert tracker.observe("host:child", "generation", pending_turn([]), 2101,
                          spinner=False, suppressed=False)[0] == "idle"


@pytest.mark.parametrize(
    ("live_pane_pid", "live_pane_status"),
    (("replacement-pane", "pane_alive"), ("original-pane", None), ("original-pane", "pane_dead")),
)
def test_stall_notice_rechecks_the_original_parent_pane_before_input(live_pane_pid, live_pane_status):
    async def scenario():
        target = "host:parent"

        class Sessions:
            def split(self, stream_id):
                return tuple(stream_id.split(":", 1))

            def get(self, _stream_id):
                return {
                    "session_generation": "parent-generation",
                    "pane_pid": live_pane_pid,
                    "pane_status": live_pane_status,
                    "online": True,
                }

        class Store:
            prepares = 0

            async def fetch_session(self, _host, _name):
                return {"status": "open", "session_generation": "parent-generation"}

            async def put_tell_delivery(self, *_args, **_kwargs):
                self.prepares += 1

        comms = object.__new__(Comms)
        comms.sessions = Sessions()
        comms.store = Store()
        msg = {
            "tell_id": "silent-turn-stall-fixture",
            "_notification_answer_generation": "parent-generation",
            "_notification_answer_pane_pid": "original-pane",
        }
        route = {"final_target": target, "original_target": target}
        watermark = SimpleNamespace(state="reachable")

        with pytest.raises(VerbError, match="original parent pane changed") as error:
            await comms._prepare_answer_input(msg, route, "stall notice", watermark)
        assert error.value.code == "silent_turn_parent_changed"
        assert comms.store.prepares == 0

    asyncio.run(scenario())
