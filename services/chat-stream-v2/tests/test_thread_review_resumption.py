"""Regression cases for the rolling worker and its read paths."""

from datetime import datetime, timedelta, timezone
import json

import pytest

import thread_review_events as events
import thread_tags as tags
from test_thread_recaps import QUIET, decide, exact_ping, lead_messages
from test_thread_registry import command
from test_thread_review import reviewed, switch
from test_thread_rolling import enable, live, read_job, review_notices, show
from test_thread_status_enforcement import finish_turn

pytestmark = pytest.mark.asyncio


async def test_next_check_survives_park_and_reopen(tmp_path):
    async with live(tmp_path, preview=False) as h:
        now = datetime.now(timezone.utc)
        check = now + timedelta(days=2)
        await reviewed(h, h.desk, next_check=tags.timestamp(check))
        await command(h, "park", h.thread, request_id="pause", reason="Wait for the map",
                      due_at=tags.timestamp(check + timedelta(days=1)), expected_revision=(await show(h))["revision"])
        await events.drain(h.ledger, now)
        assert (await show(h))["state"] == "parked"
        assert not await review_notices(h)
        await command(h, "reopen", h.thread, request_id="resume", reason="Map available",
                      expected_revision=(await show(h))["revision"])
        await events.drain(h.ledger, check - timedelta(seconds=1))
        assert not await review_notices(h)
        await events.drain(h.ledger, check)
        await events.drain(h.ledger, check + timedelta(days=1))
        notices = await review_notices(h)
        assert len(notices) == 1, "missing checkpoint after reopen"
        assert notices[0]["recipient_stream_id"] == h.desk["stream_id"]
        meta = json.loads(notices[0]["metadata"])
        assert (meta["review"], meta["cause"]) == ("deadline", tags.timestamp(check))
        assert (await read_job(h))["reason"] == "next_check"


async def test_desk_claim_survives_outbox_cleanup(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await decide(h, progress=False)
        due = datetime.now(timezone.utc)

        def checkpoint(conn):
            with conn:
                events.schedule(conn, h.thread, due_at=tags.timestamp(due))

        await h.store.submit(checkpoint)
        await events.drain(h.ledger, due)
        first, = await review_notices(h)
        assert first["recipient_stream_id"] == h.desk["stream_id"]
        assert json.loads(first["metadata"])["review"] == "deadline"
        key = first["notice_id"]
        assert await h.store.claim_outbound_notice(key, owner="queue", lease_s=30)
        assert await h.store.complete_outbound_notice(key, owner="queue")

        def trim_and_requeue(conn):
            with conn:
                assert conn.execute("""DELETE FROM v2_outbound_notices WHERE notice_id=?
                    AND delivered_at IS NOT NULL""", (key,)).rowcount == 1
                events.changed(conn, h.thread, "registry")

        await h.store.submit(trim_and_requeue)
        await h.store.submit(checkpoint)
        await events.drain(h.ledger, due)
        assert not await review_notices(h), "repeated desk notice after retention"
        assert not (await read_job(h))["dirty"]
        assert not h.phones.sent


async def test_busy_lead_waits_for_idle_without_minute_polling(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await decide(h, progress=False)
        due = datetime.now(timezone.utc) + QUIET
        h.server.sessions.apply_live(h.source[0], working=True)
        try:
            for minutes in (0, 1, 2, 5, 60, 1440):
                await events.drain(h.ledger, due + timedelta(minutes=minutes))
            assert not await lead_messages(h) and not await review_notices(h)
            job = await read_job(h)
            assert job["quiet_due"] is None, "busy lead still polling"
            assert not job["dirty"] and job["retry_at"] is None
        finally:
            await finish_turn(h)
        for days in (2, 3):
            await events.drain(h.ledger, due + timedelta(days=days))
        ping, = await lead_messages(h)
        exact_ping(h, ping)
        assert not h.phones.sent and (await show(h))["state"] == "open"


async def test_operator_context_reader_tracks_rolling_switch(tmp_path, monkeypatch):
    async with live(tmp_path, preview=False, active=False) as h:
        reads = []
        original = h.store.read_feature

        async def trace(fn, **kwargs):
            if fn.__name__ == "operation":
                reads.append(kwargs.get("slow", False))
            return await original(fn, **kwargs)

        monkeypatch.setattr(h.store, "read_feature", trace)

        async def routes(enabled):
            reads.clear()
            thread = await show(h)
            overview = await command(h, "list", overview=True, include_context=True)
            item, = [row for row in overview["threads"] if row["thread_id"] == h.thread]
            assert ("rolling" in thread) == ("rolling" in item) == enabled
            await command(h, "list", overview=True, include_context=True, view="open_attention")
            assert reads == [enabled, enabled, True], "unexpected context reader"

        await routes(False)
        await enable(h, h.plan)
        await routes(True)
        await switch(h, tags.ROLLING, "off")
        await routes(False)
