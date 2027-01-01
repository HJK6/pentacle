"""A thread that the main chat opened keeps its words, for its page and for its next agent."""
import pytest

import home_discussion as discussion
import thread_replace as replace
import thread_turns
from start_threads import StartThreads
from test_home_auto_planner import prepare
from test_home_idea_chat import SEAT_A, WORDS, home, planner
from test_thread_direct import native_event
from test_thread_plus_manual import die, seat, show
from test_thread_record import rpc
from test_thread_registry import desk_reopen
from test_thread_replace import AnsweringPane, another, ask, reach, reads, successor, talk
from test_thread_spawn import HOST, choice, operator
from test_thread_turns import says

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
ANSWER = "Blue goes first. " + "The label then follows the legend, one colour after the other. " * 5
SAID = [WORDS, ANSWER, "Which green?", "Moss. " + ANSWER, "Thank you.", "You are welcome."]
SPOKEN = ("direct_message", "direct_reply")
WHOLE = sorted((True, text) for text in SAID)


def journey(tmp_path, monkeypatch, body):
    async def check(h, desk, dispatch, classify, publish):
        # The replacement needs a provider that answers its handoff.
        monkeypatch.setattr("test_thread_spawn._TokenTmux", AnsweringPane)
        pane = planner(h, tmp_path, monkeypatch)
        pane.h, ctl = h, h.server.spawnctl
        ctl.start_threads, ctl.thread_gate = StartThreads(h.ledger), replace.Gate(h.ledger)

        async def confirmed(name, brief, *args, **kwargs):
            return pane.prompt == (name, brief)

        ctl._confirm_brief_delivery = confirmed
        monkeypatch.setattr(h.sessions, "tmux", pane)
        _, opening = await prepare(h, monkeypatch)
        opened = await opening()
        tid, lead = opened["thread_id"], opened["chat"]
        h.gen[lead["stream_id"]] = lead["generation"]
        try:
            async with operator(h, h.reader) as client:
                await native_event(h, lead["stream_id"], SAID[1], "assistant", "first-answer")
                for key, at in (("second", 2), ("third", 4)):
                    await talk(h, client, h.filing, lead, SAID[at], SAID[at + 1], key)
                await body(h, client, pane, tid, lead)
        finally:
            for task in list(h.ledger.__dict__.get("_replacements", {}).values()):
                task.cancel()

    home(tmp_path, monkeypatch, check, enabled=False,
         planner_route="/".join(("claude", choice()["model"], choice()["effort"])))


async def reopened(h, pane, tid, lead):
    """The desk finishes the thread, opens it again and orders the next agent."""
    desk = seat(h, SEAT_A)
    revision = (await rpc(h, "thread.show", desk, thread_id=tid))["revision"]
    await rpc(h, "thread.finish", desk, request_id="finish", thread_id=tid, expected_revision=revision, reason="Done")
    await desk_reopen(h, tid, "again")
    if (await h.store.fetch_session(*lead["stream_id"].split(":")))["status"] == "open":
        await die(h, pane, lead)
    await rpc(h, replace.REPLACE, desk, request_id="next", thread_id=tid, target={})


def spoken(page):
    """Each message and answer once. In a test they share a second, so their order says nothing."""
    return sorted((bool(row.get("full_text")), row.get("text") or row["opening_words"]) for row in page["entries"]
                  if row["subject_kind"] in SPOKEN)


def lead_lines(page):
    """The lead changes as Web and phone word them."""
    rows = [row for row in reversed(page["entries"]) if row["detail"] == "lead_set"]
    return [row["opening_words"].split(" @ ")[0] for row in rows[1:]]


@pytest.mark.parametrize("way", ["replaced", "reopened"])
def test_a_new_agent_leaves_every_earlier_answer_whole(tmp_path, monkeypatch, way):
    async def body(h, client, pane, tid, lead):
        if way == "reopened":
            await reopened(h, pane, tid, lead)
        else:
            asked = await ask(client, tid, lead, target=another())
            assert "error_code" not in asked, asked
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        handed = " ".join(pane.handoff.split())
        assert [text for text in SAID if " ".join(text.split()) not in handed] == []
        await pane.reply()
        await reach(h, tid, "complete")
        assert (await show(client, tid))["lead"] == fresh
        page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
        assert spoken(page) == WHOLE
        assert lead_lines(page) == [fresh["stream_id"]]
        assert spoken(await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True)) == WHOLE

    journey(tmp_path, monkeypatch, body)


