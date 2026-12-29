"""Bound primary FD override: switch provider/account, pause and resume recurring rules."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from sessions import VerbError
from window_schedule import WindowSchedule
from test_account_schedule_journey import fixture as account_fixture
from test_qa_dispatch_counter import LEAD, SPEC as LANE_SPEC
from test_recurring_retirement import A, B, C, OTHER, retirement_harness
from test_window_schedule_contract import FakeSpawn, SPEC

REASON = "Move the slot to the second account"
MISSING = object()
# Columns an override switch may change; every other column stays byte-equal.
SWITCH_COLUMNS = {"account", "account_owner_json", "resolved_provider", "resolved_model",
                  "requested_provider", "requested_model", "generation", "updated_at"}
FORBIDDEN = ["name", "every", "at_time", "days", "tz", "effort", "host", "target_host", "role", "phase",
             "visibility", "parent", "spec_id", "spec_ids", "objective", "initial_prompt",
             "self_close_on_completion"]
FORBIDDEN_VALUES = {"name": "Changed", "every": "weekly", "at_time": "09:00", "days": ["mon"], "tz": "UTC",
                    "effort": "high", "host": "fixture-node", "target_host": "fixture-node", "role": "lead",
                    "phase": "build", "visibility": "hidden", "parent": "none", "spec_id": SPEC,
                    "spec_ids": [SPEC], "objective": "Changed", "initial_prompt": "Changed prompt",
                    "self_close_on_completion": False}


class AccountSpawn(FakeSpawn):
    """Admission double with provider/model compatibility and named accounts."""
    MODELS = {"codex": ("gpt-6.1-sol", "gpt-6.2-sol"), "claude": ("claude-opus-5-5", "claude-sonnet-5-5"),
              "cursor": ("composer-2",)}
    ACCOUNTS = {"first", "second", "default"}

    async def admit_schedule(self, msg, local_host, *, admission_name):
        provider = msg.get("provider") or "codex"
        model = msg.get("model") or self.MODELS[provider][0]
        if model not in self.MODELS.get(provider, ()):
            raise VerbError("spawn_model_unsupported", f"unsupported {provider} model: {model}")
        if "account" in msg:
            if provider in {"cursor", "gemini"}:
                raise VerbError(f"{provider}_named_accounts_unsupported", "named accounts unsupported")
            if msg["account"] not in self.ACCOUNTS:
                raise VerbError("account_unknown", "unknown account")
        result = await super().admit_schedule({**msg, "provider": provider, "model": model}, local_host,
                                              admission_name=admission_name)
        if "account" in msg:
            result["account"] = msg["account"]
        return result


@asynccontextmanager
async def fd_harness(tmp_path):
    """B is the bound primary FD; A is its predecessor alias; C and OTHER are ordinary seats."""
    async with retirement_harness(
        tmp_path, PENTACLE_ASSISTANT_REBIND_AUTHORIZED_SPEC_IDS=json.dumps([SPEC]),
    ) as h:
        h.spawn = h.surface.spawnctl = AccountSpawn()
        await h.bind(A, B)
        yield h


async def foreign(h, *, paused=False, closed=True, **values):
    rid = (await h.create(OTHER, **values))["recurring_id"]
    if paused:
        assert (await h.rpc("pause", OTHER, recurring_id=rid))["recurring"]["state"] == "paused"
    if closed:
        await h.store.mark_closed(*OTHER.split(":", 1), closed_at="2026-10-02T00:00:00Z", pane_status="pane_dead")
    return rid


async def overrides(h, rid=None):
    rows = await h.store.submit(lambda conn: [dict(r) for r in conn.execute(
        "SELECT * FROM v2_operation_receipts WHERE verb='schedule.recurring.fd_override' ORDER BY rowid")])
    return [row for row in rows if rid is None or row["target_id"] == rid]


async def occurrences(h):
    return await h.store.submit(lambda conn: [dict(r) for r in conn.execute("SELECT * FROM v2_schedules")])


async def subset(h, rid):
    row = await h.row(rid)
    return await h.store.submit(lambda conn: WindowSchedule._recurring_recovery_subset_tx(conn, row))


def changed(before, after):
    return {key for key in before if before[key] != after[key]}


def payload(values):
    return {key: value for key, value in {"reason": REASON, **values}.items() if value is not MISSING}


@pytest.mark.parametrize("state", ["paused", "active"])
def test_fd_switches_account_on_closed_creator_rule_preserving_state(tmp_path, state):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first", paused=state == "paused")
            before = await h.row(rid)
            request_id = str(uuid.uuid4())
            reply = await h.rpc("update", recurring_id=rid, account="second", reason=REASON, request_id=request_id)
            assert reply["type"] == "schedule.recurring.update.ok", reply
            after = await h.row(rid)
            assert (after["state"], after["account"]) == (state, "second")
            assert changed(before, after) == {"account", "account_owner_json", "generation", "updated_at"}
            assert after["generation"] == before["generation"] + 1
            assert json.loads(after["account_owner_json"]) == {
                "kind": "front_desk", "binding": h.composite.env_config.name, "set_by": B,
                "set_generation": h.rows[B]["session_generation"], "request_id": request_id}
            assert "account_owner_json" not in json.dumps(reply)
            due = datetime.fromisoformat(after["next_fire_at_utc"].replace("Z", "+00:00"))
            assert await h.surface.materialise_due_recurring(now=due) == (0 if state == "paused" else 1)
    asyncio.run(go())


def test_fd_switch_writes_front_desk_owner_and_only_documented_columns(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first", closed=False)
            assert (await h.rpc("run", OTHER, recurring_id=rid))["type"].endswith("run.ok")
            materialised = await occurrences(h)
            await h.store.mark_closed(*OTHER.split(":", 1), closed_at="2026-10-02T00:00:00Z", pane_status="pane_dead")
            before = await h.row(rid)
            reply = await h.rpc("update", recurring_id=rid, provider="claude", account="second",
                                model="claude-opus-5-5", reason=REASON)
            assert reply["type"] == "schedule.recurring.update.ok", reply
            after = await h.row(rid)
            assert changed(before, after) == SWITCH_COLUMNS
            assert (after["resolved_provider"], after["resolved_model"], after["requested_model"]) == (
                "claude", "claude-opus-5-5", "claude-opus-5-5")
            assert (after["requested_effort"], after["resolved_effort"]) == (
                before["requested_effort"], before["resolved_effort"])
            assert json.loads(after["account_owner_json"])["kind"] == "front_desk"
            assert await occurrences(h) == materialised
    asyncio.run(go())


def test_fd_provider_only_switch_on_null_account_rule(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h)
            before = await h.row(rid)
            assert before["account"] is None
            reply = await h.rpc("update", recurring_id=rid, provider="claude", model="claude-opus-5-5", reason=REASON)
            assert reply["type"] == "schedule.recurring.update.ok", reply
            after = await h.row(rid)
            assert (after["account"], after["account_owner_json"], after["resolved_provider"]) == (None, None, "claude")
            assert changed(before, after) <= SWITCH_COLUMNS
    asyncio.run(go())


@pytest.mark.parametrize("values,code", [
    ({"model": "gpt-6.2-sol"}, "override_no_change"),
    ({"provider": "codex", "account": "first"}, "override_no_change"),
    ({"account": "second", "model": "gpt-6.2-sol"}, "model_change_not_required"),
    ({"provider": "claude", "account": "second"}, "model_required"),
    ({"provider": "claude", "account": "second", "model": "gpt-6.2-sol"}, "spawn_model_unsupported"),
    ({"account": "nobody"}, "account_unknown"),
    ({"provider": "cursor", "account": "second", "model": "composer-2"}, "cursor_named_accounts_unsupported"),
    ({"account": "second", "reason": MISSING}, "not_authorized"),
    ({"account": "second", "reason": "   "}, "not_authorized"),
    ({"account": "second", "reason": "x" * 501}, "not_authorized"),
    *[({key: FORBIDDEN_VALUES[key]}, "not_authorized") for key in FORBIDDEN],
    *[({"account": "second", key: value}, "not_authorized") for key, value in (
        ("requested_effort", "high"), ("requested_model", "gpt-6.2-sol"), ("requested_provider", "claude"),
        ("description", "Changed"), ("resolved_model", "gpt-6.2-sol"), ("created_by_stream_id", B))],
    *[({"account": "second", key: FORBIDDEN_VALUES[key]}, "not_authorized") for key in FORBIDDEN],
])
def test_fd_switch_refusals_write_nothing(tmp_path, values, code):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            before = await h.row(rid)
            reply = await h.rpc("update", recurring_id=rid, **payload(values))
            assert reply.get("error_code") == code, reply
            assert await h.row(rid) == before
            assert await overrides(h) == []
    asyncio.run(go())


def test_fd_switch_from_null_to_literal_default_alias_is_a_change(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h)
            reply = await h.rpc("update", recurring_id=rid, account="default", reason=REASON)
            assert reply["type"] == "schedule.recurring.update.ok", reply
            assert (await h.row(rid))["account"] == "default"
    asyncio.run(go())


def test_fd_pauses_foreign_rule_with_reason_and_receipt(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            before = await h.row(rid)
            assert (await h.rpc("pause", recurring_id=rid))["error_code"] == "not_authorized"
            assert await h.row(rid) == before
            request_id = str(uuid.uuid4())
            paused = await h.rpc("pause", recurring_id=rid, reason=REASON, request_id=request_id)
            assert paused["recurring"]["state"] == "paused", paused
            after = await h.row(rid)
            assert changed(before, after) == {"state", "generation", "updated_at"}
            [receipt] = await overrides(h, rid)
            assert (receipt["request_id"], receipt["actor_kind"], receipt["actor_id"], receipt["phase"],
                    receipt["surface"]) == (request_id, "seat", B, "row_committed", "schedule")
            measured = json.loads(receipt["measured_state_json"])
            assert {key: measured[key] for key in (
                "authority", "binding", "actor_generation", "creator", "reason", "action", "outcome",
                "generation_before", "generation_after")} == {
                "authority": "front_desk", "binding": h.composite.env_config.name,
                "actor_generation": h.rows[B]["session_generation"], "creator": OTHER, "reason": REASON,
                "action": "pause", "outcome": "applied",
                "generation_before": before["generation"], "generation_after": after["generation"]}
            assert (measured["before"]["state"], measured["after"]["state"]) == ("active", "paused")
            again = await h.rpc("pause", recurring_id=rid, reason=REASON)
            assert again["recurring"]["state"] == "paused", again
            assert await h.row(rid) == after
            noop = (await overrides(h, rid))[-1]
            assert json.loads(noop["measured_state_json"])["outcome"] == "noop"
            assert (await h.rpc("pause", recurring_id=rid))["error_code"] == "not_authorized"
            assert len(await overrides(h, rid)) == 2
    asyncio.run(go())


def test_fd_resumes_closed_creator_from_now_with_receipts(tmp_path, monkeypatch):
    import window_schedule

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 5, 11, 30, tzinfo=timezone.utc).astimezone(tz)

    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h)
            pause = await h.rpc("pause", recurring_id=rid, reason="Maintenance")
            assert pause["recurring"]["state"] == "paused"
            await h.write_fixture("UPDATE v2_recurring_schedules SET next_fire_at_utc=? WHERE recurring_id=?",
                                  ("2026-12-29T11:30:00.000000Z", rid))
            monkeypatch.setattr(window_schedule, "datetime", Clock)
            now = Clock.now(timezone.utc)
            before = await h.row(rid)
            assert await h.surface.materialise_due_recurring(now=now) == 0
            args = dict(recurring_id=rid, reason="Maintenance finished", request_id=str(uuid.uuid4()),
                        expected_generation=before["generation"])
            result = await h.rpc("resume", **args)
            assert result["type"] == "schedule.recurring.resume.ok", result
            assert "initial_prompt_b64" not in result["recurring"]
            after = await h.row(rid)
            assert changed(before, after) == {"state", "generation", "next_fire_at_utc", "updated_at"}
            assert after["state"] == "active" and after["generation"] == before["generation"] + 1
            assert after["next_fire_at_utc"] == "2027-01-06T11:30:00.000000Z"
            assert await h.rpc("resume", **args) == result
            conflict = await h.rpc("resume", **{**args, "reason": "Different"})
            assert conflict["error_code"] == "request_phase_conflict"
            stale = await h.rpc("resume", **{**args, "request_id": str(uuid.uuid4())})
            assert stale["error_code"] == "generation_conflict"
            await h.rpc("resume", recurring_id=rid, reason="Already active")
            assert await h.row(rid) == after
            records = await overrides(h, rid)
            assert [r["actor_id"] for r in records] == [B, B, B]
            audits = [json.loads(r["measured_state_json"]) for r in records]
            assert [(a["action"], a["reason"], a["outcome"]) for a in audits] == [
                ("pause", "Maintenance", "applied"), ("resume", "Maintenance finished", "applied"),
                ("resume", "Already active", "noop")]
            assert await h.surface.materialise_due_recurring(now=now + timedelta(hours=23)) == 0
            assert await occurrences(h) == [] and h.spawn.calls == []
            assert await h.surface.materialise_due_recurring(now=now + timedelta(days=1)) == 1
            assert len(await occurrences(h)) == 1 and (await h.row(rid))["missed_count"] == before["missed_count"]
    asyncio.run(go())


def test_alias_rule_pause_keeps_retirement_path_and_set_takes_override(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = (await h.create(A))["recurring_id"]
            assert (await h.rpc("pause", recurring_id=rid))["recurring"]["state"] == "paused"
            assert await overrides(h) == []
            before = await h.row(rid)
            assert (await h.rpc("update", recurring_id=rid, name="Changed", reason=REASON))["error_code"] == "not_authorized"
            assert (await h.rpc("resume", recurring_id=rid))["error_code"] == "not_authorized"
            assert (await h.rpc("run", recurring_id=rid))["error_code"] == "not_found"
            assert await h.row(rid) == before
            result = await h.rpc("resume", recurring_id=rid, reason="Restore predecessor review")
            assert result["recurring"]["state"] == "active"
            receipt, = await overrides(h, rid)
            assert json.loads(receipt["measured_state_json"])["action"] == "resume"
    asyncio.run(go())


def test_fd_list_and_get_show_foreign_rule_without_prompt(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first", closed=False)
            own = (await h.create(B))["recurring_id"]
            alias = (await h.create(A))["recurring_id"]
            listed = await h.rpc("list")
            assert {row["recurring_id"] for row in listed["recurring"]} >= {rid, own, alias}
            got = (await h.rpc("get", recurring_id=rid))["recurring"]
            assert got["created_by_stream_id"] == OTHER
            assert "initial_prompt_b64" not in got and got["prompt_preview"]
            for full in (own, alias):
                assert "initial_prompt_b64" in (await h.rpc("get", recurring_id=full))["recurring"]
            assert "initial_prompt_b64" in (await h.rpc("get", OTHER, recurring_id=rid))["recurring"]
            assert "account_owner_json" not in json.dumps([listed, got])
            for seat in (A, C):
                ids = {row["recurring_id"] for row in (await h.rpc("list", seat))["recurring"]}
                assert rid not in ids
                assert (await h.rpc("get", seat, recurring_id=rid))["error_code"] == "not_found"
    asyncio.run(go())


@pytest.mark.parametrize("state", ["active", "paused"])
@pytest.mark.parametrize("verb", ["resume", "delete", "run"])
def test_fd_cannot_resume_without_reason_delete_or_run_foreign_rule(tmp_path, state, verb):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first", paused=state == "paused")
            before = await h.row(rid)
            if verb == "resume":
                for fields in ({}, {"reason": "  "}, {"reason": "x" * 501}):
                    reply = await h.rpc(verb, recurring_id=rid, **fields)
                    assert reply["error_code"] == "not_authorized", reply
            else:
                reply = await h.rpc(verb, recurring_id=rid, reason=REASON)
                assert reply["error_code"] == "not_found", reply
            assert await h.row(rid) == before and await overrides(h, rid) == []
            assert await occurrences(h) == [] and h.spawn.calls == []
    asyncio.run(go())


def test_fd_override_receipt_readable_by_fd_operator_nexus_only(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            request_id = str(uuid.uuid4())
            reply = await h.rpc("update", recurring_id=rid, account="second", reason=REASON, request_id=request_id)
            assert reply["receipt_command"] == f"agent-orch schedule receipt {request_id} --phase row_committed", reply
            read = {"operation_request_id": request_id, "phase": "row_committed"}
            fd = await h.rpc("schedule.receipt", B, **read)
            assert fd["type"] == "schedule.receipt.ok", fd
            receipt = fd["receipt"]
            assert (receipt["verb"], receipt["target_id"]) == ("schedule.recurring.fd_override", rid)
            measured = receipt["measured_state"]
            assert (measured["action"], measured["outcome"], measured["creator"]) == ("set", "applied", OTHER)
            assert (measured["before"]["account"], measured["after"]["account"]) == ("first", "second")
            assert "account_owner" not in json.dumps(receipt) and "set_generation" not in json.dumps(receipt)
            for seat in (A, C):
                assert (await h.rpc("schedule.receipt", seat, **read))["error_code"] == "not_found"
            operator = await h.surface.schedule_receipt({**read, "_auth_context": {
                "operator_authenticated": True, "operator_principal": "operator:fixture"}})
            assert operator["receipt"]["request_id"] == request_id
            await h.write_fixture("UPDATE sessions SET role='nexus' WHERE host='fixture-node' AND session_name='next'")
            assert (await h.rpc("schedule.receipt", C, **read))["type"] == "schedule.receipt.ok"
            await h.bind(B, A)
            assert (await h.rpc("schedule.receipt", B, **read))["error_code"] == "not_found"
            assert (await h.rpc("schedule.receipt", A, **read))["type"] == "schedule.receipt.ok"
    asyncio.run(go())


def test_fd_override_replay_conflict_and_atomicity(tmp_path, monkeypatch):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            request_id = str(uuid.uuid4())
            first = await h.rpc("update", recurring_id=rid, account="second", reason=REASON, request_id=request_id)
            switched = await h.row(rid)
            replay = await h.rpc("update", recurring_id=rid, account="second", reason=REASON, request_id=request_id)
            assert replay["recurring"]["generation"] == first["recurring"]["generation"]
            assert await h.row(rid) == switched and len(await overrides(h)) == 1
            conflict = await h.rpc("update", recurring_id=rid, account="first", reason=REASON, request_id=request_id)
            assert conflict["error_code"] == "request_phase_conflict"
            stale = await h.rpc("update", recurring_id=rid, account="first", reason=REASON,
                                expected_generation=switched["generation"] - 1)
            assert stale["error_code"] == "generation_conflict"
            admit = h.spawn.admit_schedule
            async def racing(msg, local_host, *, admission_name):
                result = await admit(msg, local_host, admission_name=admission_name)
                await h.write_fixture("UPDATE v2_recurring_schedules SET generation=generation+1 WHERE recurring_id=?", (rid,))
                return result
            monkeypatch.setattr(h.spawn, "admit_schedule", racing)
            raced = await h.rpc("update", recurring_id=rid, account="first", reason=REASON)
            assert raced["error_code"] == "generation_conflict"
            monkeypatch.setattr(h.spawn, "admit_schedule", admit)
            settled = await h.row(rid)
            assert settled["account"] == "second"
            insert = WindowSchedule._insert_receipt_tx
            def failing(conn, **fields):
                if fields.get("verb") == "schedule.recurring.fd_override":
                    raise sqlite3.OperationalError("fixture receipt failure")
                return insert(conn, **fields)
            monkeypatch.setattr(WindowSchedule, "_insert_receipt_tx", staticmethod(failing))
            assert (await h.rpc("update", recurring_id=rid, account="first", reason=REASON))["type"].endswith(".error")
            assert (await h.rpc("pause", recurring_id=rid, reason=REASON))["type"].endswith(".error")
            assert await h.row(rid) == settled
            assert len(await overrides(h)) == 1
    asyncio.run(go())


@pytest.mark.parametrize("loss", ["rebind", "revoke"])
@pytest.mark.parametrize("verb", ["update", "pause", "resume"])
def test_lost_proof_between_lookup_and_commit_refuses_override(tmp_path, monkeypatch, verb, loss):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first", paused=verb == "resume")
            before = await h.row(rid)
            reached, release = asyncio.Event(), asyncio.Event()
            original = h.store.front_desk_fence
            request_task = None
            count = 0
            @asynccontextmanager
            async def delayed_fence():
                nonlocal count
                if asyncio.current_task() is request_task:
                    count += 1
                    if count == 2:  # the target read is first; the write transaction is second
                        reached.set()
                        await release.wait()
                async with original():
                    yield
            monkeypatch.setattr(h.store, "front_desk_fence", delayed_fence)
            values = {"account": "second"} if verb == "update" else {}
            request_task = asyncio.create_task(h.rpc(verb, recurring_id=rid, reason=REASON, **values))
            try:
                await asyncio.wait_for(reached.wait(), 2)
                if loss == "rebind":
                    await h.bind(B, C)
                else:
                    await h.write_fixture("INSERT OR REPLACE INTO v2_lifecycle_manager VALUES (1,NULL,NULL,1,1)")
            finally:
                release.set()
            reply = await asyncio.wait_for(request_task, 2)
            assert reply["error_code"] == "not_found", reply
            assert await h.row(rid) == before
            assert await overrides(h) == []
    asyncio.run(go())


@pytest.mark.parametrize("case", ["predecessor", "ordinary", "secondary_only", "legacy_grant", "revoked",
                                  "stale_generation", "secondary_alongside"])
def test_without_bound_primary_proof_no_foreign_access(tmp_path, case):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            before = await h.row(rid)
            actor = {"predecessor": A, "ordinary": C}.get(case, B)
            if case in {"secondary_only", "legacy_grant"}:
                h.store.lifecycle_front_desk = None
            if case == "secondary_only":
                await h.store.recover_assistant_binding(name="secondary", target_stream_id=B)
            if case == "secondary_alongside":
                await h.store.recover_assistant_binding(name="secondary", target_stream_id=C)
                actor = C
            if case == "legacy_grant":
                await h.write_fixture("INSERT OR REPLACE INTO v2_lifecycle_manager VALUES (1,?,?,1,1)",
                                      (B, h.rows[B]["session_generation"]))
            if case == "revoked":
                await h.write_fixture("INSERT OR REPLACE INTO v2_lifecycle_manager VALUES (1,NULL,NULL,1,1)")
            if case == "stale_generation":
                await h.open(B)  # the durable binding still names the previous generation
            for verb, values in (("update", {"account": "second"}), ("pause", {}), ("resume", {}), ("get", {})):
                reply = await h.rpc(verb, actor, recurring_id=rid, reason=REASON, **values)
                assert reply.get("error_code") == "not_found", (verb, reply)
            assert rid not in {row["recurring_id"] for row in (await h.rpc("list", actor))["recurring"]}
            assert await h.row(rid) == before
            assert await overrides(h) == []
    asyncio.run(go())


async def switch_chain(h, rid, switches):
    """Alternate the account, with an override pause and an audited no-op between the first two."""
    for index in range(switches):
        account = "second" if index % 2 == 0 else "first"
        reply = await h.rpc("update", recurring_id=rid, account=account, reason=REASON)
        assert reply["type"] == "schedule.recurring.update.ok", reply
        if index == 0:
            for _ in range(2):
                assert (await h.rpc("pause", recurring_id=rid, reason=REASON))["type"].endswith("pause.ok")


async def fire_once(h, rid):
    operator = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
    row = await h.row(rid)
    if row["state"] == "paused":
        await h.surface.recurring_resume({"_auth_context": operator, "recurring_id": rid})
        row = await h.row(rid)
    due = datetime.fromisoformat(row["next_fire_at_utc"].replace("Z", "+00:00"))
    assert await h.surface.materialise_due_recurring(now=due) == 1
    [occurrence] = [r for r in await occurrences(h) if r["created_by_stream_id"] == OTHER]
    receipt = await h.store.submit(lambda conn: dict(conn.execute(
        "SELECT * FROM v2_operation_receipts WHERE verb='schedule.recurring.materialise' AND target_id=?",
        (occurrence["schedule_id"],)).fetchone()))
    calls = len(h.spawn.calls)
    try:
        await h.surface._fire_schedule(occurrence["schedule_id"])
    except VerbError:
        pass  # the double's child is not a real delivery; the spawn request is what is checked here
    assert len(h.spawn.calls) == calls + 1
    return json.loads(receipt["measured_state_json"])["configured_recovery_explicit_spec_ids"], h.spawn.calls[-1]


@pytest.mark.parametrize("switches", [2, 33])
def test_provenance_survives_aba_and_33_switch_chain_through_dispatch(tmp_path, switches):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            assert await subset(h, rid) == [SPEC]
            await switch_chain(h, rid, switches)
            assert len(await overrides(h, rid)) == switches + 2
            assert await subset(h, rid) == [SPEC]
            materialised, spawned = await fire_once(h, rid)
            assert materialised == [SPEC]
            assert spawned["_auth_context"]["configured_recovery_explicit_spec_ids"] == [SPEC]
            assert spawned["account"] == ("second" if switches % 2 else "first")
    asyncio.run(go())


@pytest.mark.parametrize("switches", [2, 33])
def test_inherited_tags_are_never_promoted_by_override(tmp_path, switches):
    async def go():
        async with fd_harness(tmp_path) as h:
            created = await h.rpc(
                "create", OTHER, name="Inherited fixture", every="daily", at_time="11:30", tz="UTC",
                provider="codex", model="gpt-6.1-sol", effort="medium", account="first", parent="none",
                target_host="fixture-node", initial_prompt="Private fixture prompt", objective="Inherited fixture")
            rid = created["recurring"]["recurring_id"]
            assert json.loads((await h.row(rid))["owner_spec_ids_json"]) == [SPEC]
            assert await subset(h, rid) == []
            await switch_chain(h, rid, switches)
            assert await subset(h, rid) == []
            materialised, spawned = await fire_once(h, rid)
            assert materialised == [] and spawned["_auth_context"]["configured_recovery_explicit_spec_ids"] == []
    asyncio.run(go())


async def damage_receipt(h, rid, damage):
    rows = await overrides(h, rid)
    sets = [r for r in rows if json.loads(r["measured_state_json"])["action"] == "set"]
    past = "2000-01-01T00:00:00.000000Z"
    def op(conn):
        if damage == "tampered_link":
            measured = json.loads(sets[-1]["measured_state_json"])
            measured["prior_template_sha256"] = "0" * 64
            conn.execute("UPDATE v2_operation_receipts SET measured_state_json=? WHERE receipt_id=?",
                         (json.dumps(measured), sets[-1]["receipt_id"]))
        elif damage == "missing_link":
            conn.execute("DELETE FROM v2_operation_receipts WHERE receipt_id=?", (sets[0]["receipt_id"],))
        elif damage == "expired_link":
            conn.execute("UPDATE v2_operation_receipts SET retain_until=? WHERE receipt_id=?",
                         (past, sets[0]["receipt_id"]))
        elif damage == "missing_root":
            conn.execute("DELETE FROM v2_operation_receipts WHERE verb='schedule.recurring.create' AND target_id=?", (rid,))
        elif damage == "expired_root":
            conn.execute("UPDATE v2_operation_receipts SET retain_until=? "
                         "WHERE verb='schedule.recurring.create' AND target_id=?", (past, rid))
        elif damage == "mismatched_root":
            root = conn.execute("SELECT receipt_id,measured_state_json FROM v2_operation_receipts "
                                "WHERE verb='schedule.recurring.create' AND target_id=?", (rid,)).fetchone()
            measured = json.loads(root[1])
            measured["configured_recovery_template_sha256"] = "1" * 64
            conn.execute("UPDATE v2_operation_receipts SET measured_state_json=? WHERE receipt_id=?",
                         (json.dumps(measured), root[0]))
        elif damage == "ascending_link":
            # A link citing a later receipt is never followed.
            measured = json.loads(sets[0]["measured_state_json"])
            measured["prior_proof_request_id"] = sets[-1]["request_id"]
            conn.execute("UPDATE v2_operation_receipts SET measured_state_json=? WHERE receipt_id=?",
                         (json.dumps(measured), sets[0]["receipt_id"]))
        conn.commit()
    await h.store.submit(op)


@pytest.mark.parametrize("damage", ["tampered_link", "missing_link", "expired_link", "missing_root",
                                    "expired_root", "mismatched_root", "ascending_link"])
def test_broken_provenance_chain_proves_nothing(tmp_path, damage):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            await switch_chain(h, rid, 2)
            await damage_receipt(h, rid, damage)
            assert await subset(h, rid) == []
            materialised, spawned = await fire_once(h, rid)
            assert materialised == [] and spawned["_auth_context"]["configured_recovery_explicit_spec_ids"] == []
    asyncio.run(go())


@pytest.mark.parametrize("prior", ["", None, "not-a-digest", "0" * 63])
def test_round_trip_with_invalid_prior_digest_proves_nothing(tmp_path, prior):
    """A null-account Codex -> Claude -> Codex round trip restores the original template digest,
    so a link's prior digest must itself be valid rather than fall back to the current one."""
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h)
            for provider, model in (("claude", "claude-opus-5-5"), ("codex", "gpt-6.1-sol")):
                reply = await h.rpc("update", recurring_id=rid, provider=provider, model=model, reason=REASON)
                assert reply["type"] == "schedule.recurring.update.ok", reply
            assert await subset(h, rid) == [SPEC]  # the intact round trip keeps its proof
            first = (await overrides(h, rid))[0]
            measured = json.loads(first["measured_state_json"])
            measured["prior_template_sha256"] = prior
            await h.write_fixture("UPDATE v2_operation_receipts SET measured_state_json=? WHERE receipt_id=?",
                                  (json.dumps(measured), first["receipt_id"]))
            assert await subset(h, rid) == []
            materialised, spawned = await fire_once(h, rid)
            assert materialised == [] and spawned["_auth_context"]["configured_recovery_explicit_spec_ids"] == []
    asyncio.run(go())


