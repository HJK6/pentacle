"""A lead's standalone progress belongs to the named thread."""
import json
from unittest.mock import AsyncMock

import pytest

import thread_chat
import thread_lead_publish as publish
import thread_tags as tags
from test_assistant_recovery_command import CHAT
from test_thread_lead_moves import auth
from test_thread_post_wire import daemon
from test_thread_registry import command, timeline


async def register(h):
    def apply(conn):
        with conn:
            thread_chat.register_existing(conn, {"thread_id": h.thread, "stream_id": CHAT},
                                          {"stream_id": h.source[0], "generation": h.source[1]})
    await h.store.submit(apply)


async def legacy_post(h, identity, caller, key, message, *, status=False, live=False):
    """Recreate a historical main-chat post for reader and retry tests."""
    def seed(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            lead = publish.writer(caller)
            stream = h.ledger.composite_stream
            thread = conn.execute(publish.thread_registry.CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
            stored = publish.record(conn, stream=stream, thread=thread, writer=lead,
                                    key=f"thread-post:{identity}:{key}", message=message, status=status)
            tags.publication_effects(conn, stored, ["thread:" + identity], actor=lead["stream_id"],
                                     generation=lead["generation"], is_ack=False, tags_present=True)
            return stored
    stored = await h.store.submit(seed)
    if live:
        await publish.fanout(h.composite, stored)
    return publish.receipt(stored)


@pytest.mark.asyncio
async def test_three_updates_from_lead_without_registered_chat(tmp_path):
    async with daemon(tmp_path) as h:
        def registration(conn):
            return conn.execute("SELECT 1 FROM v2_thread_chats WHERE thread_id=?", (h.thread,)).fetchone()
        assert not await h.store.submit(registration)
        messages = ["First update", "Second update", "Third update"]
        receipts = [await command(h, "post", h.thread, caller=auth(h.source), key=str(i), message=text)
                    for i, text in enumerate(messages)]
        assert not await h.store.submit(registration)
        rows = await timeline(h, h.thread, kind="publication", full=True)
        assert {r["subject_id"]: r["text"] for r in rows} == {
            receipt["publication_key"]: text for receipt, text in zip(receipts, messages)}
        assert not await h.store.fetch_session_event_tail(CHAT, limit=20)
        h.composite.broadcast.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("status", [False, True])
async def test_plain_post_only_in_its_thread(tmp_path, registered, status):
    async with daemon(tmp_path) as h:
        h.server.broadcast = AsyncMock()
        if registered:
            await register(h)
        fields = dict(caller=auth(h.source), key="progress", message="The sample is ready.", status=status)
        first = await command(h, "post", h.thread, **fields)
        expected = h.source[0] if registered else "thread:" + h.thread
        if not registered:
            # An intervening native registration must not move the original event.
            await register(h)
        assert await command(h, "post", h.thread, **fields) == first | {"duplicate": True}
        with pytest.raises(ValueError, match="thread_post_conflict"):
            await command(h, "post", h.thread, **dict(fields, message="Changed"))
        saved, = await h.store.submit(lambda conn: conn.execute(
            """SELECT p.stream_id, e.event_json FROM v2_assistant_composite_publications p
               JOIN session_event_tail e USING(event_id) WHERE p.publication_key=?""",
            (first["publication_key"],)).fetchall())
        event = json.loads(saved["event_json"])
        assert saved["stream_id"] == event["stream_id"] == expected
        assert event["publish_kind"] == ("status" if status else "prose")
        assert event["reply_to_message_id"] is None
        assert event["provider"] == ("codex" if registered else "composite")
        assert not await h.store.fetch_session_event_tail(CHAT, limit=20)
        row, = [r for r in await timeline(h, h.thread, full=True) if r["subject_id"] == first["publication_key"]]
        assert row["text"] == fields["message"] and "request_id" not in row
        h.composite.broadcast.assert_not_awaited()
        h.composite.reply_push.assert_not_awaited()
        native = await h.store.fetch_session_event_tail(h.source[0], limit=20)
        live = [call.args[0]["event"] for call in h.server.broadcast.await_args_list
                if call.args[0].get("type") == "chat.event"]
        for entries in (native, live):
            assert [(r["stream_id"], r["daemon_seq"], r["text"]) for r in entries] == (
                [(expected, first["event_id"], fields["message"])] if registered else [])


@pytest.mark.asyncio
async def test_legacy_publication_stays_readable_without_a_new_echo(tmp_path):
    async with daemon(tmp_path) as h:
        h.server.broadcast = AsyncMock()
        lead = auth(h.source)
        first = await legacy_post(h, h.thread, lead, "old", "Earlier post")
        before = await h.store.fetch_session_event_tail(CHAT, limit=20)
        assert [event["text"] for event in before] == ["Earlier post"]
        await register(h)
        retry = await command(h, "post", h.thread, caller=lead, key="old", message="Earlier post")
        assert retry == first | {"duplicate": True}
        assert await h.store.fetch_session_event_tail(CHAT, limit=20) == before
        assert not await h.store.fetch_session_event_tail(h.source[0], limit=20)
        h.composite.broadcast.assert_not_awaited()
        h.server.broadcast.assert_not_awaited()
