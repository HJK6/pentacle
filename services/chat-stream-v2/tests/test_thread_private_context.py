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

pytestmark = [pytest.mark.usefixtures("virtual_submission_clock"), pytest.mark.retired_evolution_path]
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


def test_context_only_link_invalidates_finish_and_survives_merge(tmp_path, monkeypatch):
    async def body(h):
        async with handlers(h, tmp_path, monkeypatch) as (notify, filing):
            started = await direct(h, "start", start_args(provider="codex"))
            source = started["thread_id"]
            input_id = started["turns"][0]["input"]["request_id"]
            await complete(h, started, "context-final")
            question_id = "q-context-revision"
            assert (await prompt_ask(notify, question_id, started["lead"]))["type"] == "prompt.ask.ok"
            await filing.tick()
            tagged = await ledger(h, "tag.add", subject="question:" + question_id, tag="thread:" + source)
            cancelled = await notify.prompt({"type": "prompt.cancel", "question_id": question_id,
                                             "_auth_context": OPERATOR})
            assert cancelled["type"] == "prompt.cancel.ok", cancelled
            before = await ledger(h, "thread.show", thread_id=source, include_context=True)
            assert before["question_context"] == {} and before["waiting_for_operator"] == []

            linked = await link(h, question_id, source, input_id)
            assert linked["episode"] == tagged["episode"]
            saved = {question_id: {"input_id": input_id, "input_ref": {
                "kind": "direct_message", "stream_id": started["lead"]["stream_id"], "input_id": input_id,
            }}}
            after = await ledger(h, "thread.show", thread_id=source, include_context=True)
            assert after["question_context"] == saved and after["waiting_for_operator"] == []
            assert (await link(h, question_id, source, input_id))["episode"] == linked["episode"]
            assert (await ledger(h, "thread.show", thread_id=source))["revision"] == after["revision"]

            decision = {"thread_id": source, "request_id": "finish-context",
                        "reason": "Settled", "evidence": "Verified input context"}
            try:
                stale = await ledger(h, "thread.finish", expected_revision=before["revision"], **decision)
            except VerbError as error:
                assert str(error) == "thread_revision_conflict"
            else:
                pytest.fail(f"Stale finish accepted after context link, leaving state {stale['state']}")
            assert before["revision"] != after["revision"]
            current = await ledger(h, "thread.show", thread_id=source)
            assert current["state"] == "open" and current["revision"] == after["revision"]
            finished = await ledger(h, "thread.finish", expected_revision=after["revision"], **decision)
            assert finished["state"] == "finished"
            assert finished["resolution"]["expected_revision"] == after["revision"]

            peer = await direct(h, "start", start_args(provider="codex", request_id="context-peer"))
            survivor = peer["thread_id"]
            await complete(h, peer, "context-peer-final")
            await filing.tick()
            await transition(h, "merge", source, survivor)
            for identity in (source, survivor):
                shown = await ledger(h, "thread.show", thread_id=identity, include_context=True)
                assert shown["canonical_thread_id"] == survivor
                assert shown["question_context"] == saved and shown["waiting_for_operator"] == []
            assert (await context(h, survivor))["source_ids"] == [survivor, source]

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("first", ["retire", "ask"], ids=["retirement-first", "prompt-first"])
def test_question_admission_and_retirement_share_the_producer_lock(tmp_path, monkeypatch, first):
    async def body(h):
        async with handlers(h, tmp_path, monkeypatch) as (notify, filing):
            started = await direct(h, "start", start_args(provider="codex"))
            await complete(h, started, "retirement-final")
            await filing.tick()
            identity, lead = started["thread_id"], started["lead"]
            before = await ledger(h, "thread.show", thread_id=identity)
            host, name = h.sessions.split(lead["stream_id"])
            lookup = h.sessions._lifecycle_lock
            producer_lock = lookup(host, name)
            waiting = {action: asyncio.Event() for action in ("retire", "ask")}

            def observe_lock(lock_host, lock_name):
                lock = lookup(lock_host, lock_name)
                task_name = asyncio.current_task().get_name()
                if lock is producer_lock and task_name in waiting:
                    waiting[task_name].set()
                return lock

            async def retire():
                args = {"thread_id": identity, "expected_revision": before["revision"],
                        "reason": "Operator decision", "request_id": "retire"}
                if first == "retire":
                    return await ledger(h, "thread.retire", **args)
                with pytest.raises(VerbError, match="^thread_revision_conflict$"):
                    await ledger(h, "thread.retire", **args)

            question_id = "q-competing-retirement"

            async def ask():
                return await prompt_ask(notify, question_id, lead)

            monkeypatch.setattr(h.sessions, "_lifecycle_lock", observe_lock)
            actions = {"retire": retire, "ask": ask}
            order = ("retire", "ask") if first == "retire" else ("ask", "retire")
            queued = {}
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                async with producer_lock:
                    for action in order:
                        queued[action] = tasks.create_task(actions[action](), name=action)
                        await waiting[action].wait()
                    assert all(not task.done() for task in queued.values())
            asked = queued["ask"].result()
            shown = await ledger(h, "thread.show", thread_id=identity)
            status = await notify.prompt({"type": "prompt.status", "question_id": question_id,
                                          "_auth_context": OPERATOR})
            if first == "retire":
                assert shown["state"] == "finished" and shown["lead"] is None
                assert asked["error_code"] == "question_unauthorized"
                assert status["error_code"] == "question_not_found"
            else:
                assert asked["type"] == "prompt.ask.ok", asked
                assert status["question"]["state"] == "open"
                assert status["question"]["producer_stream_id"] == lead["stream_id"]
                assert shown["state"] == "open" and shown["lead"] == lead
                assert shown["revision"] != before["revision"]
                with pytest.raises(VerbError, match="^thread_question_pending$"):
                    await transition(h, "retire", identity)

    _run(tmp_path, body, front_desk=True)
