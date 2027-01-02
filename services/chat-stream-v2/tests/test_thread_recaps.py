"""Private reminders use the ordinary rolling worker, authenticated reads and real filing evidence."""

from datetime import datetime, timedelta, timezone
import json

import pytest

from _shared.thread_update_form import SOURCE, form
from outbound_notices import ensure_notice_marker
import thread_remaining
import thread_staffing as staffing
import thread_review_events as events
import thread_tags as tags
from test_thread_points import untag
from test_thread_registry import OPERATOR, command, timeline
from test_thread_review import answered, reviewed, turn
from test_thread_rolling import enable, live, review_notices, show
from test_thread_status import input_source, update
from test_thread_status_enforcement import finish_turn, notice_rows

pytestmark = pytest.mark.asyncio
QUIET = timedelta(hours=3)
TICK = timedelta(microseconds=1)
FIELDS = ("subject_kind", "subject_stream", "subject_id", "happened_at")
PROGRESS = {"kind": "progress", "result": "The trail map will use large labels.",
            "owner": "Map editor", "next": "Export a proof when the survey arrives."}
LEAD = (
    "Check the request and decisions. Has every message from the operator been addressed? "
    "Are all questions answered and promises delivered or handed off with dates? "
    "As thread lead, record the next step and owner or ask the outstanding question. When discussion ends, "
    "answer every message, file decisions and hand off work and dated promises. Use agent-orch thread-ledger thread update THREAD_ID --key KEY to save a "
    "progress outcome with the latest operator input as source and done: true. Its --help shows the exact form. This asks the desk to review closure while work continues. "
    "Send the desk the closing list privately.\n\n"
    "Otherwise record what remains, who acts next and by when or on what dependency. "
    "Use a question card for any decision the operator owes. Link the full current plan for approval. "
    "Keep builds, QA and releases in the lane."
)
PRIVATE = (
    "This work is private, but the user reads every word you write in this chat. Write none while you work on it, also not "
    "between two commands. Do not repeat an answer, and do not give a result early that the service will ask you for. If you have "
    "nothing to ask or tell the user, your only words are this last line: Nothing new. The user does not see that line. For a report "
    "the user asked for at a set time, always write a full sentence that names its subject instead, for example: No new offers today."
)


async def decide(h, key="labels", *, progress=True):
    source = await input_source(h, key, "Make the trail labels large.")
    changes = [dict(kind="decision", choice="Large labels", source=source)]
    if progress:
        changes.append(dict(PROGRESS, source=source))
    await update(h, key, changes)
    await answered(h)
    entry, = [item for item in await timeline(h, h.thread) if item["subject_id"] == key]
    return {field: entry[field] for field in FIELDS}


async def lead_messages(h):
    return [row for row in await notice_rows(h) + await review_notices(h)
            if row["recipient_stream_id"] == h.source[0]]


def exact_ping(h, row):
    meta = json.loads(row["metadata"])
    assert meta["thread_id"] == h.thread
    source = meta["items"][-1]["source"] if meta["items"] else list(meta["remaining"].values())[-1]
    source, key = {field: source[field] for field in SOURCE}, "status-" + row["notice_id"].split(":")[1][:16]
    assert row["body"] == ensure_notice_marker(
        row["notice_id"], f"{LEAD}\n\nIf a newer message waits, answer it first. To save, use exactly this form:\n{form(h.thread, source, key)}\n\n{PRIVATE}")


async def test_cutover_and_restart_use_one_unresolved_change(tmp_path):
    async with live(tmp_path, preview=False, active=False) as h:
        source = await decide(h, progress=False)
        due = tags.instant(source["happened_at"]) + QUIET
        await events.drain(h.ledger, due)
        assert not await lead_messages(h)
        plan = await command(h, "due", caller=h.desk, preview=True)
        assert not await lead_messages(h)
        await enable(h, plan)
        await events.drain(h.ledger, due)
        pings = await lead_messages(h)
        assert len(pings) == 1
        exact_ping(h, pings[0])
        await enable(h, plan)
        await events.drain(h.ledger, due + timedelta(days=5))
        assert await lead_messages(h) == pings
        assert (await show(h))["state"] == "open" and not h.phones.sent
        await update(h, "remaining", [dict(PROGRESS)])
        await events.drain(h.ledger, due + timedelta(days=6))
        assert await lead_messages(h) == pings