def before_the_update(monkeypatch):
    """The service as it was: the mark of the hidden start stays."""
    monkeypatch.setattr(thread_turns, "release_staging", lambda *args, **kwargs: None)


@pytest.mark.parametrize("later", ["shown", "hidden", "hidden-before"])
def test_a_thread_whose_agent_was_replaced_before_the_update(tmp_path, monkeypatch, later):
    """Its old answers come back once. An agent that was hidden again stays private."""
    release = thread_turns.release_staging
    before_the_update(monkeypatch)

    async def body(h, client, pane, tid, lead):
        async def visibility(value):
            await h.store.update_session(*lead["stream_id"].split(":"), visibility=value)

        async def read():
            return spoken(await client.rpc("thread_ledger.timeline", thread=tid, full=True))

        assert "error_code" not in await ask(client, tid, lead, target=another())
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        await reach(h, tid, "complete")
        await h.filing.tick()
        assert ANSWER not in str(await read())

        if later == "hidden-before":
            await visibility("hidden")
        monkeypatch.setattr(thread_turns, "release_staging", release)
        await h.filing.tick()
        if later == "hidden":
            assert await read() == WHOLE
            await visibility("hidden")
        if later != "shown":
            await visibility("default")
        await h.filing.tick()
        if later == "shown":
            assert await read() == WHOLE
            assert spoken(await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True)) == WHOLE
        else:
            assert not any(full for full, _ in await read())

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("updated", [False, True])
def test_a_worker_that_was_always_hidden_stays_private(tmp_path, monkeypatch, updated):
    """It led the thread for a while and got words of the operator. No view of the thread has any of its text."""
    release = thread_turns.release_staging
    if updated:
        before_the_update(monkeypatch)

    async def body(h, client, pane, tid, lead):
        desk, helper = seat(h, SEAT_A), HOST + ":helper"
        await h.sessions.open(HOST, "helper", provider="claude", pane_status="pane_alive", role="planner", visibility="hidden")
        await h.sessions.refresh()
        h.gen[helper] = (await h.store.fetch_session(HOST, "helper"))["session_generation"]
        await rpc(h, "thread.lead.set", desk, thread_id=tid, stream=helper)
        await talk(h, client, h.filing, dict(stream_id=helper), "Can the helper hear me?", "Private helper words.", "aside")
        await native_event(h, helper, "Private helper notes.", "assistant", "notes")
        await h.filing.tick()
        await rpc(h, "thread.lead.set", desk, thread_id=tid, stream=lead["stream_id"])
        assert "error_code" not in await ask(client, tid, lead, target=another())
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        await reach(h, tid, "complete")
        monkeypatch.setattr(thread_turns, "release_staging", release)
        for _ in range(2):
            await h.filing.tick()
        page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
        assert [turn for turn in spoken(page) if turn[0]] == WHOLE
        views = [page, pane.handoff, await client.rpc("thread_ledger.timeline", thread=tid), await show(client, tid),
                 await client.rpc("thread_ledger.thread.status", thread_id=tid), await reads(h, tid, fresh)]
        assert ANSWER[:40] in str(views[-1])
        assert [index for index, view in enumerate(views) if "Private helper" in str(view)] == []
        marks = await h.store.submit(lambda conn: [row[0] for row in conn.execute(
            "SELECT mark FROM v2_run_marks WHERE stream_id=? ORDER BY mark", (helper,))])
        assert marks == ["hidden", "role:planner"]

    journey(tmp_path, monkeypatch, body)


EARLY = "I look at the map first. " + ANSWER


