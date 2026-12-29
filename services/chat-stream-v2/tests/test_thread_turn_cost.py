"""Waiting sends in one turn share work only inside a filing snapshot."""
import sqlite3
from datetime import datetime, timezone

import pytest

import thread_native
from test_shared_answering import file_store
from test_thread_plus_title_lane import _run, deliver_in_turn, unanswered_turn


@pytest.mark.usefixtures("virtual_submission_clock")
def test_waiting_turn_is_checked_once_and_rechecked_before_filing(tmp_path, monkeypatch):
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with unanswered_turn(h, tmp_path, monkeypatch, "title_nudge") as (c, first):
            notice = await deliver_in_turn(h, c, first, "title_nudge")
            for key in ("third", "fourth"):
                assert (await c.send(key))["submission_confirmed"]
            await c.filing.tick()
            final = await c.final("second-final")
            now = datetime.now(timezone.utc)
            checked = []
            window = thread_native.window

            def count(conn, assignment, **kwargs):
                checked.append(kwargs["final"]["event_id"])
                return window(conn, assignment, **kwargs)

            monkeypatch.setattr(thread_native, "window", count)
            write = c.ledger.write

            async def conflict(fn):
                # The reader saw a unique notice. A second owner appears before the writer runs.
                def duplicate(conn):
                    with conn:
                        conn.execute("""INSERT INTO v2_tell_deliveries SELECT 'other',reply,created_at
                            FROM v2_tell_deliveries WHERE tell_id=?""", (notice["tell_id"],))
                await h.store.submit(duplicate)
                return await write(fn)

            monkeypatch.setattr(c.ledger, "write", conflict)
            await c.filing._ask_replies(now)
            assert await c.links() == {"first": first}
            assert checked == [final, final]
            monkeypatch.setattr(c.ledger, "write", write)
            checked.clear()
            await c.filing._ask_replies(now)
            assert checked == [final]
            assert await c.links() == {"first": first}

            def restore(conn):
                with conn:
                    conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='other'")
            await h.store.submit(restore)
            checked.clear()
            await c.filing._ask_replies(now)
            assert checked == [final, final]
            assert await c.links() == {"first": first, "second": final, "third": final, "fourth": final}

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_unrecognized_input_uses_the_delivery_index_without_hiding_invalid_rows(tmp_path, monkeypatch):
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with unanswered_turn(h, tmp_path, monkeypatch, "title_nudge") as (c, first):
            def probe(conn):
                with conn:
                    conn.execute("BEGIN")
                    event = {"kind": "USER", "stream_id": c.sid, "text": "Unclaimed"}
                    statements = []
                    conn.set_trace_callback(statements.append)
                    try:
                        assert not thread_native._machine_input(conn, event, first)
                    finally:
                        conn.set_trace_callback(None)
                    reads = [sql for sql in statements if "FROM v2_tell_deliveries" in sql
                             and "count(" not in sql.lower()]
                    assert reads
                    for sql in reads:
                        plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                        assert any("SEARCH" in step and "idx_delivery_proof_wire" in step
                                   and step.count("=?") >= 2 for step in plan), plan
                    conn.execute("INSERT INTO v2_tell_deliveries VALUES ('broken','{',0)")
                    with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
                        thread_native._machine_input(conn, event, first)
                    conn.rollback()

            await h.store.submit(probe)

    _run(tmp_path, journey, front_desk=True)
