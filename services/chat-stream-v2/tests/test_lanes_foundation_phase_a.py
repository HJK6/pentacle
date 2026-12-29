"""Regression cases for seat attendance, item tracking and lane lifecycle."""
from datetime import datetime, timedelta, timezone
import asyncio
import json
import time

import pytest

from _shared.work_goals import goal_id
from test_fd_close_visible import FD as CLOSE_FD, HOST as CLOSE_HOST, close, lane as close_lane, scenario, setup
from test_work_item_tracking import FIRST, activate, instance, isolated_config, notices, observed
from test_work_lane_episodes import NOW, OLD, RecordingSink, episodes, member, seed_observations
from test_work_lanes import FD, run, seed_lane_work, seed_legacy_done
from work_attendance import attendance_conn, attendance_ids
from work_lane_progress import lane_state
from work_lanes_projection import attribute_members, project_lane

A, B, C = "spec_demo__span", "spec_demo__second", "spec_demo__third"


def grant(spec, provenance):
    return {"spec_id": spec, "provenance": provenance, "granting_principal": "fixture:parent", "granted_at": OLD}


def seat_row(role="lead", spec=A, **fields):
    return {"role": role, "status": "open", "provider": "codex", "assigned_spec_id": spec,
            "session_generation": "fixture-generation", "pane_status": "pane_alive", **fields}


@pytest.mark.parametrize("role", ["nexus", "worker", "qa", "planner"])
def test_case_1_assignment_and_explicit_grants(role):
    row = seat_row(role, spec_ids=[A, B, C], spec_binding_provenance=[
        grant(B, "spawn_explicit"),
        grant(C, "handoff_inherited"),
    ])
    actual = attribute_members([{"spec_id": spec} for spec in (A, B, C)], {"fixture:seat": row}, None)
    assert [m["seats_total"] for m in actual] == [1, 1, 0]
    assert [m["lead_seat"] is not None for m in actual] == [role in {"nexus", "planner"}, role == "nexus", False]


@pytest.mark.parametrize("provenance,expected", [
    ("parent_inherited", set()), ("handoff_inherited", set()), ("operator_v2", {A}),
])
def test_case_1_legacy_attendance_ids(provenance, expected):
    row = seat_row("worker", None, spec_ids=[A],
                   spec_binding_provenance=[grant(A, provenance)])
    assert attendance_ids(row) == expected


def test_case_1_dead_seat_is_not_attributed():
    actual, = attribute_members([{"spec_id": A}], {"fixture:dead": seat_row(presumed_dead_at=OLD)}, None)
    assert actual["lead_seat"] is None and actual["seats_total"] == 0


@pytest.mark.parametrize("assigned", [None, A])
def test_case_1_desk_is_neither_owner_nor_successor(assigned):
    async def body(env):
        await setup(env)
        env.store.lifecycle_front_desk = {"name": env.server.assistant_composite.config.name,
            "env_binding": env.server.assistant_composite._env_binding()}
        await env.store.update_session(CLOSE_HOST, "front-desk", assigned_spec_id=assigned, pane_status="pane_alive")
        attendance = await env.store.submit(attendance_conn)
        assert attendance.desk == CLOSE_FD
        assert not attendance.owners and CLOSE_FD not in attendance.successors
    scenario(body)


@pytest.mark.parametrize("status,role,known,expected", [
    ("in_progress", None, True, "m"), ("in_progress", "lead", True, "m"),
    ("in_progress", "assistant", True, "m"), ("in_progress", "worker", True, "m"),
    ("in_progress", None, False, "m"),
    ("needs_qa", "lead", True, "m"), ("needs_qa", None, True, "m"), ("needs_qa", None, False, "m"),
    ("analysis", "planner", True, "m"), ("analysis", None, True, "q"), ("analysis", None, False, "m"),
    ("backlog", "lead", True, "q"), ("blocked", "lead", True, "b"), ("waiting", None, True, "q"),
])
def test_case_2_goal_classes_and_counts(status, role, known, expected):
    epic = "epic_fixture"
    lane = {"lane_id": "wl-fixture", "stream_id": "fixture:assistant", "version": 1,
            "work_state": "paused", "work_state_reason": "fd", "title": "Fixture", "owner_kind": "fd",
            "_work_index_available": True,
            "_goals": {epic: {"facts": {"title": "Fixture", "rank": 1}, "quality": "fresh"}},
            "_members": [dict(member(status), goal_id=goal_id(epic))]}
    sessions = ({"fixture:seat": seat_row(role)} if role else {}) if known else None
    projection = project_lane(lane, None, NOW, all_members=True, sessions_by_stream=sessions)
    assert projection["goal_classes"] == expected + "-"
    assert projection["goals"][0]["moving"] == projection["goal_counts"][0] == (expected == "m")
    # Readers take a missing seat count as unknown and a sent zero as nobody assigned.
    assert ("seats_total" in projection["members"][0]) is known
    lane["_attendance_desk"] = False
    unknown = project_lane(lane, None, NOW, all_members=True, sessions_by_stream=sessions)
    assert "seats_total" not in unknown["members"][0]


@pytest.mark.parametrize("label,status,seat,expected,seats", [
    ("no assignment", "in_progress", {"role": None, "spec": None, "working": True}, "m", 0),
    ("working without a role", "in_progress", {"role": None, "working": True}, "w", 1),
    ("working elsewhere", "in_progress", {"role": "worker", "spec": B, "working": True}, "m", 0),
    ("idle without a role", "in_progress", {"role": None, "working": False}, "m", 1),
    ("idle lead", "in_progress", {"role": "lead", "working": False}, "m", 1),
    ("working lead", "in_progress", {"role": "lead", "working": True}, "w", 1),
    ("offline lead", "in_progress", {"role": "lead", "offline_since_ts": 1}, "m", 1),
    ("lead gone", "in_progress", {"role": "lead", "presumed_dead_at": OLD}, "m", 0),
    ("no assignment, not started", "backlog", {"role": None, "spec": None, "working": True}, "q", 0),
])
def test_case_2_goal_follows_the_item_and_not_its_seat(label, status, seat, expected, seats):
    epic = "epic_fixture"
    fields = {"online": True, "working": False, **seat}
    # A blocked neighbour shows that started work wins, whoever is on it.
    for neighbour in ([], [dict(member("blocked"), spec_id=C, goal_id=goal_id(epic))]):
        lane = {"lane_id": "wl-fixture", "stream_id": "fixture:assistant", "version": 1, "work_state": "active",
                "title": "Fixture", "owner_kind": "fd", "_work_index_available": True,
                "_goals": {epic: {"facts": {"title": "Fixture", "rank": 1}, "quality": "fresh"}},
                "_members": [dict(member(status), spec_id=A, goal_id=goal_id(epic)), *neighbour]}
        shown = project_lane(lane, None, NOW, all_members=True, questions_by_spec={},
                             sessions_by_stream={"fixture:seat": seat_row(**fields)})
        letter = "b" if neighbour and expected == "q" else expected
        assert (shown["goal_classes"], shown["goal_road"]) == (letter + "-", letter), label
        assert shown["goal_counts"] == [letter in "wm", letter == "b", letter == "q", 0], label
        item = next(row for row in shown["members"] if row["spec_id"] == A)
        assert item["seats_total"] == seats, label


