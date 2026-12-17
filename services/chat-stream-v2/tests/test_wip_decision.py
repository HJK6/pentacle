"""A live desk decision belongs to one winning claim, never to a saved request."""
import asyncio
import json

import pytest

import spawnctl
from sessions import VerbError
from test_assistant_lane_rulings import admission_rig, approve_admission
from test_work_lane_assignment import HOST, agent, env

pytestmark = pytest.mark.asyncio
REASON = "Restore the reporting lane"
KEY = "reporting-lead"
CAP = "wip_cap_exceeded"


async def rig(env):
    server, ctl, panes, desk, advisor, _, spec = await admission_rig(env)
    (env.root / "work/wip_policy.json").write_text(json.dumps({
        "cap": 1, "snapshot_at": "2026-01-03", "schema_version": 1, "grandfather": {},
    }))
    msg = agent(desk, spec=spec, role="lead", key=KEY, type="spawn", request_id="first-rpc")
    msg.pop("session_name")
    return server, ctl, panes, desk, advisor, msg


async def audits(env):
    return [r for r in await env.store.lifecycle_authority_audit_rows() if r["action"] == "fd_override"]


async def blocked(server, advisor, msg):
    pending = await server._on_spawn(msg.copy())
    assert pending["type"] == "spawn.pending_ruling"
    assert (await approve_admission(server, pending, advisor))["state"] == "release_blocked"
    rid = pending["ruling_request_id"]
    row = await server.lane_rulings._fetch(rid)
    assert json.loads(row["outcome_json"])["error_code"] == CAP
    return rid


async def test_applied_only_on_live_decision_at_original_approved_claim(env):
    server, _, panes, desk, advisor, msg = await rig(env)
    try:
        rid = await blocked(server, advisor, msg)
        assert not await audits(env) and panes.created == 0
        assert not await env.store.spawn_record_for_key(HOST, KEY)
        retry = dict(msg, request_id="decision-rpc", wip_override=REASON)
        replies = await asyncio.gather(*(server._on_spawn(retry.copy()) for _ in range(2)))
        assert all(r["type"] == "spawn.ok" and r["ruling_request_id"] == rid for r in replies), [(r["type"],r.get("state")) for r in replies]
        replay = await server._on_spawn(dict(msg, request_id="again"))
        assert replay["stream_id"] == replies[0]["stream_id"] == replies[1]["stream_id"]
        assert panes.created == 1
        row, = await audits(env)
        assert (row["actor_kind"], row["actor_identity"], row["actor_generation"]) == ("seat", *desk)
        assert (row["reason"], row["request_id"], row["result"]) == (REASON, "decision-rpc", "applied")
        assert (row["target_stream_id"], row["refusal_code"]) == (replay["stream_id"], CAP)
        assert json.loads(row["caller_claims"]) == {"spec_id": msg["spec_id"], "admission": KEY}
        assert REASON not in (await server.lane_rulings._fetch(rid))["intent_json"]
    finally:
        await server.lane_rulings.stop()


@pytest.mark.parametrize("reason", [True, 0, None, {}, [], "", "   ", "x" * 1025])
async def test_malformed_never_creates_ruling(env, reason):
    server, _, panes, _, _, msg = await rig(env)
    try:
        with pytest.raises(VerbError) as exc:
            await server._on_spawn(dict(msg, wip_override=reason))
        assert exc.value.code == "wip_override_invalid"
        assert not await audits(env) and panes.created == 0
    finally:
        await server.lane_rulings.stop()


async def test_old_field_is_not_authority(env):
    server, _, panes, _, advisor, msg = await rig(env)
    try:
        msg["fd_override"] = REASON
        rid = await blocked(server, advisor, msg)
        assert (await server._on_spawn(msg))["type"] == "spawn.ruling_refused"
        assert (await server.lane_rulings._fetch(rid))["state"] == "release_blocked"
        assert panes.created == 0 and not await audits(env)
    finally:
        await server.lane_rulings.stop()


