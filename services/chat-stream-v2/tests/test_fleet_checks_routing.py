"""Fleet gap routing replay: each case reaches exactly one intended recipient or stays silent."""
from datetime import datetime, timezone
import json

import pytest

from fleet_world import (HOST, OLD, Clock, episodes, lane, make, notices, observe, put, rows, seat)
from test_assistant_owed import ROOT
from test_desk_heartbeat import OPERATOR
from test_thread_publish_tags import run

SPEC, OTHER = "spec_demo__alpha", "spec_demo__beta"
WORKING = {SPEC: "in_progress"}


async def start(h, *, mode="on"):
    clock = Clock()
    feature = make(h, clock)
    await feature.initialize()
    if mode is not None:
        await put(h, "check.fleet.mode", mode)
    return feature, clock


async def settle(feature, clock, passes=3, step=300):
    """Enough passes for the ten-minute gap age to elapse."""
    for _ in range(passes):
        await feature.fleet.tick()
        clock.advance(step)
    await feature.fleet.tick()


async def verdict(h, lane_id="wl-a"):
    evidence = (await rows(h, "SELECT payload_json FROM v2_fleet_check_evidence WHERE key='fleet' ORDER BY id DESC LIMIT 1"))
    return json.loads(evidence[0][0]) if evidence else None


async def closed_lane_lead(h, specs=(SPEC,), **kwargs):
    dead = await seat(h, "lead-dead", status="closed")
    await lane(h, "wl-a", list(specs), bound=dead, **kwargs)
    await observe(h, {spec: "in_progress" for spec in specs})
    return dead


@pytest.mark.parametrize("mode", [None, "on"])
def test_working_item_with_a_closed_lane_lead_reaches_the_desk_once(tmp_path, mode):
    async def body(h):
        feature, clock = await start(h, mode=mode)
        await closed_lane_lead(h)
        await settle(feature, clock)
        (notice,) = await notices(h)
        assert notice["recipient_stream_id"] == ROOT and notice["meta"]["recipient_generation"] == h.generation
        assert notice["meta"]["gaps"] == [{"lane_id": "wl-a", "occurrence": 1, "specs": [SPEC]}]
        assert "wl-a" in notice["body"] and SPEC in notice["body"]
        # A duplicate pass, a later pass and a restart each add nothing.
        for _ in range(4):
            clock.advance(300)
            await feature.fleet.tick()
        restarted = make(h, clock)
        await restarted.initialize()
        clock.advance(300)
        await restarted.fleet.tick()
        assert len(await notices(h)) == 1
        (episode,) = await episodes(h)
        assert episode["state"] == "notified"
        assert json.loads(episode["handled_json"]) == {SPEC: {"state": "notified", "notice_id": notice["notice_id"]}}
    run(tmp_path, body)


