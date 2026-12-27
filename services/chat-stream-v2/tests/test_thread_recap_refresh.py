"""A quiet projection must remain current after the worker has settled."""

from datetime import datetime, timezone

import pytest

import thread_review_events as events
import thread_tags as tags
from test_thread_lead_moves import auth
from test_thread_points import untag
from test_thread_recap_projection import recap, visible
from test_thread_recaps import PROGRESS, QUIET, TICK, decide, lead_messages
from test_thread_registry import OPERATOR, timeline
from test_thread_review import answered, reviewed
from test_thread_rolling import live, read_job, review_notices
from test_thread_status import input_source, read, update

pytestmark = pytest.mark.asyncio


async def settled(h, when):
    await events.drain(h.ledger, when)
    row = await read_job(h)
    assert not row["dirty"] and not row["retry_at"] and not row["waiting_for_idle"]
    return row


async def test_check_replacing_decision_invalidates_saved_progress(tmp_path):
    async with live(tmp_path, preview=False) as h:
        first = await decide(h)
        due = tags.instant(first["happened_at"]) + QUIET
        await settled(h, due)
        previous = await visible(h)
        status = await read(h, caller=auth(h.source))
        decision, = status["current"]["decisions"]
        assert decision["source"] == first
        other = await input_source(h, "contrast", "Check contrast instead of enlarging the text.")
        await update(h, "replace-size", [dict(kind="check", check_id="contrast", state="open",
                                              text="Check contrast", source=other,
                                              supersedes=decision["sequence"])])
        await answered(h)
        await settled(h, due + QUIET)
        status = await read(h, caller=auth(h.source))
        assert not status["current"]["decisions"] and not status["pending"]
        assert await recap(h) is None, "superseded decision revived by stale progress"
        await update(h, "fresh", [dict(PROGRESS, result="Contrast check started.", source=other)])
        await settled(h, due + QUIET)
        current = await visible(h)
        assert current["revision"] != previous["revision"]
        assert current["summary"] == "Contrast check started."
        source, = current["sources"]
        assert source["subject_id"] == "contrast"


def refreshes(h):
    return [call.args[0] for call in h.composite.broadcast.await_args_list
            if call.args[0].get("type") == "assistant.thread_origins.changed"
            and call.args[0].get("stream_id") == h.composite.config.stream_id]


async def test_early_acknowledgment_refreshes_open_thread_on_original_boundary(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        due = tags.instant(source["happened_at"]) + QUIET
        checkpoint = tags.timestamp(due + 2 * QUIET)
        await reviewed(h, h.desk, next_check=checkpoint)
        ack = await input_source(h, "thanks", "Thanks!")
        await update(h, "ack", [dict(kind="mark", classification="query", source=ack)])
        await answered(h)
        row, = [r for r in await timeline(h, h.thread) if r["subject_id"] == "thanks"]
        reminder = tags.instant(row["happened_at"]) + QUIET
        assert reminder > due
        early = await settled(h, due - TICK)
        assert early["quiet_due"] == tags.timestamp(reminder) and early["deadline"] == checkpoint
        if "recap_due" in early:
            assert early["recap_due"] == tags.timestamp(due)
        assert await recap(h) is None
        h.composite.broadcast.reset_mock()
        with monkeypatch.context() as primary:
            primary.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", h.composite.config.name)
            # No reopen, read, or new write may be needed to provoke this refresh.
            current = await settled(h, due)
            assert len(refreshes(h)) == 1, "missing original quiet boundary refresh"
            assert current["recap_due"] is None
            assert current["quiet_due"] == early["quiet_due"] and current["deadline"] == checkpoint
            assert (await visible(h))["sources"] == [source]
            await settled(h, due)
            assert len(refreshes(h)) == 1
        await settled(h, reminder)
        assert (await read_job(h))["deadline"] == checkpoint
        assert not await lead_messages(h) and not await review_notices(h) and not h.phones.sent


async def test_removed_source_stays_withdrawn_on_clean_job(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        due = tags.instant(source["happened_at"]) + QUIET
        await settled(h, due)
        assert (await visible(h))["sources"] == [source]
        await untag(h, "labels")
        await settled(h, due + QUIET)
        assert await recap(h) is None


async def test_consumed_answer_clock_with_current_progress(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        card = h.db.create_agent_question(origin_thread_id=h.thread, envelope={
            "question_id": "size", "dedup_key": "size", "producer_stream_id": h.source[0],
            "producer_session_generation": h.source[1], "title": "Proof size?", "body": "Choose",
            "response_mode": "free_text"})

        async def file(kind):
            await h.ledger.request("tag.add", {"subject": kind + ":size", "tag": "thread:" + h.thread}, OPERATOR)

        await file("question")
        at = datetime.now(timezone.utc)
        assert at > tags.instant(source["happened_at"])
        h.db.answer_agent_question_for_notification(card["notification_id"], {
            "actor_class": "direct_operator", "actor_verified": True, "actor_stream_id": None,
            "text": "Small."}, now=tags.timestamp(at))
        h.db.consume_answered_agent_question_for_notification(card["notification_id"])
        await file("answer")
        await update(h, "after-answer", [dict(PROGRESS, next="Print the new proof.")])
        await settled(h, at + QUIET - TICK)
        assert await recap(h) is None
        await settled(h, at + QUIET)
        current = await visible(h)
        assert current["next"] == "Print the new proof." and current["sources"] == [source]
        assert not await lead_messages(h) and not h.phones.sent
