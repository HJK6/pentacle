"""Exercise the production SQLite writer and launcher. Only tmux is synthetic."""
from copy import deepcopy
import asyncio
import json
import time

import pytest
import pytest_asyncio

from _shared.spawn_profiles import catalog, resolve_spawn
from main import assemble_sessions
import model_routing
from model_routing_policy import ROLES
import model_routing_rpc as rpc
from sessions import VerbError
from spawnctl import SpawnCtl
from store import Store
from tests.test_spawn_idempotency_key_honoring import _TokenTmux, _native_machine, HOST

OP = {"credential_id": "fixture", "operator_principal": "operator:fixture", "operator_authenticated": True}
WIRE = dict(type="spawn", objective="Exercise a governed launch", ready_marker="READY",
            routing=dict(version=1, complexity="medium"), role="worker", session_name="governed",
            request_id="route-a", idempotency_key="route-a", _auth_context=OP)


def draft(effort="medium"):
    row = dict(choices={}, grants={})
    for provider in ("claude", "codex"):
        model = next(k for k, v in catalog()["available_models"][provider].items()
                     if {"medium", "high"}.issubset(v["efforts"]))
        row["choices"][provider] = dict(model=model, effort=effort)
        row["grants"][provider] = {model: dict(status="enabled", efforts=["medium", "high"])}
    return dict(version=1, preferred_provider="claude", providers=["claude", "codex"],
                roles={r: deepcopy(row) for r in ROLES}, elevated_minimum="high", qa_mode="off")


@pytest_asyncio.fixture
async def instance(tmp_path):
    store = Store(str(tmp_path / "fixture.db"))
    store.start()
    import thread_registry
    await store.submit(thread_registry.initialize)
    tmux = _TokenTmux()
    try:
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        yield SpawnCtl(store, sessions, tmux=tmux, machine=_native_machine(tmp_path)), tmux
    finally:
        tmux.live.clear()
        store.stop()


async def call(ctl, action, **kwargs):
    # Observations are written after the answer. Inspect the settled sample.
    if action == "differences" and (task := ctl.store.model_routing.comparisons.worker):
        await asyncio.wait_for(asyncio.shield(task), 3)
    msg = {"_auth_context": OP, "type": "model_routing", "action": action, **kwargs}
    return await ctl.store.submit(lambda conn: rpc.dispatch(conn, msg))


async def publish(ctl, candidate, rev=0, mode="enforce"):
    view = await call(ctl, "preview", policy=candidate, mode=mode,
                      cases=[dict(role="worker", complexity="medium", host=HOST)])
    fields = dict(policy=candidate, mode=mode, reason="Synthetic routing exercise", expected_revision=rev,
                  confirm_policy=view["confirm_policy"], request_id=f"edit-{rev}")
    result = await call(ctl, "publish", **fields)
    assert result == await call(ctl, "publish", **fields)
    assert result["revision"] == rev + 1
    return view


@pytest.mark.asyncio
async def test_spawn_and_exact_replay_across_edits(instance):
    ctl, pane = instance
    assert (await call(ctl, "get"))["mode"] == "off"
    with pytest.raises(VerbError) as err:
        await ctl.spawn(WIRE, HOST)
    assert err.value.code == "routing_inactive"
    assert not pane.created
    view = await publish(ctl, draft())
    first = await ctl.spawn(WIRE, HOST)
    decision = first["model_routing"]
    assert decision["outcome"] == "accepted"
    assert decision["actual"] == dict(provider="claude", model=view["results"][0]["proposed"]["model"],
                                      effort="medium")
    assert decision == (await call(ctl, "decision", decision_id=decision["decision_id"]))["decision"]
    assert decision == (await ctl.spawn_status({"target": "route-a"}, HOST))["outcomes"][0]["model_routing"]
    await publish(ctl, draft("high"), 1)
    second = await ctl.spawn(WIRE, HOST)
    assert second["replayed"] and second["model_routing"] == decision
    with pytest.raises(VerbError) as err:
        await ctl.spawn(dict(WIRE, routing=dict(version=1, complexity="high")), HOST)
    assert err.value.code == "idempotency_key_conflict"
    assert pane.created == 1


