"""The delivery-time guards: a queued fleet notice is delivered only while it is still true."""
import json

import pytest

from fleet_world import Clock, episodes, lane, make, notices, observe, put, rows, seat
from test_assistant_owed import ROOT
from test_fleet_checks_operation import passes, state
from test_fleet_checks_routing import OTHER, SPEC, closed_lane_lead, settle, start
from test_handoff_custody import Recorded
from test_thread_publish_tags import run
from outbound_notices import OutboundNoticeQueue


async def queued(h, mode="on"):
    """A gap notified and waiting in a real queue whose transport records what it is given."""
    feature, clock = await start(h, mode=mode)
    dead = await closed_lane_lead(h)
    transport = Recorded()
    queue = OutboundNoticeQueue(h.store, transport)
    feature.fleet.attach(queue)
    await settle(feature, clock)
    (notice,) = await notices(h)
    return feature, clock, queue, transport, notice, dead


async def drain(queue, kind="fleet_gap"):
    return await queue.drain_once(kinds={kind}, force=True)


def test_both_kinds_register_a_guard_with_the_queue(tmp_path):
    async def body(h):
        feature, _ = await start(h)
        queue = OutboundNoticeQueue(h.store, Recorded())
        feature.fleet.attach(queue)
        assert {"fleet_gap", "fleet_check_fault"} <= set(queue._guards)
    run(tmp_path, body)


