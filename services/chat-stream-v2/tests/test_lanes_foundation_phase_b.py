"""Fail-first journeys for lane mutations, work assignment, and the seat reader."""
import asyncio
import json

import pytest

from main import assemble_server
from sessions import VerbError
from test_lanes_foundation_phase_a import grant
from test_spawn_wip_cap import HOST, setup
from test_system_notification_producer import Peer
from test_work_lane_assignment import agent, env, front_desk, item, refused, seat, spec_update
from test_work_lane_goals import adopt_with_goal, reconcile, scanner, write_goal, write_item
from test_work_lanes import ASSISTANT, FD, run, seed_lane_work, seed_pending_goal, synthetic_epic
from work_attendance import attendance_ids


def at_stage(root, stem, status):
    identity = item(root, stem)
    if status != "in_progress":
        destination = root / "work" / status / stem
        destination.parent.mkdir(parents=True, exist_ok=True)
        (root / "work/in_progress" / stem).rename(destination)
    return identity


@pytest.mark.parametrize("owner", ["fd", "operator"])
def test_case_6_lane_state_reason_and_legacy_owner(owner):
    async def body(env):
        lead = await env.seat("state-lead", role="lead", parent_stream_id=FD)
        lane = (await env.adopt(state="paused", owner=owner, lead=lead))["lane"]
        await seed_lane_work(env.store, lane["lane_id"])
        args = {"lane": lane["lane_id"], "version": lane["version"]}
        payload = {"to": "done", "outcome": "Work shipped"}
        with pytest.raises(ValueError, match="^work_lane_reason_required$"):
            await env.op("set_state", payload, **args)
        result = await env.op("set_state", {**payload, "reason": "Verified delivery",
                              "operator_confirmation": {"question_id": "obsolete"}}, **args)
        assert result["lane"]["work_state"] == "done"
        assert result["lane"]["owner_kind"] == owner
        assert result["event"]["payload"]["reason"] == "Verified delivery"
        assert "operator_confirmation" not in result["event"]["payload"]
        assert result["event"]["consumed_question_id"] is None
    run(body)


def test_case_8_adopt_title_and_replay():
    from _shared.work_goals import derive_lane_id

    async def body(env):
        async def payload(key):
            goal = synthetic_epic(key)
            await seed_pending_goal(env.store, goal, derive_lane_id(ASSISTANT, key))
            return {"adoption_key": key, "title": "Unique title", "work_state": "paused",
                    "visible_chat": {"stream_id": ASSISTANT}, "goals": [goal]}

        initial = await payload("stream:one")
        first = await env.op("adopt", initial, request_id="adopt-one")
        assert first["lane"]["owner_kind"] == "fd"
        with pytest.raises(ValueError, match="^work_lane_title_conflict$"):
            await env.op("adopt", await payload("stream:two"), request_id="adopt-two")
        replay = await env.op("adopt", initial, request_id="adopt-one")
        assert replay["duplicate"] and replay["event"] == first["event"]
    run(body)


def test_case_8_members_messages(tmp_path):
    async def body(env):
        lane = await adopt_with_goal(env, key="stream:one", state="paused", owner="operator")
        other = await adopt_with_goal(env, key="stream:two", name="other", state="paused", owner="operator")
        write_goal(tmp_path, lane["lane_id"])
        write_goal(tmp_path, other["lane_id"], "other")
        write_item(tmp_path, "owned")
        write_item(tmp_path, "other", epic="epic_other")
        await reconcile(env.store, scanner(tmp_path))
        args = {"lane": lane["lane_id"], "version": lane["version"]}
        with pytest.raises(ValueError, match="work_lane_members_source_epic_required"):
            await env.op("set_members", {"members": []}, **args)
        with pytest.raises(ValueError, match="work_lane_member_conflict"):
            await env.op("set_members", {"members": ["spec_demo__owned", "spec_demo__other"]}, **args)
    run(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ready_for_dev", "blocked", "analysis", "in_progress", "backlog"])
@pytest.mark.parametrize("role", ["lead", "nexus", "planner", "worker", "qa"])
async def test_case_7_direct_commission(env, status, role):
    target = at_stage(env.root, "demo__target", status)
    ctl, _, tmux = await setup(env.root, env.store, env.monkeypatch)
    caller = await seat(env.store, "caller", role="lead")
    msg = agent(caller, spec=target, role=role)
    if status in {"analysis", "in_progress"}:
        assert (await ctl.spawn(msg, HOST))["type"] == "spawn.ok"
    else:
        error = await refused(ctl, msg)
        assert error.code == "work_item_not_started" and target in str(error)
        assert tmux.created == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["assign", "attach"])
