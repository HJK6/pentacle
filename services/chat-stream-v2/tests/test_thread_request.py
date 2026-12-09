"""Requests through the real ledger verb, the resolver rows and the outbox.

The portable fixture replaces only pane I/O. Delivery entries come from the
existing Part C projection of the outbox rows the request path inserts.
"""
import json
import time

import pytest

from claude_jsonl_norm import strip_peer_delivery_envelope
from outbound_notices import OutboundNoticeQueue
import thread_tags as tags
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_brief import LANE, OPERATOR
from test_thread_peer_ingress import _bind_lane_lead, setup_filing
from thread_subscription import NOTICE_KIND

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")

SWITCH = "thread.delivery.request.enabled"
OTHER_LANE = "wl-request-other"


def _seat(h, stream):
    return {"token_verified": True, "stream_id": stream, "session_generation": h.gen[stream]}


async def _switch_on(ledger):
    await ledger.request("setting.set", {"name": SWITCH, "value": "on"}, OPERATOR)


async def _notices(h):
    rows = await h.store.submit(lambda conn: conn.execute(
        "SELECT notice_id,recipient_stream_id,kind,body,metadata FROM v2_outbound_notices WHERE kind=?",
        (NOTICE_KIND,)).fetchall())
    return [dict(row) | {"metadata": json.loads(row["metadata"])} for row in rows]


async def _entry(ledger, h, identity):
    rows = await h.store.read_feature(lambda conn: conn.execute(
        "SELECT * FROM v2_thread_entries WHERE subject_kind='request' AND subject_id=?",
        (identity,)).fetchall())
    assert len(rows) == 1, rows
    return dict(rows[0]) | {"pointer": json.loads(rows[0]["pointer_json"])}


async def _unassign(h, stream):
    def clear(conn):
        with conn:
            conn.execute("""UPDATE sessions SET assigned_spec_id=NULL, spec_ids=NULL, parent_stream_id=NULL
                WHERE host || ':' || session_name=?""", (stream,))
    await h.store.submit(clear)