@pytest.mark.asyncio
async def test_case_3_unattended_grace_across_restart(tmp_path, monkeypatch, isolated_config):
    monkeypatch.delenv("WORK_ALERT_GRACE_S", raising=False)
    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await seed_observations(s.store, [observed(FIRST)])
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:00:00Z")
        assert await notices(s) == []
    async with instance(tmp_path) as s:
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:09:59Z")
        assert await notices(s) == []
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:10:00Z")
        notice, = await notices(s)
        assert [c["condition"] for c in notice["meta"]["tracking_causes"]] == ["unattended"]


@pytest.mark.asyncio
async def test_case_3_no_progress_falls_back_to_first_checkpoint(tmp_path, monkeypatch, isolated_config):
    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await s.store.open_session("fixture", "planner", role="planner", assigned_spec_id=A, pane_status="pane_alive")
        await seed_observations(s.store, [dict(observed(A, "analysis"), _progress_at=None,
                                               checkpoint_first_observed_at=OLD)])
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:00:00Z")
        notice, = await notices(s)
        assert [c["condition"] for c in notice["meta"]["tracking_causes"]] == ["no_progress"]


def test_case_3_retires_legacy_openings_without_touching_stale_wire_fact():
    async def body(env):
        await env.adopt()
        sink = RecordingSink()
        await env.store.reconcile_work_lane_episodes(sink, now_iso="2030-01-01T00:00:00Z")
        assert not [row for row in await episodes(env.store) if row["kind"] in {"stale", "lead_lost"}]
    run(body)


def presence(stream, generation, working=False):
    return {"stream_id": stream, "session_generation": generation, "capture_generation": generation,
            "capture_liveness": "idle", "capture_observed_at": time.time(), "online": True,
            "working": working, "pane_status": "pane_alive"}


def test_case_4_empty_lane_pauses_once_even_with_qualified_lead():
    async def body(env):
        lane = (await env.adopt(members=[A]))["lane"]
        await seed_lane_work(env.store, lane["lane_id"], "in_progress")
        env.store.lane_presence_reader = lambda: []
        await env.store.reconcile_lane_lifecycle()
        await env.store.reconcile_lane_lifecycle()
        shown = await env.store.get_work_lane(lane["lane_id"])
        assert (shown["lane"]["work_state"], shown["lane"]["work_state_reason"], shown["lane"]["version"]) == (
            "paused", "work_stopped", lane["version"] + 1)
        event, = [e for e in shown["events"] if e["operation"] == "set_state"]
        assert event["payload"] == {"to": "paused", "auto": "work_stopped"}
        assert shown["updates"] == []
    run(body)


def test_case_4_only_the_executing_assignment_resumes_its_lane():
    async def body(env):
        first = (await env.adopt("stream:first", state="paused", owner="operator", members=[A]))["lane"]
        second = (await env.adopt("stream:second", state="paused", owner="operator", members=[B]))["lane"]
        await seed_lane_work(env.store, first["lane_id"], "in_progress")
        await seed_lane_work(env.store, second["lane_id"], "in_progress")
        stream, generation = await env.seat("multi", role="worker", assigned_spec_id=A, spec_ids=[A, B],
            spec_binding_provenance=[grant(B, "spawn_explicit")], pane_status="pane_alive")
        env.store.lane_presence_reader = lambda: [presence(stream, generation, working=True)]
        results = await asyncio.gather(*(env.store.reconcile_lane_lifecycle() for _ in range(3)))
        assert [identity for r in results for identity in r["resumed"]] == [first["lane_id"]]
        assert (await env.store.get_work_lane(second["lane_id"]))["lane"]["work_state"] == "paused"
    run(body)


def test_case_4_legacy_lead_lost_presents_plain_paused():
    assert lane_state({"work_state": "paused", "work_state_reason": "lead_lost"}) == ("paused", None)


@pytest.mark.parametrize("path", ["set_lead", "adopt"])
def test_case_5_bind_refuses_a_second_open_lane(path):
    async def body(env):
        lead = await env.seat("shared", role="lead")
        first = (await env.adopt("stream:first", state="paused", owner="operator", lead=lead))["lane"]
        with pytest.raises(ValueError, match="work_lane_lead_already_bound.*" + first["lane_id"]):
            if path == "adopt":
                await env.adopt("stream:second", state="paused", owner="operator", lead=lead)
            else:
                second = (await env.adopt("stream:second", state="paused", owner="operator"))["lane"]
                await env.op("set_lead", {"lead": dict(stream_id=lead[0], generation=lead[1])},
                             lane=second["lane_id"], version=second["version"])
    run(body)


def test_case_5_reopen_clears_duplicate_historical_binding():
    async def body(env):
        lead = await env.seat("shared", role="lead")
        first = (await env.adopt("stream:first", state="paused", owner="operator", lead=lead, members=[A]))["lane"]
        first = await seed_legacy_done(env, first)
        await env.adopt("stream:second", state="paused", owner="operator", lead=lead)
        await seed_lane_work(env.store, first["lane_id"], "in_progress")
        output = await env.op("set_state", {"to": "paused", "reason": "Fixture restarted.", "next_action": "Inspect."},
                              lane=first["lane_id"], version=first["version"])
        assert output["lane"]["bound_stream_id"] is None
        assert output["event"]["payload"]["lead_cleared_for_lane"]
    run(body)