@pytest.mark.parametrize("final,updated", [(False, False), (True, False), (False, True)])
def test_words_before_the_thread_was_recorded_stay(tmp_path, monkeypatch, final, updated):
    """The first agent gets its message before the thread exists, so it can speak before that too."""
    open_planner, start = planner, thread_turns._start

    def speaks_early(h, *args):
        pane, expose = open_planner(h, *args), h.server.sessions.expose_chat

        async def exposed(stream, commit):
            await says(h, stream, EARLY, "early", final=final)
            return await expose(stream, commit)

        monkeypatch.setattr(h.server.sessions, "expose_chat", exposed)
        return pane

    monkeypatch.setitem(globals(), "planner", speaks_early)
    if updated:
        # The service as it was: the time of the thread's record.
        monkeypatch.setattr(thread_turns, "_start", lambda conn, sequence: conn.execute(
            "SELECT created_at FROM v2_thread_events WHERE sequence=?", (sequence,)).fetchone()[0])

    def restart(conn, *, update=False):
        """Only the first start after the update reads the old periods again."""
        with conn:
            if update:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=?", (thread_turns.FROM_BIRTH,))
            thread_turns.initialize(conn)
        return [row[0] for row in conn.execute("SELECT cursor FROM v2_thread_turn_periods ORDER BY assignment_sequence")]

    async def body(h, client, pane, tid, lead):
        async def read():
            return [text for full, text in spoken(await client.rpc("thread_ledger.timeline", thread=tid, full=True)) if full]

        assert "error_code" not in await ask(client, tid, lead, target=another())
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        assert (" ".join(EARLY.split()) in " ".join(pane.handoff.split())) is not updated
        await pane.reply()
        await reach(h, tid, "complete")
        await h.filing.tick()
        if updated:
            monkeypatch.setattr(thread_turns, "_start", start)
            await h.filing.tick()
            assert EARLY not in await read()
            cursors = await h.store.submit(lambda conn: restart(conn, update=True))
            assert cursors[0] == 0 and all(cursors[1:])
            await h.filing.tick()
        for _ in range(2):
            assert (await read()).count(EARLY) == 1
            assert all(await h.store.submit(restart))
            await h.filing.tick()
        page = await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True)
        assert (True, EARLY) in spoken(page)

    journey(tmp_path, monkeypatch, body)


def test_the_start_of_a_run_is_found_without_reading_every_thread(tmp_path, monkeypatch):
    async def body(h, client, pane, tid, lead):
        def look(conn):
            asked, sequence = [], conn.execute("SELECT assignment_sequence FROM v2_home_discussions").fetchone()[0]
            conn.set_trace_callback(asked.append)
            start = thread_turns._start(conn, sequence)
            conn.set_trace_callback(None)
            return start, [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + asked[0])]

        start, plan = await h.store.submit(look)
        assert start == (await h.store.fetch_session(*lead["stream_id"].split(":")))["created_at"]
        assert not [step for step in plan if step.startswith("SCAN")], plan

    journey(tmp_path, monkeypatch, body)


LATER = "The export is ready now. " + ANSWER
WAKE = "<task-notification>\n<status>completed</status>\n</task-notification>"
NOTICE = "[pentacle-notice:home-question:one]\nThe result of this earlier request is due."


async def brings(h, lead):
    """The lead's own helper has ended. It says so without a new question, and its helper's words stay private."""
    await native_event(h, lead["stream_id"], WAKE, "user", "own-wake")
    await says(h, lead["stream_id"], "Private side words.", "side", isSidechain=True)
    await native_event(h, lead["stream_id"], LATER, "assistant", "later")
    for _ in range(2):
        await h.filing.tick()


@pytest.mark.parametrize("way", ["replaced", "reopened", "finished", "before-the-update"])
def test_words_that_the_lead_brings_by_itself_stay(tmp_path, monkeypatch, way):
    periods, whole = thread_turns._periods, sorted([*WHOLE, (True, LATER)])
    if way == "before-the-update":
        monkeypatch.setattr(thread_turns, "_periods", lambda conn, parent: [])

    async def body(h, client, pane, tid, lead):
        async def read():
            return await client.rpc("thread_ledger.timeline", thread=tid, full=True)

        await brings(h, lead)
        # The live Chat shows its own transcript. The thread adds no second copy.
        assert LATER not in str(await read())
        if way == "finished":
            desk = seat(h, SEAT_A)
            revision = (await rpc(h, "thread.show", desk, thread_id=tid))["revision"]
            await rpc(h, "thread.finish", desk, request_id="finish", thread_id=tid, expected_revision=revision, reason="Done")
        else:
            if way == "reopened":
                await reopened(h, pane, tid, lead)
            else:
                assert "error_code" not in await ask(client, tid, lead, target=another())
            await reach(h, tid, "confirming")
            fresh = await successor(h, tid)
            assert (" ".join(LATER.split()) in " ".join(pane.handoff.split())) is (way != "before-the-update")
            await pane.reply()
            await reach(h, tid, "complete")
        monkeypatch.setattr(thread_turns, "_periods", periods)
        for _ in range(2):
            await h.filing.tick()
            page = await read()
            assert spoken(page) == whole
            assert "Private side" not in str(page)
        if way != "finished":
            assert "Private side" not in pane.handoff
            assert spoken(await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True)) == whole

    journey(tmp_path, monkeypatch, body)