@pytest.mark.parametrize("status", ["ready_for_dev", "blocked", "analysis", "in_progress"])
async def test_case_7_assign_attach(env, action, status):
    target = at_stage(env.root, "demo__target", status)
    ctl, sessions, _ = await setup(env.root, env.store, env.monkeypatch)
    chat = await seat(env.store, "recipient", role="worker")
    auth = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
    if status in {"analysis", "in_progress"}:
        updated = await spec_update(env, ctl, sessions, action, chat[0], target, auth)
        assert target in attendance_ids(updated["session"])
    else:
        with pytest.raises(VerbError) as caught:
            await spec_update(env, ctl, sessions, action, chat[0], target, auth)
        assert caught.value.code == "work_item_not_started" and target in str(caught.value)
        assert not attendance_ids(await env.store.fetch_session(HOST, "recipient"))


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["assign", "attach"])
async def test_case_7_assign_attach_desk_exemption(env, action):
    ctl, sessions, _, desk, _, _, _ = await front_desk(env)
    target = at_stage(env.root, "demo__stopped", "blocked")
    updated = await spec_update(env, ctl, sessions, action, desk[0], target, {"operator_authenticated": True})
    assert updated["session"]["spec_ids"][-1] == target


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_case_7_detach(env, explicit):
    remove = at_stage(env.root, "demo__remove", "blocked")
    survivor = at_stage(env.root, "demo__survivor", "blocked")
    ctl, sessions, _ = await setup(env.root, env.store, env.monkeypatch)
    await env.store.open_session(HOST, "recipient", provider="claude", role="worker",
                                 spec_ids=[remove, survivor], assigned_spec_id=None,
                                 spec_binding_provenance=[grant(survivor, "operator_v2")] if explicit else [])
    updated = await spec_update(env, ctl, sessions, "detach", f"{HOST}:recipient", remove,
                                {"operator_authenticated": True})
    assert attendance_ids(updated["session"]) == ({survivor} if explicit else set())


def test_case_10_item_seats(tmp_path, monkeypatch):
    token = tmp_path / "reader-token"
    token.write_text("synthetic-reader-secret")
    token.chmod(0o600)
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN_FILE", str(token))
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")

    async def body(env):
        env.store.lifecycle_front_desk = {"name": env.composite.config.name,
                                          "env_binding": env.composite._env_binding()}
        identity = "spec_demo__seated"
        host, name = FD.split(":", 1)
        await env.store.update_session(host, name, assigned_spec_id=identity)
        await env.seat("worker", role="worker", assigned_spec_id=identity)
        await env.seat("qa", role="qa", spec_ids=[identity, "spec_demo__other"],
                       spec_binding_provenance=[grant(identity, "spawn_explicit")])
        await env.seat("roleless", assigned_spec_id=identity)
        await env.seat("tag-only", role="lead", spec_ids=[identity],
                       spec_binding_provenance=[grant(identity, "parent_inherited")])
        await env.seat("dead", role="lead", assigned_spec_id=identity, presumed_dead_at="2026-01-01T00:00:00Z")
        await env.seat("composite", provider="composite", assigned_spec_id=identity)
        await env.seat("protected", role="assistant", assigned_spec_id=identity)

        server = assemble_server(store=env.store)
        peer = Peer("127.0.0.1")
        remote = Peer("192.0.2.1")

        async def rpc(kind, socket=peer, **payload):
            frames = await server._dispatch(json.dumps({"type": kind, "request_id": "read", **payload}),
                                            websocket=socket)
            return frames[0]

        assert (await rpc("hello", from_stream_id="work-report-reader", stream_token="synthetic-reader-secret",
                          subscribe={"snapshot": False, "mode": "rpc"}))["type"] == "ready"
        request = {"spec_id": "  spec_" + identity + "  "}
        expected = {"type": "work.item.seats.ok", "request_id": "read", "known": True, "seats": [
            {"stream_id": f"host-a:{name}", "role": role}
            for name, role in [("qa", "qa"), ("roleless", None), ("worker", "worker")]],
            "release": {"shipped": False, "certified_outcome": None, "report_id": None, "certified_by": None}}
        assert await rpc("work.item.seats", **request) == expected
        assert await rpc("work.item.seats", Peer("127.0.0.1"), **request) == expected
        assert await rpc("work.item.seats", remote, **request) == {
            "type": "work.item.seats.error", "request_id": "read", "error_code": "authentication_required",
            "error": "Work item seat lookup was denied.",
        }
        assert (await rpc("work.item.seats", spec_id="spec_demo__empty")) == {**expected, "seats": []}
        assert (await rpc("work.item.seats", spec_id="spec_", extra=True))["type"] == "work.item.seats.error"
        assert (await rpc("work.report.get", report_id="missing"))["error_code"] == "not_found"
        for verb in ("list_sessions", "spawn", "session_close", "send", "report", "work.owed", "unknown.verb"):
            assert (await rpc(verb))["error_code"] == "system_producer_forbidden"

        def unavailable(_conn):
            raise ValueError("inventory unavailable")
        monkeypatch.setattr("work_attendance.attendance_rows_conn", unavailable)
        assert await rpc("work.item.seats", **request) == {**expected, "known": False, "seats": []}
    run(body)