def test_switch_off_refuses_with_the_old_route_and_files_nothing(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        assert (await ledger.request("setting.get", {"name": SWITCH}, OPERATOR))["value"] == "off"
        with pytest.raises(ValueError) as refused:
            await ledger.request("request", {"words": "Need a review", "request_id": "off-1"}, h.peer())
        assert str(refused.value).startswith("thread_request_off")
        assert "lane lead" in str(refused.value)
        count = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT COUNT(*) FROM v2_thread_entries WHERE subject_kind='request'").fetchone()[0])
        assert count == 0 and await _notices(h) == []

    _run(tmp_path, body, front_desk=True)


def test_led_lane_request_reaches_the_lead_only_and_blocked_adds_the_desk(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)

        result = await ledger.request("request", {"words": "Need the gate slot", "request_id": "led-1"}, h.peer())
        entry = await _entry(ledger, h, "led-1")
        assert (entry["entry_kind"], entry["detail"], entry["author"]) == ("request", "none", SENDER)
        assert entry["pointer"]["placement"]["lane"] == LANE
        [notice] = await _notices(h)
        assert notice["recipient_stream_id"] == SEAT_B
        assert notice["metadata"]["root_generation"] == h.gen[SEAT_B]
        assert notice["metadata"]["thread_subject"] == ["request", SENDER, "led-1"]
        assert notice["metadata"]["logical_delivery_id"] == notice["notice_id"]
        assert SENDER in notice["body"] and LANE in notice["body"] and "Need the gate slot" in notice["body"]
        assert [(item["role"], item["timing"]) for item in result["deliveries"]] == [("lane_owner", "immediate")]

        again = await ledger.request("request", {"words": "Need the gate slot", "request_id": "led-1"}, h.peer())
        assert again["request_id"] == "led-1" and len(await _notices(h)) == 1

        await ledger.request("request", {"words": "Blocked on review", "blocked": True,
                                         "request_id": "led-2"}, h.peer())
        assert (await _entry(ledger, h, "led-2"))["detail"] == "blocked"
        blocked = [row for row in await _notices(h) if row["metadata"]["thread_subject"][2] == "led-2"]
        assert sorted(row["recipient_stream_id"] for row in blocked) == sorted([SEAT_A, SEAT_B])

    _run(tmp_path, body, front_desk=True)


def test_unplaced_and_unled_requests_reach_the_desk_with_the_reason(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _switch_on(ledger)
        await _unassign(h, SENDER)
        await ledger.request("request", {"words": "Who owns this?", "request_id": "unplaced-1"}, h.peer())
        entry = await _entry(ledger, h, "unplaced-1")
        assert entry["pointer"]["placement"]["unknown"] == "no_assignment"
        [notice] = await _notices(h)
        assert notice["recipient_stream_id"] == SEAT_A and "no_assignment" in notice["body"]

        await ledger.request("request", {"words": "Unled lane", "lane": LANE, "request_id": "unled-1"}, h.peer())
        assert (await _entry(ledger, h, "unled-1"))["pointer"]["placement"]["basis"] == "override"
        unled = [row for row in await _notices(h) if row["metadata"]["thread_subject"][2] == "unled-1"]
        assert [row["recipient_stream_id"] for row in unled] == [SEAT_A]

        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["request_coverage"]["reasons"] == {"no_assignment": 1}

    _run(tmp_path, body, front_desk=True)


def test_rebind_moves_the_next_request_and_the_delivery_entry_points_at_it(tmp_path, monkeypatch):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target in {SEAT_A, SEAT_B})
        inputs = []
        names = {stream.split(":", 1)[1]: stream for stream in (SEAT_A, SEAT_B)}

        async def paste(name, text, *, on_enter=None):
            inputs.append((names[name], text))
            if on_enter:
                on_enter(time.monotonic())
            identity = f"request-input-{len(inputs)}"
            await h.store.append_session_event(names[name], {
                "stream_id": names[name], "kind": "USER", "provider": "claude",
                "text": strip_peer_delivery_envelope(text), "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_filing = filing
        await ledger.request("request", {"words": "First need", "request_id": "bind-1"}, h.peer())
        await queue.drain_once()
        assert [target for target, _ in inputs] == [SEAT_B]

        await _bind_lane_lead(h, SEAT_A)
        await ledger.request("request", {"words": "Second need", "request_id": "bind-2"}, h.peer())
        await queue.drain_once()
        assert [target for target, _ in inputs] == [SEAT_B, SEAT_A]

        await filing.tick()
        deliveries = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT pointer_json FROM v2_thread_entries WHERE entry_kind='delivery'").fetchall())
        sources = [json.loads(row[0])["sources"] for row in deliveries]
        assert [["request", SENDER, "bind-1"]] in sources and [["request", SENDER, "bind-2"]] in sources

    _run(tmp_path, body, front_desk=True)


def test_lead_edits_only_its_own_lane_rows_above_the_floor(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        lead = _seat(h, SEAT_B)

        listed = await ledger.request("rows.list", {"lane": LANE}, lead)
        assert {(row["kind"], row["detail"], row["timing"], row["is_default"]) for row in listed["rows"]} >= {
            ("request", "none", "immediate", True), ("request", "blocked", "immediate", True)}
        changed = await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                                    "timing": "record_only"}, lead)
        assert changed["row"]["timing"] == "record_only" and changed["row"]["set_by"] == SEAT_B

        result = await ledger.request("request", {"words": "Quiet need", "request_id": "quiet-1"}, h.peer())
        assert await _notices(h) == []
        assert [(item["role"], item["timing"]) for item in result["deliveries"]] == [("lane_owner", "record_only")]

        for args, code in (
                ({"lane": LANE, "kind": "request", "detail": "blocked", "timing": "record_only"}, "thread_rows_floor"),
                ({"lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake"},
                 "thread_rows_timing_unavailable"),
                ({"lane": OTHER_LANE, "kind": "request", "detail": "none", "timing": "dropped"},
                 "thread_ledger_unauthorized")):
            with pytest.raises(ValueError) as refused:
                await ledger.request("rows.set", args, lead)
            assert str(refused.value).startswith(code)
        with pytest.raises(ValueError) as refused:
            await ledger.request("rows.remove", {"lane": LANE, "kind": "request", "detail": "blocked"}, lead)
        assert str(refused.value).startswith("thread_rows_floor")
        with pytest.raises(ValueError) as refused:
            await ledger.request("rows.list", {"lane": LANE}, h.peer())
        assert str(refused.value).startswith("thread_ledger_unauthorized")

        removed = await ledger.request("rows.remove", {"lane": LANE, "kind": "request", "detail": "none"}, lead)
        assert removed["removed"]
        await ledger.request("request", {"words": "Loud need", "request_id": "loud-1"}, h.peer())
        assert [row["recipient_stream_id"] for row in await _notices(h)] == [SEAT_B]
        desk = await ledger.request("subscription.list", {}, OPERATOR)
        assert all(row["role"] == "desk" for row in desk["rows"])

    _run(tmp_path, body, front_desk=True)


def test_a_non_default_row_replaces_its_roles_defaults():
    from thread_delivery_resolver import Event, resolve

    event = Event(("request", "test:seat", "r"), "request", "none", {"lane": "wl-fixture"}, "test:seat", 9)
    rows = [
        dict(id="default", role="lane_owner", selector="any", selector_value="", kind="request",
             detail="none", timing="immediate", after_position=0, is_default=True),
        dict(id="lane", role="lane_owner", selector="lane", selector_value="wl-fixture", kind="request",
             detail="none", timing="record_only", after_position=3, is_default=False),
    ]
    lead = ("test:lead", "generation")
    [decision] = resolve(event, rows, desk=("test:desk", "g"), owner=lead, led=True, parent=None)
    assert (decision.rule, decision.timing) == ("lane", "record_only")
    [fallback] = resolve(event, rows[:1], desk=("test:desk", "g"), owner=lead, led=True, parent=None)
    assert fallback.rule == "default"