def test_case_5_desk_closes_managed_lane_lead_and_transfers_children():
    async def body(env):
        auth = await setup(env)
        await close_lane(env, pointer="lead")
        parent = CLOSE_HOST + ":target"
        await env.open("child", parent_stream_id=parent)
        first = await env.server._on_close(close(auth))
        second = await env.server._on_close(close(auth))
        assert first["type"] == second["type"] == "close.ok"
        assert env.tmux.killed == ["target"]
        assert (await env.store.fetch_session(CLOSE_HOST, "child"))["parent_stream_id"] == CLOSE_FD
    scenario(body)


def test_case_5_desk_closes_unmanaged_seat():
    async def body(env):
        auth = await setup(env)
        await env.store.update_session(CLOSE_HOST, "target", assigned_spec_id="")
        assert (await env.server._on_close(close(auth)))["type"] == "close.ok"
        assert env.tmux.killed == ["target"]
    scenario(body)


@pytest.mark.asyncio
async def test_case_3_stopped_seat_grace_repeat_and_detach(tmp_path, monkeypatch, isolated_config):
    from test_work_item_tracking import adopt, dispatch

    monkeypatch.delenv("WORK_ALERT_GRACE_S", raising=False)
    claim = "2026-11-23T19:10:00Z"
    monkeypatch.setattr("store_work_lanes._now", lambda: claim)
    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        lane = await adopt(s, members=[A])
        await seed_legacy_done(s, lane)
        await seed_observations(s.store, [member("completed")])
        await s.store.open_session("fixture", "worker", role="worker", assigned_spec_id=A)
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:00:00Z")
        assert not await notices(s)
    async with instance(tmp_path) as s:
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:09:59Z")
        assert not await notices(s)
        await s.store.reconcile_work_lane_episodes(None, now_iso=claim)
        first, = await notices(s)
        assert "fixture:worker" in first["body"]
        assert await dispatch(s) == 1
        def delivered_on_clock(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?",
                             (claim, first["notice_id"]))
        await s.store.submit(delivered_on_clock)
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T20:09:59Z")
        assert len(await notices(s)) == 1
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T20:10:00Z")
        assert [r["meta"]["delivery_type"] for r in await notices(s)] == ["initial", "repeat"]
        await s.store.update_session("fixture", "worker", assigned_spec_id="")
        assert await dispatch(s) == 0
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T20:10:00Z")
        assert len(await notices(s)) == 2
        assert (await notices(s))[1]["terminal_at"]


async def seed_packet(store, spec, state):
    from external_work import ExternalWorkConfig

    store.external_work_config = ExternalWorkConfig("enabled", "fixture", "Queue", "fixture-queue")
    def write(conn):
        with conn:
            conn.execute("INSERT INTO v2_external_work_packets "
                         "(watch_id,tag,spec_id,state,opened_at,state_at,evidence_at) VALUES ('fixture','packet',?,?,1,1,1)",
                         (spec, state))
    await store.submit(write)


@pytest.mark.asyncio
async def test_case_3_packet_only_no_progress_and_fresh_control(tmp_path, monkeypatch, isolated_config):
    from test_work_item_tracking import adopt

    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await adopt(s, members=[A, B])
        await seed_packet(s.store, A, "review")
        await s.store.open_session("fixture", "planner", role="planner", assigned_spec_id=B)
        await seed_observations(s.store, [
            dict(observed(A, "ready_for_dev"), checkpoint_first_observed_at=OLD),
            dict(observed(B, "analysis"), checkpoint_first_observed_at="2026-11-23T18:00:00Z"),
        ])
        await s.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:00:00Z")
        notice, = await notices(s)
        assert notice["meta"]["spec_id"] == A and "no_progress" in notice["body"]


@pytest.mark.parametrize("role,status", [("planner", "analysis"), ("qa", "in_progress"), ("worker", "in_progress")])
def test_case_4_idle_seat_holds_and_final_close_pauses(role, status):
    async def body(env):
        lane = (await env.adopt(members=[A]))["lane"]
        await seed_lane_work(env.store, lane["lane_id"], status)
        stream, generation = await env.seat("idle", role=role, assigned_spec_id=A, pane_status="pane_alive")
        env.store.lane_presence_reader = lambda: [presence(stream, generation)]
        await env.store.reconcile_lane_lifecycle()
        assert (await env.store.get_work_lane(lane["lane_id"]))["lane"]["work_state"] == "active"
        await env.store.mark_closed("host-a", "idle", closed_at=NOW, pane_status="pane_dead",
                                    expected_generation=generation)
        env.store.lane_presence_reader = lambda: []
        await env.store.reconcile_lane_lifecycle()
        assert (await env.store.get_work_lane(lane["lane_id"]))["lane"]["work_state"] == "paused"
    run(body)


@pytest.mark.parametrize("state", ["queued", "review", "working"])
def test_case_4_external_packets_hold_lane(state):
    async def body(env):
        lane = (await env.adopt(members=[A]))["lane"]
        await seed_lane_work(env.store, lane["lane_id"], "ready_for_dev")
        await seed_packet(env.store, A, state)
        env.store.lane_presence_reader = lambda: []
        await env.store.reconcile_lane_lifecycle()
        assert (await env.store.get_work_lane(lane["lane_id"]))["lane"]["work_state"] == "active"
    run(body)


def test_case_5_handoff_moves_only_current_open_binding_and_checks_successor():
    async def body(env):
        predecessor = await env.seat("predecessor", role="lead")
        successor = await env.seat("successor", role="lead")
        active = (await env.adopt("stream:active", state="paused", owner="operator", lead=predecessor))["lane"]
        other = (await env.adopt("stream:other", state="paused", owner="operator", lead=successor))["lane"]
        done = (await env.adopt("stream:done", state="paused", owner="operator"))["lane"]
        done = await seed_legacy_done(env, done)
        earlier = (await env.adopt("stream:earlier", state="paused", owner="operator"))["lane"]

        def historical(conn):
            with conn:
                conn.executemany("UPDATE v2_assistant_composite_lanes SET bound_stream_id=?,bound_generation=?,"
                                 "bound_backend_kind='lead' WHERE lane_id=?",
                                 [(predecessor[0], predecessor[1], done["lane_id"]),
                                  (predecessor[0], "previous-generation", earlier["lane_id"])])
        await env.store.submit(historical)
        with pytest.raises(ValueError, match="work_lane_lead_already_bound.*" + other["lane_id"]):
            await env.store.work_lane_handoff(predecessor[0], successor[0])
        await env.op("set_lead", {"lead": None}, lane=other["lane_id"], version=other["version"])
        moved, = await env.store.work_lane_handoff(predecessor[0], successor[0])
        assert moved["lane_id"] == active["lane_id"]
        for lane, lead in ((active, successor), (done, predecessor), (earlier, (predecessor[0], "previous-generation"))):
            shown = (await env.store.get_work_lane(lane["lane_id"]))["lane"]
            assert (shown["bound_stream_id"], shown["bound_generation"]) == lead
    run(body)