def test_authority_decisions_read_inside_one_transaction(tmp_path, monkeypatch):
    import store_lifecycle_authority as authority
    seen = []
    principal = authority.front_desk_principal
    def recording(conn, front_desk):
        seen.append(conn.in_transaction)
        return principal(conn, front_desk)
    monkeypatch.setattr(authority, "front_desk_principal", recording)
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first")
            request_id = str(uuid.uuid4())
            seen.clear()
            assert (await h.rpc("update", recurring_id=rid, account="second", reason=REASON,
                                request_id=request_id))["type"].endswith("update.ok")
            assert (await h.rpc("list"))["type"].endswith("list.ok")
            assert (await h.rpc("get", recurring_id=rid))["type"].endswith("get.ok")
            read = await h.rpc("schedule.receipt", operation_request_id=request_id, phase="row_committed")
            assert read["type"] == "schedule.receipt.ok", read
            await fire_once(h, rid)
            assert len(seen) >= 6 and all(seen), seen
    asyncio.run(go())


def test_creator_update_after_override_resets_chain(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await foreign(h, account="first", closed=False)
            await switch_chain(h, rid, 2)
            edited = await h.rpc("update", OTHER, recurring_id=rid, initial_prompt="Edited fixture prompt")
            assert edited["type"] == "schedule.recurring.update.ok", edited
            await damage_receipt(h, rid, "tampered_link")
            assert await subset(h, rid) == [SPEC]
    asyncio.run(go())


# --- Dispatch through the real account runtime and launch boundary ---

FD_A, FD_B = "localhost:fd-a", "localhost:fd-b"


class FrontDesk:
    async def open(self, actor):
        row = await self.store.open_session(*actor.split(":", 1), provider="codex", role="assistant",
                                            visibility="default", pane_status="pane_alive",
                                            effective_model="gpt-6.2-sol", effective_effort="high",
                                            token_hash=hashlib.sha256(actor.encode()).hexdigest(),
                                            token_hash_version="sha256:v1")
        self.generations[actor] = row["session_generation"]
        return row

    def msg(self, actor, verb, **values):
        return {"type": verb, "request_id": str(uuid.uuid4()), "from_stream_id": actor, "_auth_context": {
            "token_verified": True, "stream_id": actor, "session_generation": self.generations[actor]}, **values}

    async def rebind(self, actor, target):
        from test_assistant_hot_rebind import record_handoff_proof
        current = await self.composite.load_binding()
        await record_handoff_proof(self.store, target, actor)
        return await self.composite.rebind({"request_id": str(uuid.uuid4()), "expected_revision": current["revision"],
                                            "target_stream_id": target}, actor_stream_id=target)


async def front_desk(store, sessions):
    fd = FrontDesk()
    fd.store, fd.generations = store, {}
    for actor in (FD_A, FD_B):
        await fd.open(actor)
    fd.composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env({
        "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
        "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "localhost:assistant",
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": FD_A,
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": fd.generations[FD_A],
    }))
    sessions.assistant.front_desk = fd.composite
    await fd.composite.load_binding()
    return fd


