"""Saving, reading, pushing and once reminding for the summary of a long operator message."""
import asyncio
import json
import re
from types import SimpleNamespace

import pytest

import message_summaries as summaries
from sessions import VerbError
from test_assistant_owed import ASSISTANT, ROOT, auth
from test_thread_brief import OPERATOR
from test_thread_leads import NEXT, close, seat
from test_thread_publish_tags import prepare_ledger, run
from test_thread_registry import command, configure, opened, tag, timeline
from test_thread_replies import classify, notices, prepare, setting, tick

LONG = " ".join(["driver"] * 250)
CUE = "[summary-request-v1 "


async def switch(h, value="on"):
    h.pushed = []

    async def broadcast(frame):
        h.pushed.append(frame)
    h.ledger.server = SimpleNamespace(broadcast=broadcast, sessions=None)
    await setting(h, "message.summary.enabled", value)


async def send(h, key, words=LONG):
    """One operator message to the assistant, landed at the desk."""
    await h.composite.accept_input({"message": words, "msg_id": key, "request_id": key},
                                   operator_principal="operator:fixture")
    async with asyncio.timeout(3):
        while True:
            row = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity=key)
            if row and row["routing_state"] == "resolved" and row["delivery_state"] == "landed":
                return row
            await asyncio.sleep(0.01)


async def save(h, key="a", text="Move the visit", caller=None, **extra):
    return await h.ledger.request(summaries.SAVE, {"reference": f"{key}@{ASSISTANT}", "text": text, **extra}, caller or auth(h))


async def show(h, key="a", caller=None):
    return await h.ledger.request(summaries.SHOW, {"reference": f"{key}@{ASSISTANT}"}, caller or auth(h))


def reference_in(text):
    """The reference in the command that a delivered text gives its agent."""
    return re.search(r"^agent-orch summary (\S+) ", text, re.M)[1]


async def end_turn(h, stream=ROOT, generation=None):
    await summaries.turn_ended(h.ledger, stream, generation or h.generation)


async def reminders(h):
    return await notices(h, summaries.REMINDER)


async def long_thread(h, words=LONG):
    """A long message whose reply belongs to the thread lead."""
    await switch(h)
    await prepare(h, commit=False)
    h.route_a = await send(h, "long", words)
    h.dispatch = h.route_a["dispatch_id"]
    h.request = dict(dispatch_id=h.dispatch, request_id="classify:" + h.dispatch, _auth_context=auth(h),
                     inputs={"a": {"tags": ["issue"]}, "long": {"tags": ["thread:" + h.thread]}})
    return h.route_a


# -- saving ----------------------------------------------------------------


def test_any_number_of_points_is_saved_while_shorter_than_the_message(tmp_path):
    async def body(h):
        await switch(h)
        words = "é" * 400
        await send(h, "a", words)
        many = "\n".join("x" * 200)
        assert len(many) == 399
        with pytest.raises(ValueError, match="message_summary_too_long"):
            await save(h, text=many + "x")
        saved = await save(h, text=many)
        assert saved["changed"] and saved["summary"] == {"text": many, "revision": 1}
    run(tmp_path, body)


def test_blank_lines_and_list_marks_are_dropped(tmp_path):
    async def body(h):
        await switch(h)
        await send(h, "a")
        saved = await save(h, text="\n- Move the visit\n\n2. Tell the driver\n • 14:30 is final\n")
        assert saved["summary"]["text"] == "Move the visit\nTell the driver\n14:30 is final"
    run(tmp_path, body)


@pytest.mark.parametrize("text,error", [
    ("", "message_summary_empty"), (" - \n\n", "message_summary_empty"), (None, "message_summary_empty"),
    ("x" * len(LONG), "message_summary_too_long"),
])
def test_a_refused_summary_saves_nothing(tmp_path, text, error):
    async def body(h):
        await switch(h)
        await send(h, "a")
        with pytest.raises(ValueError, match=error):
            await save(h, text=text)
        assert (await show(h))["revisions"] == [] and h.pushed == []
    run(tmp_path, body)


def test_only_a_seat_that_has_the_message_may_save(tmp_path):
    async def body(h):
        await switch(h)
        await send(h, "a")
        await send(h, "short", "Yes")
        other = await seat(h)
        for reference, caller, error in [
                (f"a@{ASSISTANT}", other, "message_summary_unknown"), (f"missing@{ASSISTANT}", None, "message_summary_unknown"),
                ("a", None, "message_summary_unknown"), (f"a@{ROOT}", None, "message_summary_unknown"),
                (f"short@{ASSISTANT}", None, "message_summary_short"),
                (f"a@{ASSISTANT}", OPERATOR, "thread_ledger_unauthorized"), ("", None, "bad_request"), (None, None, "bad_request")]:
            with pytest.raises(ValueError, match=error):
                await save(h, reference=reference, caller=caller)
        assert h.pushed == []
    run(tmp_path, body)


