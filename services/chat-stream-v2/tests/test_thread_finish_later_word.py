"""Only what was asked for after the last word against finishing closes a thread, through the service and its files.

`test_thread_finish_orders.py` runs every order in memory. These are the cases that need the real way in."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from time import time
from unittest.mock import AsyncMock

import pytest

from _shared.notifications_store import NotificationStore
from sessions import VerbError
import thread_duties
import thread_lifecycle as lifecycle
import thread_registry
import thread_staffing as staffing
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_shared_answering import file_store
from test_thread_answer import save, seat
from test_thread_archive import archive, desk, fields, led, show
from test_thread_assets import services
from test_thread_credit import ask, journey
from test_thread_finish import reviewed, task
from test_thread_last_words import close
from test_thread_merge_work import split
from test_thread_overlap import restart
from test_thread_record import OPERATOR, opened, rpc
from test_thread_registry import command, tag
from test_thread_rolling import live, send, show as shown, state, suggest, tap
from test_thread_status_enforcement import input_source
from test_thread_task import case, close_both, published, waits
from test_thread_wake import FUTURE, decide, tick

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def refused(call):
    with pytest.raises((ValueError, VerbError)) as error:
        await call
    return str(error.value).partition(":")[0]


def finish(w, by=SEAT_A, **extra):
    return rpc(w.h, "thread.finish", w.auth(by), **dict(dict(thread_id=w.h.thread, reason="Settled"), **extra))


async def is_open(h):
    return (await command(h, "show", h.thread))["state"] == "open"


def in_transaction(conn, step):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return step()


async def task_facts(h):
    """Whether the review of the desk still fits, and whether there is a card to answer."""
    record = (await command(h, "status", h.thread, caller=h.desk))
    return record["review"]["revision"] == record["revision"], bool((await state(h)).get("proposal"))


async def old_version(h):
    """The version before this one kept no such rows."""
    await h.store.submit(lambda conn: in_transaction(conn, lambda: conn.execute("DELETE FROM v2_thread_finish_decisions")))


async def started(h):
    await h.store.submit(lambda conn: in_transaction(conn, lambda: staffing.initialize(conn)))


async def held_and_lifted(w):
    await reviewed(w.h, w.auth(SEAT_A), keep_open=True)
    await reviewed(w.h, w.auth(SEAT_A), keep_open=False)


# -- a card, on one or two devices ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["not_now", "feedback", "keep_open", None])
async def test_a_later_answer_to_the_card_ends_an_approval_that_waits(tmp_path, monkeypatch, later):
    async with live(tmp_path) as h:
        card, reasons = await suggest(h), waits(monkeypatch)
        with pytest.raises(ValueError, match="thread_report_pending"):
            await send(h, tap(card))
        assert (await state(h))["proposal"]["revision"] == card["revision"]
        if later:
            await send(h, tap(card, None, key="later", text="One more question.") if later == "feedback" else tap(card, later, key="later"))
        reasons.clear()
        monkeypatch.setattr(staffing, "time", lambda: time() + 90)
        await staffing.retry(h.ledger)
        assert (await shown(h))["state"] == ("open" if later else "finished")
        if later:
            assert await refused(send(h, tap(card))) == ("thread_kept_open" if later == "keep_open" else "thread_revision_conflict")
            assert (await shown(h))["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", ["old", "fresh", "carried"])
async def test_a_hold_ends_what_was_shown_before_it_and_nothing_after(tmp_path, monkeypatch, frame):
    monkeypatch.setattr("thread_start._operator", lambda ledger, auth: OPERATOR["operator_principal"])
    async with live(tmp_path, preview=False) as h:
        old = fields(await shown(h))
        await reviewed(h, h.desk, keep_open_until="2099-01-01T00:00:00Z")
        fresh = fields(await shown(h))
        if frame == "carried":  # A later placement that says nothing of the hold sets none.
            waits(monkeypatch)
            assert await refused(h.ledger.request("thread.archive.v1", fresh, OPERATOR)) == "thread_report_pending"
            assert "finish_withdrawn" not in await reviewed(h, h.desk) and await task(h)
        elif frame == "old":
            assert await refused(h.ledger.request("thread.archive.v1", old, OPERATOR)) == "thread_revision_conflict"
        else:
            await h.ledger.request("thread.archive.v1", fresh, OPERATOR)
        assert (await shown(h))["state"] == ("finished" if frame == "fresh" else "open")


# -- the operator's message to the lead ----------------------------------------


@pytest.mark.parametrize("later", ["message", "hold", "fresh"])
def test_only_the_last_word_of_the_operator_closes_both(tmp_path, monkeypatch, later):
    async def scenario(w):
        h = w.h
        await save(h, h.thread, "close", "Close both")
        if later == "hold":
            await held_and_lifted(w)
        else:
            await save(h, h.thread, "wait", "Wait a moment")
        if later == "fresh":
            await save(h, h.thread, "now", "Now close both")
        assert await refused(finish(w, SEAT_B, operator_source="close", final="Done.")) == "thread_cleanup_unauthorized"
        assert await is_open(h) and await published(w) == []
        if later == "fresh":
            monkeypatch.setattr(h.composite, "broadcast", AsyncMock())
            assert (await finish(w, SEAT_B, operator_source="now", final="Done."))["state"] == "finished"
            # They stand in the thread. The open main chat showed them too, without the thread's name, until a reload.
            assert len(await published(w)) == 1
            assert not [frame for frame, in (call.args for call in h.composite.broadcast.await_args_list) if frame["type"] == "chat.event"]
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("later", ["chat", "unfiled", "thread"])
def test_a_later_word_counts_wherever_the_operator_writes_it(tmp_path, monkeypatch, later):
    async def body(c):
        c.h.composite.thread_ledger = c.ledger
        await ask(c, "close")
        if later == "thread":
            await save(c.h, c.tid, "wait", "Wait, one more question")
        else:
            await ask(c, "wait", tick=later == "chat")
        named = [["direct_message", c.sid, "close"]]
        assert await refused(close(c, members=named)) in ("thread_cleanup_unauthorized", "thread_revision_conflict")
        assert (await command(c.h, "show", c.tid, caller=c.desk))["state"] == "open" and await c.links() == {}
        await ask(c, "now")
        done = await close(c, operator_source="now", members=[["direct_message", c.sid, "now"]])
        assert done["state"] == "finished" and set(await c.links()) == {"now"}
    journey(tmp_path, monkeypatch, body)


def test_an_instruction_goes_with_its_thread_into_no_other(tmp_path, monkeypatch):
    async def scenario(w):
        h = w.h
        other = await opened(h, "Survivor")
        await save(h, h.thread, "close", "Close this and yourself")
        await merge(h, other)
        await command(h, "lead.set", other, stream=SEAT_B)
        assert await refused(finish(w, SEAT_B, thread_id=other, operator_source="close", final="Done.")) == "thread_cleanup_unauthorized"
        assert (await command(h, "show", other))["state"] == "open"
    case(tmp_path, monkeypatch, scenario)


async def main_chat(h, key, words):
    """A message as the apps send it to the main chat: the receipt has another ID than the message."""
    await h.composite.accept_input({"message": words, "optimistic_id": key, "request_id": "send-" + key}, desk_dispatch=False,
                                   operator_principal=OPERATOR["operator_principal"], operator_admission=lambda: OPERATOR["operator_principal"])
    async with asyncio.timeout(3):
        while not (route := await h.store.get_assistant_composite_route(stream_id=h.ledger.composite_stream, input_identity=key)
                   ) or (route["routing_state"], route["delivery_state"]) != ("resolved", "landed"):
            await asyncio.sleep(0.01)
    receipts = await h.store.read_feature(lambda conn: [tuple(row) for row in conn.execute(
        "SELECT to_stream_id,request_id FROM v2_send_receipts WHERE request_id IN (?,?)", (key, "send-" + key))])
    assert receipts == [(h.ledger.composite_stream, "send-" + key)]
    await tag(h, key, h.thread)


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["thread", "main", "hold", None])
async def test_a_close_message_from_the_main_chat_counts_like_any_other(tmp_path, later):
    async with live(tmp_path, preview=False) as h:
        h.composite.thread_ledger = h.ledger
        lead = dict(token_verified=True, stream_id=h.source[0], session_generation=h.source[1])

        def close(source):
            return rpc(h, "thread.finish", lead, thread_id=h.thread, operator_source=source, final="Done.")
        await main_chat(h, "close", "Close that thread and its agent")
        if later == "thread":
            await input_source(h, "wait", "Wait, one more question")
        elif later == "main":
            await main_chat(h, "wait", "Leave that thread open after all")
        elif later:
            await reviewed(h, h.desk, keep_open=True)
            await reviewed(h, h.desk, keep_open=False)
        if later:
            assert await refused(close("close")) == "thread_cleanup_unauthorized"
            assert (await shown(h))["state"] == "open"
            await main_chat(h, "now", "Now close it, and its agent")
        assert (await close("now" if later else "close"))["state"] == "finished"


@pytest.mark.parametrize("undo", [False, True])
@pytest.mark.parametrize("state", ["open", "finished"])
def test_a_merge_and_its_undo_end_what_was_said_before(tmp_path, monkeypatch, state, undo):
    """Whatever the other thread was before. What is said after it closes the thread."""
    async def scenario(w):
        h, w.h.tmux.has_session = w.h, AsyncMock(return_value=False)
        dest, h.thread = h.thread, await opened(h, "Another")
        if state == "finished":
            assert (await finish(w, request_id="source"))["state"] == "finished"
        if undo:
            await merge(h, dest)
            await save(h, dest, "both", "Close this combined thread and yourself")
            await rpc(h, "thread.merge.undo", OPERATOR, **await split(h, dest, "split", OPERATOR))
        else:
            await save(h, dest, "both", "Close this thread and yourself")
            await merge(h, dest)
        end = dict(thread_id=dest, final="I have closed both.")
        assert await refused(finish(w, SEAT_B, operator_source="both", **end)) == "thread_cleanup_unauthorized"
        assert (await command(h, "show", dest))["state"] == "open"
        await save(h, dest, "now", "Close it and yourself")
        assert (await finish(w, SEAT_B, operator_source="now", **end))["state"] == "finished"
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("by", ["operator", "desk"])
def test_only_the_operator_can_put_off_what_the_operator_asked_for(tmp_path, monkeypatch, by):
    async def scenario(w):
        h, due = w.h, (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        if by == "operator":  # While a message waits for its answer the desk cannot put the thread off.
            await save(h, h.thread, "close", "Close this and yourself")
        shown = await command(h, "show", h.thread)
        args = dict(thread_id=h.thread, request_id="later", expected_revision=shown["revision"], reason="Tomorrow", due_at=due)
        args |= dict(ruling_message_id="close") if by == "desk" else {}
        who = (OPERATOR["operator_principal"], None) if by == "operator" else (SEAT_A, h.gen[SEAT_A])
        await h.store.submit(lambda conn: in_transaction(conn, lambda: thread_registry.request(
            conn, h.ledger.composite_stream, "thread.defer", args, *who, desk_cleanup=by == "desk")))
        back = await h.store.submit(lambda conn: in_transaction(conn, lambda: lifecycle.due(
            conn, h.ledger.composite_stream, datetime.now(timezone.utc) + timedelta(days=2))))
        assert back and await is_open(h)
        words = await h.store.read_feature(lambda conn: lifecycle.later_words(conn, [h.thread]))
        assert len(words) == (by == "operator")
        if by == "desk":
            return
        assert await refused(finish(w, SEAT_B, operator_source="close", final="Done.")) == "thread_cleanup_unauthorized"
        await save(h, h.thread, "now", "Close it and yourself")
        assert (await finish(w, SEAT_B, operator_source="now", final="Done."))["state"] == "finished"
    case(tmp_path, monkeypatch, scenario)


# -- the update ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["hold", "not_now", None])
async def test_nothing_from_before_the_update_closes_a_thread(tmp_path, monkeypatch, later):
    """Neither a Delete nor a tap that arrives after it, whether or not something was said against it. A new one does."""
    monkeypatch.setattr("thread_start._operator", lambda ledger, auth: OPERATOR["operator_principal"])
    async with live(tmp_path) as h:
        h.composite.thread_ledger = h.ledger
        await old_version(h)
        card, old = await suggest(h), fields(await shown(h))
        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "later_word", lambda *args: None)  # The version before wrote none.
            if later == "hold":
                await reviewed(h, h.desk, keep_open=True)
                await reviewed(h, h.desk, keep_open=False)
            elif later:
                await send(h, tap(card, "not_now", key="no"))
        before = await task_facts(h)
        await started(h)
        assert await refused(h.ledger.request("thread.archive.v1", old, OPERATOR)) == "thread_revision_conflict"
        assert await refused(send(h, tap(card, key="late"))) == "thread_revision_conflict"
        assert await is_open(h)
        assert await task_facts(h) == before  # A review or a card of the thread as it stands is still good.
        seen = await shown(h)
        await started(h)
        assert (await shown(h))["revision"] == seen["revision"]  # Only the first start of this version does it.
        fresh = dict(fields(seen), request_id="fresh")
        receipt = await h.ledger.request("thread.archive.v1", fresh, OPERATOR)
        await old_version(h)
        await started(h)
        assert receipt["state"] == "finished" and await h.ledger.request("thread.archive.v1", fresh, OPERATOR) == receipt


# -- one finish takes the place of another -------------------------------------


@pytest.mark.parametrize("second", [False, True])
@pytest.mark.parametrize("first", ["web", "phone"])
def test_no_delete_from_before_a_hold_comes_back(tmp_path, monkeypatch, first, second):
    file_store(tmp_path, monkeypatch)

    async def scenario(h):
        h.thread = tid = await led(h)
        h.ledger.questions_path = str(tmp_path / "notify.db")
        async with desk(h, tmp_path, monkeypatch) as d, services(h, tmp_path) as (_, assets):
            one, two = (d.web, d.phone) if first == "web" else (d.phone, d.web)
            old = await show(one, tid)
            async with assets._review_lock:
                for number, client in enumerate((one, two) if second else (one,)):
                    assert (await archive(client, old, request_id=f"delete-{number}"))["error_code"] == "thread_review_busy"
                assert (await reviewed(h, seat(h, SEAT_A), keep_open=True))["finish_withdrawn"] and not await task(h)
            assert (await show(two, tid))["revision"] != old["revision"]
            for number in range(1 + second):
                again = await archive((one, two)[number], old, request_id=f"delete-{number}")
                assert again["error_code"] == ("thread_revision_conflict" if second and not number else "thread_kept_open")
                assert (await show(one, tid))["state"] == "open"
            assert (await archive(two, await show(two, tid), request_id="delete-fresh"))["state"] == "finished"
    _run(tmp_path, scenario, front_desk=True)


@pytest.mark.parametrize("second", [False, True])
def test_no_instruction_to_the_lead_comes_back_after_a_hold(tmp_path, monkeypatch, second):
    async def scenario(w):
        reasons = waits(monkeypatch)
        assert (await close_both(w, request_id="both"))["wait_code"]
        if second:
            assert (await finish(w, request_id="desk"))["wait_code"]
        await held_and_lifted(w)
        reasons.clear()
        for extra in ({}, dict(request_id="both"), dict(request_id="other")):
            said = await refused(finish(w, SEAT_B, operator_source="close", final="All set. The legend is on the map.", **extra))
            assert said == ("thread_revision_conflict" if second else "thread_kept_open") and await is_open(w.h)
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("hold", [True, False])
def test_no_weaker_finish_pushes_out_the_operators_delete(tmp_path, monkeypatch, hold):
    """A Delete is stronger than a hold. The desk's finish would wait for the hold, so it leaves the Delete alone."""
    async def scenario(w):
        h = w.h
        async with desk(h, tmp_path, monkeypatch) as page:
            if hold:
                await reviewed(h, w.auth(SEAT_A), keep_open=True)
            reasons = waits(monkeypatch)
            assert (await archive(page.phone, await show(page.phone, h.thread), request_id="d1"))["error_code"] == "thread_report_pending"
            before = tuple(await w.task())
            if not hold:
                reasons.clear()
                assert (await finish(w, request_id="desk"))["state"] == "finished"
                return
            with pytest.raises(VerbError, match="thread_operator_finish_waiting: The operator has already asked"):
                await finish(w, request_id="desk")
            assert tuple(await w.task()) == before
            reasons.clear()
            await w.pass_(600)
            assert not await is_open(h)
    case(tmp_path, monkeypatch, scenario)