def test_case_5_desk_takeover_and_replay_keep_exact_generation(tmp_path):
    from _shared.specs_service import SpecsSubsystem
    from spawnctl import SpawnCtl
    from test_work_lane_assignment import item, spec_update
    from sessions import VerbError

    async def body(env):
        auth = await setup(env)
        target = CLOSE_HOST + ":target"
        row = await env.store.update_session(CLOSE_HOST, "target", assigned_spec_id="", role="advisor")
        generation = row["session_generation"]
        before = close(auth, expected_generation=generation)
        assert item(tmp_path, "demo__span") == A
        catalog = SpecsSubsystem(memory_root=str(tmp_path), session_summaries=lambda: [],
                                 changed_callback=lambda _: None, debounce_s=0)
        ctl = SpawnCtl(env.store, env.sessions, tmux=env.tmux, specs=catalog)
        result = await spec_update(env, ctl, env.sessions, "assign", target, A, auth)
        assert result["session"]["assigned_spec_id"] == A
        first = await env.server._on_close(before)
        assert first["type"] == "close.ok"
        assert await env.server._on_close(before) == first
        assert env.tmux.killed == ["target"]
        replacement = await env.open("target", role="advisor")
        assert replacement["session_generation"] != generation
        with pytest.raises(VerbError) as refusal:
            await env.server._on_close(before)
        assert refusal.value.code == "lifecycle_generation_mismatch"
        assert env.tmux.killed == ["target"]
        assert (await env.store.fetch_session(*target.split(":", 1)))["status"] == "open"
    scenario(body)


def test_case_5_historical_lane_binding_does_not_manage_replacement():
    from sessions import VerbError

    async def body(env):
        await setup(env)
        await env.store.update_session(CLOSE_HOST, "target", assigned_spec_id="")
        historical = await close_lane(env, pointer="lead")
        replacement = await env.open("target", role="lead")
        assert replacement["session_generation"] != historical["bound_generation"]
        auth = await env.seat("front-desk")
        with pytest.raises(VerbError) as refusal:
            await env.server._on_close(close(auth, expected_generation=historical["bound_generation"]))
        assert refusal.value.code == "lifecycle_generation_mismatch"
        assert env.tmux.killed == []
        assert (await env.server._on_close(close(auth, expected_generation=replacement["session_generation"])))["type"] == "close.ok"
    scenario(body)


@pytest.mark.parametrize("actor", ["operator", "self", "parent", "report"])
def test_case_5_close_paths_transfer_children(actor):
    from ledger import Ledger
    from test_lifecycle_authority import OPERATOR

    async def body(env):
        await setup(env)
        target = CLOSE_HOST + ":target"
        await env.open("parent")
        await env.store.update_session(CLOSE_HOST, "target", parent_stream_id=CLOSE_HOST + ":parent")
        await env.open("child", parent_stream_id=target)
        if actor == "report":
            ledger = Ledger(env.store, env.sessions)
            result = await ledger._terminate_after_report({"from_stream_id": target,
                                                           "session_generation": await env.gen("target")})
            assert result["closed"]
        else:
            auth = OPERATOR if actor == "operator" else await env.seat("target" if actor == "self" else "parent")
            reply = await env.server._on_close(close(auth, operator_confirm=actor == "operator"))
            assert reply["type"] == "close.ok"
        child = await env.store.fetch_session(CLOSE_HOST, "child")
        assert child["status"] == "open" and child["parent_stream_id"] == CLOSE_FD
        assert env.tmux.killed == ["target"]
    scenario(body)


@pytest.mark.parametrize("backend_kind", ["lead", "assistant_conversation"])
def test_case_5_routing_bind_enforces_work_lane_eligibility_and_uniqueness(backend_kind):
    async def body(env):
        lead = await env.seat("route-target", role="lead", parent_stream_id=FD)
        first = (await env.adopt("stream:first", state="paused", owner="operator", lead=lead))["lane"]
        second = (await env.adopt("stream:second", state="paused", owner="operator"))["lane"]
        route = await env.store.admit_assistant_composite_input(
            stream_id=second["stream_id"], input_identity="msg-bind", input_request_id="msg-bind",
            body="Fixture bind", attachments=[], reply_to_message_id=None,
            reply_to_question_id=None, actor_stream_id="operator:fixture")
        await env.store.update_assistant_composite_route(
            route["route_id"], routing_state="resolved", delivery_state="landed", dispatch_id="dispatch-bind",
            route_target=FD, route_target_generation=env.gen,
            route_payload={"schema_version": "assistant-router/v1", "disposition": "lane",
                           "lane_id": second["lane_id"], "depends_on_message_id": None, "reason": "fixture"})
        desired = {"backend_kind": backend_kind, "backend_stream_id": lead[0], "backend_generation": lead[1]}
        msg = {"operation": "lane.bind", "request_id": "routing-bind", "composite_stream_id": second["stream_id"],
               "dispatch_id": "dispatch-bind", "lane_id": second["lane_id"],
               "expected_lane_version": second["version"], "evidence_refs": [], "payload": desired,
               "_auth_context": {"token_verified": True, "stream_id": FD, "session_generation": env.gen}}
        expected = "work_lane_lead_already_bound.*" + first["lane_id"] if backend_kind == "lead" else "work_lane_lead_ineligible"
        with pytest.raises(ValueError, match=expected):
            await env.composite.operation(msg, actor_stream_id=FD)
        assert not (await env.store.get_work_lane(second["lane_id"]))["lane"]["bound_stream_id"]
    run(body)


