"""Rebuild preserves source identities and rollback waits on each instruction."""
import json

from test_assistant_owed import ASSISTANT, ROOT, reply
from test_thread_publish_tags import run
from test_thread_publish_tags import require_tags


def test_rebuild_keeps_tags_and_filing_state(tmp_path):
    from test_thread_brief import OPERATOR

    async def body(h):
        ledger = h.ledger
        route = await h.route("input")
        await h.composite.publish(reply(h, route, tags=["none"], none_reason="A documentation lane is missing"),
                                  actor_stream_id=ROOT)
        issue = await h.route("issue")
        await h.composite.publish(reply(h, issue, tags=["issue"]), actor_stream_id=ROOT)
        def rows(conn, table):
            return [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]
        before = [await h.store.submit(lambda c: rows(c, table))
                  for table in ("v2_thread_tags", "v2_thread_entries", "v2_thread_filing_state")]
        result = await ledger.request("rebuild", {}, OPERATOR)
        assert result["counts"] == {"publication": 2, "operator_message": 2}
        after = [await h.store.submit(lambda c: rows(c, table))
                 for table in ("v2_thread_tags", "v2_thread_entries", "v2_thread_filing_state")]
        assert after[0] == before[0]
        assert after[2] == before[2]
        assert sorted(row[:-1] for row in after[1]) == sorted(row[:-1] for row in before[1])
    run(tmp_path, body)


def test_answer_cancels_only_the_covered_pending_notice(tmp_path):
    async def body(h):
        from store_routing import _insert_outbound_notice_conn
        from thread_ledger import rollback_wait
        from thread_tags import tag_argument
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
                    tell_id="notice", body="No reply.\nFinal: agent-orch assistant publish" + tag_argument(conn))
                _insert_outbound_notice_conn(conn, notice_id="dispatch_no_reply:unrelated",
                    kind="dispatch_no_reply", dedupe_key="unrelated", recipient_stream_id=ROOT,
                    tell_id="other-notice", body="No reply.\nFinal: agent-orch assistant publish" + tag_argument(conn))
        await h.store.submit(create)
        assert await h.store.submit(pending) == {
            "dispatches": [dispatch], "notices": sorted(["dispatch_no_reply:" + dispatch, "dispatch_no_reply:unrelated"])}
        await h.composite.publish(reply(h, route, tags=["none"], none_reason="No target in this fixture"), actor_stream_id=ROOT)
        assert await h.store.submit(pending) == {
            "dispatches": [], "notices": ["dispatch_no_reply:unrelated"]}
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
        import thread_tags as tags
        route = await h.route("input")
        pub = await h.composite.publish(reply(h, route, tags=["goal:epic_example"]), actor_stream_id=ROOT)
        ledger = h.ledger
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
        ledger = h.ledger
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
        ledger = h.ledger
        target = {"goal": "epic_example"}
        first = await h.route("first")
        await h.composite.publish(reply(h, first, tags=["goal:epic_example"]), actor_stream_id=ROOT)
        ready, release = threading.Event(), threading.Event()
        native = thread_ledger._rebuild_rows
        def staging(conn, cutoff, after, **kwargs):
            rows = native(conn, cutoff, after, **kwargs)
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


def test_delivered_notice_keeps_dispatch_open_and_cancellation_closes_only_notice(tmp_path):
    async def body(h):
        from store_routing import _insert_outbound_notice_conn
        from thread_ledger import rollback_wait
        from thread_tags import tag_argument
        await require_tags(h)
        route = await h.route("notified")
        dispatch = route["dispatch_id"]
        notice = "dispatch_no_reply:" + dispatch
        def queued(conn):
            with conn:
                _insert_outbound_notice_conn(conn, notice_id=notice, kind="dispatch_no_reply",
                    dedupe_key=notice, recipient_stream_id=ROOT, tell_id=notice,
                    body="No reply\nFinal: agent-orch assistant publish" + tag_argument(conn))
                conn.execute("UPDATE v2_outbound_notices SET delivered_at=created_at WHERE notice_id=?", (notice,))
                assert rollback_wait(conn) == {"dispatches": [dispatch], "notices": []}
                conn.execute("UPDATE v2_outbound_notices SET delivered_at=NULL,terminal_at=created_at WHERE notice_id=?",
                             (notice,))
                assert rollback_wait(conn) == {"dispatches": [dispatch], "notices": []}
        await h.store.submit(queued)
        await h.composite.publish(reply(h, route, tags=["none"], none_reason="No target in this fixture"), actor_stream_id=ROOT)
        assert await h.store.submit(rollback_wait) == {"dispatches": [], "notices": []}
    run(tmp_path, body)


