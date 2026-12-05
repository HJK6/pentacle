"""Rebuild preserves source identities and rollback waits on each instruction."""
import json

from test_assistant_owed import ASSISTANT, ROOT, reply, run
from test_thread_publish_tags import require_tags


def test_rebuild_keeps_tags_and_filing_state(tmp_path):
    async def body(h):
        from thread_ledger import Ledger
        route = await h.route("input")
        await h.composite.publish(reply(h, route, tags=["none"]), actor_stream_id=ROOT)
        ledger = Ledger(h.store, h.composite)
        def rows(conn, table):
            return [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]
        before = [await h.store.submit(lambda c: rows(c, table))
                  for table in ("v2_thread_tags", "v2_thread_entries", "v2_thread_filing_state")]
        result = await ledger.request("rebuild", {}, {
            "operator_authenticated": True, "operator_principal": "operator:fixture"})
        assert result["counts"] == {"publication": 1, "operator_message": 1}
        after = [await h.store.submit(lambda c: rows(c, table))
                 for table in ("v2_thread_tags", "v2_thread_entries", "v2_thread_filing_state")]
        assert after[0] == before[0]
        assert after[2] == before[2]
        assert sorted(row[:-1] for row in after[1]) == sorted(row[:-1] for row in before[1])
    run(tmp_path, body)


