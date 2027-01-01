"""The one desk task of a thread: from the loss of its agent until another one is ready or the thread is finished."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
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
from test_thread_recaps import decide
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
QUIET = timedelta(hours=1)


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
            "kind": "ready", "staffing_only": True, "at": None, "by": [SEAT_A, world.h.gen[SEAT_A]], "stream": SENDER,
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


async def asked(h, monkeypatch):
    """The text of each task on the desk's due list. The rolling fixture's bound desk receives it."""
    def recipient(conn, composite):
        desk = composite.owed.binding(conn)
        return desk["stream_id"], desk["generation"]

    monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", recipient)
    items = await h.store.submit(lambda c: staffing.due(c, h.ledger, recipient(c, h.ledger.composite)[0]))
    return {item["thread_id"]: item["text"] for item in items}


async def unwritten(h):
    """A thread the desk opened for an agent. The operator has not written there."""
    from test_thread_lead_moves import seat

    h.thread = (await command(h, "open", caller=h.desk, title="Ideas"))["thread_id"]
    h.source = await seat(h, "reader")
    await command(h, "lead.set", h.thread, stream=h.source[0])
    return tags.instant(await h.store.submit(lambda c: c.execute(
        "SELECT created_at FROM v2_thread_events WHERE thread_id=? AND operation='opened'", (h.thread,)).fetchone()[0]))


@pytest.mark.asyncio
async def test_a_thread_without_operator_words_is_asked_about_an_hour_after_it_opened(tmp_path, monkeypatch) -> None:
    from test_thread_status import update

    async with live(tmp_path, preview=False) as h:
        opened = await unwritten(h)
        assert not await look(h, monkeypatch, opened + QUIET - timedelta(minutes=1))
        assert await look(h, monkeypatch, opened + QUIET + timedelta(minutes=1)) == ["done"]
        assert "The operator has not written in this thread since it opened." in (await asked(h, monkeypatch))[h.thread]
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Waiting for the first message."})
        for hours in (2, 3):
            assert not await look(h, monkeypatch, opened + timedelta(hours=hours))
        goal = await input_source(h, "goal", "Build it")
        await update(h, "objective", [dict(kind="objective", text="Goal", source=goal)])
        said = tags.instant((await decide(h, key="new"))["happened_at"])
        assert await look(h, monkeypatch, said + 4 * QUIET) == ["done"]
        task = await h.store.submit(lambda c: staffing.open_task(c, h.thread))
        assert staffing._causes(task)["done"]["input"][2] == "new"
        assert "since it opened" not in (await asked(h, monkeypatch))[h.thread]


@pytest.mark.asyncio
async def test_the_desk_hears_that_an_empty_plus_chat_can_be_finished_without_its_agent(tmp_path, monkeypatch) -> None:
    import thread_chat
    from test_thread_review import cleanup
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path, preview=False) as h:
        opened = await unwritten(h)
        assert await look(h, monkeypatch, opened + QUIET) == ["done"]
        empty = "Nobody has written in this chat since it opened. It can be finished without asking its agent."

        async def text():
            with monkeypatch.context() as patched:  # The fixture has no Plus opening. Its agent's chat stands in.
                patched.setattr(thread_chat, "_plus_opening", lambda c, t: {"stream_id": h.source[0]} if t == h.thread else None)
                return (await asked(h, monkeypatch))[h.thread]
        assert empty in await text()
        await provider_event(h, "ASSIST_TEXT", "Hello.")
        assert empty not in await text()
        assert "The operator has not written in this thread since it opened." in await text()
        assert (await cleanup(h, h.desk, ruling_message_id=None))["state"] == "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("left", ["nothing", "rolling_off", "unanswered", "undone", "kept_open", "question"])
async def test_one_quiet_hour_with_nothing_left_is_one_task(tmp_path, monkeypatch, left) -> None:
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
        assert done == (["done"] if left in ("nothing", "rolling_off", "undone") else None)
        if left == "undone":  # The desk is asked anyway and told what is missing.
            assert "Its agent has not saved what remains after 1 decision" in (await asked(h, monkeypatch))[h.thread]


def placement_clock(monkeypatch):
    """Place and read the hold at the same time as the simulated scan."""
    import thread_review

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(staffing.time(), tz)

    monkeypatch.setattr(thread_review, "datetime", Clock)


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes, expiry", [(None, 60), (2, 2), (180, 60), (-1, 60)])
async def test_desk_hold_returns_to_review_without_another_message(tmp_path, monkeypatch, minutes, expiry):
    placement_clock(monkeypatch)
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        now = said + QUIET
        assert await look(h, monkeypatch, now) == ["done"]
        check = {} if minutes is None else {"next_check": tags.timestamp(now + timedelta(minutes=minutes))}
        placed = await reviewed(h, h.desk, keep_open=True, **check)
        until = now + timedelta(minutes=expiry)
        assert placed["review"]["keep_open_until"] == tags.timestamp(until)
        assert not await look(h, monkeypatch, now)
        assert not await look(h, monkeypatch, until - timedelta(seconds=1))
        again = await reviewed(h, h.desk, keep_open=True)
        assert again["review"]["keep_open_until"] == tags.timestamp(until)
        assert await look(h, monkeypatch, until) == ["done"]
        assert h.thread in await asked(h, monkeypatch)
        assert (await command(h, "show", h.thread))["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", ["open", "until", "agent_gone"])
async def test_a_hold_ends_the_question_and_only_puts_it_off(tmp_path, monkeypatch, hold) -> None:
    placement_clock(monkeypatch)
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
@pytest.mark.parametrize("last_look", [timedelta(hours=4), timedelta(hours=6) - timedelta(seconds=1)])
async def test_open_decision_returns_for_review_six_hours_after_the_answer(tmp_path, monkeypatch, last_look):
    monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", bound)
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        causes, [first] = await delivered(h, monkeypatch, said + QUIET)
        assert causes == ["done"]
        answered = said + QUIET + timedelta(minutes=2)
        with monkeypatch.context() as clock:
            stamp = tags.timestamp
            clock.setattr(tags, "timestamp", lambda value=None: stamp(value or answered))
            await reviewed(h, h.desk, review={"kind": "open", "reason": "A progress update is due."})

        due = answered + timedelta(hours=6)
        for at in (answered, answered + last_look):
            causes, sent = await delivered(h, monkeypatch, at)
            assert not causes and not sent
            deadline = await h.store.submit(lambda c: events.job(c, h.thread)["task_due_at"])
            assert tags.instant(deadline) == min(at + QUIET, due)
        causes, [second] = await delivered(h, monkeypatch, due, due)
        assert causes == ["done"] and first["notice_id"] != second["notice_id"]
        assert "Finish the thread when the conversation is over" in second["body"]
        seen = await command(h, "show", h.thread)
        assert seen["state"] == "open"
        result = await command(h, "finish", h.thread, caller=h.desk, request_id="finish",
                               expected_revision=seen["revision"], reason="Decision made")
        assert result["state"] == "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("dated", ["with", "after", "past", "before", "new_words"])
async def test_an_open_decision_holds_until_the_day_the_desk_named(tmp_path, monkeypatch, dated):
    async with live(tmp_path, preview=False) as h:
        async def place(at, **extra):
            with monkeypatch.context() as clock:
                stamp = tags.timestamp
                clock.setattr(tags, "timestamp", lambda value=None: stamp(value or at))
                await reviewed(h, h.desk, **extra)

        now = tags.instant((await decide(h))["happened_at"]) + QUIET
        check = now + (timedelta(hours=1) if dated == "past" else timedelta(days=3))
        day, judged = {"next_check": tags.timestamp(check)}, {"review": {"kind": "open", "reason": "The result comes on that day."}}
        if dated == "before":
            await place(now - timedelta(minutes=1), **day)
        assert await look(h, monkeypatch, now) == ["done"]
        await place(now, **judged, **(day if dated in ("with", "past", "new_words") else {}))
        if dated == "after":
            await place(now + timedelta(minutes=1), **day)
        if dated == "new_words":  # The next decision names no day, so the older one no longer holds.
            now = max(now, tags.instant((await decide(h, key="new"))["happened_at"]) + QUIET)
            assert await look(h, monkeypatch, now) == ["done"]
            await place(now, **judged)
        six = now + timedelta(hours=6)
        assert not await look(h, monkeypatch, six - timedelta(seconds=1))
        if dated in ("with", "after"):
            assert not await look(h, monkeypatch, six)
            assert not await look(h, monkeypatch, check - timedelta(seconds=1))
            assert await look(h, monkeypatch, check) == ["done"]
            return
        assert await look(h, monkeypatch, six) == ["done"]
        if dated != "past":  # It still is the day of the desk's reminder.
            assert await h.store.submit(lambda c: events.job(c, h.thread)["deadline"]) == day["next_check"]


@pytest.mark.asyncio
async def test_operator_keep_open_still_prevents_review_after_six_hours(tmp_path, monkeypatch):
    from test_thread_rolling import suggest, send, state, tap

    monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", bound)
    async with live(tmp_path) as h:
        card = await suggest(h)
        assert (await send(h, tap(card, "keep_open")))["outcome"] == "held"
        later = datetime.now(timezone.utc) + timedelta(hours=7)
        causes, sent = await delivered(h, monkeypatch, later, later + QUIET)
        assert not causes and not sent
        assert (await state(h))["hold"]["until"] is None


@pytest.mark.asyncio
async def test_new_words_end_the_conclusion_and_the_desk_is_asked_once(tmp_path, monkeypatch) -> None:
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        late = said + QUIET + timedelta(minutes=1)
        assert await look(h, monkeypatch, late) == ["done"] and await look(h, monkeypatch, late) == ["done"]
        # A current discussion decision, unlike a legacy staffing receipt, settles these words.
        await reviewed(h, h.desk, review={"kind": "open", "reason": "The operator is comparing the layouts."})
        for hours in (2, 4, 5):
            assert not await look(h, monkeypatch, said + timedelta(hours=hours))
        # The agent says that the discussion is over, and then the operator writes again.
        await h.store.submit(lambda conn: (staffing.require_task(conn, h.thread, staffing.DONE), conn.commit()))
        assert await look(h, monkeypatch, said) == ["done"]
        await input_source(h, "more", "One more thing.")
        assert not await look(h, monkeypatch, said + timedelta(minutes=1))


@pytest.mark.asyncio
async def test_work_only_final_does_not_move_the_desk_check(tmp_path, monkeypatch):
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        said = tags.instant(source["happened_at"])
        later = tags.timestamp(said + timedelta(hours=2))
        final = await provider_event(h, "ASSIST_TEXT", "Simulator checks are running.", timestamp=later)
        await h.ledger.request("tag.add", {"subject": f"direct_reply:{final}", "tag": "thread:" + h.thread}, OPERATOR)
        assert not await look(h, monkeypatch, said + QUIET - timedelta(seconds=1))
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        assert (await command(h, "show", h.thread))["state"] == "open"


@pytest.mark.asyncio
async def test_desk_can_record_one_open_discussion_until_the_next_input(tmp_path, monkeypatch):
    from test_thread_status import update
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Waiting for the operator to compare layouts."})
        final = await provider_event(h, "ASSIST_TEXT", "The comparison is ready.")
        await h.ledger.request("tag.add", {"subject": f"direct_reply:{final}", "tag": "thread:" + h.thread}, OPERATOR)
        await update(h, "late", [dict(kind="progress", result="Done", owner="Studio", next="Wait for feedback")])
        for hours in (2, 3, 4):
            assert not await look(h, monkeypatch, said + timedelta(hours=hours))
        await decide(h, key="new")
        assert await look(h, monkeypatch, said + timedelta(hours=5)) == ["done"]
        task = await h.store.submit(lambda c: staffing.open_task(c, h.thread))
        assert staffing._causes(task)["done"]["input"][2] == "new"


@pytest.mark.asyncio
async def test_a_later_agent_turn_cannot_hide_the_operator_from_a_pending_review(tmp_path, monkeypatch):
    from test_thread_review import answered
    from test_thread_status import update
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        await h.store.submit(lambda conn: (staffing.require_task(conn, h.thread, staffing.DONE), conn.commit()))
        again = await input_source(h, "again", "Let's reconsider.")
        final = await provider_event(h, "ASSIST_TEXT", "Test results are in.")
        await h.ledger.request("tag.add", {"subject": f"direct_reply:{final}", "tag": "thread:" + h.thread}, OPERATOR)
        assert not await look(h, monkeypatch, said + timedelta(minutes=1))
        await answered(h)
        await update(h, "new-turn", [dict(kind="mark", classification="query", source=again)])
        assert not await look(h, monkeypatch, said + QUIET)
        assert await look(h, monkeypatch, said + QUIET + timedelta(minutes=1)) == ["done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", ["classified_message", "question_card"])
async def test_a_real_exchange_never_becomes_a_quiet_review(tmp_path, monkeypatch, pending):
    from test_thread_status import update

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        if pending == "classified_message":
            request = await input_source(h, "unanswered", "Can I see a sample?")
            await update(h, "mark", [dict(kind="mark", classification="query", source=request)])
        else:
            h.db.create_agent_question(origin_thread_id=h.thread, envelope={
                "question_id": "layout", "dedup_key": "layout", "producer_stream_id": h.source[0],
                "producer_session_generation": h.source[1], "title": "Which layout?", "body": "Choose",
                "response_mode": "free_text"})
        for days in (1, 3):
            assert not await look(h, monkeypatch, said + timedelta(days=days))


@pytest.mark.asyncio
async def test_accepted_input_releases_hold_and_supersedes_waiting_completion(tmp_path, monkeypatch):
    from test_thread_status import update
    from test_thread_review import answered

    async with live(tmp_path, preview=False) as h:
        original = await decide(h)
        said = tags.instant(original.pop("happened_at"))
        await reviewed(h, h.desk, keep_open=True)
        await update(h, "done", [dict(kind="progress", source=original, outcome="Complete", done=True)])
        assert not await look(h, monkeypatch, said + timedelta(minutes=1))
        latest = await input_source(h, "next", "Please check another option.")
        assert not await h.store.submit(lambda c: c.execute(
            "SELECT keep_open FROM v2_thread_reviews WHERE thread_id=?", (h.thread,)).fetchone()[0])
        await answered(h)
        await update(h, "covered", [dict(kind="mark", classification="query", source=latest)])
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await update(h, "stale", [dict(kind="progress", source=original, outcome="Complete", done=True)])
        assert not await look(h, monkeypatch, said + timedelta(minutes=5))
        assert await look(h, monkeypatch, said + timedelta(minutes=61)) == ["done"]


@pytest.mark.asyncio
async def test_judged_discussion_ignores_duplicate_early_completion(tmp_path, monkeypatch):
    from test_thread_status import update

    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        said = tags.instant(source.pop("happened_at"))
        outcome = dict(kind="progress", source=source, outcome="Settled", done=True)
        await update(h, "early", [outcome])
        assert await look(h, monkeypatch, said) == ["done"]
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Waiting for comparison."})
        for i in range(3):
            await update(h, "repeat-" + str(i), [outcome])
            assert not await look(h, monkeypatch, said + timedelta(hours=4+i))


@pytest.mark.asyncio
async def test_expired_hold_restores_an_early_completion_before_the_hour(tmp_path, monkeypatch):
    from test_thread_status import update

    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        said = tags.instant(source.pop("happened_at"))
        await reviewed(h, h.desk, keep_open_until=tags.timestamp(said + timedelta(minutes=20)))
        await update(h, "early", [dict(kind="progress", source=source, outcome="Done", done=True)])
        assert not await look(h, monkeypatch, said + timedelta(minutes=2))
        await h.store.submit(lambda c: (c.execute("UPDATE v2_thread_reviews SET keep_open_until='2020-01-01T00:00:00Z'"), c.commit()))
        assert await look(h, monkeypatch, said + timedelta(minutes=21)) == ["done"]


#: In a trial the desk closed two threads on these words. They are about the question.
ANSWERS_ONLY = "one short answer from each of you please, then it's done"


def test_the_public_rule_closes_nothing_on_words_about_a_question():
    rules = (Path(__file__).resolve().parents[3] / "process/agents/assistant_conversation_baseline.md").read_text(encoding="utf-8")
    assert "clearly asks to close the discussion, here or in its thread," in rules and ANSWERS_ONLY in rules.replace("’", "'")


@pytest.mark.asyncio
@pytest.mark.parametrize("early", [False, True])
async def test_a_fresh_answer_keeps_the_thread_open_for_its_own_hour(tmp_path, monkeypatch, early):
    """The desk's rule needs nothing new: held until an hour after the last answer, the same check comes back."""
    from test_thread_status import update

    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        said = tags.instant(source.pop("happened_at"))
        at = said + (timedelta(minutes=2) if early else QUIET)
        if early:
            await update(h, "early", [dict(kind="progress", source=source, outcome="Done", done=True)])
        assert await look(h, monkeypatch, at) == ["done"]
        text = (await asked(h, monkeypatch))[h.thread]
        assert "less than an hour old, first keep it open until an hour after that answer" in text
        assert "only a clear request of the operator to close it, in the main chat or in the thread, ends it" in text and ANSWERS_ONLY in text
        until = at + QUIET
        await reviewed(h, h.desk, keep_open_until=tags.timestamp(until))
        assert not await look(h, monkeypatch, until - timedelta(seconds=1))
        await h.store.submit(lambda c: (c.execute("UPDATE v2_thread_reviews SET keep_open_until='2020-01-01T00:00:00Z'"), c.commit()))
        assert await look(h, monkeypatch, until + timedelta(seconds=1)) == ["done"]


