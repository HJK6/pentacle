"""Also run this file in a part 1 checkout to verify the rollback reader."""
import sqlite3

import thread_tags as tags
from test_thread_brief import OPERATOR
from test_thread_publish_tags import run
from test_thread_registry import command, configure, opened, timeline


def test_restart_with_lead_history_and_rebuild(tmp_path):
    async def seed(h):
        await configure(h)
        identity = await opened(h, "First title")
        await command(h, "rename", identity, title="Last title")
        await command(h, "park", identity)
        await command(h, "reopen", identity)

    run(tmp_path, seed)
    # Supply the additive schema and events even when the writer predates them.
    with sqlite3.connect(tmp_path / "store.db") as conn:
        identity, = conn.execute("SELECT thread_id FROM v2_threads").fetchone()
        conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_lead_events (
            sequence INTEGER PRIMARY KEY REFERENCES v2_thread_events(sequence),
            lead_stream_id TEXT, lead_generation TEXT, previous_stream_id TEXT, previous_generation TEXT)""")
        for operation, detail in [("lead_set", ("host:first", "g1", None, None)),
                                  ("lead_cleared", (None, None, "host:first", "g1"))]:
            seq = conn.execute("""INSERT INTO v2_thread_events(thread_id,operation,actor,created_at)
                VALUES (?,?,'daemon',?)""", (identity, operation, tags.timestamp())).lastrowid
            conn.execute("INSERT INTO v2_thread_lead_events VALUES (?,?,?,?,?)", (seq, *detail))
            conn.row_factory = sqlite3.Row
            tags.ensure_entry(conn, tags.resolve(conn, "thread_event", str(seq)))
        before = [tuple(r) for r in conn.execute("SELECT * FROM v2_thread_lead_events ORDER BY sequence")]

    async def read(h):
        for rebuild in (False, True):
            if rebuild:
                def discard_index(conn):
                    with conn:
                        conn.execute("DELETE FROM v2_thread_entries")
                await h.store.submit(discard_index)
                assert (await h.ledger.request("rebuild", {}, OPERATOR))["counts"]["thread_event"] == 6
            shown = await command(h, "show", identity)
            listed, = (await command(h, "list", state="open"))["threads"]
            for row in (shown, listed):
                assert (row["thread_id"], row["title"], row["state"]) == (identity, "Last title", "open")
            events = sorted(await timeline(h, identity), key=lambda r: r["pointer"]["sequence"])
            assert [r["detail"] for r in events] == [
                "opened", "renamed", "parked", "reopened", "lead_set", "lead_cleared"]
            assert await h.store.submit(lambda c: [tuple(r) for r in c.execute(
                "SELECT * FROM v2_thread_lead_events ORDER BY sequence")]) == before
    run(tmp_path, read)
