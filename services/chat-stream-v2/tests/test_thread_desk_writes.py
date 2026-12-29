"""Who saves and answers for a thread nobody leads, and the lead's word that the discussion is over."""

import json

import pytest

import agent_stop
from sessions import VerbError
import thread_staffing
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_answer import ANSWER, READ, answer, bind, reference, save, seat, status
from test_thread_direct import prepare
from test_thread_lead_moves import auth
from test_thread_leads import close
from test_thread_post_wire import daemon
from test_thread_record import OPERATOR, enable, opened, rpc
from test_thread_registry import command
from test_thread_status import input_source, public_thread, read, update

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
REPLIES = "thread.pending-replies"
UNAUTHORIZED = "thread_ledger_unauthorized"


def stop(monkeypatch, stream):
    native = agent_stop.current
    monkeypatch.setattr(agent_stop, "current", lambda conn, target: {"stream_id": target} if target == stream
                        else native(conn, target))


async def tasks(h):
    return await h.store.read_feature(lambda conn: [(row["task_id"], [c["cause"] for c in json.loads(row["task_reasons"])])
                                                    for row in conn.execute("""SELECT * FROM v2_thread_review_jobs
        WHERE thread_id=? AND task_id IS NOT NULL AND task_end IS NULL""", (h.thread,))])


# -- the lead says that the discussion is over ----------------------------------------


@pytest.mark.asyncio
async def test_a_sourced_outcome_with_done_asks_the_desk_once(tmp_path):
    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal")
        outcome = {"kind": "progress", "outcome": "All decided", "source": source}
        plain = await update(h, "plain", [{"kind": "objective", "text": "Goal", "source": source}, outcome])
        before = await tasks(h)
        assert not [task for task in before if thread_staffing.DONE in task[1]]
        done = await update(h, "done", [dict(outcome, done=True)])
        assert done.keys() == plain.keys()
        [(task, causes)] = await tasks(h)
        assert thread_staffing.DONE in causes
        assert await update(h, "done", [dict(outcome, done=True)]) == done
        await update(h, "again", [dict(outcome, outcome="Still all decided", done=True)])
        assert [found for found, _ in await tasks(h)] == [task]
        # The apps and an older service read the same record as before.
        assert "done" not in (await read(h))["current"]["progress"]


@pytest.mark.asyncio
async def test_done_needs_an_outcome_a_source_and_the_value_true(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "goal", [{"kind": "objective", "text": "Goal", "source": source}])
        outcome = {"kind": "progress", "outcome": "All decided", "source": source, "done": True}
        facts = {"kind": "progress", "result": "A", "next": "B", "owner": "C", "source": source, "done": True}
        for wrong in (dict(outcome, done=False), dict(outcome, done=1), dict(outcome, done=None), facts,
                      {name: value for name, value in outcome.items() if name != "source"}):
            with pytest.raises(ValueError, match="thread_status_invalid"):
                await update(h, "wrong", [wrong])
        await command(h, "lead.clear", h.thread, caller=desk)
        # Without a lead the desk saves for itself. It has no need to ask itself for a task.
        with pytest.raises(ValueError, match=UNAUTHORIZED):
            await update(h, "desk", [outcome], caller=desk)
        assert not [task for task in await tasks(h) if thread_staffing.DONE in task[1]]


# -- the desk saves when nobody is left -----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["closed", "cleared", "stopped"])
async def test_the_desk_saves_when_no_lead_is_left(tmp_path, monkeypatch, gone):
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        facts = [{"kind": "objective", "text": "Goal", "source": source}]
        with pytest.raises(ValueError, match=UNAUTHORIZED):
            await update(h, "early", facts, caller=desk)
        if gone == "cleared":
            await command(h, "lead.clear", h.thread, caller=desk)
        elif gone == "stopped":
            stop(monkeypatch, h.source[0])
        else:
            await h.server.sessions.close(*h.source[0].split(":"), operator_confirm=True)
        for caller in (auth(h.source), OPERATOR):
            with pytest.raises(ValueError, match=UNAUTHORIZED):
                await update(h, "wrong", facts, caller=caller)
        saved = await update(h, "desk", facts, caller=desk)
        assert saved["changed"] == 1 and await update(h, "desk", facts, caller=desk) == saved
        assert (await read(h))["current"]["objective"]["text"] == "Goal"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["closing", "moving", "replacing", "new_lead", "former_desk"])