@pytest.mark.asyncio
async def test_early_signal_cannot_finish_over_an_unanswered_message(tmp_path):
    from test_thread_status import update
    from test_thread_rolling import show

    async with live(tmp_path, preview=False) as h:
        await decide(h)
        source = await input_source(h, "followup", "Tell me the result.")
        await update(h, "early", [dict(kind="mark", source=source, classification="query"),
                                  dict(kind="progress", source=source, outcome="Done", done=True)])
        with pytest.raises(ValueError, match="thread_pending_reply"):
            await reviewed(h, h.desk, review={"kind": "finish", "reason": "Settled."})
        assert (await show(h))["state"] == "open"


@pytest.mark.asyncio
async def test_keep_open_protects_one_input_across_agent_updates_and_a_real_send(tmp_path):
    from test_thread_rolling import suggest, send, state, tap
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path) as h:
        card = await suggest(h)
        assert (await send(h, tap(card, "keep_open")))["outcome"] == "held"
        held = (await state(h))["hold"]
        assert held["until"] is None
        assert (await reviewed(h, h.desk, keep_open=True))["review"]["keep_open_until"] is None
        final = await provider_event(h, "ASSIST_TEXT", "A build passed.")
        await h.ledger.request("tag.add", {"subject": f"direct_reply:{final}", "tag": "thread:" + h.thread}, OPERATOR)
        assert "hold" in await state(h)
        await input_source(h, "continue", "Let us continue.")
        assert "hold" not in await state(h)
        await reviewed(h, h.desk, keep_open=True)
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, dict(request_id="late", revision=held["revision"], release_hold=True))
        assert "hold" in await state(h)