@pytest.mark.asyncio
async def test_preview_cas_rollback_and_authority(instance):
    ctl, pane = instance
    preview = await publish(ctl, draft())
    assert "error_code" in preview["results"][0]["current"]
    for auth in ({}, dict(operator_authenticated=True), dict(OP, scoped_principal=True),
                 dict(service_authenticated=True, service_actor="service")):
        with pytest.raises(VerbError):
            await call(ctl, "publish", _auth_context=auth, policy=draft(), mode="enforce",
                       request_id="untrusted", expected_revision=1, reason="Rejected")
    with pytest.raises(VerbError) as err:
        await call(ctl, "publish", policy=draft("high"), mode="enforce", request_id="different",
                   expected_revision=1, reason="Unconfirmed", confirm_policy=preview["confirm_policy"])
    assert err.value.code == "routing_confirmation_required"
    await publish(ctl, draft("high"), 1)
    target = await call(ctl, "preview", target_revision=1)
    args = dict(target_revision=1, expected_revision=2, request_id="back", reason="Restore earlier settings",
                confirm_policy=target["confirm_policy"])
    out = await call(ctl, "rollback", **args)
    assert out["revision"] == 3 and (await call(ctl, "get"))["policy"] == draft()
    assert (await call(ctl, "history"))["history"][0]["restored_from"] == 1
    with pytest.raises(VerbError) as err:
        await call(ctl, "rollback", **dict(args, request_id="stale"))
    assert err.value.code == "routing_revision_conflict"
    assert not pane.created


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation,code", [
    (dict(routing=dict(version=1, complexity="medium", caller_provider="codex")), "routing_intent_invalid"),
    (dict(provider="codex"), "routing_tuple_conflict"),
    (dict(command="stub"), "routing_command_forbidden"),
    (dict(role="front_desk"), "routing_role_unknown"),
    (dict(routing=dict(version=1, complexity="medium", expected_revision=0)), "routing_revision_conflict"),
    (dict(idempotency_key="schedule:fake"), "model_routing_schedule_proof"),
])
async def test_invalid_request_refuses_without_effect(instance, mutation, code):
    ctl, pane = instance
    await publish(ctl, draft())
    with pytest.raises(VerbError) as err:
        await ctl.spawn({**WIRE, **mutation}, HOST)
    assert err.value.code == code
    saved = await call(ctl, "decision", decision_id=err.value.extra["decision_id"])
    assert saved["decision"]["error_code"] == code
    assert "objective" not in json.dumps(saved) and "credential" not in json.dumps(saved)
    assert pane.created == 0 and not pane.stages


@pytest.mark.asyncio
async def test_policy_change_at_process_fence(instance, monkeypatch):
    ctl, pane = instance
    await publish(ctl, draft())
    original = model_routing.effect

    async def change_before_process(*args, **kwargs):
        await publish(ctl, draft("high"), 1)
        return await original(*args, **kwargs)

    monkeypatch.setattr(model_routing, "effect", change_before_process)
    with pytest.raises(VerbError) as err:
        await ctl.spawn(WIRE, HOST)
    assert err.value.code == "routing_revision_conflict"
    assert not pane.created


async def seat(ctl):
    from tests.test_spec_binding_provenance import Catalog, CANONICAL_SPEC_ID
    from pathlib import Path
    from tests.test_spec_binding_provenance import _write_spec
    ctl.specs = Catalog()
    ctl.specs.memory_root = Path(ctl.machine.cwd) / "work-fixture"
    _write_spec(ctl.specs.memory_root / "work" / "in_progress" / CANONICAL_SPEC_ID.removeprefix("spec_"),
                CANONICAL_SPEC_ID)
    ctl.store.set_spec_identity_resolver(ctl.specs.canonical_spec_identity)
    row = await ctl.sessions.open(HOST, "lead", role="lead", provider="codex", spec_id=CANONICAL_SPEC_ID,
                                  spec_ids=[CANONICAL_SPEC_ID], bootstrap_state="ready",
                                  spec_binding_provenance=[dict(spec_id=CANONICAL_SPEC_ID,
                                      provenance="spawn_explicit", granting_principal="operator:fixture",
                                      granted_at="2026-12-01T00:00:00Z")])
    return dict(token_verified=True, stream_id=f"{HOST}:lead", session_generation=row["session_generation"]), CANONICAL_SPEC_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["base", "spec", "phase"])
