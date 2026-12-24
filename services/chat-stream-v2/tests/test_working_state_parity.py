from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mirror import _extract_live_state
from server import Server
from main import assemble_server
from working_state import WorkingStateTracker


FIXTURES = Path(__file__).parent / "fixtures" / "working_state"


@pytest.mark.parametrize(
    ("provider", "fixture", "label_fragment"),
    [
        ("claude", "claude_v5_determining.txt", "9m 52s"),
        ("claude", "claude_v5_galloping.txt", "30m 4s"),
        ("claude", "claude_v5_honking.txt", "30m 7s"),
        ("codex", "codex_working.txt", "Working 3s"),
        ("codex", "codex_waiting.txt", "Waiting for background terminal 5s"),
    ],
)
def test_pane_working_fixtures_emit_active_state(
    provider: str, fixture: str, label_fragment: str,
) -> None:
    state = _extract_live_state((FIXTURES / fixture).read_text(), provider)
    assert state["working"] is True
    assert label_fragment in str(state["working_label"])


@pytest.mark.parametrize(
    ("provider", "fixture"),
    [("claude", "claude_idle_prompt.txt"), ("codex", "codex_idle_prompt.txt")],
)
def test_pane_idle_fixtures_clear_working_state(provider: str, fixture: str) -> None:
    state = _extract_live_state((FIXTURES / fixture).read_text(), provider)
    assert state["working"] is False
    assert state["working_label"] == ""


def test_claude_live_spinner_surfaces_past_completed_scrollback_label() -> None:
    """A live turn whose bounded status region also holds a *completed* spinner
    label from a prior turn (glyph line, but no live timer+hint) must still
    surface as working. The fixture holds `✻ Cooked for 48s · done 3:17 PM`
    above the live `· Contemplating… (26s · ↓ 126 tokens)`. The parser must
    ignore the completed label while retaining the active spinner."""
    state = _extract_live_state(
        (FIXTURES / "claude_v5_live_spinner_below_completed_label.txt").read_text(),
        "claude",
    )
    assert state["working"] is True
    assert "Contemplating…" in str(state["working_label"])
    assert "26s" in str(state["working_label"])


# The seventh frame is a plain ASCII "*" (U+002A); the six before it are the
# sparkle glyphs. All seven must surface as live — a dropped frame is the
# peer-host early-clear case (see test below).
@pytest.mark.parametrize("glyph", list("✢✽✶✻✳·*"))
def test_claude_spinner_glyph_variants_are_live(glyph: str) -> None:
    text = f"{glyph} Determining… (2s · thinking)\n"
    state = _extract_live_state(text, "claude")
    assert state["working"] is True
    assert state["working_label"] == "Determining… (2s · thinking)"


def test_claude_star_frame_fixture_surfaces_working() -> None:
    """A synthetic transport capture of a provider seat on hostb mid-turn whose
    live spinner landed on the ASCII "*" animation frame:
    `* Drizzling… (35s · ↓ 94 tokens)`. The accepted glyph class must include
    the ASCII star frame as well as the sparkle variants."""
    state = _extract_live_state(
        (FIXTURES / "claude_v5_star_frame_remote_early_clear.txt").read_text(),
        "claude",
    )
    assert state["working"] is True
    assert "Drizzling…" in str(state["working_label"])
    assert "35s" in str(state["working_label"])


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_tracker_working_transitions_down_then_idle(provider: str) -> None:
    tracker = WorkingStateTracker()
    stream_id = f"hosta:{provider}-working-state"
    active = tracker.observe(
        {"objective": "Exercise the existing spawn contract",
            "stream_id": stream_id,
            "host": "hosta",
            "provider": provider,
            "session_name": f"{provider}-working-state",
            "kind": "WORKING",
            "raw": {
                "working": True,
                "working_label": "Determining… (3s · thinking)" if provider == "claude" else "Working 3s",
                "state": "working",
            },
        },
        10_000,
    )
    assert active is not None
    assert active["tokens_phase"] == "down"
    assert active["elapsed_ms"] == 3_000
    assert tracker.snapshot()[stream_id]["tokens_phase"] == "down"

    idle = tracker.observe(
        {"objective": "Exercise the existing spawn contract",
            "stream_id": stream_id,
            "host": "hosta",
            "provider": provider,
            "session_name": f"{provider}-working-state",
            "kind": "WORKING",
            "raw": {"working": False, "working_label": "", "state": "idle"},
        },
        10_500,
    )
    assert idle is not None
    assert idle["tokens_phase"] == "idle"
    assert idle["elapsed_ms"] == 0