@pytest.mark.asyncio
async def test_answer_clears_hold_but_its_late_filing_does_not_clear_a_newer_hold(tmp_path):
    from test_thread_rolling import state
    async with live(tmp_path, preview=False) as h:
        await decide(h)
        for key, hold_after in (("first", False), ("second", True)):
            await reviewed(h, h.desk, keep_open=True)
            card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
                "question_id": key, "dedup_key": key, "producer_stream_id": h.source[0],
                "producer_session_generation": h.source[1], "title": "Which?", "body": "Choose",
                "response_mode": "free_text"})
            await h.ledger.request("tag.add", {"subject": "question:" + key, "tag": "thread:" + h.thread}, OPERATOR)
            h.db.answer_agent_question_for_notification(card["notification_id"], {
                "actor_class": "direct_operator", "actor_verified": True, "actor_stream_id": None, "text": "Large"})
            h.db.consume_answered_agent_question_for_notification(card["notification_id"])
            if hold_after:
                await reviewed(h, h.desk, keep_open=True)
            await h.ledger.request("tag.add", {"subject": "answer:" + key, "tag": "thread:" + h.thread}, OPERATOR)
            assert ("hold" in await state(h)) == hold_after


@pytest.mark.asyncio
async def test_mobile_send_clears_hold_once_and_replay_cannot_clear_another(tmp_path):
    from test_thread_rolling import state
    async with live(tmp_path, preview=False) as h:
        await reviewed(h, h.desk, keep_open=True)
        args = dict(thread_id=h.thread, request_id="mobile-first", input="Another option")
        with pytest.raises((VerbError, ValueError)):
            await rpc(h, APPEND, **dict(args, input=""))
        assert "hold" in await state(h)
        saved = await rpc(h, APPEND, **args)
        assert saved["state"] == "saved" and "hold" not in await state(h)
        await reviewed(h, h.desk, keep_open=True)
        assert await rpc(h, APPEND, **args) == saved
        assert "hold" in await state(h)


@pytest.mark.asyncio
async def test_admission_order_breaks_a_tie_even_if_the_older_id_sorts_last(tmp_path, monkeypatch):
    import thread_discussion
    from test_thread_status import update
    from test_thread_review import answered

    async with live(tmp_path, preview=False) as h:
        await decide(h)
        stamp = tags.timestamp()
        original = tags.timestamp
        monkeypatch.setattr(tags, "timestamp", lambda at=None: original(at) if at is not None else stamp)
        first = await input_source(h, "z-last")
        await answered(h)
        await update(h, "before", [dict(kind="mark", source=first, classification="query")])
        when = tags.instant(stamp) + QUIET + timedelta(minutes=1)
        assert await look(h, monkeypatch, when) == ["done"]
        await reviewed(h, h.desk, review={"kind":"open", "reason":"Check the examples."})
        second = await input_source(h, "a-first")
        await answered(h)
        await update(h, "after", [dict(kind="mark", source=second, classification="query")])
        _, key = await h.store.submit(lambda c: thread_discussion.latest(c, h.ledger, h.thread, h.source[0]))
        assert key[2] == "a-first"
        assert await look(h, monkeypatch, when) == ["done"]


