"""A queued fleet notice is judged on the item's membership now, and a bounded check never guesses past its bound."""
import pytest

import fleet_checks
from fleet_world import lane, notices, observe, rows, seat
from test_fleet_checks_guards import drain, queued
from test_fleet_checks_routing import OTHER, SPEC, closed_lane_lead, settle, start, verdict
from test_handoff_custody import Recorded
from test_thread_publish_tags import run
from outbound_notices import OutboundNoticeQueue

THIRD = "spec_demo__gamma"


def test_an_item_moved_to_a_healthy_lane_is_not_alerted_for_its_old_lane(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        await lane(h, "wl-a", [])
        await lane(h, "wl-b", [SPEC], bound=await seat(h, "owner2", specs=[]))
        await drain(queue)
        assert transport.pasted == []
        (after,) = await notices(h)
        assert after["terminal_reason"] == "fleet_gap_released" and not after["delivered_at"]
    run(tmp_path, body)


def test_an_item_that_became_ambiguous_across_two_lanes_is_not_alerted(tmp_path):
    async def body(h):
        feature, clock, queue, transport, notice, _ = await queued(h)
        await lane(h, "wl-b", [SPEC])
        await drain(queue)
        assert transport.pasted == []
        (after,) = await notices(h)
        assert not after["delivered_at"] and after["terminal_reason"] == "fleet_gap_released"
    run(tmp_path, body)


def test_only_the_moved_item_is_withdrawn_and_the_one_still_in_the_lane_is_resent(tmp_path):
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
        await lane(h, "wl-a", [SPEC], bound=dead)
        await lane(h, "wl-b", [OTHER], bound=await seat(h, "owner2", specs=[]))
        await observe(h, {SPEC: "in_progress", OTHER: "in_progress"})
        await drain(queue)
        assert transport.pasted == []
        clock.advance(31)
        await feature.fleet.tick()
        (fresh,) = [n for n in await notices(h) if not n["terminal_at"]]
        assert fresh["meta"]["gaps"][0]["specs"] == [SPEC]
    run(tmp_path, body)


def test_items_beyond_the_recheck_bound_are_neither_paged_nor_lost(tmp_path, monkeypatch):
    async def body(h):
        monkeypatch.setattr(fleet_checks, "KEYED_LIMIT", 2)
        feature, clock = await start(h)
        specs = [SPEC, OTHER, THIRD]
        await closed_lane_lead(h, specs)
        await settle(feature, clock, passes=2)
        (first,) = await notices(h)
        assert first["meta"]["gaps"][0]["specs"] == [SPEC, OTHER]
        evidence = await verdict(h)
        assert evidence["unchecked"] == [{"lane_id": "wl-a", "specs": [THIRD]}]
        (reason,) = await rows(h, "SELECT outstanding_reason FROM v2_fleet_check_state WHERE key='fleet'")
        assert "1 unchecked" in reason[0]
        (episode,) = await rows(h, "SELECT handled_json FROM v2_fleet_gap WHERE closed_at IS NULL")
        assert THIRD not in episode[0]
        clock.advance(310)
        await feature.fleet.tick()
        gaps = [n["meta"]["gaps"][0]["specs"] for n in await notices(h)]
        assert gaps == [[SPEC, OTHER], [THIRD]]
        clock.advance(310)
        await feature.fleet.tick()
        assert len(await notices(h)) == 2
        assert "unchecked" not in (await verdict(h))
    run(tmp_path, body)


def test_a_queued_notice_that_cannot_be_fully_rechecked_is_released_not_delivered(tmp_path, monkeypatch):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h, [SPEC, OTHER, THIRD])
        transport = Recorded()
        queue = OutboundNoticeQueue(h.store, transport)
        feature.fleet.attach(queue)
        await settle(feature, clock)
        (queued_notice,) = await notices(h)
        assert queued_notice["meta"]["gaps"][0]["specs"] == [SPEC, OTHER, THIRD]
        monkeypatch.setattr(fleet_checks, "KEYED_LIMIT", 2)
        await drain(queue)
        assert transport.pasted == []
        (after,) = await notices(h)
        assert after["terminal_reason"] == "fleet_gap_released"
    run(tmp_path, body)
