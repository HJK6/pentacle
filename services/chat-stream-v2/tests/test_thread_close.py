"""Closure preserves thread-owned work under the live ledger and producer locks."""

import asyncio
import json

import pytest

import test_send_semantics
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_B, SENDER, _run
from test_thread_answer import ANSWER, answer, assigned, seat, status
from test_thread_assets import ask, publish, setup, answer as answer_question, enable as enable_assets
from test_thread_record import opened, rpc, show
from test_thread_wake import FUTURE, decide, race
from test_thread_registry import OPERATOR
from thread_items import items

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize("action", ["finish", "retire", "legacy"])
def test_close_cannot_discard_an_unanswered_request(tmp_path, monkeypatch, action):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        _, item, _ = await assigned(h)
        identity = item["thread_id"]
        if action == "legacy":
            await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        before = await show(h, identity)
        if action == "retire":
            with pytest.raises(VerbError, match="thread_pending_reply"):
                await decide(h, identity, action, "close", evidence="receipt")
            assert (await show(h, identity))["revision"] == before["revision"]
        else:
            if action == "legacy":
                await rpc(h, "thread.finish", thread_id=identity)
            else:
                await decide(h, identity, action, "close", evidence="receipt")
            assert (await show(h, identity))["state"] == "finished"
            row = (await items(h))["request"]
            assert row["source_id"] == f"{identity}:request:{item['request_id']}"
        assert (await status(h, item))["state"] == "saved"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["question", "report"])
def test_close_keeps_the_card_of_an_earlier_lead(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            if kind == "question":
                assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.ask.ok"
            else:
                assert (await assets.asset(publish(h, identity)))["type"] == "asset.publish.ok"
            await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
            assert (await decide(h, identity, "finish", "close", evidence="receipt"))["state"] == "finished"
            assert (await items(h)).keys() == {kind}
            if kind == "question":
                assert (await notify._db.call("get_agent_question", "q-public"))["state"] == "open"
            else:
                assert (await review(assets, "get"))["asset"]["review_status"] == "pending_review"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("final_first", [True, False])
def test_close_and_registered_final_use_writer_order(tmp_path, monkeypatch, final_first):
    monkeypatch.chdir(tmp_path)
    # Separate feature reads from the actual Store writer admission barrier.
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "close.db")))

    async def journey(h):
        _, item, sequence = await assigned(h)
        identity = item["thread_id"]

        version = (await show(h, identity))["revision"]

        async def close():
            args = dict(thread_id=identity, request_id="close", reason="Done", expected_revision=version, evidence="receipt")
            if final_first:
                with pytest.raises(VerbError, match="thread_revision_conflict"):
                    await rpc(h, "thread.finish", **args)
            else:
                assert (await rpc(h, "thread.finish", **args))["state"] == "finished"

        async def late():
            # The desk has the message now. Two answers to it must not be possible.
            with pytest.raises(VerbError, match="thread_"):
                await rpc(h, ANSWER, seat(h), request_id="final", **answer(item, sequence))

        if final_first:
            await race(h, monkeypatch, rpc(h, ANSWER, seat(h), request_id="final", **answer(item, sequence)), close())
        else:
            await race(h, monkeypatch, close(), late())
            assert (await status(h, item))["state"] == "saved" and set(await items(h)) == {"request"}
            return
        assert (await status(h, item))["state"] == "answered"
        assert (await show(h, identity))["state"] == "open"
        closed = await decide(h, identity, "finish", "close", evidence="receipt")
        assert closed["state"] == "finished"
        history = await rpc(h, "timeline", thread=identity, full=True)
        assert sum(e["entry_kind"] == "publication" for e in history["entries"]) == 1

    _run(tmp_path, journey, front_desk=True)


