"""Protected assistant replies that encounter a terminal question or a recovery error."""
import asyncio
from contextlib import asynccontextmanager
import json
import sqlite3
import time

import pytest

import test_send_semantics
from store import Store
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, _run
from test_question_contract_d3 import _ask
from test_thread_assets import services
from test_thread_cutover import cutoff
from test_thread_direct import install_transcript, prepare
from test_thread_record import enable, rpc
from test_thread_registry import OPERATOR
from test_thread_start import clients
import thread_tags


pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
HOME_SEND = {"stream_id": COMPOSITE_CHAT, "thread_home_v2": True}


@asynccontextmanager
async def protected_home(h, tmp_path, monkeypatch):
    h.composite.thread_ledger, _ = await prepare(h)
    install_transcript(h, monkeypatch)
    h.ledger.questions_path = str(tmp_path / "notifications.db")
    await enable(h)
    await cutoff(h)
    assert (await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on"))["value"] == "on"
    assert (await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="on"))["value"] == "on"
    delivered = []

    async def dispatch(route):
        delivered.append(route["input_identity"])
        return {"delivery": "landed"}

    h.composite.dispatch = dispatch
    h.composite.home_question_state = h.server._assistant_home_question_state
    h.composite.question_answer = h.server._assistant_question_answer
    h.composite.question_comments = h.server._assistant_question_comments
    h.composite.home_question_recover = h.server._recover_assistant_home_question
    monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
    async with services(h, tmp_path) as (notify, _), clients(h, tmp_path) as devices:
        async with operator(h, devices[0][1]) as web:
            opening = await web.rpc("send", **HOME_SEND, msg_id="opening", message="Example request")
            assert opening.get("receipt_id"), opening
            home = json.loads((await input_row(h, "opening"))["route_json"])["home_thread_id"]
            await h.composite._run_worker()
            assert delivered == ["opening"]
            yield web, notify, home, delivered


async def open_question(h, home, question_id, *, ttl_seconds=None, source=None):
    source = source or _ask(question_id, producer=SEAT_A)
    if ttl_seconds is not None:
        source["envelope"]["ttl_seconds"] = ttl_seconds
    auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
    response = await h.server._assistant_question_operation("question.open", {
        "composite_stream_id": COMPOSITE_CHAT,
        "request_id": "open-" + question_id,
        "_auth_context": auth,
        "payload": {"thread_id": home, "envelope": source["envelope"], "actions": source["actions"]},
    })
    assert response["type"] == "prompt.ask.ok", response
    assert response["notification"]["question"]["assistant_home"]


