"""The lead history and timeline are part of the caller's transaction."""
import sqlite3

import pytest

import thread_tags as tags
from test_thread_publish_tags import run
from test_thread_registry import configure, opened, timeline


def test_lead_event_transaction_and_follow(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Ownership")

        def move(conn):
            import thread_leads as leads

            with conn:
                conn.execute("BEGIN IMMEDIATE")
                first = leads.write_lead_set(conn, identity, "host:first", "g1", None, "desk", "g0")
                assert leads.lead_thread_of(conn, "host:first") == identity
                assert leads.follow_seat(conn, "host:first", "stale", "host:next", "g2") is None
                sequence = leads.follow_seat(conn, "host:first", "g1", "host:next", "g2")
                assert sequence == first + 1
                assert leads.current_lead(conn, identity) == {"stream_id": "host:next", "generation": "g2"}
                assert leads.lead_thread_of(conn, "host:first") is None
                assert tuple(conn.execute("""SELECT lead_stream_id, lead_generation, previous_stream_id,
                    previous_generation FROM v2_thread_lead_events WHERE sequence=?""", (sequence,)).fetchone()
                ) == ("host:next", "g2", "host:first", "g1")
                assert conn.in_transaction
            return str(sequence)

        key = await h.store.submit(move)
        entries = await timeline(h, identity)
        assert len(entries) == 3
        event, = [row for row in entries if row["subject_id"] == key]
        assert (event["detail"], event["author"]) == ("lead_set", "daemon")
        for part in ("host:next", "g2", "host:first", "g1"):
            assert part in event["opening_words"]

        def fail(conn):
            import thread_leads as leads

            conn.execute("""CREATE TEMP TRIGGER reject_entry BEFORE INSERT ON v2_thread_entries
                WHEN EXISTS (SELECT 1 FROM v2_thread_lead_events WHERE sequence=NEW.subject_id)
                BEGIN SELECT RAISE(ABORT, 'entry failure'); END""")
            with pytest.raises(sqlite3.IntegrityError, match="entry failure"), conn:
                conn.execute("BEGIN IMMEDIATE")
                leads.follow_seat(conn, "host:next", "g2", "host:third", "g3")
            assert leads.lead_thread_of(conn, "host:next") == identity
            assert conn.execute("SELECT count(*) FROM v2_thread_events").fetchone()[0] == 3
            assert conn.execute("SELECT count(*) FROM v2_thread_lead_events").fetchone()[0] == 2

        await h.store.submit(fail)
        assert await timeline(h, identity) == entries
    run(tmp_path, body)


def test_incomplete_lead_fails_closed_except_for_resolution(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Missing detail")

        def incomplete(conn):
            with conn:
                key = conn.execute("""INSERT INTO v2_thread_events(thread_id,operation,actor,created_at)
                    VALUES (?, 'lead_set', 'daemon', ?)""", (identity, tags.timestamp())).lastrowid
            assert tags.resolve(conn, "thread_event", str(key)).text == "lead record incomplete"

            import thread_leads as leads
            for check, args in [
                (leads.current_lead, (identity,)), (leads.qualifies, (identity,)),
                (leads.lead_thread_of, ("host:first",)),
                (leads.lead_may_read, ("host:first", "g1", identity)),
                (leads.follow_seat, ("host:first", "g1", "host:next", "g2")),
            ]:
                with pytest.raises(leads.ThreadLeadError) as exc:
                    check(conn, *args)
                assert exc.value.code == "thread_lead_record_incomplete"

        await h.store.submit(incomplete)
    run(tmp_path, body)
