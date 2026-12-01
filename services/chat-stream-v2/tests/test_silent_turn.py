from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from comms import Comms
from sessions import VerbError
from silent_turn import SilentTurnTracker, pending_turn, register_stall_notice
from tmux_transport import Tmux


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
    assert pending_turn([peer]).state == "pending"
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
    exactly_full = [event(1, "USER")] + [event(i, "ASSIST_TEXT") for i in range(2, 513)]
    assert len(exactly_full) == 512
    assert pending_turn(exactly_full, limit=512).state == "pending"

    truncated = [event(1, "SYSTEM")] + [event(2, "USER")] + [
        event(i, "ASSIST_TEXT") for i in range(3, 514)
    ]
    assert len(truncated) == 513
    assert pending_turn(truncated, limit=512).state == "pending"
    no_boundary = [event(i, "ASSIST_TEXT") for i in range(1, 514)]
    assert pending_turn(no_boundary, limit=512).state == "unknown"


def test_quiet_clock_starts_at_first_spinner_free_capture_and_resets_on_gaps_progress_and_work():
    tracker = SilentTurnTracker()
    pending = pending_turn([event(1, "USER")])

    def observe(now, *, progress="1", spinner=False, suppressed=False):
        return tracker.observe(
            "host:child", "generation", replace(pending, progress_id=progress), now,
            spinner=spinner, suppressed=suppressed,
        )[0]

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
                          spinner=False, suppressed=False)[0] == "idle"


def test_stall_notice_guard_and_preinput_recheck_bind_the_original_live_pane():
    async def scenario():
        target = "host:parent"
        identities = [
            {"pane_id": "%7", "pane_pid": "901", "session_name": "parent"},
            {"pane_id": "%8", "pane_pid": "902", "session_name": "parent"},
        ]

        class Sessions:
            def split(self, stream_id):
                return tuple(stream_id.split(":", 1))

            def get(self, _stream_id):
                return {
                    "status": "open", "provider": "codex", "bootstrap_state": "ready",
                    "session_generation": "parent-generation", "pane_pid": "901",
                    "pane_status": "pane_alive", "online": True,
                }

            async def _unused(self):
                return None

            def _lifecycle_lock(self, _host, _name):
                import asyncio
                return asyncio.Lock()

        class Store:
            prepares = 0

            async def fetch_session(self, _host, _name):
                return {"status": "open", "session_generation": "parent-generation"}

            async def put_tell_delivery(self, *_args, **_kwargs):
                self.prepares += 1

        class Tmux:
            async def pane_identity(self, _name, *, expected_pid=None, expected_pane_id=None):
                identity = identities.pop(0)
                if expected_pid and identity["pane_pid"] != expected_pid:
                    return None
                if expected_pane_id and identity["pane_id"] != expected_pane_id:
                    return None
                return identity

        class Hosts:
            def tmux_for(self, _host):
                return Tmux()

        class Outbound:
            def __init__(self):
                self.comms = SimpleNamespace(hosts=Hosts())
                self.registrations = {}

            def register_kind(self, kind, **kwargs):
                self.registrations[kind] = kwargs

        sessions, store, outbound = Sessions(), Store(), Outbound()
        sessions.store = store
        register_stall_notice(outbound, sessions)
        row = {
            "recipient_stream_id": target,
            "metadata": {
                "parent_generation": "parent-generation", "parent_pane_pid": "901",
                "parent_pane_id": "%7",
            },
        }
        guard = outbound.registrations["silent_turn_stalled"]["guard"]
        assert await guard(row) is None  # guard sees the original pane

        comms = object.__new__(Comms)
        comms.sessions = sessions
        comms.store = store
        comms.hosts = Hosts()
        comms.capacity_retry = None
        msg = {
            "tell_id": "stall-notice",
            "_notification_answer_generation": "parent-generation",
            "_notification_answer_pane_pid": "901",
            "_notification_answer_pane_id": "%7",
        }
        route = {"final_target": target, "original_target": target}
        watermark = SimpleNamespace(state="reachable", daemon_seq=0)
        with pytest.raises(VerbError, match="original parent pane changed"):
            await comms._prepare_answer_input(msg, route, "stall notice", watermark)
        assert store.prepares == 0

    asyncio.run(scenario())


def test_tmux_paste_and_enter_use_the_same_verified_pane_id():
    class RecordingTmux(Tmux):
        def __init__(self):
            self.ssh_target = None
            self.calls = []

        async def _cancel_copy_mode(self, _name, *, pane_target=None):
            assert pane_target == "%7"
            return False

        async def run(self, *args, **_kwargs):
            self.calls.append(args)
            return 0, ""

    async def scenario():
        tmux = RecordingTmux()
        await tmux.paste("parent", "one note", pane_target="%7")
        targets = [args[args.index("-t") + 1] for args in tmux.calls if "-t" in args]
        assert targets[-2:] == ["%7", "%7"]
        assert any(args[0] == "paste-buffer" and args[args.index("-t") + 1] == "%7" for args in tmux.calls)
        assert any(args[0] == "send-keys" and args[-1] == "Enter" and args[args.index("-t") + 1] == "%7"
                   for args in tmux.calls)

    asyncio.run(scenario())