@pytest.mark.parametrize("comments", ["pins", "none", "unreadable", "store_starting"])
def test_the_front_desk_learns_where_the_comments_of_its_review_are(tmp_path, monkeypatch, comments):
    import test_design_review_comments as design
    from test_typed_question_cards import _ask as ask_card

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "no-library"))
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        async with protected_home(h, tmp_path, monkeypatch) as (web, notify, home, delivered):
            await open_question(h, home, "q-look", source=ask_card(design.review_case(), "q-look", producer=SEAT_A))
            if comments != "none":
                for n in range(2):
                    saved = await design.pin(notify.report_assets, "q-look", f"Pin {n}", x=n / 4, auth=OPERATOR)
                    assert saved["type"] == "asset.comment.add.ok", saved
            if comments == "unreadable":
                async def broken(_):
                    raise sqlite3.OperationalError("disk I/O error")
                monkeypatch.setattr(notify, "design_comments_line", broken)
            sent = await web.rpc("send", **HOME_SEND, msg_id="answer", message="Looks good, see my notes",
                                 reply_to_question_id="q-look")
            assert sent.get("receipt_id"), sent
            if comments == "store_starting":
                # A service start recovers the front desk's queue before the question store is open.
                opened, notify._db._store = notify._db._store, None
                notify._ready.clear()
                worker = asyncio.create_task(h.composite._run_worker())
                await asyncio.to_thread(time.sleep, 0.5)
                notify._db._store = opened
                notify._ready.set()
                await worker
            else:
                await h.composite._run_worker()
            # The answer reaches the desk in every case, as the operator wrote it.
            assert delivered == ["opening", "answer"]
            envelope = json.loads((await input_row(h, "answer"))["route_json"])["direct_envelope"]
            assert envelope["original_input"] == {"text": "Looks good, see my notes", "attachments": []}
            head = envelope["wire_body"].split("<assistant-original-input-json>")[0].splitlines()
            named = [line for line in head if line.startswith("comments=")]
            assert named == (["comments=2, read them with: agent-orch asset comments design-review-q-look"]
                             if comments in ("pins", "store_starting") else [])

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("settlement", ["same_answer", "competing_answer", "cancel", "expiry"])
def test_admitted_reply_finishes_after_question_settlement(tmp_path, monkeypatch, settlement):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        async with protected_home(h, tmp_path, monkeypatch) as (web, notify, home, delivered):
            question_id = "question"
            input_id = "answer"
            await open_question(h, home, question_id, ttl_seconds=120 if settlement == "expiry" else None)
            original = h.composite.question_answer
            answer_results = []

            async def settle_after_admission(qid, body, source):
                route = await input_row(h, input_id)
                assert route["routing_state"] == "queued"
                assert json.loads(route["route_json"])["home_question_answer_pending"] is True
                if settlement == "competing_answer":
                    # Let an earlier admitted USER source win the specialist write.
                    winner = await original(qid, "Example request", {**source, "request_id": "opening"})
                    assert winner["ok"] and winner["source_confirmed"], winner
                elif settlement == "cancel":
                    result = await notify.prompt({"type": "prompt.cancel", "question_id": qid,
                                                  "_auth_context": OPERATOR})
                    assert result["type"] == "prompt.cancel.ok", result
                elif settlement == "expiry":
                    question = await notify._db.call("get_agent_question", qid)
                    nid = question["notification_id"]
                    notification = await notify._db.call("get_notification", nid)
                    assert notification["expires_at"]
                    # Advance only the expiry sweep to the card's exact deadline.
                    expired = await notify._db.call("expire_due", now=notification["expires_at"])
                    assert expired == [nid], expired
                reply = await original(qid, body, source)
                answer_results.append((reply["ok"], reply["source_confirmed"]))
                assert reply["source_confirmed"] is (settlement == "same_answer"), reply
                return reply

            frame = {**HOME_SEND, "msg_id": input_id, "message": "Example response",
                     "reply_to_question_id": question_id}
            with monkeypatch.context() as patch:
                patch.setattr(h.composite, "question_answer", settle_after_admission)
                first = await web.rpc("send", **frame, request_id="initial-answer")
            assert first.get("receipt_id"), first
            expected = {
                "same_answer": "answered", "competing_answer": "answered",
                "cancel": "dismissed", "expiry": "expired",
            }[settlement]
            first_question = await notify._db.call("get_agent_question", question_id)
            assert first_question["state"] == expected, first_question["state"]
            for _ in range(2):
                await h.composite._run_worker()
            replay = await web.rpc("send", **frame, request_id="answer-replay")
            assert replay.get("receipt_id") == first["receipt_id"], replay
            await h.composite._run_worker()
            row = await input_row(h, input_id)
            payload = json.loads(row["route_json"])
            question = await notify._db.call("get_agent_question", question_id)
            assert question["state"] == expected
            assert question["answer"] == first_question["answer"]
            assert not payload.get("home_question_answer_pending"), {
                "question_state": question["state"], "routing_state": row["routing_state"],
                "pending": payload.get("home_question_answer_pending"), "delivered": delivered,
                "same_receipt": replay["receipt_id"] == first["receipt_id"], "answer_results": answer_results,
            }
            if settlement == "same_answer":
                assert row["routing_state"] == "resolved" and row["delivery_state"] == "landed"
                assert delivered == ["opening", input_id]
            else:
                assert row["routing_state"] == "routing_failed"
                assert row["error_code"] == "assistant_home_question_settled"
                assert row["dispatch_id"] is None
                assert delivered == ["opening"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("recovery", ["healthy", "first_item_errors", "fault_clears"])
def test_recovery_error_does_not_block_other_admitted_inputs(tmp_path, monkeypatch, recovery):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        async with protected_home(h, tmp_path, monkeypatch) as (web, notify, home, delivered):
            pairs = [("first-answer", "first-question"), ("second-answer", "second-question")]
            original_db = notify._db.call
            errors = []
            receipts = {}

            async def interrupted_answer(*_args):
                return {"ok": False}

            with monkeypatch.context() as patch:
                patch.setattr(h.composite, "question_answer", interrupted_answer)
                for input_id, question_id in pairs:
                    await open_question(h, home, question_id)
                    first = await web.rpc("send", **HOME_SEND, msg_id=input_id,
                                          message="Example answer", reply_to_question_id=question_id)
                    assert first.get("receipt_id"), first
                    receipts[input_id] = first["receipt_id"]
            ordinary = await web.rpc("send", **HOME_SEND, msg_id="later-input", message="Example follow-up")
            assert ordinary.get("receipt_id"), ordinary
            assert await h.store.pending_assistant_home_answers(COMPOSITE_CHAT) == pairs

            async def read_question(method, *args, **kwargs):
                if recovery != "healthy" and method == "get_agent_question" and args == ("first-question",):
                    errors.append(method)
                    raise sqlite3.OperationalError("fixture question store read failed")
                return await original_db(method, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(notify._db, "call", read_question)
                outcomes = []
                for _ in range(2):
                    worker = asyncio.create_task(h.composite._run_worker())
                    outcomes.extend(await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 5))
            if recovery != "healthy":
                assert len(errors) >= 2
                assert pairs[0] in await h.store.pending_assistant_home_answers(COMPOSITE_CHAT)
            else:
                assert errors == []
            if recovery == "fault_clears":
                await h.composite._run_worker()
                assert await h.store.pending_assistant_home_answers(COMPOSITE_CHAT) == []
                for input_id, question_id in pairs:
                    replay = await web.rpc("send", **HOME_SEND, msg_id=input_id,
                                           message="Example answer", reply_to_question_id=question_id,
                                           request_id="replay-" + input_id)
                    assert replay.get("receipt_id") == receipts[input_id], replay
                await h.composite._run_worker()
                assert all(delivered.count(key) == 1 for key in ("first-answer", "second-answer", "later-input"))
                return
            rows = {key: (await input_row(h, key))["routing_state"]
                    for key in ("first-answer", "second-answer", "later-input")}
            assert all(outcome is None for outcome in outcomes) and (
                delivered.count("second-answer") == delivered.count("later-input") == 1
            ), {"worker_outcomes": [type(outcome).__name__ for outcome in outcomes],
                "routing_states": rows, "delivered": delivered, "first_item_errors": len(errors)}

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("fault_clears", [True, False], ids=["cleared", "persistent"])
def test_recovery_read_retries_once_on_wake_during_active_worker(tmp_path, monkeypatch, fault_clears):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        wake = h.composite._wake_worker
        async with protected_home(h, tmp_path, monkeypatch) as (web, notify, home, delivered):
            question_id = "wake-question"
            input_id = "wake-answer"
            await open_question(h, home, question_id)
            frame = {**HOME_SEND, "msg_id": input_id, "message": "Example answer",
                     "reply_to_question_id": question_id}

            async def interrupted_answer(*_args):
                return {"ok": False}

            with monkeypatch.context() as patch:
                patch.setattr(h.composite, "question_answer", interrupted_answer)
                receipt = await web.rpc("send", **frame, request_id="initial-answer")
            assert receipt.get("receipt_id"), receipt
            assert await h.store.pending_assistant_home_answers(COMPOSITE_CHAT) == [(input_id, question_id)]

            original_db = notify._db.call
            original_claim = h.store.claim_assistant_composite_route
            original_recover = h.composite.home_question_recover
            claim_started = asyncio.Event()
            resume_claim = asyncio.Event()
            attempts = 0
            unusable = True

            async def recover(*args):
                nonlocal attempts
                attempts += 1
                return await original_recover(*args)

            async def read_question(method, *args, **kwargs):
                if unusable and method == "get_agent_question" and args == (question_id,):
                    raise sqlite3.OperationalError("fixture question store read failed")
                return await original_db(method, *args, **kwargs)

            async def claim(**kwargs):
                if not claim_started.is_set():
                    claim_started.set()
                    await resume_claim.wait()
                return await original_claim(**kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(h.composite, "_wake_worker", wake)
                patch.setattr(h.composite, "home_question_recover", recover)
                patch.setattr(notify._db, "call", read_question)
                patch.setattr(h.store, "claim_assistant_composite_route", claim)
                h.composite.wake_route_worker()
                worker = h.composite._worker
                try:
                    await asyncio.wait_for(claim_started.wait(), 2)
                    assert attempts == 1
                    unusable = not fault_clears
                    h.composite.wake_route_worker()
                    assert h.composite._worker is worker
                finally:
                    resume_claim.set()
                    await asyncio.wait_for(worker, 3)

            assert attempts == 2
            pending = await h.store.pending_assistant_home_answers(COMPOSITE_CHAT)
            if fault_clears:
                assert pending == []
                assert delivered == ["opening", input_id]
                replay = await web.rpc("send", **frame, request_id="answer-replay")
                assert replay.get("receipt_id") == receipt["receipt_id"], replay
                assert delivered == ["opening", input_id]
            else:
                assert pending == [(input_id, question_id)]
                assert delivered == ["opening"]

    _run(tmp_path, journey, front_desk=True)