def test_remote_breaker_overlay_keeps_ownership_and_projection_in_agreement():
    async def body(env):
        row = await env.store.open_session("remote-node", "lead", role="lead", provider="codex",
                                           assigned_spec_id=A, pane_status="pane_alive")
        stream = "remote-node:lead"
        overlay = {**row, "online": False, "host_status": "offline"}
        epic = "epic_fixture"
        lane = {"lane_id": "wl-fixture", "stream_id": "fixture:assistant", "version": 1,
                "work_state": "paused", "owner_kind": "operator", "_work_index_available": True,
                "_goals": {epic: {"facts": {"title": "Fixture", "rank": 1}, "quality": "fresh"}},
                "_members": [dict(member("in_progress"), goal_id=goal_id(epic))]}
        attendance = await env.store.submit(attendance_conn)
        projection = project_lane(lane, None, NOW, all_members=True, sessions_by_stream={stream: overlay})
        assert attendance.owners[A] == [stream]
        assert projection["members"][0]["lead_seat"]["stream_id"] == stream
        assert projection["goal_counts"][0] == 1

        await env.store.update_session("remote-node", "lead", offline_since_ts=1)
        overlay["offline_since_ts"] = 1
        attendance = await env.store.submit(attendance_conn)
        projection = project_lane(lane, None, NOW, all_members=True, sessions_by_stream={stream: overlay})
        assert A not in attendance.owners
        assert projection["members"][0]["lead_seat"] is None
        assert projection["goal_counts"][0] == 1
    run(body)


@pytest.mark.asyncio
async def test_recurrent_stopped_seats_notify_after_a_new_grace_with_owed_still_open(
    tmp_path, monkeypatch, isolated_config,
):
    from test_work_item_tracking import dispatch

    monkeypatch.setenv("WORK_ALERT_GRACE_S", "600")
    clock = datetime.fromisoformat("2026-11-23T19:00:00+00:00")
    stamp = clock.isoformat()
    monkeypatch.setattr("store_work_lanes._now", lambda: stamp)
    # Hold the sibling debt constant while the real stopped-seat cause clears and returns.
    debt = {"spec_id": A, "closing_stream_id": "fixture:departed", "session_generation": "previous",
            "closed_at": OLD, "started_at": OLD, "quality": "fresh"}
    monkeypatch.setattr("work_item_tracking.owed_dispositions_conn", lambda *_a, **_k: {"items": [debt]})
    async with instance(tmp_path) as s:
        # Activate against a clean board, before introducing the fixture debt.
        monkeypatch.setenv("PENTACLE_ITEM_TRACKING_RELEASE", "1")
        await seed_observations(s.store, [observed(A, "ready_for_dev")])
        await s.store.open_session("fixture", "worker", role="worker", assigned_spec_id=A)

        async def at_minute(value, expected):
            nonlocal stamp
            stamp = (clock + timedelta(minutes=value)).isoformat()
            await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
            assert await dispatch(s) == expected

        await at_minute(0, 1)
        await at_minute(10, 1)
        await s.store.update_session("fixture", "worker", assigned_spec_id="")
        await at_minute(11, 0)
        await s.store.update_session("fixture", "worker", assigned_spec_id=A)
        await at_minute(12, 0)
        await at_minute(21, 0)
        await at_minute(22, 1)
        assert [r["meta"]["delivery_type"] for r in await notices(s)] == ["initial", "changed", "changed"]


@pytest.mark.asyncio
async def test_stopped_notice_rechecks_current_seat_names_before_input(tmp_path, monkeypatch, isolated_config):
    from test_work_item_tracking import dispatch

    stamp = "2026-11-23T19:00:00Z"
    monkeypatch.setattr("store_work_lanes._now", lambda: stamp)
    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await seed_observations(s.store, [observed(A, "ready_for_dev")])
        await s.store.open_session("fixture", "prior", role="worker", assigned_spec_id=A)
        await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
        first, = await notices(s)
        assert "fixture:prior" in first["body"]
        await s.store.update_session("fixture", "prior", assigned_spec_id="")
        await s.store.open_session("fixture", "current", role="worker", assigned_spec_id=A)
        assert await dispatch(s) == 0
        await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
        assert await dispatch(s) == 1
        first, second = await notices(s)
        assert first["terminal_at"] and not first["delivered_at"] and second["delivered_at"]
        assert "fixture:current" in second["body"] and "fixture:prior" not in second["body"]