def test_a_young_gap_stays_silent_until_ten_minutes(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        await feature.fleet.tick()
        clock.advance(300)
        await feature.fleet.tick()
        assert await notices(h) == []
        clock.advance(300)
        await feature.fleet.tick()
        assert len(await notices(h)) == 1
    run(tmp_path, body)


def test_two_gaps_in_one_pass_share_one_notice(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        for name, lane_id, spec in (("d1", "wl-a", SPEC), ("d2", "wl-b", OTHER)):
            dead = await seat(h, name, status="closed")
            await lane(h, lane_id, [spec], bound=dead)
        await observe(h, {SPEC: "in_progress", OTHER: "analysis"})
        await settle(feature, clock)
        (notice,) = await notices(h)
        assert {g["lane_id"] for g in notice["meta"]["gaps"]} == {"wl-a", "wl-b"}
    run(tmp_path, body)


def test_a_new_occurrence_after_recovery_notifies_again(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        dead = await closed_lane_lead(h)
        await settle(feature, clock)
        live = await seat(h, "lead-live")
        await lane(h, "wl-a", [SPEC], bound=live)
        clock.advance(300)
        await feature.fleet.tick()
        assert [e["state"] for e in await episodes(h)] == ["notified"] and (await episodes(h))[0]["closed_at"]
        await lane(h, "wl-a", [SPEC], bound=dead)
        await settle(feature, clock)
        assert [e["occurrence"] for e in await episodes(h)] == [1, 2]
        assert len(await notices(h)) == 2
    run(tmp_path, body)


EXPECTED_COUNTS = {
    "no_work": {"idle": 1}, "paused_lane": {}, "blocked_lane": {}, "stopped_item": {"idle": 1}, "valid_eta": {"excluded": 1},
    "future_wait": {"excluded": 1}, "healthy_lead": {"healthy": 1}, "item_lead_behind_stale_binding": {"covered": 1},
    "two_item_leads": {"covered": 1}, "conflicting_membership": {"unknown": 2}, "unknown_presence": {"unknown": 1},
    "known_handoff": {"excluded": 1}, "unfresh_observation": {"unknown": 1},
}


@pytest.mark.parametrize("case", [
    "no_work", "paused_lane", "blocked_lane", "stopped_item", "valid_eta", "future_wait", "healthy_lead",
    "item_lead_behind_stale_binding", "two_item_leads", "conflicting_membership", "unknown_presence",
    "known_handoff", "unfresh_observation",
])
def test_silent_cases(tmp_path, case):
    async def body(h):
        feature, clock = await start(h)
        dead = await seat(h, "lead-dead", status="closed")
        bound, state, statuses = dead, "active", dict(WORKING)
        if case == "no_work":
            statuses = {SPEC: "completed"}
        elif case == "paused_lane":
            state = "paused"
        elif case == "blocked_lane":
            state = "blocked"
        elif case == "stopped_item":
            statuses = {SPEC: "blocked"}
        elif case == "valid_eta":
            await seat(h, "builder", role="builder", specs=[SPEC], card={"eta_at": "2999-01-01T00:00:00Z"})
        elif case == "future_wait":
            def defer(conn):
                with conn:
                    conn.execute("INSERT INTO v2_work_item_deferrals (spec_id,until_at,deferred_by,reason) VALUES (?,?,?,?)",
                                 (SPEC, "2999-01-01T00:00:00+00:00", "operator", "waiting on a vendor"))
            await h.store.submit(defer)
        elif case == "healthy_lead":
            bound = await seat(h, "lead-live")
        elif case == "item_lead_behind_stale_binding":
            await seat(h, "item-lead", specs=[SPEC])
        elif case == "two_item_leads":
            await seat(h, "item-lead-1", specs=[SPEC])
            await seat(h, "item-lead-2", specs=[SPEC])
        elif case == "conflicting_membership":
            await lane(h, "wl-b", [SPEC], bound=dead)
        elif case == "unknown_presence":
            await seat(h, "item-lead", specs=[SPEC], pane="pane_unknown")
        elif case == "known_handoff":
            def transfer(conn):
                with conn:
                    conn.execute("INSERT INTO v2_host_transfers VALUES ('cmd','c','i','d','x','preparing',?,'{}')",
                                 (clock() + 3600,))
                    conn.execute("INSERT INTO v2_host_transfer_seats(command_id,source,source_generation,target) "
                                 "VALUES ('cmd',?,?,'fixture-root:next')", (dead["stream"], dead["generation"]))
            await h.store.submit(transfer)
        await lane(h, "wl-a", [SPEC], bound=bound, state=state)
        await observe(h, statuses, quality="stale" if case == "unfresh_observation" else "fresh")
        await settle(feature, clock)
        assert await notices(h) == []
        assert await rows(h, "SELECT state FROM v2_fleet_gap WHERE state IN ('notified','associated')") == []
        # The silence has the intended reason, not an accident of the fixture.
        assert (await verdict(h))["counts"] == EXPECTED_COUNTS[case]
    run(tmp_path, body)


def test_an_expired_wait_and_an_expired_eta_count_again(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)

        def defer(conn):
            with conn:
                conn.execute("INSERT INTO v2_work_item_deferrals (spec_id,until_at,deferred_by,reason) VALUES (?,?,?,?)",
                             (SPEC, "2000-01-01T00:00:00+00:00", "operator", "wait"))
        await h.store.submit(defer)
        await seat(h, "builder", role="builder", specs=[SPEC], card={"eta_at": "2000-01-01T00:00:00Z"})
        await settle(feature, clock)
        assert len(await notices(h)) == 1
    run(tmp_path, body)


def test_a_lead_with_a_dead_pane_is_a_gap_not_coverage(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        await seat(h, "item-lead", specs=[SPEC], pane="pane_dead")
        await settle(feature, clock)
        assert len(await notices(h)) == 1
    run(tmp_path, body)


def test_a_late_result_before_dispatch_drops_the_gap(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        await feature.fleet.tick()
        clock.advance(700)
        handler = feature.fleet.handlers["fleet"]
        ctx = feature.fleet.context("p")
        collected = await h.store.read_feature(lambda c: handler.collect(c, clock(), ctx))
        await observe(h, {SPEC: "completed"})
        await h.store.submit(lambda c: feature.fleet.commit(c, "fleet", handler, collected, ctx))
        assert await notices(h) == []
    run(tmp_path, body)


def test_a_lane_rebound_to_a_live_lead_before_dispatch_drops_the_gap(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        await feature.fleet.tick()
        clock.advance(700)
        handler = feature.fleet.handlers["fleet"]
        ctx = feature.fleet.context("p")
        collected = await h.store.read_feature(lambda c: handler.collect(c, clock(), ctx))
        live = await seat(h, "lead-live")
        await lane(h, "wl-a", [SPEC], bound=live)
        await h.store.submit(lambda c: feature.fleet.commit(c, "fleet", handler, collected, ctx))
        assert await notices(h) == []
    run(tmp_path, body)


def test_an_existing_unattended_notice_absorbs_the_gap(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)

        def tracked(conn):
            with conn:
                conn.execute("""INSERT INTO v2_item_tracking(spec_id,occurrence,opened_at,causes,verified,notice_id)
                                VALUES (?,1,?,?,1,'tracking-notice')""",
                             (SPEC, OLD, json.dumps({"unattended": {"condition": "unattended"}})))
        await h.store.submit(tracked)
        await settle(feature, clock)
        assert await notices(h) == []
        (episode,) = await episodes(h)
        assert episode["state"] == "associated"
        assert json.loads(episode["handled_json"]) == {SPEC: {"state": "associated", "notice_id": "tracking-notice"}}
        recorded = [json.loads(r[0]) for r in await rows(h, "SELECT payload_json FROM v2_fleet_check_evidence ORDER BY id")]
        assert {"lane_id": "wl-a", "notices": ["tracking-notice"]} in [a for e in recorded for a in e["associated"]]
        # A second affected item without an existing notice still reaches the desk, for that item only.
        await lane(h, "wl-a", [SPEC, OTHER], bound=await seat(h, "lead-dead-2", status="closed"))
        await observe(h, {OTHER: "analysis"})
        await settle(feature, clock)
        (notice,) = await notices(h)
        assert notice["meta"]["gaps"][0]["specs"] == [OTHER]
    run(tmp_path, body)


def test_a_cleared_tracking_notice_does_not_absorb_the_gap(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)

        def tracked(conn):
            with conn:
                conn.execute("""INSERT INTO v2_item_tracking(spec_id,occurrence,opened_at,cleared_at,causes,verified,notice_id)
                                VALUES (?,1,?,?,?,1,'tracking-notice')""",
                             (SPEC, OLD, OLD, json.dumps({"unattended": {}})))
        await h.store.submit(tracked)
        await settle(feature, clock)
        assert len(await notices(h)) == 1
    run(tmp_path, body)


def test_default_waits_for_enrollment_and_remove_survives_restart(tmp_path):
    async def body(h):
        feature, clock = await start(h, mode=None)
        await closed_lane_lead(h)
        feature.server.assistant_composite = None
        await settle(feature, clock)
        assert await verdict(h) is None and not await notices(h)
        feature.server.assistant_composite = h.composite
        await settle(feature, clock)
        assert len(await notices(h)) == 1
        result = await feature.fleet.remove(OPERATOR, "fleet")
        assert result["removed"] and result["mode"] == "off"
        restarted = make(h, clock)
        await restarted.initialize()
        clock.advance(600)
        assert await restarted.fleet.tick() == []
    run(tmp_path, body)


def test_unknown_desk_holds_the_gap_and_sends_nothing(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)

        def close_desk(conn):
            with conn:
                conn.execute("UPDATE sessions SET status='closed' WHERE host=? AND session_name=?", (HOST, "visible"))
        await h.store.submit(close_desk)
        await settle(feature, clock)
        assert await notices(h) == []
        assert not any(e["state"] == "notified" for e in await episodes(h))
    run(tmp_path, body)


def test_a_binding_mismatch_alone_never_files_a_request_or_changes_a_lane(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        before = await rows(h, "SELECT lane_id,bound_stream_id,bound_generation,work_state,version FROM v2_assistant_composite_lanes")
        resolver_before = await rows(h, "SELECT count(*) FROM v2_thread_request_rows") if await rows(
            h, "SELECT 1 FROM sqlite_master WHERE name='v2_thread_request_rows'") else None
        await settle(feature, clock)
        assert await rows(h, "SELECT lane_id,bound_stream_id,bound_generation,work_state,version FROM v2_assistant_composite_lanes") == before
        kinds = await rows(h, "SELECT DISTINCT kind FROM v2_outbound_notices")
        assert kinds == [("fleet_gap",)]
        assert resolver_before is None or resolver_before == await rows(h, "SELECT count(*) FROM v2_thread_request_rows")
    run(tmp_path, body)


def test_a_desk_handoff_after_the_notice_moves_it_to_the_successor_once(tmp_path):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        await settle(feature, clock)
        (notice,) = await notices(h)
        successor = await seat(h, "successor", role="lead")
        moved = await h.store.handoff_custody_move(ROOT, h.generation, successor["stream"], successor["generation"], frozenset())
        assert notice["notice_id"] in moved["notice_ids"]
        (after,) = await notices(h)
        assert after["recipient_stream_id"] == successor["stream"]
        assert after["meta"]["recipient_generation"] == successor["generation"]
        assert len(await notices(h)) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("case", ["in_progress", "ended", "next_action_missing"])
def test_an_expected_wait_never_holds_coverage_of_working_items(tmp_path, case):
    """An expected wait is valid only on a blocked item; on in-progress work, ended or without a next check it holds nothing."""
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        until = datetime.fromtimestamp(clock() + 60 * 86400, timezone.utc).isoformat()

        def defer(conn):
            with conn:
                conn.execute("INSERT INTO v2_work_item_deferrals (spec_id,until_at,deferred_by,reason,wait_kind,"
                             "registered_at,blocked_by_open,ended_at,ended_reason) VALUES (?,?,?,?,?,?,?,?,?)",
                             (SPEC, until, "operator", "thirty-day comparison", "expected", OLD, "[]",
                              OLD if case == "ended" else None, "next_action_missing" if case == "ended" else None))
                if case != "next_action_missing":
                    record = json.loads(conn.execute("SELECT record_json FROM v2_work_item_observations WHERE spec_id=?",
                                                     (SPEC,)).fetchone()[0])
                    record["member"]["next_action_text"] = "Compare wake counts."
                    conn.execute("UPDATE v2_work_item_observations SET record_json=? WHERE spec_id=?",
                                 (json.dumps(record), SPEC))
        await h.store.submit(defer)
        await settle(feature, clock)
        assert len(await notices(h)) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("assignment", [SPEC, OTHER])
def test_assigned_planner_covers_only_its_current_item(tmp_path, assignment):
    async def body(h):
        feature, clock = await start(h)
        await closed_lane_lead(h)
        await seat(h, "thread-planner", role="planner", specs=[SPEC] if assignment == SPEC else [OTHER, SPEC])
        await settle(feature, clock)
        assert len(await notices(h)) == int(assignment != SPEC)
    run(tmp_path, body)