@pytest.mark.asyncio
async def test_verified_promise_resolution_permits_exactly_one_new_assessment(tmp_path, monkeypatch):
    from test_thread_lead_moves import auth
    from test_thread_status import update
    from test_thread_post_wire import mode

    monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")
    monkeypatch.setattr("thread_promises.ready", lambda *args: True)
    async with live(tmp_path, preview=False) as h:
        await mode(h, "reply")
        source = await decide(h)
        said = tags.instant(source.pop("happened_at"))
        async def post(key, **flags):
            return await command(h, "post", h.thread, caller=auth(h.source), key=key, message="Map proof.", **flags)
        opened = await post("open", owes="Send proof", owes_due="+1h")
        oid = opened["owed_id"]
        await update(h, "first", [dict(kind="progress", source=source, outcome="Decided", done=True)])
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Still waiting for " + oid})
        assert not await look(h, monkeypatch, said + QUIET)
        saved = await post("deliver", closes=[oid], expected_revision=1)
        key = saved["publication_key"]
        stream = await h.store.submit(lambda c: c.execute(
            "SELECT stream_id FROM v2_assistant_composite_publications WHERE publication_key=?", (key,)).fetchone()[0])
        proof = dict(subject_kind="publication", subject_stream=stream, subject_id=key)
        final = dict(kind="progress", source=proof, outcome="Proof delivered", done=True)
        await update(h, "second", [final])
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Checking the proof."})
        await update(h, "third", [final])
        assert not await look(h, monkeypatch, said + 2 * QUIET)


@pytest.mark.asyncio
async def test_admission_in_flight_blocks_quiet_check_delivery_and_judgment(tmp_path, monkeypatch):
    from test_thread_finish import fence

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        sending = "INSERT INTO v2_chat_send_fences(request_id,thread_id) VALUES ('moving',?)"
        await fence(h, sending)
        assert not await look(h, monkeypatch, said + QUIET)
        await fence(h, "DELETE FROM v2_chat_send_fences WHERE thread_id=?")
        assert await look(h, monkeypatch, said + QUIET + timedelta(minutes=6)) == ["done"]
        await fence(h, sending)
        assert not await h.store.submit(lambda c: staffing.Scan(c, h.ledger).notice(h.thread))
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await reviewed(h, h.desk, review={"kind": "open", "reason": "Wait for feedback."})


@pytest.mark.asyncio
async def test_upgrade_rechecks_old_deadlines_and_legacy_judgment(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])

        def upgrade(conn):
            with conn:
                conn.execute("UPDATE v2_thread_review_jobs SET task_due_at=? WHERE thread_id=?",
                             (tags.timestamp(said + 3 * QUIET), h.thread))
                for name in ("judgment", "early_input", "hold_frontier"):
                    conn.execute(f"ALTER TABLE v2_thread_review_jobs DROP COLUMN {name}")
                staffing.initialize(conn)
        await h.store.submit(upgrade)
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        await h.store.submit(lambda c: (staffing._end(c, h.thread, "ready"), c.commit()))
        await h.store.submit(upgrade)
        assert await look(h, monkeypatch, said + 4 * QUIET) == ["done"]


@pytest.mark.asyncio
async def test_active_builds_and_legacy_wait_get_one_discussion_check_each(tmp_path, monkeypatch):
    from test_thread_lead_moves import seat
    from test_thread_status import update
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path, preview=False) as h:
        threads = []
        for i in range(12):
            if i:
                h.thread = (await command(h, "open", caller=h.desk, title=f"Build {i}"))["thread_id"]
                h.source = await seat(h, f"reader-{i}")
                await command(h, "lead.set", h.thread, stream=h.source[0])
                goal = await input_source(h, f"objective-{i}", "Build it")
                await update(h, "objective", [dict(kind="objective", text="Goal", source=goal)])
            said = tags.instant((await decide(h, key=f"message-{i}"))["happened_at"])
            for minutes in (19, 43):
                final = await provider_event(h, "ASSIST_TEXT", f"Update {i}.{minutes}",
                                             timestamp=tags.timestamp(said + timedelta(minutes=minutes)))
                await h.ledger.request("tag.add", {"subject": f"direct_reply:{final}", "tag": "thread:" + h.thread}, OPERATOR)
            threads.append((h.thread, said))
            if i == 10:
                await reviewed(h, h.desk, keep_open_until=tags.timestamp(said + 8 * QUIET))
            if i == 11:
                def judge(conn):
                    with conn:
                        staffing.require_task(conn, h.thread, staffing.DONE)
                        staffing._end(conn, h.thread, "ready")
                await h.store.submit(judge)

        # The rolling fixture has a bound desk but leaves its digest disabled.
        def recipient(conn, composite):
            desk = composite.owed.binding(conn)
            return desk["stream_id"], desk["generation"]

        monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", recipient)

        async def count():
            active = await h.store.submit(lambda c: {t for t, _ in threads if staffing.open_task(c, t)})
            prefixes = tuple(f"thread-help:assignment:{t}:task-" for t, _ in threads)
            return active, sum(n["notice_id"].startswith(prefixes) for n in await notices(h))

        await look(h, monkeypatch, threads[0][1] + QUIET - timedelta(seconds=1))
        assert await count() == (set(), 0)
        expected = {t for t, _ in threads} - {threads[10][0]}  # Only the explicit hold remains.
        for offset in (0, 1):
            await look(h, monkeypatch, threads[-1][1] + QUIET + timedelta(seconds=offset))
            assert await count() == (expected, 11)
        for t in sorted(expected):
            await reviewed(h, h.desk, identity=t, review=dict(kind="open", reason="Waiting for feedback."))
        assert h.store.stop()
        h.store.start()
        await h.ledger.initialize()
        await look(h, monkeypatch, threads[-1][1] + 6 * QUIET)
        assert await count() == (set(), 11)


@pytest.mark.asyncio
async def test_consumed_unfiled_answer_blocks_assessment_and_pending_finish(tmp_path, monkeypatch):
    from test_thread_review import cleanup

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "late", "dedup_key": "late", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Which?", "body": "Pick", "response_mode": "free_text"})
        await h.ledger.request("tag.add", {"subject": "question:late", "tag": "thread:" + h.thread}, OPERATOR)
        h.db.answer_agent_question_for_notification(card["notification_id"], {
            "actor_class": "direct_operator", "actor_verified": True, "text": "Small"})
        h.db.consume_answered_agent_question_for_notification(card["notification_id"])
        assert h.store.stop()
        h.store.start()
        await h.ledger.initialize()
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await reviewed(h, h.desk, review={"kind": "open", "reason": "More revisions."})
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await cleanup(h, h.desk)
        await h.ledger.request("tag.add", {"subject": "answer:late", "tag": "thread:" + h.thread}, OPERATOR)
        assert not await look(h, monkeypatch, said + 2 * QUIET)