@pytest.mark.parametrize("old_confirmation", [False, True])
def test_case_6_routing_cancel(old_confirmation):
    from store import Store
    from test_assistant_standing_authority import admission, setup_case
    from test_assistant_composite import AUTHORITY_STREAM, COMPOSITE_STREAM, CONVERSATION_STREAM

    async def journey():
        store = Store(":memory:")
        store.start()
        composite = None
        try:
            composite, _, _, _ = await setup_case(store)
            lane = await composite.operation(admission(), actor_stream_id=AUTHORITY_STREAM)
            lid = lane["lane_id"]
            def legacy_owner(conn):
                conn.execute("UPDATE v2_assistant_composite_lanes SET phase='execution',owner_kind='operator' "
                             "WHERE lane_id=?", (lid,))
                conn.commit()
            await store.submit(legacy_owner)
            payload = {"decision_id": "cancel", "transition": "cancel", "from_phase": "execution",
                       "to_phase": "cancelled", "operator_basis_message_ids": ["operator-input"]}
            request = {"operation": "lane.decision", "request_id": "cancel", "composite_stream_id": COMPOSITE_STREAM,
                       "dispatch_id": "luna-dispatch", "lane_id": lid, "expected_lane_version": 1}
            for change, version, actor, code in [
                ({"from_phase": "discussion"}, 1, AUTHORITY_STREAM, "assistant_lane_decision_transition_invalid"),
                ({"operator_basis_message_ids": ["unknown-input"]}, 1, AUTHORITY_STREAM,
                 "assistant_operation_basis_scope_unverified"),
                ({}, 2, AUTHORITY_STREAM, "assistant_lane_version_conflict"),
                ({}, 1, CONVERSATION_STREAM, "assistant_operation_astra_required"),
            ]:
                with pytest.raises(ValueError, match=f"^{code}$"):
                    await composite.operation({**request, "expected_lane_version": version,
                        "payload": {**payload, **change}}, actor_stream_id=actor)
            if old_confirmation:
                payload["operator_confirmation"] = {"question_id": "obsolete"}
            result = await composite.operation({**request, "payload": payload}, actor_stream_id=AUTHORITY_STREAM)
            assert result["next_phase"] == "cancelled"
            assert (await composite.operation({**request, "payload": payload},
                                              actor_stream_id=AUTHORITY_STREAM))["duplicate"]
        finally:
            if composite:
                await composite.stop()
            store.stop()
    asyncio.run(journey())


@pytest.mark.parametrize("operation", ["lane.close", "lane.decision"])
def test_case_6_routing_promoted_refuses(tmp_path, operation):
    # Reuse the real socket/CLI terminal routing journey and its finished control.
    from test_work_lane_manual_close import test_terminal_routing_checks_adopted_lane_and_keeps_phase_effect
    test_terminal_routing_checks_adopted_lane_and_keeps_phase_effect(tmp_path, operation)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["second-stopped", "two-working", "inherited-stopped",
                                     "inherited-working", "context"])
async def test_case_7_resolved_binding(env, binding):
    working = at_stage(env.root, "demo__working", "analysis")
    stopped = at_stage(env.root, "demo__stopped", "blocked")
    other = at_stage(env.root, "demo__other", "in_progress")
    ctl, _, _ = await setup(env.root, env.store, env.monkeypatch)
    inherited = binding.startswith("inherited") or binding == "context"
    assigned = stopped if binding == "inherited-stopped" else working
    caller = await seat(env.store, "caller", assigned, stopped if assigned != stopped else other, assigned=assigned)
    msg = agent(caller, role="worker")
    if not inherited:
        msg["spec_ids"] = [working, stopped if binding == "second-stopped" else other]
    if binding in {"second-stopped", "inherited-stopped"}:
        error = await refused(ctl, msg)
        assert error.code == "work_item_not_started" and stopped in str(error)
    else:
        assert (await ctl.spawn(msg, HOST))["type"] == "spawn.ok"
        child = await env.store.fetch_session(HOST, "child")
        expected = {working, other} if binding == "two-working" else {working}
        assert attendance_ids(child) == expected


