"""Exercise verified work assignments through the real routing control surface."""
import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest

from _shared.spawn_profiles import catalog
from model_routing_policy import RoutingError, check_retained, resolve, validate_policy
from sessions import VerbError
from tests.test_model_routing_integration import HOST, WIRE, call, instance, seat


def approved():
    path = Path(__file__).parent / "fixtures" / "model_routing_approved.json"
    return json.loads(path.read_text())


async def enable(ctl, draft):
    preview = await call(ctl, "preview", policy=draft, mode="enforce")
    fields = dict(policy=draft, mode="enforce", expected_revision=0, reason="Fixture publication",
                  confirm_policy=preview["confirm_policy"], request_id="apply-assignment")
    with pytest.raises(VerbError, match="confirm") as err:
        await call(ctl, "publish", **fields)
    assert err.value.code == "routing_confirmation_required"
    return await call(ctl, "publish", **fields, confirm_source=draft["assignment_rules"]["source_digest"])


@pytest.mark.asyncio
async def test_authenticated_purpose_and_preview(instance, monkeypatch):
    ctl, pane = instance
    auth, spec = await seat(ctl)
    await enable(ctl, approved())
    case = dict(role="planner", host=HOST, spec_id=spec, complexity="medium",
                assignment={"purpose": "ux_design"})
    view = await call(ctl, "preview", use_requester=True, cases=[case])
    assert view["results"][0]["proposed"]["model"] == "claude-fable-5-2"
    with pytest.raises(VerbError) as err:
        await call(ctl, "preview", use_requester=True, cases=[case], _auth_context=auth)
    assert err.value.code == "routing_assignment_forbidden"
    message = dict(WIRE, role="planner", spec_id=spec, parent_stream_id=auth["stream_id"],
                   routing=dict(WIRE["routing"], assignment=case["assignment"]), _auth_context=auth)
    with pytest.raises(VerbError) as err:
        await ctl.spawn(message, HOST)
    assert err.value.code == "routing_assignment_forbidden"
    assert not pane.created
    fake_account(monkeypatch, ctl)
    key = message["idempotency_key"]
    await call(ctl, "approve", stream_id=auth["stream_id"], generation=auth["session_generation"],
               **case, spawn_key=key, provider="claude", model="claude-fable-5-2", effort="high",
               expires_at=time.time()+120, reason="Design review", authority_ref="decision",
               expected_revision=1, request_id="approve-design")

    async def preview(spawn_key):
        return await call(ctl, "preview", use_requester=True, cases=[dict(case, spawn_key=spawn_key)],
                          _auth_context=auth)

    with pytest.raises(VerbError, match="Bind this assignment"):
        await preview("different-key")
    result = (await preview(key))["results"][0]["proposed"]
    assert result["model"] == (await ctl.spawn(message, HOST))["model_routing"]["model"]
    with pytest.raises(VerbError, match="Bind this assignment"):
        await preview(key)


def test_retained_review_obeys_hard_limits_after_preference_change():
    policy = approved()
    policy["assignment_rules"]["preservation"] = False
    qa = policy["roles"]["qa"]
    sol = dict(provider="codex", model="gpt-6.2-sol", effort="medium")
    ctx = dict(role="qa", phase="qa", complexity="high", producer_providers=["codex"], approved_tuple=sol)
    qa["choices"]["claude"] = dict(model="claude-opus-5-5", effort="medium")
    qa["preferred_provider"] = "claude"
    validate_policy(policy, catalog())
    assert resolve(policy, ctx, catalog())["provider"] == "claude"
    assert check_retained(policy, ctx, catalog(), **sol)["model"] == sol["model"]
    for changed in (dict(approved_tuple=None), dict(assignment={"impact": "change"}),
                    dict(complexity="very_high")):
        with pytest.raises(RoutingError):
            check_retained(policy, {**ctx, **changed}, catalog(), **sol)
    policy["qa_mode"] = "require"
    with pytest.raises(RoutingError):
        check_retained(policy, ctx, catalog(), **sol)


