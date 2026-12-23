"""A lost private producer can pass on a definitively unsent answer exactly once."""
import pytest

from notify import ANSWERED_QUESTION_RECOVERY_LIMIT, ANSWER_TELL_ID_PREFIX, Notify
from outbound_notices import OutboundNoticeQueue
from sessions import VerbError
from test_assistant_composite_addressing import _run
from test_thread_activity import ask
from test_thread_brief import OPERATOR
from test_thread_composer import begin
from test_thread_direct import close_lead, direct, native_event
from test_thread_evolution import decide

pytestmark = [pytest.mark.usefixtures("virtual_submission_clock"), pytest.mark.retired_evolution_path]


@pytest.mark.parametrize("action,cut", [("send", None), ("recover", None), ("recover", "queue"), ("send", "status")])
def test_operator_recovers_an_unsent_answer_after_terminal_loss(tmp_path, monkeypatch, action, cut):
    async def body(h):
        _, start = await begin(h, monkeypatch)
        lead, tid = start["lead"], start["thread_id"]
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        queue = OutboundNoticeQueue(h.store, h.comms)
        notify = Notify(h.ledger.questions_path, comms=h.comms, sessions=h.sessions,
                        notice_store=h.store, outbound=queue)
        notify.thread_ledger = h.ledger
        await notify.start()
        try:
            await ask(notify, lead)
            response = await notify.prompt(dict(type="prompt.answer", request_id="answer",
                                           question_id="q-original", selections=["yes"], _auth_context=OPERATOR))
            assert response["type"] == "prompt.answer.ok", response
            row = await notify._db.call("get_agent_question", "q-original")
            nid = row["notification_id"]
            args = dict(thread_id=tid, expected_lead=lead, request_id="start-one")
            if action == "send":
                await native_event(h, lead["stream_id"], "First", "assistant", "initial-final")
                args.update(request_id="next", input="Continue")
            await close_lead(h, lead)
            with pytest.raises(VerbError, match="thread_direct_question_pending"):
                await direct(h, action, args)
            with pytest.raises(VerbError, match="thread_direct_question_pending"):
                await direct(h, action, dict(args, recover_answers=["q-original"]))
            assert await queue.drain_once(force=True) == 0
            failed = (await notify._db.call("get_notification", nid))["resolution"]
            assert failed["delivery_status"] == "failed" and failed["delivery_reason"] == "question_producer_gone"
            with pytest.raises(VerbError, match="thread_direct_question_pending"):
                await direct(h, action, args)
            args["recover_answers"] = ["q-original"]
            with pytest.raises(VerbError, match="thread_direct_unauthorized"):
                await direct(h, action, args, dict(OPERATOR, operator_principal="operator:other"))

            # Any possible previous submission must stop automatic readdressing.
            def attempts(conn, count):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET attempts=? WHERE kind='notification_answer'", (count,))
            await h.store.submit(lambda conn: attempts(conn, 2))
            with pytest.raises(VerbError, match="thread_direct_question_pending"):
                await direct(h, action, args)
            await h.store.submit(lambda conn: attempts(conn, 1))

            # Simulate a restart between replacement binding and the native send.
            original = h.comms.send

            async def interrupted(msg):
                raise ConnectionError("input interrupted")

            monkeypatch.setattr(h.comms, "send", interrupted)
            with pytest.raises(ConnectionError):
                await direct(h, action, args)
            await notify.stop()
            queue = OutboundNoticeQueue(h.store, h.comms)
            notify = Notify(h.ledger.questions_path, comms=h.comms, sessions=h.sessions,
                            notice_store=h.store, outbound=queue)
            notify.thread_ledger = h.ledger
            await notify.start()
            assert await queue.drain_once(force=True) == 0
            assert not any(nid in text for _, text in h.tmux.inputs)
            monkeypatch.setattr(h.comms, "send", original)
            with pytest.raises(VerbError, match="thread_direct_request_conflict"):
                await direct(h, action, dict(args, recover_answers=[]))
            resumed = await direct(h, action, args)
            assert resumed["lead"] != lead
            await direct(h, action, args)
            await native_event(h, resumed["lead"]["stream_id"], "Done", "assistant", "resumed-final")
            with pytest.raises(ValueError, match="thread_question_pending"):
                await decide(h, "finish", tid, "too-soon", evidence="Confirmed")
            if cut is None:
                assert await queue.drain_once(force=True) == 1
            else:
                async def interrupted_completion(*args, **kwargs):
                    raise ConnectionError("completion interrupted")

                if cut == "queue":
                    for i in range(ANSWERED_QUESTION_RECOVERY_LIMIT):
                        key = ANSWER_TELL_ID_PREFIX + "older-" + str(i)
                        proof = {"tell_id": key, "delivery_status": "delivered"}
                        await h.store.put_tell_delivery(key, {"reply": proof, "delivery": proof})
                    monkeypatch.setitem(queue._delivered_callbacks, "notification_answer", interrupted_completion)
                else:
                    original_call = notify._db.call

                    async def before_status(method, *args, **kwargs):
                        if method == "update_delivery_status" and kwargs.get("status") == "delivered":
                            await interrupted_completion()
                        return await original_call(method, *args, **kwargs)

                    monkeypatch.setattr(notify._db, "call", before_status)
                with pytest.raises(ConnectionError, match="completion interrupted"):
                    await queue.drain_once(force=True)
                tell = await h.store.get_tell_delivery(ANSWER_TELL_ID_PREFIX + nid)
                assert tell["reply"]["delivery_status"] == "delivered"
                if cut == "queue":
                    seen = await h.store.list_delivered_tell_ids(
                        prefix=ANSWER_TELL_ID_PREFIX, limit=ANSWERED_QUESTION_RECOVERY_LIMIT)
                    assert len(seen) == ANSWERED_QUESTION_RECOVERY_LIMIT and ANSWER_TELL_ID_PREFIX + nid not in seen
                await notify.stop()
                queue = OutboundNoticeQueue(h.store, h.comms)
                notify = Notify(h.ledger.questions_path, comms=h.comms, sessions=h.sessions,
                                notice_store=h.store, outbound=queue)
                notify.thread_ledger = h.ledger
                await notify.start()
                await notify.recover_once()
                await direct(h, action, args)
            assert await queue.drain_once(force=True) == 0
            assert (await notify._db.call("get_agent_question", "q-original"))["state"] == "consumed"
            assert (await notify._db.call("get_notification", nid))["resolution"]["delivery_status"] == "delivered"
            pending = await h.store.read_feature(lambda c: c.execute(
                "SELECT acknowledged FROM v2_thread_direct_answers WHERE notification_id=?", (nid,)).fetchone())
            assert pending["acknowledged"] == 1
            answers = [(name, text) for name, text in h.tmux.inputs if nid in text]
            assert len(answers) == 1 and answers[0][0] == resumed["lead"]["stream_id"].split(":")[1]
            assert "answer=yes" in answers[0][1]
            assert (await decide(h, "finish", tid, "done", evidence="Confirmed"))["state"] == "finished"
        finally:
            await notify.stop()
    _run(tmp_path, body, front_desk=True)