@pytest.mark.asyncio
async def test_case_7_move_then_spawn(env):
    target = at_stage(env.root, "demo__moving", "ready_for_dev")
    ctl, _, _ = await setup(env.root, env.store, env.monkeypatch)
    caller = await seat(env.store, "caller")
    stem = target.removeprefix("spec_")
    new = env.root / "work/in_progress"
    new.mkdir(exist_ok=True)
    (env.root / "work/ready_for_dev" / stem).rename(new / stem)
    stale = await env.store.submit(lambda conn: conn.execute(
        "SELECT json_extract(record_json, '$.member.status') FROM v2_work_item_observations WHERE spec_id=?",
        (target,)).fetchone()[0])
    assert stale == "ready_for_dev"
    assert (await ctl.spawn(agent(caller, spec=target, role="lead"), HOST))["type"] == "spawn.ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [
    {"operator_authenticated": True, "operator_principal": "operator:fixture"},
    {"service_authenticated": True, "service_actor": "daemon:scheduler"},
    {"service_authenticated": True, "service_actor": "daemon:host-transfer"},
    {"service_authenticated": True, "service_actor": "daemon:recovery"},
    {"token_verified": True, "ruled_release": True},
])
async def test_case_7_exemptions(env, auth):
    target = at_stage(env.root, "demo__stopped", "blocked")
    ctl, _, _ = await setup(env.root, env.store, env.monkeypatch)
    caller = await seat(env.store, "caller", target, assigned=target)
    msg = agent(caller, spec=target, role="lead")
    msg["_auth_context"] = {**msg["_auth_context"], **auth} if auth.get("token_verified") else auth
    assert (await ctl.spawn(msg, HOST))["type"] == "spawn.ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("recurring", [False, True])
@pytest.mark.parametrize("move_inside_grace", [False, True])
async def test_case_7_schedule(env, recurring, move_inside_grace):
    import uuid
    from types import SimpleNamespace

    import launch
    from test_spawn_objective_compat import EchoPane
    from test_window_schedule_contract import FakeComms, future_time
    from test_work_item_tracking import activate, notices, observed
    from test_work_lane_assignment import lane
    from test_work_lane_episodes import seed_observations
    from window_schedule import WindowSchedule

    ctl, sessions, tmux, desk, _, _, composite = await front_desk(env)
    echo = EchoPane()
    env.monkeypatch.setattr(tmux, "paste", echo.paste)
    env.monkeypatch.setattr(tmux, "capture", echo.capture)
    target = at_stage(env.root, "demo__scheduled", "ready_for_dev")
    await lane(env.store, "wl-scheduled", target)
    await env.store.update_session(HOST, "front-desk", spec_ids=[target],
                                   spec_binding_provenance=[grant(target, "spawn_explicit")])
    env.store.lifecycle_front_desk = {"name": composite.config.name, "env_binding": composite._env_binding()}
    ctl.machine = launch.local_machine(HOST, cwd=str(env.root), claude_bin="/test/claude",
                                       projects_root=str(env.root), agent_orch_bin_dir="/test/bin")
    schedule = WindowSchedule(env.store, sessions, FakeComms("delivered"), ctl, local_host=HOST)
    schedule.mark_store_ready()
    auth = {"token_verified": True, "stream_id": desk[0], "session_generation": desk[1]}
    verb = "schedule.recurring.create" if recurring else "schedule.insert"
    fields = ({"name": "Run the scheduled exercise", "every": "daily", "at_time": "02:00", "parent": "none"}
              if recurring else {"fires_at_utc": future_time()})
    request = {"type": verb, "request_id": str(uuid.uuid4()), "from_stream_id": desk[0],
               "_auth_context": auth, "objective": "Exercise a scheduled lead", "target_host": HOST,
               "provider": "claude", "model": "claude-opus-4-8", "effort": "high", "role": "lead",
               "initial_prompt": "Do the scheduled work.", **fields}
    insert = schedule.recurring_create if recurring else schedule.schedule_insert
    with pytest.raises(VerbError) as before:
        await insert(request)
    assert before.value.code == "work_assignment_required"
    stored = await insert({**request, "request_id": str(uuid.uuid4()), "spec_ids": [target]})
    if recurring:
        created = stored["recurring"]
        assert created["owner_spec_ids"] == [target]
        materialised = await schedule.recurring_run({"type": "schedule.recurring.run",
            "request_id": str(uuid.uuid4()), "from_stream_id": desk[0], "_auth_context": auth,
            "recurring_id": created["recurring_id"]})
        schedule_id = materialised["schedule_id"]
    else:
        assert stored["schedule"]["owner_spec_ids"] == [target]
        schedule_id = stored["schedule"]["schedule_id"]

    env.monkeypatch.setenv("PENTACLE_VOICE_MODE", "off")
    env.monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_ENABLED", "0")
    env.monkeypatch.delenv("WORK_ALERT_GRACE_S", raising=False)
    subject = SimpleNamespace(store=env.store)
    await activate(subject, env.monkeypatch, "expiry")
    try:
        fired = await schedule._fire_schedule(schedule_id)
    except VerbError as exc:
        pytest.fail(f"Scheduled spawn failed: {exc.extra.get('spawn')}")
    assert fired["schedule"]["state"] == "fired", fired
    rows = [row for row in await env.store.list_sessions("open")
            if row["session_name"] != "front-desk" and target in attendance_ids(row)]
    child, = rows
    assert child["role"] == "lead"
    await seed_observations(env.store, [observed(target, "ready_for_dev")])
    await env.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:00:00Z")
    assert not await notices(subject)
    if move_inside_grace:
        before = env.root / "work/ready_for_dev/demo__scheduled"
        before.rename(env.root / "work/in_progress/demo__scheduled")
        await seed_observations(env.store, [observed(target, "in_progress")])
        await env.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:05:00Z")
    await env.store.reconcile_work_lane_episodes(None, now_iso="2026-11-23T19:10:00Z")
    conditions = {cause["condition"] for row in await notices(subject) for cause in row["meta"]["tracking_causes"]}
    assert ("seats_on_stopped_item" in conditions) is not move_inside_grace