LAST_LINES = pytest.mark.parametrize("starts,text,shown", [
    ([NOTICE], "Nothing new.", False), ([NOTICE], "**Next update in 60 minutes.**", False),
    ([NOTICE], "That was the complete result.", False), ([WAKE], "Nothing new.", False),
    ([NOTICE], "Nothing new. The helper still reads.", True), (["Anything new?"], "Nothing new.", True),
    (["Anything new?", WAKE], "Nothing new.", True), ([NOTICE, "Anything new?"], "Nothing new.", True),
    (["[from fixture:desk] [tell:one]\nAnything new?"], "Nothing new.", True)])


@LAST_LINES
def test_a_private_last_line_stays_hidden_after_a_new_agent(tmp_path, monkeypatch, starts, text, shown):
    """The same sentence stays when a person or another agent asked."""
    async def body(h, client, pane, tid, lead):
        for index, start in enumerate(starts):
            await native_event(h, lead["stream_id"], start, "user", f"start-{index}")
        await native_event(h, lead["stream_id"], text, "assistant", "last-line")
        for _ in range(2):
            await h.filing.tick()
        assert "error_code" not in await ask(client, tid, lead, target=another())
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        await reach(h, tid, "complete")
        await h.filing.tick()
        for page in (await client.rpc("thread_ledger.timeline", thread=tid, full=True),
                     await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True)):
            assert [turn for turn in spoken(page) if turn not in WHOLE] == ([(True, text)] if shown else [])
        assert (text in pane.handoff) is shown

    journey(tmp_path, monkeypatch, body)


@LAST_LINES
def test_a_page_that_begins_with_the_last_line_is_told_what_the_whole_chat_hides(tmp_path, monkeypatch, starts, text, shown):
    async def body(h, client, pane, tid, lead):
        for index, start in enumerate(starts):
            await native_event(h, lead["stream_id"], start, "user", f"start-{index}")
        await native_event(h, lead["stream_id"], text, "assistant", "last-line")
        for limit in (1, 50):
            rows = (await client.rpc("request_stream_events", stream_id=lead["stream_id"], limit=limit))["events"]
            assert rows[-1]["text"] == text and ("private_last_line" not in rows[-1]["raw"]) is shown
            assert not [row for row in rows[:-1] if "private_last_line" in row["raw"]]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("marker,text", [
    ("thread_status_reminder:123", "Nothing new."),
    ("plus-lane-one", "Next update in 10 minutes."),
    ("plus-title-one", "That was the complete result."),
    ("home-question:one", "Nothing new."),
])
def test_user_pastes_notice(tmp_path, monkeypatch, marker, text):
    async def body(h, client, pane, tid, lead):
        question = f"[pentacle-notice:{marker}]\nIs there any news on this?"
        await talk(h, client, h.filing, lead, question, text, "pasted")
        rows = (await client.rpc("request_stream_events", stream_id=lead["stream_id"], limit=1))["events"]
        assert rows[-1]["text"] == text and "private_last_line" not in rows[-1]["raw"]
        assert "error_code" not in await ask(client, tid, lead, target=another())
        await reach(h, tid, "confirming")
        await pane.reply()
        await reach(h, tid, "complete")
        await h.filing.tick()
        assert (True, text) in spoken(await client.rpc("thread_ledger.timeline", thread=tid, full=True))

    journey(tmp_path, monkeypatch, body)