@pytest.mark.parametrize("conflict", [True, False])
def test_closed_lane_keeps_historical_binding_after_new_work(conflict):
    async def body(env):
        lead = await env.seat("shared", role="lead")
        first = (await env.adopt("stream:first", state="paused", owner="operator", lead=lead, members=[A]))["lane"]
        await seed_lane_work(env.store, first["lane_id"], "completed")
        assert (await env.store.reconcile_lane_lifecycle())["completed"] == [first["lane_id"]]
        second = (await env.adopt("stream:second", state="paused", owner="operator", lead=lead))["lane"] if conflict else None
        await seed_lane_work(env.store, first["lane_id"], "in_progress")
        await env.store.reconcile_lane_lifecycle()
        await env.store.reconcile_lane_lifecycle()
        shown = await env.store.get_work_lane(first["lane_id"])
        assert shown["lane"]["work_state"] == "done"
        assert shown["lane"]["bound_stream_id"] == lead[0]
        assert not [e for e in shown["events"] if e["payload"].get("auto") == "work_added"]
        if conflict:
            assert (await env.store.get_work_lane(second["lane_id"]))["lane"]["bound_stream_id"] == lead[0]
    run(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("attempted", [False, True])
async def test_retirement_delivers_the_mixed_digest_survivor_once(tmp_path, monkeypatch, isolated_config, attempted):
    from store_routing import _insert_outbound_notice_conn
    from test_work_lane_alert_sink import adopt, drain
    from work_item_tracking import retire_lane_alerts

    async with instance(tmp_path) as s:
        desk = s.origin["stream_id"]
        await adopt(s)
        await drain(s)
        await s.server.error_alerts.reconcile()
        survivor, = await s.store.submit(lambda conn: [r[0] for r in conn.execute(
            "SELECT body FROM v2_outbound_notices WHERE kind='front_desk_held'")])

        def seed(conn):
            with conn:
                _insert_outbound_notice_conn(conn, notice_id="lane_stale", tell_id="lane_stale",
                    kind="front_desk_held", dedupe_key="lane_stale", recipient_stream_id=desk, body="Retired lane clock.",
                    created_at=OLD, metadata={"family": "work_lane.v1", "code": "lane_stale",
                        "root_generation": s.origin["session_generation"], "error_alert_v1": True,
                        "notification_id": "lane_stale", "intent_kind": "initial", "policy_mode": "digest"})
        await s.store.submit(seed)
        await s.composite.front_desk_digest.tick()

        def digest_rows(conn):
            return [dict(r) for r in conn.execute("SELECT * FROM v2_outbound_notices WHERE kind='error_alert'")]
        original, = await s.store.submit(digest_rows)
        if attempted:
            async def interrupt_settlement(*_args, **_kwargs):
                raise RuntimeError("fixture restart before outbox settlement")
            with monkeypatch.context() as crash:
                crash.setattr(s.store, "complete_outbound_notice", interrupt_settlement)
                with pytest.raises(RuntimeError, match="fixture restart"):
                    await s.queue.drain_once(kinds=["error_alert"], force=True)
            proof = await s.store.get_tell_delivery(original["tell_id"])
            assert proof and proof["reply"]["delivery_status"] == "delivered"
            assert sum(survivor in text for text in s.provider.pastes) == 1

        def upgrade(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (original["notice_id"],))
                conn.execute("DELETE FROM kv WHERE k='work_lane_rule_alerts_retired'")
                retire_lane_alerts(conn, NOW)
        await s.store.submit(upgrade)
        await s.composite.front_desk_digest.tick()
        assert await s.queue.drain_once(kinds=["error_alert"], force=True) == 1
        assert sum(survivor in text for text in s.provider.pastes) == 1
        delivered, = [row for row in await s.store.submit(digest_rows) if row["delivered_at"]]
        assert (delivered["tell_id"] == original["tell_id"]) == attempted


def test_fresh_set_lead_routes_the_existing_reply_to_the_new_generation(record_testsuite_property):
    from test_work_lanes import assert_routed_reply_delivered, seed_routed_lane_input

    async def body(env):
        old_lead = await env.seat("prior", role="lead")
        new_lead = await env.seat("replacement", role="lead")
        lane = (await env.adopt(state="paused", owner="operator", lead=old_lead, members=[A]))["lane"]
        await seed_routed_lane_input(env.store, lane, old_lead)
        await env.op("set_lead", {"lead": {"stream_id": new_lead[0], "generation": new_lead[1]}},
                     lane=lane["lane_id"], version=lane["version"])
        await assert_routed_reply_delivered(env.store, lane, new_lead)
        record_testsuite_property("phase_a_journey", "fresh_set_lead_reply")
    run(body)


@pytest.mark.asyncio
async def test_a_real_status_line_change_clears_no_progress(
    tmp_path, monkeypatch, isolated_config, record_testsuite_property,
):
    from _shared.work_observations import read_work_candidate
    from test_work_item_tracking import dispatch

    folder = tmp_path / "work" / "analysis" / A.removeprefix("spec_")
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text(f"---\nid: {A}\ntitle: A fixture\n---\n## Acceptance Criteria\n- [ ] Review.\n")
    summary = folder / "summary.md"
    summary.write_text("**Status** — The review is pending.\n\n**Next action** — Review the fixture.\n")
    monkeypatch.setenv("WORK_LANE_STALE_H", "1")
    clock = time.time()
    stamp = datetime.fromtimestamp(clock, timezone.utc).isoformat()
    monkeypatch.setattr("store_work_lanes._now", lambda: stamp)
    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await s.store.open_session("fixture", "planner", role="planner", assigned_spec_id=A, pane_status="pane_alive")

        async def scan(now):
            source = read_work_candidate(folder, "analysis", now=now, quiet_s=0)
            await s.store.reconcile_work_observations(dict(available=True, root_configured=True,
                candidates={A: [source]}, errors={}, scanned_at=now), settle_s=0, sweep=True)

        await scan(clock)
        stamp = datetime.fromtimestamp(clock + 3601, timezone.utc).isoformat()
        await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
        pending, = await notices(s)
        assert [c["condition"] for c in pending["meta"]["tracking_causes"]] == ["no_progress"]
        assert await dispatch(s) == 1

        summary.write_text("**Status** — The first review completed and the result is recorded.\n\n"
                           "**Next action** — Review the fixture.\n")
        await scan(clock + 3602)
        stamp = datetime.fromtimestamp(clock + 3602, timezone.utc).isoformat()
        await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
        cleared = await s.store.submit(lambda conn: conn.execute(
            "SELECT cleared_at FROM v2_item_tracking WHERE spec_id=?", (A,)).fetchone()[0])
        assert cleared == stamp and await dispatch(s) == 0
        record_testsuite_property("phase_a_journey", "status_line_change_clears_no_progress")


@pytest.mark.asyncio
@pytest.mark.parametrize("observer,durable,live", [
    ("remote", "pane_alive", "pane_dead"),
    ("remote", "unknown", "pane_alive"),
    ("remote", "pane_dead", "pane_alive"),
    ("local", "pane_alive", "pane_dead"),
    ("local", "unknown", "pane_alive"),
    ("local", "pane_dead", "pane_alive"),
    ("overlay", "pane_alive", "pane_dead"),
    ("overlay", "unknown", "pane_alive"),
    ("breaker", "pane_alive", "pane_alive"),
    ("breaker", "unknown", "unknown"),
])
async def test_case_1_durable_qualification_survives_presence_transitions(
    tmp_path, monkeypatch, isolated_config, observer, durable, live,
):
    from unittest.mock import AsyncMock
    from mirror import Mirror
    from presence import PresenceObservation, RemotePresence
    from sessions import LIVE_OVERLAY_FIELDS
    from test_remote_presence import _FakeHosts, _FakeTmux
    from test_work_item_tracking import adopt

    async with instance(tmp_path) as s:
        lane = await adopt(s, kind="behind")
        sessions = s.server.sessions
        host = "peer" if observer in {"remote", "breaker"} else "fixture"
        name = "v2-lead"
        row = await sessions.open(host, name, provider="codex", role="lead", assigned_spec_id=A,
                                  pane_status=durable)
        stream = row["stream_id"]
        if observer in {"remote", "breaker"}:
            online = {host: observer != "breaker"}
            hosts = _FakeHosts("fixture", {host: _FakeTmux((0, ""))}, online)
            remote = RemotePresence(sessions, hosts)
            state = "host_online_tmux_present" if live == "pane_alive" else "host_online_tmux_absent"
            remote.apply_observation([row], PresenceObservation(
                host, state, alive={name: "42"} if state.endswith("present") else {}))
            if observer == "breaker":
                assert sessions.get(stream)["online"] is False
                await assert_durable_goal_views(s, lane, stream, durable == "pane_alive")
                online[host] = True
                remote.apply_observation([row], PresenceObservation(host, "ambiguous"))
        elif observer == "local":
            mirror = Mirror(s.store, sessions, None, AsyncMock(), local_host=host)
            monkeypatch.setattr(mirror, "_persist", AsyncMock())  # Read while persistence is still pending.
            await mirror._observe_liveness(row, "42" if live == "pane_alive" else "")
            mirror._persist.assert_awaited_once()
        else:
            overlay = dict.fromkeys(LIVE_OVERLAY_FIELDS)
            overlay.update(pane_status=live, working=True, online=live == "pane_alive",
                           capture_generation=row["session_generation"], capture_observed_at=time.time(),
                           capture_liveness="idle", background_busy=True, preview="new pane")
            sessions.apply_live(stream, **overlay)
        assert sessions.get(stream)["pane_status"] == live
        assert (await s.store.fetch_session(host, name))["pane_status"] == durable
        await assert_durable_goal_views(s, lane, stream, durable == "pane_alive",
                                        working=observer == "overlay" and live == "pane_alive")


async def assert_durable_goal_views(subject, lane, stream, qualified, *, seats=1, working=False):
    owners = (await subject.store.submit(attendance_conn)).owners
    assert (stream in owners.get(A, [])) is qualified
    server = subject.server
    server.work_lanes = subject.inventory
    auth = {"_auth_context": {"operator_authenticated": True}}
    listed = await server._on_work_lanes_list(auth)
    shown = await server._on_work_lanes_show(dict(auth, lane_id=lane["lane_id"]))
    inventory = await subject.inventory.current(read=True)
    views = [
        next(row for row in listed["lanes"] if row["lane_id"] == lane["lane_id"]),
        shown["projection"],
        next(row for row in inventory["lanes"] if row["lane_id"] == lane["lane_id"]),
    ]
    for view in views:
        item = next(row for row in view["members"] if row["spec_id"] == A)
        assert (item["lead_seat"] or {}).get("stream_id") == (stream if qualified else None)
        assert item["seats_total"] == seats
        assert view["goal_classes"][0] == ("w" if working else "m")
    assert shown["projection"]["goals"][0]["moving"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change,qualified,seats", [
    ({"pane_status": "unknown"}, False, 1),
    ({"pane_status": "pane_dead"}, False, 1),
    ({"offline_since_ts": 20}, False, 1),
    ({"presumed_dead_at": OLD}, False, 0),
    ({"role": "worker"}, False, 1),
    ({"role": "nexus"}, True, 1),
    ({"provider": "composite"}, False, 0),
    ({"assigned_spec_id": B}, False, 0),
])
async def test_case_1_committed_seat_changes_reach_all_views_before_the_cache(
    tmp_path, monkeypatch, isolated_config, change, qualified, seats,
):
    from test_work_item_tracking import adopt

    async with instance(tmp_path) as s:
        lane = await adopt(s, kind="behind")
        sessions = s.server.sessions
        row = await sessions.open("fixture", "v2-lead", provider="codex", role="lead", assigned_spec_id=A,
                                  pane_status="pane_alive")
        stream = row["stream_id"]
        await assert_durable_goal_views(s, lane, stream, True)
        await s.store.update_session("fixture", "v2-lead", **change)
        await assert_durable_goal_views(s, lane, stream, qualified, seats=seats)
        await s.store.update_session("fixture", "v2-lead", **{field: row.get(field) for field in change})
        await assert_durable_goal_views(s, lane, stream, True)