async def test_the_desk_never_saves_over_a_lead_that_may_still_write(tmp_path, monkeypatch, case):
    import sessions
    from test_thread_lead_moves import seat as another
    from test_thread_review import rotate

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        if case == "closing":
            monkeypatch.setattr(sessions, "closing_seats", {h.source[0]: 1})
        elif case == "moving":
            monkeypatch.setattr("thread_leads.authority_state", lambda conn, stream, generation: "prepared"
                                if stream == h.source[0] else None)
        else:
            await h.server.sessions.close(*h.source[0].split(":"), operator_confirm=True)
        if case == "replacing":
            def start(conn):
                with conn:
                    conn.execute("""INSERT INTO v2_thread_replacements(operation_id,thread_id,actor,request_id,payload_hash,
                        spawn_key,source_stream,source_generation,target_json,state,started_at,deadline,input_cursor)
                        VALUES ('op',?,'operator:fixture','r','h','k',?,?,'{}','moving','2027-01-01','2027-01-02',0)""",
                        (h.thread, *h.source))
            await h.store.submit(start)
        elif case == "new_lead":
            await command(h, "lead.set", h.thread, caller=desk, stream=(await another(h, "next"))[0])
        elif case == "former_desk":
            await rotate(h)
        with pytest.raises(ValueError, match=UNAUTHORIZED):
            await update(h, "desk", [{"kind": "objective", "text": "Goal", "source": source}], caller=desk)
        assert not (await read(h))["events"]


# -- the desk answers a saved request --------------------------------------------------


async def waiting(h):
    await prepare(h)
    h.thread = await opened(h)
    await enable(h)
    return await save(h, h.thread), await bind(h, h.thread)


async def replies(h, caller):
    return await rpc(h, REPLIES, caller, thread_id=h.thread)


@pytest.mark.parametrize("gone", ["closed", "cleared", "stopped", "never"])
def test_the_desk_reads_and_answers_a_saved_request_while_nobody_leads(tmp_path, monkeypatch, gone):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        desk = seat(h, SEAT_A)
        if gone == "never":
            await prepare(h)
            h.thread = await opened(h)
            await enable(h)
            saved = await save(h, h.thread)
        else:
            saved, sequence = await waiting(h)
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await replies(h, desk)
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await rpc(h, ANSWER, desk, request_id="early", **answer(saved, sequence))
        if gone == "closed":
            await close(h, seat(h))
        elif gone == "cleared":
            await rpc(h, "thread.lead.clear", desk, thread_id=h.thread)
        elif gone == "stopped":
            stop(monkeypatch, SEAT_B)
        for other in (SEAT_B, SENDER):
            with pytest.raises(VerbError):
                await replies(h, seat(h, other))
        [group] = (await replies(h, desk))["reply_sets"]
        assert group["members"] == [saved["request_id"]]
        seen = await rpc(h, READ, desk, request_id="read", **reference(saved, group["assignment_sequence"]))
        assert seen["input"] == "Question"
        fields = dict(answer(saved, group["assignment_sequence"]), reply_set=group["digest"])
        given = await rpc(h, ANSWER, desk, request_id="desk", **fields)
        assert given["state"] == "answered"
        assert (await rpc(h, ANSWER, desk, request_id="again", **fields))["duplicate"]
        assert (await status(h, saved))["state"] == "answered"
        assert (await replies(h, desk))["reply_sets"] == []

    _run(tmp_path, journey, front_desk=True)


def test_a_new_lead_takes_the_open_request_and_the_desk_steps_back(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        saved, _ = await waiting(h)
        desk = seat(h, SEAT_A)
        await close(h, seat(h))
        [group] = (await replies(h, desk))["reply_sets"]
        sequence = await bind(h, h.thread, SENDER)
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, ANSWER, desk, request_id="late", **answer(saved, group["assignment_sequence"]))
        given = await rpc(h, ANSWER, seat(h, SENDER), request_id="lead", **answer(saved, sequence))
        assert given["state"] == "answered"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("then", ["finished", "reopened"])