@pytest.mark.parametrize("floor", [{"risk": "elevated"}, {"producer_complexity": "high"}, {"predecessor_minimum": "high"}])
def test_mechanical_reviewer_cannot_ignore_floor(floor):
    ctx = dict(role="qa", phase="qa", complexity="routine", producer_providers=["codex"], **floor)
    pair = dict(provider="codex", model="gpt-6-luna", effort="max")
    policy = approved()
    with pytest.raises(RoutingError) as err:
        check_retained(policy, ctx, catalog(), **pair)
    assert err.value.code == "routing_model_forbidden"
    ctx.update(override=dict(**pair, reason="Test", authority_ref="fixture"), authorized_override=True)
    with pytest.raises(RoutingError) as err:
        resolve(policy, ctx, catalog())
    assert err.value.code == "routing_model_forbidden"


def test_assignment_policy_validation():
    policy = approved()
    assert validate_policy(policy, catalog()) == policy
    for field, value in (("difficult_lanes", ["a", "a"]), ("source_digest", "a"),
                         ("account", " "), ("preservation", 1)):
        bad = dict(policy, assignment_rules=dict(policy["assignment_rules"], **{field: value}))
        with pytest.raises(RoutingError):
            validate_policy(bad, catalog())


def fake_account(monkeypatch, ctl, alias="example"):
    # Supply the selected account at the native launch adapter. Keep the real
    # Store admission, replay and effect checks, including session persistence.
    launch = ctl._resolve_launch

    async def bound(*args, **kwargs):
        command, resolution, fields = await launch(*args, **kwargs)
        from tests.test_account_rotation import binding
        fields["account_binding"] = binding(alias, HOST, fields["provider"]).public()
        return command, resolution, fields

    pretrust = ctl.tmux.pretrust_codex_cwd

    async def trusted(cwd, *, code_home):
        assert code_home.startswith("/private-fixture/")
        return await pretrust(cwd)

    monkeypatch.setattr(ctl.tmux, "pretrust_codex_cwd", trusted)
    monkeypatch.setattr(ctl, "_resolve_launch", bound)


