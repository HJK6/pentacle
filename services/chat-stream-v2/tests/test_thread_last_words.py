"""An agent that was told to close its thread and itself says its last words once, in the thread, and answers only what it names."""
import json
from unittest.mock import AsyncMock

import pytest

from close_waiting import CloseWaiting
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_B, SENDER, _run
from test_shared_answering import file_store
from test_thread_answer import save, seat
from test_thread_archive import desk, enable, led, status
from test_thread_assets import services
from test_thread_credit import ask, finished, journey, leave, reply
from test_thread_direct import native_event
from test_thread_evolution import decide
from test_thread_finish import duties
from test_thread_overlap import restart
from test_thread_record import OPERATOR, rpc
from test_thread_registry import command, opened
from test_thread_review import reviewed
from test_thread_task import SEAT_A, case, close_both, published, waits
from test_thread_work_notice import bind
from thread_items import commands, items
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
                expected = ["message"] if busy else ["file", "message"]
                assert set(answered) == {"close"} and await duties(c.h) == expected
                assert await CloseWaiting(c.h.store).ask(c.sid, c.chat["generation"]) is None
                # The agent ends its turn with some words. They answer nothing.
                await native_event(c.h, c.sid, "Done.", "assistant", "end")
                for _ in range(2):
                    await c.filing.tick()
                    await c.restart()
                assert await c.links() == answered and await duties(c.h) == expected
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
            assert await c.links() == answered and await duties(c.h) == ["file", "message"]
            with pytest.raises(ValueError, match="thread_request_conflict"):
                await close(c, members=named, final="Something else")
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("busy", [False, True])
def test_the_open_chat_of_the_thread_shows_the_words_at_once_and_the_main_chat_never(tmp_path, monkeypatch, busy):
    async def body(c):
        c.h.composite.thread_ledger = c.ledger
        c.h.ledger.questions_path = str(tmp_path / "notify.db")
        async with services(c.h, tmp_path) as (_, assets):
            await rpc(c.h, "thread.post", lead(c), thread_id=c.tid, key="note", message="A note.")
            await ask(c, "close")
            monkeypatch.setattr(c.h.server, "broadcast", AsyncMock())
            monkeypatch.setattr(c.h.composite, "broadcast", AsyncMock())
            if busy:
                await assets._review_lock.acquire()
            try:
                result = await close(c, members=[["direct_message", c.sid, "close"]])
                assert result.get("wait_code") == ("thread_review_busy" if busy else None)
                await close(c, members=[["direct_message", c.sid, "close"]])
            finally:
                if busy:
                    assets._review_lock.release()
            live, home = ([frame["event"] for frame, in (call.args for call in sender.broadcast.await_args_list)
                           if frame["type"] == "chat.event"] for sender in (c.h.server, c.h.composite))
            assert [(event["stream_id"], event["text"]) for event in live] == [
                (c.sid, "I am closing. The report is still unanswered.")] and home == []
            # A page that loads later finds them in the same place.
            stored = await c.h.store.read_feature(lambda conn: [row[0] for row in conn.execute(
                "SELECT stream_id FROM session_event_tail WHERE json_extract(event_json,'$.message_id') LIKE 'publication:thread-final:%'")])
            assert stored == [c.sid]
            # The finished thread also files what its agent said. A post stands there already.
            if busy:
                intent = await c.h.store.read_feature(lambda conn: lifecycle.waiting(conn, c.tid))
                assert (await lifecycle.repeat(c.ledger, intent))["state"] == "finished"
            for _ in range(2):
                await c.filing.tick()
            said = [row["opening_words"] for row in (await rpc(c.h, "timeline", OPERATOR, thread=c.tid, full=True))["entries"]]
            assert [said.count(words) for words in ("I am closing. The report is still unanswered.", "A note.")] == [1, 1]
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
        # Only the answered words need filing. Remaining requests still need replies.
        assert await duties(h) == (["file"] if named else []) + ["request"] * (2 - len(named))
        if named:
            assert set(json.loads((await items(h))["file"]["source_ids"])) == set(named)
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
        assert done["state"] == "finished" and await duties(c.h) == ["file"]
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("held", [True, False])
def test_an_agent_that_closes_both_after_the_desk_waits_like_the_desk(tmp_path, monkeypatch, held):
    """A fresh request releases the earlier hold. A finish that still has to wait keeps the lead’s reply."""
    async def scenario(world):
        reasons = [] if held else waits(monkeypatch)
        if held:
            await reviewed(world.h, world.auth(SEAT_A), keep_open=True)
        await save(world.h, world.h.thread, "close", "Close this and yourself")
        first = await rpc(world.h, "thread.finish", world.auth(SEAT_A), thread_id=world.h.thread, reason="Settled")
        fields = dict(thread_id=world.h.thread, operator_source="close", final="All set.")
        if held:
            # Fresh input released the old hold. The desk finished and the former lead cannot publish.
            assert first["state"] == "finished"
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await rpc(world.h, "thread.finish", world.auth(SEAT_B), **fields)
            assert await published(world) == []
            return
        second = await rpc(world.h, "thread.finish", world.auth(SEAT_B), **fields)
        assert first["wait_code"] == second["wait_code"] and await published(world) == ["All set."]
        reasons.clear()
        assert (await rpc(world.h, "thread.finish", world.auth(SEAT_B), **fields))["state"] == "finished"
        assert await published(world) == ["All set."]
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("request_id", ["both", "another", None])
@pytest.mark.parametrize("checked", [True, False])
def test_the_same_instruction_never_closes_a_thread_that_went_on(tmp_path, monkeypatch, replaced, request_id, checked):
    """The operator wrote again while the finish waited. Only what they write after that can close the thread."""
    async def scenario(world):
        h, reasons = world.h, waits(monkeypatch)
        assert (await close_both(world, request_id="both"))["wait_code"]
        await save(h, h.thread, "more", "Wait, one more question")
        if replaced:
            await bind(h, SENDER)
        reasons.clear()
        if checked:
            await world.pass_(600)
            assert (await world.task())["finish_intent"] is None
        words = await published(world)
        fields = dict(thread_id=h.thread, reason="Settled", operator_source="close", final="All set. The legend is on the map.")
        again = fields | ({"request_id": request_id} if request_id else {})
        for agent in (SEAT_B, SENDER if replaced else SEAT_B):
            for _ in range(2):
                with pytest.raises(VerbError) as refused:
                    await rpc(h, "thread.finish", world.auth(agent), **again)
                assert refused.value.code == "thread_revision_conflict" or not checked and agent == SENDER
        assert (await command(h, "show", h.thread))["state"] == "open" and await published(world) == words
        lead = SENDER if replaced else SEAT_B
        await save(h, h.thread, "now", "Now close it and yourself")
        fresh = dict(fields, operator_source="now", final="Both are done.")
        assert (await rpc(h, "thread.finish", world.auth(lead), **fresh))["state"] == "finished"
        assert await published(world) == [*words, "Both are done."]
        await decide(h, "reopen", h.thread, "again")
        await bind(h, lead)
        assert (await rpc(h, "thread.finish", world.auth(lead), **fresh))["state"] == "open"
        assert (await command(h, "show", h.thread))["state"] == "open"
    case(tmp_path, monkeypatch, scenario)


