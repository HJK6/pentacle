"""Observable cutover journeys using the existing temporary daemon harness."""

import json

import pytest

from ledger import Ledger
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_operator_wait_blocked_idle import tracking_clock
from test_thread_brief import LANE, OPERATOR
from test_thread_peer_ingress import _bind_lane_lead, setup_filing
from test_work_item_tracking import isolated_config
from thread_source_events import outbound_subjects

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
SUBSCRIPTIONS = "thread.delivery.subscriptions.enabled"
PARENT_REPORT = "thread.delivery.parent_report.enabled"


async def _baseline_switch(h, switch):
    # Exercise the product journey on both revisions. The pinned base does not
    # recognize the switch through its command, so seed its persisted value.
    def set_setting(conn):
        with conn:
            conn.execute("INSERT INTO kv(k,v) VALUES (?,'on')", (switch,))

    await h.store.submit(set_setting)


async def _carriers(h, subject):
    def read(conn):
        return [
            (row["kind"], row["recipient_stream_id"], json.loads(row["metadata"]))
            for row in conn.execute("SELECT * FROM v2_outbound_notices")
            if subject in outbound_subjects(conn, row)
        ]

    return await h.store.read_feature(read)


def test_managed_blocker_copy_has_a_row_carrier(tmp_path):
    async def journey(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("subscription.set", {
            "all_led_lanes": True, "kind": "tell", "detail": "blocker", "timing": "immediate",
        }, OPERATOR)

        async def blocker(identity):
            receipt = await h.tell(to_stream_id=SEAT_B, tell_id=identity, text="BLOCKER Fixture")
            assert receipt["submission_confirmed"]
            await filing.tick()
            return await _carriers(h, ("tell", SEAT_B, "tell:" + identity))

        legacy = await blocker("legacy-blocker")
        assert [(kind, seat) for kind, seat, _ in legacy] == [("spec_completion_subscription", SEAT_A)]
        await _baseline_switch(h, SUBSCRIPTIONS)
        current = await blocker("switched-blocker")
        assert h.inputs_at(SEAT_B) == 2
        assert [(kind, seat) for kind, seat, _ in current] == [("thread_delivery", SEAT_A)]

    _run(tmp_path, journey, front_desk=True)


def test_terminal_report_uses_parent_row_carrier(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    import thread_tags as tags
    from ledger import child_report_ready_tell_id

    async def journey(h):
        _, filing = await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_B)
        count = 0

        async def paste(name, text, *, on_enter=None):
            nonlocal count
            count += 1
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(SEAT_B, {
                "stream_id": SEAT_B, "kind": "USER", "provider": "claude",
                "text": text, "timestamp": tags.timestamp(),
            }, identity=f"report-ready-{count}", limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)

        def set_parent(conn):
            with conn:
                conn.execute("UPDATE sessions SET parent_stream_id=? WHERE host || ':' || session_name=?",
                             (SEAT_B, SENDER))

        await h.store.submit(set_parent)
        await h.sessions.refresh()

        async def terminal(identity):
            response = await h.server._on_report({
                "type": "report", "from_stream_id": SENDER, "report_id": identity,
                "msg_id": 0, "status": "done", "summary": "I filed a terminal report",
                "findings": [], "no_findings": True, "next_action": "Read the report", "_auth_context": h.peer(),
            })
            assert response["durability_ack"]
            receipt = response["notice_delivery"]
            assert receipt["tell_id"] == child_report_ready_tell_id(identity)
            assert receipt["to_stream_id"] == SEAT_B
            assert isinstance(receipt["ledger_row_id"], int)
            assert receipt["delivery_status"] == "delivered"
            await filing.tick()
            return await _carriers(h, ("report", SENDER, identity))

        legacy = await terminal("legacy-report")
        assert [(kind, seat) for kind, seat, _ in legacy] == [("report", SEAT_B)]
        await _baseline_switch(h, PARENT_REPORT)
        current = await terminal("switched-report")
        assert [(kind, seat) for kind, seat, _ in current] == [("thread_delivery", SEAT_B)]
        assert await terminal("switched-report") == current
        assert count == 2

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("same_target", [False, True])
def test_failed_report_reaches_parent_and_lane_owner_once(tmp_path, same_target):
    from ledger import child_report_ready_tell_id
    from thread_request import delivery_id

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("setting.set", {"name": PARENT_REPORT, "value": "on"}, OPERATOR)
        h.server.ledger = Ledger(h.store, sessions=h.sessions)
        parent = SEAT_B if same_target else SEAT_A

        def bind_parent(conn):
            with conn:
                conn.execute("UPDATE sessions SET parent_stream_id=? WHERE host || ':' || session_name=?",
                             (parent, SENDER))

        await h.store.submit(bind_parent)
        await h.sessions.refresh()
        identity = "placed-failure-report"
        response = await h.server._on_report({
            "type": "report", "from_stream_id": SENDER, "report_id": identity,
            "msg_id": 0, "status": "error", "reason": "fixture failure",
            "summary": "A placed failure for the current lane owner",
            "findings": [], "no_findings": True,
            "next_action": "Read the recorded result", "_auth_context": h.peer(),
        })
        assert response["durability_ack"]
        subject = ("report", SENDER, identity)
        current = await _carriers(h, subject)
        expected = {parent: child_report_ready_tell_id(identity)}
        if not same_target:
            expected[SEAT_B] = delivery_id(subject, "lane_owner")
        assert len(current) == len(expected)
        assert {seat: meta.get("logical_delivery_id") or child_report_ready_tell_id(identity)
                for kind, seat, meta in current if kind == "thread_delivery"} == expected

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_resolved_reminder_uses_existing_input_fence(tmp_path, monkeypatch, tracking_clock):
    from test_operator_wait_blocked_idle import FD, seed_blocked
    from test_work_item_reminder_routing import LEAD, record_recipient_input, sweep
    from test_work_item_tracking import instance
    from test_work_lane_alert_sink import adopt
    from thread_delivery_shadow import DeliveryShadow
    from thread_ledger import ThreadLedger

    async with instance(tmp_path) as harness:
        lane = await adopt(harness, kind="stale")
        ledger = ThreadLedger(harness.store, harness.composite, shadow=DeliveryShadow())
        await ledger.initialize()
        for switch in ("thread.filing.enabled", SUBSCRIPTIONS):
            await ledger.request("setting.set", {"name": switch, "value": "on"}, OPERATOR)
        inputs = record_recipient_input(harness, monkeypatch)
        await seed_blocked(harness, tracking_clock[0])
        await sweep(harness, tracking_clock)

        def read(conn):
            return [dict(row) for row in conn.execute("""SELECT * FROM v2_outbound_notices
                WHERE kind='thread_delivery' AND json_extract(metadata,'$.tracking_resolved')=1""")]

        pending, = await harness.store.read_feature(read)
        assert pending["recipient_stream_id"] == LEAD
        claimed = await harness.store.claim_outbound_notice(
            pending["notice_id"], owner=harness.queue.owner, lease_s=harness.queue.config.lease_s, force=True)
        await harness.store.apply_work_lane_operation(
            stream_id="fixture:assistant", request_id="retire-current-lead", operation="set_lead", lane_id=lane["lane_id"],
            expected_lane_version=lane["version"], payload={"lead": None}, actor_stream_id=FD,
            actor_generation=harness.origin["session_generation"], binding_name=harness.composite.config.name,
            env_binding=harness.composite._env_binding(),
        )
        assert await harness.queue._deliver_claimed(claimed) == "retry"
        assert inputs == []
        assert await harness.queue.deliver_now(pending["notice_id"])
        assert [recipient for recipient, _ in inputs] == [FD]
        current, = await harness.store.read_feature(read)
        assert current["notice_id"] == pending["notice_id"] and current["delivered_at"]
