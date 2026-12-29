"""Governed QA on a real Store and send path with a synthetic policy port."""

import asyncio
import copy
import json
import sys
from types import ModuleType

import pytest

import model_routing_qa as qa
from sessions import VerbError
from spawnctl import SpawnCtl
from store_qa import QaError, _adjudicatable
from test_qa_dispatch_counter import LEAD, META, SHA, SPEC, send_msg, state
from uiverbs import UIVerbs

OPERATOR = {"operator_authenticated": True, "credential_id": "fixture", "operator_principal": "operator:fixture"}


class Catalog:
    def resolution_for(self, value):
        return "resolved" if value == SPEC else "zero_matches"

    def canonical_spec_identity(self, value):
        return value if value == SPEC else None

    def read_spec_status(self, value):
        assert value == SPEC
        return "in_progress"


def actor(row):
    return {"stream_id": row["stream_id"], "generation": row["session_generation"]}


def intent(*rows, candidate=SHA):
    return {"version": 1, "complexity": "high", "candidate": candidate, "producers": [actor(row) for row in rows]}


async def assign(store, sessions, comms, name, *, phase=None, provider="codex", **fields):
    row = await store.fetch_session("localhost", name)
    if not row:
        await sessions.open("localhost", name, role="worker", provider=provider, phase=phase)
    else:
        await store.update_session("localhost", name, provider=provider, phase=phase)
    verbs = UIVerbs(store, sessions, comms.spawnctl, specs=Catalog())
    result = await verbs.session_spec_update({
        "action": "assign", "host": "localhost", "session_name": name, "spec_id": SPEC,
        "_auth_context": OPERATOR, **fields,
    })
    return result["session"]


@pytest.fixture
def policy(monkeypatch):
    state = {"mode": "enforce", "revision": 1, "qa_mode": "require",
             "preferred": ("claude", "review-model", "medium"), "calls": []}
    monkeypatch.setattr(qa, "current", lambda _conn: state)
    port = ModuleType("model_routing")

    def check_reviewer(conn, message, target, owner, *, repair):
        provenance = qa.origin(conn, message, owner)
        state["calls"].append((repair, provenance))
        providers = set(provenance["producer_providers"])
        if state["qa_mode"] == "require" and (
                None in providers or target.get("provider") in providers):
            raise VerbError("routing_opposite_required", "required provider separation is unavailable")
        selected = target.get("provider"), target.get("effective_model"), target.get("effective_effort")
        if not repair and selected != state["preferred"]:
            raise VerbError("routing_reviewer_mismatch", "reviewer differs from the current route")
        return {"decision_id": f"fixture-{message['request_id']}-{state['revision']}", "revision": state["revision"]}

    port.check_reviewer = check_reviewer
    monkeypatch.setitem(sys.modules, "model_routing", port)
    return state


async def reviewer_tuple(store, name, provider="claude", model="review-model", effort="medium"):
    return await store.update_session("localhost", name, provider=provider,
                                      effective_model=model, effective_effort=effort)


async def verdict(store, name, commission_id, *, candidate=SHA, authenticated=True, verdict="reject"):
    target = await store.fetch_session("localhost", name)
    report_id = f"verdict-{name}-{commission_id}-{candidate[0]}"
    extras = {"qa_review": {"commission_msg_id": commission_id, "candidate_identity": candidate,
                           "reviewed_scope": "admission", "gate_evidence_digest": "b" * 64}}

    def ingest(conn):
        with conn:
            fields = {"qa_verdict": verdict, "status": "done", "extras": extras,
                      "target_sha": candidate if len(candidate) == 40 else SHA, "report_id": report_id}
            qa.validate_verdict(conn, target, fields,
                                authenticated_generation=target["session_generation"] if authenticated else None)
            # This models the owner's put_report port. The branch's Store is
            # still at the base; combined tests cover Ledger and verdict export.
            conn.execute("""INSERT INTO v2_reports
                (report_id,from_stream_id,msg_id,status,qa_verdict,target_sha,extras,session_generation,created_at,ingested_at)
                VALUES (?,?,0,'done',?,?,?,?,0,'2000-01-01T00:00:00Z')""",
                (report_id, target["stream_id"], verdict, fields["target_sha"], json.dumps(fields["extras"]),
                 target["session_generation"]))
            durable = conn.execute("SELECT * FROM v2_reports WHERE report_id=?", (report_id,)).fetchone()
            if verdict == "reject":
                assert _adjudicatable(conn, durable)
            return dict(durable)
    return await store.submit(ingest)