def test_an_older_message_is_no_new_instruction(tmp_path, monkeypatch):
    async def scenario(world):
        h, reasons = world.h, waits(monkeypatch)
        await save(h, h.thread, "older", "What about the legend?")
        assert (await close_both(world))["wait_code"]
        await save(h, h.thread, "more", "Wait, one more question")
        reasons.clear()
        await world.pass_(600)
        with pytest.raises(VerbError, match="thread_cleanup_unauthorized"):
            await rpc(h, "thread.finish", world.auth(SEAT_B), thread_id=h.thread, operator_source="older", final="Done.")
        assert (await command(h, "show", h.thread))["state"] == "open"
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("ended", ["wrote", "held"])
def test_a_repeated_request_of_the_desk_gets_the_same_refusal(tmp_path, monkeypatch, ended):
    async def scenario(world):
        h, reasons = world.h, waits(monkeypatch)
        fields = dict(thread_id=h.thread, request_id="desk", reason="Settled")
        assert (await rpc(h, "thread.finish", world.auth(SEAT_A), **fields))["wait_code"]
        if ended == "wrote":
            await save(h, h.thread, "more", "Wait, one more question")
        else:
            await reviewed(h, world.auth(SEAT_A), keep_open=True)
        reasons.clear()
        await world.pass_(600)
        with pytest.raises(VerbError, match="thread_revision_conflict" if ended == "wrote" else "thread_kept_open"):
            await rpc(h, "thread.finish", world.auth(SEAT_A), **fields)
        assert (await command(h, "show", h.thread))["state"] == "open"
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("named", [True, False])
def test_last_words_leave_the_desk_what_it_already_has(tmp_path, monkeypatch, named):
    async def body(c):
        c.h.composite.thread_ledger = c.ledger
        await ask(c, "old")
        await finished(c)
        await decide(c.h, "reopen", c.tid, "again")
        await command(c.h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)
        await save(c.h, c.tid, "close", "Close this and yourself")
        await command(c.h, "finish", c.tid, caller=seat(c.h, SEAT_B), operator_source="close", final="Closing.",
                      members=[["operator_message", "thread:" + c.tid, "close"]] + [["direct_message", c.sid, "old"]] * named)
        await c.filing.tick()
        await c.h.composite.owed.tick()
        assert "old" not in await c.links() and await duties(c.h) == ["file", "message"]
        assert (await reply(c, "old"))["state"] == "answered"
    journey(tmp_path, monkeypatch, body)
