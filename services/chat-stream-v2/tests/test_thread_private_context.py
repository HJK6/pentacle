"""Private question custody across real prompt and ledger handlers."""
import asyncio
from contextlib import asynccontextmanager
import json

import pytest

from notify import Notify
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_B, _run
from test_question_contract_d3 import _ask
from test_send_semantics import HOST
from test_thread_direct import OPERATOR, close_lead, direct, prepare, start_args
import thread_organization as organization
import thread_tags as tags

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
PRIVATE_QUESTION = "Private question fixture body"


async def native_event(h, stream, kind, text, identity, **raw):
    event = {
        "stream_id": stream, "provider": "codex", "kind": kind, "text": text,
        "timestamp": tags.timestamp(),
        "raw": {"transport": "codex-rollout", "source_session_identity": stream, **raw},
    }
    event = await h.store.stamp_event_with_send_receipt(event)
    return await h.store.append_session_event(stream, event, identity=identity, limit=100)


@asynccontextmanager
async def handlers(h, tmp_path, monkeypatch):
    ledger, filing = await prepare(h)
    ledger.questions_path = str(tmp_path / "notifications.db")
    notify = Notify(ledger.questions_path, comms=h.comms, sessions=h.sessions)
    notify.thread_ledger = ledger
    paste = h.tmux.paste

    async def native_paste(name, text):
        await paste(name, text)
        await native_event(h, f"{HOST}:{name}", "USER", text, f"user-{len(h.tmux.inputs)}")

    async def spawn(msg):
        host, name = msg["host"], msg["session_name"]
        row = await h.sessions.open(host, name, provider="codex", pane_status="pane_alive",
                                    visibility="hidden", pane_pid="4321")
        return {"type": "spawn.ok", "session": row, "stream_id": f"{host}:{name}"}

    monkeypatch.setattr(h.tmux, "paste", native_paste)
    monkeypatch.setattr(h.server, "_on_spawn", spawn)
    await notify.start()
    try:
        yield notify, filing
    finally:
        await notify.stop()


async def ledger(h, action, **args):
    return await h.ledger.handle({"type": "thread_ledger." + action, "_auth_context": OPERATOR, **args})


async def prompt_ask(notify, identity, lead):
    frame = _ask(identity, producer=lead["stream_id"], body=PRIVATE_QUESTION)
    frame["envelope"]["title"] = PRIVATE_QUESTION
    frame["_auth_context"]["session_generation"] = lead["generation"]
    return await notify.prompt(frame)


async def link(h, question_id, thread_id, input_id, action="add"):
    return await ledger(h, "tag." + action, subject="question:" + question_id, tag="thread:" + thread_id,
                        **({"context": {"input_id": input_id}} if action == "add" else {}))


async def context(h, identity):
    return await h.store.read_feature(
        lambda conn: organization.question_context(conn, identity, h.ledger.questions_path))


async def transition(h, action, identity, survivor=None):
    source = await ledger(h, "thread.show", thread_id=identity)
    args = {"thread_id": identity, "expected_revision": source["revision"],
            "reason": "Operator decision", "request_id": action}
    if survivor is not None:
        target = await ledger(h, "thread.show", thread_id=survivor)
        args.update(survivor_id=survivor, expected_survivor_revision=target["revision"])
    return await ledger(h, "thread." + action, **args)


async def complete(h, view, occurrence):
    await native_event(h, view["lead"]["stream_id"], "ASSIST_TEXT", "Settled", occurrence, phase="final_answer")
    assert not (await direct(h, "show", {"thread_id": view["thread_id"]}))["pending"]