def test_after_a_finish_the_desk_answers_what_passed_to_it(tmp_path, monkeypatch, then):
    from test_thread_archive import archive, desk as operator_page, show
    from test_thread_evolution import decide

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        saved, _ = await waiting(h)
        desk = seat(h, SEAT_A)
        async with operator_page(h, tmp_path, monkeypatch) as page:
            await archive(page.web, await show(page.web, h.thread))
        later = sequence = None
        if then == "reopened":
            await decide(h, "reopen", h.thread, "again")
            sequence = await bind(h, h.thread, SENDER)
            later = await save(h, h.thread, "later", "New question")
            # What passed to the desk stays there. The new lead has the rest.
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await rpc(h, ANSWER, seat(h, SENDER), request_id="lead", **answer(saved, sequence))
            [own] = (await replies(h, seat(h, SENDER)))["reply_sets"]
            assert own["members"] == ["later"]
        [group] = (await replies(h, desk))["reply_sets"]
        assert group["members"] == [saved["request_id"]]
        if later:
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await rpc(h, ANSWER, desk, request_id="not-mine", **answer(later, group["assignment_sequence"]))
        given = await rpc(h, ANSWER, desk, request_id="desk", **answer(saved, group["assignment_sequence"]))
        assert given["state"] == "answered"
        assert (await status(h, saved))["state"] == "answered"
        assert (await rpc(h, "thread.show", thread_id=h.thread))["state"] == ("open" if later else "finished")

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [True, False], ids=["checked", pytest.HIDDEN_PARAM])
async def test_after_a_finish_the_desk_saves_while_something_is_on_its_list(tmp_path, checked):
    import thread_duties
    from thread_items import items

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        facts = [{"kind": "objective", "text": "Goal", "source": source}]
        if not checked:
            await h.store.put("thread.close.check", "off")
        await command(h, "finish", h.thread, caller=desk)
        # A checked finish already gave the unsaved message to the desk.
        if checked:
            filing = (await items(h))["file"]
            assert filing["source_id"] == h.thread + ":file:" + h.thread
            assert json.loads(filing["source_ids"]) == ["goal"]
        else:
            with pytest.raises(ValueError, match=UNAUTHORIZED):
                await update(h, "nothing-left", facts, caller=desk)

        def take(conn):
            with conn:
                thread_duties.take(conn, h.ledger.composite_stream, h.thread, thread_duties.Left(
                    "file:" + h.thread, "Save one message", "thread_close_unsettled", ids=("goal",)),
                    h.composite.owed.binding(conn))

        if not checked:
            await h.store.submit(take)
        with pytest.raises(ValueError, match=UNAUTHORIZED):
            await update(h, "lead", facts)
        assert (await update(h, "desk", facts, caller=desk))["changed"] == 1
        assert (await command(h, "show", h.thread))["state"] == "finished"


# -- who is woken, and what an approved preview leaves behind --------------------------


def test_a_new_agent_is_not_woken_for_a_request_the_desk_has(tmp_path, monkeypatch):
    from test_thread_evolution import decide
    from test_thread_task import case
    from test_thread_work_notice import bind as lead, notices

    async def scenario(world):
        h = world.h
        await save(h, h.thread, "old", "Old question")
        await world.lose()
        await world.pass_()
        await rpc(h, "thread.finish", world.auth(SEAT_A), thread_id=h.thread, reason="Done")
        await decide(h, "reopen", h.thread, "again")
        await lead(h, SENDER)
        await world.pass_()
        assert not h.inputs_at(SENDER)
        # What comes from now on is the new agent's, and only that.
        await save(h, h.thread, "new", "New question")
        await world.pass_()
        told = [n["body"] for n in await notices(h) if n["recipient_stream_id"] == SENDER]
        assert len(told) == 1 and f"thread read {h.thread} new " in told[0]
        [group] = (await replies(h, world.auth(SENDER)))["reply_sets"]
        assert group["members"] == ["new"]

    case(tmp_path, monkeypatch, scenario)


@pytest.mark.asyncio
async def test_an_approved_preview_that_had_to_wait_keeps_its_answer(tmp_path, monkeypatch):
    import thread_registry
    from test_thread_rolling import live, send, suggest, tap
    from test_thread_task import waits

    async with live(tmp_path) as h:
        card = await suggest(h)
        reasons = waits(monkeypatch)
        for _ in range(2):
            with pytest.raises(ValueError, match="thread_report_pending"):
                await send(h, tap(card))
        reasons.clear()
        intent = await h.store.read_feature(lambda conn: json.loads(thread_staffing.open_task(conn, h.thread)["finish_intent"]))
        assert (await thread_registry.lifecycle.repeat(h.ledger, intent))["state"] == "finished"
        for _ in range(2):
            assert (await send(h, tap(card)))["outcome"] == "closed"
        with pytest.raises(ValueError, match="thread_review_request_conflict"):
            await send(h, tap(card, "not_now"))
