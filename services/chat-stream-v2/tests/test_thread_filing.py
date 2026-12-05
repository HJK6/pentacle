"""Filing consumes bounded source pages and uses the proven input occurrence."""
import json

import pytest

from test_assistant_owed import ROOT, run

START = "2026-01-01T00:00:00Z"
LANDING = "2026-01-02T00:00:00Z"


def insert_receipt(conn, n, *, request=None, state="landed", trusted=1, meta=None, at=LANDING):
    identity = request or f"request-{n}"
    conn.execute("""INSERT INTO v2_send_receipts (
        rowid,to_stream_id,request_id,receipt_id,state,content_kind,delivery,created_at,
        actor_trusted,actor_stream_id,display_text,meta_json
    ) VALUES (?,?,?,?,?,'text',?,?,?,?,?,?)""", (
        n, ROOT, identity, "receipt-" + identity, state, state, at, trusted,
        "operator:fixture", "A direct question", json.dumps(meta or {}),
    ))


def add_event(conn, kind, when, transcript="fixture-transcript", **raw):
    return conn.execute("""INSERT INTO session_event_tail (
        stream_id,session_created_at,event_key,event_json,event_ts,recorded_at
    ) VALUES (?,?,?,?,?,?)""", (
        ROOT, "session-birth", str(conn.execute("SELECT count(*) FROM session_event_tail").fetchone()[0]),
        json.dumps({"kind": kind, "text": kind, "raw": {"source_session_identity": transcript, **raw}}),
        when, 0.0,
    )).lastrowid


def initialize_start(conn):
    import thread_tags
    thread_tags.set_setting(conn, thread_tags.FILING, "on")
    conn.execute("UPDATE v2_thread_filing_state SET happened_at=? WHERE source='started'", (START,))


def test_mixed_receipts_use_raw_row_budget(tmp_path):
    async def body(h):
        import thread_filing
        def seed(conn):
            with conn:
                initialize_start(conn)
                for n in range(1, 402):
                    insert_receipt(conn, n, trusted=(n % 2))
        await h.store.submit(seed)
        filing = thread_filing.Filing(h.store, h.composite)
        for position, raw_count, filed_count in [(200, 200, 100), (400, 200, 200), (401, 1, 201), (401, 0, 201)]:
            report = await filing.tick()
            assert report["receipts"] == raw_count
            state = await h.store.submit(lambda c: (
                c.execute("SELECT position FROM v2_thread_filing_state WHERE source='receipts'").fetchone()[0],
                c.execute("SELECT count(*) FROM v2_thread_entries WHERE entry_kind='direct_message'").fetchone()[0]))
            assert state == (position, filed_count)
    run(tmp_path, body)


@pytest.mark.parametrize("proof_row,reply_time,should_file", [
    ("accepted", "2026-01-01T23:59:30Z", True),
    ("late", "2026-01-02T02:00:00Z", True),
    ("accepted", "2026-01-03T01:00:00Z", False),
])
def test_reply_anchors_to_proof_even_when_first_landing_follows_reply(tmp_path, proof_row, reply_time, should_file):
    async def body(h):
        from datetime import datetime
        import thread_filing
        def seed(conn):
            with conn:
                initialize_start(conn)
                marker = {"transport": "codex-rollout", "phase": "final_answer"}
                add_event(conn, "ASSIST_TEXT", "2026-01-01T23:49:00Z", **marker)
                anchor = add_event(conn, "USER", "2026-01-01T23:50:00Z")
                add_event(conn, "ASSIST_TEXT", "2026-01-01T23:55:00Z", transcript="other", **marker)
                add_event(conn, "ASSIST_TEXT", "2026-01-01T23:58:00Z", is_sidechain=True, **marker)
                final = add_event(conn, "ASSIST_TEXT", reply_time, **marker)
                proof = {"_input_proof": {"proof_event_id": anchor,
                                          "proof_session_created_at": "session-birth"}}
                insert_receipt(conn, 1, request="input", state="accepted", meta=proof if proof_row == "accepted" else None)
                insert_receipt(conn, 2, request="input")
                return final, proof
        final, proof = await h.store.submit(seed)
        filing = thread_filing.Filing(h.store, h.composite)
        if proof_row == "late":
            await filing.tick(now=datetime.fromisoformat("2026-01-02T01:00:00Z"))
            def late(conn):
                with conn:
                    insert_receipt(conn, 3, request="input", state="accepted", meta=proof)
            await h.store.submit(late)
        await filing.tick(now=datetime.fromisoformat("2026-01-03T06:00:00Z"))
        ids = await h.store.submit(lambda c: [r[0] for r in c.execute(
            "SELECT subject_id FROM v2_thread_entries WHERE entry_kind='direct_reply'")])
        assert ids == ([str(final)] if should_file else [])
    run(tmp_path, body)


