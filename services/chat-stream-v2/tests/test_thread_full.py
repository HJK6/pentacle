"""Full thread pages resolve source text without changing the compact index."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3

import pytest

import thread_tags as tags
from retention import _settled_route, initialize_history_pair, move_history_batch
from test_assistant_owed import ROOT, auth, reply
from test_thread_brief import OPERATOR
from test_thread_leads import DENIED, seat
from test_thread_publish_tags import run
from test_thread_registry import command, configure, opened, tag, timeline
from test_thread_tags import OTHER

QUESTION = "First line\n\n" + "more   words\t" * 22 + "\nLast line"
ANSWER = "Reply\n" + "answer  " * 32 + "\nDone"


async def route(h, key, body=QUESTION):
    row = await h.route(key)

    def set_body(conn):
        with conn:
            conn.execute("UPDATE v2_assistant_composite_routes SET body=? WHERE route_id=?",
                         (body, row["route_id"]))
    await h.store.submit(set_body)
    return row


async def publish(h, identity, head, **fields):
    message = reply(h, head, tags=["thread:" + identity], **fields)
    message["message"] = ANSWER
    return await h.composite.publish(message, actor_stream_id=ROOT)


def assert_message(row, text, *, complete=True):
    opening = " ".join(text.split())[:160]
    assert row["opening_words"] == opening
    assert row["text"] == (text if complete else opening)
    assert row["full_text"] is complete


def test_full_multiline_merged_reply_and_later_lead(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Conversation")
        head = await route(h, "first")
        await route(h, "second", "")
        published = await publish(h, identity, head, reply_to_message_ids=["first", "second"])
        receipts = await h.store.submit(lambda c: c.execute("""SELECT merged_into_event_id FROM
            v2_assistant_composite_publications WHERE event_id=? ORDER BY reply_to_message_id""",
            (published["event_id"],)).fetchall())
        assert [row[0] for row in receipts] == [None, published["event_id"]]
        compact = await timeline(h, identity)
        assert len(compact) == 4 and all("full_text" not in row for row in compact)
        args = {"thread": identity, "full": True}
        page = await h.ledger.request("timeline", args, OPERATOR)
        assert QUESTION in page["text"] and page["text"].count(ANSWER) == 1
        assert "[not read in full]" not in page["text"]
        assert await h.ledger.request("timeline", args, auth(h)) == page
        rows = {r["subject_id"]: r for r in page["entries"]}
        assert_message(rows["first"], QUESTION)
        assert_message(rows["second"], "")
        assert_message(rows[published["publication_key"]], ANSWER)
        assert [r for r in page["entries"] if r["entry_kind"] == "thread_event"] == [
            r for r in compact if r["entry_kind"] == "thread_event"]
        assert await timeline(h, identity) == compact
        lead = await seat(h)
        with pytest.raises(ValueError, match=DENIED):
            await h.ledger.request("timeline", args, lead)
        await command(h, "lead.set", identity, stream=OTHER)
        later = await h.ledger.request("timeline", args, lead)
        assert all(row in later["entries"] for row in page["entries"])
        with pytest.raises(ValueError, match="thread_target_invalid"):
            await h.ledger.request("timeline", {"stream": OTHER, "full": True}, lead)
    run(tmp_path, body)


def test_missing_sources_legacy_event_and_empty_text(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Fallback")
        missing = await publish(h, identity, await route(h, "gone"))
        legacy = await publish(h, identity, await route(h, "readable"))
        empty = await publish(h, identity, await route(h, "empty"))

        def change(conn):
            with conn:
                conn.execute("DELETE FROM v2_assistant_composite_routes WHERE input_identity='gone'")
                conn.execute("DELETE FROM v2_assistant_composite_publications WHERE publication_key=?",
                             (missing["publication_key"],))
                conn.execute("UPDATE v2_assistant_composite_publications SET canonical_payload_json='{}' "
                             "WHERE publication_key=?", (legacy["publication_key"],))
                conn.execute("""UPDATE v2_assistant_composite_publications
                    SET canonical_payload_json='{"message":""}' WHERE publication_key=?""", (empty["publication_key"],))
                conn.execute("""UPDATE v2_thread_entries SET opening_words='' WHERE subject_id=?""",
                             (empty["publication_key"],))
        await h.store.submit(change)
        for has_event in (True, False):
            page = await h.ledger.request("timeline", {"thread": identity, "full": True}, OPERATOR)
            rows = {r["subject_id"]: r for r in page["entries"]}
            assert len(rows) == 7
            assert_message(rows["gone"], QUESTION, complete=False)
            assert_message(rows[missing["publication_key"]], ANSWER, complete=False)
            assert_message(rows["readable"], QUESTION)
            assert_message(rows[legacy["publication_key"]], ANSWER, complete=has_event)
            assert_message(rows[empty["publication_key"]], "")
            assert page["text"].count("[not read in full]") == (2 if has_event else 3)

            def remove_event(conn):
                with conn:
                    conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (legacy["event_id"],))
            if has_event:
                await h.store.submit(remove_event)
    run(tmp_path, body)


def test_paired_archive_disconnect_keeps_page(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Retained")
        route_row = await route(h, "retained")
        published = await publish(h, identity, route_row)

        def move_fixture(conn):
            initialize_history_pair(conn)
            conn.commit()
            row = conn.execute("SELECT * FROM v2_assistant_composite_routes WHERE route_id=?",
                               (route_row["route_id"],)).fetchone()
            columns = ",".join(row.keys())
            marks = ",".join("?" for _ in row)
            with closing(sqlite3.connect(conn.history_archive_path)) as archive, archive:
                archive.execute(f"INSERT INTO v2_assistant_composite_routes({columns}) VALUES ({marks})", tuple(row))
            with conn:
                conn.execute("DELETE FROM v2_assistant_composite_routes WHERE route_id=?", (route_row["route_id"],))
            assert not conn.execute("SELECT 1 FROM v2_assistant_composite_routes").fetchone()
            return conn.history_archive_path

        path = await h.store.submit(move_fixture)
        assert path.is_relative_to(tmp_path)
        for connected in (True, False):
            if not connected:
                path.rename(path.with_suffix(".offline"))
            page = await timeline(h, identity, full=True)
            assert len(page) == 3
            rows = {r["subject_id"]: r for r in page}
            assert_message(rows["retained"], QUESTION, complete=connected)
            assert_message(rows[published["publication_key"]], ANSWER)
    run(tmp_path, body)


def test_retention_keeps_old_operator_route_live(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Live")
        await route(h, "old")
        await tag(h, "old", identity)

        def check(conn):
            assert conn.history_archive_path.is_relative_to(tmp_path)
            # Only the isolated fixture database participates. Remove other
            # retention reasons so the operator's standing authority is decisive.
            with conn:
                conn.execute("""UPDATE v2_assistant_composite_routes SET created_at='2000-01-01T00:00:00Z',
                    updated_at='2000-01-01T00:00:00Z', delivery_state='failed', route_target_generation='old'
                    WHERE input_identity='old'""")
            cutoff = datetime(2020, 1, 1, tzinfo=timezone.utc)
            old = conn.execute("SELECT * FROM v2_assistant_composite_routes WHERE input_identity='old'").fetchone()
            assert _settled_route(conn, dict(old) | {"actor_stream_id": "seat:example"}, cutoff)
            result = move_history_batch(conn, tags.ROUTE_TABLE, after="", cutoff=cutoff)
            assert result["examined"] == 1 and result["moved"] == 0
            live = conn.execute("SELECT body FROM v2_assistant_composite_routes WHERE input_identity='old'")
            assert live.fetchone()[0] == QUESTION
        await h.store.submit(check)
        row, = await timeline(h, identity, full=True, kind="operator_message")
        assert_message(row, QUESTION)
    run(tmp_path, body)