async def test_exact_grant_bound_to_a_single_request(instance, scope):
    ctl, pane = instance
    candidate = draft()
    role = candidate["roles"]["worker"]
    pair = role["choices"]["claude"]
    auth, spec = await seat(ctl)
    fields = {"phase": "spec"} if scope == "phase" else {}
    grants = role["grants"]
    if scope != "base":
        grants = deepcopy(grants)
        candidate["restrictions"] = [dict(role="worker", spec_id=spec, grants=grants, **fields)]
    grants["claude"][pair["model"]]["status"] = "desk_required"
    await publish(ctl, candidate)
    msg = dict(WIRE, _auth_context=auth, spec_id=spec, parent_stream_id=auth["stream_id"], **fields)
    with pytest.raises(VerbError) as err:
        await ctl.spawn(msg, HOST)
    assert err.value.code == "routing_desk_approval_required"
    assert not pane.created
    grant = dict(stream_id=auth["stream_id"], generation=auth["session_generation"], spec_id=spec,
                 host=HOST, spawn_key=msg["idempotency_key"], role="worker", provider="claude", **pair,
                 expires_at=time.time()+120, reason="Allow fixture", authority_ref="decision-a",
                 expected_revision=1, request_id="approve-a")
    with pytest.raises(VerbError) as err:
        await call(ctl, "approve", **grant, _auth_context=auth)
    assert err.value.code == "routing_forbidden"
    if scope != "base":
        with pytest.raises(VerbError) as denied:
            await call(ctl, "approve", **dict(grant, spec_id="spec_other__work", **fields))
        assert denied.value.code == "routing_approval_denied"
    if scope == "phase":
        with pytest.raises(VerbError) as denied:
            await call(ctl, "approve", **grant)
        assert denied.value.code == "routing_approval_denied"
        grant.update(fields)
    result = await call(ctl, "approve", **grant)
    with pytest.raises(VerbError) as err:
        await ctl.spawn(dict(msg, idempotency_key="other"), HOST)
    assert err.value.code == "routing_desk_approval_required"
    first = await ctl.spawn(msg, HOST)
    assert first["model_routing"]["approval_id"] == result["approval_id"]
    assert (await ctl.spawn(msg, HOST))["replayed"]
    assert pane.created == 1
    with pytest.raises(VerbError) as err:
        await call(ctl, "approve", **dict(grant, request_id="different"))
    assert err.value.code == "routing_approval_exists"


@pytest.mark.asyncio
async def test_real_rpc_seat_cannot_forge_operator(instance):
    import hashlib
    from main import assemble_server
    from tests.test_agent_requested_compact import LocalPeer
    from store import STREAM_TOKEN_HASH_VERSION

    ctl, pane = instance
    await publish(ctl, draft())
    auth, spec = await seat(ctl)
    credential = "synthetic-routing-seat"
    await ctl.store.grant_stream_token(HOST, "lead", hashlib.sha256(credential.encode()).hexdigest(),
                                       STREAM_TOKEN_HASH_VERSION)
    server = assemble_server(store=ctl.store, sessions=ctl.sessions, spawnctl=ctl)
    peer = LocalPeer()

    async def wire(**fields):
        [result] = await server._dispatch(json.dumps(dict(
            type="model_routing", request_id="forgery", from_stream_id=auth["stream_id"],
            stream_token=credential, _auth_context=OP, **fields)), websocket=peer)
        return result

    assert (await wire(action="get"))["can_write"] is False
    denied = await wire(action="publish", policy=draft(), mode="off", expected_revision=1, reason="Unauthorized")
    assert denied["error_code"] == "routing_forbidden"
    assert not pane.created


@pytest.mark.asyncio
async def test_override_needs_authenticated_authority_and_audits_actor(instance):
    ctl, pane = instance
    await publish(ctl, draft())
    auth, spec = await seat(ctl)
    intent = dict(WIRE["routing"], override=dict(effort="high", reason="Fixture", authority_ref="case-1"))
    with pytest.raises(VerbError) as err:
        await ctl.spawn(dict(WIRE, routing=intent, _auth_context=auth), HOST)
    assert err.value.code == "routing_override_unauthorized"
    assert not pane.created
    result = await ctl.spawn(dict(WIRE, routing=intent), HOST)
    decision = result["model_routing"]
    assert decision["actual"]["effort"] == "high" and decision["override"]
    assert decision["exception"]["authority_ref"] == "case-1"


