"""Only contextual operator reads may collapse the exact messages behind saved progress."""

from datetime import datetime, timezone
import json

import pytest

import thread_review_events as events
import thread_tags as tags
from test_thread_points import untag
from test_thread_recaps import FIELDS, PROGRESS, QUIET, TICK, decide, lead_messages
from test_thread_registry import OPERATOR, command, timeline
from test_thread_review import answered, reviewed, switch
from test_thread_rolling import enable, live, read_job, review_notices, show
from test_thread_status import input_source, update
from test_thread_status_enforcement import provider_event

pytestmark = pytest.mark.asyncio


async def recap(h):
    return (await show(h)).get("rolling", {}).get("recap")


async def visible(h):
    item = await recap(h)
    assert item is not None, "missing quiet recap"
    return item


async def test_silent_boundary_exact_sources_and_context_only(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        due = tags.instant(source["happened_at"]) + QUIET
        await events.drain(h.ledger, due - TICK)
        assert await recap(h) is None
        await events.drain(h.ledger, due)
        item = await visible(h)
        assert isinstance(item["revision"], str) and item["revision"]
        assert item == dict(summary=PROGRESS["result"], owner=PROGRESS["owner"], next=PROGRESS["next"],
                            revision=item["revision"], sources=[source])
        assert not await lead_messages(h) and not await review_notices(h) and not h.phones.sent
        for args in (dict(caller=h.desk, include_context=True), {}):
            assert "recap" not in (await command(h, "show", h.thread, **args)).get("rolling", {})
        for args in ({}, dict(view="open_attention")):
            listing = await command(h, "list", overview=True, include_context=True, **args)
            assert all("recap" not in row.get("rolling", {}) for row in listing["threads"])
        await events.drain(h.ledger, due + QUIET)
        assert await recap(h) == item
        assert (await show(h))["state"] == "open"
        assert not await lead_messages(h) and not h.phones.sent
        await input_source(h, "change", "Use dark blue instead.")
        assert await recap(h) is None


async def test_removed_source_withdraws_before_worker_rechecks(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        await events.drain(h.ledger, tags.instant(source["happened_at"]) + QUIET)
        await visible(h)
        await untag(h, "labels")
        assert await recap(h) is None


async def test_missing_next_step_then_saved_progress_after_cutover(tmp_path):
    async with live(tmp_path, preview=False, active=False) as h:
        source = await decide(h, progress=False)
        due = tags.instant(source["happened_at"]) + QUIET
        await events.drain(h.ledger, due)
        assert await recap(h) is None
        await enable(h, await command(h, "due", caller=h.desk, preview=True))
        await events.drain(h.ledger, due)
        assert await recap(h) is None
        pings = await lead_messages(h)
        await update(h, "remaining", [dict(PROGRESS)])
        await events.drain(h.ledger, due + QUIET)
        assert source in (await visible(h))["sources"]
        assert await lead_messages(h) == pings


async def test_changed_decision_requires_current_work_and_stable_order(tmp_path):
    async with live(tmp_path, preview=False) as h:
        first = await decide(h)
        due = tags.instant(first["happened_at"]) + QUIET
        await events.drain(h.ledger, due)
        previous = await visible(h)
        source = await input_source(h, "colour", "Make the labels blue.")
        await update(h, "colour", [dict(kind="decision", choice="Blue", source=source)])
        await answered(h)
        await events.drain(h.ledger, due + QUIET)
        assert await recap(h) is None
        await update(h, "blue", [dict(PROGRESS, result="Large blue labels.", source=source)])
        await events.drain(h.ledger, due + QUIET)
        fresh = await visible(h)
        assert fresh["summary"] == "Large blue labels." and fresh["revision"] != previous["revision"]
        second, = [row for row in await timeline(h, h.thread) if row["subject_id"] == "colour"]
        assert fresh["sources"] == [first, {k: second[k] for k in FIELDS}]
        assert await recap(h) == fresh


async def test_processed_card_resets_clock_without_exposing_answer(tmp_path):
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
        assert await recap(h) is None
        await events.drain(h.ledger, at + QUIET)
        assert await recap(h) is None
        await update(h, "new-next", [dict(PROGRESS, next="Export a small PDF.")])
        await events.drain(h.ledger, at + QUIET + TICK)
        item = await visible(h)
        assert item["next"] == "Export a small PDF."
        assert item["sources"] == [source]
        assert "Use a small proof." not in json.dumps(item)


async def test_checkpoint_independent_and_off_immediately_withdraws(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        due = tags.instant(source["happened_at"]) + QUIET
        checkpoint = tags.timestamp(due + QUIET)
        await reviewed(h, h.desk, next_check=checkpoint)
        await events.drain(h.ledger, due)
        await visible(h)
        assert (await read_job(h))["deadline"] == checkpoint
        assert not await review_notices(h)
        await switch(h, tags.ROLLING, "off")
        assert await recap(h) is None


async def test_filed_lead_final_moves_quiet_boundary(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        final = await provider_event(h, "ASSIST_TEXT", "I verified the large labels.")
        await h.ledger.request("tag.add", {"subject": f"direct_reply:{final}", "tag": "thread:" + h.thread}, OPERATOR)
        row, = await timeline(h, h.thread, kind="direct_reply")
        due = tags.instant(row["happened_at"]) + QUIET
        await events.drain(h.ledger, due - TICK)
        assert await recap(h) is None
        await events.drain(h.ledger, due)
        item = await visible(h)
        assert source in item["sources"] and not await lead_messages(h)
        assert not h.phones.sent


async def test_acknowledgment_and_noop_save_do_not_extend_coverage(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        ack = await input_source(h, "ack", "Thanks!")
        await update(h, "ack", [dict(kind="mark", classification="query", source=ack)])
        await answered(h)
        await update(h, "same", [dict(PROGRESS, source={k: source[k] for k in FIELDS[:3]})])
        await events.drain(h.ledger, tags.instant(source["happened_at"]) + QUIET)
        item = await visible(h)
        assert item["sources"] == [source]
        assert not await lead_messages(h)


async def test_hold_keeps_originals_visible(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h)
        await reviewed(h, h.desk, keep_open=True)
        await events.drain(h.ledger, tags.instant(source["happened_at"]) + QUIET)
        assert await recap(h) is None
        assert (await show(h))["rolling"]["hold"]
        assert not await lead_messages(h)


async def test_unsaved_work_is_never_invented(tmp_path):
    async with live(tmp_path, preview=False) as h:
        source = await decide(h, progress=False)
        await events.drain(h.ledger, tags.instant(source["happened_at"]) + QUIET)
        assert await recap(h) is None
        assert (await show(h))["state"] == "open"