def test_private_question_context_follows_the_producer_input_through_merge_and_undo(tmp_path, monkeypatch):
    async def body(h):
        async with handlers(h, tmp_path, monkeypatch) as (notify, filing):
            old = await direct(h, "start", start_args(provider="codex"))
            source = old["thread_id"]
            await close_lead(h, old["lead"])
            new = await direct(h, "recover", {"thread_id": source, "request_id": "start-one",
                                               "expected_lead": old["lead"]})
            assert new["lead"] != old["lead"]
            [turn] = new["turns"]
            [original, producer_input] = turn["attempts"]
            assert producer_input["stream_id"] == new["lead"]["stream_id"]

            peer = await direct(h, "start", start_args(provider="codex", request_id="peer"))
            survivor = peer["thread_id"]
            assert (await prompt_ask(notify, "q-after-handoff", new["lead"]))["type"] == "prompt.ask.ok"
            await filing.tick()
            for invalid in (original["request_id"], peer["turns"][0]["input"]["request_id"], "missing"):
                with pytest.raises(VerbError, match="thread_question_context_invalid"):
                    await link(h, "q-after-handoff", source, invalid)
            native_key = producer_input["request_id"]
            await link(h, "q-after-handoff", source, native_key)
            await link(h, "q-after-handoff", source, native_key, action="remove")
            await link(h, "q-after-handoff", source, native_key)
            saved = {"q-after-handoff": {"input_id": native_key, "input_ref": {
                "kind": "direct_message", "stream_id": producer_input["stream_id"], "input_id": native_key,
            }}}
            assert await context(h, source) == {"source_ids": [source], "questions": saved,
                                                 "waiting": ["q-after-handoff"]}

            async def check_views(identity, waiting):
                shown = await ledger(h, "thread.show", thread_id=identity, include_context=True)
                assert shown["question_context"] == saved
                assert shown["waiting_for_operator"] == waiting
                private = await direct(h, "show", {"thread_id": identity})
                [card] = private["questions"]
                assert card["context"] == saved["q-after-handoff"]

            await check_views(source, ["q-after-handoff"])
            await complete(h, new, "source-final")
            await complete(h, peer, "survivor-final")
            await filing.tick()
            with pytest.raises(VerbError, match="thread_question_pending"):
                await transition(h, "merge", source, survivor)
            cancelled = await notify.prompt({"type": "prompt.cancel", "question_id": "q-after-handoff",
                                             "_auth_context": OPERATOR})
            assert cancelled["type"] == "prompt.cancel.ok", cancelled

            await transition(h, "merge", source, survivor)
            merged = {"source_ids": [survivor, source], "questions": saved, "waiting": []}
            assert await context(h, source) == await context(h, survivor) == merged
            await check_views(survivor, [])
            shared = await ledger(h, "timeline", thread=survivor, full=True)
            [card] = [row for row in shared["entries"] if row["subject_id"] == "q-after-handoff"]
            assert card["opening_words"] == "Private thread source"
            assert PRIVATE_QUESTION not in json.dumps(shared)
            assert "input_ref" not in json.dumps(shared)

            await transition(h, "merge.undo", source, survivor)
            assert await context(h, source) == {"source_ids": [source], "questions": saved, "waiting": []}
            await check_views(source, [])
            assert not (await direct(h, "show", {"thread_id": survivor}))["questions"]
            assert await context(h, survivor) == {"source_ids": [survivor], "questions": {}, "waiting": []}

    _run(tmp_path, body, front_desk=True)


def test_merged_waiting_includes_questions_with_an_independent_owner(tmp_path, monkeypatch):
    async def body(h):
        async with handlers(h, tmp_path, monkeypatch) as (notify, _):
            source = (await ledger(h, "thread.open", title="Source"))["thread_id"]
            survivor = (await ledger(h, "thread.open", title="Survivor"))["thread_id"]
            lead = {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
            asked = await prompt_ask(notify, "q-independent", lead)
            assert asked["type"] == "prompt.ask.ok", asked
            await ledger(h, "tag.add", subject="question:q-independent", tag="thread:" + source)
            await transition(h, "merge", source, survivor)
            assert await h.store.read_feature(lambda conn: organization.waiting(
                conn, survivor, h.ledger.questions_path)) == ["q-independent"]
            assert (await context(h, survivor))["waiting"] == ["q-independent"]
            await transition(h, "merge.undo", source, survivor)
            assert (await context(h, survivor))["waiting"] == []
            assert (await context(h, source))["waiting"] == ["q-independent"]

    _run(tmp_path, body, front_desk=True)


def test_question_queued_after_retirement_is_refused_by_prompt_handler(tmp_path, monkeypatch):
    async def body(h):
        async with handlers(h, tmp_path, monkeypatch) as (notify, filing):
            started = await direct(h, "start", start_args(provider="codex"))
            await complete(h, started, "retirement-final")
            await filing.tick()
            lead = started["lead"]
            host, name = h.sessions.split(lead["stream_id"])
            lookup = h.sessions._lifecycle_lock
            producer_lock = lookup(host, name)
            retire_waiting, ask_waiting = asyncio.Event(), asyncio.Event()

            def observe_lock(lock_host, lock_name):
                lock = lookup(lock_host, lock_name)
                if lock is producer_lock:
                    (retire_waiting if asyncio.current_task() is retiring else ask_waiting).set()
                return lock

            monkeypatch.setattr(h.sessions, "_lifecycle_lock", observe_lock)
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                async with producer_lock:
                    retiring = tasks.create_task(transition(h, "retire", started["thread_id"]))
                    await retire_waiting.wait()
                    asking = tasks.create_task(prompt_ask(notify, "q-too-late", lead))
                    await ask_waiting.wait()
                    assert not retiring.done() and not asking.done()
            assert retiring.result()["state"] == "finished"
            assert retiring.result()["lead"] is None
            assert asking.result()["error_code"] == "question_unauthorized"
            status = await notify.prompt({"type": "prompt.status", "question_id": "q-too-late",
                                          "_auth_context": OPERATOR})
            assert status["error_code"] == "question_not_found"

    _run(tmp_path, body, front_desk=True)
