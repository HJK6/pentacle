"""The one desk task of a thread: from the loss of its agent until another one is ready or the thread is finished."""

from datetime import datetime, timedelta, timezone
import json
from time import time

import pytest

import agent_stop
from close_waiting import CloseWaiting
from sessions import VerbError
from store_specs import session_row_conn
import test_send_semantics
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_outbound_notices import _DelayedUserProof
from test_thread_direct import close_lead
from test_thread_overlap import restart
from test_thread_recaps import QUIET, decide
from test_thread_record import APPEND, OPERATOR, rpc
from test_thread_registry import command
from test_thread_review import reviewed, switch
from test_thread_rolling import live
from test_thread_staffing import start, sweep
from test_thread_status_enforcement import input_source
from test_thread_work_notice import bind, notices
import thread_registry
import thread_review_events as events
import thread_staffing as staffing
import thread_tags as tags

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


class Case:
    def __init__(self, h, monkeypatch):
        self.h, self.later = h, 0
        monkeypatch.setattr(staffing, "time", lambda: time() + self.later)
        h.comms.submission_proof = proof = _DelayedUserProof()
        proof.landed = True

    async def read(self, step):
        return await self.h.store.submit(step)

    async def pass_(self, seconds=0):
        self.later = seconds
        await sweep(self.h)
        self.later = 0

    async def task(self):
        row = await self.read(lambda conn: conn.execute(
            "SELECT * FROM v2_thread_review_jobs WHERE thread_id=?", (self.h.thread,)).fetchone())
        return dict(row) if row and row["task_id"] else None

    async def due(self, desk=SEAT_A):
        return await self.read(lambda conn: staffing.due(conn, self.h.ledger, desk))

    async def told(self, desk=SEAT_A):
        return [n for n in await notices(self.h) if n["recipient_stream_id"] == desk and n["delivered_at"]
                and n["notice_id"].startswith("thread-help:assignment:")]

    def auth(self, stream):
        return {"token_verified": True, "stream_id": stream, "session_generation": self.h.gen[stream]}

    async def lose(self, stream=SEAT_B):
        await self.h.store.update_session(*stream.split(":"), pane_status="pane_dead")

    async def tells(self, stream, key, to=SEAT_A):
        await self.h.tell(tell_id=key, to_stream_id=to, from_stream_id=stream, text="I have read the thread.",
                          _auth_context=self.auth(stream))
        return key

    async def ready(self, stream, reference, key=None, by=SEAT_A):
        [item] = await self.due()
        return await rpc(self.h, "thread.lead.set", self.auth(by), thread_id=self.h.thread, stream=stream,
                         key=key or item["ready_key"], reference=reference)

    async def stop(self, stream=SEAT_B, cause="refusal"):
        def step(conn):
            with conn:
                agent_stop.store_stop(conn, session_row_conn(conn, *stream.split(":")), cause, code="cyber_policy", native="n",
                                      model="m", effort="high", at=agent_stop.stamp())
            return None, agent_stop.current(conn, stream)
        await self.h.store.agents.change(stream, self.h.store.submit(step))

    async def leaves(self, stream=SEAT_B):
        return await CloseWaiting(self.h.store).ask(stream, self.h.gen[stream])


def case(tmp_path, monkeypatch, scenario, **options):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "task.db")))

    async def journey(h):
        await start(h, **options)
        await scenario(Case(h, monkeypatch))
    _run(tmp_path, journey, front_desk=True)


