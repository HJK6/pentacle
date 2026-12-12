"""Step 1 retirement journeys: managed desk copies and item reminders use only the resolver rows."""

import json

import pytest

from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_operator_wait_blocked_idle import seed_blocked, tracking_clock
from test_thread_brief import OPERATOR
from test_thread_peer_ingress import _bind_lane_lead, setup_filing
from test_work_item_reminder_routing import LEAD, sweep
from test_work_item_tracking import instance, isolated_config
from test_work_lane_alert_sink import adopt
from thread_source_events import outbound_subjects

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
SUBSCRIPTIONS = "thread.delivery.subscriptions.enabled"


def _retired_selectors(monkeypatch):
    import thread_subscription

    def retired(*args, **kwargs):
        pytest.fail("a retired legacy selector ran for new traffic")

    for name in ("legacy_decision", "admit"):
        monkeypatch.setattr(thread_subscription, name, retired, raising=False)


async def _reminders(store):
    def read(conn):
        return [dict(row) | {"meta": json.loads(row["metadata"])} for row in conn.execute(
            """SELECT * FROM v2_outbound_notices WHERE notice_id LIKE 'tracking:%' ORDER BY rowid""")]

    return await store.read_feature(read)


async def _admission(store, surface, subject):
    def read(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_thread_filing_state'").fetchone():
            return None
        row = conn.execute("""SELECT reply_state FROM v2_thread_filing_state
            WHERE source=? AND subject_stream=? AND subject_id=?""",
            (f"delivery_cutover:{surface}:{subject[0]}", subject[1], subject[2])).fetchone()
        return json.loads(row[0]) if row else None

    return await store.read_feature(read)


def test_blocker_copy_uses_the_row_without_the_retired_switch(tmp_path, monkeypatch):
    """Journey: an addressed blocker on a led lane gets its managed desk copy from the rows alone."""
    _retired_selectors(monkeypatch)

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("subscription.set", {
            "all_led_lanes": True, "kind": "tell", "detail": "blocker", "timing": "immediate",
        }, OPERATOR)
        receipt = await h.tell(to_stream_id=SEAT_B, tell_id="retired-blocker", text="BLOCKER Fixture")
        assert receipt["submission_confirmed"]
        await filing.tick()
        subject = ("tell", SEAT_B, "tell:retired-blocker")

        def carriers(conn):
            return [(row["kind"], row["recipient_stream_id"]) for row in conn.execute("SELECT * FROM v2_outbound_notices")
                    if subject in outbound_subjects(conn, row)]

        assert await h.store.read_feature(carriers) == [("thread_delivery", SEAT_A)]
        saved = await _admission(h.store, "subscription", subject)
        assert saved["legacy"] is None and saved["comparison"] == "retired"
        result = await ledger.request("audit", {}, OPERATOR)
        audit = result["delivery_cutover"]["subscription"]
        assert (audit["retired"], audit["agree"], audit["different"]) == (1, 0, 0)
        assert "resolver active subscription: 1 admissions, 0 agree, 0 differ, 1 retired" in result["text"]

    _run(tmp_path, journey, front_desk=True)


def test_retired_switch_refuses_off_and_reads_back_effective_on(tmp_path):
    """Journey: a store that already holds off upgrades to the resolver, reads back retired and still copies a blocker."""
    async def journey(h):
        def stored_off(conn):
            with conn:
                conn.execute("INSERT INTO kv(k,v) VALUES (?, 'off')", (SUBSCRIPTIONS,))

        await h.store.submit(stored_off)
        ledger, filing = await setup_filing(h)
        readback = await ledger.request("setting.get", {"name": SUBSCRIPTIONS}, OPERATOR)
        assert (readback["value"], readback.get("retired")) == ("on", True)
        with pytest.raises(ValueError, match="thread_setting_retired"):
            await ledger.request("setting.set", {"name": SUBSCRIPTIONS, "value": "off"}, OPERATOR)

        # The stored off is not in effect: the next blocker still gets its row-decided desk copy.
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("subscription.set", {
            "all_led_lanes": True, "kind": "tell", "detail": "blocker", "timing": "immediate",
        }, OPERATOR)
        receipt = await h.tell(to_stream_id=SEAT_B, tell_id="stored-off-blocker", text="BLOCKER Fixture")
        assert receipt["submission_confirmed"]
        await filing.tick()
        subject = ("tell", SEAT_B, "tell:stored-off-blocker")
        carriers = await h.store.read_feature(lambda conn: [
            (row["kind"], row["recipient_stream_id"]) for row in conn.execute("SELECT * FROM v2_outbound_notices")
            if subject in outbound_subjects(conn, row)])
        assert carriers == [("thread_delivery", SEAT_A)]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("filing", ["on", "off"])
async def test_item_reminder_resolves_with_only_its_admission(tmp_path, monkeypatch, tracking_clock, filing):
    """Journey: a verified item reminder resolves through the rows whatever filing is set to."""
    from thread_delivery_shadow import DeliveryShadow
    from thread_ledger import ThreadLedger

    async with instance(tmp_path) as harness:
        await adopt(harness, kind="stale")
        ledger = ThreadLedger(harness.store, harness.composite, shadow=DeliveryShadow())
        await ledger.initialize()
        await ledger.request("setting.set", {"name": "thread.filing.enabled", "value": filing}, OPERATOR)
        entries = await harness.store.read_feature(
            lambda conn: conn.execute("SELECT count(*) FROM v2_thread_entries").fetchone()[0])
        await seed_blocked(harness, tracking_clock[0])
        await sweep(harness, tracking_clock)
        reminder, = await _reminders(harness.store)
        assert (reminder["kind"], reminder["recipient_stream_id"]) == ("thread_delivery", LEAD)
        assert reminder["meta"]["tracking_resolved"] is True
        saved = await _admission(harness.store, "tracking", ("notice", "", reminder["notice_id"]))
        assert saved["legacy"] is None and saved["comparison"] == "retired"
        if filing == "off":
            assert await harness.store.read_feature(
                lambda conn: conn.execute("SELECT count(*) FROM v2_thread_entries").fetchone()[0]) == entries


@pytest.mark.asyncio
async def test_failed_admission_write_keeps_the_reminder_for_the_next_pass(tmp_path, monkeypatch, tracking_clock):
    """Journey: one failed admission write rolls the pass back; the next pass sends the reminder."""
    import thread_delivery_cutover
    from thread_delivery_shadow import DeliveryShadow
    from thread_ledger import ThreadLedger

    async with instance(tmp_path) as harness:
        await adopt(harness, kind="stale")
        ledger = ThreadLedger(harness.store, harness.composite, shadow=DeliveryShadow())
        await ledger.initialize()
        native = thread_delivery_cutover.record
        failures = []

        def record(conn, surface, *args, **kwargs):
            if surface == "tracking" and not failures:
                failures.append(surface)
                raise RuntimeError("fixture admission write failed")
            return native(conn, surface, *args, **kwargs)

        monkeypatch.setattr(thread_delivery_cutover, "record", record)
        await seed_blocked(harness, tracking_clock[0])

        def sequences(conn):
            return {row[0]: row[1] for row in conn.execute("SELECT spec_id,sequence FROM v2_item_tracking")}

        before = await harness.store.read_feature(sequences)
        with pytest.raises(RuntimeError, match="fixture admission write failed"):
            await sweep(harness, tracking_clock)
        assert await _reminders(harness.store) == []
        # The failed pass rolled back: no reminder sequence advanced.
        assert await harness.store.read_feature(sequences) == before
        await sweep(harness, tracking_clock)
        assert await harness.store.read_feature(sequences) != before
        reminder, = await _reminders(harness.store)
        assert reminder["kind"] == "thread_delivery" and failures == ["tracking"]
        assert await _admission(harness.store, "tracking", ("notice", "", reminder["notice_id"]))


@pytest.mark.asyncio
async def test_store_without_a_ledger_still_resolves_the_reminder(tmp_path, monkeypatch, tracking_clock):
    """Journey: a store-only embedding resolves the reminder from the default rows and skips the admission."""
    async with instance(tmp_path) as harness:
        await adopt(harness, kind="stale")
        await seed_blocked(harness, tracking_clock[0])
        await sweep(harness, tracking_clock)
        reminder, = await _reminders(harness.store)
        assert (reminder["kind"], reminder["recipient_stream_id"]) == ("thread_delivery", LEAD)
        assert reminder["meta"]["thread_subject"] == ["notice", "", reminder["notice_id"]]
        assert await _admission(harness.store, "tracking", ("notice", "", reminder["notice_id"])) is None


@pytest.mark.asyncio
async def test_pre_retirement_reminder_keeps_its_claim_decoder(tmp_path, monkeypatch, tracking_clock):
    """Journey: a reminder queued before retirement is still decoded at claim to the current qualified lead."""
    import work_item_tracking
    from test_work_item_tracking import FIRST

    async with instance(tmp_path) as harness:
        await adopt(harness, kind="stale")
        await seed_blocked(harness, tracking_clock[0])

        def legacy(conn):
            with conn:
                conn.execute("""INSERT INTO v2_item_tracking(spec_id,occurrence,opened_at,notice_id,verified,sequence)
                    VALUES (?,1,?,'tracking:legacy-fixture',1,1)""", (FIRST, "2026-12-10T00:00:00Z"))

        await harness.store.submit(legacy)
        recipient = await harness.store.read_feature(lambda conn: work_item_tracking.notice_recipient_conn(
            conn, "tracking:legacy-fixture", {"spec_id": FIRST}, None))
        assert recipient[0] == LEAD


@pytest.mark.asyncio
async def test_desk_escalation_resolves_through_its_own_row(tmp_path, monkeypatch, tracking_clock):
    """Journey: the fourth repeat's desk escalation is admitted by its own row, never a desk fallback."""
    from test_operator_wait_blocked_idle import FD, timestamp
    from test_work_item_reminder_routing import record_recipient_input
    from test_work_item_tracking import REPEAT_SECONDS, dispatch

    monkeypatch.setattr("store_routing._routing_iso_now", lambda: timestamp(tracking_clock[0]))
    async with instance(tmp_path) as harness:
        await adopt(harness, kind="stale")
        record_recipient_input(harness, monkeypatch)
        await seed_blocked(harness, tracking_clock[0])
        await sweep(harness, tracking_clock)
        assert await dispatch(harness) == 1
        for _ in range(4):
            tracking_clock[0] += REPEAT_SECONDS + 1
            await sweep(harness, tracking_clock)
            await dispatch(harness)
        await sweep(harness, tracking_clock)
        await dispatch(harness)
        copy, = [row for row in await _reminders(harness.store) if row["notice_id"].endswith(":desk")]
        assert (copy["kind"], copy["recipient_stream_id"]) == ("thread_delivery", FD)
        assert copy["meta"]["tracking_resolved"] is True and copy["meta"]["lane_lead"][0] == LEAD
        assert copy["meta"]["thread_subject"] == ["notice", "", copy["notice_id"]]


@pytest.mark.parametrize("placed", [False, True])
def test_shadow_marks_the_retired_comparators_unavailable(tmp_path, placed):
    """Journey: the shadow never compares against the retired subscription or reminder selectors."""
    import thread_delivery_resolver as resolver
    from test_thread_brief import LANE
    from thread_delivery_shadow import _legacy_lookups

    async def journey(h):
        await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        place = {"lane": LANE, "work_item": "spec_fixture"} if placed else {}
        event = resolver.Event(("notice", "", "tracking:fixture"), "notice", "work_item_tracking", place, "daemon", 0)
        lookups = await h.store.read_feature(lambda conn: _legacy_lookups(
            conn, event, h.composite, (SEAT_B, h.gen[SEAT_B]), (SEAT_A, h.gen[SEAT_A])))
        assert {site: lookups[site] for site in ("subscription", "tracking_reconcile", "tracking_claim")} == {
            site: {"reason": "retired"} for site in ("subscription", "tracking_reconcile", "tracking_claim")}
        assert "reason" not in lookups["lane_store"] if placed else lookups["lane_store"] == {"reason": "unplaced"}

    _run(tmp_path, journey, front_desk=True)