@pytest.mark.parametrize("during", [False, True])
async def test_corrupt_rearm_refused_without_dispatch(env, during):
    server, ctl, panes, _, advisor, msg = await rig(env)
    try:
        rid = await blocked(server, advisor, msg)
        original = env.store.submit
        calls = []
        async def observe(*args, **kwargs):
            calls.append(args)
            raise AssertionError("corrupt request reached spawn")
        env.monkeypatch.setattr(ctl, "spawn", observe)
        def change(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_lane_rulings SET intent_json=json_set(intent_json,"
                             "'$.fd_override','late') WHERE ruling_request_id=?", (rid,))
        if during:
            async def submit(fn, *args, **kwargs):
                if getattr(fn, "__name__", "") == "rearm":
                    await original(change)
                return await original(fn, *args, **kwargs)
            env.monkeypatch.setattr(env.store, "submit", submit)
        else:
            await original(change)
        result = await server._on_spawn(msg.copy())
        assert result["type"] == "spawn.ruling_refused"
        assert result.get("error_code") == "assistant_ruling_intent_corrupt"
        assert (await server.lane_rulings._fetch(rid))["state"] == "release_blocked"
        assert not calls and not await audits(env) and not panes.created
        assert not await env.store.spawn_record_for_key(HOST, KEY)
    finally:
        await server.lane_rulings.stop()


async def test_direct_racing_claims_implicit_names_and_absent_rpc(env):
    server, _, panes, desk, _, msg = await rig(env)
    rulings, server.lane_rulings = server.lane_rulings, None
    try:
        msg.pop("request_id")
        msg["_auth_context"].update(operator_authenticated=True, operator_principal="operator:fixture")
        with pytest.raises(VerbError) as error:
            await server._on_spawn(msg.copy())
        assert error.value.code == CAP
        assert not await env.store.spawn_record_for_key(HOST, KEY)
        results = await asyncio.gather(*(server._on_spawn(dict(msg, wip_override=REASON)) for _ in range(2)))
        await asyncio.gather(*list(server.spawnctl._background_spawns))
        row, = await audits(env)
        assert (row["actor_kind"], row["actor_identity"], row["actor_generation"]) == ("seat", *desk)
        assert row["request_id"] is None and panes.created == 1
        assert {r["stream_id"] for r in results} == {row["target_stream_id"]}
        assert (await server._on_spawn(msg))["stream_id"] == row["target_stream_id"]
        assert len(await audits(env)) == panes.created == 1
    finally:
        await rulings.stop()


@pytest.mark.parametrize("fault", ["policy", "audit"])
async def test_claim_rolls_back_when_binding_disappears_or_audit_fails(env, fault):
    import store_lifecycle_authority as authority
    server, _, panes, _, advisor, msg = await rig(env)
    try:
        rid = await blocked(server, advisor, msg)
        original = env.store.atomic_claim_or_replay
        async def lose_authority(*args, **kwargs):
            env.store.lifecycle_front_desk = None
            return await original(*args, **kwargs)
        if fault == "policy":
            env.monkeypatch.setattr(env.store, "atomic_claim_or_replay", lose_authority)
        else:
            append = authority.audit
            def fail(conn, **fields):
                append(conn, **fields)
                if fields["action"] == "fd_override":
                    raise RuntimeError("simulated audit failure")
            env.monkeypatch.setattr(authority, "audit", fail)
        refused = await server._on_spawn(dict(msg, wip_override=REASON))
        assert refused["type"] == "spawn.ruling_refused"
        if fault == "policy":
            assert refused["error_code"] == "wip_override_denied"
        else:
            row = await server.lane_rulings._fetch(rid)
            assert json.loads(row["outcome_json"])["error"] == "simulated audit failure"
        assert panes.created == 0 and not await env.store.spawn_record_for_key(HOST, KEY)
        assert not await audits(env)
    finally:
        await server.lane_rulings.stop()


@pytest.mark.parametrize("field", ["fd_override", "wip_override", "wip_decision"])
async def test_pre_upgrade_public_fields_in_approved_intent_never_pass_cap(env, field):
    server, _, panes, _, advisor, msg = await rig(env)
    try:
        # Simulate the old handler passing all public fields through to request_spawn.
        pending = await server.lane_rulings.request_spawn(dict(msg, **{field: REASON}))
        result = await approve_admission(server, pending, advisor)
        assert result["state"] == "release_blocked"
        status = await server.lane_rulings.await_spawn({"spawn_request_id": KEY})
        assert status["error_code"] == CAP
        assert not panes.created and not await audits(env)
    finally:
        await server.lane_rulings.stop()


@pytest.mark.parametrize("fault", ["unknown", "body", "stale", "operator", "other", "legacy", "unkeyed"])
async def test_fresh_approval_and_current_authenticated_desk_required(env, fault):
    server, _, panes, desk, advisor, msg = await rig(env)
    try:
        expected = "wip_override_denied"
        if fault == "unknown":
            expected = "wip_override_not_blocked"
        else:
            await blocked(server, advisor, msg)
        if fault in {"stale", "other"}:
            msg.pop("parent_stream_id")  # Isolate the desk boundary from parent authentication.
        if fault == "body":
            msg["objective"] = "Different commission"
            expected = "assistant_ruling_intent_changed"
        elif fault == "stale":
            msg["_auth_context"]["session_generation"] = "old"
        elif fault == "operator":
            msg["_auth_context"] = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        elif fault == "other":
            msg["_auth_context"].update(stream_id=advisor[0], session_generation=advisor[1])
        elif fault == "legacy":
            env.store.lifecycle_front_desk = None
            await env.store.submit(lambda c: (c.execute(
                "INSERT OR REPLACE INTO v2_lifecycle_manager VALUES (1, ?, ?, 1, 0)", desk), c.commit()))
            assert await env.store.lifecycle_authority_holder(*desk)
        elif fault == "unkeyed":
            msg.pop("idempotency_key")
            expected = "wip_override_invalid"
        with pytest.raises(VerbError) as error:
            await server._on_spawn(dict(msg, wip_override=REASON))
        assert error.value.code == expected
        assert panes.created == 0 and not await audits(env)
        assert not await env.store.spawn_record_for_key(HOST, KEY)
    finally:
        await server.lane_rulings.stop()


@pytest.mark.parametrize("code", ["wip_policy_malformed", "wip_spec_unreadable", "wip_override_malformed", "unknown"])
async def test_only_the_count_limit_is_overridable(env, code):
    server, _, panes, _, advisor, msg = await rig(env)
    try:
        rid = await blocked(server, advisor, msg)
        env.monkeypatch.setattr(spawnctl, "check_lead_spawn", lambda *_: {"error_code": code, "message": CAP})
        reply = await server._on_spawn(dict(msg, wip_override=REASON))
        row = await server.lane_rulings._fetch(rid)
        assert reply["type"] == "spawn.ruling_refused"
        assert json.loads(row["outcome_json"])["error_code"] == code
        assert not panes.created and not await audits(env)
    finally:
        await server.lane_rulings.stop()


async def test_wire_token_and_no_caller_injected_authority(env):
    import hashlib
    import secrets
    from store import STREAM_TOKEN_HASH_VERSION
    from test_dead_connection_auth_binding import Socket
    server, _, panes, desk, advisor, msg = await rig(env)
    socket = Socket()
    server._register_client(socket)
    try:
        token = secrets.token_hex(32)
        await env.store.grant_stream_token(*desk[0].split(":"), hashlib.sha256(token.encode()).hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)
        async def wire(**opts):
            frame = {**msg, "stream_token": token, "from_stream_id": desk[0],
                     "_auth_context": {"wip_decision": [*desk, REASON, "spoof"]}, **opts}
            reply, = await server._dispatch(json.dumps(frame), websocket=socket)
            return reply
        pending = await wire()
        assert pending["type"] == "spawn.pending_ruling", pending
        assert (await approve_admission(server, pending, advisor))["state"] == "release_blocked"
        assert (await wire(request_id="without-proof"))["error_code"] == CAP
        assert not await audits(env) and not panes.created
        ok = await wire(wip_override=REASON, request_id="verified")
        assert ok["type"] == "spawn.ok", ok
        row, = await audits(env)
        assert row["request_id"] == "verified" and row["actor_identity"] == desk[0]
        assert panes.created == 1
    finally:
        server._unregister_client(socket)
        await server.lane_rulings.stop()


async def test_atomic_claim_invokes_only_winner_and_reclaims_only_confirmed_failure(env):
    applied = []
    async def claim(name):
        return await env.store.atomic_claim_or_replay(HOST, name, idempotency_key=KEY,
            request_payload_hash="same", ttl_s=60, request_id=name, on_claim=lambda conn: applied.append(name))
    a, b = await asyncio.gather(claim("one"), claim("two"))
    assert {a["status"], b["status"]} == {"claimed", "replay"}
    winner, = applied
    assert (await claim("three"))["status"] == "replay"
    assert applied == [winner]
    await env.store.set_spawn_outcome(HOST, winner, "failed", request_id=winner,
                                      idempotency_key=KEY, reason="confirmed fixture failure")
    assert (await claim("still-held"))["status"] == "replay"
    assert await env.store.release_stream_id_fenced(HOST, winner, winner)
    assert not await env.store.spawn_record_for_key(HOST, KEY)
    assert (await claim("four"))["status"] == "claimed"
    assert applied == [winner, "four"]


@pytest.mark.parametrize("mutation", ["add", "remove", "change", "key", "broken"])
async def test_retry_never_projects_a_changed_or_unreadable_intent(env, mutation):
    server, ctl, panes, _, advisor, msg = await rig(env)
    try:
        if mutation in {"remove", "change"}:
            msg["fd_override"] = "inert"
        rid = await blocked(server, advisor, msg)
        row = await server.lane_rulings._fetch(rid)
        intent = json.loads(row["intent_json"])
        if mutation == "remove":
            del intent["fd_override"]
        elif mutation == "key":
            intent["idempotency_key"] = "different"
        else:
            intent["fd_override"] = "changed"
        raw = "{" if mutation == "broken" else json.dumps(intent)
        await env.store.submit(lambda c: (c.execute(
            "UPDATE v2_assistant_lane_rulings SET intent_json=? WHERE ruling_request_id=?", (raw, rid)), c.commit()))
        reply = await server._on_spawn(dict(msg, wip_override=REASON))
        assert reply["error_code"] == "assistant_ruling_intent_corrupt"
        assert not panes.created and not await audits(env)
        assert not await env.store.spawn_record_for_key(HOST, KEY)
    finally:
        await server.lane_rulings.stop()


async def test_unchanged_legacy_intent_can_still_release_normally(env):
    server, _, panes, _, advisor, msg = await rig(env)
    try:
        msg["fd_override"] = "inert"
        await blocked(server, advisor, msg)
        (env.root / "work/wip_policy.json").unlink()
        assert (await server._on_spawn(msg))["type"] == "spawn.ok"
        assert panes.created == 1 and not await audits(env)
    finally:
        await server.lane_rulings.stop()


@pytest.mark.parametrize("stage", ["pending", "after_approval", "after_rearm"])
async def test_corruption_at_each_snapshot_boundary(env, stage):
    server, ctl, panes, _, advisor, msg = await rig(env)
    try:
        pending = await server._on_spawn(msg.copy())
        rid = pending["ruling_request_id"]
        if stage == "after_rearm":
            assert (await approve_admission(server, pending, advisor))["state"] == "release_blocked"
        calls = []
        async def observe(*args, **kwargs):
            calls.append(args)
            raise AssertionError("unverified spawn")
        env.monkeypatch.setattr(ctl, "spawn", observe)
        original = env.store.submit
        def corrupt(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_lane_rulings SET intent_json=json_set(intent_json,"
                             "'$.wip_override','injected') WHERE ruling_request_id=?", (rid,))
        if stage == "pending":
            await original(corrupt)
            with pytest.raises(VerbError) as exc:
                await approve_admission(server, pending, advisor)
            assert exc.value.code == "assistant_ruling_intent_corrupt"
        else:
            fetch = server.lane_rulings._fetch
            async def fetch_approved(request_id):
                row = await fetch(request_id)
                if row and row["state"] == "approved":
                    await original(corrupt)
                    return await fetch(request_id)
                return row
            env.monkeypatch.setattr(server.lane_rulings, "_fetch", fetch_approved)
            if stage == "after_approval":
                await approve_admission(server, pending, advisor)
            else:
                refusal = await server._on_spawn(dict(msg, wip_override=REASON))
                assert refusal["error_code"] == "assistant_ruling_intent_corrupt"
            assert (await server.lane_rulings.await_spawn({"spawn_request_id": KEY}))["error_code"] == "assistant_ruling_intent_corrupt"
        assert not calls and not panes.created and not await audits(env)
        assert not await env.store.spawn_record_for_key(HOST, KEY)
    finally:
        await server.lane_rulings.stop()


@pytest.mark.parametrize("front_desk", [False, True], ids=["legacy", "front-desk"])
async def test_ordinary_approval_follows_transferred_requester(tmp_path, front_desk):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from test_host_transfer_authority import ADVISOR, OLD, claim_bundle, fixture, prepare_bundle

    async with fixture(tmp_path, authority=True, front_desk=front_desk) as (store, server, composite, gateway, *_):
        row, *_ = await claim_bundle(store, server, gateway, composite)
        rulings = server.lane_rulings
        intent = {"type": "spawn", "request_id": KEY, "idempotency_key": KEY, "role": "lead",
                  "objective": "Continue work", "parent_stream_id": OLD, "session_name": "child", "host": "node-a"}
        request = await rulings._create(
            action="spawn", key="spawn:" + KEY, intent=intent, requester=OLD,
            requester_generation=row["sources"][OLD]["session_generation"], binding=await rulings.binding(),
            target="node-a:child", target_generation="", covered=True)
        assert request["state"] == "pending"
        members = {part["source"]: part for part in await prepare_bundle(store, server, row)}
        await server.host_transfer.commit(row)
        spawn = AsyncMock(return_value={"type": "spawn.ok", "stream_id": "node-a:child"})
        server.spawnctl = SimpleNamespace(spawn=spawn)
        result = await rulings.ruling(
            {"ruling_request_id": request["ruling_request_id"], "ruling": "approve", "request_id": "approve-moved"},
            actor_stream_id=members[ADVISOR]["target"], actor_generation=members[ADVISOR]["target_generation"])
        assert result["state"] == "done", result.get("outcome")
        spawn.assert_awaited_once()
        released = spawn.await_args.args[0]
        auth = released["_auth_context"]
        assert released["parent_stream_id"] == auth["stream_id"] == members[OLD]["target"]
        assert auth["session_generation"] == members[OLD]["target_generation"]
        assert "wip_decision" not in auth