def insert_lane_event(conn, identity, *, lane="wl-example", status="completed", prior="in_progress",
                      happened=LANDING, operation="item_change", update_kind=None, publication=None):
    payload = {"spec_id": "spec_example__one", "prior": {"status": prior},
               "next": {"status": status, "status_line": "  Done   after review  "}}
    conn.execute("""INSERT INTO v2_work_lane_events(event_id,lane_id,stream_id,operation,source_id,payload_json,
        payload_digest,created_at,update_kind,publication_event_id) VALUES (?,?,'fixture:assistant',?,?,?,'fixture',?,?,?)""",
        (identity, lane, operation, identity, json.dumps(payload), happened, update_kind, publication))


def test_filing_sources_are_isolated_paused_and_resumable(tmp_path, monkeypatch):
    async def body(h):
        import thread_filing
        import thread_tags as tags
        from test_thread_brief import GOAL, LANE, OPERATOR, seed_brief
        from thread_ledger import Ledger
        from outbound_notices import OutboundNoticeQueue
        await h.store.submit(seed_brief)
        ledger = Ledger(h.store, h.composite)
        def seed(conn):
            with conn:
                initialize_start(conn)
                tags.set_setting(conn, tags.FILING, "off")
                insert_receipt(conn, 1, request="older", at="2025-12-31T23:59:00Z")
                for index in (2, 3, 4):
                    insert_receipt(conn, index, request="same-request")
                insert_lane_event(conn, "completed")
                insert_lane_event(conn, "completed-again", prior="completed")
                insert_lane_event(conn, "too-early", happened="2025-12-31T23:59:00Z")
                update = {"lane_id": LANE, "summary": "  A\t lane    update " + "🌱" * 200,
                          "kind": "milestone", "source": {"id": "lane-event"}, "update_id": "lane-update"}
                conn.execute("""INSERT INTO v2_assistant_composite_publications
                    (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,publish_kind,event_id,created_at)
                    VALUES ('lane-update','fixture:assistant','fixture',?,'','lane_update',11,?)""",
                             (json.dumps({"lane_update": update}), LANDING))
                insert_lane_event(conn, "lane-event", operation="update", update_kind="milestone", publication=11)
        await h.store.submit(seed)
        queue = OutboundNoticeQueue(h.store)
        queue.thread_filing = thread_filing.Filing(h.store, h.composite)
        await queue.drain_once()
        paused = await ledger.request("timeline", {"lane": LANE}, OPERATOR)
        assert paused["paused"] and paused["entries"] == []
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        native = thread_filing.read_page
        def fail_once(conn, source, position):
            if source == "lane_events":
                raise RuntimeError("fixture source interruption")
            return native(conn, source, position)
        with monkeypatch.context() as patch:
            patch.setattr(thread_filing, "read_page", fail_once)
            await queue.drain_once()
        partial = await ledger.request("timeline", {"lane": LANE}, OPERATOR)
        assert [row["entry_kind"] for row in partial["entries"]] == ["lane_update"]
        row = partial["entries"][0]
        assert row["opening_words"] == ("A lane update " + "🌱" * 200)[:160]
        assert row["pointer"] == {"publication_key": "lane-update", "lane_event_id": "lane-event"}
        assert row["detail"] == "milestone" and partial["reached"]["lane_events"] is None
        await queue.drain_once()
        result = await ledger.request("timeline", {"goal": GOAL}, OPERATOR)
        assert [row["subject_id"] for row in result["entries"]] == ["completed"]
        assert result["entries"][0]["opening_words"] == "Done after review"
        result = await ledger.request("timeline", {"stream": ROOT}, OPERATOR)
        assert [row["subject_id"] for row in result["entries"]] == ["same-request"]
    run(tmp_path, body)


def test_rowid_pages_preserve_same_time_boundaries_and_range_plans(tmp_path):
    async def body(h):
        import thread_filing
        from retention import history_union_sql
        def seed(conn):
            with conn:
                initialize_start(conn)
                for n in range(401):
                    insert_lane_event(conn, str(n))
                for source in thread_filing.SOURCES:
                    sql = thread_filing.page_query(source)
                    if source == "receipts":
                        union = history_union_sql(conn, "v2_send_receipts", "receipt_archive")
                        sql = "WITH v2_send_receipts_page AS NOT MATERIALIZED (" + union + ") " + sql.replace(
                            "FROM v2_send_receipts", "FROM v2_send_receipts_page")
                    query = "EXPLAIN QUERY PLAN " + sql
                    operations = [r[3] for r in conn.execute(query, (0, 200))]
                    assert not any("SCAN" in op or "TEMP B-TREE" in op for op in operations), operations
                    assert any("SEARCH" in op for op in operations), operations
        await h.store.submit(seed)
        filing = thread_filing.Filing(h.store, h.composite)
        for expected, total in ((200, 200), (200, 400), (1, 401), (0, 401)):
            assert (await filing.tick())["lane_events"] == expected
            assert await h.store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_thread_entries WHERE entry_kind='spec_completion'").fetchone()[0]) == total
    run(tmp_path, body)
