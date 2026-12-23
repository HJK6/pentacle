"""Cross-path regression cases for delivery and revision checks."""
import asyncio
from contextlib import asynccontextmanager
import json

import pytest

from notify import Notify
from sessions import VerbError
from test_assistant_composite_addressing import _run, SEAT_A
from test_question_contract_d3 import _ask
from test_thread_brief import OPERATOR
from test_thread_composer import begin, desk_exchange
from test_thread_direct import close_lead, direct, native_event
from test_thread_evolution import decide
from test_thread_registry import command

pytestmark = [pytest.mark.usefixtures("virtual_submission_clock"), pytest.mark.retired_evolution_path]


@asynccontextmanager
async def questions(h, tmp_path):
    h.ledger.questions_path = str(tmp_path / "notifications.db")
    notify = Notify(h.ledger.questions_path, comms=h.comms, sessions=h.sessions)
    notify.thread_ledger = h.ledger
    await notify.start()
    try:
        yield notify
    finally:
        await notify.stop()


async def ask(notify, lead):
    msg = _ask("q-original", producer=lead["stream_id"])
    msg["_auth_context"]["session_generation"] = lead["generation"]
    result = await notify.prompt(msg)
    assert result["type"] == "prompt.ask.ok", result


def test_open_replay_never_returns_private_evidence(tmp_path, monkeypatch):
    async def body(h):
        filing, start = await begin(h, monkeypatch)
        tid = start["thread_id"]
        await native_event(h, start["lead"]["stream_id"], "Delivered", "assistant", "final")
        await filing.tick()
        shown = await command(h, "show", tid)
        await command(h, "finish", tid, expected_revision=shown["revision"], request_id="finish",
                      reason="Private decision", evidence="Private quote")
        desk = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        send_key = start["turns"][0]["input"]["request_id"]
        registered = await h.store.read_feature(lambda c: c.execute(
            "SELECT request_id FROM v2_threads WHERE thread_id=?", (tid,)).fetchone()[0])
        replay = await command(h, "open", caller=desk, request_id=registered, title="Replayed")
        assert "Private quote" not in json.dumps(replay) and "Private decision" not in json.dumps(replay)
        assert registered != send_key
        assert (await command(h, "show", tid))["resolution"]["evidence"] == "Private quote"
    _run(tmp_path, body, front_desk=True)


def test_unfiled_final_invalidates_old_cleanup(tmp_path, monkeypatch):
    async def body(h):
        _, start = await begin(h, monkeypatch)
        tid = start["thread_id"]
        old = await command(h, "show", tid)
        await native_event(h, start["lead"]["stream_id"], "Done", "assistant", "final")
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await command(h, "finish", tid, expected_revision=old["revision"], request_id="done",
                          reason="Done", evidence="Confirmed")
        assert (await decide(h, "finish", tid, "fresh", evidence="Confirmed"))["state"] == "finished"
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("recover", [False, True])
def test_question_answer_in_transit_retains_its_recipient(tmp_path, monkeypatch, recover):
    async def body(h):
        filing, start = await begin(h, monkeypatch)
        lead, tid = start["lead"], start["thread_id"]
        async with questions(h, tmp_path) as notify:
            await ask(notify, lead)
            result = await notify.prompt(dict(type="prompt.answer", request_id="answer",
                                         question_id="q-original", selections=["yes"], _auth_context=OPERATOR))
            assert result["type"] == "prompt.answer.ok", result
            row = await notify._db.call("get_agent_question", "q-original")
            assert row["state"] == "answered"
            if recover:
                await close_lead(h, lead)
                with pytest.raises(VerbError, match="thread_direct_question_pending"):
                    await direct(h, "recover", dict(thread_id=tid, expected_lead=lead, request_id="start-one"))
            else:
                await native_event(h, lead["stream_id"], "Done", "assistant", "final")
                await filing.tick()
                with pytest.raises(ValueError, match="thread_question_pending"):
                    await decide(h, "retire", tid, "retire")
            assert (await command(h, "show", tid))["lead"] == lead
            assert (await notify._db.call("get_agent_question", "q-original"))["state"] == "answered"
    _run(tmp_path, body, front_desk=True)


def test_question_created_then_cancelled_invalidates_old_decision(tmp_path, monkeypatch):
    async def body(h):
        filing, start = await begin(h, monkeypatch)
        lead, tid = start["lead"], start["thread_id"]
        await native_event(h, lead["stream_id"], "Done", "assistant", "final")
        await filing.tick()
        async with questions(h, tmp_path) as notify:
            old = await command(h, "show", tid)
            await ask(notify, lead)
            result = await notify.prompt(dict(type="prompt.cancel", request_id="cancel",
                                         question_id="q-original", _auth_context=OPERATOR))
            assert result["type"] == "prompt.cancel.ok", result
            with pytest.raises(ValueError, match="thread_revision_conflict"):
                await command(h, "retire", tid, expected_revision=old["revision"], request_id="old", reason="Drop")
            assert (await decide(h, "retire", tid, "new"))["state"] == "finished"
    _run(tmp_path, body, front_desk=True)