def test_assign_and_send_include_omitted_producer_and_deduplicate(policy):
    async def run():
        store, sessions, tmux, comms, _, _ = await state()
        try:
            await assign(store, sessions, comms, "lead", provider="claude", coordination_only=True)
            builder = await assign(store, sessions, comms, "builder")
            omitted = await assign(store, sessions, comms, "omitted")
            await reviewer_tuple(store, "qa1")
            frame = send_msg("qa1", routing=intent(builder))
            result = await comms.send(frame)
            assert result["delivery"] == "landed", result
            assert result["model_routing"] == {"decision_id": "fixture-send-qa1-0-1", "revision": 1}
            assert len(policy["calls"]) == 2
            for _, origin in policy["calls"]:
                assert origin["producers"] == [actor(builder), actor(omitted)]
                assert origin["producer_providers"] == ["codex"]

            policy["revision"] = 2
            replay = await comms.send({**frame, "request_id": "different-transport"})
            assert replay["coalesced"] and replay["receipt_id"] == result["receipt_id"]
            assert replay["model_routing"] == result["model_routing"]
            assert len(tmux.pastes) == 1
            with pytest.raises(VerbError) as conflict:
                await comms.send({**frame, "routing": intent(builder, candidate="d" * 40)})
            assert conflict.value.code == "qa_commission_conflict"
            assert len(tmux.pastes) == 1
        finally:
            store.stop()
    asyncio.run(run())


def test_repair_retains_tuple_then_new_cycle_and_new_producer_recheck(policy):
    async def run():
        store, sessions, tmux, comms, _, _ = await state()
        try:
            builder = await assign(store, sessions, comms, "builder")
            await reviewer_tuple(store, "qa1")
            assert (await comms.send(send_msg("qa1", routing=intent(builder))))["delivery"] == "landed"
            with pytest.raises(QaError) as failed:
                await verdict(store, "qa1", 0, authenticated=False)
            assert failed.value.code == "qa_verdict_unauthorized"
            with pytest.raises(QaError) as failed:
                await verdict(store, "qa1", 0, candidate="c" * 40)
            assert failed.value.code == "qa_report_binding_mismatch"
            await verdict(store, "qa1", 0)
            policy.update(revision=2, preferred=("codex", "other-review-model", "high"))
            candidate = "d" * 64
            assert (await comms.send(send_msg("qa1", 1, routing=intent(builder, candidate=candidate))))["delivery"] == "landed"
            assert [repair for repair, _ in policy["calls"]] == [False, False, True, True]
            durable = await verdict(store, "qa1", 1, candidate=candidate)
            assert json.loads(durable["extras"])["qa_review"]["model_routing_revision"] == 2

            await assign(store, sessions, comms, "new-claude-author", provider="claude")
            with pytest.raises(VerbError) as new_author:
                await comms.send(send_msg("qa1", 2, routing=intent(builder, candidate="e" * 40)))
            assert new_author.value.code == "routing_opposite_required"
            policy.update(qa_mode="off")

            def next_cycle(conn):
                with conn:
                    conn.execute("UPDATE v2_qa_surfaces SET cycle=2 WHERE spec_id=?", (SPEC,))
            await store.submit(next_cycle)
            with pytest.raises(VerbError) as new_cycle:
                await comms.send(send_msg("qa1", 3, qa_cycle=2, routing=intent(builder, candidate="f" * 40)))
            assert new_cycle.value.code == "routing_reviewer_mismatch"
            assert policy["calls"][-1][0] is False
            assert len(tmux.pastes) == 2
        finally:
            store.stop()
    asyncio.run(run())


def test_a_different_candidate_supersedes_pending_verdict(policy):
    async def run():
        store, sessions, tmux, comms, _, _ = await state()
        try:
            author = await assign(store, sessions, comms, "builder", provider="claude")
            policy["preferred"] = ("codex", "fixture-review-model", "high")
            for reviewer in ("qa1", "qa2"):
                await reviewer_tuple(store, reviewer, *policy["preferred"])
                sessions.apply_durable(f"localhost:{reviewer}", provider="codex")

            async def observed(*args, **kwargs):
                return True

            comms._submission_evidence = observed
            assert (await comms.send(send_msg("qa1", routing=intent(author))))["delivery"] == "landed"
            candidate = "f" * 40
            assert (await comms.send(send_msg("qa2", routing=intent(author, candidate=candidate))))["delivery"] == "landed"
            assert len(tmux.pastes) == 2
            assert policy["calls"][0][1]["producer_providers"] == ["claude"]
            with pytest.raises(QaError) as stale:
                await verdict(store, "qa1", 0)
            assert stale.value.code == "qa_verdict_stale"
            assert await store.get_report("verdict-qa1-0-a") is None
            await verdict(store, "qa2", 0, candidate=candidate, verdict="accept")
        finally:
            store.stop()
    asyncio.run(run())