async def test_changed_decision_invalidates_old_work_and_retry_does_not_ping_twice(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await decide(h)
        source = await input_source(h, "colour", "Make the labels blue.")
        changes = [dict(kind="decision", choice="Blue", source=source)]
        await update(h, "colour", changes)
        await answered(h)
        due = datetime.now(timezone.utc) + QUIET
        await events.drain(h.ledger, due)
        first = await lead_messages(h)
        assert len(first) == 1
        exact_ping(h, first[0])
        await update(h, "colour", changes)
        await events.drain(h.ledger, due + QUIET)
        assert await lead_messages(h) == first
        await update(h, "blue", [dict(PROGRESS, result="Large blue labels.", source=source)])
        await events.drain(h.ledger, due + QUIET)
        assert await lead_messages(h) == first


async def test_processed_card_resets_quiet_time_without_exposing_card_contents(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "format", "dedup_key": "format", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Which format?", "body": "Choose",
            "response_mode": "free_text"})

        async def file(kind):
            await h.ledger.request("tag.add", {"subject": kind + ":format", "tag": "thread:" + h.thread}, OPERATOR)

        await file("question")
        at = datetime.now(timezone.utc)
        h.db.answer_agent_question_for_notification(card["notification_id"], {
            "actor_class": "direct_operator", "actor_verified": True, "actor_stream_id": None,
            "text": "Use a small proof."}, now=tags.timestamp(at))
        h.db.consume_answered_agent_question_for_notification(card["notification_id"])
        await file("answer")
        await events.drain(h.ledger, tags.instant(source["happened_at"]) + QUIET)
        await events.drain(h.ledger, at + QUIET)
        pings = await lead_messages(h)
        assert len(pings) == 1
        exact_ping(h, pings[0])
        await update(h, "new-next", [dict(PROGRESS, next="Export a small PDF.")])
        await events.drain(h.ledger, at + QUIET + TICK)
        assert await lead_messages(h) == pings


