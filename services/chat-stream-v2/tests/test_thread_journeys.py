"""Whole ways through a thread: what the task, the exact credit and the finish do together."""

from datetime import timedelta
import json

import pytest

import thread_staffing as staffing
import thread_tags as tags
from close_waiting import CloseWaiting
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER
from test_thread_answer import ANSWER, answer
from test_thread_credit import ask, journey, reply
from test_thread_desk_writes import REPLIES
from test_thread_finish import duties, items
from test_thread_lead_moves import seat
from test_thread_recaps import QUIET, decide
from test_thread_record import APPEND, OPERATOR, rpc
from test_thread_registry import command
from test_thread_rolling import live
from test_thread_status import input_source, update
from test_thread_task import asked, case
from test_thread_work_notice import bind

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize("named", ["all", "some"])
def test_a_lead_answers_a_group_closes_and_leaves_at_once(tmp_path, monkeypatch, named) -> None:
    async def body(c):
        keys = ["one", "two", "three", "close"]
        await ask(c, *keys)
        lead = {"token_verified": True, "stream_id": c.sid, "session_generation": c.chat["generation"]}
        covers = keys if named == "all" else ["one", "close"]
        fields = dict(reason="Settled", request_id="both", operator_source="close", final="All done.",
                      members=[["direct_message", c.sid, key] for key in covers])
        for _ in range(2):  # The same request again changes nothing.
            assert (await command(c.h, "finish", c.tid, caller=lead, **fields))["state"] == "finished"
        assert await CloseWaiting(c.h.store).ask(c.sid, c.chat["generation"]) is None
        await c.restart()
        await c.filing.tick()
        assert set(await c.links()) == set(covers)
        left = [key for key in keys if key not in covers]
        assert (await duties(c.h)).count("message") == len(left)
        for key in left:
            assert (await reply(c, key))["state"] == "answered"
        await c.h.composite.owed.tick()
        assert "message" not in await duties(c.h) and set(await c.links()) == set(keys)
    journey(tmp_path, monkeypatch, body)


def test_a_thread_lives_through_two_lost_agents_and_its_finish(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        h, desk = world.h, world.auth(SEAT_A)

        async def asked(key):
            return await rpc(h, APPEND, thread_id=h.thread, request_id=key, input="Point " + key)

        async def owed():
            return (await rpc(h, REPLIES, desk, thread_id=h.thread))["reply_sets"]

        first = await asked("first")
        await world.lose()
        await world.pass_()
        lost = (await world.task())["task_id"]
        # The desk answers while nobody leads. That is no reason to leave the thread without an agent.
        [group] = await owed()
        assert (await rpc(h, ANSWER, desk, request_id="a-first", **answer(first, group["assignment_sequence"])))["state"] == "answered"
        assert await owed() == [] and [item["task_id"] for item in await world.due()] == [lost]
        # The first candidate is lost before it is ready. The task stays the same one.
        await bind(h, SENDER)
        early = await world.tells(SENDER, "early")
        await world.lose(SENDER)
        await world.pass_()
        with pytest.raises(VerbError):
            await world.ready(SENDER, early)
        assert [item["task_id"] for item in await world.due()] == [lost]
        # The second one is ready, and then the thread loses it as well.
        await h.store.update_session(*SEAT_B.split(":"), pane_status="pane_alive")
        await bind(h, SEAT_B)
        assert (await world.ready(SEAT_B, await world.tells(SEAT_B, "read-it")))["state"] == "ready"
        assert await world.due() == []
        second = await asked("second")
        await world.lose()
        await world.pass_()
        again = (await world.task())["task_id"]
        assert again != lost and [item["task_id"] for item in await world.due()] == [again]
        # The desk finishes it. The one open answer is on its list, and the finished thread has no task.
        done = await rpc(h, "thread.finish", desk, thread_id=h.thread, reason="Settled")
        assert done["state"] == "finished" and await world.due() == [] and (await duties(h)).count("request") == 1
        [group] = await owed()
        assert group["members"] == [second["request_id"]]
        assert (await rpc(h, ANSWER, desk, request_id="a-second", **answer(second, group["assignment_sequence"])))["state"] == "answered"
        h.composite.thread_ledger = h.ledger
        await h.composite.owed.tick()
        assert "request" not in await duties(h)
        told = len(await world.told())
        await world.pass_(staffing.REMIND_S * 3)
        assert len(await world.told()) == told
        said = (await rpc(h, "timeline", OPERATOR, thread=h.thread, full=True, limit=50))["entries"]
        assert len([entry for entry in said if entry["subject_kind"] == "operator_message"]) == 2
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.asyncio
@pytest.mark.parametrize("rolling", ["on", "off"])
async def test_of_several_quiet_threads_the_one_with_unsaved_work_is_asked_about_too(tmp_path, monkeypatch, rolling) -> None:
    from test_thread_review import switch

    async with live(tmp_path, preview=False) as h:
        if rolling == "off":
            await switch(h, tags.ROLLING, "off")
        threads = [h.thread] + [
            (await command(h, "open", caller=h.desk, title="Topic " + str(number)))["thread_id"] for number in range(3)]
        said = None
        for number, thread in enumerate(threads):
            h.thread = thread
            if number:
                h.source = await seat(h, "lead-" + str(number))
                await command(h, "lead.set", thread, stream=h.source[0])
                goal = await input_source(h, "goal-" + str(number), "Plan the map")
                await update(h, "goal-" + str(number), [dict(kind="objective", text="A map", source=goal)])
            # The last one still has work that somebody named. Its agent saved no next step after the decision.
            said = tags.instant((await decide(h, "say-" + str(number), progress=number < 3))["happened_at"])
        late = said + QUIET + timedelta(minutes=1)
        monkeypatch.setattr(staffing, "time", lambda: late.timestamp())

        def look(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for change in staffing.Scan(conn, h.ledger).changes():
                    change()
            return {row["thread_id"]: [cause["cause"] for cause in json.loads(row["task_reasons"])] for row in conn.execute(
                "SELECT * FROM v2_thread_review_jobs WHERE task_id IS NOT NULL AND task_end IS NULL") if row["thread_id"] in threads}
        for _ in range(2):
            assert await h.store.submit(look) == dict.fromkeys(threads, ["done"])
        for thread in threads[:3]:
            seen = await command(h, "show", thread)
            done = await command(h, "finish", thread, caller=h.desk, reason="Done", request_id="end-" + thread,
                                 expected_revision=seen["revision"])
            assert done["state"] == "finished"
        # A decision without a place kept no discussion open. The desk has it now.
        # The last one waits for the desk, which is told what its agent left unsaved. No timer finishes it.
        assert await h.store.submit(look) == {threads[3]: ["done"]} and set(await items(h)) == {"file"}
        assert (await command(h, "show", threads[3]))["state"] == "open"
        texts = await asked(h, monkeypatch)
        assert not set(texts) & set(threads[:3]) and "has not saved what remains after 1 decision" in texts[threads[3]]