def test_dispatch_and_pending_notice_are_independent(tmp_path):
    async def body(h):
        from store_routing import _insert_outbound_notice_conn
        from thread_ledger import rollback_wait
        from thread_tags import TAG_ARGUMENT
        await require_tags(h)
        route = await h.route("input")
        dispatch = route["dispatch_id"]
        assert "--tag" in json.loads(route["route_json"])["direct_envelope"]["publish_command"]
        def pending(conn):
            return rollback_wait(conn)
        def create(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET delivery_state='intent' WHERE dispatch_id=?",
                             (dispatch,))
                _insert_outbound_notice_conn(conn, notice_id="dispatch_no_reply:" + dispatch,
                    kind="dispatch_no_reply", dedupe_key=dispatch, recipient_stream_id=ROOT,
                    tell_id="notice", body="No reply.\nFinal: agent-orch assistant publish" + TAG_ARGUMENT)
        await h.store.submit(create)
        assert await h.store.submit(pending) == {
            "dispatches": [dispatch], "notices": ["dispatch_no_reply:" + dispatch]}
        await h.composite.publish(reply(h, route, tags=["none"]), actor_stream_id=ROOT)
        assert await h.store.submit(pending) == {
            "dispatches": [], "notices": ["dispatch_no_reply:" + dispatch]}
        def deliver(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET delivered_at=created_at WHERE kind='dispatch_no_reply'")
        await h.store.submit(deliver)
        assert await h.store.submit(pending) == {"dispatches": [], "notices": []}
    run(tmp_path, body)


def test_missing_source_rebuild_fallback_and_failed_read_are_atomic(tmp_path, monkeypatch):
    async def body(h):
        from retention import RetentionError
        from test_thread_brief import OPERATOR
        from thread_ledger import Ledger
        import thread_tags as tags
        route = await h.route("input")
        pub = await h.composite.publish(reply(h, route, tags=["goal:epic_example"]), actor_stream_id=ROOT)
        ledger = Ledger(h.store, h.composite)
        args = {"goal": "epic_example"}
        def remove(conn):
            with conn:
                conn.execute("DELETE FROM v2_assistant_composite_publications WHERE publication_key=?",
                             (pub["publication_key"],))
        await h.store.submit(remove)
        expected = (await ledger.request("timeline", args, OPERATOR))["entries"]
        def unavailable(_):
            raise RetentionError("fixture unavailable")
        with monkeypatch.context() as patch:
            patch.setattr(tags, "archived_event_table", unavailable)
            import pytest
            with pytest.raises(ValueError, match="thread_rebuild_source_unavailable"):
                await ledger.request("rebuild", {}, OPERATOR)
        assert (await ledger.request("timeline", args, OPERATOR))["entries"] == expected
        assert (await ledger.request("rebuild", {}, OPERATOR))["missing"] == {"publication": 1}
        row = next(row for row in (await ledger.request("timeline", args, OPERATOR))["entries"]
                   if row["entry_kind"] == "publication")
        original = next(row for row in expected if row["entry_kind"] == "publication")
        assert row == original | {"source_missing": True, "written_at": row["written_at"]}
        def empty(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_entries")
        await h.store.submit(empty)
        await ledger.request("rebuild", {}, OPERATOR)
        row = next(row for row in (await ledger.request("timeline", args, OPERATOR))["entries"]
                   if row["entry_kind"] == "publication")
        assert row["opening_words"] == "" and row["source_missing"]
        tag_rows = (await ledger.request("tags", {"subject": "publication:" + pub["publication_key"]},
                                         OPERATOR))["episodes"]
        assert row["happened_at"] == tag_rows[0]["set_at"]
        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["categories"]["missing_source"]["by_kind"] == {"publication": 1}
        assert audit["categories"]["unknown_target"]["total"] == 2
    run(tmp_path, body)


def test_retained_only_sources_resolve_and_rebuild(tmp_path):
    async def body(h):
        import sqlite3
        from retention import EventSchema, ensure_archive_table, initialize_history_pair
        from test_thread_brief import OPERATOR
        from test_thread_filing import add_event, insert_receipt, LANDING
        from thread_ledger import Ledger
        route = await h.route("input")
        def move(conn):
            with conn:
                insert_receipt(conn, 11, request="receipt")
                event_id = add_event(conn, "ASSIST_TEXT", LANDING, transport="codex-rollout", phase="final_answer")
            initialize_history_pair(conn)
            conn.commit()
            event_table = EventSchema(conn)
            ensure_archive_table(conn.history_archive_path, event_table.create_sql, event_table.table)
            with sqlite3.connect(conn.history_archive_path) as archive:
                for table, query, params in (
                    ("v2_assistant_composite_routes", "WHERE route_id=?", (route["route_id"],)),
                    ("v2_send_receipts", "WHERE rowid=?", (11,)),
                    ("session_event_tail", "WHERE event_id=?", (event_id,)),
                ):
                    prefix = "rowid AS receipt_rowid," if table == "v2_send_receipts" else ""
                    row = conn.execute(f"SELECT {prefix}* FROM {table} " + query, params).fetchone()
                    columns = ",".join(row.keys())
                    marks = ",".join("?" for _ in row)
                    archive.execute(f"INSERT INTO {table}({columns}) VALUES ({marks})", tuple(row))
            with conn:
                conn.execute("DELETE FROM v2_assistant_composite_routes WHERE route_id=?", (route["route_id"],))
                conn.execute("DELETE FROM v2_send_receipts WHERE rowid=11")
                conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (event_id,))
            return event_id
        event_id = await h.store.submit(move)
        ledger = Ledger(h.store, h.composite)
        subjects = ["operator_message:input", "direct_message:receipt", "direct_reply:" + str(event_id)]
        for subject in subjects:
            assert (await ledger.request("tag.add", {"subject": subject, "tag": "goal:epic_example"},
                                         OPERATOR))["episode"]["origin"] == "correction"
        await ledger.request("rebuild", {}, OPERATOR)
        rows = (await ledger.request("timeline", {"goal": "epic_example"}, OPERATOR))["entries"]
        assert all(row["opening_words"] and not row["source_missing"] for row in rows)
        assert {f"{row['subject_kind']}:{row['subject_id']}" for row in rows} == set(subjects)
    run(tmp_path, body)


def test_rebuild_readers_keep_existing_snapshot_and_late_entry(tmp_path, monkeypatch):
    async def body(h):
        import asyncio
        import threading
        from test_thread_brief import OPERATOR
        import thread_ledger
        ledger = thread_ledger.Ledger(h.store, h.composite)
        target = {"goal": "epic_example"}
        first = await h.route("first")
        await h.composite.publish(reply(h, first, tags=["goal:epic_example"]), actor_stream_id=ROOT)
        ready, release = threading.Event(), threading.Event()
        native = thread_ledger._rebuild_rows
        def staging(conn, cutoff):
            rows = native(conn, cutoff)
            ready.set()
            assert release.wait(timeout=5), "fixture never released candidate swap"
            return rows
        monkeypatch.setattr(thread_ledger, "_rebuild_rows", staging)
        task = asyncio.create_task(ledger.request("rebuild", {}, OPERATOR))
        try:
            assert await asyncio.to_thread(ready.wait, 3)
            during = (await ledger.request("timeline", target, OPERATOR))["entries"]
            assert len(during) == 2
            late = await h.route("late")
            msg = reply(h, late, tags=["goal:epic_example"])
            msg["message"] = "Later publication"
            await h.composite.publish(msg, actor_stream_id=ROOT)
        finally:
            release.set()
            counts = (await task)["counts"]
        assert counts == {"operator_message": 2, "publication": 2}
        after = (await ledger.request("timeline", target, OPERATOR))["entries"]
        assert any(row["subject_id"] == "late" for row in after)
    run(tmp_path, body)