async def test_new_operator_message_ends_hold_and_permits_one_reminder(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await reviewed(h, h.desk, keep_open=True)
        await input_source(h, "blocked", "Revise the map.")
        await answered(h)
        await turn(h, "Work on the question")
        await events.drain(h.ledger, datetime.now(timezone.utc) + QUIET)
        assert len(await lead_messages(h)) == 1
        assert "hold" not in (await show(h)).get("rolling", {})
        assert not h.phones.sent


async def test_silence_alone_and_unrelated_final_never_prompt_or_close(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await turn(h, "Unrelated final")
        await events.drain(h.ledger, datetime.now(timezone.utc) + timedelta(days=10))
        assert not await lead_messages(h) and not await review_notices(h)
        assert (await show(h))["state"] == "open" and not h.phones.sent


async def test_active_lead_not_interrupted_and_operator_question_preserved(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await decide(h, progress=False)
        h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "still-open", "dedup_key": "still-open", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Choose", "body": "Select a map",
            "response_mode": "free_text"})
        h.server.sessions.apply_live(h.source[0], working=True)
        try:
            await events.drain(h.ledger, datetime.now(timezone.utc) + QUIET)
            assert not await lead_messages(h)
            assert (await show(h))["rolling"]["question_ids"] == ["still-open"]
            assert (await show(h))["state"] == "open" and not h.phones.sent
        finally:
            await finish_turn(h)


@pytest.mark.parametrize("outcome", ["corrected", "delivery_failure", "no_lead"])
async def test_private_exception_rechecks_at_delivery_and_escalates_only_to_desk(tmp_path, outcome):
    from outbound_notices import OutboundNoticeQueue

    async with live(tmp_path, preview=False) as h:
        await decide(h, progress=False)
        if outcome == "no_lead":
            await command(h, "lead.clear", h.thread, caller=h.desk)
        due = datetime.now(timezone.utc) + QUIET
        await events.drain(h.ledger, due)
        pings = await lead_messages(h)
        if outcome == "no_lead":
            assert not pings
        else:
            assert len(pings) == 1
            ping, = pings
            exact_ping(h, ping)
            if outcome == "corrected":
                await update(h, "settled", [dict(PROGRESS)])
                queue = OutboundNoticeQueue(h.store, h.server.comms)
                queue.thread_ledger = h.ledger
                assert not await queue.deliver_now(ping["notice_id"])
                assert not await h.store.get_tell_delivery(ping["tell_id"])
            else:
                def fail(conn):
                    with conn:
                        conn.execute("UPDATE v2_outbound_notices SET terminal_at=? WHERE notice_id=?",
                                     (tags.timestamp(), ping["notice_id"]))
                await h.store.submit(fail)
        for _ in range(2):
            await events.drain(h.ledger, due + QUIET)
        desk = [row for row in await review_notices(h) if row["recipient_stream_id"] != h.source[0]]
        # A thread without an agent is one task of its own, never one message per missing step.
        assert len(desk) == (outcome == "delivery_failure")
        assert await h.store.read_feature(lambda c: bool(staffing.open_task(c, h.thread))) == (outcome == "no_lead")
        if desk:
            assert desk[0]["recipient_stream_id"] == h.desk["stream_id"]
        assert not h.phones.sent and (await show(h))["state"] == "open"


async def test_genuine_turn_bundles_classification_and_missing_next_step_once(tmp_path):
    from test_thread_lead_moves import auth

    async with live(tmp_path, preview=False) as h:
        chosen = await decide(h, progress=False)
        await input_source(h, "more", "Which paper should we use?")
        await answered(h)
        await turn(h, "Answer the paper question")
        first = await lead_messages(h)
        assert len(first) == 1
        exact_ping(h, first[0])
        details = await command(h, "status", h.thread, caller=auth(h.source))
        assert any(p["source"]["subject_id"] == "more" and p["missing_action"] == "classify"
                   for p in details["pending"])
        assert chosen in details["remaining_work_sources"]
        assert "remaining_work_sources" not in await command(h, "status", h.thread)
        await events.drain(h.ledger, datetime.now(timezone.utc) + QUIET)
        assert len(await lead_messages(h)) == 1
        assert not h.phones.sent


async def test_missing_work_after_decision_needs_no_unclassified_message(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await decide(h, progress=False)
        await turn(h, "Record the decision")
        await events.drain(h.ledger)
        first = await lead_messages(h)
        assert len(first) == 1
        exact_ping(h, first[0])
        await events.drain(h.ledger, datetime.now(timezone.utc) + QUIET)
        assert await lead_messages(h) == first
        assert (await show(h))["state"] == "open"


async def test_late_answer_consumption_after_recovery_wakes_once_without_another_turn(tmp_path):
    from thread_filing import ThreadLedgerFiling

    async with live(tmp_path, preview=False) as h:
        await decide(h)
        card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "late", "dedup_key": "late", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Format?", "body": "Choose",
            "response_mode": "free_text"})
        await h.ledger.request("tag.add", {"subject": "question:late", "tag": "thread:" + h.thread}, OPERATOR)

        def waiting(conn):
            with conn:
                conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,subject_id,position)
                    VALUES ('question_wait','late',1)""")
        await h.store.submit(waiting)
        at = datetime.now(timezone.utc)
        h.db.answer_agent_question_for_notification(card["notification_id"], {
            "actor_class": "direct_operator", "actor_verified": True, "actor_stream_id": None,
            "text": "Use a folded map."}, now=tags.timestamp(at))
        await ThreadLedgerFiling(h.ledger)._ask_answers()
        assert any(row["subject_id"] == "late" for row in await timeline(h, h.thread, kind="answer"))
        due = at + QUIET
        await events.drain(h.ledger, due)
        assert not await lead_messages(h)

        # Delivery and startup recovery commit the same terminal transition
        # in the other database. No tag, status save or lead turn follows.
        consumed = h.db.consume_answered_agent_question_for_notification(
            card["notification_id"], now=tags.timestamp(due + TICK))
        assert consumed["state"] == "consumed"
        for offset in (1, 2, 60):
            await ThreadLedgerFiling(h.ledger)._ask_answers()
            await events.drain(h.ledger, due + timedelta(minutes=offset))
        pings = await lead_messages(h)
        assert len(pings) == 1
        exact_ping(h, pings[0])
        assert not h.phones.sent


@pytest.mark.parametrize("sourced", [True, False])
@pytest.mark.parametrize("kind", ["direct_reply", "answer"])
async def test_progress_settles_an_earlier_decision_from_an_agents_words(tmp_path, kind, sourced):
    """Such a source has no place among the operator's messages, so the time of the save decides."""
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        if kind == "direct_reply":
            key = str(await provider_event(h, "ASSIST_TEXT", "We take the folded map."))
        else:  # Another agent passed the answer on.
            key = "format"
            card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
                "question_id": key, "dedup_key": key, "producer_stream_id": h.source[0],
                "producer_session_generation": h.source[1], "title": "Which format?", "body": "Choose",
                "response_mode": "free_text"})
            h.db.answer_agent_question_for_notification(card["notification_id"], {
                "actor_class": "verified_agent_relay", "actor_verified": True, "actor_stream_id": h.desk["stream_id"],
                "text": "Folded."}, now=tags.timestamp())
            h.db.consume_answered_agent_question_for_notification(card["notification_id"])
        await h.ledger.request("tag.add", {"subject": f"{kind}:{key}", "tag": "thread:" + h.thread}, OPERATOR)
        words, = [row for row in await timeline(h, h.thread, kind=kind) if row["subject_id"] == key]

        async def missing():
            return await h.store.submit(lambda conn: thread_remaining.unconfirmed(conn, h.ledger, h.thread))
        assert await missing() == []
        await update(h, "choice", [dict(kind="decision", choice="Folded map", source={name: words[name] for name in SOURCE})])
        assert "after 1 decision" in (await missing())[0]
        await update(h, "result", [dict(PROGRESS, result="Folded", **({"source": {name: source[name] for name in SOURCE}} if sourced else {}))])
        assert await missing() == []