@pytest.mark.asyncio
async def test_policy_persists_across_restart(tmp_path):
    from types import SimpleNamespace
    path = str(tmp_path / "restart.db")
    ctl = SimpleNamespace(store=Store(path))
    ctl.store.start()
    try:
        await publish(ctl, draft())
    finally:
        ctl.store.stop()
    ctl.store = Store(path)
    ctl.store.start()
    try:
        assert (await call(ctl, "get"))["policy"] == draft()
        assert len((await call(ctl, "history"))["history"]) == 1
    finally:
        ctl.store.stop()


@pytest.mark.asyncio
async def test_real_qa_send_rechecks_the_actual_producer_set():
    from tests.test_model_routing_qa import state, assign, intent, reviewer_tuple, send_msg
    store, sessions, pane, comms, _, _ = await state()
    try:
        ctl = comms.spawnctl
        settings = dict(draft(), qa_mode="require", preferred_provider="codex")
        await publish(ctl, settings)
        owner = await assign(store, sessions, comms, "builder", provider="codex")
        extra = await assign(store, sessions, comms, "omitted", provider="codex")
        pair = settings["roles"]["qa"]["choices"]["claude"]
        await reviewer_tuple(store, "qa1", **pair)
        result = await comms.send(send_msg("qa1", routing=intent(owner)))
        decision = await call(ctl, "decision", decision_id=result["model_routing"]["decision_id"])
        assert decision["decision"]["provider"] == "claude"
        assert decision["decision"]["outcome"] == "accepted"
        assert decision["decision"]["actual"] == dict(provider="claude", **pair)
        assert decision["decision"]["receipt_id"] == result["receipt_id"]
        assert decision["decision"]["delivery"] == "landed"
        assert {p["stream_id"] for p in decision["decision"]["producers"]} == {
            owner["stream_id"], extra["stream_id"]}
        assert len(pane.pastes) == 1
        await assign(store, sessions, comms, "second-provider", provider="claude")
        # Deliberately differ from the preferred effort and change it again
        # before lookup. The refusal must describe the reviewer at admission.
        await reviewer_tuple(store, "qa2", model=pair["model"], effort="high")
        target = await store.fetch_session(HOST, "qa2")
        with pytest.raises(VerbError) as err:
            await comms.send(send_msg("qa2", routing=intent(owner, candidate="d"*40)))
        assert err.value.code == "routing_qa_separation_required"
        await reviewer_tuple(store, "qa2", **pair)
        key = err.value.extra["decision_id"]
        refusal = (await call(ctl, "decision", decision_id=key))["decision"]
        assert refusal["decision_id"] == key != result["model_routing"]["decision_id"]
        assert refusal["outcome"] == "refused" and refusal["error_code"] == err.value.code
        assert refusal["stream_id"] == target["stream_id"] and refusal["revision"] == 1
        assert refusal["generation"] == target["session_generation"]
        assert refusal["actual"] == dict(provider=target["provider"], model=target["effective_model"],
                                         effort=target["effective_effort"])
        assert "receipt_id" not in refusal and "delivery" not in refusal
        assert await call(ctl, "decision", decision_id=result["model_routing"]["decision_id"]) == decision
        assert len(pane.pastes) == 1
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_real_schedule_resolves_again_at_fire(instance, monkeypatch):
    import uuid
    from tests.test_window_schedule_contract import FakeComms, future_time
    from window_schedule import WindowSchedule

    ctl, pane = instance
    await publish(ctl, draft())
    auth, spec = await seat(ctl)
    surface = WindowSchedule(ctl.store, ctl.sessions, FakeComms(), ctl, local_host=HOST)
    surface.mark_store_ready()
    # Simulate the provider's boot screen at the actual tmux boundary.
    async def capture(name):
        return "Claude Code\n❯ \n⏵⏵ bypass permissions"
    monkeypatch.setattr(pane, "capture", capture)

    def request(verb, **fields):
        return dict(type=verb, request_id=str(uuid.uuid4()), _auth_context=auth,
                    from_stream_id=auth["stream_id"], **fields)

    result = await surface.schedule_insert(request(
        "schedule.insert", spec_id=spec, role="worker", objective="Run a scheduled fixture",
        fires_at_utc=future_time(), routing=WIRE["routing"]))
    assert result["schedule"]["effort"] == "medium"
    stale = await surface.schedule_insert(request(
        "schedule.insert", spec_id=spec, role="worker", objective="Exercise revision guard",
        fires_at_utc=future_time(-1), routing=dict(WIRE["routing"], expected_revision=1)))
    await publish(ctl, draft("high"), 1)
    dispatch = request("schedule.run", schedule_id=result["schedule"]["schedule_id"])
    fired = await asyncio.wait_for(surface.schedule_run(dispatch), 6)
    assert fired["spawn"].get("type") == "spawn.ok", fired["spawn"]
    assert fired["spawn"]["model_routing"]["effort"] == "high"
    assert await surface.schedule_run(dispatch) == fired
    from window_schedule import due_schedules
    sid = stale["schedule"]["schedule_id"]
    dispatch = request("schedule.run", schedule_id=sid)
    paused = await surface.schedule_run(dispatch)
    assert paused["type"] == "schedule.run.deferred" and paused["error_code"] == "routing_revision_conflict"
    stored = await surface._schedule_target(sid)
    assert stored["state"] == "pending" and stored["routing_pause_code"] == paused["error_code"]
    assert await ctl.store.read_feature(lambda conn: due_schedules(conn, future_time())) == ([], [])
    assert await surface.schedule_run(dispatch) == paused
    assert pane.created == 1