def test_security_stop_cannot_be_dropped_or_run_by_closure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, item, sequence = await assigned(h)
        identity = item["thread_id"]

        def stop(conn):
            with conn:
                conn.execute("""UPDATE v2_assistant_composite_routes SET error_code='thread_work_security_refused'
                    WHERE dispatch_id=?""", (item["dispatch_id"],))

        await ledger.write(stop)
        with pytest.raises(VerbError, match="thread_pending_reply"):
            await decide(h, identity, "retire", "retire", drop=[item["request_id"]])
        with pytest.raises(VerbError, match="thread_work_security_refused"):
            await rpc(h, ANSWER, seat(h), request_id="final", **answer(item, sequence))
        await rpc(h, "thread.lead.set", thread_id=identity, stream=SENDER)
        assert (await decide(h, identity, "defer", "wait", due_at=FUTURE))["state"] == "parked"
        assert (await decide(h, identity, "finish", "finish", evidence="receipt"))["state"] == "finished"
        assert (await items(h))["request"]["label"].startswith("Decide on the message held after a refusal")
        assert (await status(h, item))["state"] == "saved"
        assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


async def review(assets, verb, **args):
    return await assets.asset({"type": "asset." + verb, "_auth_context": OPERATOR, "stream_id": SENDER,
                               "asset_id": "findings", "expected_revision": 1, **args})