@pytest.mark.asyncio
async def test_case_7_direct_commission_promptless(env):
    from test_work_lane_assignment import lane

    ctl, _, tmux, desk, _, _, _ = await front_desk(env)
    target = at_stage(env.root, "demo__promptless", "ready_for_dev")
    await lane(env.store, "wl-promptless", target)
    msg = agent(desk, spec=target, role="lead")
    msg.pop("command")
    error = await refused(ctl, msg)
    assert error.code == "work_item_not_started" and target in str(error)
    assert tmux.created == 0


@pytest.mark.asyncio
async def test_case_7_exempt_handoff(env):
    target = at_stage(env.root, "demo__continuity", "blocked")
    ctl, _, _ = await setup(env.root, env.store, env.monkeypatch)
    predecessor = await seat(env.store, "predecessor", target, assigned=target)
    msg = agent(predecessor, parent=False, name="successor", role="lead",
                handoff=True, handoff_from_stream_id=predecessor[0])
    assert (await ctl.spawn(msg, HOST))["type"] == "spawn.ok"
    assert (await env.store.fetch_session(HOST, "successor"))["assigned_spec_id"] == target


@pytest.mark.asyncio
async def test_case_7_exempt_resume(env):
    from main import assemble_sessions
    from spawnctl import SpawnCtl
    from test_spawn_resume import (_machine, _write_transcript, _closed_prior,
                                   ResumeTmux, _install_successful_spawn, RESUME_ID)

    original, _, _, caller, _, _, composite = await front_desk(env)
    target = at_stage(env.root, "demo__resume", "blocked")
    machine = _machine(env.root.parent)
    await _closed_prior(env.store, _write_transcript(machine))
    await env.store.update_session("localhost", "v2-original-fable", spec_ids=[target], assigned_spec_id=target)
    tmux = ResumeTmux()
    sessions = assemble_sessions(env.store, tmux=tmux, local_host="localhost")
    sessions.assistant.front_desk = composite
    ctl = SpawnCtl(env.store, sessions, tmux=tmux, machine=machine, specs=original.specs)
    _install_successful_spawn(ctl, sessions, tmux)
    reply = await ctl.spawn({"provider": "claude", "model": "claude-fable-5-1", "effort": "low",
        "resume_session_id": RESUME_ID, "request_id": "resume", "objective": "Resume the recorded seat",
        "_auth_context": {"token_verified": True, "stream_id": caller[0], "session_generation": caller[1]}}, "localhost")
    assert reply["type"] == "spawn.ok"
    assert (await env.store.fetch_session("localhost", "v2-original-fable"))["assigned_spec_id"] == target