def test_one_task_lasts_from_the_loss_until_the_new_agent_is_ready(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await world.pass_()
        assert await world.task() is None
        await world.lose()
        await world.pass_()
        first = (await world.task())["task_id"]
        for number in range(5):
            await rpc(world.h, APPEND, thread_id=world.h.thread, request_id=f"input-{number}", input="Private")
            await world.pass_()
        [message] = await world.told()
        assert "The assigned seat is unavailable" in message["body"] and "Private" not in message["body"]
        # Reminders go on, one for the thread, also through a restart of the service.
        await world.pass_(staffing.REMIND_S)
        world.h.composite.thread_ledger, _ = await restart(world.h, world.h.ledger)
        await world.pass_()
        assert len(await world.told()) == 2
        # An assignment ends nothing. The agent has to have read the thread.
        await bind(world.h, SENDER)
        await world.pass_(staffing.REMIND_S)
        [item] = await world.due()
        assert item["task_id"] == first and item["lead"]["stream_id"] == SENDER
        assert f"--ready-for {item['ready_key']}" in (await world.told())[-1]["body"]
        told = await world.tells(SENDER, "read-it")
        assert (await world.ready(SENDER, told, item["ready_key"]))["state"] == "ready"
        assert await world.due() == []
        assert json.loads((await world.task())["task_end"]) | {"at": None} == {
            "kind": "ready", "at": None, "by": [SEAT_A, world.h.gen[SEAT_A]], "stream": SENDER,
            "key": item["ready_key"], "reference": told}
        before = len(await world.told())
        await world.pass_(staffing.REMIND_S)
        assert len(await world.told()) == before
        # The next loss is a new incident, and the old key says nothing about it.
        await world.lose(SENDER)
        await world.pass_()
        assert (await world.task())["task_id"] != first and len(await world.told()) == before + 1
        await bind(world.h, SENDER)
        with pytest.raises(VerbError, match="thread_ready_stale"):
            await world.ready(SENDER, told, "ready-other")
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("wrong", ["key", "agent", "sender", "too_early", "unknown", "caller", "half"])
def test_only_the_word_of_the_new_agent_makes_it_ready(tmp_path, monkeypatch, wrong) -> None:
    async def scenario(world):
        early = await world.tells(SENDER, "early")
        await world.lose()
        await world.pass_()
        await bind(world.h, SENDER)
        [item] = await world.due()
        good = await world.tells(SENDER, "good")
        other = await world.tells(SEAT_B, "other") if wrong == "sender" else None
        args = {"key": dict(key="ready-1"), "agent": dict(stream=SEAT_B), "sender": dict(reference=other),
                "too_early": dict(reference=early), "unknown": dict(reference="nobody"), "caller": dict(by=SENDER)}.get(wrong, {})
        if wrong == "half":
            with pytest.raises(VerbError, match="thread_ready_invalid"):
                await rpc(world.h, "thread.lead.set", world.auth(SEAT_A), thread_id=world.h.thread, stream=SENDER, key=item["ready_key"])
        else:
            with pytest.raises(VerbError):
                await world.ready(**dict(dict(stream=SENDER, reference=good, key=item["ready_key"]), **args))
        assert [found["task_id"] for found in await world.due()] == [item["task_id"]]
        assert (await world.ready(SENDER, good))["state"] == "ready"
        again = await rpc(world.h, "thread.lead.set", world.auth(SEAT_A), thread_id=world.h.thread, stream=SENDER,
                          key=item["ready_key"], reference=good)
        assert again["state"] == "ready"
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("cause", ["refusal", "model"])
def test_a_stopped_lead_is_a_lost_one_and_reads_nothing(tmp_path, monkeypatch, cause) -> None:
    async def scenario(world):
        await rpc(world.h, APPEND, thread_id=world.h.thread, request_id="waiting", input="Private")
        await world.stop(cause=cause)
        await world.pass_()
        [message] = await world.told()
        assert "Rule on the stop first" in message["body"] and world.h.inputs_at(SEAT_B) == 0
        for action, args in (("thread.show", {"thread_id": world.h.thread}), ("timeline", {"thread": world.h.thread})):
            with pytest.raises(VerbError):
                await rpc(world.h, action, world.auth(SEAT_B), **args)
        shown = await rpc(world.h, "thread.show", OPERATOR, thread_id=world.h.thread)
        assert shown["lead"]["stream_id"] == SEAT_B and not shown["lead_qualifies"]
        # Its own return ends the task, another agent does not.
        def lift(conn):
            with conn:
                agent_stop.lift(conn, SEAT_B, SEAT_A, "Checked", agent_stop.stamp())
            return None, None
        await world.h.store.agents.change(SEAT_B, world.h.store.submit(lift))
        await world.pass_()
        assert await world.due() == [] and json.loads((await world.task())["task_end"])["kind"] == "recovered"
        assert world.h.inputs_at(SEAT_B) == 1
    case(tmp_path, monkeypatch, scenario)


def test_the_task_waits_for_a_desk_and_goes_to_the_next_one(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        real = staffing.thread_subscription._desk_recipient
        monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", lambda *_: None)
        await rpc(world.h, "thread.lead.clear", thread_id=world.h.thread)
        await world.pass_()
        first = (await world.task())["task_id"]
        assert await world.told() == [] and await world.due() == []
        monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", real)
        await world.pass_()
        assert len(await world.told()) == 1
        await bind(world.h, SENDER)
        await world.h.move_to_b()
        await world.pass_(staffing.REMIND_S)
        assert len(await world.told(SEAT_B)) == 1 and [t["task_id"] for t in await world.due(SEAT_B)] == [first]
        assert await world.due(SEAT_A) == []
    case(tmp_path, monkeypatch, scenario)


def test_taking_the_agent_away_is_a_loss_at_once(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await rpc(world.h, "thread.lead.clear", thread_id=world.h.thread)
        assert (await world.task())["task_end"] is None
        await bind(world.h, SENDER)
        await world.pass_()
        assert [item["lead"]["stream_id"] for item in await world.due()] == [SENDER]
    case(tmp_path, monkeypatch, scenario)


def test_a_new_thread_that_gets_its_agent_in_time_is_no_task(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        from thread_reply_duty import return_due
        await return_due(world.h.composite)
        assert await world.task()
        await bind(world.h, SENDER)
        await world.pass_()
        assert await world.due() == [] and await world.told() == []
    case(tmp_path, monkeypatch, scenario, lead=False)


@pytest.mark.parametrize("left", ["finished", "other_agent", "private", "no_desk", "old_run"])
def test_an_agent_leaves_only_when_nobody_loses_it(tmp_path, monkeypatch, left) -> None:
    async def scenario(world):
        refused = await world.leaves()
        assert refused["request_id"] == world.h.thread and "Finish the thread or give it a new agent" in refused["reason"]
        assert await world.leaves(SENDER) is None
        if left == "finished":
            from test_thread_wake import decide
            await decide(world.h, world.h.thread, "finish", "close", evidence="Done")
        elif left == "other_agent":
            await bind(world.h, SENDER)
            assert (await world.leaves(SENDER))["request_id"] == world.h.thread
        elif left == "private":
            def protect(conn):
                with conn:
                    conn.execute("""INSERT INTO v2_thread_direct_starts(thread_id,request_id,operator,intent_digest,launch_json)
                        VALUES (?,'private','operator:fixture','digest','{}')""", (world.h.thread,))
            await world.read(protect)
        elif left == "no_desk":
            monkeypatch.setattr(staffing, "front_desk_principal", lambda *_: None)
        else:
            world.h.gen[SEAT_B] = "older"
        assert await world.leaves() is None
    case(tmp_path, monkeypatch, scenario)


def test_a_forced_close_of_a_lead_is_a_loss(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await close_lead(world.h, dict(stream_id=SEAT_B, generation=world.h.gen[SEAT_B]))
        await world.pass_()
        assert len(await world.told()) == 1
    case(tmp_path, monkeypatch, scenario)


def test_a_word_of_readiness_leaves_a_waiting_finish_alone(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        reasons = waits(monkeypatch)
        await world.lose()
        await world.pass_()
        await bind(world.h, SENDER)
        await rpc(world.h, "thread.finish", world.auth(SEAT_A), thread_id=world.h.thread, reason="Settled")
        before = await world.task()
        told = await world.tells(SENDER, "read-it")
        for _ in range(2):  # The same word again is the same answer.
            assert (await world.ready(SENDER, told))["state"] == "ready"
        after = await world.task()
        assert [after[name] for name in ("task_id", "finish_intent", "task_due_at", "task_end")] == [
            before[name] for name in ("task_id", "finish_intent", "task_due_at", "task_end")]
        assert [item["reasons"] for item in await world.due()] == [["finish"]]
        reasons.clear()
        await world.pass_(60)
        assert (await rpc(world.h, "thread.show", OPERATOR, thread_id=world.h.thread))["state"] == "finished"
    case(tmp_path, monkeypatch, scenario)


def test_what_came_during_a_stop_reaches_the_same_agent_when_it_goes_on(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        async def asked(key):
            await rpc(world.h, APPEND, thread_id=world.h.thread, request_id=key, input="Private " + key)
        await asked("before")
        await world.pass_()
        assert world.h.inputs_at(SEAT_B) == 1
        await world.stop()
        await asked("meanwhile")
        await world.pass_()
        assert world.h.inputs_at(SEAT_B) == 1 and len(await world.told()) == 1

        def lift(conn):
            with conn:
                agent_stop.lift(conn, SEAT_B, SEAT_A, "Checked", agent_stop.stamp())
            return None, None
        await world.h.store.agents.change(SEAT_B, world.h.store.submit(lift))
        await world.pass_()
        # It is the same run in the same assignment, so it needs no word that it is ready. It has its messages.
        assert json.loads((await world.task())["task_end"])["kind"] == "recovered"
        for _ in range(3):
            await world.pass_()
        woken = [n for n in await notices(world.h) if n["notice_id"].startswith("thread-work:") and n["delivered_at"]]
        assert [n["recipient_stream_id"] for n in woken] == [SEAT_B] * 2 and " meanwhile " in woken[1]["body"]
    case(tmp_path, monkeypatch, scenario)


def test_an_update_of_the_service_does_not_tell_a_known_loss_again(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        import thread_subscription

        await world.lose()

        def told(conn):  # What the service before this one sent for the same loss.
            sequence = staffing.thread_leads.current_assignment(conn, world.h.thread)["assignment_sequence"]
            identity = f"thread-help:assignment:{world.h.thread}:{sequence}"
            with conn:
                thread_subscription.notify(conn, identity, ("thread_event", "", str(sequence)), (SEAT_A, world.h.gen[SEAT_A]),
                                           "Needs an assignee", kind="thread_delivery", event=("thread_event", ""), path="thread_work")
                conn.execute("UPDATE v2_outbound_notices SET delivered_at='2026-01-01T00:00:00Z' WHERE notice_id=?", (identity,))
            return identity
        old = await world.read(told)
        await world.pass_()
        assert (await world.task())["task_id"] and [n["notice_id"] for n in await world.told()] == [old]
        await world.pass_(staffing.REMIND_S)
        assert len(await world.told()) == 2  # From then on it is reminded like every other one.
    case(tmp_path, monkeypatch, scenario)


# -- the finish ------------------------------------------------------------------

def waits(monkeypatch, code="thread_report_pending"):
    """Every finish has to wait until the returned list is emptied."""
    lifecycle, reasons = thread_registry.lifecycle, [code]
    quiet = lifecycle._require_quiet

    def check(*args, **kwargs):
        if reasons:
            raise lifecycle.Wait(reasons[0], datetime.now(timezone.utc) + lifecycle.TRANSIT)
        return quiet(*args, **kwargs)
    monkeypatch.setattr(lifecycle, "_require_quiet", check)
    return reasons


async def close_both(world, **fields):
    """What a lead sends when the operator told it to close the thread and itself."""
    await rpc(world.h, APPEND, thread_id=world.h.thread, request_id="close", input="Close this and yourself")
    return await rpc(world.h, "thread.finish", world.auth(fields.pop("by", SEAT_B)), **dict(dict(
        thread_id=world.h.thread, reason="Settled", operator_source="close", final="All set. The legend is on the map."), **fields))


async def published(world):
    return [row[0] for row in await world.read(lambda conn: conn.execute(
        "SELECT json_extract(event_json,'$.text') FROM session_event_tail WHERE json_extract(event_json,'$.publish_kind')='prose'").fetchall())]


def test_a_lead_closes_its_thread_and_itself_with_one_request(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        done = await close_both(world, request_id="both")
        assert done["state"] == "finished" and await published(world) == ["All set. The legend is on the map."]
        assert await world.leaves() is None
        row = await world.read(lambda conn: dict(conn.execute("SELECT * FROM v2_thread_archives").fetchone()))
        assert (row["lead_stream_id"], row["lead_generation"]) == (SEAT_B, world.h.gen[SEAT_B])
        again = await rpc(world.h, "thread.finish", world.auth(SEAT_B), thread_id=world.h.thread, reason="Settled",
                          request_id="both", operator_source="close", final="All set. The legend is on the map.")
        assert again["state"] == "finished" and len(await published(world)) == 1
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("wrong", ["another_agent", "no_instruction", "no_words", "stopped"])
def test_nobody_else_closes_a_thread_like_that(tmp_path, monkeypatch, wrong) -> None:
    async def scenario(world):
        if wrong == "stopped":
            await world.stop()
        with pytest.raises(VerbError):
            await close_both(world, **{"another_agent": dict(by=SENDER), "no_instruction": dict(operator_source="nobody"),
                                       "no_words": dict(final=" ")}.get(wrong, {}))
        shown = await rpc(world.h, "thread.show", OPERATOR, thread_id=world.h.thread)
        assert shown["state"] == "open" and shown["lead"]["stream_id"] == SEAT_B and await published(world) == []
    case(tmp_path, monkeypatch, scenario)


def test_a_finish_that_waits_lets_the_lead_go_and_ends_by_itself(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        reasons = waits(monkeypatch)
        waiting = await close_both(world)
        assert (waiting["state"], waiting["wait_code"]) == ("open", "thread_report_pending")
        assert await published(world) == ["All set. The legend is on the map."] and await world.leaves() is None
        await world.pass_()
        [told] = await world.told()
        assert thread_registry.lifecycle.WAITS["thread_report_pending"] in told["body"]
        await world.pass_(staffing.REMIND_S)
        assert len(await world.told()) == 1  # The service is on it.
        reasons.clear()
        await world.pass_(60)
        assert (await rpc(world.h, "thread.show", OPERATOR, thread_id=world.h.thread))["state"] == "finished"
        assert json.loads((await world.task())["task_end"])["kind"] == "finished" and len(await published(world)) == 1
    case(tmp_path, monkeypatch, scenario)


def test_a_waiting_finish_of_a_changed_thread_goes_back_to_the_desk(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        reasons = waits(monkeypatch)
        await rpc(world.h, "thread.finish", world.auth(SEAT_A), thread_id=world.h.thread, reason="Settled")
        await world.pass_(staffing.REMIND_S - 1)
        assert await world.told() == []  # Its own finish needs no message.
        await rpc(world.h, "thread.rename", OPERATOR, thread_id=world.h.thread, title="Another question")
        reasons.clear()
        await world.pass_(60)
        [item] = await world.due()
        assert item["retry_at"] is None and "no longer fits. Something new happened in the thread" in item["text"]
        assert "\"Another question\" needs you." in (await world.told())[-1]["body"]
        await rpc(world.h, "thread.finish", world.auth(SEAT_A), thread_id=world.h.thread, reason="Settled")
        assert await world.due() == []
    case(tmp_path, monkeypatch, scenario)


# -- from the loss to the desk ---------------------------------------------------

def test_fourteen_messages_survive_the_death_of_their_agent_after_ten_answers(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        from test_thread_answer import ANSWER, answer
        from test_thread_finish import duties
        h, saved = world.h, []
        for number in range(14):
            saved.append(await rpc(h, APPEND, thread_id=h.thread, request_id=f"input-{number}", input=f"Point {number}"))
            await world.pass_()
        sequence = (await world.read(lambda conn: staffing.thread_leads.current_assignment(conn, h.thread)))["assignment_sequence"]
        for item in saved[:10]:
            assert (await rpc(h, ANSWER, world.auth(SEAT_B), request_id="a-" + item["request_id"], **answer(item, sequence)))["state"] == "answered"
        await world.lose()
        await world.pass_()
        [told] = await world.told()
        assert "You owe 4 answers there." in told["body"] and f"pending-replies {h.thread}" in told["body"]
        done = await rpc(h, "thread.finish", world.auth(SEAT_A), thread_id=h.thread, reason="Settled")
        assert done["state"] == "finished" and await world.due() == [] and len(done["duties"]) >= 4
        assert (await duties(h)).count("request") == 4
        entries = (await rpc(h, "timeline", OPERATOR, thread=h.thread, full=True, limit=50))["entries"]
        assert len([entry for entry in entries if entry["subject_kind"] == "operator_message"]) == 14
        again = await rpc(h, "thread.finish", world.auth(SEAT_A), thread_id=h.thread, reason="Settled")
        assert again["state"] == "finished" and (await duties(h)).count("request") == 4
    case(tmp_path, monkeypatch, scenario)


# -- a discussion that is over -------------------------------------------------

async def look(h, monkeypatch, at):
    """One pass of the regular check at that time."""
    monkeypatch.setattr(staffing, "time", lambda: at.timestamp())

    def step(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for change in staffing.Scan(conn, h.ledger).changes():
                change()
        row = conn.execute("SELECT task_id,task_reasons,task_end FROM v2_thread_review_jobs WHERE thread_id=?", (h.thread,)).fetchone()
        return row and row["task_id"] and not row["task_end"] and [c["cause"] for c in json.loads(row["task_reasons"])]
    return await h.store.submit(step)


@pytest.mark.asyncio
@pytest.mark.parametrize("left", ["nothing", "rolling_off", "unanswered", "undone", "kept_open", "question"])
async def test_three_quiet_hours_with_nothing_left_are_one_task(tmp_path, monkeypatch, left) -> None:
    async with live(tmp_path, preview=False) as h:
        if left == "rolling_off":
            await switch(h, tags.ROLLING, "off")
        said = tags.instant((await decide(h, progress=left != "undone"))["happened_at"])
        if left == "unanswered":
            await input_source(h, "open", "And the colours?")
        elif left == "kept_open":
            await reviewed(h, h.desk, keep_open_until="2099-01-01T00:00:00Z")
        elif left == "question":
            await h.store.submit(lambda conn: (events.changed(conn, h.thread, "question"), conn.execute(
                "UPDATE v2_thread_review_jobs SET question_needed='Which colour?' WHERE thread_id=?", (h.thread,)), conn.commit()))
        assert not await look(h, monkeypatch, said + QUIET - timedelta(minutes=1))
        done = await look(h, monkeypatch, said + QUIET + timedelta(minutes=1))
        assert done == (["done"] if left in ("nothing", "rolling_off") else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", ["open", "until", "agent_gone"])
async def test_a_hold_ends_the_question_and_only_puts_it_off(tmp_path, monkeypatch, hold) -> None:
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        late = said + QUIET + timedelta(minutes=1)
        assert await look(h, monkeypatch, late) == ["done"]
        until = late + timedelta(hours=2)
        await reviewed(h, h.desk, **({"keep_open_until": tags.timestamp(until)} if hold == "until" else {"keep_open": True}))
        if hold == "agent_gone":  # That stays, whatever the discussion does.
            await command(h, "lead.clear", h.thread, caller=h.desk)
            assert await look(h, monkeypatch, late) == ["loss"]
            return
        assert not await look(h, monkeypatch, late)
        if hold == "open":
            await reviewed(h, h.desk, keep_open=False)
        else:  # The time has come.
            await h.store.submit(lambda conn: (conn.execute(
                "UPDATE v2_thread_reviews SET keep_open_until='2026-01-01T00:00:00Z'"), conn.commit()))
        assert await look(h, monkeypatch, until + timedelta(hours=4)) == ["done"]


@pytest.mark.asyncio
async def test_new_words_end_the_conclusion_and_the_desk_is_asked_once(tmp_path, monkeypatch) -> None:
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        late = said + QUIET + timedelta(minutes=1)
        assert await look(h, monkeypatch, late) == ["done"] and await look(h, monkeypatch, late) == ["done"]
        # The desk lets the agent go on. The same words are not judged again.
        await h.store.submit(lambda conn: (staffing._end(conn, h.thread, "ready"), conn.commit()))
        for hours in (4, 8, 24):
            assert not await look(h, monkeypatch, said + timedelta(hours=hours))
        # The agent says that the discussion is over, and then the operator writes again.
        await h.store.submit(lambda conn: (staffing.require_task(conn, h.thread, staffing.DONE), conn.commit()))
        assert await look(h, monkeypatch, said) == ["done"]
        await input_source(h, "more", "One more thing.")
        assert not await look(h, monkeypatch, said + timedelta(minutes=1))