def test_closed_report_stays_readable_without_new_decisions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, _, assets):
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.publish.ok"
            assert (await review(assets, "review.set", review_status="approved"))["type"] == "asset.review.set.ok"
            await h.queue.drain_once(force=True)
            assert (await decide(h, identity, "finish", "close", evidence="receipt"))["state"] == "finished"
            assert (await review(assets, "get"))["type"] == "asset.get.ok"
            after = await review(assets, "review.set", review_status="pending_review")
            assert after["error_code"] == "asset_unauthorized", after

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["question", "report"])
def test_unassigned_item_survives_switch_off_then_resolves(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            if kind == "question":
                assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.ask.ok"
            else:
                assert (await assets.asset(publish(h, identity)))["type"] == "asset.publish.ok"
            await rpc(h, "thread.lead.clear", thread_id=identity)
            await enable_assets(h, "off")
            await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
            other = await opened(h, "Unrelated")
            assert (await rpc(h, "thread.finish", thread_id=other))["state"] == "finished"
            if kind == "question":
                await answer_question(notify)
                await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
                await notify.recover_once()
                assert await h.queue.drain_once(force=True) == 1
                assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
                question = await notify._db.call("get_agent_question", "q-public")
                assert question["state"] == "consumed" and question["answer"]["selections"] == ["yes"]
            else:
                await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
                assert (await review(assets, "review.set", review_status="approved"))["type"] == "asset.review.set.ok"
            await h.queue.drain_once(force=True)
            assert (await rpc(h, "thread.finish", thread_id=identity))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


async def schema_two(h, identity, notify, assets, *, author=SENDER, card=True):
    from test_report_cards_real_assets import _card
    from test_typed_question_cards import _ask

    body = json.dumps({"schema_version": 2, "title": "Findings", "sections": [
        {"id": "first", "title": "First", "needs_decision": True, "blocks": []}]})
    record = dict(publish(h, identity), body=body, stream_id=author, _auth_context=seat(h, author))
    assert (await assets.asset(record))["type"] == "asset.publish.ok"
    if card:
        question = _ask(_card(author, 1, asset_id="findings"), "review", producer=author, generation=h.gen[author])
        assert (await notify.prompt(dict(question, thread_id=identity)))["type"] == "prompt.ask.ok"


def test_schema_two_decision_and_delivery_are_distinct(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PENTACLE_REPORT_SCHEMA_2", "1")

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await schema_two(h, identity, notify, assets, card=False)
            with pytest.raises(VerbError, match="thread_report_pending"):
                await decide(h, identity, "retire", "closed")

            from test_report_cards_real_assets import _card
            from test_typed_question_cards import _ask
            q = _ask(_card(SENDER, 1, asset_id="findings"), "review", producer=SENDER, generation=h.gen[SENDER])
            assert (await notify.prompt(dict(q, thread_id=identity)))["type"] == "prompt.ask.ok"
            accepted = await review(assets, "section.accept", section_id="first", accepted=True)
            assert accepted["type"] == "asset.section.accept.ok", accepted
            original = assets._call

            async def interrupted(method, **kwargs):
                if method != "finish_submit":
                    return await original(method, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(assets, "_call", interrupted)
                sent = await review(assets, "review.submit", submit_id="final", question_id="review")
                assert sent["outcome"] == "accept"
                assert await notify.open_report_question(SENDER, "findings") is None
                await h.queue.drain_once(force=True)
            assert await assets._call("submit_pending", submit_id="final")
            waits = await decide(h, identity, "finish", "closed", evidence="receipt")
            assert waits["wait_code"] == "thread_report_pending" and waits["state"] == "open"
            await assets.recover_submits()
            assert not await assets._call("submit_pending", submit_id="final")
            assert (await decide(h, identity, "finish", "closed", evidence="receipt"))["state"] == "finished"
    _run(tmp_path, journey, front_desk=True)


def test_review_submit_prompt_and_close_do_not_deadlock(tmp_path, monkeypatch):
    _review_submit_and_close_order(tmp_path, monkeypatch, barrier="preflight")


def test_saved_review_submit_delivery_allows_independent_close(tmp_path, monkeypatch):
    _review_submit_and_close_order(tmp_path, monkeypatch, barrier="delivery")


def _review_submit_and_close_order(tmp_path, monkeypatch, *, barrier):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PENTACLE_REPORT_SCHEMA_2", "1")

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.publish.ok"
            assert (await review(assets, "review.set", review_status="approved"))["type"] == "asset.review.set.ok"
            await h.queue.drain_once(force=True)
            independent = await opened(h, "No report")
            other = await opened(h, "Concurrent review")
            await rpc(h, "thread.lead.set", thread_id=other, stream=SEAT_B)
            await schema_two(h, other, notify, assets, author=SEAT_B)
            accepted = await review(assets, "section.accept", stream_id=SEAT_B, section_id="first", accepted=True)
            assert accepted["type"] == "asset.section.accept.ok"

            lifecycle = h.sessions._lifecycle_lock(*h.sessions.split(SENDER))
            acquire = lifecycle.acquire
            check = notify.check_report_submit
            deliver = assets._deliver_submit
            closing, asking, entered = (asyncio.Event() for _ in range(3))
            release_close, release_submit = asyncio.Event(), asyncio.Event()

            async def hold_close():
                if closing.is_set():
                    asking.set()
                    return await acquire()
                await acquire()
                closing.set()
                await release_close.wait()
                return True

            async def hold_preflight(*args, **kwargs):
                if barrier == "preflight":
                    entered.set()
                    await release_submit.wait()
                return await check(*args, **kwargs)

            async def hold_delivery(receipt):
                if barrier == "delivery" and receipt["result"]["submit_id"] == "submitted":
                    assert await assets.pending_feedback("submitted")
                    entered.set()
                    await release_submit.wait()
                return await deliver(receipt)

            with monkeypatch.context() as patch:
                patch.setattr(lifecycle, "acquire", hold_close)
                patch.setattr(notify, "check_report_submit", hold_preflight)
                patch.setattr(assets, "_deliver_submit", hold_delivery)
                try:
                    close = asyncio.create_task(decide(h, identity, "finish", "close", evidence="receipt"))
                    await asyncio.wait_for(closing.wait(), 3)
                    prompt = asyncio.create_task(notify.prompt(ask(h, identity)))
                    await asyncio.wait_for(asking.wait(), 3)
                    submit = asyncio.create_task(review(assets, "review.submit", stream_id=SEAT_B,
                                                        submit_id="submitted", question_id="review"))
                    await asyncio.wait_for(entered.wait(), 3)
                    assert lifecycle.locked() and notify._host_transfer_lock.locked()
                    assert assets._review_lock.locked() is (barrier == "preflight")
                    assert (await decide(h, independent, "retire", "unrelated"))["state"] == "finished"
                    release_close.set()
                    if barrier == "preflight":
                        assert (await asyncio.wait_for(close, 3))["wait_code"] == "thread_review_busy"
                        assert (await show(h, identity))["state"] == "open"
                    else:
                        result = await asyncio.wait_for(close, 3)
                        assert result["state"] == "finished", result
                        assert await assets.pending_feedback("submitted")
                finally:
                    release_close.set()
                    release_submit.set()
                asked, sent = await asyncio.wait_for(asyncio.gather(prompt, submit), 3)
                assert sent["outcome"] == "accept", sent
                if barrier == "preflight":
                    assert asked["type"] == "prompt.ask.ok", asked
                else:
                    assert asked["type"] == "prompt.error", asked
            assert not lifecycle.locked() and not assets._review_lock.locked()

            if barrier == "preflight":
                assert (await show(h, identity))["state"] == "open"
                await answer_question(notify)
                await h.queue.drain_once(force=True)
                await rpc(h, "thread.lead.clear", thread_id=identity)
                with pytest.raises(VerbError, match="thread_revision_conflict"):  # The thread went on, so that decision is over.
                    await decide(h, identity, "finish", "close", evidence="receipt")
                assert (await decide(h, identity, "finish", "close-again", evidence="receipt"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


def test_reused_author_does_not_own_the_previous_threads_question(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.ask.ok"
            await rpc(h, "thread.lead.clear", thread_id=identity)
            other = await opened(h, "Unrelated")
            await rpc(h, "thread.lead.set", thread_id=other, stream=SENDER)
            assert (await decide(h, other, "finish", "done", evidence="receipt"))["state"] == "finished"
            with pytest.raises(VerbError, match="thread_question_pending"):
                await decide(h, identity, "retire", "pending")

    _run(tmp_path, journey, front_desk=True)


def test_cancelled_close_holds_locks_until_writer_finishes(tmp_path, monkeypatch):
    import threading
    import thread_duties

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.publish.ok"
            assert (await review(assets, "review.set", review_status="approved"))["type"] == "asset.review.set.ok"
            await h.queue.drain_once(force=True)
            lifecycle = h.sessions._lifecycle_lock(*h.sessions.split(SENDER))
            entered, resume = threading.Event(), threading.Event()
            transfer = thread_duties.transfer
            acquire = assets._review_lock.acquire
            queued = asyncio.Event()

            def hold(conn, *args):
                result = transfer(conn, *args)
                assert conn.in_transaction
                entered.set()
                assert resume.wait(5)
                return result

            async def wait_review():
                if entered.is_set():
                    queued.set()
                return await acquire()

            with monkeypatch.context() as patch:
                patch.setattr(thread_duties, "transfer", hold)
                patch.setattr(assets._review_lock, "acquire", wait_review)
                close = asyncio.create_task(decide(h, identity, "finish", "close", evidence="receipt"))
                try:
                    assert await asyncio.to_thread(entered.wait, 3)
                    close.cancel()
                    reader = asyncio.create_task(review(assets, "get"))
                    await asyncio.wait_for(queued.wait(), 3)
                    assert lifecycle.locked() and assets._review_lock.locked()
                    assert not reader.done() and not close.done()
                finally:
                    resume.set()
                with pytest.raises(asyncio.CancelledError):
                    await close
                assert (await asyncio.wait_for(reader, 3))["type"] == "asset.get.ok"
            assert not assets._review_lock.locked() and not lifecycle.locked()
            assert (await show(h, identity))["state"] == "finished"
            assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.error"
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.error"

    _run(tmp_path, journey, front_desk=True)


def test_v1_question_keeps_its_agent_and_unbound_report_does_not(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            ordinary = publish(h, identity)
            del ordinary["thread_id"]
            assert (await assets.asset(ordinary))["type"] == "asset.publish.ok"
            legacy = ask(h, identity, "legacy")
            del legacy["thread_id"]
            assert (await notify.prompt(legacy))["type"] == "prompt.ask.ok"
            closed = await decide(h, identity, "finish", "close", evidence="receipt")
            assert (closed["state"], closed["agent"]) == ("finished", "closing") and not await items(h)
            assert (await h.store.fetch_session(*SENDER.split(":")))["status"] == "open"
            await notify.expire_questions_for_closed_producer(SENDER, generation=h.gen[SENDER])
            assert (await notify._db.call("get_agent_question", "legacy"))["state"] == "expired"

    _run(tmp_path, journey, front_desk=True)


def test_review_waiter_has_priority_and_close_can_retry(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.publish.ok"
            assert (await review(assets, "review.set", review_status="approved"))["type"] == "asset.review.set.ok"
            await h.queue.drain_once(force=True)
            lock = assets._review_lock
            await lock.acquire()
            acquire = lock.acquire
            waiting = asyncio.Event()

            async def enter():
                if not waiting.is_set():
                    waiting.set()
                else:
                    # A prior waiter is scheduled but has not resumed. locked() is false.
                    lock.release()
                    assert not lock.locked()
                return await acquire()

            with monkeypatch.context() as patch:
                patch.setattr(lock, "acquire", enter)
                reader = asyncio.create_task(review(assets, "get"))
                await asyncio.wait_for(waiting.wait(), 3)
                waits = await decide(h, identity, "finish", "close", evidence="receipt")
                assert waits["wait_code"] == "thread_review_busy"
                assert (await asyncio.wait_for(reader, 3))["type"] == "asset.get.ok"
            assert not lock.locked()
            assert (await decide(h, identity, "finish", "close", evidence="receipt"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


def test_legacy_finish_rechecks_even_a_return_to_the_same_lead(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
            original = h.store.read_feature
            changed = False

            async def replace_before_lock(fn, **kwargs):
                nonlocal changed
                result = await original(fn, **kwargs)
                if fn.__name__ == "scope" and not changed:
                    changed = True
                    await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
                    await rpc(h, "thread.lead.set", thread_id=identity, stream=SENDER)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(h.store, "read_feature", replace_before_lock)
                with pytest.raises(VerbError, match="thread_revision_conflict"):
                    await rpc(h, "thread.finish", thread_id=identity)
            assert changed and (await show(h, identity))["state"] == "open"
            assert (await rpc(h, "thread.finish", thread_id=identity))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


def test_consumed_report_card_decides_only_its_own_revision(tmp_path, monkeypatch):
    from test_report_cards_real_assets import _body, _card
    from test_typed_question_cards import _ask

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.publish.ok"
            card = _ask(_card(SENDER, 1, asset_id="findings"), "review", producer=SENDER, generation=h.gen[SENDER])
            assert (await notify.prompt(dict(card, thread_id=identity)))["type"] == "prompt.ask.ok"
            response = await notify.prompt({"type": "prompt.answer", "question_id": "review",
                                            "selections": ["accept"], "_auth_context": OPERATOR})
            assert response["type"] == "prompt.answer.ok"
            assert await h.queue.drain_once(force=True) == 1
            assert (await decide(h, identity, "finish", "first", evidence="receipt"))["state"] == "finished"
            from test_thread_registry import desk_reopen
            await desk_reopen(h, identity, "later")
            await rpc(h, "thread.lead.set", thread_id=identity, stream=SENDER)
            updated = await assets.asset(dict(publish(h, identity), body=_body("Second")))
            assert updated["asset"]["revision"] == 2
            assert (await decide(h, identity, "finish", "second", evidence="receipt"))["state"] == "finished"
            assert json.loads((await items(h))["report"]["source_id"].partition("report:")[2]) == [SENDER, "findings", 2]

    _run(tmp_path, journey, front_desk=True)
