"""Exercise the production SQLite writer and launcher. Only tmux is synthetic."""
from copy import deepcopy
import asyncio
import json
import time

import pytest

from _shared.spawn_profiles import catalog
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


@pytest.fixture
def instance(tmp_path):
    store = Store(str(tmp_path / "fixture.db"))
    store.start()
    tmux = _TokenTmux()
    try:
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        yield SpawnCtl(store, sessions, tmux=tmux, machine=_native_machine(tmp_path)), tmux
    finally:
        tmux.live.clear()
        store.stop()


async def call(ctl, action, **kwargs):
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
                                  spec_ids=[CANONICAL_SPEC_ID], bootstrap_state="ready")
    return dict(token_verified=True, stream_id=f"{HOST}:lead", session_generation=row["session_generation"]), CANONICAL_SPEC_ID


@pytest.mark.asyncio
async def test_exact_grant_bound_to_a_single_request(instance):
    ctl, pane = instance
    candidate = draft()
    role = candidate["roles"]["worker"]
    pair = role["choices"]["claude"]
    role["grants"]["claude"][pair["model"]]["status"] = "desk_required"
    await publish(ctl, candidate)
    auth, spec = await seat(ctl)
    msg = dict(WIRE, _auth_context=auth, spec_id=spec, parent_stream_id=auth["stream_id"])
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