@pytest.mark.asyncio
async def test_case_1_fresh_seat_and_reused_stream_without_a_matching_cache_row(
    tmp_path, monkeypatch, isolated_config,
):
    from test_work_item_tracking import adopt

    async with instance(tmp_path) as s:
        lane = await adopt(s, kind="behind")
        first = await s.store.open_session("fixture", "v2-lead", provider="codex", role="lead",
                                          assigned_spec_id=A, pane_status="pane_alive")
        stream = first["stream_id"]
        assert s.server.sessions.get(stream) is None
        await assert_durable_goal_views(s, lane, stream, True)
        await s.server.sessions.refresh()
        await s.store.update_session("fixture", "v2-lead", status="closed")
        assert s.server.sessions.get(stream)["session_generation"] == first["session_generation"]
        await assert_durable_goal_views(s, lane, stream, False, seats=0)
        second = await s.store.open_session("fixture", "v2-lead", provider="codex", role="lead",
                                           assigned_spec_id=A, pane_status="unknown")
        assert second["session_generation"] != first["session_generation"]
        assert s.server.sessions.get(stream)["session_generation"] == first["session_generation"]
        await assert_durable_goal_views(s, lane, stream, False)
        await s.store.update_session("fixture", "v2-lead", pane_status="pane_alive")
        await assert_durable_goal_views(s, lane, stream, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", [
    "unattended", "seats_on_stopped_item", "no_progress", "owed", "status_behind",
])
@pytest.mark.parametrize("clear", ["alone", "sibling", "desk_unavailable", "attempted"])
async def test_case_3_any_observed_clear_reopens_exact_evidence(
    tmp_path, monkeypatch, isolated_config, condition, clear,
):
    """Run real durable tracking with exact repeated evidence from each producer."""
    from collections import defaultdict
    from datetime import datetime, timedelta
    import work_item_tracking as tracking

    start = datetime.fromisoformat("2026-11-23T19:00:00+00:00")
    sibling = "status_behind" if condition != "status_behind" else "owed"
    observed_causes = {condition}
    unknown = set()
    desk_available = True
    actual_principal = tracking.front_desk_principal

    def collect(*_args, **_kw):
        return (defaultdict(dict, {A: {kind: tracking.cause(kind, "observed", kind, action="Check the item.")
                                       for kind in observed_causes}}),
                defaultdict(set, {A: unknown.copy()}), True)

    async with instance(tmp_path) as s:
        await seed_observations(s.store, [observed(A)])
        monkeypatch.setattr(tracking, "collect", collect)
        monkeypatch.setattr(tracking, "front_desk_principal",
                            lambda *args: actual_principal(*args) if desk_available else None)
        grace = 600 if condition in tracking.GRACE_CONDITIONS else 0
        monkeypatch.setenv("WORK_ALERT_GRACE_S", str(grace))

        async def reconcile(offset):
            stamp = (start + timedelta(seconds=offset)).isoformat()
            await s.store.submit(lambda conn: tracking.reconcile(conn, [], stamp))
            return await notices(s)

        async def delivered(row, offset):
            stamp = (start + timedelta(seconds=offset)).isoformat()
            await s.store.submit(lambda conn: conn.execute(
                "UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?",
                (stamp, row["notice_id"])))

        if grace:
            assert await reconcile(0) == []
            assert await reconcile(grace - 1) == []
        first, = await reconcile(grace)
        await delivered(first, grace)
        if clear != "alone":
            observed_causes.add(sibling)
            first, combined = await reconcile(grace + 1)
            if clear == "attempted":
                await seed_attempted_tracking_input(s.store, combined)
            else:
                await delivered(combined, grace + 1)
        before = len(await notices(s))
        observed_causes.remove(condition)
        unknown.add(condition)
        assert len(await reconcile(grace + 2)) == before
        observed_causes.add(condition)
        unknown.clear()
        assert len(await reconcile(grace + 3)) == before  # An unknown read does not end an occurrence.
        observed_causes.remove(condition)
        assert len(await reconcile(grace + 4)) == before
        observed_causes.add(condition)
        after_clear = grace + 5
        if grace:
            assert len(await reconcile(after_clear)) == before
            assert len(await reconcile(after_clear + grace - 1)) == before
        desk_available = clear != "desk_unavailable"
        rows = await reconcile(after_clear + grace)
        if not desk_available:
            assert len(rows) == before
            desk_available = True
            rows = await reconcile(after_clear + grace + 1)
        assert len(rows) == before + 1
        new = rows[-1]
        assert new["meta"]["delivery_type"] == ("initial" if clear == "alone" else "changed")
        assert {c["condition"] for c in new["meta"]["tracking_causes"]} == observed_causes
        sent = after_clear + grace + 1
        await delivered(new, sent)
        assert len(await reconcile(sent + 3599)) == before + 1
        hourly = await reconcile(sent + 3600)
        assert len(hourly) == before + 2 and hourly[-1]["meta"]["delivery_type"] == "repeat"