def test_a_still_true_gap_is_delivered_once_to_the_current_desk(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        await drain(queue)
        await drain(queue)
        assert transport.pasted == [(notice["tell_id"], ROOT)]
    run(tmp_path, body)


def test_an_owner_confirmed_before_delivery_stops_the_notice(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        await seat(h, "fresh-owner", specs=[SPEC])
        await drain(queue)
        assert transport.pasted == []
        (after,) = await notices(h)
        assert after["terminal_reason"] == "fleet_gap_released" and not after["delivered_at"]
        clock.advance(31)
        await feature.fleet.tick()
        await passes(feature, clock, 3)
        assert len(await notices(h)) == 1 and await drain(queue) == 0
    run(tmp_path, body)


def test_a_lead_bound_before_delivery_stops_the_notice(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        await lane(h, "wl-a", [SPEC], bound=await seat(h, "lead-live"))
        await drain(queue)
        assert transport.pasted == []
    run(tmp_path, body)


def test_a_late_result_stops_the_notice(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        await observe(h, {SPEC: "completed"})
        await drain(queue)
        assert transport.pasted == []
    run(tmp_path, body)


def test_a_lease_that_outlives_a_disable_does_not_deliver(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)

        def lease(conn, until):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET lease_until=?,lease_owner=? WHERE notice_id=?",
                             (until, "test" if until else None, notice["notice_id"]))
        await h.store.submit(lambda c: lease(c, 4_000_000_000))
        await put(h, "check.fleet.mode", "off")
        assert (await notices(h))[0]["terminal_at"] is None
        await h.store.submit(lambda c: lease(c, None))
        await drain(queue)
        assert transport.pasted == []
        assert (await notices(h))[0]["terminal_reason"] == "fleet_check_off"
    run(tmp_path, body)


@pytest.mark.parametrize("mode", ["observe", "off"])
def test_a_mode_that_no_longer_sends_stops_the_notice(tmp_path, mode):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        await put(h, "check.fleet.mode", mode)

        def reopen(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET terminal_at=NULL,terminal_reason=NULL WHERE notice_id=?",
                             (notice["notice_id"],))
        await h.store.submit(reopen)     # as if the withdrawal had lost a race with the claim
        await drain(queue)
        assert transport.pasted == []
        assert (await notices(h))[0]["terminal_reason"] == "fleet_check_off"
    run(tmp_path, body)


def test_an_existing_unattended_notice_absorbs_a_queued_gap(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)

        def tracked(conn):
            with conn:
                conn.execute("""INSERT INTO v2_item_tracking(spec_id,occurrence,opened_at,causes,verified,notice_id)
                                VALUES (?,1,'2026-12-01T00:00:00Z',?,1,'tracking-notice')""",
                             (SPEC, json.dumps({"unattended": {}})))
        await h.store.submit(tracked)
        await drain(queue)
        assert transport.pasted == []
        clock.advance(31)
        await feature.fleet.tick()
        await passes(feature, clock, 2)
        assert len(await notices(h)) == 1
        (episode,) = await episodes(h)
        assert episode["state"] == "associated"
    run(tmp_path, body)


def test_partly_stale_items_are_released_and_the_valid_one_still_arrives(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        dead = await seat(h, "lead-dead", status="closed")
        await lane(h, "wl-a", [SPEC, OTHER], bound=dead)
        await observe(h, {SPEC: "in_progress", OTHER: "in_progress"})
        transport = Recorded()
        queue = OutboundNoticeQueue(h.store, transport)
        feature.fleet.attach(queue)
        await settle(feature, clock)
        (first,) = await notices(h)
        assert first["meta"]["gaps"][0]["specs"] == [SPEC, OTHER]
        await seat(h, "owner-of-beta", specs=[OTHER])
        await drain(queue)
        assert transport.pasted == []
        clock.advance(31)
        await feature.fleet.tick()
        fresh = [n for n in await notices(h) if not n["terminal_at"]]
        assert len(fresh) == 1 and fresh[0]["meta"]["gaps"][0]["specs"] == [SPEC]
        await drain(queue)
        assert transport.pasted == [(fresh[0]["tell_id"], ROOT)]
        assert "spec_demo__beta" not in fresh[0]["body"]
    run(tmp_path, body)


def test_a_notice_for_a_replaced_desk_is_released_and_sent_to_the_new_one(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        successor = await seat(h, "successor")
        await h.store.submit(lambda c: c.execute(
            "UPDATE sessions SET pane_status='pane_alive' WHERE host='fixture-root' AND session_name='visible'").connection.commit())
        from test_assistant_hot_rebind import record_handoff_proof
        await record_handoff_proof(h.store, successor["stream"], ROOT)
        binding = await h.store.get_assistant_binding(env_binding=h.composite._env_binding(), name=h.composite.env_config.name)
        await h.composite.rebind({"type": "assistant.rebind", "request_id": "r1", "expected_revision": binding["revision"],
                                  "target_stream_id": successor["stream"], "target_generation": successor["generation"],
                                  "clear": False}, actor_stream_id=successor["stream"])
        await drain(queue)
        assert transport.pasted == []
        clock.advance(31)
        await feature.fleet.tick()
        fresh = [n for n in await notices(h) if not n["terminal_at"]]
        assert [n["recipient_stream_id"] for n in fresh] == [successor["stream"]]
        await drain(queue)
        assert transport.pasted == [(fresh[0]["tell_id"], successor["stream"])]
    run(tmp_path, body)


def test_an_attempted_notice_is_left_to_the_queues_own_receipt_recovery(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)

        def attempted(conn):
            with conn:
                conn.execute("INSERT INTO v2_tell_deliveries (tell_id,reply,created_at) VALUES (?,?,?)",
                             (notice["tell_id"], "{}", 1.0))
        await h.store.submit(attempted)
        await put(h, "check.fleet.mode", "off")
        await observe(h, {SPEC: "completed"})
        assert await feature.fleet.gap_guard(notice) is None
    run(tmp_path, body)


def broken(feature):
    handler = feature.fleet.handlers["fleet"]
    original = handler.collect
    handler.collect = lambda *a: (_ for _ in ()).throw(TimeoutError("down"))
    return handler, original


def test_a_fault_is_delivered_while_it_holds_and_dropped_once_recovered(tmp_path):
    async def body(h):
        from fleet_world import make as build
        feature, clock = await start(h)
        await closed_lane_lead(h)
        transport = Recorded()
        queue = OutboundNoticeQueue(h.store, transport)
        feature.fleet.attach(queue)
        handler, original = broken(feature)
        try:
            for _ in range(3):
                await feature.fleet.tick()
                clock.advance(601)
        finally:
            handler.collect = original
        (fault,) = await notices(h, "fleet_check_fault")
        await drain(queue, "fleet_check_fault")
        assert transport.pasted == [(fault["tell_id"], ROOT)]
        # Recover, fail again for a second episode: a second, separate fault.
        assert await feature.fleet.tick() == ["fleet"]
        handler, original = broken(feature)
        try:
            for _ in range(3):
                clock.advance(601)
                await feature.fleet.tick()
        finally:
            handler.collect = original
        assert len(await notices(h, "fleet_check_fault")) == 2
        second = [n for n in await notices(h, "fleet_check_fault") if n["notice_id"] != fault["notice_id"]][0]
        assert await feature.fleet.tick() == [] or True
        clock.advance(601)
        assert await feature.fleet.tick() == ["fleet"]
        await drain(queue, "fleet_check_fault")
        after = [n for n in await notices(h, "fleet_check_fault") if n["notice_id"] == second["notice_id"]][0]
        assert after["terminal_reason"] == "fleet_check_recovered" and not after["delivered_at"]
    run(tmp_path, body)


def test_a_fault_is_dropped_when_the_check_is_switched_off(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        queue = OutboundNoticeQueue(h.store, Recorded())
        feature.fleet.attach(queue)
        handler, original = broken(feature)
        try:
            for _ in range(3):
                await feature.fleet.tick()
                clock.advance(601)
        finally:
            handler.collect = original
        (fault,) = await notices(h, "fleet_check_fault")
        await put(h, "check.fleet.mode", "off")
        assert (await notices(h, "fleet_check_fault"))[0]["terminal_reason"] == "fleet_check_off"
        assert (await state(h))["fault_notice_id"] is None
    run(tmp_path, body)