async def cli_handoff(monkeypatch, tmp_path, ctl, auth, level, *, key="next"):
    from agent_orch import cli, config
    source = auth["stream_id"]
    captured = []
    pasted = []

    async def capture(_config, payload, *, timeout):
        captured.append(payload)
        return {"type": "spawn.ok"}

    async def paste(name, text):
        pasted.append((name, text))

    async def observed(name, brief, *args, **kwargs):
        return pasted[-1] == (name, brief)

    async def native(_stream_id, brief, **kwargs):
        from types import SimpleNamespace
        return SimpleNamespace(proven=bool(brief))

    monkeypatch.setattr(ctl, "_confirm_native_initial_prompt", native)
    if not hasattr(ctl.tmux, "paste"):
        monkeypatch.setattr(ctl.tmux, "paste", paste, raising=False)
    monkeypatch.setattr(ctl, "_confirm_brief_delivery", observed)
    monkeypatch.setattr(cli, "load_config", lambda: config.Config("ws://unused", "", HOST, tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _: source)
    monkeypatch.setattr(cli, "spawn_once", capture)
    args = ["spawn", "--handoff", "--complexity", level, "--idempotency-key", key,
            "--initial-prompt", "Continue this assignment."]
    assert await asyncio.to_thread(cli.main, args) == 0
    return dict(captured[0], _auth_context=auth, caller_stream_id=source,
                from_stream_id=source, ready_marker="READY")


@pytest.mark.asyncio
async def test_design_handoff_keeps_purpose_and_account(instance, monkeypatch, tmp_path):
    ctl, pane = instance
    await enable(ctl, approved())
    _, spec = await seat(ctl)
    fake_account(monkeypatch, ctl)
    purpose = {"purpose": "ux_design"}
    request = dict(WIRE, role="planner", spec_id=spec, routing=dict(WIRE["routing"], assignment=purpose))
    first = await ctl.spawn(request, HOST)
    assert first["model_routing"]["assignment"] == purpose
    assert first["model_routing"]["model"] == "claude-fable-5-2"
    assert (await ctl.spawn(request, HOST))["replayed"]
    source = first["stream_id"]
    auth = dict(token_verified=True, stream_id=source, session_generation=first["session"]["session_generation"])
    wire = await cli_handoff(monkeypatch, tmp_path, ctl, auth, "medium")
    with pytest.raises(VerbError):
        await ctl.spawn(dict(wire, routing=dict(WIRE["routing"], assignment={"impact": "qa"})), HOST)
    with pytest.raises(VerbError) as conflict:
        await ctl.spawn(dict(wire, role="worker"), HOST)
    assert conflict.value.code == "routing_assignment_stale"
    assert pane.created == 1
    result = await ctl.spawn(wire, HOST)
    assert result["model_routing"]["assignment"] == purpose
    assert result["model_routing"]["model"] == "claude-fable-5-2"
    assert result["model_routing"]["account"]["alias"] == "example"
    assert pane.created == 2


@pytest.mark.asyncio
async def test_resolved_account_must_match_before_effect(instance, monkeypatch):
    ctl, pane = instance
    await enable(ctl, approved())
    fake_account(monkeypatch, ctl, alias="other")
    with pytest.raises(VerbError) as exc:
        await ctl.spawn(WIRE, HOST)
    assert exc.value.code == "routing_account_forbidden"
    assert pane.created == 0


@pytest.mark.asyncio
async def test_granted_review_repair_requires_new_scoped_grant(monkeypatch, tmp_path):
    import model_routing
    from tests.test_model_routing_qa import SPEC, SHA, state, assign, intent, send_msg, verdict
    store, sessions, pane, comms, _, _ = await state()
    try:
        async def observed(_tmux, _name, body, _provider, **kwargs):
            return pane.pastes[-1] == body

        comms._submission_evidence = observed
        ctl = comms.spawnctl
        await enable(ctl, approved())
        lead = await store.fetch_session(HOST, "lead")
        owner = await assign(store, sessions, comms, "builder", provider="codex")
        target = await sessions.open(HOST, "assigned", role="qa", provider="codex",
                                     effective_model="gpt-6.2-sol", effective_effort="medium",
                                     account_binding={"alias": "example"}, parent_stream_id=lead["stream_id"],
                                     spec_id=SPEC, spec_ids=[SPEC], bootstrap_state="ready")
        for index, digest in enumerate((SHA, "b"*40)):
            msg = send_msg("assigned", msg_id=index, routing=intent(owner, candidate=digest))
            with pytest.raises(VerbError) as exc:
                await comms.send(msg)
            assert exc.value.code == "routing_desk_approval_required"
            assert len(pane.pastes) == index
            grant = dict(stream_id=lead["stream_id"], generation=lead["session_generation"], spec_id=SPEC,
                         host=HOST, spawn_key=msg["request_id"], role="qa", provider="codex",
                         model=target["effective_model"], effort="medium", complexity="high",
                         surface="admission", cycle=1, candidate=digest, expires_at=time.time()+120,
                         reason="Review assignment", authority_ref="decision", expected_revision=1,
                         request_id=f"approve-{index}")
            await call(ctl, "approve", **grant)
            result = await comms.send(msg)
            assert result["delivery"] == "landed"
            assert (await comms.send(msg))["receipt_id"] == result["receipt_id"]
            assert len(pane.pastes) == index + 1
            if index == 0:
                actor = dict(token_verified=True, stream_id=target["stream_id"],
                             session_generation=target["session_generation"])
                wire = await cli_handoff(monkeypatch, tmp_path, ctl, actor, "high")
                with pytest.raises(VerbError) as conflict:
                    await model_routing.prepare(ctl, dict(wire, phase="spec"), HOST)
                assert conflict.value.code == "routing_qa_handoff_conflict"
                await call(ctl, "approve", **dict(grant, stream_id=actor["stream_id"],
                           generation=actor["session_generation"], spawn_key="next", request_id="handoff"))
                handoff = await model_routing.prepare(ctl, wire, HOST)
                assert handoff["phase"] == "qa"
                assert handoff["routing"]["candidate"] == digest
                assert handoff["model"] == target["effective_model"]
                await verdict(store, "assigned", 0)
        assert await store.submit(lambda c: c.execute(
            "SELECT count(*) FROM routing_approvals WHERE used_by IS NOT NULL").fetchone()[0]) == 2
    finally:
        store.stop()


async def approve_astra(ctl, auth, spec, key, role, assignment):
    return await call(ctl, "approve", stream_id=auth["stream_id"], generation=auth["session_generation"],
                      spec_id=spec, host=HOST, spawn_key=key, role=role, provider="codex",
                      model="gpt-6.3-astra", effort="high", complexity="routine", assignment=assignment,
                      expires_at=time.time()+120, reason="Verified assignment", authority_ref="decision",
                      expected_revision=1, request_id=f"approve-{key}")


@pytest.mark.asyncio
async def test_dedicated_advisor_rechecks_lane_at_handoff(instance, monkeypatch, tmp_path):
    ctl, pane = instance
    auth, spec = await seat(ctl)
    await enable(ctl, approved())
    fake_account(monkeypatch, ctl)
    lane = "example-complex-lane"
    assignment = {"lane_id": lane}

    def membership(conn, members):
        with conn:
            conn.execute("""INSERT INTO v2_assistant_composite_lanes
                (lane_id,stream_id,phase,created_at,updated_at,work_state,members_json)
                VALUES (?,'fixture:desk','execution','2026-01-01','2026-01-01','active',?)
                ON CONFLICT(lane_id) DO UPDATE SET members_json=excluded.members_json""",
                         (lane, json.dumps(members)))

    await ctl.store.submit(lambda c: membership(c, [spec]))
    await approve_astra(ctl, auth, spec, WIRE["idempotency_key"], "advisor", assignment)
    first = await ctl.spawn(dict(WIRE, spec_id=spec, _auth_context=auth, parent_stream_id=auth["stream_id"],
                                 routing=dict(version=1, work_function="advisor", complexity="routine",
                                              assignment=assignment)), HOST)
    assert first["model_routing"]["effort"] == "high"
    source = first["stream_id"]
    auth = dict(token_verified=True, stream_id=source, session_generation=first["session"]["session_generation"])
    await approve_astra(ctl, auth, spec, "next", "advisor", assignment)
    wire = await cli_handoff(monkeypatch, tmp_path, ctl, auth, "routine")
    await ctl.store.submit(lambda c: membership(c, []))
    with pytest.raises(VerbError) as error:
        await ctl.spawn(wire, HOST)
    assert error.value.code == "routing_assignment_stale"
    assert pane.created == 1
    await ctl.store.submit(lambda c: membership(c, [spec]))
    successor = await ctl.spawn(wire, HOST)
    assert successor["model_routing"]["assignment"] == assignment
    assert successor["model_routing"]["effort"] == "high"
    assert pane.created == 2


@pytest.mark.asyncio
async def test_named_coordinator_grant_cannot_be_redirected(instance, monkeypatch):
    import model_routing
    ctl, pane = instance
    auth, spec = await seat(ctl)
    await enable(ctl, approved())
    key = WIRE["idempotency_key"]
    assignment = {"nexus_name": "dedicated", "unavailable_ref": "reviewed-outage"}
    wire = dict(WIRE, role="nexus", spec_id=spec, _auth_context=auth,
                routing=dict(version=1, complexity="routine", assignment=assignment))
    with pytest.raises(VerbError) as error:
        await model_routing.prepare(ctl, wire, HOST)
    assert error.value.code == "routing_assignment_forbidden"
    await approve_astra(ctl, auth, spec, key, "coordinator", assignment)
    with pytest.raises(VerbError) as error:
        await model_routing.prepare(ctl, wire, HOST)
    assert error.value.code == "routing_assignment_stale"
    wire.pop("session_name")
    with pytest.raises(VerbError) as error:
        await model_routing.prepare(ctl, wire, HOST)
    assert error.value.code == "routing_assignment_stale"
    result = await model_routing.prepare(ctl, dict(wire, session_name="dedicated"), HOST)
    assert result["model"] == "gpt-6.3-astra"
    assert not pane.created
    fake_account(monkeypatch, ctl)
    launched = await ctl.spawn(dict(wire, session_name="dedicated", parent_stream_id=auth["stream_id"]), HOST)
    assert launched["stream_id"] == f"{HOST}:dedicated"


@pytest.mark.asyncio
async def test_schedule_revalidates_assignment_authority_at_fire(instance, monkeypatch):
    from tests.test_window_schedule_contract import FakeComms, future_time
    from window_schedule import WindowSchedule
    import model_routing_rpc as rpc

    ctl, pane = instance
    await enable(ctl, approved())
    auth, spec = await seat(ctl)
    fake_account(monkeypatch, ctl)
    surface = WindowSchedule(ctl.store, ctl.sessions, FakeComms(), ctl, local_host=HOST)
    surface.mark_store_ready()
    current = auth["stream_id"]
    monkeypatch.setattr(rpc, "is_desk", lambda conn, row: row.get("stream_id") == current)
    common = dict(_auth_context=auth, from_stream_id=auth["stream_id"])
    job = await surface.schedule_insert(dict(
        common, type="schedule.insert", request_id=str(uuid4()), spec_id=spec, role="planner",
        objective="Review design", fires_at_utc=future_time(),
        routing=dict(WIRE["routing"], assignment={"purpose": "ux_design"})))
    assert job["schedule"]["model"] == "claude-fable-5-2"
    current = "localhost:replacement"
    result = await surface.schedule_run(dict(common, type="schedule.run", request_id=str(uuid4()),
                                             schedule_id=job["schedule"]["schedule_id"]))
    assert result["type"] == "schedule.run.deferred"
    assert result["error_code"] == "routing_assignment_forbidden"
    assert not pane.created


@pytest.mark.asyncio
async def test_authenticated_impact_preview_uses_verified_review_origin():
    from tests.test_model_routing_qa import SPEC, state, assign, intent
    store, sessions, pane, comms, _, _ = await state()
    try:
        ctl = comms.spawnctl
        await enable(ctl, approved())
        owner = await assign(store, sessions, comms, "builder", provider="codex")
        case = dict(role="qa", spec_id=SPEC, surface="admission", cycle=1,
                    assignment={"impact": "change"}, host=HOST, **intent(owner))
        preview = await call(ctl, "preview", use_requester=True, cases=[case])
        assert preview["results"][0]["proposed"]["model"] == "claude-opus-5-5"
        with pytest.raises(VerbError) as exc:
            await call(ctl, "preview", use_requester=True, cases=[dict(case, cycle=2)])
        assert exc.value.code == "qa_cycle_changed"
        assert not pane.pastes
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_handoff_preserves_elevated_work_and_requires_new_grant(instance, monkeypatch):
    ctl, pane = instance
    auth, spec = await seat(ctl)
    await enable(ctl, approved())
    fake_account(monkeypatch, ctl)

    async def grant(actor, key):
        await call(ctl, "approve", stream_id=actor["stream_id"], generation=actor["session_generation"],
                   spec_id=spec, host=HOST, spawn_key=key, role="worker", provider="codex",
                   model="gpt-6.2-sol", effort="high", complexity="routine", expires_at=time.time()+120,
                   reason="Elevated work", authority_ref="decision", expected_revision=1,
                   request_id=f"approve-{key}")

    await grant(auth, WIRE["idempotency_key"])
    intent = dict(version=1, complexity="routine")
    first = await ctl.spawn(dict(WIRE, spec_id=spec, _auth_context=auth, parent_stream_id=auth["stream_id"],
                                 routing=dict(intent, risk="elevated")), HOST)
    source = first["stream_id"]
    actor = dict(token_verified=True, stream_id=source, session_generation=first["session"]["session_generation"])
    wire = dict(type="spawn", objective="Continue work", ready_marker="READY", handoff=True,
                handoff_from_stream_id=source, from_stream_id=source, caller_stream_id=source,
                session_name="successor", request_id="next", idempotency_key="next", _auth_context=actor,
                routing=intent)
    with pytest.raises(VerbError) as error:
        await ctl.spawn(wire, HOST)
    assert error.value.code == "routing_desk_approval_required"
    await grant(actor, "next")
    with pytest.raises(VerbError) as error:
        await ctl.spawn(dict(wire, routing=dict(intent, risk="normal")), HOST)
    assert error.value.code == "routing_assignment_stale"
    assert pane.created == 1
    route = (await ctl.spawn(wire, HOST))["model_routing"]
    assert (route["risk"], route["complexity"], route["model"]) == ("elevated", "high", "gpt-6.2-sol")


@pytest.mark.asyncio
async def test_review_floor_survives_repeated_cli_handoffs(instance, monkeypatch, tmp_path):
    ctl, pane = instance
    lead, spec = await seat(ctl)
    await enable(ctl, approved())
    fake_account(monkeypatch, ctl)
    producer = await ctl.spawn(dict(WIRE, spec_id=spec, routing=dict(version=1, complexity="routine")), HOST)
    author = dict(stream_id=producer["stream_id"], generation=producer["session"]["session_generation"])
    candidate = "a"*40

    async def grant(actor, key, declared):
        await call(ctl, "approve", stream_id=actor["stream_id"], generation=actor["session_generation"],
                   spec_id=spec, host=HOST, spawn_key=key, role="qa", provider="codex",
                   model="gpt-6.2-sol", effort="medium", complexity=declared,
                   surface="implementation", cycle=1, candidate=candidate, expires_at=time.time()+120,
                   reason="Scoped review", authority_ref="decision", expected_revision=1,
                   request_id=f"approve-{key}")

    await grant(lead, "review", "high")
    review = dict(WIRE, role="qa", phase="qa", spec_id=spec, session_name="reviewer", request_id="review",
                  idempotency_key="review", qa_spec_id=spec, qa_surface="implementation", qa_cycle=1,
                  parent_stream_id=lead["stream_id"], _auth_context=lead,
                  routing=dict(version=1, complexity="high", candidate=candidate, producers=[author]))
    current = await ctl.spawn(review, HOST)
    assert current["model_routing"]["complexity"] == "high"
    async def dry_run(actor, key, revision=1):
        from agent_orch import cli, model_routing_cli
        captured = []

        def local(_config, payload, _timeout):
            captured.append(payload)
            return 0

        monkeypatch.setattr(model_routing_cli, "_call", local)
        args = ["spawn", "--dry-run", "--handoff", "--complexity", "routine",
                "--idempotency-key", key, "--routing-revision", str(revision)]
        assert await asyncio.to_thread(cli.main, args) == 0
        payload, = captured
        reply = await call(ctl, _auth_context=actor, **payload)
        return reply["results"][0]["proposed"]

    for index, key in enumerate(("next", "following", "last")):
        actor = dict(token_verified=True, stream_id=current["stream_id"],
                     session_generation=current["session"]["session_generation"])
        msg = await cli_handoff(monkeypatch, tmp_path, ctl, actor, "routine", key=key)
        assert (await dry_run(actor, key, revision=0))["error_code"] == "routing_revision_conflict"
        assert (await dry_run(actor, key))["error_code"] == "routing_desk_approval_required"
        with pytest.raises(VerbError) as denied:
            await ctl.spawn(msg, HOST)
        assert denied.value.code == "routing_desk_approval_required"
        assert pane.created == 2 + index
        await grant(actor, key, "routine")
        preview = await dry_run(actor, key)
        assert (preview["complexity"], preview["model"]) == ("high", "gpt-6.2-sol")
        assert pane.created == 2 + index
        current = await ctl.spawn(msg, HOST)
        rec = current["model_routing"]
        assert (rec["candidate"], rec["surface"], rec["cycle"]) == (candidate, "implementation", 1)
        assert (rec["declared_complexity"], rec["complexity"]) == ("routine", "high")
        assert (rec["model"], rec["effort"]) == ("gpt-6.2-sol", "medium")

    # A broken link must never make the last routine declaration authoritative.
    from model_routing_qa import REVIEWS

    def unlink(conn):
        with conn:
            return conn.execute(f"UPDATE {REVIEWS} SET decision_id=NULL WHERE reviewer=? AND generation=?",
                                (current["stream_id"], current["session"]["session_generation"])).rowcount

    assert await ctl.store.submit(unlink) == 1
    actor = dict(token_verified=True, stream_id=current["stream_id"],
                 session_generation=current["session"]["session_generation"])
    missing = await cli_handoff(monkeypatch, tmp_path, ctl, actor, "routine", key="missing")
    assert (await dry_run(actor, "missing"))["error_code"] == "qa_commission_stale"
    with pytest.raises(VerbError) as denied:
        await ctl.spawn(missing, HOST)
    assert denied.value.code == "qa_commission_stale"
    assert pane.created == 5