def test_rebuild_matches_full_snapshot_and_ignores_unreached_source(tmp_path):
    async def body(h):
        from test_thread_brief import GOAL, LANE, OPERATOR, seed_brief
        from test_thread_filing import insert_lane_event, initialize_start, LANDING
        import thread_filing
        await h.store.submit(seed_brief)
        ledger = h.ledger
        route = await h.route("earlier")
        await h.composite.publish(reply(h, route, tags=["goal:" + GOAL]), actor_stream_id=ROOT)
        subject = {"subject": "operator_message:earlier"}
        await ledger.request("tag.add", subject | {"tag": "lane:" + LANE}, OPERATOR)
        await ledger.request("tag.remove", subject | {"tag": "goal:" + GOAL}, OPERATOR)
        def seed(conn):
            with conn:
                initialize_start(conn)
                update = {"lane_id": LANE, "summary": "Stored lane summary", "kind": "milestone",
                          "source": {"id": "filed-lane-event"}, "update_id": "filed-lane-update"}
                conn.execute("""INSERT INTO v2_assistant_composite_publications
                    (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,publish_kind,event_id,created_at)
                    VALUES ('filed-lane-update','fixture:assistant','fixture',?,'','lane_update',700,?)""",
                             (json.dumps({"lane_update": update}), LANDING))
                insert_lane_event(conn, "filed-lane-event", operation="update", publication=700)
        await h.store.submit(seed)
        await thread_filing.ThreadLedgerFiling(h.ledger).tick()
        def next_row(conn):
            with conn:
                insert_lane_event(conn, "unreached")
        await h.store.submit(next_row)
        def snapshot(conn):
            values = [list(map(tuple, conn.execute(f"SELECT * FROM {table} ORDER BY 1,2,3")))
                      for table in ("v2_thread_entries", "v2_thread_tags", "v2_thread_filing_state")]
            values[0] = [row[:-1] for row in values[0]]
            return values
        before = await h.store.submit(snapshot)
        rebuilt = await ledger.request("rebuild", {}, OPERATOR)
        assert rebuilt["counts"] == {"lane_update": 1, "operator_message": 1, "publication": 1}
        assert await h.store.submit(snapshot) == before
        visible = (await ledger.request("timeline", {"lane": LANE}, OPERATOR))["entries"]
        assert {row["subject_id"] for row in visible} == {"earlier", "publish:" + route["dispatch_id"], "filed-lane-update"}
        filtered = (await ledger.request("timeline", {"lane": LANE, "kind": "lane_update"}, OPERATOR))["entries"]
        assert [row["detail"] for row in filtered] == ["milestone"]
    run(tmp_path, body)


def test_rebuild_keeps_missing_never_tagged_route(tmp_path):
    from test_thread_brief import OPERATOR
    from test_thread_filing import enable_event_filing, filed_entries
    from thread_filing import ThreadLedgerFiling

    async def body(h):
        await h.store.submit(enable_event_filing)
        route = await h.route("lost-route")
        await ThreadLedgerFiling(h.ledger).tick()
        read = lambda c: filed_entries(c, "operator_message")
        before = (await h.store.read_feature(read))["lost-route"]
        def remove(conn):
            with conn:
                conn.execute("DELETE FROM v2_assistant_composite_routes WHERE route_id=?", (route["route_id"],))
        await h.store.submit(remove)
        rebuilt = await h.ledger.request("rebuild", {}, OPERATOR)
        assert rebuilt["missing"] == {"operator_message": 1}
        after = (await h.store.read_feature(read))["lost-route"]
        assert dict(before, source_missing=1, written_at=after["written_at"]) == after
        audit = await h.ledger.request("audit", {}, OPERATOR)
        assert audit["categories"]["never_tagged"]["by_kind"] == {"operator_message": 1}
        assert audit["categories"]["missing_source"]["by_kind"] == {"operator_message": 1}
    run(tmp_path, body)


def test_rebuild_resolves_events_and_refuses_unavailable_questions(tmp_path):
    import pytest
    from test_thread_brief import MEMBER, OPERATOR, seed_brief
    from test_thread_filing import ruling_audit, run_with_questions, seed_question, seed_ruling
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        await h.store.submit(seed_brief)
        seed_question(db, "rebuild-card", spec=MEMBER, state="answered", answer={"text": "Recorded decision"})
        def insert_ruling(conn):
            with conn:
                seed_ruling(conn, "rebuild-verdict", spec=MEMBER)
                ruling_audit(conn, "rebuild-verdict", verdict="approve")
        await h.store.submit(insert_ruling)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        await filing.tick()

        def snapshot(conn):
            tables = ("v2_thread_entries", "v2_thread_tags", "v2_thread_filing_state")
            return [sorted(tuple(row) for row in conn.execute("SELECT * FROM " + table)) for table in tables]

        entries, episodes, positions = await h.store.read_feature(snapshot)
        assert [row[0] for row in entries] == ["answer", "question", "ruling"]
        result = await h.ledger.request("rebuild", {}, OPERATOR)
        assert result["counts"] == {"answer": 1, "question": 1, "ruling": 1}
        assert result["missing"] == {}
        rebuilt = await h.store.read_feature(snapshot)
        assert [row[:-1] for row in rebuilt[0]] == [row[:-1] for row in entries]
        assert rebuilt[1:] == [episodes, positions]
        h.ledger.questions_path = str(tmp_path / "unavailable.db")
        with pytest.raises(ValueError, match="thread_rebuild_source_unavailable"):
            await h.ledger.request("rebuild", {}, OPERATOR)
        assert await h.store.read_feature(snapshot) == rebuilt
    run_with_questions(tmp_path, body)