async def test_visible_final_keeps_quiet_boundary_after_lead_clears(tmp_path):
    from test_thread_status_enforcement import provider_event

    async with live(tmp_path, preview=False) as h:
        chosen = await decide(h, progress=False)
        final = await provider_event(h, "ASSIST_TEXT", "The larger labels are on the map.")
        await h.ledger.request("tag.add", {"subject": f"direct_reply:{final}", "tag": "thread:" + h.thread}, OPERATOR)
        reply, = [row for row in await timeline(h, h.thread, kind="direct_reply") if row["subject_id"] == str(final)]
        assert reply["author"] == h.source[0] and reply["happened_at"] > chosen["happened_at"]
        await command(h, "lead.clear", h.thread, caller=h.desk)
        due = tags.instant(reply["happened_at"]) + QUIET
        await events.drain(h.ledger, due - TICK)
        assert not await review_notices(h)
        await events.drain(h.ledger, due)
        await events.drain(h.ledger, due + QUIET)
        assert not await review_notices(h) and await h.store.read_feature(lambda c: staffing.open_task(c, h.thread))
        assert not await lead_messages(h) and not h.phones.sent


@pytest.mark.parametrize("covered", ["none", "question", "progress"])
async def test_five_classified_messages_get_one_idle_check_for_the_whole_exchange(tmp_path, covered):
    async with live(tmp_path, preview=False) as h:
        await decide(h)
        group = [await input_source(h, f"burst-{i}", "Another detail") for i in range(5)]
        await answered(h)
        await update(h, "burst", [dict(kind="mark", source=msg, classification="query") for msg in group])
        if covered == "question":
            h.db.create_agent_question(origin_thread_id=h.thread, envelope={
                "question_id": "burst", "dedup_key": "burst", "producer_stream_id": h.source[0],
                "producer_session_generation": h.source[1], "title": "Which size?", "body": "Pick a size",
                "response_mode": "free_text"})
        if covered == "progress":
            await update(h, "plan", [dict(PROGRESS, source=group[-1])])
        await turn(h, "Addressed the group")
        await turn(h, "Follow-up")
        assert len(await lead_messages(h)) == int(covered == "none")


async def test_hold_does_not_suppress_an_owed_reply_reminder(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await input_source(h, "awaiting", "Need an answer")
        await reviewed(h, h.desk, keep_open=True)
        await turn(h, "Check the question")
        assert len(await lead_messages(h)) == 1
        assert "hold" in (await show(h))["rolling"]


async def test_idle_group_extends_before_delivery_and_ignores_unrelated_progress(tmp_path):
    from thread_status_reminders import notice_current

    async with live(tmp_path, preview=False) as h:
        old = await decide(h)
        old.pop("happened_at")
        for name in ("first", "second"):
            source = await input_source(h, name)
            await answered(h)
            await update(h, name, [dict(kind="mark", source=source, classification="query")])
            await turn(h, name)
        rows = await lead_messages(h)
        active = [r for r in rows if await h.store.submit(lambda c: notice_current(c, h.ledger, r, *h.source))]
        assert len(active) == 1
        await update(h, "build", [dict(PROGRESS, source=old, result="More testing")])
        await turn(h, "Build output")
        assert len(await lead_messages(h)) == len(rows)


async def test_old_question_does_not_hide_new_exchange_or_its_failed_reminder(tmp_path):
    import thread_remaining

    async with live(tmp_path, preview=False) as h:
        await decide(h)
        h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "old", "dedup_key": "old", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Old question", "body": "Choose",
            "response_mode": "free_text"})
        new = await input_source(h, "another")
        await answered(h)
        await update(h, "another", [dict(kind="mark", source=new, classification="query")])
        await turn(h, "Another turn")
        [ping] = await lead_messages(h)

        def fail(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET terminal_at=? WHERE notice_id=?",
                             (tags.timestamp(), ping["notice_id"]))
        await h.store.submit(fail)
        await events.drain(h.ledger, datetime.now(timezone.utc) + QUIET)
        assert await h.store.submit(lambda c: thread_remaining.required(
            c, h.ledger, h.thread, h.source[0], "failed", ping["notice_id"]))
        assert any(row["recipient_stream_id"] != h.source[0] for row in await review_notices(h))
