"""Authenticated schedule snapshot and lifecycle transport contract."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from _shared import operator_auth
from server import Server
from main import assemble_server


CREDENTIAL_ID = "00000000-0000-4000-8000-000000000001"


def _trust(client_kind: str = "pentacle") -> operator_auth.ConnectionTrust:
    return operator_auth.ConnectionTrust(
        transport="v2",
        credential_id=CREDENTIAL_ID,
        client_kind=client_kind,
        operator_trusted=True,
    )


class Inventory:
    def __init__(self) -> None:
        self.schema_health = "ok"
        self.calls = 0

    async def schedule_inventory(self, _reader=None) -> list[dict[str, Any]]:
        self.calls += 1
        return [{
            "schedule_id": "sched-visible",
            "state": "pending",
            "prompt_preview": "trusted preview",
            "created_by_stream_id": "hosta:owner",
        }]


class AcceptingRegistry:
    def verify(
        self, credential_id: str, client_kind: str, _nonce: str, _proof: str,
    ) -> operator_auth.ConnectionTrust:
        assert credential_id == CREDENTIAL_ID
        assert client_kind == "pentacle"
        return _trust()


def _authenticated_hello(server: Server, websocket: object) -> dict[str, Any]:
    nonce, expires_at = operator_auth.new_nonce()
    server._operator_challenges[websocket] = (nonce, expires_at)
    return {
        "type": "hello",
        "client": "pentacle",
        "_client_websocket": websocket,
        "auth_v2": {
            "scheme": operator_auth.AUTH_SCHEME,
            "credential_id": CREDENTIAL_ID,
            "proof": operator_auth.encode_b64url(b"p" * operator_auth.AUTH_PROOF_BYTES),
        },
    }


def test_authenticated_hello_reseeds_schedule_snapshot_on_reconnect() -> None:
    async def go() -> None:
        server = assemble_server()
        inventory = Inventory()
        server.window_schedule = inventory
        server.operator_credential_registry = AcceptingRegistry()

        first = object()
        first_snapshot = (await server._on_hello(_authenticated_hello(server, first)))[1]
        second = object()
        second_snapshot = (await server._on_hello(_authenticated_hello(server, second)))[1]

        assert first_snapshot["schedules"] == second_snapshot["schedules"]
        assert first_snapshot["schedules"][0]["prompt_preview"] == "trusted preview"
        assert inventory.calls == 2

    asyncio.run(go())


@pytest.mark.parametrize("connection_kind", ["authless", "token_client", "peer"])
def test_hello_schedule_snapshot_is_default_deny(connection_kind: str) -> None:
    async def go() -> None:
        server = assemble_server()
        inventory = Inventory()
        server.window_schedule = inventory
        websocket = object()
        if connection_kind == "token_client":
            server._client_authenticated_streams[websocket] = "hosta:seat"
            server._client_identities[websocket] = "public-client"
        elif connection_kind == "peer":
            server._connection_trust[websocket] = _trust("public-client")

        replies = await server._on_hello({
            "type": "hello",
            "client": "public-client" if connection_kind != "authless" else "",
            "_client_websocket": websocket,
        })

        assert replies == [{"type": "hello.error", "error_code": "authentication_required"}]
        assert all("schedules" not in frame for frame in replies)
        assert inventory.calls == 0

    asyncio.run(go())


@pytest.mark.parametrize("frame_type", ["schedule.inventory", "schedule.lifecycle"])
def test_registered_broadcast_recipient_gets_schedule_frames_only_after_operator_auth(
    frame_type: str,
) -> None:
    async def go() -> None:
        server = assemble_server()
        pre_hello = object()
        token_cli = object()
        peer = object()
        trusted = object()
        # Broadcast registration precedes hello. Keep all four in the same
        # subscription shape so the trust bit in grouping is exercised.
        server._clients = [pre_hello, token_cli, peer, trusted]  # type: ignore[assignment]
        server._client_authenticated_streams[token_cli] = "hosta:seat"
        server._connection_trust[peer] = _trust("public-client")
        server._connection_trust[trusted] = _trust()
        sent: list[tuple[object, str, dict[str, Any]]] = []

        def enqueue(websocket: object, emitted_type: str, encoded: str) -> bool:
            sent.append((websocket, emitted_type, json.loads(encoded)))
            return True

        server._enqueue = enqueue  # type: ignore[method-assign]
        payload = {
            "type": frame_type,
            "schedules": [{"schedule_id": "example-schedule"}],
            "schedule": {"schedule_id": "example-schedule", "prompt_preview": "placeholder"},
        }
        await server.broadcast(payload)

        assert [(websocket, emitted_type) for websocket, emitted_type, _ in sent] == [
            (trusted, frame_type),
        ]

    asyncio.run(go())


# ---- chat answers that guard one dependent scheduled start (spec_pentacle__chat_answer_dependency_2026_12) ----

import question_guard_support as qg  # noqa: E402
from sessions import VerbError  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


async def _held_and_due(s, question_id, *, seconds_ago=120, **extra):
    reply = await qg.insert_schedule(s.surface, question_id, **extra)
    assert reply["type"] == "schedule.insert.ok", reply
    await qg.make_overdue(s.store, reply["schedule"]["schedule_id"], seconds_ago=seconds_ago)
    return reply


def test_before_card_replay_relays_prose_and_permits_one_start(tmp_path) -> None:
    """Journey 1: the operator answers in chat; the card clears; one start follows."""
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            qid = question["question_id"]
            guarded = await _held_and_due(s, qid, question_permit_value="approve")
            sid = guarded["schedule"]["schedule_id"]
            digest = qg.action_sha(guarded)
            assert digest and guarded["schedule"]["question_guard"]["question_id"] == qid
            unrelated = await _held_and_due(s, None, objective="Unrelated work", seconds_ago=60)
            await qg.one_due_pass(s.surface)
            # Unrelated work completes while the question waits; the guarded start does not.
            assert qg.fired(s.spawn) == [f"schedule:{unrelated['schedule']['schedule_id']}:1"]
            assert (await qg.schedule_row(s.store, sid))["state"] == "pending"
            assert await qg.dispatch_count(s.store, sid) == 0

            source = await qg.seed_operator_message(s.store, qg.BEFORE_CARD_TEXT, request_id=qg.BEFORE_CARD_SOURCE)
            answered = await qg.relay_answer(s.notify, qid, text=qg.BEFORE_CARD_TEXT, source=source)
            assert answered["type"] == "prompt.answer.ok", answered
            card = await qg.question_state(s.notify, qid)
            assert card["state"] == "answered"
            assert card["answer"]["custom_text"] == qg.BEFORE_CARD_TEXT
            assert card["answer"]["source"]["message_id"] == qg.BEFORE_CARD_SOURCE
            # Reconnected clients see no open card for it.
            snapshot = await s.notify.snapshot_notifications()
            assert question["notification_id"] not in [n["notification_id"] for n in snapshot]
            listed = await s.notify.notification({"type": "notification.list", "request_id": "after",
                                                  "notification_ids": [question["notification_id"]]})
            assert listed["notifications"][0]["state"] != "open"
            # Prose alone grants nothing.
            await qg.one_due_pass(s.surface)
            assert (await qg.schedule_row(s.store, sid))["state"] == "pending"

            permit = await qg.disposition(s.notify, qid, source=source, action_sha256=digest, decision="permit",
                                          reason="Approves this build with Our and Sai Claude; the requesting "
                                                 "chat stays advisor and final reviewer")
            assert permit["type"] == "prompt.disposition.ok", permit
            replay = await qg.disposition(s.notify, qid, source=source, action_sha256=digest, decision="permit",
                                          reason="Approves this build with Our and Sai Claude; the requesting "
                                                 "chat stays advisor and final reviewer")
            assert replay["receipt"] == permit["receipt"]
            await qg.one_due_pass(s.surface)
            await qg.one_due_pass(s.surface)
            assert qg.fired(s.spawn).count(f"schedule:{sid}:1") == 1
            assert (await qg.schedule_row(s.store, sid))["state"] == "fired"
    _run(go())


def test_nine_held_rows_do_not_starve_one_unrelated_due_row(tmp_path) -> None:
    """Journey 4: held rows are filtered before the eight-row due limit."""
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            held = []
            for index in range(9):
                question = await qg.seed_question(s.notify)
                held.append(await _held_and_due(s, question["question_id"], seconds_ago=600 - index,
                                                question_permit_value="approve",
                                                objective=f"Held start {index}"))
            unrelated = await _held_and_due(s, None, objective="Unrelated due work", seconds_ago=30)
            await qg.one_due_pass(s.surface)
            assert qg.fired(s.spawn) == [f"schedule:{unrelated['schedule']['schedule_id']}:1"]
            for reply in held:
                sid = reply["schedule"]["schedule_id"]
                row = await qg.schedule_row(s.store, sid)
                assert row["state"] == "pending" and row["generation"] == 1
                assert await qg.dispatch_count(s.store, sid) == 0
    _run(go())


def test_manual_run_of_a_held_start_defers_without_an_attempt(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            reply = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = reply["schedule"]["schedule_id"]
            run = {"type": "schedule.run", "request_id": str(qg.uuid.uuid4()), "schedule_id": sid,
                   "from_stream_id": qg.OWNER, "_auth_context": qg.auth(qg.OWNER)}
            deferred = await s.surface.schedule_run(run)
            assert deferred["type"] == "schedule.run.deferred" and deferred["state"] == "pending"
            assert deferred["error_code"] == "question_pending" and deferred["reasons"] == ["question_pending"]
            row = await qg.schedule_row(s.store, sid)
            assert row["state"] == "pending" and row["generation"] == 1
            # Stored held since insert: the reasons did not change, so the owner hears nothing.
            assert row["last_error_code"] == "question_pending" and s.surface.comms.calls == []
            assert await qg.dispatch_count(s.store, sid) == 0 and s.spawn.calls == []
    _run(go())


@pytest.mark.parametrize("ending", ["decline", "cancel", "dismiss", "expire", "snooze"])
def test_refusal_cancel_skip_expiry_and_snooze_never_release(tmp_path, ending) -> None:
    """Journey 2: only a permitting decision releases the bound start."""
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            qid = question["question_id"]
            reply = await _held_and_due(s, qid, question_permit_value="approve")
            sid = reply["schedule"]["schedule_id"]
            if ending == "decline":
                assert (await qg.card_answer(s.notify, question, "decline"))["type"] == "notification.resolve.ok"
            elif ending == "cancel":
                cancelled = await s.notify.prompt({"type": "prompt.cancel", "request_id": "cancel",
                                                   "question_id": qid, "_auth_context": qg.relay_auth()})
                assert cancelled["type"] == "prompt.cancel.ok", cancelled
            elif ending == "dismiss":
                dismissed = await s.notify.notification({
                    "type": "notification.resolve", "request_id": "dismiss",
                    "notification_id": question["notification_id"], "action_kind": "resolved",
                    "_auth_context": dict(qg.OPERATOR_AUTH)})
                assert dismissed["type"] == "notification.resolve.ok", dismissed
            elif ending == "expire":
                await s.notify._db.call("expire_open_questions_for_producer", qg.OWNER)
            else:
                snoozed = await s.notify.prompt({"type": "prompt.snooze", "request_id": "snooze",
                                                 "question_id": qid,
                                                 "until": qg.iso(qg.datetime.now(qg.timezone.utc) + qg.timedelta(minutes=30)),
                                                 "_auth_context": dict(qg.OPERATOR_AUTH)})
                assert snoozed["type"].startswith("prompt.snooze"), snoozed
            await qg.one_due_pass(s.surface)
            await qg.one_due_pass(s.surface)
            assert s.spawn.calls == []
            assert await qg.dispatch_count(s.store, sid) == 0
            row = await qg.schedule_row(s.store, sid)
            assert row["state"] == ("pending" if ending == "snooze" else "cancelled")
    _run(go())


def test_qualified_prose_keeps_conditions_and_needs_a_matching_disposition(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            qid = question["question_id"]
            reply = await _held_and_due(s, qid, question_permit_value="approve")
            sid, digest = reply["schedule"]["schedule_id"], qg.action_sha(reply)
            body = "approve, but only after the lane lands"
            source = await qg.seed_operator_message(s.store, body)
            assert (await qg.relay_answer(s.notify, qid, text=body, source=source))["type"] == "prompt.answer.ok"
            answer = (await qg.question_state(s.notify, qid))["answer"]
            assert answer["custom_text"] == body and answer["source"]["body"] == body
            # Mismatched digest, wrong actor and a selection-only claim are refused.
            wrong = await qg.disposition(s.notify, qid, source=source, action_sha256="0" * 64, decision="permit")
            assert wrong["type"] == "prompt.error" and wrong["error"] == "disposition_mismatch"
            stranger = await qg.disposition(s.notify, qid, source=source, action_sha256=digest,
                                            decision="permit", stream_id="hosta:participant")
            assert stranger["error"] == "question_unauthorized"
            other_source = await qg.seed_operator_message(s.store, body)
            mismatched = await qg.disposition(s.notify, qid, source=other_source, action_sha256=digest,
                                              decision="permit")
            assert mismatched["error"] == "disposition_mismatch"
            # Condition unmet: the owner denies; the denial is final for this action.
            deny = await qg.disposition(s.notify, qid, source=source, action_sha256=digest, decision="deny",
                                        reason="the lane has not landed")
            assert deny["type"] == "prompt.disposition.ok"
            conflict = await qg.disposition(s.notify, qid, source=source, action_sha256=digest, decision="permit")
            assert conflict["error"] == "disposition_conflict"
            await qg.one_due_pass(s.surface)
            assert s.spawn.calls == [] and (await qg.schedule_row(s.store, sid))["state"] == "cancelled"
            # One narrower successor may bind under the same question and source, and needs its own permit.
            successor = await _held_and_due(s, qid, objective="Narrower start after the lane lands")
            assert successor["schedule"]["question_guard"]["predecessor_action_sha256"] == digest
            with pytest.raises(VerbError) as second:
                await _held_and_due(s, qid, objective="A third action")
            assert second.value.code == "question_guard_conflict"
            await qg.one_due_pass(s.surface)
            assert s.spawn.calls == []
            met = await qg.disposition(s.notify, qid, source=source, action_sha256=qg.action_sha(successor),
                                       decision="permit", reason="the lane has landed")
            assert met["type"] == "prompt.disposition.ok"
            await qg.one_due_pass(s.surface)
            assert qg.fired(s.spawn) == [f"schedule:{successor['schedule']['schedule_id']}:1"]
    _run(go())


def test_restart_and_lost_notification_reconcile_from_the_answer_store(tmp_path) -> None:
    """Journey 4: the decision is refreshed from durable records after a lost wake or restart."""
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            reply = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = reply["schedule"]["schedule_id"]
            # The card is answered while the guard hook is not wired (a lost notification).
            guard, s.notify.question_guard = s.notify.question_guard if hasattr(s.notify, "question_guard") else None, None
            assert (await qg.card_answer(s.notify, question, "approve"))["type"] == "notification.resolve.ok"
            s.notify.question_guard = guard
            restarted = qg.WindowSchedule(s.store, qg.FakeSessions(), qg.FakeComms(), s.spawn, local_host="hosta")
            restarted.mark_store_ready()
            restarted.question_guard = guard
            await qg.one_due_pass(restarted)
            await qg.one_due_pass(restarted)
            assert qg.fired(s.spawn) == [f"schedule:{sid}:1"]
    _run(go())


def test_binding_is_part_of_schedule_idempotency(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            other = await qg.seed_question(s.notify)
            message = qg.schedule_message(question["question_id"], question_permit_value="approve")
            first = await s.surface.schedule_insert(dict(message))
            again = await s.surface.schedule_insert(dict(message))
            assert again["schedule"]["schedule_id"] == first["schedule"]["schedule_id"]
            changed = {**message, "question_id": other["question_id"]}
            with pytest.raises(VerbError):
                await s.surface.schedule_insert(changed)
            # The same logical action cannot be bound twice to one question.
            with pytest.raises(VerbError) as twice:
                await s.surface.schedule_insert(qg.schedule_message(question["question_id"],
                                                                    question_permit_value="approve"))
            assert twice.value.code == "question_guard_conflict"
            # Guards bind only to a known open question owned by the scheduling seat.
            with pytest.raises(VerbError) as unknown:
                await qg.insert_schedule(s.surface, "q-missing", question_permit_value="approve")
            assert unknown.value.code == "question_guard_invalid"
            foreign = await qg.seed_question(s.notify, producer="hosta:participant")
            with pytest.raises(VerbError) as not_owner:
                await qg.insert_schedule(s.surface, foreign["question_id"], question_permit_value="approve")
            assert not_owner.value.code == "question_guard_invalid"
    _run(go())


# ---- the two-file handoff: notifications.db answer -> sessions.db decision (coordinator ruling 3389df78) ----

def _decision_of(store, schedule_id):
    async def read():
        raw = await store.submit(lambda conn: conn.execute(
            "SELECT v FROM kv WHERE k=?", ("question_guard:schedule:" + schedule_id,)).fetchone())
        return (json.loads(raw[0]) if raw else {}).get("decision")
    return read()


async def _answer_without_copy(s, question, selection):
    """Commit the card answer while the copy hook is not wired (a lost or late copy)."""
    guard, s.notify.question_guard = s.notify.question_guard, None
    try:
        assert (await qg.card_answer(s.notify, question, selection))["type"] == "notification.resolve.ok"
    finally:
        s.notify.question_guard = guard


def _barrier(guard):
    """Hold every reconciliation between its notifications.db read and its sessions.db write."""
    read_done, release = asyncio.Event(), asyncio.Event()
    original = guard._question_for
    readers = []

    async def held(question_id):
        question = await original(question_id)
        readers.append(question_id)
        read_done.set()
        await release.wait()
        return question
    guard._question_for = held
    return read_done, release, readers


def test_committed_but_uncopied_answer_holds_without_a_due_slot(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            held = await _held_and_due(s, question["question_id"], seconds_ago=900,
                                       question_permit_value="approve")
            sid = held["schedule"]["schedule_id"]
            unrelated = [await _held_and_due(s, None, objective=f"Unrelated {i}", seconds_ago=60 - i)
                         for i in range(8)]
            await _answer_without_copy(s, question, "approve")
            # The copy has not landed: the due loop and prepare both read the decision of record.
            s.guard.reconcile_pending = _no_copy
            await qg.one_due_pass(s.surface)
            assert sorted(qg.fired(s.spawn)) == sorted(f"schedule:{u['schedule']['schedule_id']}:1" for u in unrelated)
            deferred = await s.surface.schedule_run({"type": "schedule.run", "request_id": str(qg.uuid.uuid4()),
                                                     "schedule_id": sid, "from_stream_id": qg.OWNER,
                                                     "_auth_context": qg.auth(qg.OWNER)})
            assert deferred["type"] == "schedule.run.deferred" and deferred["reasons"] == ["question_pending"]
            assert (await qg.schedule_row(s.store, sid))["state"] == "pending"
            assert await qg.dispatch_count(s.store, sid) == 0
            assert await _decision_of(s.store, sid) is None
    _run(go())


async def _no_copy() -> int:
    return 0


def test_lost_copy_is_rederived_once_on_poll_and_restart(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            held = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = held["schedule"]["schedule_id"]
            await _answer_without_copy(s, question, "approve")
            assert await _decision_of(s.store, sid) is None
            # The answer is consumed before the copy lands; its identity must survive that.
            await s.notify._db.call("consume_answered_agent_question_for_notification", question["notification_id"])
            assert (await qg.question_state(s.notify, question["question_id"]))["state"] == "consumed"
            # Daemon restart: a fresh guard and scheduler over the same two files.
            from question_guard import QuestionGuard
            fresh = QuestionGuard(store=s.store, notify=s.notify)
            restarted = qg.WindowSchedule(s.store, qg.FakeSessions(), qg.FakeComms(), s.spawn, local_host="hosta")
            restarted.mark_store_ready()
            restarted.question_guard = fresh
            assert await fresh.reconcile_pending() == 1
            decision = await _decision_of(s.store, sid)
            assert decision["decision"] == "permit" and decision["basis"] == "direct_choice"
            assert await fresh.reconcile_pending() == 0
            assert await _decision_of(s.store, sid) == decision
            await qg.one_due_pass(restarted)
            await qg.one_due_pass(restarted)
            assert qg.fired(s.spawn) == [f"schedule:{sid}:1"]
    _run(go())


def test_concurrent_reconciliations_write_once(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            held = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = held["schedule"]["schedule_id"]
            await _answer_without_copy(s, question, "approve")
            read_done, release, readers = _barrier(s.guard)
            first = asyncio.create_task(s.guard.reconcile_question(question["question_id"]))
            second = asyncio.create_task(s.guard.reconcile_question(question["question_id"]))
            while len(readers) < 2:
                await asyncio.sleep(0)
            release.set()
            written = await asyncio.gather(first, second)
            assert sorted(written) == [0, 1]
            decision = await _decision_of(s.store, sid)
            assert decision["decision"] == "permit"
            assert await s.guard.reconcile_question(question["question_id"]) == 0
            assert await _decision_of(s.store, sid) == decision
    _run(go())


@pytest.mark.parametrize("ending", ["decline", "cancel", "expire"])
def test_terminal_non_permit_disables_the_start_for_good(tmp_path, ending) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            qid = question["question_id"]
            held = await _held_and_due(s, qid, question_permit_value="approve")
            sid, digest = held["schedule"]["schedule_id"], qg.action_sha(held)
            if ending == "decline":
                await qg.card_answer(s.notify, question, "decline")
            elif ending == "cancel":
                await s.notify.prompt({"type": "prompt.cancel", "request_id": "cancel", "question_id": qid,
                                       "_auth_context": qg.relay_auth()})
            else:
                await s.notify._db.call("expire_open_questions_for_producer", qg.OWNER)
            await s.guard.reconcile_pending()
            denied = await _decision_of(s.store, sid)
            assert denied["decision"] == "deny"
            assert (await qg.schedule_row(s.store, sid))["state"] == "cancelled"
            # No later path writes a permit over the deny.
            source = await qg.seed_operator_message(s.store, "approve")
            late = await qg.disposition(s.notify, qid, source=source, action_sha256=digest, decision="permit")
            assert late["type"] == "prompt.error"
            assert await s.guard._write_decision(f"question_guard:schedule:{sid}",
                                                 {**denied, "decision": "permit", "basis": "forged"}) is False
            # A second guarded card asked afterwards, and answered yes, releases nothing.
            again = await qg.seed_question(s.notify)
            assert (await qg.card_answer(s.notify, again, "approve"))["type"] == "notification.resolve.ok"
            await s.guard.reconcile_pending()
            await qg.one_due_pass(s.surface)
            assert await _decision_of(s.store, sid) == denied
            assert (await qg.schedule_row(s.store, sid))["state"] == "cancelled"
            assert s.spawn.calls == [] and await qg.dispatch_count(s.store, sid) == 0
    _run(go())


def test_owner_cancel_during_an_inflight_copy_never_fires(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            held = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = held["schedule"]["schedule_id"]
            await _answer_without_copy(s, question, "approve")
            read_done, release, _readers = _barrier(s.guard)
            copy = asyncio.create_task(s.guard.reconcile_question(question["question_id"]))
            await read_done.wait()
            cancelled = await s.surface.schedule_cancel({
                "type": "schedule.cancel", "request_id": str(qg.uuid.uuid4()), "schedule_id": sid,
                "from_stream_id": qg.OWNER, "_auth_context": qg.auth(qg.OWNER)})
            assert cancelled["schedule"]["state"] == "cancelled"
            release.set()
            await copy
            await qg.one_due_pass(s.surface)
            assert (await qg.schedule_row(s.store, sid))["state"] == "cancelled"
            assert s.spawn.calls == [] and await qg.dispatch_count(s.store, sid) == 0
    _run(go())


def test_handoff_at_the_copy_barrier_reconciles_once_for_the_successor(tmp_path) -> None:
    """Advisor 6: an old snapshot never authorizes the old owner or another action."""
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            qid = question["question_id"]
            held = await _held_and_due(s, qid, question_permit_value="approve")
            sid, digest = held["schedule"]["schedule_id"], qg.action_sha(held)
            body = "approve once the successor has the plan"
            source = await qg.seed_operator_message(s.store, body)
            assert (await qg.relay_answer(s.notify, qid, text=body, source=source))["type"] == "prompt.answer.ok"
            read_done, release, readers = _barrier(s.guard)
            # The old owner's permit is computed from its snapshot, then a handoff moves the obligation.
            stale = asyncio.create_task(qg.disposition(s.notify, qid, source=source, action_sha256=digest,
                                                       decision="permit"))
            await read_done.wait()
            moved = await s.guard.transfer_bindings(
                {"stream_id": qg.OWNER, "session_generation": qg.GENERATION},
                {"stream_id": "hosta:successor", "session_generation": "gen-successor-1"})
            assert moved == 1
            release.set()
            refused = await stale
            assert refused["type"] == "prompt.error" and refused["error"] in {"question_unauthorized", "disposition_stale"}
            assert await _decision_of(s.store, sid) is None
            await qg.one_due_pass(s.surface)
            assert s.spawn.calls == []
            # A different action under the same answer is not authorized by the successor's permit either.
            other = await qg.disposition(s.notify, qid, source=source, action_sha256="b" * 64, decision="permit",
                                         stream_id="hosta:successor", generation="gen-successor-1")
            assert other["type"] == "prompt.error"
            granted = await qg.disposition(s.notify, qid, source=source, action_sha256=digest, decision="permit",
                                           stream_id="hosta:successor", generation="gen-successor-1")
            assert granted["type"] == "prompt.disposition.ok", granted
            decision = await _decision_of(s.store, sid)
            assert decision["owner_stream_id"] == "hosta:successor" and decision["action_sha256"] == digest
            await qg.one_due_pass(s.surface)
            await qg.one_due_pass(s.surface)
            assert qg.fired(s.spawn) == [f"schedule:{sid}:1"]
    _run(go())


# ---- advisor 09e71215: the periodic path finds candidates off-writer ----

def _count_guard_writes(guard):
    calls = []
    original = guard.write

    async def counted(op):
        calls.append(op)
        return await original(op)
    guard.write = counted
    return calls


def test_repeated_polls_with_unresolved_bindings_take_no_guard_writer_turns(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            for _ in range(9):
                question = await qg.seed_question(s.notify)
                await _held_and_due(s, question["question_id"], question_permit_value="approve")
            calls = _count_guard_writes(s.guard)
            for _ in range(3):
                assert await s.guard.reconcile_pending() == 0
                await qg.one_due_pass(s.surface)
            assert calls == [] and s.spawn.calls == []
    _run(go())


def test_a_committed_answer_is_copied_exactly_once_across_polls(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            held = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = held["schedule"]["schedule_id"]
            await _answer_without_copy(s, question, "approve")
            calls = _count_guard_writes(s.guard)
            assert [await s.guard.reconcile_pending() for _ in range(3)] == [1, 0, 0]
            assert len(calls) == 1
            assert (await _decision_of(s.store, sid))["decision"] == "permit"
    _run(go())


def test_a_stale_poll_snapshot_cannot_permit_for_the_old_owner(tmp_path) -> None:
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            assert s.guard is not None, "question guard is not wired"
            question = await qg.seed_question(s.notify)
            held = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = held["schedule"]["schedule_id"]
            await _answer_without_copy(s, question, "approve")
            read_done, release, _readers = _barrier(s.guard)
            poll = asyncio.create_task(s.guard.reconcile_pending())
            await read_done.wait()
            assert await s.guard.transfer_bindings(
                {"stream_id": qg.OWNER, "session_generation": qg.GENERATION},
                {"stream_id": "hosta:successor", "session_generation": "gen-successor-1"}) == 1
            release.set()
            assert await poll == 1
            decision = await _decision_of(s.store, sid)
            # The old snapshot was refused; the copy was re-derived once for the verified successor.
            assert decision["owner_stream_id"] == "hosta:successor" and decision["owner_epoch"] == 2
    _run(go())


# ---- second landing: lane eligibility and question permission on the same claim ----

FREE_SPEC = "spec_demo__free"


async def _set_spec(store, schedule_id, spec):
    def op(conn):
        conn.execute("UPDATE v2_schedules SET owner_spec_ids_json=? WHERE schedule_id=?",
                     (qg.json.dumps([spec]), schedule_id))
        conn.commit()
    await store.submit(op)


async def _hold_lane(store, state):
    from test_work_lane_assignment import lane
    await lane(store, "wl-held", qg.SPEC, state=state)
    if state == "paused":
        await store.submit(lambda c: (c.execute(
            "UPDATE v2_assistant_composite_lanes SET parked_at='now' WHERE lane_id='wl-held'"), c.commit()))


async def _reopen_lane(store):
    await store.submit(lambda c: (c.execute(
        "UPDATE v2_assistant_composite_lanes SET work_state='active',parked_at=NULL WHERE lane_id='wl-held'"),
        c.commit()))


async def _identity(store, schedule_id):
    row = await qg.schedule_row(store, schedule_id)
    return row["state"], row["generation"], row["fires_at_utc"], row["request_id"]


def _manual_run(schedule_id):
    return {"type": "schedule.run", "request_id": str(qg.uuid.uuid4()), "schedule_id": schedule_id,
            "from_stream_id": qg.OWNER, "_auth_context": qg.auth(qg.OWNER)}


def test_mixed_lane_and_question_holds_do_not_starve_one_eligible_row(tmp_path) -> None:
    """8 lane-deferred and 8 question-held overdue rows ahead of one eligible row: it fires first pass."""
    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            lane_held = [await _held_and_due(s, None, objective=f"Lane held {i}", seconds_ago=900 - i)
                         for i in range(8)]
            question_held = []
            for index in range(8):
                question = await qg.seed_question(s.notify)
                reply = await _held_and_due(s, question["question_id"], seconds_ago=800 - index,
                                            question_permit_value="approve", objective=f"Question held {index}")
                await _set_spec(s.store, reply["schedule"]["schedule_id"], FREE_SPEC)
                question_held.append(reply)
            eligible = await _held_and_due(s, None, objective="Eligible", seconds_ago=30)
            await _set_spec(s.store, eligible["schedule"]["schedule_id"], FREE_SPEC)
            await _hold_lane(s.store, "done")
            await qg.one_due_pass(s.surface)
            assert qg.fired(s.spawn) == [f"schedule:{eligible['schedule']['schedule_id']}:1"]
            for reply in lane_held + question_held:
                sid = reply["schedule"]["schedule_id"]
                row = await qg.schedule_row(s.store, sid)
                assert row["state"] == "pending" and row["generation"] == 1, row
                assert await qg.dispatch_count(s.store, sid) == 0
            codes = {(await qg.schedule_row(s.store, r["schedule"]["schedule_id"]))["last_error_code"]
                     for r in question_held}
            assert codes == {"question_pending"}
            # Only the lane holds were a change of reasons; each owner hears it once.
            assert len(s.surface.comms.calls) == 8
            await qg.one_due_pass(s.surface)
            assert len(s.spawn.calls) == 1 and len(s.surface.comms.calls) == 8
    _run(go())


@pytest.mark.parametrize("state", ["done", "paused"])
@pytest.mark.parametrize("first", ["answer", "lane"])
def test_lane_and_question_both_gate_one_claim_in_either_order(tmp_path, state, first) -> None:
    """All four eligible x permitting combinations on one pending identity, then exactly one start."""
    lane_code = "work_lane_closed" if state == "done" else "work_lane_parked"

    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            reply = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = reply["schedule"]["schedule_id"]
            before = await _identity(s.store, sid)
            await _hold_lane(s.store, state)
            # Ineligible and unanswered: both reasons, lane first, no attempt.
            await qg.one_due_pass(s.surface)
            deferred = await s.surface.schedule_run(_manual_run(sid))
            assert deferred["type"] == "schedule.run.deferred"
            assert deferred["reasons"] == [lane_code, "question_pending"]
            assert (await qg.schedule_row(s.store, sid))["last_error_code"] == f"{lane_code},question_pending"
            assert len(s.surface.comms.calls) == 1 and lane_code in s.surface.comms.calls[0]["message"]
            await qg.one_due_pass(s.surface)
            assert len(s.surface.comms.calls) == 1, "one outcome per change of reasons"
            if first == "answer":
                # A late answer while the lane is still ineligible.
                assert (await qg.card_answer(s.notify, question, "approve"))["type"] == "notification.resolve.ok"
                remaining = [lane_code]
            else:
                await _reopen_lane(s.store)
                remaining = ["question_pending"]
            await qg.one_due_pass(s.surface)
            assert s.spawn.calls == []
            single = await s.surface.schedule_run(_manual_run(sid))
            assert single["type"] == "schedule.run.deferred" and single["reasons"] == remaining
            assert len(s.surface.comms.calls) == 2
            assert await _identity(s.store, sid) == before and await qg.dispatch_count(s.store, sid) == 0
            if first == "answer":
                await _reopen_lane(s.store)
            else:
                assert (await qg.card_answer(s.notify, question, "approve"))["type"] == "notification.resolve.ok"
            await qg.one_due_pass(s.surface)
            await qg.one_due_pass(s.surface)
            assert qg.fired(s.spawn) == [f"schedule:{sid}:1"]
            assert (await qg.schedule_row(s.store, sid))["state"] == "fired"
    _run(go())


def test_question_held_row_is_not_a_drain_claim_but_its_execution_is(tmp_path) -> None:
    """Close and park ignore a waiting row; the real execution claim still counts."""
    from lane_execution import pending_specs

    async def go() -> None:
        async with qg.stack(tmp_path) as s:
            question = await qg.seed_question(s.notify)
            reply = await _held_and_due(s, question["question_id"], question_permit_value="approve")
            sid = reply["schedule"]["schedule_id"]
            await qg.one_due_pass(s.surface)
            assert qg.SPEC not in await s.store.read_feature(pending_specs)
            seen = []
            original = s.spawn.spawn

            async def observe(msg, host):
                seen.append(qg.SPEC in await s.store.read_feature(pending_specs))
                return await original(msg, host)
            s.spawn.spawn = observe
            assert (await qg.card_answer(s.notify, question, "approve"))["type"] == "notification.resolve.ok"
            await qg.one_due_pass(s.surface)
            assert seen == [True] and qg.fired(s.spawn) == [f"schedule:{sid}:1"]
            assert qg.SPEC not in await s.store.read_feature(pending_specs)
    _run(go())