@pytest.mark.asyncio
async def test_internal_advisor_has_explicit_service_class_and_verified_requester(monkeypatch):
    from types import SimpleNamespace
    from test_advisor_sessions import session_rig, ROOT

    async with session_rig(monkeypatch) as h:
        settings = draft()
        settings["roles"]["advisor"]["service_complexity"] = "high"
        ctl = SimpleNamespace(store=h.store, sessions=h.server.sessions)
        await publish(ctl, settings)
        decisions = []

        async def inspect(msg, host):
            assert not set(msg).intersection({"provider", "model", "effort", "account"})
            selected = await model_routing.prepare(ctl, msg, host)
            decisions.append(selected["_model_routing"])

        h.server.spawnctl.spawn = inspect
        await h.request("advisor-request")
        await h.tick()
        [decision] = decisions
        assert decision["role"] == "advisor" and decision["complexity"] == "high"
        assert decision["caller_stream_id"] == ROOT


@pytest.mark.asyncio
async def test_ordinary_handoff_uses_new_policy_and_forgets_launch_exception(instance):
    ctl, pane = instance
    await publish(ctl, draft())
    override = dict(effort="high", reason="First turn only", authority_ref="fixture-one")
    first = await ctl.spawn(dict(WIRE, routing=dict(WIRE["routing"], override=override)), HOST)
    session = first["session"]
    usage = (await ctl.store.fetch_session(HOST, "governed"))["usage"]
    assert usage["model_routing_decision_id"] == first["model_routing"]["decision_id"]
    assert usage["model_routing_revision"] == 1
    await publish(ctl, dict(draft(), preferred_provider="codex"), 1)
    auth = dict(token_verified=True, stream_id=first["stream_id"], session_generation=session["session_generation"])
    msg = dict(handoff=True, handoff_from_stream_id=first["stream_id"], _auth_context=auth)
    selected = await model_routing.prepare(ctl, msg, HOST)
    assert selected["provider"] == "codex" and selected["effort"] == "medium"
    assert "account" not in selected and "override" not in selected["routing"]
    assert pane.created == 1


@pytest.mark.asyncio
async def test_work_function_is_a_verified_commission_not_a_lifecycle_role(instance):
    ctl, pane = instance
    await publish(ctl, draft())
    auth, spec = await seat(ctl)
    intent = dict(WIRE["routing"], work_function="solver")
    job = dict(WIRE, routing=intent, _auth_context=auth, spec_id=spec, parent_stream_id=auth["stream_id"])
    reply = await ctl.spawn(job, HOST)
    assert reply["session"]["role"] == "worker" and reply["model_routing"]["role"] == "solver"
    worker = dict(token_verified=True, stream_id=reply["stream_id"],
                  session_generation=reply["session"]["session_generation"])
    with pytest.raises(VerbError) as err:
        await model_routing.prepare(ctl, dict(job, _auth_context=worker), HOST)
    assert err.value.code == "routing_function_forbidden"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tuple", "revocation", "catalog"])