@pytest.mark.asyncio
@pytest.mark.parametrize("judged", [False, True])
async def test_unfiled_answer_is_told_once_and_checked_again_once_filed(tmp_path, monkeypatch, judged):
    """After the quiet hour the desk hears once that an answer waits to be filed, with no verdict and no finish."""
    from test_thread_review import cleanup

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        if judged:  # A pending check stays hidden behind the unfiled answer.
            assert await look(h, monkeypatch, said + QUIET) == ["done"]
        card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "late", "dedup_key": "late", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Which?", "body": "Pick", "response_mode": "free_text"})
        await h.ledger.request("tag.add", {"subject": "question:late", "tag": "thread:" + h.thread}, OPERATOR)
        h.db.answer_agent_question_for_notification(card["notification_id"], {
            "actor_class": "direct_operator", "actor_verified": True, "text": "Small"})
        h.db.consume_answered_agent_question_for_notification(card["notification_id"])
        await asked(h, monkeypatch)

        async def told():
            prefix = f"thread-help:assignment:{h.thread}:"
            return [n for n in await notices(h) if n["notice_id"].startswith(prefix)]
        for at in (2, 24):
            assert await look(h, monkeypatch, said + at * QUIET) == ["done", "filing"][not judged:]
            [item] = [i for i in await h.store.submit(lambda c: staffing.due(
                c, h.ledger, h.ledger.composite.owed.binding(c)["stream_id"])) if i["thread_id"] == h.thread]
            assert item["reasons"] == ["filing"] and item["ready_key"] is None
            text = item["text"]
            assert "not filed in this thread yet: late." in text
            assert not any(word in text for word in ("thread finish", "To finish it", "--ready-for", "review kind open"))
            [notice], stamp = await told(), tags.timestamp(said + at * QUIET)
            await h.store.submit(lambda c: (c.execute("UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?",
                                                      (stamp, notice["notice_id"])), c.commit()))
        if judged:  # Without a pending check neither of them reads the discussion.
            with pytest.raises(ValueError, match="thread_revision_conflict"):
                await reviewed(h, h.desk, review={"kind": "open", "reason": "More revisions."})
            with pytest.raises(ValueError, match="thread_revision_conflict"):
                await cleanup(h, h.desk)
        await h.ledger.request("tag.add", {"subject": "answer:late", "tag": "thread:" + h.thread}, OPERATOR)
        if judged:  # The filed answer is new input, so the old check ends first.
            assert not await look(h, monkeypatch, said + 25 * QUIET)
        assert await look(h, monkeypatch, said + 26 * QUIET) == ["done"]
        assert "not filed" not in (await asked(h, monkeypatch))[h.thread]


def bound(conn, composite):
    desk = composite.owed.binding(conn)
    return desk["stream_id"], desk["generation"]


async def consumed(h, key):
    """An operator answer on a card of the thread that its agent consumed before the answer was filed."""
    card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
        "question_id": key, "dedup_key": key, "producer_stream_id": h.source[0],
        "producer_session_generation": h.source[1], "title": "Which?", "body": "Pick", "response_mode": "free_text"})
    await h.ledger.request("tag.add", {"subject": "question:" + key, "tag": "thread:" + h.thread}, OPERATOR)
    h.db.answer_agent_question_for_notification(card["notification_id"], {
        "actor_class": "direct_operator", "actor_verified": True, "text": "Small"})
    h.db.consume_answered_agent_question_for_notification(card["notification_id"])


async def delivered(h, monkeypatch, *times):
    """A look at each time. What it sends is delivered at once. Returns the last causes and every notice sent."""
    sent = []
    for at in times:
        causes = await look(h, monkeypatch, at)
        new = [n for n in await notices(h) if n["notice_id"].startswith(f"thread-help:assignment:{h.thread}:")
               and not n["delivered_at"]]
        await h.store.submit(lambda c: (c.executemany("UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?",
                                                      [(tags.timestamp(at), n["notice_id"]) for n in new]), c.commit()))
        sent += new
    return causes, sent


async def shown(h):
    def read(conn):
        return staffing.due(conn, h.ledger, staffing.thread_subscription._desk_recipient(conn, h.ledger.composite)[0])
    return [item for item in await h.store.submit(read) if item["thread_id"] == h.thread]


def again(at):
    """Looks close together and far apart."""
    return at, at + timedelta(minutes=2), at + timedelta(minutes=10), at + 20 * QUIET


@pytest.mark.asyncio
async def test_unfiled_answers_on_a_task_already_told_are_told_once_each(tmp_path, monkeypatch):
    """An older delivered notice of the same task does not count as telling the desk of a newer unfiled answer."""
    monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", bound)
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        causes, [first] = await delivered(h, monkeypatch, said + QUIET)
        assert causes == ["done"] and "not filed" not in first["body"]
        [item] = await shown(h)
        await consumed(h, "late")
        for key, at, waiting in (("", 3 * QUIET, "late"), ("later", 30 * QUIET, "late, later")):
            if key:
                await consumed(h, key)
            causes, sent = await delivered(h, monkeypatch, *again(said + at))
            assert causes == ["done", "filing"]
            assert [f"not filed in this thread yet: {waiting}." in n["body"] for n in sent] == [True]
            [now] = await shown(h)
            assert now["task_id"] == item["task_id"] and now["reasons"] == ["filing"] and now["ready_key"] is None
        for key in ("late", "later"):
            await h.ledger.request("tag.add", {"subject": "answer:" + key, "tag": "thread:" + h.thread}, OPERATOR)
        assert not await look(h, monkeypatch, said + 60 * QUIET)
        assert await look(h, monkeypatch, said + 61 * QUIET) == ["done"]


@pytest.mark.asyncio
async def test_filing_hands_back_to_the_ordinary_check_and_tells_a_new_desk(tmp_path, monkeypatch):
    """The done task after filing is told as usual, a new unfiled answer on it once, and a new desk once more."""
    monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", bound)
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        await consumed(h, "late")
        causes, sent = await delivered(h, monkeypatch, *again(said + 2 * QUIET))
        assert causes == ["filing"] and ["not filed in this thread yet: late." in n["body"] for n in sent] == [True]
        await h.ledger.request("tag.add", {"subject": "answer:late", "tag": "thread:" + h.thread}, OPERATOR)
        causes, [done] = await delivered(h, monkeypatch, said + 23 * QUIET)
        assert causes == ["done"] and "review kind open" in done["body"] and "not filed" not in done["body"]
        await consumed(h, "later")
        causes, sent = await delivered(h, monkeypatch, *again(said + 24 * QUIET))
        assert causes == ["done", "filing"] and ["yet: later." in n["body"] for n in sent] == [True]
        monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", lambda conn, composite: tuple(h.source))
        causes, sent = await delivered(h, monkeypatch, *again(said + 45 * QUIET))
        assert [(n["recipient_stream_id"], "yet: later." in n["body"]) for n in sent] == [(h.source[0], True)]
        assert [i["reasons"] for i in await shown(h)] == [["filing"]]


@pytest.mark.asyncio
async def test_unfiled_answer_leaves_the_reminders_of_a_loss_alone(tmp_path, monkeypatch):
    """A loss is reminded every five minutes. The unfiled answer is named in one of them."""
    monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", bound)
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        await consumed(h, "late")
        monkeypatch.setattr(staffing.Scan, "problem", lambda scan, lead: "The assigned seat is unavailable.")
        times = [said + 2 * QUIET + timedelta(seconds=staffing.REMIND_S * n / 2) for n in range(7)]
        causes, sent = await delivered(h, monkeypatch, *times)
        assert set(causes) == {"filing", "loss"} and len({n["notice_id"].rsplit(":", 2)[1] for n in sent}) == 1
        told = [("seat is unavailable" in n["body"], "yet: late." in n["body"]) for n in sent]
        assert told == [(True, True)] + [(True, False)] * 3