async def seed_attempted_tracking_input(store, notice):
    await store.submit(lambda conn: conn.execute(
        "INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES(?,?,?)",
        (notice["tell_id"], '{"outcome":"pasted_unsubmitted"}', time.time())))


@pytest.mark.asyncio
async def test_case_3_packet_replacement_reenters_while_unattended_continues(
    tmp_path, monkeypatch, isolated_config,
):
    from test_work_item_tracking import adopt, dispatch

    monkeypatch.setenv("WORK_ALERT_GRACE_S", "600")
    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await adopt(s, members=[A])
        await seed_observations(s.store, [dict(observed(A), checkpoint_first_observed_at=OLD)])
        await seed_packet(s.store, A, "review")

        async def check(minute):
            stamp = f"2026-11-23T19:{minute:02}:00Z"
            monkeypatch.setattr("store_work_lanes._now", lambda: stamp)
            await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
            return await dispatch(s)

        assert await check(0) == 1
        assert await check(10) == 1
        def change_packet(conn, replacement=False):
            with conn:
                if replacement:
                    conn.execute("INSERT INTO v2_external_work_packets "
                                 "(watch_id,tag,spec_id,state,opened_at,state_at,evidence_at) VALUES "
                                 "('fixture','replacement',?,'review',5,5,5)", (A,))
                else:
                    conn.execute("UPDATE v2_external_work_packets SET state='done'")

        await s.store.submit(change_packet)
        assert await check(11) == 0
        await s.store.submit(lambda conn: change_packet(conn, replacement=True))
        assert await check(12) == 1
        proof = (await notices(s))[-1]
        assert proof["meta"]["delivery_type"] == "changed"
        assert {c["condition"] for c in proof["meta"]["tracking_causes"]} == {"unattended", "no_progress"}


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", ["status_line", "seat_detached", "working_stage"])
async def test_case_3_no_progress_seat_arm_reenters_after_a_fresh_clear(
    tmp_path, monkeypatch, isolated_config, clear,
):
    from test_work_item_tracking import adopt, dispatch, seed_reports

    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await adopt(s, members=[A])
        await seed_reports(s.store, A)
        await s.store.open_session("fixture", "v2-worker", provider="codex", role="worker",
                                   assigned_spec_id=A, pane_status="pane_alive")
        initial = dict(observed(A), checkpoint_first_observed_at=OLD)
        await seed_observations(s.store, [initial])

        async def check(minute):
            stamp = f"2026-11-23T19:{minute:02}:00Z"
            monkeypatch.setattr("store_work_lanes._now", lambda: stamp)
            await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
            return await dispatch(s)

        assert await check(0) == 1
        if clear == "status_line":
            def advance(conn):
                with conn:
                    conn.execute("UPDATE v2_work_item_observations SET record_json="
                                 "json_set(record_json,'$.progress_at','2026-11-23T19:01:00Z') WHERE spec_id=?", (A,))
            await s.store.submit(advance)
        elif clear == "seat_detached":
            await s.store.update_session("fixture", "v2-worker", assigned_spec_id=B)
        else:
            await seed_observations(s.store, [dict(initial, status="needs_qa")])
        await check(1)
        def active_causes(conn):
            return json.loads(conn.execute(
                "SELECT causes FROM v2_item_tracking WHERE spec_id=? AND cleared_at IS NULL", (A,)).fetchone()[0])
        assert "no_progress" not in await s.store.submit(active_causes)
        await s.store.update_session("fixture", "v2-worker", assigned_spec_id=A)
        await seed_observations(s.store, [initial])
        assert await check(2) == 1
        row = (await notices(s))[-1]
        assert row["meta"]["delivery_type"] == "changed"
        assert "no_progress" in {cause["condition"] for cause in row["meta"]["tracking_causes"]}


@pytest.mark.asyncio
async def test_case_3_continuous_legacy_cause_keeps_the_delivered_clock_after_restart(
    tmp_path, monkeypatch, isolated_config,
):
    from test_work_item_tracking import dispatch

    async with instance(tmp_path) as s:
        await activate(s, monkeypatch, "expiry")
        await seed_observations(s.store, [observed(A)])
        stamp = "2026-11-23T19:00:00Z"
        monkeypatch.setattr("store_work_lanes._now", lambda: stamp)
        await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
        assert await dispatch(s) == 1
        first, = await notices(s)

        def previous_daemon_state(conn):
            with conn:
                conn.execute("UPDATE v2_item_tracking SET causes="
                             "json_remove(causes,'$.unattended.cause_occurrence') WHERE spec_id=?", (A,))

        await s.store.submit(previous_daemon_state)
    async with instance(tmp_path) as s:
        stamp = "2026-11-23T19:01:00Z"
        await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
        assert [row["notice_id"] for row in await notices(s)] == [first["notice_id"]]