async def test_changed_launch_evidence_refuses_before_process(instance, monkeypatch, change):
    from types import SimpleNamespace
    ctl, pane = instance
    await publish(ctl, draft())
    original = ctl._resolve_launch

    async def intervene(*args):
        result = await original(*args)
        if change == "tuple":
            result[1]["actual_launch_tuple"]["effort"] = "high"
        if change == "catalog":
            stale = catalog()
            stale["available_models"]["claude"] = {}
            monkeypatch.setattr(model_routing, "catalog", lambda: stale)
        if change == "revocation":
            ctl.routing_operator_registry = lambda: SimpleNamespace(load=lambda: SimpleNamespace(credentials={}))
        return result

    monkeypatch.setattr(ctl, "_resolve_launch", intervene)
    with pytest.raises(VerbError) as err:
        await ctl.spawn(WIRE, HOST)
    assert err.value.code == {"tuple": "routing_identity_mismatch", "revocation": "routing_operator_stale",
                              "catalog": "routing_model_unavailable"}[change]
    actual = await call(ctl, "decision", decision_id=err.value.extra["decision_id"])
    assert actual["decision"]["outcome"] == "refused"
    assert actual["decision"]["error_code"] == err.value.code
    assert not pane.created


@pytest.mark.asyncio
async def test_compare_records_difference_without_changing_legacy_tuple(instance):
    ctl, pane = instance
    await publish(ctl, draft("high"), mode="compare")
    legacy = {k: v for k, v in WIRE.items() if k not in ("routing", "role")}
    pair = draft()["roles"]["worker"]["choices"]["claude"]
    response = await ctl.spawn(dict(legacy, provider="claude", **pair), HOST)
    receipt = response["model_routing"]
    assert receipt["outcome"] == "comparison" and receipt["effort"] == "high"
    assert receipt["actual"]["effort"] == "medium" and pane.created == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [True, False])
async def test_manual_retry_retains_receipt_but_new_request_must_match_policy(instance, v2):
    ctl, pane = instance
    await publish(ctl, draft())
    pair = draft()["roles"]["worker"]["choices"]["claude"]
    wire = {k: v for k, v in WIRE.items() if k not in ("role", "routing")}
    wire.update(provider="claude", **pair)
    wire["_auth_context"] = dict(OP, connection_client="pentacle-mobile")
    if v2:
        wire.update(resolve_spawn(provider="claude", **pair, spawn_profile="desktop_manual", host=HOST))
        assert wire["resolution_source"] == "explicit_override"
    await ctl.spawn(wire, HOST)
    if ctl._background_spawns:
        await asyncio.gather(*ctl._background_spawns)
    original = (await ctl.spawn_status({"target": "route-a"}, HOST))["outcomes"][0]["model_routing"]
    assert original["revision"] == 1 and original["outcome"] == "accepted"
    await publish(ctl, draft("high"), 1)
    with pytest.raises(VerbError) as err:
        await ctl.spawn(dict(wire, session_name="other", request_id="fresh", idempotency_key="fresh"), HOST)
    assert err.value.code == "routing_tuple_conflict"
    retry = await ctl.spawn(dict(wire, request_id="again"), HOST)
    assert retry["replayed"] and retry["model_routing"] == original
    for changed in ({"effort": "high"}, {"objective": "Different work"},
                    {"_auth_context": dict(wire["_auth_context"], credential_id="other",
                                           operator_principal="operator:other")}):
        with pytest.raises(VerbError) as err:
            await ctl.spawn(dict(wire, **changed), HOST)
        assert err.value.code == "idempotency_key_conflict"
    assert pane.created == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("function", ["solver", "advisor"])