async def journey(tmp_path):
    store, runtime, pane, ctl, surface, message = await account_fixture(
        tmp_path, aliases=("primary", "spare", "third"), launch_alias="third")
    fd = await front_desk(store, surface.sessions)
    created = await surface.recurring_create(message(
        "schedule.recurring.create", name="switched-rule", every="daily", at_time="00:00", timezone="UTC",
        parent="none", target_host="localhost", provider="codex", account="spare", model="gpt-6.2-sol",
        effort="high", spec_ids=[LANE_SPEC], initial_prompt="native user prompt", objective="Switched rule journey"))
    return store, runtime, pane, ctl, surface, fd, created["recurring"]["recurring_id"]


async def due_occurrence(store, surface, rid):
    due = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
    def op(conn):
        conn.execute("UPDATE v2_recurring_schedules SET next_fire_at_utc=? WHERE recurring_id=?",
                     (due.isoformat().replace("+00:00", ".000000Z"), rid))
        conn.commit()
    await store.submit(op)
    assert await surface.materialise_due_recurring(now=due) == 1
    rows = await store.submit(lambda conn: [dict(r) for r in conn.execute("SELECT * FROM v2_schedules")])
    assert len(rows) == 1
    return rows[0]


async def outcome(store, schedule_id):
    return await store.submit(lambda conn: (
        dict(conn.execute("SELECT * FROM v2_schedules WHERE schedule_id=?", (schedule_id,)).fetchone()),
        [dict(r) for r in conn.execute("SELECT * FROM v2_schedule_dispatches WHERE schedule_id=?", (schedule_id,))]))