def test_independence_remains_required_when_provider_preference_is_off(policy):
    async def run():
        store, sessions, tmux, comms, _, _ = await state()
        try:
            policy["qa_mode"] = "off"
            author = await assign(store, sessions, comms, "qa1", provider="claude")
            await reviewer_tuple(store, "qa1")
            with pytest.raises(VerbError) as same_author:
                await comms.send(send_msg("qa1", routing=intent(author)))
            assert same_author.value.code == "qa_reviewer_is_producer"
            assert not tmux.pastes and not policy["calls"]
        finally:
            store.stop()
    asyncio.run(run())


def test_effect_refuses_assignment_change_during_provider_preflight(policy, monkeypatch):
    async def run():
        store, sessions, tmux, comms, _, _ = await state()
        try:
            builder = await assign(store, sessions, comms, "builder")
            await reviewer_tuple(store, "qa1")
            capture = tmux.capture
            changed = False

            async def mutate(name):
                nonlocal changed
                if not changed:
                    changed = True
                    await assign(store, sessions, comms, "new-author", provider="claude")
                return await capture(name)

            monkeypatch.setattr(tmux, "capture", mutate)
            result = await comms.send(send_msg("qa1", routing=intent(builder)))
            assert result["delivery"] == "not_landed", result
            assert result["reason"] == "qa_producers_changed"
            assert changed and not tmux.pastes
            with pytest.raises(QaError) as stale:
                await verdict(store, "qa1", 0)
            assert stale.value.code == "qa_verdict_stale"
        finally:
            store.stop()
    asyncio.run(run())


def test_spawn_and_handoff_bind_exact_producer_generation(tmp_path):
    from tests.test_model_routing_integration import draft, publish
    from tests.test_spawn_idempotency_key_honoring import _TokenTmux, _native_machine
    async def run():
        store, sessions, _, comms, _, _ = await state()
        tmux = _TokenTmux()
        spawnctl = SpawnCtl(store, sessions, tmux=tmux, specs=Catalog(), machine=_native_machine(tmp_path))
        from tests.test_spec_binding_provenance import _write_spec
        spawnctl.specs.memory_root = tmp_path / "fixture-work"
        _write_spec(spawnctl.specs.memory_root / "work" / "in_progress" / SPEC.removeprefix("spec_"), SPEC)
        try:
            await publish(spawnctl, dict(draft(), qa_mode="require", preferred_provider="codex"))
            owner = await store.fetch_session("localhost", "lead")
            author = await assign(store, sessions, comms, "builder", phase="spec")
            msg = {**send_msg("qa1", routing=intent(author)), "phase": "spec", "role": "qa",
                   "session_name": "reviewer", "request_id": "spawn-reviewer", "parent_stream_id": LEAD,
                   "_auth_context": dict(token_verified=True, stream_id=LEAD, session_generation=owner["session_generation"]),
                   "ready_marker": "READY", "objective": "Review the assigned spec", "spec_id": SPEC}
            msg.pop("text")
            stale = copy.deepcopy(msg)
            stale["session_name"] = "stale"
            stale["request_id"] = "stale-reviewer"
            stale["routing"]["producers"][0]["generation"] = "stale"
            with pytest.raises(VerbError) as failure:
                await spawnctl.spawn(stale, "localhost")
            assert failure.value.code == "qa_producer_unverified"
            assert not tmux.live
            reply = await spawnctl.spawn(msg, "localhost")
            assert reply["type"] == "spawn.ok", reply
            row = await store.fetch_session("localhost", "reviewer")
            successor = {"stream_id": "localhost:successor", "session_generation": "successor-generation", "role": "qa"}

            def check(conn):
                with conn:
                    assert row["provider"] == "claude" and qa.has_review(conn, row["stream_id"], row["session_generation"])
                    handed = qa.handoff_intent(conn, row)
                    assert handed["phase"] == "spec" and handed["routing"] == {**intent(author), "risk": "normal"}
                    qa.record(conn, successor, {"_routing_qa_predecessor": actor(author)})
                    with pytest.raises(QaError) as independent:
                        qa.independent(conn, successor, qa.origin(conn, handed, row))
                    assert independent.value.code == "qa_reviewer_is_producer"
            await store.submit(check)
        finally:
            await asyncio.gather(*tuple(spawnctl._background_spawns), return_exceptions=True)
            store.stop()
    asyncio.run(run())