@pytest.mark.asyncio
async def test_discussion_decision_preserves_checkpoint_and_message_replaces_hold_deadline(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        check = tags.timestamp(said + 8 * QUIET)
        await reviewed(h, h.desk, next_check=check, keep_open_until=tags.timestamp(said + 4 * QUIET))
        await decide(h, key="newer")
        assert await h.store.submit(lambda c: events.job(c, h.thread)["deadline"]) == check
        assert await look(h, monkeypatch, said + 2 * QUIET) == ["done"]
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Further decisions."})
        assert await h.store.submit(lambda c: events.job(c, h.thread)["deadline"]) == check


@pytest.mark.asyncio
async def test_late_progress_does_not_cover_a_new_decision(tmp_path, monkeypatch):
    from test_thread_recaps import PROGRESS
    from test_thread_status import update

    async with live(tmp_path, preview=False) as h:
        old = await decide(h)
        old.pop("happened_at")
        said = tags.instant((await decide(h, key="later", progress=False))["happened_at"])
        await update(h, "unrelated", [dict(PROGRESS, result="Building old work", source=old)])
        # The desk is asked anyway and told that the new decision still has no next step.
        assert await look(h, monkeypatch, said + 2 * QUIET) == ["done"]
        assert "after 1 decision" in (await asked(h, monkeypatch))[h.thread]
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await update(h, "late", [dict(kind="progress", source=old, outcome="Done", done=True)])


@pytest.mark.asyncio
async def test_legacy_judgment_is_rechecked_after_unrelated_staffing(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        assert await look(h, monkeypatch, said + QUIET) == ["done"]

        def replace(conn):
            with conn:
                staffing._end(conn, h.thread, "ready")
                staffing.require_task(conn, h.thread, staffing.LOSS)
                staffing._end(conn, h.thread, "recovered")
        await h.store.submit(replace)
        assert await look(h, monkeypatch, said + 3 * QUIET) == ["done"]


def test_replacement_readiness_cannot_judge_the_discussion(tmp_path, monkeypatch):
    async def scenario(world):
        await world.lose()
        await world.pass_()
        await bind(world.h, SENDER)
        await world.read(lambda c: (staffing.require_task(c, world.h.thread, staffing.DONE,
                                                        input=["operator_message", "stream", "unknown", "routes", 9]),
                                    c.commit()))
        [item] = await world.due()
        assert item["reasons"] == ["loss"]
        told = await world.tells(SENDER, "read")
        await world.ready(SENDER, told, item["ready_key"])
        task = await world.task()
        assert not task["judgment"] and not task["task_end"]
        assert list(staffing._causes(task)) == ["done"]
    case(tmp_path, monkeypatch, scenario)


@pytest.mark.asyncio
async def test_hold_and_answer_order_uses_snapshot_even_with_identical_time(tmp_path, monkeypatch):
    from test_thread_rolling import state

    async with live(tmp_path, preview=False) as h:
        await decide(h)
        stamp = tags.timestamp()
        original = tags.timestamp
        monkeypatch.setattr(tags, "timestamp", lambda at=None: original(at) if at is not None else stamp)
        for key, later in (("a", False), ("b", True)):
            await reviewed(h, h.desk, keep_open=True)
            card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
                "question_id": key, "dedup_key": key, "producer_stream_id": h.source[0],
                "producer_session_generation": h.source[1], "title": "Which?", "body": "Choose",
                "response_mode": "free_text"})
            await h.ledger.request("tag.add", {"subject": "question:" + key, "tag": "thread:" + h.thread}, OPERATOR)
            h.db.answer_agent_question_for_notification(card["notification_id"], {
                "actor_class": "direct_operator", "actor_verified": True, "text": "Large"}, now=stamp)
            if later:
                await reviewed(h, h.desk, keep_open=True)
            await h.ledger.request("tag.add", {"subject": "answer:" + key, "tag": "thread:" + h.thread}, OPERATOR)
            assert ("hold" in await state(h)) == later
        import thread_discussion
        with pytest.raises(ValueError, match="thread_input_order_unknown"):
            await h.store.submit(lambda c: thread_discussion.latest(c, h.ledger, h.thread, h.source[0]))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["offer", "finish", "answered_first", "busy"])
async def test_question_reservation_protects_discussion(tmp_path, monkeypatch, path):
    """Force the separate question writer into the gap between the two checks."""
    from contextlib import closing
    import sqlite3
    from test_thread_rolling import NotificationStore
    from test_thread_review import cleanup

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        with closing(NotificationStore(h.ledger.questions_path)) as writer:
            writer._conn.execute("PRAGMA busy_timeout=0")
            if path == "busy":
                writer._conn.execute("BEGIN IMMEDIATE")
                try:
                    with pytest.raises(ValueError, match="thread_revision_conflict"):
                        await cleanup(h, h.desk, ruling_message_id=None)
                finally:
                    writer._conn.rollback()
                assert (await command(h, "show", h.thread))["state"] == "open"
                assert (await cleanup(h, h.desk, ruling_message_id=None))["state"] == "finished"
                return
            card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
                "question_id": "race", "dedup_key": "race", "producer_stream_id": h.source[0],
                "producer_session_generation": h.source[1], "title": "Which?", "body": "Choose",
                "response_mode": "free_text"})
            await h.ledger.request("tag.add", {"subject": "question:race", "tag": "thread:" + h.thread}, OPERATOR)

            def answer():
                writer.answer_agent_question_for_notification(card["notification_id"], {
                    "actor_class": "direct_operator", "actor_verified": True, "text": "Revise the draft"})
                writer.consume_answered_agent_question_for_notification(card["notification_id"])

            attempted = []
            original = staffing.Scan._talked

            def interleave(scan, task):
                stale = original(scan, task)
                if not attempted:
                    try:
                        answer()
                        attempted.append("consumed")
                    except sqlite3.OperationalError as exc:
                        writer._conn.rollback()
                        assert "locked" in str(exc)
                        attempted.append("reserved")
                return stale

            if path == "answered_first":
                answer()
            else:
                monkeypatch.setattr(staffing.Scan, "_talked", interleave)
            if path == "offer":
                assert not await h.store.submit(lambda c: staffing.Scan(c, h.ledger).present(staffing.open_task(c, h.thread)))
            else:
                with pytest.raises(ValueError, match="thread_question_pending|thread_revision_conflict"):
                    await cleanup(h, h.desk, ruling_message_id=None)
            if path != "answered_first":
                assert attempted == ["reserved"]
                answer()
            assert (await command(h, "show", h.thread))["state"] == "open"


