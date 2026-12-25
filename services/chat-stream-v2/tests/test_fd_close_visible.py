"""Current-FD lifecycle authority, including final-admission races and lane fencing."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from sessions import VerbError
import store_lifecycle_authority
from _shared.work_goals import derive_lane_id
from test_lifecycle_authority import HOST, OPERATOR, Env, _refused, _until, scenario
from test_work_lanes import seed_pending_goal

FD = HOST + ":front-desk"
REASON = "Operator fixture-directive: close absorbed kickoff; custody with FD"


async def setup(env: Env, *, managed=True):
    await env.open("front-desk", role="lead", provider="codex", effective_model="fixture-model",
                   effective_effort="medium")
    composite = AssistantComposite(env.store, config=AssistantCompositeConfig.from_env({
        "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
        "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": HOST + ":assistant",
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": FD,
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": await env.gen("front-desk"),
    }))
    env.server.assistant_composite = composite
    env.sessions.assistant.front_desk = composite
    await env.open("target", assigned_spec_id="spec_demo__managed" if managed else None)
    return await env.seat("front-desk")


def close(auth, **extra):
    return {"stream_id": HOST + ":target", "reason": REASON, "request_id": "close-fixture",
            "_auth_context": auth, **extra}


async def lane(env, *, owner="operator", pointer="chat"):
    composite = env.server.assistant_composite
    await composite.ensure_projection()
    # A lane cannot be created without an observed goal charter naming it.
    await seed_pending_goal(env.store, "epic_fdclose", derive_lane_id(HOST + ":assistant", "stream:target"))
    payload = {"adoption_key": "stream:target", "title": "Disposable work", "icon": "cube", "summary": "Synthetic lane",
               "owner_kind": owner, "work_state": "paused", "no_spec_reason": "Isolated acceptance",
               "goals": ["epic_fdclose"],
               "visible_chat": {"stream_id": HOST + ":target", "generation": await env.gen("target")}}
    if pointer == "lead":
        await env.store.update_session(HOST, "target", role="lead", provider="codex")
        payload["lead"] = {"stream_id": HOST + ":target", "generation": await env.gen("target")}
        payload["visible_chat"] = {"stream_id": HOST + ":assistant"}
    reply = await composite.operation({"type": "assistant.operation", "request_id": "adopt-fixture",
        "composite_stream_id": HOST + ":assistant", "dispatch_id": "none", "operation": "work_lane.adopt",
        "payload": payload, "_auth_context": await env.seat("front-desk")}, actor_stream_id=FD)
    return reply["lane"]


def test_fd_close_is_audited_without_lifecycle_or_custody_change():
    async def run(env):
        auth = await setup(env)
        grant = await env.grant()
        result = await env.server._on_close(close(auth, actor_stream_id="forged", operator_confirm=True,
                                                 operator_override=True))
        assert result["type"] == "close.ok" and env.tmux.killed == ["target"]
        assert (await env.store.fetch_session(HOST, "target"))["parent_stream_id"] is None
        assert await env.grant() == grant
        rows = [r for r in await env.audit() if r["action"].startswith("manager_close")]
        assert [(r["action"], r["result"]) for r in rows] == [
            ("manager_close", "admitted"), ("manager_close", "applied")]
        assert all((r["actor_kind"], r["actor_identity"], r["actor_generation"], r["reason"]) ==
                   ("front_desk", FD, auth["session_generation"], REASON) for r in rows)
        assert (await env.store.latest_close_audit(HOST + ":target"))["actor_kind"] == "front_desk"
    scenario(run)


@pytest.mark.parametrize("case,code", [
    ("ordinary", "close_unauthorized"), ("stale_fd", "close_unauthorized"),
    ("closed_fd", "close_unauthorized"), ("unverified", "close_unauthorized"),
    ("forged", "close_unauthorized"), ("missing_reason", "lifecycle_reason_required"),
    ("default_reason", "lifecycle_reason_required"), ("missing_request", "lifecycle_request_id_required"),
    ("generation", "lifecycle_generation_mismatch"),
    ("pending_spawn", "close_pending_spawn"),
])
def test_fd_refusals_never_terminate(monkeypatch, case, code):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")
    async def run(env):
        auth = await setup(env)
        msg = close(auth, operator_confirm=True, operator_override=True)
        if case in {"ordinary", "forged"}:
            await env.open("ordinary", role="lead", title="Front desk")
            msg["_auth_context"] = await env.seat("ordinary")
            msg.update(actor_stream_id=FD, from_stream_id=FD, role="assistant")
        elif case == "stale_fd":
            auth["session_generation"] = "stale"
        elif case == "closed_fd":
            await env.store.update_session(HOST, "front-desk", status="closed")
        elif case == "unverified":
            auth["token_verified"] = False
        elif case == "missing_reason":
            msg.pop("reason")
        elif case == "default_reason":
            msg["reason"] = "manual"
        elif case == "missing_request":
            msg.pop("request_id")
        elif case == "generation":
            msg["expected_generation"] = "old-target-generation"
        elif case == "pending_spawn":
            assert await env.store.reserve_stream_id(HOST, "pending", ttl_s=60, request_id="sp", nonce="n")
            assert await env.store.record_spawn_intent(HOST, "pending",
                {"open_fields": {"parent_stream_id": HOST + ":target"}}, request_id="sp", nonce="n")
        await _refused(env.server._on_close(msg), code)
        assert env.tmux.killed == []
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
        assert (await env.grant())["stream_id"] is None
    scenario(run)


@pytest.mark.parametrize("pointer", ["lead", "chat"])
def test_open_operator_lane_pointers_do_not_protect_managed_seats(pointer):
    async def run(env):
        auth = await setup(env)
        saved = await lane(env, pointer=pointer)
        result = await env.server._on_close(close(auth, operator_confirm=True, operator_override=True,
                                                  confirmation_question_id="forged"))
        assert result["type"] == "close.ok"
        assert (await env.store.get_work_lane(saved["lane_id"]))["lane"] == saved
        assert env.tmux.killed == ["target"]
    scenario(run)


def test_fd_idle_only_request_cannot_close_a_working_target():
    async def run(env):
        auth = await setup(env)
        env.tmux.working.add("target")
        result = await env.server._on_close(close(auth, requires_idle=True, operator_override=True, operator_confirm=True))
        assert result["type"] == "close.failed" and "reap_fenced" in result["reason"]
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
        assert env.tmux.killed == []
    scenario(run)


def test_busy_target_refusal_says_working_and_idle_retry_closes():
    async def run(env):
        auth = await setup(env)
        env.tmux.working.add("target")
        result = await env.server._on_close(close(auth, operator_confirm=True, requires_idle=True))
        assert result["type"] == "close.failed" and result["error_code"] == "close_failed"
        assert result["fenced"] is True and result["fence_cause"] == "working"
        assert result["working"] is True and result["retry_when"] == "idle"
        assert result["reason"].startswith("reap_fenced:") and result["error"] == result["reason"]
        assert "still working" in result["reason"] and "not closed" in result["reason"]
        audit = await env.store.latest_close_audit(HOST + ":target")
        assert audit["disposition"] == "fenced" and audit["reason"] == result["reason"] + " [busy_check=ran]"
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
        assert env.tmux.killed == []
        env.tmux.working.clear()
        retry = await env.server._on_close(close(auth, operator_confirm=True))
        assert retry["type"] == "close.ok" and env.tmux.killed == ["target"]
    scenario(run)


@pytest.mark.parametrize("failure", ["audit", "binding"])
def test_unavailable_authoritative_state_never_kills(failure, monkeypatch):
    async def run(env):
        auth = await setup(env)
        async def broken(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic unavailable read/write")
        if failure == "audit":
            monkeypatch.setattr(store_lifecycle_authority, "append_audit", broken)
        else:
            env.store.lifecycle_authority_holder = broken
        with pytest.raises((VerbError, sqlite3.OperationalError)):
            await env.server._on_close(close(auth))
        assert env.tmux.killed == [] and (await env.store.fetch_session(HOST, "target"))["status"] == "open"
    scenario(run)


@pytest.mark.parametrize("change,code", [("binding", "authority_holder_required"),
    ("fd_generation", "authority_holder_required"), ("target_generation", "lifecycle_generation_mismatch")])
def test_admission_rechecks_after_preliminary_authorization(change, code):
    async def run(env):
        auth = await setup(env)
        reached, resume = asyncio.Event(), asyncio.Event()
        original = env.sessions.close
        async def paused(*args, **kwargs):
            reached.set()
            await resume.wait()
            return await original(*args, **kwargs)
        env.sessions.close = paused
        task = asyncio.create_task(env.server._on_close(close(auth)))
        await asyncio.wait_for(reached.wait(), 5)
        try:
            if change == "binding":
                await env.open("replacement", provider="codex")
                await env.store.recover_assistant_binding(name=env.server.assistant_composite.env_config.name,
                    target_stream_id=HOST + ":replacement", target_generation=await env.gen("replacement"))
            elif change == "fd_generation":
                await env.open("front-desk", role="lead")
            elif change == "target_generation":
                await env.open("target")
        finally:
            resume.set()
        await _refused(task, code)
        assert env.tmux.killed == [] and (await env.store.fetch_session(HOST, "target"))["status"] == "open"
    scenario(run)


@pytest.mark.parametrize("mutation", ["lane", "binding", "visibility", "role"])
def test_mutations_wait_through_admitted_termination(mutation):
    async def run(env):
        auth = await setup(env)
        await env.open("replacement", provider="codex")
        reached, resume, trying = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = env.tmux.kill_session
        async def paused(name):
            reached.set()
            await resume.wait()
            await original(name)
        env.tmux.kill_session = paused
        closing = asyncio.create_task(env.server._on_close(close(auth)))
        await asyncio.wait_for(reached.wait(), 5)
        async def mutate():
            trying.set()
            if mutation == "binding":
                return await env.store.recover_assistant_binding(
                    name=env.server.assistant_composite.env_config.name,
                    target_stream_id=HOST + ":replacement", target_generation=await env.gen("replacement"))
            if mutation == "visibility":
                return await env.sessions.set_visibility(HOST, "target", "hidden")
            if mutation == "role":
                return await env.sessions.set_role(HOST, "target", "worker", auth_context=auth)
            return await lane(env)
        changing = asyncio.create_task(mutate())
        await trying.wait()
        await _until(lambda: bool(env.sessions._graph_lock._waiters))
        assert not changing.done()
        resume.set()
        assert (await asyncio.wait_for(closing, 5))["type"] == "close.ok"
        # The close wins this serialized race. A subsequent lane mutation may
        # reject its now-closed chat; it cannot retroactively protect a live seat.
        changed, = await asyncio.gather(changing, return_exceptions=True)
        if isinstance(changed, BaseException):
            if mutation == "role":
                assert isinstance(changed, VerbError) and changed.code == "unknown_session"
            else:
                assert mutation == "lane" and isinstance(changed, ValueError)
                assert str(changed) == "work_lane_visible_chat_invalid"
        assert env.tmux.killed == ["target"]
    scenario(run)


def test_owner_change_before_admission_preserves_lane_and_target():
    async def run(env):
        auth = await setup(env)
        saved = await lane(env)
        async def seed_legacy_owner(to):
            def write(conn):
                conn.execute("UPDATE v2_assistant_composite_lanes SET owner_kind=? WHERE lane_id=?",
                             (to, saved["lane_id"]))
                conn.commit()
            await env.store.submit(write)
            return (await env.store.get_work_lane(saved["lane_id"]))["lane"]

        await seed_legacy_owner("fd")
        reached, resume = asyncio.Event(), asyncio.Event()
        original = env.sessions.close
        async def paused(*args, **kwargs):
            reached.set()
            await resume.wait()
            return await original(*args, **kwargs)
        env.sessions.close = paused
        task = asyncio.create_task(env.server._on_close(close(auth)))
        await asyncio.wait_for(reached.wait(), 5)
        try:
            operator_lane = await seed_legacy_owner("operator")
        finally:
            resume.set()
        assert (await task)["type"] == "close.ok"
        assert (await env.store.get_work_lane(saved["lane_id"]))["lane"] == operator_lane
        assert env.tmux.killed == ["target"]
    scenario(run)


def test_fd_reparent_is_generation_fenced_and_audited():
    async def run(env):
        auth = await setup(env)
        await env.open("child", parent_stream_id=FD, role="lead")
        await env.open("grandchild", parent_stream_id=HOST + ":child")
        msg = {"stream_id": HOST + ":grandchild", "new_parent_stream_id": FD,
               "reason": REASON, "request_id": "reparent-fixture", "_auth_context": auth}
        await _refused(env.server._on_reparent(msg), "lifecycle_generation_required")
        await _refused(env.server._on_reparent({**msg, "expected_generation": "old"}), "lifecycle_generation_mismatch")
        assert (await env.store.fetch_session(HOST, "grandchild"))["parent_stream_id"] == HOST + ":child"
        await env.server._on_reparent({**msg, "expected_generation": await env.gen("grandchild")})
        assert (await env.store.fetch_session(HOST, "grandchild"))["parent_stream_id"] == FD
        rows = [r for r in await env.audit() if r["action"] == "manager_reparent"]
        assert [r["result"] for r in rows] == ["refused", "refused", "admitted", "applied"]
        assert {r["actor_kind"] for r in rows} == {"front_desk"}
    scenario(run)


@pytest.mark.parametrize("reported", [False, True])
def test_fd_preserves_external_ruling_with_or_without_report(reported):
    from test_approved_close_retry import HOST as LANE_HOST, TARGET, journey
    async def run():
        async with journey() as env:
            env.sessions.assistant.front_desk = env.server.assistant_composite
            await env.store.update_session(*TARGET.split(":", 1), assigned_spec_id="spec_demo__managed")
            await env.store.update_session(LANE_HOST, "lane", parent_stream_id=None)
            await env.sessions.refresh()
            if not reported:
                def progress(conn):
                    with conn:
                        conn.execute("UPDATE v2_reports SET status='progress'")
                await env.store.submit(progress)
            msg = {"stream_id": TARGET, "request_id": "fd-ruling-close", "reason": REASON,
                   "operator_confirm": True, "operator_override": True,
                   "_auth_context": await env.auth("primary")}
            pending = await env.server._on_close(msg)
            await env.rulings.stop()
            assert pending["type"] == "close.pending_ruling" and env.tmux.kills == 0
            env.rid = pending["ruling_request_id"]
            env.tmux.text = "ready\n"
            approved = await env.approve()
            assert approved["outcome"]["type"] == "close.ok" and env.tmux.kills == 1
            assert (await env.store.lifecycle_authority_current())["stream_id"] is None
            audits = await env.store.lifecycle_authority_audit_rows(limit=20)
            assert all(r["actor_kind"] == "front_desk" for r in audits if r["action"].startswith("manager_"))
    asyncio.run(run())


def test_fd_warns_and_takes_custody_on_last_owner_close():
    from test_work_unattended import cached
    async def run(env):
        auth = await setup(env)
        await cached(env.store)
        await env.open("other", role="lead")
        await env.store.update_session(HOST, "target", role="lead", assigned_spec_id="spec_demo__item_00",
                                       parent_stream_id=HOST + ":other")
        await env.sessions.refresh()
        result = await env.server._on_close(close(auth))
        assert result["type"] == "close.ok" and env.tmux.killed == ["target"]
        assert any(w.get("cause") == "last_owner" and w["spec_id"] == "spec_demo__item_00"
                   for w in result["warnings"])
        owed = await env.store.work_owed()
        assert [(i["spec_id"], i["closing_stream_id"]) for i in owed["items"]] == [
            ("spec_demo__item_00", HOST + ":target")]
        state = await env.store.submit(lambda c: __import__("store_work_index")._state_conn(c))
        debt, = state["_lead_dispositions"]["owed"].values()
        assert debt["front_desk_owned"] is True
    scenario(run)


def test_cancelled_fd_close_finishes_outcome_audit(monkeypatch):
    from test_lifecycle_authority import _pause_after, _cancel_after_commit
    async def run(env):
        auth = await setup(env)
        committed, resume = _pause_after(env, "mark_closed", monkeypatch=monkeypatch)
        task = asyncio.create_task(env.server._on_close(close(auth)))
        await _cancel_after_commit(task, committed, resume)
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "closed"
        assert [r["result"] for r in await env.audit() if r["action"] == "manager_close"] == ["admitted", "applied"]
    scenario(run)


def test_old_close_receipt_cannot_kill_replacement_generation():
    async def run(env):
        auth = await setup(env)
        msg = close(auth, expected_generation=await env.gen("target"))
        assert (await env.server._on_close(msg))["type"] == "close.ok"
        replacement = await env.open("target")
        await _refused(env.server._on_close(msg), "lifecycle_generation_mismatch")
        assert env.tmux.killed == ["target"]
        row = await env.store.fetch_session(HOST, "target")
        assert row["status"] == "open" and row["session_generation"] == replacement["session_generation"]
    scenario(run)


# -- authority follows the current primary binding (spec 2026-11) ----------

B = HOST + ":front-desk-b"


async def swap(env):
    """Bound A, legacy grant to a since-closed X, then a real rebind A -> B."""
    auth_a = await setup(env)
    composite = env.server.assistant_composite
    # The pre-binding daemon designated X; X has since closed.
    env.sessions.assistant.front_desk = None
    await env.open("legacy", role="lead")
    await env.mutate(OPERATOR, "designate", target="legacy", request_id="legacy-grant")
    await env.store.update_session(HOST, "legacy", status="closed")
    env.sessions.assistant.front_desk = composite
    await env.open("front-desk-b", role="lead", provider="codex", effective_model="fixture-model",
                   effective_effort="medium")
    from test_assistant_hot_rebind import record_handoff_proof
    await record_handoff_proof(env.store, B, FD)
    await composite.rebind({"type": "assistant.rebind", "request_id": "a-to-b", "expected_revision": 0,
                            "target_stream_id": B}, actor_stream_id=B)
    await composite.load_binding()
    return auth_a, await env.seat("front-desk-b")


@pytest.mark.parametrize("shape", ["non_child", "hidden_child", "handoff_successor"])
def test_rebound_fd_closes_every_ownership_shape_without_consent(shape):
    async def run(env):
        _, auth_b = await swap(env)
        await env.open("other", role="lead")
        name = {"non_child": "target", "hidden_child": "hidden", "handoff_successor": "successor"}[shape]
        if shape == "hidden_child":
            await env.open("hidden", parent_stream_id=HOST + ":other", visibility="hidden", assigned_spec_id="spec_demo__managed")
        elif shape == "handoff_successor":
            await env.open("successor", handoff_from_stream_id=HOST + ":predecessor", assigned_spec_id="spec_demo__managed")
        await env.report(name)
        grant = await env.grant()
        result = await env.server._on_close(close(auth_b, stream_id=f"{HOST}:{name}", request_id="b-" + name))
        assert result["type"] == "close.ok" and env.tmux.killed == [name]
        assert await env.grant() == grant  # no designation, consent or grant movement
        rows = [r for r in await env.audit() if r["target_stream_id"] == f"{HOST}:{name}"]
        assert [r["result"] for r in rows][-1] == "applied"
        assert all(r["actor_identity"] == B for r in rows)
    scenario(run)


def test_rebound_fd_reparents_and_inspect_names_binding_holder():
    async def run(env):
        _, auth_b = await swap(env)
        await env.open("other", role="lead")
        await env.open("kid", parent_stream_id=HOST + ":other")
        reply = await env.server._on_reparent({"stream_id": HOST + ":kid", "new_parent_stream_id": B,
            "reason": REASON, "request_id": "b-reparent", "expected_generation": await env.gen("kid"),
            "_auth_context": auth_b})
        assert (await env.store.fetch_session(HOST, "kid"))["parent_stream_id"] == B, reply
        inspect = await env.server._on_assistant_lifecycle({"action": "inspect", "_auth_context": auth_b})
        effective = inspect["effective"]
        assert (effective["holder_stream_id"], effective["holder_generation"]) == (B, auth_b["session_generation"])
        assert effective["source"] == "binding" and effective["binding_revision"] == 1
        assert effective["policy_state"] == "enabled"
    scenario(run)


@pytest.mark.parametrize("caller", ["old_fd", "legacy_holder", "forged_title", "stale_generation",
                                    "unavailable_binding"])
def test_only_the_current_binding_generation_has_fd_authority(monkeypatch, caller):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")
    async def run(env):
        auth_a, auth_b = await swap(env)
        await env.report("target")
        if caller == "old_fd":
            auth = auth_a
        elif caller == "legacy_holder":
            auth = {"token_verified": True, "stream_id": HOST + ":legacy",
                    "session_generation": await env.gen("legacy")}
        elif caller == "forged_title":
            await env.open("pretender", role="lead", title="Front desk")
            auth = {**await env.seat("pretender"), "role": "assistant"}
        elif caller == "stale_generation":
            auth = {**auth_b, "session_generation": "stale"}
        else:
            auth = auth_b
            await env.store.update_session(HOST, "front-desk-b", status="closed")
        with pytest.raises(VerbError):
            await env.server._on_close(close(auth, request_id="refused-" + caller))
        assert env.tmux.killed == [] and (await env.store.fetch_session(HOST, "target"))["status"] == "open"
    scenario(run)


async def fd_changes(env):
    return [r for r in await env.audit() if r["action"] == "fd_binding_change"]


def test_rebind_audits_one_transition_and_replay_adds_none():
    async def run(env):
        await swap(env)
        changes = await fd_changes(env)
        assert [(r["prior_stream_id"], r["target_stream_id"], r["actor_identity"], r["request_id"], r["reason"])
                for r in changes] == [(FD, B, B, "a-to-b", "managed handoff")]
        replay = await env.server.assistant_composite.rebind({"type": "assistant.rebind", "request_id": "a-to-b",
            "expected_revision": 0, "target_stream_id": B}, actor_stream_id=B)
        assert replay["duplicate"] is True and len(await fd_changes(env)) == 1
    scenario(run)


def test_policy_activation_is_audited_once_and_legacy_holder_has_no_privilege(tmp_path):
    async def run(env):
        auth_a, auth_b = await swap(env)
        assert await env.store.lifecycle_authority_activate() is True
        env.store.stop(); env.store.start()
        assert await env.store.lifecycle_authority_activate() is False
        rows = [r for r in await env.audit() if r["action"] == "fd_policy_activation"]
        assert [(r["prior_stream_id"], r["reason"]) for r in rows] == [(HOST + ":legacy", "front-desk policy enabled")]
        await env.store.update_session(HOST, "legacy", status="open")  # even reopened, a snapshot grants nothing
        legacy = {"token_verified": True, "stream_id": HOST + ":legacy", "session_generation": await env.gen("legacy")}
        assert await env.sessions.assistant.manager_holds(legacy) is False
        assert await env.sessions.assistant.manager_holds(auth_b) is True
    scenario(run, path=str(tmp_path / "sessions.db"))


def test_revocation_survives_rebind_and_designation_only_reenables_the_current_fd():
    async def run(env):
        auth_a, auth_b = await swap(env)
        await env.mutate(OPERATOR, "revoke", request_id="revoke", reason="operator pause")
        assert await env.sessions.assistant.manager_holds(auth_b) is False
        composite = env.server.assistant_composite
        await composite.rebind({"type": "assistant.rebind", "request_id": "b-to-a", "expected_revision": 1,
                                "target_stream_id": FD}, actor_stream_id=B)
        assert await env.sessions.assistant.manager_holds(auth_a) is False  # still revoked
        assert (await env.store.lifecycle_authority_effective())["policy_state"] == "revoked"
        await _refused(env.mutate(OPERATOR, "designate", target="front-desk-b", request_id="former"),
                       "authority_target_not_front_desk")
        await _refused(env.mutate(OPERATOR, "designate", target="front-desk", target_generation="stale",
                                  request_id="stale"), "authority_target_generation_mismatch")
        receipt = (await env.mutate(OPERATOR, "designate", target="front-desk", request_id="enable"))["receipt"]
        assert (receipt["holder_stream_id"], receipt["holder_generation"]) == (FD, auth_a["session_generation"])
        assert await env.sessions.assistant.manager_holds(auth_a) is True
        assert await env.sessions.assistant.manager_holds(auth_b) is False
    scenario(run)


@pytest.mark.parametrize("revoked", [False, True])
def test_rollback_projection_never_lets_old_code_grant_the_former_fd(revoked):
    async def run(env):
        auth_a, auth_b = await swap(env)  # A stays open after A -> B
        if revoked:
            await env.mutate(OPERATOR, "revoke", request_id="revoke", reason="operator pause")
        receipt = await env.store.lifecycle_authority_project_for_rollback("release-rollback")
        assert receipt["holder_stream_id"] == (None if revoked else B)
        env.sessions.assistant.front_desk = None  # the pre-binding reader
        assert await env.sessions.assistant.manager_holds(auth_a) is False
        assert await env.sessions.assistant.manager_holds(auth_b) is (not revoked)
        # Rolling forward again keeps an enabled policy enabled and a revoked one revoked.
        env.sessions.assistant.front_desk = env.server.assistant_composite
        assert (await env.store.lifecycle_authority_effective())["policy_state"] == (
            "revoked" if revoked else "enabled")
    scenario(run)


def test_reparent_rechecks_the_principal_under_the_graph_lock():
    async def run(env):
        _, auth_b = await swap(env)
        await env.open("other", role="lead")
        await env.open("kid", parent_stream_id=HOST + ":other")
        reached, resume = asyncio.Event(), asyncio.Event()
        original = env.sessions.reparent
        async def paused(*args, **kwargs):
            reached.set()
            await resume.wait()
            return await original(*args, **kwargs)
        env.sessions.reparent = paused
        task = asyncio.create_task(env.server._on_reparent({"stream_id": HOST + ":kid", "new_parent_stream_id": B,
            "reason": REASON, "request_id": "raced", "expected_generation": await env.gen("kid"),
            "_auth_context": auth_b}))
        await asyncio.wait_for(reached.wait(), 5)
        try:
            await env.server.assistant_composite.rebind({"type": "assistant.rebind", "request_id": "b-to-a",
                "expected_revision": 1, "target_stream_id": FD}, actor_stream_id=B)
        finally:
            resume.set()
        await _refused(task, "authority_holder_required")
        assert (await env.store.fetch_session(HOST, "kid"))["parent_stream_id"] == HOST + ":other"
    scenario(run)


@pytest.mark.parametrize("change_binding", [False, True])
def test_manual_delete_reads_desk_before_close_locks_and_rechecks_it(monkeypatch, change_binding):
    async def run(env):
        await setup(env)
        await env.open("child", parent_stream_id=HOST + ":target")
        read_feature = env.store.read_feature
        held = []
        async def observe(fn, **kwargs):
            result = await read_feature(fn, **kwargs)
            if isinstance(result, dict) and result.get("stream_id") == FD and "binding_revision" in result:
                held.append((env.sessions._lifecycle_lock(HOST, "target").locked(), env.sessions._graph_lock.locked()))
                if change_binding:
                    env.sessions.assistant.front_desk = None
            return result
        monkeypatch.setattr(env.store, "read_feature", observe)
        closing = env.server._on_close(close(OPERATOR, operator_confirm=True))
        if change_binding:
            with pytest.raises(VerbError, match="Front desk changed"):
                await closing
            assert env.tmux.killed == []
            assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == HOST + ":target"
        else:
            assert (await closing)["type"] == "close.ok"
        assert held == [(False, False)]
    scenario(run)


def test_manual_delete_of_leaf_succeeds_when_desk_reader_is_unavailable(monkeypatch):
    async def run(env):
        await setup(env)
        async def unavailable(fn, **kwargs):
            raise TimeoutError("desk unavailable")
        monkeypatch.setattr(env.store, "read_feature", unavailable)
        assert (await env.server._on_close(close(OPERATOR, operator_confirm=True)))["type"] == "close.ok"
    scenario(run)


def test_manual_delete_transfers_children_and_delivers_one_notice():
    from outbound_notices import OutboundNoticeQueue
    from test_outbound_notices import _RecordingComms

    async def run(env):
        await setup(env)
        parent = HOST + ":target"
        await env.open("child", parent_stream_id=parent)
        await env.store.open_session("peer", "child", parent_stream_id=parent)
        await env.open("grandchild", parent_stream_id=HOST + ":child")
        await env.server._on_close(close(OPERATOR, operator_confirm=True))
        assert env.tmux.killed == ["target"]
        assert {row["stream_id"] for row in await env.store.children_of(FD)} == {HOST + ":child", "peer:child"}
        assert (await env.store.fetch_session(HOST, "grandchild"))["parent_stream_id"] == HOST + ":child"
        assert next(row for row in env.sessions.list_open() if row["stream_id"] == HOST + ":child")["parent_stream_id"] == FD
        await env.server._on_close(close(OPERATOR, operator_confirm=True))
        transport = _RecordingComms()
        queue = OutboundNoticeQueue(env.store, transport)
        assert await queue.drain_once(kinds={"operator_close_children"}) == 1
        assert await queue.drain_once(kinds={"operator_close_children"}) == 0
        (message, _), = transport.calls
        assert message["stream_id"] == FD
        assert message["_notification_answer_generation"] == await env.gen("front-desk")
        for text in (parent, HOST + ":child", "peer:child", "ask the operator"):
            assert text in message["message"]
        pair = await env.store.submit(lambda conn: conn.execute(
            "SELECT parent, parent_generation FROM v2_watch_pairs WHERE child=?", (HOST + ":child",)).fetchone())
        assert tuple(pair) == (FD, await env.gen("front-desk"))
    scenario(run)


@pytest.mark.parametrize("case", ["no_confirmation", "missing_desk", "pending_spawn", "descendant_desk", "failed_close"])
def test_refused_manual_delete_keeps_graph_and_outbox(case, monkeypatch):
    async def run(env):
        await setup(env)
        parent = HOST + ":target"
        await env.open("child", parent_stream_id=parent)
        if case == "missing_desk":
            env.sessions.assistant.front_desk = None
        if case == "pending_spawn":
            await env.store.reserve_stream_id(HOST, "pending", ttl_s=60, request_id="pending")
            await env.store.record_spawn_intent(HOST, "pending",
                {"open_fields": {"parent_stream_id": parent}}, request_id="pending")
        if case == "descendant_desk":
            await env.store.update_session(HOST, "front-desk", parent_stream_id=HOST + ":child")
        if case == "failed_close":
            async def fail_termination(_):
                return "failed", "", {"reap_status": "unknown", "reason": "instance_authority_unproven"}
            monkeypatch.setattr(env.sessions, "_terminate_pane", fail_termination)
            result = await env.server._on_close(close(OPERATOR, operator_confirm=True))
            assert result["type"] == "close.failed"
        else:
            with pytest.raises(VerbError) as refusal:
                await env.server._on_close(close(OPERATOR, operator_confirm=case != "no_confirmation"))
            assert refusal.value.code == ("reparent_cycle" if case == "descendant_desk" else "close_live_children")
        assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == parent
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
        assert await env.store.list_outbound_notice_ids(kinds={"operator_close_children"}, limit=10, now=0, force=True) == []
        assert env.tmux.killed == []
    scenario(run)


def test_manual_delete_rolls_back_custody_if_notice_cannot_be_saved():
    async def run(env):
        await setup(env)
        parent = HOST + ":target"
        await env.open("child", parent_stream_id=parent)
        await env.store.submit(lambda conn: conn.execute(
            "CREATE TRIGGER reject_notice BEFORE INSERT ON v2_outbound_notices "
            "WHEN NEW.kind='operator_close_children' BEGIN SELECT RAISE(ABORT, 'notice failed'); END"))
        with pytest.raises(sqlite3.IntegrityError, match="notice failed"):
            await env.server._on_close(close(OPERATOR, operator_confirm=True))
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
        assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == parent
        await env.store.submit(lambda conn: conn.execute("DROP TRIGGER reject_notice"))
        assert (await env.server._on_close(close(OPERATOR, operator_confirm=True)))["type"] == "close.ok"
        assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == FD
    scenario(run)


def test_manual_delete_preserves_watches_with_owner_local_request_ids():
    async def run(env):
        await setup(env)
        watches = []
        for owner, child in [("target", "child"), ("front-desk", "existing")]:
            sid = HOST + ":" + owner
            generation = await env.gen(owner)
            await env.open(child, parent_stream_id=sid, no_watch=True)
            payload = {"request_id": "progress", "child_stream_id": HOST + ":" + child, "triggers": ["blocker"]}
            watch = await env.store.register_watch_wake("watch", sid, generation, payload)
            old = await env.store.register_watch_wake("watch", sid, generation, {**payload, "request_id": "old"})
            await env.store.cancel_watch_wake("watch", sid, generation, old["id"], request_id="stop")
            watches.append((watch["id"], payload, old["id"]))

        assert (await env.server._on_close(close(OPERATOR, operator_confirm=True)))["type"] == "close.ok"
        generation = await env.gen("front-desk")
        inherited = {w["id"]: w for w in await env.store.list_watch_wake("watch", FD, generation)}
        assert len(inherited) == 4
        assert inherited[watches[1][0]]["request_id"] == "progress"
        for watch_id, payload, old_id in watches:
            replay = {**payload, "request_id": inherited[watch_id]["request_id"]}
            assert (await env.store.register_watch_wake("watch", FD, generation, replay))["id"] == watch_id
            assert inherited[old_id]["state"] == "cancelled"
            await env.store.cancel_watch_wake("watch", FD, generation, watch_id, request_id="stop-" + watch_id)
        assert (await env.store.cancel_watch_wake("watch", FD, generation, watches[1][2],
                                                  request_id="stop"))["id"] == watches[1][2]
        assert len(await env.store.list_outbound_notice_ids(kinds={"operator_close_children"})) == 1
    scenario(run)


def test_explicit_fd_instruction_closes_active_unmanaged_chat():
    async def run(env):
        import time
        auth = await setup(env, managed=False)
        await env.open("ordinary", role="lead")
        env.tmux.working.add("target")
        env.sessions.apply_live(HOST + ":target", operator_activity_at=time.time(),
            operator_activity_generation=await env.gen("target"), working=True)
        await _refused(env.server._on_close(close(await env.seat("ordinary"),
            operator_confirm=True, operator_override=True)), "close_unauthorized")
        assert env.tmux.killed == []
        assert any(r["action"] == "manager_close" and r["result"] == "refused"
                   and r["actor_kind"] == "seat" and r["actor_identity"] == HOST + ":ordinary"
                   and r["reason"] == REASON and r["refusal_code"] == "close_unauthorized"
                   for r in await env.audit())
        # A plain desk close gets the busy check; only a literal force closes a busy seat.
        with pytest.raises(VerbError) as refused:
            await env.server._on_close(close(auth))
        assert refused.value.code == "session_working" and refused.value.extra["fence_cause"] == "working"
        assert env.tmux.killed == []
        result = await env.server._on_close(close(auth, force=True))
        assert result["type"] == "close.ok" and env.tmux.killed == ["target"]
        audit = await env.store.latest_close_audit(HOST + ":target")
        assert audit["actor_kind"] == "front_desk" and audit["closed_by"] == FD
        assert any(r["action"] == "manager_close" and r["result"] == "applied"
                   and r["reason"] == REASON and r["actor_identity"] == FD for r in await env.audit())
    scenario(run)


def test_authenticated_operator_closes_unmanaged_seat():
    async def run(env):
        await setup(env, managed=False)
        result = await env.server._on_close(close(OPERATOR))
        assert result["type"] == "close.ok" and env.tmux.killed == ["target"]
        audit = await env.store.latest_close_audit(HOST + ":target")
        assert audit["actor_kind"] == "operator" and audit["closed_by"] == OPERATOR["operator_principal"]
        assert audit["reason"] == REASON + " [busy_check=skipped]" and audit["auth_kind"] == "operator_authenticated"
    scenario(run)


def test_fd_defer_if_working_does_not_kill_or_queue_self_close(monkeypatch):
    async def run(env):
        auth = await setup(env, managed=False)
        def unexpected_custody(*args):
            raise AssertionError("deferred close must not transfer custody")
        monkeypatch.setattr(env.store, "front_desk_close_custody", unexpected_custody)
        env.tmux.working.add("target")
        result = await env.server._on_close(close(auth, defer_if_working=True))
        assert result["type"] == "close.deferred" and not result.get("intent_saved")
        assert env.tmux.killed == []
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
    scenario(run)


@pytest.mark.parametrize("case", ["missing", "noncallable", "async"])
def test_fd_missing_custody_hook_refuses_before_termination(case):
    async def run(env):
        auth = await setup(env, managed=False)
        async def asynchronous_hook(*args):
            pass
        env.store.front_desk_close_custody = {"missing": None, "noncallable": 1, "async": asynchronous_hook}[case]
        await _refused(env.server._on_close(close(auth)), "close_custody_unavailable")
        assert env.tmux.killed == []
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
        assert any(r["result"] == "refused" and r["refusal_code"] == "close_custody_unavailable"
                   and r["actor_identity"] == FD and r["reason"] == REASON for r in await env.audit())
    scenario(run)


@pytest.mark.parametrize("revoked", [False, True])
def test_fd_self_defer_requires_handoff(revoked):
    async def run(env):
        auth = await setup(env, managed=False)
        if revoked:
            await env.mutate(OPERATOR, "revoke", request_id="revoke-internal", reason="operator pause")
        env.tmux.working.add("front-desk")
        await _refused(env.server._on_close({"stream_id": FD, "reason": REASON,
            "request_id": "defer-desk-fixture", "defer_if_working": True, "_auth_context": auth}),
            "front_desk_handoff_required")
        assert env.tmux.killed == []
        assert not await env.store.self_close_intents()
        await _refused(env.sessions.close(HOST, "front-desk", "report_terminate",
            expected_generation=auth["session_generation"]), "front_desk_handoff_required")
        assert env.tmux.killed == []
    scenario(run)


def test_fd_instruction_can_close_other_protected_assistant(monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")
    async def run(env):
        auth = await setup(env, managed=False)
        await env.store.update_session(HOST, "target", role="assistant")
        result = await env.server._on_close(close(auth))
        assert result["type"] == "close.ok" and env.tmux.killed == ["target"]
        audit = await env.store.latest_close_audit(HOST + ":target")
        assert audit["actor_kind"] == "front_desk" and audit["closed_by"] == FD
    scenario(run)


@pytest.mark.parametrize("has_child", [False, True])
@pytest.mark.parametrize("revoked", [False, True])
def test_fd_self_close_requires_handoff_and_preserves_custody(monkeypatch, has_child, revoked):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")
    async def run(env):
        auth = await setup(env, managed=False)
        await env.store.update_session(HOST, "front-desk", role="assistant")
        if revoked:
            await env.mutate(OPERATOR, "revoke", request_id="revoke-fd-self", reason="operator pause")
        if has_child:
            await env.open("child", parent_stream_id=FD)
        await _refused(env.server._on_close({"stream_id": FD, "reason": REASON,
            "request_id": "close-desk-fixture", "_auth_context": auth}), "front_desk_handoff_required")
        assert env.tmux.killed == []
        assert (await env.store.fetch_session(HOST, "front-desk"))["status"] == "open"
        if has_child:
            assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == FD
        binding = await env.store.lifecycle_authority_effective()
        assert (binding["binding_stream_id"], binding["binding_generation"]) == (FD, auth["session_generation"])
        assert any(r["result"] == "refused" and r["refusal_code"] == "front_desk_handoff_required"
                   and r["actor_identity"] == FD and r["reason"] == REASON for r in await env.audit())
    scenario(run)


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline-intent"])
def test_fd_closes_unmanaged_remote_through_host_router(online):
    from test_offline_operator_close import build
    async def run():
        store, peer, sessions, server, _ = await build()
        composite = None
        try:
            fd = await store.open_session("local-peer", "front-desk", provider="codex", role="lead",
                                          pane_status="pane_alive", bootstrap_state="ready")
            composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "local-peer:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": "local-peer:front-desk",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": fd["session_generation"],
            }))
            server.assistant_composite = composite
            sessions.assistant.front_desk = composite
            await store.submit(lambda c: (c.execute("UPDATE sessions SET commissioner_stream_id=NULL "
                "WHERE host='remote-peer' AND session_name='v2-offline'"), c.commit()))
            target = await store.fetch_session("remote-peer", "v2-offline")
            assert target["parent_stream_id"] is None and target["commissioner_stream_id"] is None
            peer.online = online
            # The desk's plain close runs the busy check on the peer's idle screen.
            peer.capture_checked = AsyncMock(return_value=(True, "ready\n"))
            msg = {"stream_id": "remote-peer:v2-offline", "request_id": "remote-fd-close", "reason": REASON,
                   "expected_generation": target["session_generation"], "_auth_context": {
                       "token_verified": True, "stream_id": "local-peer:front-desk",
                       "session_generation": fd["session_generation"]}}
            if not online:
                # An unreachable host proves neither idle nor gone. The plain desk
                # close is refused before anything is marked closed or queued.
                with pytest.raises(VerbError) as refused:
                    await server._on_close(msg)
                assert refused.value.code == "session_working"
                assert refused.value.extra["fence_cause"] == "host_unreachable"
                assert "force" in str(refused.value) and "operator" in str(refused.value)
                assert (await store.fetch_session("remote-peer", "v2-offline"))["status"] == "open"
                assert await store.get_deferred_reap("remote-peer:v2-offline") is None
                refusal = await store.latest_close_audit("remote-peer:v2-offline")
                assert refusal["disposition"] == "fenced"
                assert refusal["reason"].endswith("[busy_check=skipped]")
                msg = {**msg, "force": True, "request_id": "remote-fd-close-forced"}
            reply = await server._on_close(msg)
            assert reply["type"] == "close.ok", reply
            assert (await store.fetch_session("remote-peer", "v2-offline"))["status"] == "closed"
            assert peer.kills == (1 if online else 0)
            deferred = await store.get_deferred_reap("remote-peer:v2-offline")
            if online:
                assert deferred is None
            else:
                assert reply["reap_status"] == "deferred_host_offline"
                assert deferred["generation"] == target["session_generation"] and deferred["done_at"] is None
            audit = await store.latest_close_audit("remote-peer:v2-offline")
            assert audit["actor_kind"] == "front_desk" and audit["closed_by"] == "local-peer:front-desk"
            rows = await store.lifecycle_authority_audit_rows(limit=20)
            assert any(r["action"] == "manager_close" and r["result"] == "applied"
                       and r["reason"] == REASON for r in rows)
        finally:
            if composite is not None:
                await composite.stop()
            store.stop()
    asyncio.run(run())


def test_fd_custody_and_close_audit_roll_back_with_failed_write(monkeypatch):
    import copy
    import store as store_module
    from store_work_index import _state_conn
    from test_work_unattended import cached
    async def run(env):
        auth = await setup(env)
        await cached(env.store)
        await env.open("other", role="lead")
        await env.store.update_session(HOST, "target", role="lead", assigned_spec_id="spec_demo__item_00",
                                       parent_stream_id=HOST + ":other")
        generation = await env.gen("target")
        before = await env.store.submit(lambda conn: copy.deepcopy(_state_conn(conn)))
        episodes = list(before["_lead_dispositions"]["episodes"].values())
        target_episode, = [e for e in episodes if e["closing_stream_id"] == HOST + ":target"
                           and e["session_generation"] == generation]
        assert target_episode["front_desk_owned"] is False
        original_audit = store_module._insert_close_audit
        def fail_audit(*args):
            raise sqlite3.OperationalError("fixture close-audit write failed")
        monkeypatch.setattr(store_module, "_insert_close_audit", fail_audit)
        with pytest.raises(sqlite3.OperationalError, match="fixture close-audit write failed"):
            await env.store.mark_closed(HOST, "target", closed_at="2026-12-19T16:00:00Z",
                pane_status="pane_dead", expected_generation=generation, close_kind="manager_close", reason=REASON,
                attribution={"actor_kind": "front_desk", "closed_by": FD, "auth_kind": "token_verified",
                             "request_id": "rollback-close"})
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "open"
        after = await env.store.submit(lambda conn: copy.deepcopy(_state_conn(conn)))
        assert after == before
        assert await env.store.latest_close_audit(HOST + ":target") is None
        monkeypatch.setattr(store_module, "_insert_close_audit", original_audit)
        closed = await env.store.mark_closed(HOST, "target", closed_at="2026-12-19T16:00:00Z",
            pane_status="pane_dead", expected_generation=generation, close_kind="manager_close", reason=REASON,
            attribution={"actor_kind": "front_desk", "closed_by": FD, "auth_kind": "token_verified",
                         "request_id": "successful-close"})
        assert closed["status"] == "closed"
        final = await env.store.submit(lambda conn: copy.deepcopy(_state_conn(conn)))
        debts = list(final["_lead_dispositions"]["owed"].values())
        debt, = [e for e in debts if e["closing_stream_id"] == HOST + ":target"
                 and e["session_generation"] == generation]
        assert debt["front_desk_owned"] is True
        assert auth["session_generation"]
    scenario(run)


def test_fd_exception_after_close_records_error_not_false_refusal():
    async def run(env):
        auth = await setup(env, managed=False)
        original = env.sessions._close_locked
        async def close_then_error(*args, **kwargs):
            result = await original(*args, **kwargs)
            assert result.get("closed")
            raise RuntimeError("fixture failure after close")
        env.sessions._close_locked = close_then_error
        with pytest.raises(RuntimeError, match="fixture failure after close"):
            await env.server._on_close(close(auth))
        assert (await env.store.fetch_session(HOST, "target"))["status"] == "closed"
        assert env.tmux.killed == ["target"]
        rows = [r for r in await env.audit() if r["action"] == "manager_close"]
        assert [r["result"] for r in rows] == ["admitted", "error"]
        assert rows[-1]["refusal_code"] == "close_exception"
        assert (await env.store.latest_close_audit(HOST + ":target"))["disposition"] == "closed"
    scenario(run)
