"""Shared fixtures for chat answers that guard one dependent action.

Real temporary stores only: the daemon Store, the notifications store behind
Notify and the scheduler. The guard is wired the way main.py wires it; on a
build without the guard module the wiring is absent and the journeys show the
missing enforcement instead of an import error.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest import mock

from notify import Notify
from store import Store
from window_schedule import WindowSchedule

from test_window_schedule_contract import SPEC, FakeComms, FakeSessions, FakeSpawn, auth, future_time

#: The schedule contract fixtures' local host; their seat rows live there.
LOCAL_HOST = FakeSessions().local_host
OWNER = f"{LOCAL_HOST}:requester"
GENERATION = "gen-requester-1"
CREDENTIAL = "00000000-0000-4000-8000-0000000000aa"
OPERATOR_AUTH = {
    "operator_authenticated": True, "credential_id": CREDENTIAL,
    "operator_principal": "operator:" + CREDENTIAL, "operator_authority_source": "credential",
}
BEFORE_CARD_TEXT = ("appproved get it built out with our claude and sais claude. "
                    "you stay on as adivosr and for final review")
BEFORE_CARD_SOURCE = "send-1797223229061-abdypy"


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def wire_guard(store, notify, *consumers):
    """Wire the guard as main.py does, or return None on a build without it."""
    try:
        from question_guard import QuestionGuard
    except ImportError:
        return None
    guard = QuestionGuard(store=store, notify=notify)
    notify.question_guard = guard
    for consumer in consumers:
        consumer.question_guard = guard
    return guard


@asynccontextmanager
async def stack(tmp_path, *, spawn_response: dict | None = None):
    store = Store(str(tmp_path / f"sessions-{uuid.uuid4().hex}.db"))
    store.start()
    notify = Notify(str(tmp_path / f"notifications-{uuid.uuid4().hex}.db"), notice_store=store)
    await notify.start()
    spawn = FakeSpawn(spawn_response)
    surface = WindowSchedule(store, FakeSessions(), FakeComms(), spawn, local_host=LOCAL_HOST)
    surface.mark_store_ready()
    guard = wire_guard(store, notify, surface)

    class Stack:
        pass
    s = Stack()
    s.store, s.notify, s.spawn, s.surface, s.guard = store, notify, spawn, surface, guard
    try:
        yield s
    finally:
        await notify.stop()
        store.stop()


async def seed_question(notify: Notify, *, question_id: str | None = None, producer: str = OWNER,
                        options=(("Approve", "approve"), ("Decline", "decline")),
                        allow_custom: bool = True, response_mode: str = "single_choice",
                        generation: str = GENERATION, created_at: str | None = None) -> dict:
    question_id = question_id or f"q-{uuid.uuid4()}"
    created_at = created_at or iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    envelope = {
        "schema_version": 1, "question_id": question_id, "title": "Build approval",
        "body": "Approve the build?", "context": None, "created_at": created_at, "updated_at": created_at,
        "dedup_key": f"agent-question:{producer}:{question_id}", "producer_stream_id": producer,
        "producer_provider": None, "spec_id": SPEC, "response_mode": response_mode,
        "options": [{"label": label, "value": value} for label, value in options]
        if response_mode != "free_text" else [],
        "ttl_seconds": None, "producer_session_generation": generation,
    }
    if allow_custom and response_mode != "free_text":
        envelope["allow_custom"] = True
    actions = [] if response_mode == "free_text" else [
        {"kind": "yes_no", "action_id": f"a{i}", "label": label, "choice": i == 0,
         "value": {"schema_version": 1, "question_id": question_id, "answer": value}}
        for i, (label, value) in enumerate(options)
    ]
    return await notify._db.call("create_agent_question", envelope=envelope, actions=actions, now=created_at)


async def seed_operator_message(store: Store, text: str, *, request_id: str | None = None,
                                to_stream_id: str = OWNER, operator: bool = True,
                                created_at: str | None = None, optimistic_id: str | None = None,
                                state: str = "landed") -> str:
    """Record one accepted chat input as the send path records it."""
    request_id = request_id or f"send-{uuid.uuid4().hex[:12]}"
    meta = {"operator_ingress": {"principal": OPERATOR_AUTH["operator_principal"]}} if operator else {}
    await store.append_send_receipt(
        to_stream_id=to_stream_id, request_id=request_id, receipt_id=f"receipt-{uuid.uuid4()}",
        state=state, wire_text=text, display_text=text, attachments=[], delivery="delivered",
        submission_confirmed=True, optimistic_id=optimistic_id,
        created_at=created_at or iso(datetime.now(timezone.utc)),
        from_stream_id=None if operator else f"{LOCAL_HOST}:peer",
        actor_stream_id=OPERATOR_AUTH["operator_principal"] if operator else f"{LOCAL_HOST}:peer",
        actor_trusted=True, meta_json=json.dumps(meta, separators=(",", ":"), sort_keys=True),
    )
    return request_id


def relay_auth(stream_id: str = OWNER, generation: str = GENERATION) -> dict:
    return {"token_verified": True, "stream_id": stream_id, "session_generation": generation,
            "connection_client": "agent-orch"}


async def relay_answer(notify: Notify, question_id: str, *, text: str | None = None,
                       selections: list[str] | None = None, source: str | None = None,
                       stream_id: str = OWNER, generation: str = GENERATION,
                       request_id: str | None = None) -> dict:
    msg = {"type": "prompt.answer", "request_id": request_id or f"prompt-answer-{uuid.uuid4()}",
           "question_id": question_id, "_auth_context": relay_auth(stream_id, generation)}
    if text is not None:
        msg["text"] = text
    if selections is not None:
        msg["selections"] = selections
    if source is not None:
        msg["source_message_id"] = source
    return await notify.prompt(msg)


async def card_answer(notify: Notify, question: dict, selection: str, *, request_id: str = "card") -> dict:
    return await notify.notification({
        "type": "notification.resolve", "request_id": request_id,
        "notification_id": question["notification_id"], "action_kind": "yes_no",
        "selections": [selection], "_auth_context": dict(OPERATOR_AUTH),
    })


async def disposition(notify: Notify, question_id: str, *, source: str, action_sha256: str,
                      decision: str, reason: str = "the reply authorizes exactly this dispatch",
                      stream_id: str = OWNER, generation: str = GENERATION) -> dict:
    return await notify.prompt({
        "type": "prompt.disposition", "request_id": f"prompt-disposition-{uuid.uuid4()}",
        "question_id": question_id, "source_message_id": source, "action_sha256": action_sha256,
        "decision": decision, "reason": reason, "_auth_context": relay_auth(stream_id, generation),
    })


async def question_state(notify: Notify, question_id: str) -> dict:
    return await notify._db.call("get_agent_question", question_id)


def schedule_message(question_id: str | None = None, *, fires_at: str | None = None,
                     objective: str = "Build the chat answer guard", **extra) -> dict:
    payload = {"objective": objective, "fires_at_utc": fires_at or future_time(),
               "target_host": LOCAL_HOST, "provider": "codex", "model": "gpt-6.2-sol",
               "effort": "high", "spec_ids": [SPEC]}
    if question_id is not None:
        payload["question_id"] = question_id
    payload.update(extra)
    return {"type": "schedule.insert", "request_id": str(uuid.uuid4()), "from_stream_id": OWNER,
            "_auth_context": {**auth(OWNER), "session_generation": GENERATION}, **payload}


async def insert_schedule(surface: WindowSchedule, question_id: str | None = None, **values) -> dict:
    return await surface.schedule_insert(schedule_message(question_id, **values))


async def make_overdue(store: Store, schedule_id: str, *, seconds_ago: int) -> None:
    moment = iso(datetime.now(timezone.utc) - timedelta(seconds=seconds_ago))
    def op(conn):
        conn.execute("UPDATE v2_schedules SET fires_at_utc=? WHERE schedule_id=?", (moment, schedule_id))
        conn.commit()
    await store.submit(op)


async def schedule_row(store: Store, schedule_id: str) -> dict:
    return await store.submit(lambda conn: dict(conn.execute(
        "SELECT * FROM v2_schedules WHERE schedule_id=?", (schedule_id,)).fetchone()))


async def dispatch_count(store: Store, schedule_id: str) -> int:
    return await store.submit(lambda conn: conn.execute(
        "SELECT COUNT(*) FROM v2_schedule_dispatches WHERE schedule_id=?", (schedule_id,)).fetchone()[0])


class _StopPass(Exception):
    pass


async def one_due_pass(surface: WindowSchedule) -> None:
    """Run exactly one scheduler poll pass of run_forever, then stop at its sleep."""
    async def stop(_delay):
        raise _StopPass
    with mock.patch("window_schedule.asyncio.sleep", stop):
        try:
            await surface.run_forever()
        except _StopPass:
            pass


def action_sha(reply: dict) -> str:
    guard = (reply.get("schedule") or {}).get("question_guard") or reply.get("question_guard") or {}
    return str(guard.get("action_sha256") or "")


def fired(spawn: FakeSpawn) -> list[str]:
    return [str(call.get("idempotency_key") or "") for call in spawn.calls]


__all__ = [name for name in globals() if not name.startswith("_")]