def test_replacement_and_park_compete_for_pending_reply(tmp_path, monkeypatch):
    async def body(h):
        _, start = await begin(h, monkeypatch)
        tid = start["thread_id"]
        old = await command(h, "show", tid)
        await close_lead(h, start["lead"])
        recovered, park = await asyncio.gather(
            direct(h, "recover", dict(thread_id=tid, expected_lead=start["lead"], request_id="start-one")),
            command(h, "park", tid, request_id="park", expected_revision=old["revision"],
                    due_at="2099-01-01", reason="Wait"), return_exceptions=True)
        assert isinstance(park, ValueError) and str(park) in {"thread_pending_reply", "thread_revision_conflict"}
        assert recovered["lead"] != start["lead"] and recovered["pending"]
        assert (await command(h, "show", tid))["state"] == "open"
    _run(tmp_path, body, front_desk=True)


def test_desk_followup_does_not_interrupt_native_answer(tmp_path, monkeypatch):
    from test_thread_lead_delivery import mode, copies

    async def body(h):
        _, start = await begin(h, monkeypatch)
        await mode(h, "on")
        await desk_exchange(h, start["thread_id"], classify=True)
        assert not await copies(h)
        assert (await direct(h, "show", dict(thread_id=start["thread_id"])))["pending"]
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("changed", [False, True])
def test_operator_ruling_must_match_activity_at_commit(tmp_path, monkeypatch, changed):
    from test_thread_registry import opened

    async def body(h):
        await begin(h, monkeypatch)
        async with questions(h, tmp_path) as notify:
            tid = await opened(h, "Composer")
            desk = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            args = dict(thread_id=tid, reason="Replaced", ruling_id="q-ruling",
                        expected_revision=(await command(h, "show", tid))["revision"])
            proposal = await h.ledger.request("thread.proposal", dict(args, action="thread.retire"), desk)
            question = proposal["question"]
            msg = _ask("q-ruling", producer=SEAT_A, body=question["body"], options=question["options"])
            msg["_auth_context"] = desk
            msg["envelope"].update(question)
            result = await notify.prompt(msg)
            assert result["type"] == "prompt.ask.ok", result
            result = await notify.prompt(dict(type="prompt.answer", request_id="answer",
                                         question_id="q-ruling", selections=["approve"], _auth_context=OPERATOR))
            assert result["type"] == "prompt.answer.ok", result
            if changed:
                await command(h, "rename", tid, title="Changed")
                # Restoring the text reproduces the proposal, but not the approved revision.
                await command(h, "rename", tid, title="Composer")
                with pytest.raises(ValueError, match="thread_revision_conflict"):
                    await h.ledger.request("thread.retire", args, desk)
                assert (await command(h, "show", tid))["state"] == "open"
            else:
                response = await h.ledger.request("thread.retire", args, desk)
                assert response["state"] == "finished"
                assert await h.ledger.request("thread.retire", args, desk) == response
    _run(tmp_path, body, front_desk=True)


async def private_question_checks(h, tmp_path, monkeypatch, check):
    filing, start = await begin(h, monkeypatch)
    async with questions(h, tmp_path) as notify:
        await ask(notify, start["lead"])
        await filing.tick()
        other = dict(OPERATOR, operator_principal="operator:other")
        await check(start, other, notify)


def test_other_operator_cannot_observe_private_waiting_status(tmp_path, monkeypatch):
    async def body(h):
        async def check(start, other, notify):
            args = dict(thread_id=start["thread_id"], include_context=True)
            own = await h.ledger.request("thread.show", args, OPERATOR)
            assert own["waiting_for_operator"] == ["q-original"]
            shared = await h.ledger.request("thread.show", args, other)
            assert "waiting_for_operator" not in shared and "question_context" not in shared
        await private_question_checks(h, tmp_path, monkeypatch, check)
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("kind", ["question", "answer"])
def test_private_question_tags_require_the_original_operator(tmp_path, monkeypatch, kind):
    async def body(h):
        async def check(start, other, notify):
            if kind == "answer":
                result = await notify.prompt(dict(type="prompt.answer", request_id="answer",
                                             question_id="q-original", selections=["yes"], _auth_context=OPERATOR))
                assert result["type"] == "prompt.answer.ok", result
            args = dict(subject=kind + ":q-original", tag="thread:" + start["thread_id"])
            for action in ("tag.add", "tag.remove"):
                with pytest.raises(ValueError, match="thread_direct_unauthorized"):
                    await h.ledger.request(action, args, other)
                await h.ledger.request(action, args, OPERATOR)
        await private_question_checks(h, tmp_path, monkeypatch, check)
    _run(tmp_path, body, front_desk=True)