async def test_self_handoff_rechecks_verified_work_function(instance, function):
    ctl, pane = instance
    settings = draft()
    settings["roles"][function]["choices"]["claude"]["effort"] = "high"
    await publish(ctl, settings)
    auth, spec = await seat(ctl)
    first = await ctl.spawn(dict(WIRE, _auth_context=auth, spec_id=spec, parent_stream_id=auth["stream_id"],
                                 routing=dict(WIRE["routing"], work_function=function)), HOST)
    source, generation = first["stream_id"], first["session"]["session_generation"]
    wire = dict(type="spawn", objective="Continue assigned work", ready_marker="READY", handoff=True,
                handoff_from_stream_id=source, from_stream_id=source, caller_stream_id=source,
                session_name="successor", request_id="next", idempotency_key="next",
                _auth_context=dict(token_verified=True, stream_id=source, session_generation=generation))
    await publish(ctl, dict(settings, restrictions=[dict(role=function, spec_id=spec, providers=[])]), 1)
    for routing in ({}, {"routing": dict(version=1, complexity="routine")}):
        with pytest.raises(VerbError) as denied:
            await ctl.spawn(dict(wire, **routing), HOST)
        assert denied.value.code == "routing_model_forbidden"
    assert pane.created == 1
    assert (await ctl.store.fetch_session(HOST, "governed"))["status"] == "open"
    await publish(ctl, settings, 2)
    result = await ctl.spawn(wire, HOST)
    assert result["handoff"]["state"] == "complete"
    assert result["model_routing"]["role"] == function
    assert result["model_routing"]["spec_id"] == spec
    assert result["model_routing"]["actual"]["effort"] == "high"
    assert pane.created == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "compare"])
async def test_explicit_qa_send_requires_enforcement_but_exact_retry_survives(mode):
    from tests.test_model_routing_qa import state, assign, intent, reviewer_tuple, send_msg
    store, sessions, pane, comms, _, _ = await state()
    try:
        ctl = comms.spawnctl
        settings = dict(draft(), qa_mode="require", preferred_provider="codex")
        await publish(ctl, settings)
        owner = await assign(store, sessions, comms, "builder", provider="codex")
        await reviewer_tuple(store, "qa1", **settings["roles"]["qa"]["choices"]["claude"])
        msg = send_msg("qa1", 7, routing=dict(intent(owner), expected_revision=1))
        accepted = await comms.send(msg)
        await publish(ctl, settings, 1, mode=mode)
        replay = await comms.send(dict(msg, request_id="same-commission"))
        assert replay["coalesced"] and replay["model_routing"] == accepted["model_routing"]
        with pytest.raises(VerbError) as denied:
            await comms.send(send_msg("qa1", 8, routing=dict(intent(owner), expected_revision=99)))
        assert denied.value.code == "routing_inactive"
        audit = await call(ctl, "decision", decision_id=denied.value.extra["decision_id"])
        assert audit["decision"]["outcome"] == "refused"
        assert len(pane.pastes) == 1
        assert await store.submit(lambda c: c.execute("SELECT COUNT(*) FROM v2_qa_commissions").fetchone()[0]) == 1
        legacy = await comms.send(send_msg("qa2", 9))
        assert legacy["delivery"] == "landed" and "model_routing" not in legacy
        if mode == "compare":
            [entry] = (await call(ctl, "differences"))["differences"]
            assert entry["msg_id"] == 9 and entry["proposed"]["error_code"] == "qa_candidate_required"
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_preview_uses_verified_requester_and_keeps_simulation_separate(instance):
    ctl, pane = instance
    settings = draft()
    worker = settings["roles"]["worker"]
    worker["exceptions"] = [dict(dimension="requester_provider", match="codex",
                                 choices=dict(claude=dict(worker["choices"]["claude"], effort="high")))]
    await publish(ctl, settings)
    auth, spec = await seat(ctl)
    case = dict(role="worker", host=HOST, complexity="medium", spec_id=spec, caller_provider="claude")
    preview = await call(ctl, "preview", cases=[case], use_requester=True, _auth_context=auth)
    matrix = await call(ctl, "preview", cases=[case], _auth_context=auth)
    assert matrix["results"][0]["proposed"]["effort"] == "medium"
    assert pane.created == 0
    result = await ctl.spawn(dict(WIRE, _auth_context=auth, spec_id=spec, parent_stream_id=auth["stream_id"]), HOST)
    assert preview["results"][0]["proposed"]["effort"] == result["model_routing"]["actual"]["effort"] == "high"
    assert pane.created == 1