def test_legacy_snapshot_requires_evidence_and_preserves_recovered_generations(policy):
    async def run():
        store, _, _, _, _, _ = await state()
        try:
            await store.update_session("localhost", "worker", provider="codex")
            owner = await store.fetch_session("localhost", "lead")
            worker = await store.fetch_session("localhost", "worker")
            submission = {**META, "routing": intent(worker), "_auth_context": OPERATOR,
                          "reason": "Verified fixture candidate", "evidence_ref": "c" * 64}

            def migrate(conn):
                with conn:
                    # Model the first startup on a database with pre-existing work.
                    conn.execute("DELETE FROM kv WHERE k='model_routing_qa.snapshot'")
                    qa.snapshot_legacy(conn)
                with pytest.raises(QaError) as readiness:
                    qa.require_legacy_ready(conn)
                assert readiness.value.code == "qa_legacy_unconfirmed"
                with conn:
                    result = qa.attest_legacy(conn, submission, {})
                assert result["producers"] == [actor(owner), actor(worker)]
                assert qa.require_legacy_ready(conn) is None
            await store.submit(migrate)
        finally:
            store.stop()
    asyncio.run(run())


def test_external_packet_needs_candidate_evidence_and_a_verified_producer(policy):
    async def run():
        store, sessions, tmux, comms, _, _ = await state()
        try:
            author = await assign(store, sessions, comms, "builder")
            await sessions.open("localhost", "external", role="worker", provider="codex")
            contributor = await store.fetch_session("localhost", "external")
            await reviewer_tuple(store, "qa1")
            candidate = "a" * 64
            packet = {"watch_id": "fixture-watch", "tag": "fixture-packet",
                      "evidence_ref": "fixture-evidence", "producers": [actor(contributor)]}
            submission = {**META, "routing": intent(author, candidate=candidate), "_auth_context": OPERATOR,
                          "reason": "Verified fixture packet", "evidence_ref": "e" * 64,
                          "external_packets": [packet]}

            def packet_record(conn):
                with conn:
                    conn.execute("""INSERT INTO v2_external_work_packets
                        VALUES (?,?,?,'working',0,0,0,NULL)""", (packet["watch_id"], packet["tag"], SPEC))
                    observation = {"current_packet_ref": packet["tag"], "queue_sha256": candidate,
                                   "evidence_refs": [packet["evidence_ref"]]}
                    conn.execute("""INSERT INTO v2_external_work_records VALUES
                        (?,'fixture-request','fixture-digest','localhost:relay','relay-generation',0,?)""",
                        (packet["watch_id"], json.dumps({"state": {"observation": observation}})))

            await store.submit(packet_record)
            frame = send_msg("qa1", routing=intent(author, candidate=candidate))
            with pytest.raises(VerbError) as unverified:
                await comms.send(frame)
            assert unverified.value.code == "qa_external_producer_unverified"
            assert not tmux.pastes

            def attest(conn):
                wrong = copy.deepcopy(submission)
                wrong["external_packets"][0]["producers"][0]["generation"] = "unknown-generation"
                with pytest.raises(QaError) as invalid, conn:
                    qa.attest_legacy(conn, wrong, {})
                assert invalid.value.code == "qa_external_producer_unverified"
                with conn:
                    result = qa.attest_legacy(conn, submission, {})
                assert result["producers"] == [actor(author), actor(contributor)]

            await store.submit(attest)
            assert (await comms.send(frame))["delivery"] == "landed"
            assert len(tmux.pastes) == 1
        finally:
            store.stop()
    asyncio.run(run())


def test_planner_send_without_reviewer_phase_uses_plan_producers(policy):
    async def run():
        store, sessions, tmux, comms, _, _ = await state()
        try:
            await store.update_session("localhost", "lead", role="planner")
            planner = await assign(store, sessions, comms, "lead", phase="planning")
            await reviewer_tuple(store, "qa1")
            frame = send_msg("qa1", routing=intent(planner))
            result = await comms.send(frame)
            assert result["delivery"] == "landed"
            assert all(origin["work_phase"] == "spec" for _, origin in policy["calls"])
            replay = await comms.send({**frame, "request_id": "fresh-transport"})
            assert replay["coalesced"] and replay["receipt_id"] == result["receipt_id"]
            assert len(tmux.pastes) == 1
        finally:
            store.stop()
    asyncio.run(run())
