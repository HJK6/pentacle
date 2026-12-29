"""A desk-created thread can have a working lead without a single in-thread send."""

from contextlib import asynccontextmanager, closing

import pytest

from _shared.notifications_store import NotificationStore
from outbound_notices import OutboundNoticeQueue
import thread_review_events as events
import thread_status_reminders as reminders
import thread_tags as tags
from test_thread_post_wire import daemon
from test_thread_registry import command
from test_thread_review import filed_lane, now_at, reviewed, switch, turn
from test_thread_rolling import enable
from test_thread_status import input_source, public_thread, read, update
from test_thread_status_enforcement import desk_input, enable as enforce, notice_rows


@asynccontextmanager
async def opening(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enforce(h)
        await desk_input(h, "origin", "Start a separate discussion.")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)):
            await switch(h, tags.CLOSE_NOTICE, "on")
            await switch(h, tags.CLOSE_CHECK, "on")
            await enable(h, await command(h, "due", caller=desk, preview=True))
            yield h, desk


@pytest.mark.asyncio
@pytest.mark.parametrize("input_kind", ["TELL", None])
async def test_desk_opening_without_operator_input(tmp_path, input_kind):
    from test_thread_status_enforcement import finish_turn, provider_event

    async with opening(tmp_path) as (h, desk):
        await reviewed(h, desk)
        await events.drain(h.ledger)
        assert not await notice_rows(h)
        if input_kind:
            await turn(h, "Desk handoff", input_kind)
        else:
            h.server.sessions.apply_live(h.source[0], working=True)
            await provider_event(h, "ASSIST_TEXT", "Initial answer")
            await finish_turn(h)
        state = await read(h, caller=desk)
        assert state["filing_position"] == "0.0" and state["current"]["objective"] is None
        assert not state["placed"] and state["unplaced"] == ["objective", "home"]
        notice, = await notice_rows(h)
        assert "no saved objective" in notice["body"]
        assert await h.store.submit(lambda c: reminders.notice_current(c, h.ledger, notice, *h.source))
        await turn(h, "Another handoff", "TELL")
        refreshed, = await notice_rows(h)
        assert refreshed["notice_id"] == notice["notice_id"]
        assert await h.store.read_feature(
            lambda c: reminders.notice_current(c, h.ledger, refreshed, *h.source), slow=True)
        received = []

        class Transport:
            async def tell(self, message):
                delivery = dict(to_stream_id=message["to_stream_id"],
                                notification_answer_generation=message["_notification_answer_generation"])
                await h.ledger.write(lambda c: message["_thread_work_check"](
                    c, message["_outbound_notice_id"], delivery))
                received.append(message["_outbound_notice_id"])
                return {"delivery_status": "delivered"}

        queue = OutboundNoticeQueue(h.store, Transport())
        queue.thread_ledger = h.ledger
        assert await queue.deliver_now(notice["notice_id"])
        sent, = await notice_rows(h)
        await turn(h, "After delivery", "TELL")
        assert await notice_rows(h) == [sent]
        assert not await queue.deliver_now(notice["notice_id"])
        assert received == [notice["notice_id"]]
        await reviewed(h, desk)
        due = await command(h, "due", caller=desk)
        assert any(item["thread_id"] == h.thread and item["obligations"]["placement_required"]
                   for item in due["threads"])
        assert len(await notice_rows(h)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("home", ["lane", "spec"])
async def test_saved_objective_still_needs_a_home(tmp_path, home):
    async with opening(tmp_path) as (h, desk):
        source = await input_source(h, "goal")
        await update(h, "goal", [dict(kind="objective", text="Ship it", source=source)])
        await reviewed(h, desk)
        await turn(h, "Done", "TELL")
        assert not await notice_rows(h)
        assert (await read(h, caller=desk))["unplaced"] == ["home"]
        due = await command(h, "due", caller=desk)
        assert h.thread in {item["thread_id"] for item in due["threads"]}
        if home == "lane":
            await filed_lane(h, desk)
            await reviewed(h, desk)
        else:
            await reviewed(h, desk, now_at())
        assert (await read(h, caller=desk))["placed"]
        due = await command(h, "due", caller=desk)
        assert h.thread not in {item["thread_id"] for item in due["threads"]}


@pytest.mark.usefixtures("virtual_submission_clock")
def test_first_answer_during_main_chat_handoff(tmp_path, monkeypatch):
    from test_home_idea_chat import home, planner, seeded_start, SEAT_A
    from test_thread_answer import seat
    from test_thread_direct import native_event
    from test_thread_status_enforcement import finish_turn

    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)):
            await switch(h, tags.CLOSE_NOTICE, "on")
            await switch(h, tags.CLOSE_CHECK, "on")
            caller = seat(h, SEAT_A)
            await enable(h, await command(h, "due", caller=caller, preview=True))
            start = await seeded_start(h, dispatch, classify, publish)
            opened = await start("one")
            h.thread = opened["thread_id"]
            h.source = opened["chat"]["stream_id"], opened["chat"]["generation"]
            sid = h.source[0]
            h.sessions.apply_live(sid, working=True)
            await native_event(h, sid, "Consider blue.", "assistant", "first-answer")
            await finish_turn(h)
            await h.filing.tick()
            await events.drain(h.ledger)
            notice, = await notice_rows(h)
            assert "no saved objective" in notice["body"]
            assert await h.store.submit(lambda c: reminders.notice_current(c, h.ledger, notice, *h.source))
            due = await command(h, "due", caller=caller)
            assert dispatch in due["home_dispatch_ids"]
            assert any(item["thread_id"] == h.thread and item["obligations"]["placement_required"]
                       for item in due["threads"])
            assert (await publish(message="Wrong answer"))["error_code"] == "home_discussion_answer_required"

    home(tmp_path, monkeypatch, journey, status=True)


@pytest.mark.asyncio
async def test_due_uses_only_visible_lane_point_as_home(tmp_path):
    from test_thread_points import ready, untag
    from test_thread_review import LANE

    async with daemon(tmp_path) as h:
        desk = await ready(h)
        source = await input_source(h, "moved")
        await update(h, "place", [dict(kind="decision", choice="Blue", source=source,
                                        home=dict(kind="lane", id=LANE))])
        await reviewed(h, desk)
        await turn(h, "Desk handoff", "TELL")
        assert (await read(h, caller=desk))["placed"]
        due = await command(h, "due", caller=desk)
        assert h.thread not in {item["thread_id"] for item in due["threads"]}
        await untag(h, "moved")
        assert (await read(h, caller=desk))["unplaced"] == ["home"]
        due = await command(h, "due", caller=desk)
        assert h.thread in {item["thread_id"] for item in due["threads"] if item["reason"] == "unplaced"}


@pytest.mark.asyncio
async def test_attempted_objective_is_never_refreshed(tmp_path):
    async with opening(tmp_path) as (h, desk):
        await turn(h, "First", "TELL")
        notice, = await notice_rows(h)

        def attempted(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET attempts=1 WHERE notice_id=?", (notice["notice_id"],))

        await h.store.submit(attempted)
        await turn(h, "Second", "TELL")
        assert await notice_rows(h) == [{**notice, "attempts": 1}]