@pytest.mark.asyncio
async def test_review_decision_links_refusal_after_admission(monkeypatch):
    from tests.test_model_routing_qa import state, assign, intent, reviewer_tuple, send_msg
    store, sessions, pane, comms, _, _ = await state()
    try:
        ctl = comms.spawnctl
        settings = dict(draft(), qa_mode="require")
        await publish(ctl, settings)
        owner = await assign(store, sessions, comms, "builder", provider="codex")
        await reviewer_tuple(store, "qa1", **settings["roles"]["qa"]["choices"]["claude"])
        capture = pane.capture
        changed = False

        async def mutate(name):
            nonlocal changed
            if not changed:
                changed = True
                await assign(store, sessions, comms, "extra", provider="claude")
            return await capture(name)

        monkeypatch.setattr(pane, "capture", mutate)
        result = await comms.send(send_msg("qa1", routing=intent(owner)))
        assert result["delivery"] == "not_landed" and not pane.pastes
        audit = (await call(ctl, "decision", decision_id=result["model_routing"]["decision_id"]))["decision"]
        assert audit["outcome"] == "refused" and audit["error_code"] == "qa_producers_changed"
        assert audit["receipt_id"] == result["receipt_id"]
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_guarded_spawn_binds_intent_even_when_both_classes_resolve_identically(instance, tmp_path):
    import question_guard_support as guard
    from notify import Notify

    ctl, pane = instance
    await publish(ctl, draft())
    auth, spec = await seat(ctl)
    notify = Notify(str(tmp_path / "questions.db"), notice_store=ctl.store)
    await notify.start()
    try:
        guard.wire_guard(ctl.store, notify, ctl)
        question = await guard.seed_question(notify, producer=auth["stream_id"],
                                             generation=auth["session_generation"])
        job = dict(WIRE, _auth_context=auth, parent_stream_id=auth["stream_id"], spec_id=spec,
                   question_id=question["question_id"], question_permit_value="approve")
        with pytest.raises(VerbError) as waiting:
            await ctl.spawn(job, HOST)
        assert waiting.value.code == "question_pending"
        await guard.card_answer(notify, question, "approve")
        with pytest.raises(VerbError) as changed:
            await ctl.spawn(dict(job, routing=dict(job["routing"], complexity="high")), HOST)
        assert changed.value.code == "question_guard_conflict" and pane.created == 0
        assert (await ctl.spawn(job, HOST))["type"] == "spawn.ok"
        assert (await ctl.spawn(job, HOST))["replayed"] and pane.created == 1
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_settings_reads_use_feature_snapshot_and_edits_use_writer(instance, monkeypatch):
    from types import SimpleNamespace
    from main import assemble_server

    ctl, pane = instance
    server = assemble_server(store=ctl.store, sessions=ctl.sessions, spawnctl=ctl)
    registry = SimpleNamespace(credentials={"fixture": {"active": True}})
    server.operator_credential_registry = SimpleNamespace(load=lambda: registry)

    async def request(action, **fields):
        return await server._on_model_routing(dict(type="model_routing", action=action, _auth_context=OP, **fields))

    async def unexpected_writer(*args, **kwargs):
        pytest.fail("Settings read queued behind a writer")

    fields = dict(policy=draft(), mode="enforce")
    preview = await request("preview", **fields)
    with pytest.raises(VerbError) as denied:
        await request("publish", **fields, expected_revision=0, request_id="unconfirmed",
                      reason="Test rejected write", confirm_policy="unconfirmed")
    assert denied.value.code == "routing_confirmation_required"
    published = await request("publish", **fields, expected_revision=0, request_id="confirmed",
                              reason="Test writer", confirm_policy=preview["confirm_policy"])
    assert published["revision"] == 1
    launched = await ctl.spawn(WIRE, HOST)
    decision = launched["model_routing"]
    with monkeypatch.context() as patch:
        patch.setattr(ctl.store, "submit", unexpected_writer)
        assert (await request("get"))["revision"] == 1
        assert (await request("preview", **fields))["revision"] == 1
        assert (await request("history"))["history"][0]["revision"] == 1
        assert (await request("decision", decision_id=decision["decision_id"]))["decision"] == decision
    assert pane.created == 1