def test_second_seat_gets_the_saved_text_and_replaces_it_only_on_request(tmp_path):
    async def body(h):
        await long_thread(h)
        await classify(h)
        first = await save(h, "long", "From the desk")
        assert (await save(h, "long", "From the desk"))["changed"] is False
        kept = await save(h, "long", "From the lead", h.lead)
        assert not kept["changed"] and kept["summary"] == first["summary"] and kept["author_stream_id"] == ROOT
        with pytest.raises(ValueError, match="bad_request"):
            await save(h, "long", "From the lead", h.lead, replace="yes")
        changed = await save(h, "long", "From the lead", h.lead, replace=True)
        assert changed["summary"] == {"text": "From the lead", "revision": 2}
        next_lead = await seat(h, NEXT)
        await command(h, "lead.set", h.thread, stream=NEXT)
        await save(h, "long", "From the next lead", next_lead, replace=True)
        rows = (await show(h, "long", next_lead))["revisions"]
        assert [(r["revision"], r["text"], r["author_stream_id"], r["replaced_at"] is None) for r in rows] == [
            (3, "From the next lead", NEXT, True), (2, "From the lead", h.lead["stream_id"], False),
            (1, "From the desk", ROOT, False)]
        assert len(h.pushed) == 3
    run(tmp_path, body)


def test_the_author_corrects_without_replace(tmp_path):
    async def body(h):
        await switch(h)
        await send(h, "a")
        await save(h, text="First")
        assert (await save(h, text="Second"))["summary"] == {"text": "Second", "revision": 2}
    run(tmp_path, body)


# -- reading and pushing ---------------------------------------------------


def test_saved_summary_is_in_the_frame_history_and_timeline(tmp_path):
    async def body(h):
        await switch(h)
        await configure(h)
        thread = await opened(h, "Visits")
        await send(h, "a")
        await tag(h, "a", thread)
        history = await h.store.fetch_session_event_tail(ASSISTANT, limit=10)
        assert await summaries.annotate_history(h.store, ASSISTANT, history) == history
        await save(h)
        saved = {"text": "Move the visit", "revision": 1}
        assert h.pushed == [{"type": "message.summary", "stream_id": ASSISTANT, "message_id": "a", "summary": saved}]
        shown = await summaries.annotate_history(h.store, ASSISTANT, history)
        assert [e.get("summary") for e in shown if e["kind"] == "USER"] == [saved]
        assert [e["text"] for e in shown if e["kind"] == "USER"] == [LONG]
        entry, = await timeline(h, thread, kind="operator_message", full=True)
        assert entry["summary"] == saved
        preview, = await timeline(h, thread, kind="operator_message")
        assert not preview.get("full_text") and "summary" not in preview
        await setting(h, "message.summary.enabled", "off")
        assert await summaries.annotate_history(h.store, ASSISTANT, history) == history
        entry, = await timeline(h, thread, kind="operator_message", full=True)
        assert "summary" not in entry
    run(tmp_path, body)


def test_failed_push_keeps_the_saved_summary(tmp_path):
    async def body(h):
        await switch(h)
        await send(h, "a")

        async def broken(_frame):
            raise ConnectionError
        h.ledger.server.broadcast = broken
        assert (await save(h))["changed"]
        assert (await show(h))["revisions"][0]["text"] == "Move the visit"
    run(tmp_path, body)


def test_switched_off_there_is_no_block_save_or_reminder(tmp_path):
    async def body(h):
        await switch(h, "off")
        route = await send(h, "a")
        assert CUE not in route["route_json"]
        await h.dispatch_user(route, "received")
        await h.ingest("ASSIST_TEXT", "done", "end", final=True)
        await end_turn(h)
        assert not await reminders(h)
        for call in (save, show):
            with pytest.raises(ValueError, match="message_summary_disabled"):
                await call(h)
    run(tmp_path, body)


@pytest.mark.parametrize("length,asked", [(399, False), (400, True)])
def test_desk_and_lead_copy_ask_from_the_limit(tmp_path, length, asked):
    async def body(h):
        route = await long_thread(h, "x" * length)
        desk = json.loads(route["route_json"])["direct_envelope"]["wire_body"]
        assert (CUE in desk) is asked
        assert route["body"] == "x" * length
        await classify(h)
        copy, = await notices(h, "thread_delivery")
        assert (CUE in copy["body"]) is asked
        if asked:
            assert reference_in(desk) == reference_in(copy["body"]) == f"long@{ASSISTANT}"
            assert (await save(h, "long", caller=h.lead))["changed"]
    run(tmp_path, body)


# -- the one reminder ------------------------------------------------------


async def finished(h, key="a", words=LONG):
    route = await send(h, key, words)
    await h.dispatch_user(route, "received-" + key)
    await h.ingest("ASSIST_TEXT", "done", "end-" + key, final=True)