def test_a_check_that_fails_says_nothing_about_the_finish_that_came_in_between(tmp_path, monkeypatch):
    async def scenario(w):
        h, facts, write = w.h, thread_duties.review_facts, w.h.ledger.write
        waits(monkeypatch)
        await finish(w, request_id="first")

        async def between(step, **options):
            monkeypatch.setattr(h.ledger, "write", write)
            await finish(w, request_id="second")
            return await write(step, **options)

        async def unread(*args):
            monkeypatch.setattr(thread_duties, "review_facts", facts)
            monkeypatch.setattr(h.ledger, "write", between)
            raise ValueError("thread_ledger_source_unavailable")

        monkeypatch.setattr(thread_duties, "review_facts", unread)
        w.later = 90
        await staffing.retry(h.ledger)
        assert json.loads((await w.task())["finish_intent"])["request_id"] == "second"
        assert await refused(finish(w, request_id="first")) == "thread_revision_conflict"
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("why", ["update", "word", "hold", "other"])
def test_an_agent_reads_why_a_close_message_no_longer_counts(tmp_path, monkeypatch, why):
    async def scenario(w):
        h = w.h
        await save(h, h.thread, "close", "Close this thread and yourself.")
        if why == "update":
            await old_version(h)
            await started(h)
        elif why == "word":
            await save(h, h.thread, "more", "One more question first.")
        elif why == "hold":
            await held_and_lifted(w)
        with pytest.raises(VerbError) as error:
            await finish(w, SEAT_B, operator_source="no-such-message" if why == "other" else "close", final="Done.")
        code, _, words = str(error.value).partition(": ")
        assert code == "thread_cleanup_unauthorized"
        assert ("before the last update" in words) == (why == "update")
        assert ("after that message" in words) == (why in ("word", "hold"))
        assert ("Ask the operator" in words) == (why != "other")
        await save(h, h.thread, "now", "Now close the thread and yourself.")
        assert (await finish(w, SEAT_B, operator_source="now", final="Done."))["state"] == "finished"
    case(tmp_path, monkeypatch, scenario)