async def stop(store, ctl):
    for task in tuple(ctl._background_spawns):
        task.cancel()
    await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
    store.stop()


@pytest.mark.parametrize("rebind", ["A_to_B", "same_stream_new_gen"])
def test_switched_rule_dispatches_on_selected_alias_after_fd_rebind(tmp_path, rebind):
    async def run():
        store, runtime, pane, ctl, surface, fd, rid = await journey(tmp_path)
        try:
            await store.mark_closed("localhost", "lead", closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead")
            switched = await surface.recurring_update(fd.msg(FD_A, "schedule.recurring.update", recurring_id=rid,
                                                             account="third", reason=REASON))
            assert switched["recurring"]["account"] == "third"
            if rebind == "A_to_B":
                await fd.rebind(FD_A, FD_B)
            else:
                await fd.open(FD_A)
                await store.recover_assistant_binding(name=fd.composite.env_config.name, target_stream_id=FD_A)
            occurrence = await due_occurrence(store, surface, rid)
            assert occurrence["account"] == "third"
            assert json.loads(occurrence["account_owner_json"])["kind"] == "front_desk"
            assert (occurrence["resolved_provider"], occurrence["resolved_model"]) == ("codex", "gpt-6.2-sol")
            await surface._fire_schedule(occurrence["schedule_id"])
            row, dispatches = await outcome(store, occurrence["schedule_id"])
            children = [r for r in await store.list_sessions() if (r.get("account_binding") or {}).get("alias")]
            assert pane.launches == 1
            assert [child["account_binding"]["alias"] for child in children] == ["third"]
            assert (await runtime.run(lambda a: a.defaults()))[0]["alias"] == "primary"
            assert row["state"] == "fired", row
            assert [(d["phase"], d["prompt_delivery_status"]) for d in dispatches] == [("spawn_delivered", "delivered")]
            assert dispatches[0]["child_stream_id"] == f"{children[0]['host']}:{children[0]['session_name']}"
        finally:
            await stop(store, ctl)
    asyncio.run(run())


@pytest.mark.parametrize("loss", ["revoked", "closed_primary", "retired", "legacy_only", "secondary_only"])
def test_switched_rule_without_bound_primary_fails_without_spawn(tmp_path, loss):
    async def run():
        store, runtime, pane, ctl, surface, fd, rid = await journey(tmp_path)
        try:
            await surface.recurring_update(fd.msg(FD_A, "schedule.recurring.update", recurring_id=rid,
                                                  account="third", reason=REASON))
            occurrence = await due_occurrence(store, surface, rid)
            def write(sql, args=()):
                async def go():
                    await store.submit(lambda conn: (conn.execute(sql, args), conn.commit()))
                return go()
            if loss == "revoked":
                await write("INSERT OR REPLACE INTO v2_lifecycle_manager VALUES (1,NULL,NULL,1,1)")
            elif loss == "closed_primary":
                await store.mark_closed("localhost", "fd-a", closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead")
            elif loss == "retired":
                await write("INSERT INTO v2_host_transfer_retirements VALUES (?,?,?,?)",
                            (FD_A, fd.generations[FD_A], "fixture-retirement", 1.0))
            else:
                store.lifecycle_front_desk = None
                if loss == "legacy_only":
                    await write("INSERT OR REPLACE INTO v2_lifecycle_manager VALUES (1,?,?,1,1)",
                                (FD_A, fd.generations[FD_A]))
                else:
                    await store.recover_assistant_binding(name="secondary", target_stream_id=FD_A)
            with pytest.raises(VerbError) as refused:
                await surface._fire_schedule(occurrence["schedule_id"])
            assert refused.value.extra["spawn"]["error_code"] == "stale_owner_generation"
            row, _ = await outcome(store, occurrence["schedule_id"])
            assert row["state"] == "failed" and pane.launches == 0
        finally:
            await stop(store, ctl)
    asyncio.run(run())


def test_seat_owner_after_creator_close_fails_stale_owner_generation(tmp_path):
    """Control: today's seat-owned account rule dies with its creating seat."""
    async def run():
        store, runtime, pane, ctl, surface, fd, rid = await journey(tmp_path)
        try:
            occurrence = await due_occurrence(store, surface, rid)
            await store.mark_closed("localhost", "lead", closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead")
            with pytest.raises(VerbError) as refused:
                await surface._fire_schedule(occurrence["schedule_id"])
            assert refused.value.extra["spawn"]["error_code"] == "stale_owner_generation"
            assert pane.launches == 0
        finally:
            await stop(store, ctl)
    asyncio.run(run())


def test_assistant_parent_unbound_before_materialisation_is_missed(tmp_path):
    """Control: an unbound assistant parent stays a missed occurrence, not an authority failure."""
    async def run():
        store, runtime, pane, ctl, surface, fd, rid = await journey(tmp_path)
        try:
            await store.submit(lambda conn: (conn.execute(
                "UPDATE v2_recurring_schedules SET parent_mode='assistant' WHERE recurring_id=?", (rid,)), conn.commit()))
            due = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
            await store.submit(lambda conn: (conn.execute(
                "UPDATE v2_recurring_schedules SET next_fire_at_utc=? WHERE recurring_id=?",
                (due.isoformat().replace("+00:00", ".000000Z"), rid)), conn.commit()))
            assert await surface.materialise_due_recurring(now=due) == 1  # due, then recorded as missed
            row = await store.submit(lambda conn: dict(conn.execute(
                "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", (rid,)).fetchone()))
            assert row["last_missed_reason"] == "parent_unbound"
            assert await store.submit(lambda conn: conn.execute("SELECT COUNT(*) FROM v2_schedules").fetchone()[0]) == 0
        finally:
            await stop(store, ctl)
    asyncio.run(run())