@pytest.mark.asyncio
async def test_discussion_reservation_lasts_through_ledger_commit(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    import thread_finish_notice
    from test_thread_review import cleanup

    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        original = thread_finish_notice.record
        seen = []

        def after_finish(conn, *args):
            assert conn.in_transaction
            with closing(sqlite3.connect(h.ledger.questions_path, timeout=0)) as other:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    other.execute("BEGIN IMMEDIATE")
            seen.append(True)
            return original(conn, *args)

        monkeypatch.setattr(thread_finish_notice, "record", after_finish)
        assert (await cleanup(h, h.desk, ruling_message_id=None))["state"] == "finished"
        assert seen == [True]
        with closing(sqlite3.connect(h.ledger.questions_path, timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")


@pytest.mark.asyncio
@pytest.mark.parametrize("file_before_answer", [False, True])
async def test_last_answer_completes_its_ordinary_thread_without_manual_tags(tmp_path, file_before_answer):
    from test_thread_finish import finish
    from test_thread_review import answered
    from test_thread_status import update
    from thread_filing import ThreadLedgerFiling

    async with live(tmp_path, preview=False) as h:
        earlier = await input_source(h, "earlier")
        await answered(h)
        await update(h, "covered", [dict(kind="mark", classification="query", source=earlier)])
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "choice", "dedup_key": "choice", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Which?", "body": "Pick", "response_mode": "free_text"})
        if file_before_answer:
            await filing.tick()
        h.db.answer_agent_question_for_notification(card["notification_id"], {
            "actor_class": "direct_operator", "actor_verified": True, "text": "Small"})
        h.db.consume_answered_agent_question_for_notification(card["notification_id"])
        await filing.tick()
        await filing.tick()
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await update(h, "stale", [dict(kind="progress", source=earlier, outcome="Done", done=True)])
        source = dict(subject_kind="answer", subject_stream="", subject_id="choice")
        result = await update(h, "last", [dict(kind="progress", source=source, outcome="Done", done=True)])
        assert result["changed"] == 1
        for kind in ("question", "answer"):
            assert await h.store.read_feature(lambda c: tags.live_tags(c, (kind, "", "choice"))) == [("thread", h.thread)]
        await finish(h, h.thread, h.desk)
        assert (await command(h, "show", h.thread))["state"] == "finished"


@pytest.mark.asyncio
async def test_question_and_answer_change_revision_on_arrival_not_automatic_filing(tmp_path):
    from thread_filing import ThreadLedgerFiling

    async with live(tmp_path, preview=False) as h:
        async def revision():
            return (await command(h, "show", h.thread))["revision"]

        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        before = await revision()
        card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "timing", "dedup_key": "timing", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Which?", "body": "Pick", "response_mode": "free_text"})
        asked = await revision()
        assert asked != before
        await filing.tick()
        assert await revision() == asked
        h.db.answer_agent_question_for_notification(card["notification_id"], {
            "actor_class": "direct_operator", "actor_verified": True, "text": "Large"})
        answered = await revision()
        assert answered != asked
        await filing.tick()
        assert await revision() == answered
        await h.ledger.request("tag.remove", {"subject": "answer:timing", "tag": "thread:" + h.thread,
                                              "none_reason": "Filed elsewhere"}, OPERATOR)
        assert await revision() != answered


@pytest.mark.parametrize("proof", ["credits", "answer", "old", "other", "commentary", "sidechain",
                                   "blocked", "capped", "no_control", "stopped", "dead", "auth"])
def test_ordinary_limit_rechecks_the_active_lead(tmp_path, monkeypatch, proof):
    from account_pool_control import pool_key, write
    from account_store import AccountStore
    from test_thread_staffing import meter

    async def scenario(world):
        h = world.h
        await meter(h, 100, allowed=False)
        await world.pass_()
        assert len(await world.told()) == 1
        if proof != "no_control":
            control = dict(revision=1, blocked=proof == "blocked", stop_pct=100 if proof == "capped" else None,
                           window="weekly" if proof == "capped" else None)
            def configure(conn):
                with conn:
                    write(AccountStore(conn, {}, initialize=False), pool_key("codex", "pool-primary"), control)
            await world.read(configure)
        answer = proof in ("answer", "old", "other", "commentary", "sidechain")
        await meter(h, 100, allowed=False, age=1, credits=not answer, denied=proof == "auth")
        if answer:
            at = datetime.now(timezone.utc) - timedelta(seconds=5 if proof == "old" else 0)
            event = dict(kind="ASSIST_TEXT", timestamp=tags.timestamp(at), text="Done.",
                         raw=dict(transport="codex-rollout", is_sidechain=proof == "sidechain",
                                  phase="commentary" if proof == "commentary" else "final_answer"))
            await h.store.append_session_event(SENDER if proof == "other" else SEAT_B, event, identity="reply", limit=10)
        if proof == "stopped":
            await world.stop()
        if proof == "dead":
            await world.lose()
        await world.pass_(staffing.REMIND_S + 1)
        if proof in ("credits", "answer"):
            assert len(await world.told()) == 1
            assert json.loads((await world.task())["task_end"])["kind"] == "recovered"
            await meter(h, 100, allowed=False)
            await world.pass_()
            assert len(await world.told()) == 2
        else:
            assert len(await world.told()) == 2

    case(tmp_path, monkeypatch, scenario)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ordinary", "working", "promise", "upgrade"])
async def test_first_review_finishes_discussion_while_work_continues(tmp_path, monkeypatch, case):
    from test_thread_lead_moves import auth
    from test_thread_post_wire import mode

    monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")
    monkeypatch.setattr("thread_promises.ready", lambda *args: True)
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        if case == "working":
            monkeypatch.setattr("thread_remaining.working", lambda *args: True)
        if case == "promise":
            await mode(h, "reply")
            promised = await command(h, "post", h.thread, caller=auth(h.source), key="build", message="I will report.",
                                     owes="Send progress", owes_due="+2h")
        if case == "upgrade":
            assert await look(h, monkeypatch, said + QUIET) == ["done"]
            await reviewed(h, h.desk, review={"kind": "open", "reason": "Tests are running."})
            def old(conn):
                with conn:
                    job = events.job(conn, h.thread)
                    record = json.loads(job["judgment"])
                    previous = {field: record[field] for field in ("input", "at", "reason", "owed")}
                    conn.execute("UPDATE v2_thread_review_jobs SET judgment=?,task_due_at=? WHERE thread_id=?",
                                 (json.dumps(previous), tags.timestamp(said + 3 * QUIET), h.thread))
                    staffing.initialize(conn)
            await h.store.submit(old)
        assert await look(h, monkeypatch, said + QUIET) == ["done"]
        text = (await asked(h, monkeypatch))[h.thread]
        assert "Finish the thread when the conversation is over" in text
        assert "main chat" in text and "who owes" in text
        assert "A promised update or work still running is no reason to keep the thread open." in text
        seen = await command(h, "show", h.thread)
        result = await command(h, "finish", h.thread, caller=h.desk, reason="Decision made", request_id="finish",
                               expected_revision=seen["revision"])
        assert result["state"] == "finished"
        if case == "promise":
            row = await h.store.submit(lambda c: c.execute("""SELECT o.state,o.due_at,p.thread_id FROM v2_assistant_owed o
                LEFT JOIN v2_promise_threads p USING(owed_id) WHERE o.owed_id=?""", (promised["owed_id"],)).fetchone())
            assert row["state"] == "open" and row["due_at"] == promised["next_check_in"]
            assert row["thread_id"] != h.thread


@pytest.mark.asyncio
async def test_filing_notice_does_not_need_chat_history(tmp_path, monkeypatch):
    monkeypatch.setattr(staffing.thread_subscription, "_desk_recipient", bound)
    async with live(tmp_path, preview=False) as h:
        said = tags.instant((await decide(h))["happened_at"])
        await consumed(h, "waiting")
        def unavailable(*args, **kwargs):
            raise ValueError("thread_ledger_source_unavailable")
        with monkeypatch.context() as reader:
            reader.setattr("thread_remaining._activity_rows", unavailable)
            reader.setattr(staffing, "time", lambda: (said + 2 * QUIET).timestamp())
            await h.store.submit(lambda c: next(staffing.Scan(c, h.ledger)._filing(h.thread, None), None))
        causes, notices_sent = await delivered(h, monkeypatch, said + 2 * QUIET)
        assert causes == ["filing"]
        assert len(notices_sent) == 1 and "waiting" in notices_sent[0]["body"]


@pytest.mark.asyncio
async def test_card_check_skips_unrelated_questions(tmp_path, monkeypatch):
    from contextlib import closing, contextmanager
    import sqlite3
    import thread_discussion

    async with live(tmp_path, preview=False) as h:
        await consumed(h, "both")
        await consumed(h, "tagged")
        with closing(sqlite3.connect(h.ledger.questions_path)) as db, db:
            db.execute("UPDATE agent_questions SET origin_thread_id=NULL WHERE question_id='tagged'")
            db.executemany("""INSERT INTO agent_questions(question_id,schema_version,state,envelope,origin_thread_id)
                VALUES (?,1,?,'{}','unrelated')""",
                ((str(i), ("open", "answered", "consumed")[i % 3]) for i in range(10000)))
            db.executemany("""INSERT INTO agent_questions(question_id,schema_version,state,envelope,origin_thread_id)
                VALUES (?,1,?,'{}',?)""", [(state, state, h.thread) for state in ("open", "answered", "consumed")])
        reads = []
        original = tags.open_questions

        @contextmanager
        def measured(path):
            with original(path) as reader:
                reader.set_progress_handler(lambda: reads.append(1), 100)
                yield reader

        monkeypatch.setattr(tags, "open_questions", measured)
        ids = await h.store.submit(lambda c: sorted(
            card["question_id"] for card in thread_discussion.cards(c, h.ledger, h.thread)))
        assert ids == ["answered", "both", "consumed", "open", "tagged"]
        assert len(reads) < 100  # Even a single full pass over unrelated cards would exceed this.


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_filed_answer_on_either_side_of_a_merge(tmp_path, monkeypatch, reverse):
    from test_thread_review import merge
    import thread_discussion

    async with live(tmp_path, preview=False) as h:
        origin = h.thread
        other = (await command(h, "open", caller=h.desk, title="Other"))["thread_id"]
        await consumed(h, "choice")
        await h.ledger.request("tag.add", {"subject": "answer:choice", "tag": "thread:" + origin}, OPERATOR)
        for thread in (origin, other):
            await reviewed(h, h.desk, identity=thread)
        source, survivor = (other, origin) if reverse else (origin, other)
        await merge(h, OPERATOR, source, survivor)
        now = datetime.now(timezone.utc) + 2 * QUIET
        def check(conn):
            actor = bound(conn, h.ledger.composite)[0]
            assert thread_discussion.unfiled(conn, h.ledger, survivor, actor, now) == []
            _, key = thread_discussion.clock(conn, h.ledger, survivor, actor)
            assert key[:3] == ["answer", "", "choice"]
        await h.store.submit(check)


async def quiet_checks(h, tmp_path, thread, desk):
    from _shared.notifications_store import NotificationStore
    from test_thread_rolling import enable

    h.thread, h.desk = thread, desk
    h.ledger.questions_path = str(tmp_path / "questions.db")
    NotificationStore(h.ledger.questions_path).close()
    await switch(h, tags.CLOSE_CHECK, "on")
    await enable(h, await command(h, "due", caller=desk, preview=True))


@pytest.mark.parametrize("case", ["early", "quiet", "new_input"])
def test_quiet_chat_stale_waiting_goes_to_the_desk(tmp_path, monkeypatch, case):
    from test_thread_status import update
    from test_thread_credit import ask, journey
    import thread_duties

    async def body(c):
        h = c.h
        await quiet_checks(h, tmp_path, c.tid, c.desk)
        sent = await c.client.rpc("send", to_stream_id=c.sid, request_id="stop", optimistic_id="stop",
                                  text="Stop here. A new agent will take over.")
        assert sent["submission_confirmed"]
        await c.filing.tick()
        assert await c.states() == {"stop": "waiting"}
        if case != "quiet":
            source = dict(subject_kind="direct_message", subject_stream=c.sid, subject_id="stop")
            await update(h, "stop", [dict(kind="objective", text="Stop here", source=source),
                                     dict(kind="progress", source=source, outcome="Stopped and handed over.", done=True)],
                         caller=dict(token_verified=True, stream_id=c.sid, session_generation=c.chat["generation"]))
        now = datetime.now(timezone.utc)
        await look(h, monkeypatch, now + QUIET / 2)
        assert c.tid not in await asked(h, monkeypatch)
        causes, sent = await delivered(h, monkeypatch, now + QUIET)
        assert causes == ["done"] and len(sent) == 1
        text = sent[0]["body"]
        if case != "quiet":
            assert "Stopped and handed over." in text
        assert "marked waiting" in text and "You owe" not in text
        seen = await command(h, "show", c.tid)
        assert seen["state"] == "open"
        args = dict(caller=c.desk, reason="Stopped and handed over", request_id="finish", expected_revision=seen["revision"])
        if case == "new_input":
            await ask(c, "more")
            with pytest.raises(ValueError, match="thread_revision_conflict"):
                await command(h, "finish", c.tid, **args)
            assert c.tid not in await asked(h, monkeypatch)
            return
        result = await command(h, "finish", c.tid, **args)
        assert result["state"] == "finished"
        assert await h.store.submit(lambda conn: thread_duties.taken(
            conn, c.ledger.composite_stream, c.tid, "direct_message", "stop", c.sid))
    journey(tmp_path, monkeypatch, body)


def test_quiet_handoff_shows_successor_and_requested_return(tmp_path, monkeypatch):
    from test_thread_replace import ask, deliver, journey, native_event, reach, seat, successor, talk, work
    from test_thread_status import update

    async def body(h, client, pane, filing, tid, lead):
        await quiet_checks(h, tmp_path, tid, seat(h, SEAT_A))
        await talk(h, client, filing, lead, "Prepare the check", "Old agent finished.")
        source = dict(subject_kind="direct_message", subject_stream=lead["stream_id"], subject_id="talk")
        await update(h, "goal", [dict(kind="objective", text="Check result", source=source)],
                     caller=seat(h, lead["stream_id"]))
        await ask(client, tid, lead, prompt="Walk me through the test.")
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        change = await reach(h, tid, "complete")
        key = change["prompt_request_id"]
        await deliver(h)
        assert (await work(h, tid, fresh, {"request_id": key}))["input"] == "Walk me through the test."
        saved = await client.rpc("thread_ledger.thread.append.status.v2", thread_id=tid, original_request_id=key,
                                 request_id="verify")
        assert (await work(h, tid, fresh, dict(saved, request_id=key), "answer"))["state"] in ("answered", "final")
        await deliver(h)
        prompt = dict(subject_kind="operator_message", subject_stream="thread:" + tid, subject_id=key)
        await update(h, "progress", [dict(kind="mark", source=prompt, classification="query"),
                                     dict(kind="progress", result="Walkthrough ready",
                                          next="Run the first check", owner="Operator then agent")],
                     caller=seat(h, fresh["stream_id"]))
        await native_event(h, fresh["stream_id"], "Bring the result back here.", "assistant", "fresh")
        assert tid not in await asked(h, monkeypatch)
        causes, sent = await delivered(h, monkeypatch, datetime.now(timezone.utc) + QUIET)
        assert causes == ["done"] and len(sent) == 1
        text = sent[0]["body"]
        assert "Run the first check" in text and "Operator then agent" in text
        assert "Bring the result back here." in text and "Old agent finished." not in text
        assert "handoff" in text and "follow-up" in text
        with monkeypatch.context() as hidden:
            hidden.setattr("thread_chat.visible_seat", lambda *args: False)
            assert "Bring the result back here." not in (await asked(h, hidden)).get(tid, "")
        await reviewed(h, h.desk, review={"kind": "open", "reason": "Operator will return with the test result."})
        assert tid not in await asked(h, monkeypatch)
    journey(tmp_path, monkeypatch, body)