def test_the_desk_is_reminded_exactly_once(tmp_path):
    async def body(h):
        await switch(h)
        await finished(h)
        for _ in range(3):
            await end_turn(h)
        notice, = await reminders(h)
        assert notice["recipient_stream_id"] == ROOT
        assert f'agent-orch summary a@{ASSISTANT} "<points>"' in notice["body"] and "at most" not in notice["body"]
        await h.ingest("ASSIST_TEXT", "later", "end-later", final=True)
        await end_turn(h)
        assert len(await reminders(h)) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("case", ["saved", "short", "closed", "restarted", "stale_generation"])
def test_no_reminder(tmp_path, case):
    async def body(h):
        await switch(h)
        await finished(h, words="Yes" if case == "short" else LONG)
        if case == "saved":
            await save(h)
        elif case == "closed":
            await close(h, auth(h))
        elif case == "restarted":
            await prepare_ledger(h)
        await end_turn(h, generation="another" if case == "stale_generation" else None)
        assert not await reminders(h)
    run(tmp_path, body)


@pytest.mark.parametrize("returned", [False, True])
def test_a_lead_message_does_not_remind_the_desk(tmp_path, returned):
    async def body(h):
        route = await long_thread(h)
        await classify(h)
        if returned:
            await tick(h, 10**6)
            assert await notices(h, "thread_lead_return")
        await h.dispatch_user(route, "received")
        await h.ingest("ASSIST_TEXT", "done", "end", final=True)
        await end_turn(h)
        assert not await reminders(h)
    run(tmp_path, body)


def guard_of(h, sessions):
    found = {}
    outbound = SimpleNamespace(store=h.store, register_kind=lambda kind, guard, input_check: found.update({kind: guard}))
    summaries.register(outbound, h.ledger, sessions)
    return found[summaries.REMINDER]


def test_reminder_waits_for_a_working_seat_and_is_not_retried(tmp_path):
    async def body(h):
        await switch(h)
        await finished(h)
        await end_turn(h)
        notice, = await reminders(h)
        row = notice | {"attempts": 1}
        sessions = {ROOT: {"working": True}}
        guard = guard_of(h, sessions)
        assert (await guard(row)).reason == "message_summary_turn_working"
        sessions[ROOT]["working"] = False
        assert await guard(row) is None
        assert (await guard(row | {"attempts": 2})).reason == summaries.STALE
        await save(h)
        assert (await guard(row)).reason == summaries.STALE
    run(tmp_path, body)


@pytest.mark.parametrize("change", ["none", "saved", "returned", "off", "closed"])
def test_a_reminder_is_checked_again_at_input(tmp_path, change):
    async def body(h):
        await long_thread(h)
        await classify(h)
        stream, generation = h.lead["stream_id"], h.lead["session_generation"]

        def claim(conn, owner="lead"):
            with conn:
                summaries._claim(conn, h.ledger, stream, generation, [(ASSISTANT, "long", owner)])
        await h.store.submit(claim)
        notice, = await reminders(h)
        if change == "saved":
            await save(h, "long")
        elif change == "returned":
            await tick(h, 10**6)
        elif change == "off":
            await setting(h, "message.summary.enabled", "off")
        elif change == "closed":
            await close(h, h.lead)

        def check(conn):
            summaries.check_input(h.ledger, conn, notice["notice_id"], None)
        if change == "none":
            await h.store.submit(check)
        else:
            with pytest.raises(VerbError, match=summaries.STALE):
                await h.store.submit(check)
    run(tmp_path, body)


def test_an_unreadable_summary_leaves_history_and_timeline_whole(tmp_path):
    async def body(h):
        await switch(h)
        await configure(h)
        thread = await opened(h, "Visits")
        await send(h, "a")
        await tag(h, "a", thread)
        await save(h)
        history = await h.store.fetch_session_event_tail(ASSISTANT, limit=10)
        await h.store.submit(lambda conn: conn.execute("DROP TABLE v2_message_summaries"))
        assert await summaries.annotate_history(h.store, ASSISTANT, history) == history
        entry, = await timeline(h, thread, kind="operator_message", full=True)
        assert entry["subject_id"] == "a" and "summary" not in entry
    run(tmp_path, body)


def test_a_closed_seat_cannot_save(tmp_path):
    async def body(h):
        await switch(h)
        await send(h, "a")
        await close(h, auth(h))
        with pytest.raises(ValueError, match="unauthorized"):
            await save(h)
    run(tmp_path, body)


def test_full_read_falling_back_to_a_preview_also_omits_the_summary(tmp_path, monkeypatch):
    import thread_ledger

    async def body(h):
        await switch(h)
        await configure(h)
        thread = await opened(h, "Visits")
        await send(h, "a")
        await tag(h, "a", thread)
        await save(h)
        # An unavailable source leaves only the opening words.
        monkeypatch.setattr(thread_ledger, "_read_full_text", lambda *args: None)
        row, = await timeline(h, thread, kind="operator_message", full=True)
        assert not row.get("full_text") and "summary" not in row
    run(tmp_path, body)