def test_a_deferral_that_the_operator_approved_is_their_word(tmp_path, monkeypatch):
    async def scenario(w):
        h, auth = w.h, w.auth(SEAT_A)
        h.tmux.has_session = AsyncMock(return_value=False)
        h.ledger.questions_path = str(tmp_path / "ruling.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            await save(h, h.thread, "close", "Close this thread and yourself.")
            args = dict(thread_id=h.thread, reason="Please leave it for later", ruling_id="q-later", due_at=FUTURE,
                        expected_revision=(await command(h, "show", h.thread))["revision"])
            card = (await h.ledger.request("thread.proposal", dict(args, action="thread.defer"), auth))["question"]
            db.create_agent_question(envelope={**card, "producer_stream_id": SEAT_A, "producer_session_generation": h.gen[SEAT_A]})
            db.answer_agent_question_for_notification(db.get_agent_question("q-later")["notification_id"], dict(
                actor_class="direct_operator", actor_verified=True, selections=["approve"]))
            assert (await h.ledger.request("thread.defer", dict(args, request_id="later"), auth))["state"] == "parked"
            assert await tick(h, FUTURE) and await is_open(h)
            assert await refused(finish(w, SEAT_B, operator_source="close", final="Done.")) == "thread_cleanup_unauthorized"
            await save(h, h.thread, "now", "Now close the thread and yourself.")
            assert (await finish(w, SEAT_B, operator_source="now", final="Done."))["state"] == "finished"
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("confirmed", [True, False])
def test_a_thread_that_a_message_woke_goes_on_only_when_somebody_reopens_it(tmp_path, monkeypatch, confirmed):
    async def scenario(w):
        h = w.h
        h.tmux.has_session = AsyncMock(return_value=False)
        await decide(h, h.thread, "defer", "later", due_at=FUTURE)
        await save(h, h.thread, "close", "Close this thread and yourself.")
        if confirmed:
            await decide(h, h.thread, "reopen", "resume")
            assert await refused(finish(w, SEAT_B, operator_source="close", final="Done.")) == "thread_cleanup_unauthorized"
            await save(h, h.thread, "now", "Now close the thread and yourself.")
        assert (await finish(w, SEAT_B, operator_source="now" if confirmed else "close", final="Done."))["state"] == "finished"
    case(tmp_path, monkeypatch, scenario)


# -- the desk's own command ----------------------------------------------------


@pytest.mark.parametrize("named", [True, False])
def test_a_repeat_of_the_desk_is_known_by_its_id(tmp_path, monkeypatch, named):
    """One call of the program has one ID, also when its answer was lost. Without one only the state can tell."""
    async def scenario(w):
        h, reasons, own = w.h, waits(monkeypatch), dict(request_id="call-1") if named else {}
        assert (await finish(w, **own))["wait_code"]
        await reviewed(h, w.auth(SEAT_A), keep_open=True)
        assert await refused(finish(w, **own)) == "thread_kept_open" and not await task(h)
        await reviewed(h, w.auth(SEAT_A), keep_open=False)
        reasons.clear()
        if named:
            h.composite.thread_ledger, _ = await restart(h, h.ledger)
            assert await refused(finish(w, **own)) == "thread_kept_open" and await is_open(h)
        assert (await finish(w, **(dict(request_id="call-2") if named else {})))["state"] == "finished"
    case(tmp_path, monkeypatch, scenario)


# -- what the desk hears of a Delete that ended --------------------------------


async def merge(h, survivor):
    await h.store.put("thread.close.check", "off")  # Keep the prior instruction unsaved across the merge.
    one, two = [await command(h, "show", key) for key in (h.thread, survivor)]
    await rpc(h, "thread.merge", OPERATOR, thread_id=h.thread, request_id="merge", survivor_id=survivor, reason="Same",
              expected_revision=one["revision"], expected_survivor_revision=two["revision"])


@pytest.mark.parametrize("before", [True, False])
def test_a_delete_that_ended_is_named_where_the_desk_looks(tmp_path, monkeypatch, before):
    async def scenario(w):
        h = w.h
        survivor = await opened(h, "Survivor")
        async with desk(h, tmp_path, monkeypatch) as page:
            waits(monkeypatch)
            assert (await archive(page.phone, await show(page.phone, h.thread), request_id="d1"))["error_code"]
            if before:  # It has ended already when the thread is merged.
                await save(h, h.thread, "more", "Wait, one more question")
                await w.pass_(600)
                [item] = [item for item in await w.due() if item["thread_id"] == h.thread]
                assert 'The operator\'s Delete of 20' in item["text"] and "Something new happened" in item["text"]
            await merge(h, survivor)
            await w.pass_(1200)
            [item] = [item for item in await w.due() if item["thread_id"] == survivor]
            assert 'for "Notes" ended without closing it.' in item["text"]
            assert ("Something new happened" if before else "combined into another one") in item["text"]
            assert "thread-ledger thread finish " + survivor in item["text"]
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("by", ["operator", "desk"])
def test_a_hold_of_the_desk_names_the_delete_it_ends(tmp_path, monkeypatch, by):
    async def scenario(w):
        h = w.h
        async with desk(h, tmp_path, monkeypatch) as page:
            waits(monkeypatch)
            if by == "operator":
                assert (await archive(page.phone, await show(page.phone, h.thread), request_id="d1"))["error_code"]
            else:
                assert (await finish(w))["wait_code"]
            held = await reviewed(h, w.auth(SEAT_A), keep_open=True)
            assert held["finish_withdrawn"] is True and "The finish that was waiting is withdrawn" in held["text"]
            assert ("It was the operator's Delete of 20" in held["text"]) is (by == "operator")
            # The desk knows it from its own answer. A task would ask for a finish that the hold refuses.
            assert not await w.due() and not await task(h)
    case(tmp_path, monkeypatch, scenario)