def test_audit_counts_reached_never_tagged_messages(tmp_path, monkeypatch):
    import thread_tags
    from test_assistant_owed import ASSISTANT, ROOT, reply
    from test_thread_brief import OPERATOR
    from test_thread_filing import LANDING, enable_event_filing, filed_entries
    from thread_filing import ThreadLedgerFiling

    async def body(h):
        await h.store.submit(enable_event_filing)
        route = await h.route("untagged-route")
        native = thread_tags.validate_publication_tags
        with monkeypatch.context() as patch:
            # A publication saved before tagging was required carries no tags.
            patch.setattr(thread_tags, "validate_publication_tags", lambda *a, **k: native(*a, **k | {"required": False}))
            await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        old_key = "publish:" + route["dispatch_id"]
        other_stream = "fixture:secondary-composite"
        await h.store.ensure_assistant_composite_projection(stream_id=other_stream)
        await h.store.admit_assistant_composite_input(
            stream_id=other_stream, input_identity="other-route", input_request_id="other-route", body="Separate chat",
            attachments=[], reply_to_message_id=None, reply_to_question_id=None, actor_stream_id="operator:fixture")

        def seed_upgrade(conn):
            with conn:
                conn.execute("""INSERT INTO v2_thread_filing_state(source,position,happened_at)
                    SELECT 'publications',rowid,created_at FROM v2_assistant_composite_publications
                    WHERE publication_key=?""", (old_key,))
        await h.store.submit(seed_upgrade)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        assert not await h.store.read_feature(lambda c: filed_entries(c, "publication"))
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "operator_message"))) == {"untagged-route"}

        def add_publications(conn, keys):
            event_id = conn.execute("SELECT event_id FROM v2_assistant_composite_publications "
                                    "WHERE publication_key=?", (old_key,)).fetchone()[0]
            with conn:
                conn.executemany("""INSERT INTO v2_assistant_composite_publications
                    (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,
                     event_id,created_at,merged_into_event_id)
                    VALUES (?,?,'digest','{"message":"New filing sample"}','dispatch',?,?,?)""",
                                 ((key, other_stream if key == "other-publication" else ASSISTANT,
                                   event_id, happened, event_id if hidden else None)
                                  for key, happened, hidden in keys))

        sample = {f"publication-{i:03}" for i in range(51)}
        await h.store.submit(lambda c: add_publications(c, [
            ("hidden", LANDING, True), ("before-enable", "2025-12-31T23:59:59.999999Z", False),
            ("other-publication", LANDING, False),
            *[(key, LANDING, False) for key in sorted(sample)],
        ]))
        await filing.tick()
        await h.store.submit(lambda c: add_publications(c, [("not-reached", LANDING, False)]))

        def truth(conn):
            def rows(table):
                return list(map(tuple, conn.execute(f"SELECT * FROM {table} ORDER BY 1,2,3")))
            return rows("v2_thread_tags"), rows("v2_thread_filing_state")

        preserved = await h.store.read_feature(truth)
        await h.ledger.request("rebuild", {}, OPERATOR)
        assert await h.store.read_feature(truth) == preserved
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "publication"))) == sample | {old_key}
        audit = await h.ledger.request("audit", {}, OPERATOR)
        category = audit["categories"]["never_tagged"]
        assert category["by_kind"] == {"operator_message": 1, "publication": 52}
        assert category["total"] == 53 and len(category["examples"]) == 50
        example_ids = [example["subject_id"] for example in category["examples"]]
        assert example_ids[:2] == [old_key, "untagged-route"]
        assert "never_tagged 53 (operator_message 1, publication 52)" in audit["text"]

        for kind, keys in (("operator_message", {"untagged-route"}), ("publication", sample | {old_key})):
            for key in keys:
                await h.ledger.request("tag.add", {"subject": f"{kind}:{key}", "tag": "none",
                                                  "none_reason": "No work lane applies"}, OPERATOR)
        audit = await h.ledger.request("audit", {}, OPERATOR)
        assert audit["categories"]["never_tagged"] == {"total": 0, "by_kind": {}, "examples": []}
        assert "never_tagged 0" in audit["text"]
    run(tmp_path, body)