def test_hello_snapshot_contains_tracker_working_states(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = WorkingStateTracker()
    stream_id = "hosta:claude-snapshot"
    tracker.observe(
        {"objective": "Exercise the existing spawn contract",
            "stream_id": stream_id,
            "host": "hosta",
            "provider": "claude",
            "session_name": "claude-snapshot",
            "kind": "WORKING",
            "raw": {
                "working": True,
                "working_label": "Determining… (9m 52s · thinking)",
                "state": "working",
            },
        },
        10_000,
    )
    server = assemble_server(local_host="hosta")
    server.working_state_trackers.append(tracker)
    monkeypatch.setattr("server.time.time", lambda: 602.0)

    snapshot = asyncio.run(server._on_hello({}))[1]

    assert isinstance(snapshot["working_states"], dict)
    assert snapshot["working_states"][stream_id]["tokens_phase"] == "down"
    # The 9m52s label anchors the turn at -582s. Hello renders that same
    # anchor at daemon-now (602s), rather than returning an older cached frame.
    assert snapshot["working_states"][stream_id]["elapsed_ms"] == 1_184_000


# --- The composite's working time follows the bound front desk's turn ------

COMPOSITE = "fixture:assistant"
FRONT_DESK = "hosta:front-desk"
FRONT_DESK_GENERATION = "front-desk-gen-1"
# 2026-12-18T15:22:32Z; the oldest owed input was accepted exactly 7 h earlier.
NOW_S = 1_797_607_352.0
SEVEN_HOURS_MS = 7 * 3600 * 1000


def _iso(seconds_before_now: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(NOW_S - seconds_before_now, tz=timezone.utc).isoformat()


class _Rows:
    """The slice of the session registry presence and the server read."""

    def __init__(self, rows):
        self.rows = {row["stream_id"]: dict(row) for row in rows}

    def get(self, stream_id):
        row = self.rows.get(stream_id)
        return None if row is None else dict(row)

    def list_open(self):
        return [dict(row) for row in self.rows.values()]

    def apply_live(self, stream_id, **overlay):
        row = self.rows.get(stream_id)
        if row is None:
            return None
        row.update(overlay)
        return dict(row)

    async def emit_inventory(self, *, immediate=False):
        self.inventory_emits = getattr(self, "inventory_emits", 0) + 1


def _insert_route(conn, identity, seconds_before_now, delivery_state="landed"):
    from retention import ROUTE_TABLE

    stamp = _iso(seconds_before_now)
    conn.execute(
        f"INSERT INTO {ROUTE_TABLE} "
        "(route_id, stream_id, input_identity, payload_digest, input_request_id, body, "
        "routing_state, delivery_state, created_at, updated_at, dispatch_id, route_json) "
        "VALUES (?, ?, ?, 'digest', ?, 'body', 'resolved', ?, ?, ?, ?, '{}')",
        (f"{COMPOSITE}:{identity}", COMPOSITE, identity, identity, delivery_state, stamp, stamp,
         f"{COMPOSITE}:dispatch-{identity}"),
    )


def _seed_owed_and_answered(conn):
    """One input acknowledged 7 h ago with no final, three newer answered."""
    import json

    def publish(identity, seconds_before_now, kind, marker):
        conn.execute(
            "INSERT INTO v2_assistant_composite_publications "
            "(publication_key, stream_id, payload_digest, canonical_payload_json, dispatch_id, "
            "reply_to_message_id, publish_kind, event_id, created_at) "
            "VALUES (?, ?, 'digest', ?, ?, ?, ?, 1, ?)",
            (f"{COMPOSITE}:pub-{identity}-{kind}", COMPOSITE,
             json.dumps({"message": "m", **({"response_state": marker} if marker else {})}),
             f"{COMPOSITE}:dispatch-{identity}", identity, kind, _iso(seconds_before_now)),
        )

    _insert_route(conn, "owed", 7 * 3600)
    publish("owed", 7 * 3600 - 18, "status", "acknowledged")
    for index, age in enumerate((3000, 1200, 300)):
        _insert_route(conn, f"answered-{index}", age)
        publish(f"answered-{index}", age - 30, "result", "final")
    conn.commit()


def _front_desk_row(generation=FRONT_DESK_GENERATION):
    return {"stream_id": FRONT_DESK, "host": "hosta", "session_name": "front-desk",
            "provider": "claude", "session_generation": generation, "online": True}


async def _observe_front_desk(presence, label, *, generation=FRONT_DESK_GENERATION):
    """Drive one capture through presence's single working owner."""
    from presence import _RemoteCaptureState

    key = (FRONT_DESK, generation)
    state = presence._capture_state.setdefault(key, _RemoteCaptureState())
    state.capture_liveness = "idle"
    working = bool(label)
    await presence._apply_capture_state(
        presence.sessions.get(FRONT_DESK) or _front_desk_row(generation), key, state,
        pane="pane", preview="preview",
        live={"working": working, "working_label": label or ""},
    )


async def _capture_front_desk(presence, label, *, generation=FRONT_DESK_GENERATION):
    """Deliver one pane capture through presence's generation-checked apply."""
    live = {"working": bool(label), "working_label": label or ""}
    await presence._apply_results(
        [((FRONT_DESK, generation), "pane", "preview", live, "idle")], captured_at=0.0, cache=False,
    )


async def _composite_fixture(monkeypatch):
    import time as time_module

    import assistant_composite
    from assistant_composite import AssistantComposite, AssistantCompositeConfig
    from presence import RemotePresence
    from store import Store

    clock = {"s": NOW_S}
    monkeypatch.setattr(time_module, "time", lambda: clock["s"])
    # The legacy projection read wall-clock ISO time; pin it to the same clock.
    monkeypatch.setattr(assistant_composite, "_now_iso", lambda: _iso(NOW_S - clock["s"]))
    store = Store(":memory:")
    store.start()
    await store.submit(_seed_owed_and_answered)
    rows = _Rows([
        {"stream_id": COMPOSITE, "host": "fixture", "session_name": "assistant",
         "provider": "composite", "session_generation": "composite-gen"},
        _front_desk_row(),
    ])
    frames: list[dict] = []

    async def broadcast(frame):
        frames.append(frame)

    composite = AssistantComposite(store, config=AssistantCompositeConfig(
        enabled=True, stream_id=COMPOSITE,
        direct_primary_stream_id=FRONT_DESK, direct_primary_generation=FRONT_DESK_GENERATION,
    ), broadcast=broadcast, sessions=rows)
    presence = RemotePresence(rows, hosts=object(), broadcast=broadcast)
    # main.run() wires the same observer.
    composite.turn_observer = presence
    server = assemble_server(local_host="hosta", sessions=rows)
    server.assistant_composite = composite
    server.working_state_trackers.append(presence.tracker)
    return store, rows, frames, composite, presence, server, clock


class _Socket:
    remote_address = ("127.0.0.1", 12345)

    async def send(self, _payload):
        return None


async def _hello_working_state(server):
    """The hello snapshot as a composite-capable client receives it."""
    import json

    client = _Socket()
    server._register_client(client)
    try:
        frames = await server._dispatch(json.dumps({
            "type": "hello", "capabilities": {"assistant_composite_v1": True},
        }), websocket=client)
    finally:
        server._unregister_client(client)
    snapshot = frames[1]
    return snapshot["working_states"].get(COMPOSITE), snapshot


async def _phone_working_states(server, live, **capabilities):
    """One composite state on a phone: its live frame and its hello entry."""
    import json

    client = _Socket()
    server._register_client(client)
    try:
        frames = await server._dispatch(json.dumps({
            "type": "hello", "capabilities": {"assistant_composite_v1": True, **capabilities},
        }), websocket=client)
        return (server._frame_for_client(client, "working.state", live),
                frames[1]["working_states"].get(COMPOSITE))
    finally:
        server._unregister_client(client)


def _composite_frames(frames):
    return [frame for frame in frames
            if frame.get("type") == "working.state" and frame.get("stream_id") == COMPOSITE]


def test_composite_time_is_the_bound_front_desk_turn_not_the_oldest_owed_input(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        try:
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            await composite.refresh_activity()

            live = _composite_frames(frames)[-1]
            hello, _ = await _hello_working_state(server)
            for payload in (live, hello):
                activity = payload["assistant_activity"]
                assert activity["pending_count"] == 1
                assert activity["oldest_pending_at"] == _iso(7 * 3600)
                assert payload["elapsed_ms"] == 12_000, payload["elapsed_ms"]
                assert payload["tokens_phase"] == "down"
            session = server._project_assistant_composite_session(rows.get(COMPOSITE))
            assert session["working"] is True
        finally:
            store.stop()

    asyncio.run(run())


def _listen(composite, presence):
    presence.turn_listeners.append(composite.bound_turn_observed)


async def _publish_owed(store, kind, marker):
    """The front desk writes about the seven-hour input mid-turn."""
    import json

    def publish(conn):
        conn.execute(
            "INSERT INTO v2_assistant_composite_publications "
            "(publication_key, stream_id, payload_digest, canonical_payload_json, dispatch_id, "
            "reply_to_message_id, publish_kind, event_id, created_at) "
            "VALUES (?, ?, 'digest', ?, ?, 'owed', ?, 2, ?)",
            (f"{COMPOSITE}:pub-owed-{marker}", COMPOSITE, json.dumps({"response_state": marker}),
             f"{COMPOSITE}:dispatch-owed", kind, _iso(0)),
        )
        conn.commit()

    await store.submit(publish)


def test_idle_front_desk_hides_the_time_and_keeps_the_input_owed(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        try:
            await composite.refresh_activity()
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            clock["s"] += 5
            await _observe_front_desk(presence, None)

            live = _composite_frames(frames)[-1]
            hello, _ = await _hello_working_state(server)
            for payload in (live, hello):
                assert payload["tokens_phase"] == "idle"
                assert payload["elapsed_ms"] == 0
                assert payload["working_turn_started_ms"] is None
                assert payload["assistant_activity"]["pending_count"] == 1
                assert payload["assistant_activity"]["oldest_pending_at"] == _iso(7 * 3600)
            session = server._project_assistant_composite_session(rows.get(COMPOSITE))
            assert session["working"] is False
            assert session["working_turn_started_ms"] is None
            assert session["working_label"] is None
            assert session["assistant_activity"]["pending_count"] == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_active_then_idle_through_summary_profiles_hello_and_inventory(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        mobile = type("Phone", (), {"remote_address": ("127.0.0.1", 12346)})()
        monkeypatch.setattr(server, "_uses_mobile_summary", lambda websocket: websocket is mobile)
        server._client_assistant_composite_v1[mobile] = True
        try:
            await composite.refresh_activity()
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            start_ms = int(NOW_S * 1000) - 12_000
            for working, started, elapsed in ((True, start_ms, 12_000), (False, None, 0)):
                if not working:
                    clock["s"] += 3
                    await _observe_front_desk(presence, None)
                else:
                    assert rows.inventory_emits >= 1
                # The registry row carries the start, so the inventory changes.
                assert rows.rows[COMPOSITE]["working_turn_started_ms"] == started
                session = server._project_assistant_composite_session(rows.get(COMPOSITE))
                assert session["working"] is working
                for mobile_profile in (False, True):
                    [summary] = server._summary_snapshot_sessions([session], mobile=mobile_profile)
                    assert "working_turn_started_ms" in summary
                    assert summary["working_turn_started_ms"] == started
                    assert summary["working"] is working
                    assert ("assistant_activity" in summary) is not mobile_profile
                hello, snapshot = await _hello_working_state(server)
                [row] = [row for row in snapshot["sessions"] if row["stream_id"] == COMPOSITE]
                assert row["working_turn_started_ms"] == started and row["working"] is working
                assert hello["working_turn_started_ms"] == started
                live = _composite_frames(frames)[-1]
                phone = server._frame_for_client(mobile, "working.state", live)
                assert "assistant_activity" not in phone
                for payload in (hello, live, phone):
                    assert payload["elapsed_ms"] == elapsed
                    assert payload["tokens_phase"] == ("down" if working else "idle")
                assert live["assistant_activity"]["pending_count"] == 1
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("routing", "delivery", "result", "answered"),
    [
        ("routing_failed", None, "failed", "failed"),
        ("resolved", "failed", "failed", "answered"),
        ("resolved", "uncertain", "uncertain", "uncertain"),
    ],
)
def test_phone_input_results_last_until_the_final_answer(monkeypatch, routing, delivery, result, answered):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        monkeypatch.setattr(server, "_uses_mobile_summary", lambda _websocket: True)

        async def next_state(results, state):
            """Exactly one new frame, with these results only for a phone that asked."""
            [live] = _composite_frames(frames)[published:]
            assert live["assistant_activity"]["inputs"]["owed"]["response_state"] == state
            slim = {key: value for key, value in live.items() if key != "assistant_activity"}
            phone, hello = await _phone_working_states(server, live, assistant_input_results_v1=True)
            assert phone == {**slim, "assistant_input_results": results}
            assert hello["assistant_input_results"] == results
            older_phone, older_hello = await _phone_working_states(server, live)
            assert older_phone == slim
            assert "assistant_input_results" not in older_hello
            return live

        try:
            published = 0
            await composite.refresh_activity()
            await next_state({}, "acknowledged")

            published = len(_composite_frames(frames))
            await composite._update_route(
                f"{COMPOSITE}:owed", routing_state=routing, delivery_state=delivery, error_code="fixture_failure")
            live = await next_state({"owed": result}, result)
            # A phone that does not see this chat gets neither state nor results.
            assert await _phone_working_states(
                server, live, assistant_composite_v1=False, assistant_input_results_v1=True) == (None, None)

            published = len(_composite_frames(frames))
            await _publish_owed(store, "prose", "progress")
            await composite.refresh_activity()
            await next_state({"owed": result}, result)

            published = len(_composite_frames(frames))
            await _publish_owed(store, "result", "final")
            await composite.refresh_activity()
            await next_state({}, answered)
        finally:
            store.stop()

    asyncio.run(run())


def test_phone_input_results_follow_the_last_hello(monkeypatch):
    async def run():
        import json

        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        monkeypatch.setattr(server, "_uses_mobile_summary", lambda _websocket: True)
        client = _Socket()
        server._register_client(client)
        try:
            await composite.refresh_activity()
            live = _composite_frames(frames)[-1]
            for capable in (True, False, True):
                await server._dispatch(json.dumps({
                    "type": "hello",
                    "capabilities": {"assistant_composite_v1": True, "assistant_input_results_v1": capable},
                }), websocket=client)
                assert ("assistant_input_results" in server._frame_for_client(client, "working.state", live)) is capable
            server._unregister_client(client)
            assert client not in server._client_assistant_input_results_v1
        finally:
            store.stop()

    asyncio.run(run())


def test_phone_input_results_cover_the_newest_hundred_inputs(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        monkeypatch.setattr(server, "_uses_mobile_summary", lambda _websocket: True)

        def seed(conn):
            # With the four seeded inputs, 101 in total.
            _insert_route(conn, "failed-101st", 9 * 3600, "failed")
            _insert_route(conn, "failed-100th", 8 * 3600, "failed")
            for index in range(95):
                _insert_route(conn, f"newer-{index}", 100 + index)
            conn.commit()

        await store.submit(seed)
        try:
            await composite.refresh_activity()
            live = _composite_frames(frames)[-1]
            phone, hello = await _phone_working_states(server, live, assistant_input_results_v1=True)
            for payload in (phone, hello):
                assert payload["assistant_input_results"] == {"failed-100th": "failed"}
        finally:
            store.stop()

    asyncio.run(run())


def test_legacy_rows_and_other_composites_stay_sparse_and_unchanged(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        try:
            ordinary = {"stream_id": "hosta:other", "provider": "claude", "working": True}
            [summary] = server._summary_snapshot_sessions([ordinary])
            assert "working_turn_started_ms" not in summary
            # Without a direct-primary binding the composite keeps its pending clock.
            from assistant_composite import AssistantCompositeConfig
            legacy_config = AssistantCompositeConfig(enabled=True, stream_id=COMPOSITE)
            composite.env_config = composite.config = legacy_config
            await composite.refresh_activity()
            payload = composite.working_payload(int(NOW_S * 1000))
            assert "working_turn_started_ms" not in payload
            assert payload["elapsed_ms"] == SEVEN_HOURS_MS
            session = server._project_assistant_composite_session(rows.get(COMPOSITE))
            assert "working_turn_started_ms" not in session and session["working"] is True
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("first", "gap_s", "second", "elapsed"),
    [
        ("Determining… (12s · thinking)", 0.5, "Determining… (1s · thinking)", 1_000),
        # A 1 s turn, then a new one at 0 s, inside the web's smoothing window.
        ("Determining… (1s · thinking)", 1.6, "Determining… (0s · thinking)", 0),
        # A lower spinner time is a new turn even when the derived starts sit
        # within the jitter tolerance of each other.
        ("Determining… (1s · thinking)", 0.5, "Determining… (0s · thinking)", 0),
        ("Determining… (1s · thinking)", 0.25, "Determining… (0s · thinking)", 0),
        ("Determining… (1s · thinking)", 0.0, "Determining… (0s · thinking)", 0),
    ],
)
def test_back_to_back_turns_reset_without_an_idle_sample(monkeypatch, first, gap_s, second, elapsed):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        try:
            await composite.refresh_activity()
            await _capture_front_desk(presence, first)
            before = _composite_frames(frames)[-1]["working_turn_started_ms"]
            published = len(_composite_frames(frames))
            clock["s"] += gap_s
            await _capture_front_desk(presence, second)

            [live] = _composite_frames(frames)[published:]
            started = int(clock["s"] * 1000) - elapsed
            assert live["working_turn_started_ms"] != before
            assert live["working_turn_started_ms"] == started
            assert live["elapsed_ms"] == elapsed
            # An active turn at 0 s is still working, unlike idle.
            assert live["tokens_phase"] == "down"
            session = server._project_assistant_composite_session(rows.get(COMPOSITE))
            assert session["working"] is True
            # The next samples of the new turn keep its start.
            for seconds in (elapsed // 1000 + 1, elapsed // 1000 + 2):
                clock["s"] += 1
                await _capture_front_desk(presence, f"Determining… ({seconds}s · thinking)")
                payload = composite.working_payload()
                assert payload["working_turn_started_ms"] == started
                assert payload["elapsed_ms"] == int(clock["s"] * 1000) - started
        finally:
            store.stop()

    asyncio.run(run())


def test_rounded_spinner_samples_keep_one_turn_start(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        try:
            await composite.refresh_activity()
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            published = len(_composite_frames(frames))
            start = _composite_frames(frames)[-1]["working_turn_started_ms"]
            # Whole-second labels read with up to a second of capture jitter.
            for gap_s, label in ((0.9, "12s"), (0.6, "13s"), (1.4, "14s"), (0.2, "15s"), (1.3, "16s")):
                clock["s"] += gap_s
                await _observe_front_desk(presence, f"Determining… ({label} · thinking)")
            assert len(_composite_frames(frames)) == published
            assert presence.tracker.turn_started_ms(FRONT_DESK) == start
            assert composite.working_payload()["elapsed_ms"] == int(clock["s"] * 1000) - start
        finally:
            store.stop()

    asyncio.run(run())


def test_watchdog_silence_ends_the_composite_turn(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        try:
            await composite.refresh_activity()
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            clock["s"] += presence.tracker.watchdog_silence_ms / 1000
            await presence._emit_tracker_heartbeats()

            live = _composite_frames(frames)[-1]
            assert live["working_turn_started_ms"] is None
            assert live["elapsed_ms"] == 0 and live["tokens_phase"] == "idle"
            assert live["assistant_activity"]["pending_count"] == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_final_published_mid_turn_keeps_the_turn_clock(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        try:
            await composite.refresh_activity()
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            start = _composite_frames(frames)[-1]["working_turn_started_ms"]
            clock["s"] += 4
            await _publish_owed(store, "result", "final")
            await composite.refresh_activity()

            live = _composite_frames(frames)[-1]
            assert live["assistant_activity"]["pending_count"] == 0
            assert live["assistant_activity"]["oldest_pending_at"] is None
            assert live["working_turn_started_ms"] == start
            assert live["elapsed_ms"] == 16_000 and live["tokens_phase"] == "down"
        finally:
            store.stop()

    asyncio.run(run())


def test_rebind_and_close_reset_the_turn_with_counts_unchanged(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        successor = "front-desk-gen-2"

        async def rebind_assistant(**kwargs):
            return {"duplicate": False,
                    "old_binding": {"stream_id": FRONT_DESK, "generation": FRONT_DESK_GENERATION},
                    "new_binding": {"stream_id": kwargs["target_stream_id"],
                                    "generation": kwargs["target_generation"]}}

        monkeypatch.setattr(store, "rebind_assistant", rebind_assistant)
        try:
            await composite.refresh_activity()
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            counts = dict(composite.activity_snapshot())

            # The successor generation replaces the row and is already mid-turn.
            rows.rows[FRONT_DESK] = _front_desk_row(successor)
            clock["s"] += 2
            await _observe_front_desk(presence, "Determining… (3s · thinking)", generation=successor)
            await composite.rebind({"request_id": "rebind-1", "expected_revision": 0,
                                    "target_stream_id": FRONT_DESK, "target_generation": successor},
                                   actor_stream_id="hosta:lead")
            live = _composite_frames(frames)[-1]
            assert live["working_turn_started_ms"] == int(clock["s"] * 1000) - 3_000
            assert live["elapsed_ms"] == 3_000

            # A delayed capture from the predecessor generation, applied as
            # presence applies every capture, neither drives nor erases it.
            successor_start = live["working_turn_started_ms"]
            published = len(_composite_frames(frames))
            clock["s"] += 1
            await _capture_front_desk(presence, "Determining… (40s · thinking)")
            assert _composite_frames(frames)[published:] == []
            assert presence.tracker.turn_started_ms(FRONT_DESK) == successor_start
            assert composite.working_payload()["working_turn_started_ms"] == successor_start
            assert composite.working_payload()["elapsed_ms"] == 4_000

            # The successor closes while its turn is still tracked.
            published = len(_composite_frames(frames))
            await composite.target_closed(FRONT_DESK, successor)
            [closed] = _composite_frames(frames)[published:]
            assert closed["working_turn_started_ms"] is None and closed["elapsed_ms"] == 0
            assert closed["assistant_activity"] == counts
            clock["s"] += 1
            await _observe_front_desk(presence, "Determining… (6s · thinking)", generation=successor)
            assert composite.working_payload()["working_turn_started_ms"] is None
        finally:
            store.stop()

    asyncio.run(run())


def test_turn_read_needs_the_tracked_and_registered_generation(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        try:
            await _capture_front_desk(presence, "Determining… (12s · thinking)")
            start = int(NOW_S * 1000) - 12_000
            assert presence.current_turn_started_ms(FRONT_DESK, FRONT_DESK_GENERATION) == start
            assert presence.current_turn_started_ms(FRONT_DESK, "front-desk-gen-2") is None
            assert presence.current_turn_started_ms(FRONT_DESK, "") is None
            # The registry moved to a successor the tracker has not observed yet.
            rows.rows[FRONT_DESK] = _front_desk_row("front-desk-gen-2")
            assert presence.current_turn_started_ms(FRONT_DESK, FRONT_DESK_GENERATION) is None
            assert presence.current_turn_started_ms(FRONT_DESK, "front-desk-gen-2") is None
        finally:
            store.stop()

    asyncio.run(run())


def test_clearing_the_binding_emits_idle(monkeypatch):
    async def run():
        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)

        async def rebind_assistant(**kwargs):
            return {"duplicate": False,
                    "old_binding": {"stream_id": FRONT_DESK, "generation": FRONT_DESK_GENERATION},
                    "new_binding": {"stream_id": "", "generation": ""}}

        monkeypatch.setattr(store, "rebind_assistant", rebind_assistant)
        try:
            await composite.refresh_activity()
            await _observe_front_desk(presence, "Determining… (12s · thinking)")
            await composite.rebind({"request_id": "clear-1", "expected_revision": 0, "clear": True},
                                   actor_stream_id="hosta:lead")
            live = _composite_frames(frames)[-1]
            assert live["working_turn_started_ms"] is None and live["tokens_phase"] == "idle"
        finally:
            store.stop()

    asyncio.run(run())


def test_turn_change_reaches_the_cached_inventory_before_the_delayed_flush(monkeypatch):
    async def run():
        from inventory import InventoryEmitter
        from sessions import Sessions

        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        # main.run() shares one emitter between the registry and presence.
        emitter = InventoryEmitter(rows, composite.broadcast)
        rows._inventory_emitter = presence.inventory_emitter = emitter
        monkeypatch.setattr(_Rows, "emit_inventory", Sessions.emit_inventory)
        emitter.prime()
        _listen(composite, presence)
        try:
            await composite.refresh_activity()
            await _capture_front_desk(presence, "Determining… (12s · thinking)")
            clock["s"] += 0.5
            await _capture_front_desk(presence, "Determining… (1s · thinking)")

            started = int(clock["s"] * 1000) - 1_000
            assert _composite_frames(frames)[-1]["working_turn_started_ms"] == started
            # The host caches the latest inventory; a tab opened now seeds from it.
            inventory = [frame for frame in frames if frame.get("type") == "session.inventory"][-1]
            [cached] = [row for row in inventory["sessions"] if row["stream_id"] == COMPOSITE]
            assert cached["working_turn_started_ms"] == started
        finally:
            if emitter._flush_task is not None:
                emitter._flush_task.cancel()
            store.stop()

    asyncio.run(run())


def test_a_loaded_binding_change_publishes_the_successor_turn(monkeypatch):
    async def run():
        from dataclasses import replace

        store, rows, frames, composite, presence, server, clock = await _composite_fixture(monkeypatch)
        _listen(composite, presence)
        successor = "front-desk-gen-2"
        stored = {"stream_id": FRONT_DESK, "generation": FRONT_DESK_GENERATION, "revision": 1}

        async def get_assistant_binding(**_kwargs):
            return dict(stored)

        monkeypatch.setattr(store, "get_assistant_binding", get_assistant_binding)
        try:
            await composite.refresh_activity()
            # Startup loads a stored binding that differs from the environment's,
            # before any client can hold a turn; it publishes nothing.
            composite.env_config = composite.config = replace(
                composite.config, direct_primary_generation="front-desk-gen-0")
            published = len(_composite_frames(frames))
            await composite.load_binding()
            assert _composite_frames(frames)[published:] == []
            await _capture_front_desk(presence, "Determining… (1s · thinking)")
            counts = composite.activity_snapshot()

            # Restore or recovery moves the binding to a successor that presence
            # already observed mid-turn; the counts do not change.
            rows.rows[FRONT_DESK] = _front_desk_row(successor)
            clock["s"] += 1
            await _capture_front_desk(presence, "Determining… (12s · thinking)", generation=successor)
            stored.update(generation=successor, revision=2)
            published = len(_composite_frames(frames))
            await composite.load_binding()

            [live] = _composite_frames(frames)[published:]
            started = int(clock["s"] * 1000) - 12_000
            assert live["working_turn_started_ms"] == started
            assert live["elapsed_ms"] == 12_000 and live["tokens_phase"] == "down"
            assert live["assistant_activity"] == counts
            assert rows.rows[COMPOSITE]["working_turn_started_ms"] == started
            # Loading the same binding again is no change and sends nothing.
            await composite.load_binding()
            assert len(_composite_frames(frames)) == published + 1
        finally:
            store.stop()

    asyncio.run(run())
