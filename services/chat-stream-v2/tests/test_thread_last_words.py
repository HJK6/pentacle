"""An agent that was told to close its thread and itself says its last words once, in the thread, and answers only what it names."""
import json

import pytest

from close_waiting import CloseWaiting
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_B, _run
from test_shared_answering import file_store
from test_thread_answer import save, seat
from test_thread_archive import desk, enable, led, status
from test_thread_assets import services
from test_thread_credit import ask, journey, leave
from test_thread_direct import native_event
from test_thread_finish import duties
from test_thread_overlap import restart
from test_thread_record import rpc
from test_thread_registry import command, opened
from test_thread_task import waits
from thread_items import commands
import thread_lifecycle as lifecycle

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def lead(c):
    return dict(token_verified=True, stream_id=c.sid, session_generation=c.chat["generation"])


async def close(c, thread=None, **fields):
    return await command(c.h, "finish", thread or c.tid, caller=lead(c), **dict(dict(
        request_id="both", operator_source="close", final="I am closing. The report is still unanswered."), **fields))


@pytest.mark.parametrize("busy", [False, True])
def test_only_the_named_message_is_answered_however_long_the_finish_waits(tmp_path, monkeypatch, busy):
    async def body(c):
        c.h.composite.thread_ledger = c.ledger
        c.h.ledger.questions_path = str(tmp_path / "notify.db")
        async with services(c.h, tmp_path) as (_, assets):
            await ask(c, "other", "close")
            named = [["direct_message", c.sid, "close"]]
            if busy:
                await assets._review_lock.acquire()
            try:
                result = await close(c, members=named)
                assert result.get("wait_code") == ("thread_review_busy" if busy else None)
                answered = await c.links()
                assert set(answered) == {"close"} and await duties(c.h) == ["message"]
                assert await CloseWaiting(c.h.store).ask(c.sid, c.chat["generation"]) is None
                # The agent ends its turn with some words. They answer nothing.
                await native_event(c.h, c.sid, "Done.", "assistant", "end")
                for _ in range(2):
                    await c.filing.tick()
                    await c.restart()
                assert await c.links() == answered and await duties(c.h) == ["message"]
                if busy:
                    # The same command means the finish that waits. Other words or messages are another request.
                    assert (await close(c, members=named))["task_id"] == result["task_id"]
                    for other in (dict(final="Something else"), dict(members=[*named, ["direct_message", c.sid, "other"]])):
                        with pytest.raises(ValueError, match="thread_request_conflict"):
                            await close(c, **dict(dict(members=named), **other))
            finally:
                if busy:
                    assets._review_lock.release()
            if busy:
                intent = await c.h.store.read_feature(lambda conn: lifecycle.waiting(conn, c.tid))
                assert (await lifecycle.repeat(c.ledger, intent))["state"] == "finished"
            assert (await command(c.h, "show", c.tid, caller=c.desk))["state"] == "finished"
            assert await c.links() == answered and await duties(c.h) == ["message"]
            with pytest.raises(ValueError, match="thread_request_conflict"):
                await close(c, members=named, final="Something else")
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("named", [("choice", "close"), ("close",), ()])
def test_the_last_words_stand_in_the_thread_on_every_device(tmp_path, monkeypatch, named):
    file_store(tmp_path, monkeypatch)

    async def body(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            await enable(h)
            for key, text in (("choice", "Which choice?"), ("close", "Close this and yourself")):
                await save(h, identity, key, text)
            fields = dict(thread_id=identity, reason="Settled", operator_source="close", final="The blue choice.",
                          members=[["operator_message", "thread:" + identity, key] for key in named])
            await rpc(h, "thread.finish", seat(h), **fields)
            assert await status(h) == "closed"
            for client in (d.web, d.phone):
                page = await client.rpc("thread_ledger.timeline", thread=identity, full=True, limit=50)
                assert [entry.get("text") for entry in page["entries"]].count("The blue choice.") == 1

        async def answers():
            return await h.store.read_feature(lambda conn: {row[0]: row[1] for row in conn.execute(
                "SELECT input_identity,answered_by_event_id FROM v2_assistant_composite_routes")})
        before = await answers()
        assert {key for key, event in before.items() if event} == set(named) and len(set(before.values()) - {None}) == bool(named)
        assert await duties(h) == ["request"] * (2 - len(named))
        _, filing = await restart(h, h.ledger)
        await filing.tick()
        assert await answers() == before
    _run(tmp_path, body, front_desk=True)


def test_a_message_of_another_thread_closes_nothing_here(tmp_path, monkeypatch):
    async def body(c):
        await ask(c, "close")
        await leave(c, "moved")
        second = await opened(c.h, "Another topic")
        await command(c.h, "lead.set", second, stream=c.sid, caller=c.desk)
        with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
            await close(c, second)
        assert (await command(c.h, "show", second, caller=c.desk))["state"] == "open"
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("told", [True, False])
def test_the_refused_agent_reads_the_command_that_closes_both(tmp_path, monkeypatch, told):
    async def body(c):
        if told:
            await ask(c, "close")
        refused = (await CloseWaiting(c.h.store).ask(c.sid, c.chat["generation"]))["reason"]
        with pytest.raises(ValueError, match="thread_ledger_unauthorized: When the operator") as plain:
            await command(c.h, "finish", c.tid, caller=lead(c), reason="Closed as asked")
        for text in (refused, str(plain.value)):
            finish, timeline = commands(text)
            assert (finish.thread_id, finish.operator_source, finish.final) == (c.tid, "MESSAGE_ID", "YOUR LAST ANSWER")
            assert finish.members == [["KIND", "STREAM", "MESSAGE_ID"]] and (timeline.thread, timeline.full) == (c.tid, True)
        await ask(c, *(() if told else ("close",)))
        page = await command(c.h, "show", c.tid, caller=lead(c))
        assert page["lead"]["stream_id"] == c.sid
        page = await c.ledger.request("timeline", dict(thread=c.tid, full=True), lead(c))
        said, = [entry for entry in page["entries"] if entry["subject_id"] == "close"]
        done = await close(c, members=[[said[field] for field in ("subject_kind", "subject_stream", "subject_id")]])
        assert done["state"] == "finished" and await duties(c.h) == []
    journey(tmp_path, monkeypatch, body)
