"""Filing consumes bounded source pages and uses the proven input occurrence."""
import json

import pytest

from test_assistant_owed import ROOT, run as run_owed
from test_thread_publish_tags import prepare_ledger, run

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


def add_event(conn, kind, when, transcript="fixture-transcript", *, stream=ROOT, birth="session-birth", **raw):
    return conn.execute("""INSERT INTO session_event_tail (
        stream_id,session_created_at,event_key,event_json,event_ts,recorded_at
    ) VALUES (?,?,?,?,?,?)""", (
        stream, birth, str(conn.execute("SELECT count(*) FROM session_event_tail").fetchone()[0]),
        json.dumps({"kind": kind, "text": kind, "raw": {"source_session_identity": transcript, **raw}}),
        when, 0.0,
    )).lastrowid


def initialize_start(conn):
    conn.execute("UPDATE v2_thread_filing_state SET happened_at=? WHERE source='started'", (START,))


def test_mixed_receipts_use_raw_row_budget(tmp_path, monkeypatch):
    async def body(h):
        import thread_filing
        raw_pages = []
        read_page = thread_filing.read_page

        def record_page(conn, source, position, **options):
            rows = read_page(conn, source, position, **options)
            if source == "receipts":
                raw_pages.append([row["filing_rowid"] for row in rows])
            return rows

        monkeypatch.setattr(thread_filing, "read_page", record_page)

        def seed(conn):
            with conn:
                initialize_start(conn)
                for n in range(1, 402):
                    insert_receipt(conn, n, trusted=(n % 2))
        await h.store.submit(seed)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        previous = 0
        for position, filed_count in [(200, 100), (400, 200), (401, 201), (401, 201)]:
            raw_pages.clear()
            report = await filing.tick()
            expected = list(range(previous + 1, position + 1))
            assert raw_pages == ([expected[:1], expected] if expected else [[]])
            assert report["receipts"] == len(expected)
            state = await h.store.submit(lambda c: (
                c.execute("SELECT position FROM v2_thread_filing_state WHERE source='receipts'").fetchone()[0],
                c.execute("SELECT count(*) FROM v2_thread_entries WHERE entry_kind='direct_message'").fetchone()[0]))
            assert state == (position, filed_count)
            previous = position
    run(tmp_path, body)


@pytest.mark.parametrize("proof_row,reply_time,should_file", [
    ("accepted", "2026-01-01T23:59:30Z", True),
    ("accepted", "2026-01-02T02:00:00Z", True),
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
                watermark = add_event(conn, "USER", "2026-01-01T23:48:00Z")
                add_event(conn, "ASSIST_TEXT", "2026-01-01T23:49:00Z", **marker)
                anchor = add_event(conn, "USER", "2026-01-01T23:50:00Z")
                add_event(conn, "ASSIST_TEXT", "2026-01-01T23:55:00Z", transcript="other", **marker)
                add_event(conn, "ASSIST_TEXT", "2026-01-01T23:58:00Z", is_sidechain=True, **marker)
                add_event(conn, "ASSIST_TEXT", "2026-01-01T23:59:00Z", transport="codex-rollout")
                final = add_event(conn, "ASSIST_TEXT", reply_time, **marker)
                proof = {"_input_proof": {"proof_event_id": anchor,
                                          "proof_session_created_at": "session-birth",
                                          "proof_watermark": watermark}}
                insert_receipt(conn, 1, request="input", state="accepted", meta=proof if proof_row == "accepted" else None)
                insert_receipt(conn, 2, request="input")
                return final, proof
        final, proof = await h.store.submit(seed)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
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


def test_filing_sources_are_isolated_and_resumable(tmp_path, monkeypatch):
    async def body(h):
        import thread_filing
        import thread_tags as tags
        from test_thread_brief import GOAL, LANE, OPERATOR, seed_brief
        from outbound_notices import OutboundNoticeQueue
        await h.store.submit(seed_brief)
        ledger = h.ledger
        def seed(conn):
            with conn:
                initialize_start(conn)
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
        queue.thread_filing = thread_filing.ThreadLedgerFiling(h.ledger)
        native = thread_filing.read_page
        def fail_once(conn, source, position, **kwargs):
            if source == "lane_events":
                raise RuntimeError("fixture source interruption")
            return native(conn, source, position, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(thread_filing, "read_page", fail_once)
            await queue.drain_once()
            from test_assistant_owed import reply
            route = await h.route("publish-while-source-fails")
            receipt = await h.composite.publish(reply(h, route, tags=["none"], none_reason="No work lane applies"),
                                                actor_stream_id=ROOT)
            assert receipt["tags"] == ["none"] and not receipt["duplicate"]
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
                for source in thread_filing.SOURCES.keys() - {"questions"}:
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
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        for expected, total in ((200, 200), (200, 400), (1, 401), (0, 401)):
            assert (await filing.tick())["lane_events"] == expected
            assert await h.store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_thread_entries WHERE entry_kind='spec_completion'").fetchone()[0]) == total
    run(tmp_path, body)


def test_direct_defaults_are_bound_at_filing_and_then_immutable(tmp_path):
    async def body(h):
        import thread_filing
        import thread_tags as tags
        from test_assistant_owed import ASSISTANT
        from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR, SIBLING, seed_brief
        await h.store.submit(seed_brief)
        specs = {
            "both": MEMBER,
            "goal-only": "spec_example__goal_only",
            "lane-only": "spec_example__no_goal",
            "unassigned": None,
            "unknown": "spec_example__unknown",
            "new-desk": MEMBER,
        }
        generations = {}
        for name, spec in specs.items():
            row = await h.store.open_session("fixture-root", name, provider="codex", assigned_spec_id=spec)
            generations[name] = row["session_generation"]
        def receipts(conn):
            with conn:
                initialize_start(conn)
                lane_only = json.dumps({"last_good": {"status": "backlog"}})
                goal_only = json.dumps({"last_good": {"_epic": "epic_no_lane"}})
                conn.executemany("INSERT INTO v2_work_item_observations VALUES (?,?)", [
                    (specs["goal-only"], goal_only), (specs["lane-only"], lane_only)])
                conn.execute("UPDATE v2_work_index_state SET state_json=json_set(state_json,"
                             "'$.goal_observations.epic_no_lane',json(?))",
                             (json.dumps({"quality": "fresh", "facts": {"title": "No lane"}}),))
                conn.execute("UPDATE v2_assistant_composite_lanes SET members_json=? WHERE lane_id=?",
                             (json.dumps([specs["lane-only"]]), LANE))
                conn.execute("UPDATE sessions SET spec_id=?,spec_ids=? WHERE session_name='unassigned'",
                             (MEMBER, json.dumps([MEMBER, "spec_example__two"])))
                for number, name in enumerate([*specs, "composite"], 1):
                    insert_receipt(conn, number, request=name)
                    stream = ASSISTANT if name == "composite" else f"fixture-root:{name}"
                    conn.execute("UPDATE v2_send_receipts SET to_stream_id=? WHERE rowid=?", (stream, number))
                conn.execute("""INSERT INTO v2_assistant_direct_binding(name,stream_id,generation,revision,updated_at)
                    VALUES ('assistant','fixture-root:new-desk',?,1,?)""", (generations["new-desk"], LANDING))
        await h.store.submit(receipts)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        await filing.tick()
        ledger = h.ledger
        expected = {
            "both": {("goal", GOAL), ("lane", LANE)},
            "goal-only": {("goal", "epic_no_lane")},
            "lane-only": {("lane", LANE)},
            "unassigned": {tags.NONE},
            "unknown": {tags.NONE},
            "new-desk": {tags.NONE},
        }
        for name, wanted in expected.items():
            episodes = (await ledger.request("tags", {"subject": "direct_message:" + name}, OPERATOR))["episodes"]
            assert {(row["target_kind"], row["target_id"]) for row in episodes} == wanted
            assert all(row["set_by"] == "daemon" and row["origin"] == "default" for row in episodes)
        assert (await ledger.request("timeline", {"stream": ASSISTANT}, OPERATOR))["entries"] == []
        prior = (await ledger.request("timeline", {"stream": "fixture-root:new-desk"}, OPERATOR))["entries"]
        def rebind(conn):
            with conn:
                conn.execute("DELETE FROM v2_assistant_direct_binding WHERE name='assistant'")
                conn.execute("UPDATE sessions SET assigned_spec_id='spec_example__two' WHERE session_name='both'")
                insert_receipt(conn, 8, request="both")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id='fixture-root:both' WHERE rowid=8")
        await h.store.submit(rebind)
        await filing.tick()
        for name, wanted in expected.items():
            episodes = (await ledger.request("tags", {"subject": "direct_message:" + name}, OPERATOR))["episodes"]
            assert {(row["target_kind"], row["target_id"]) for row in episodes} == wanted
        assert (await ledger.request("timeline", {"stream": "fixture-root:new-desk"}, OPERATOR))["entries"] == prior
    run(tmp_path, body)


def test_undeclared_final_never_unions_corrected_tags_and_audit_counts_expired_waits(tmp_path):
    async def body(h):
        from datetime import datetime
        import thread_filing
        from test_thread_brief import OPERATOR, seed_brief
        await h.store.submit(seed_brief)
        ledger = h.ledger
        def seed(conn):
            with conn:
                initialize_start(conn)
                uncompleted = add_event(conn, "USER", "2026-01-01T22:00:00Z", birth="old-session")
                first = add_event(conn, "USER", "2026-01-01T23:50:00Z")
                second = add_event(conn, "USER", "2026-01-01T23:51:00Z")
                def receipt(n, request, anchor, birth):
                    insert_receipt(conn, n, request=request, state="accepted", meta={"_input_proof": {
                        "proof_event_id": anchor, "proof_session_created_at": birth}})
                    insert_receipt(conn, n + 1, request=request)
                receipt(1, "first", first, "session-birth")
                receipt(3, "second", second, "session-birth")
                receipt(5, "old-session", uncompleted, "old-session")
                insert_receipt(conn, 7, request="unproved")
        await h.store.submit(seed)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        await filing.tick(now=datetime.fromisoformat("2026-01-02T01:00:00Z"))
        for request, goal in (("first", "epic_example"), ("second", "epic_sibling")):
            await ledger.request("tag.add", {"subject": "direct_message:" + request,
                                            "tag": "goal:" + goal}, OPERATOR)
        def final(conn):
            with conn:
                return add_event(conn, "ASSIST_TEXT", "2026-01-02T02:00:00Z",
                                 transport="codex-rollout", phase="final_answer")
        final_id = await h.store.submit(final)
        await filing.tick(now=datetime.fromisoformat("2026-01-03T06:00:00Z"))
        rows = (await ledger.request("timeline", {"stream": ROOT, "kind": "direct_reply"}, OPERATOR))["entries"]
        assert rows == []
        audit = (await ledger.request("audit", {}, OPERATOR))["categories"]
        assert audit["none"]["by_kind"] == {"direct_message": 2}
        assert {row["subject_id"] for row in audit["no_reply"]["examples"]} == {"first", "second", "old-session", "unproved"}
        assert audit["unknown_target"]["total"] == audit["missing_source"]["total"] == 0
    run(tmp_path, body)


def test_waiting_message_moves_to_filed_when_shared_final_already_has_its_tags(tmp_path):
    async def body(h):
        from datetime import datetime
        import thread_filing
        from test_thread_brief import OPERATOR

        def seed(conn):
            with conn:
                initialize_start(conn)
                anchor = add_event(conn, "USER", "2026-01-02T00:10:00Z")
                final = add_event(conn, "ASSIST_TEXT", "2026-01-02T00:20:00Z",
                                  transport="codex-rollout", phase="final_answer")
                proof = {"_input_proof": {"proof_event_id": anchor,
                                         "proof_session_created_at": "session-birth"}}
                insert_receipt(conn, 1, request="with-proof", meta=proof)
                insert_receipt(conn, 2, request="proof-arrives-later")
                return final, proof

        final, proof = await h.store.submit(seed)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        now = datetime.fromisoformat("2026-01-02T01:00:00Z")
        await filing.tick(now=now)
        final_subject = {"subject": f"direct_reply:{final}"}
        episodes = (await h.ledger.request("tags", final_subject, OPERATOR))["episodes"]
        assert len(episodes) == 1 and episodes[0]["target_kind"] == "none"

        def states(conn):
            return dict(conn.execute("SELECT subject_id,reply_state FROM v2_thread_filing_state WHERE source='reply'"))

        assert await h.store.submit(states) == {"with-proof": "filed", "proof-arrives-later": "waiting"}

        def add_proof(conn):
            with conn:
                insert_receipt(conn, 3, request="proof-arrives-later", state="accepted", meta=proof)

        await h.store.submit(add_proof)
        await filing.tick(now=now)
        assert await h.store.submit(states) == {"with-proof": "filed", "proof-arrives-later": "filed"}
        assert (await h.ledger.request("tags", final_subject, OPERATOR))["episodes"] == episodes

    run(tmp_path, body)


def test_upcoming_rows_are_visible_only_after_outbox_position_advances(tmp_path):
    async def body(h):
        import thread_filing
        from test_thread_brief import OPERATOR
        def seed(conn):
            with conn:
                initialize_start(conn)
                for n in range(1, 201):
                    insert_lane_event(conn, f"completion-{n}")
                insert_lane_event(conn, "latest", happened="2026-01-02T01:00:00Z")
        await h.store.submit(seed)
        ledger = h.ledger
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        await filing.tick()
        args = {"lane": "wl-example", "kind": "spec_completion", "limit": 201}
        snapshot = await ledger.request("timeline", args, OPERATOR)
        assert snapshot["reached"]["lane_events"] == "2026-01-02T00:00:00.000000Z"
        assert "lane_events reached 2026-01-02T00:00:00.000000Z" in snapshot["text"]
        assert {row["subject_id"] for row in snapshot["entries"]} == {f"completion-{n}" for n in range(1, 201)}
        assert (await filing.tick())["lane_events"] == 1
        assert (await ledger.request("timeline", args, OPERATOR))["entries"][0]["subject_id"] == "latest"
    run(tmp_path, body)


def test_work_lane_update_publishes_and_files_with_requirement_on(tmp_path):
    from test_work_lanes import lane_updates, run as run_lane

    async def body(env):
        from test_thread_brief import OPERATOR
        import thread_filing
        from thread_ledger import ThreadLedger
        ledger = ThreadLedger(env.store, env.composite)
        await ledger.initialize()
        env.composite.thread_ledger = ledger
        lane = (await env.adopt(key="stream:tagged-lane"))["lane"]
        result = await env.op("update", {"kind": "milestone", "source_id": "fixture-milestone",
                                         "summary": "A synthetic milestone landed"},
                              lane=lane["lane_id"], version=lane["version"], request_id="tagged-lane-event")
        update_key = result["update"]["update_id"]
        payload = next(event["raw"]["lane_update"] for event in await lane_updates(env.store)
                       if event["message_id"] == "publication:" + update_key)
        await thread_filing.ThreadLedgerFiling(ledger).tick()
        entries = (await ledger.request("timeline", {"lane": lane["lane_id"], "kind": "lane_update"},
                                        OPERATOR))["entries"]
        matching = [entry for entry in entries if entry["subject_id"] == update_key]
        assert len(matching) == 1
        assert matching[0]["opening_words"] == payload["summary"]
        assert matching[0]["pointer"] == {"publication_key": update_key, "lane_event_id": "tagged-lane-event"}
        subject = "publication:" + update_key
        rows = (await ledger.request("tags", {"subject": subject}, OPERATOR))["episodes"]
        assert [(row["target_kind"], row["target_id"], row["origin"], row["set_by"]) for row in rows] == [
            ("lane", lane["lane_id"], "event", "daemon")]
    run_lane(body, str(tmp_path / "lane.db"))


def run_filing_off(tmp_path, body):
    import thread_tags as tags

    async def setup(h):
        # The stored value is ignored. Its row keeps existing receipts in the first second.
        await h.store.put(tags.FILING, "off")
        await prepare_ledger(h)
        await body(h)

    run_owed(tmp_path, setup)


def test_retroactive_correction_survives_even_for_unfiled_defaults(tmp_path):
    async def body(h):
        import thread_filing
        import thread_tags as tags
        from test_thread_brief import GOAL, OPERATOR, seed_brief
        from test_thread_tags import OTHER
        await h.store.submit(seed_brief)
        other = await h.store.open_session(*OTHER.split(":"), provider="codex", assigned_spec_id="spec_example__one")
        caller = {"token_verified": True, "stream_id": OTHER, "session_generation": other["session_generation"]}
        def seed(conn):
            with conn:
                insert_receipt(conn, 1, request="pre-enable", at="2025-12-31T00:00:00Z")
                insert_receipt(conn, 2, request="unfiled")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id=?", (OTHER,))
        await h.store.submit(seed)
        ledger = h.ledger
        for request in ("pre-enable", "unfiled"):
            subject = {"subject": "direct_message:" + request}
            await ledger.request("tag.add", subject | {"tag": "goal:" + GOAL}, caller)
            await ledger.request("tag.remove", subject | {"tag": "goal:" + GOAL}, caller)
            await ledger.request("tag.add", subject | {"tag": "goal:epic_manual"}, caller)
        await h.store.submit(lambda conn: (initialize_start(conn), conn.commit()))
        await thread_filing.ThreadLedgerFiling(h.ledger).tick()
        entries = (await ledger.request("timeline", {"stream": OTHER}, caller))["entries"]
        assert {entry["subject_id"] for entry in entries} == {"pre-enable", "unfiled"}
        for request in ("pre-enable", "unfiled"):
            episodes = (await ledger.request("tags", {"subject": "direct_message:" + request}, OPERATOR))["episodes"]
            assert [(row["target_id"], row["retired_at"] is not None) for row in episodes] == [
                (GOAL, True), ("", True), ("epic_manual", False)]
            assert all(row["origin"] == "correction" for row in episodes)
    run_filing_off(tmp_path, body)


@pytest.mark.parametrize("positions_reset", [False, True])
def test_first_enable_uses_one_inclusive_second_for_every_source(tmp_path, monkeypatch, positions_reset):
    async def body(h):
        from datetime import datetime
        import thread_filing
        import thread_tags as tags
        from test_thread_brief import OPERATOR
        precise = datetime.fromisoformat("2026-01-02T00:00:00.667258Z")
        earlier = "2026-01-01T23:59:59Z"

        def seed(conn):
            def sources(number, phase, stamp):
                request = "first-before-cutoff" if phase == "earlier" else phase
                anchor = add_event(conn, "USER", "2026-01-01T23:59:20Z") if phase == "cutoff-before" else None
                if anchor:
                    add_event(conn, "ASSIST_TEXT", "2026-01-01T23:59:50Z",
                              transport="codex-rollout", phase="final_answer")
                meta = {"_input_proof": {"proof_event_id": anchor, "proof_session_created_at": "session-birth"}} if anchor else {}
                insert_receipt(conn, number, request=request, at=stamp, meta=meta)
                lane_event = "lane-update-event-" + phase
                pub = {"lane_id": "wl-example", "summary": "Cutoff fixture lane update", "kind": "milestone",
                       "source": {"id": lane_event}, "update_id": "update-" + phase}
                conn.execute("""INSERT INTO v2_assistant_composite_publications
                    (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,publish_kind,event_id,created_at)
                    VALUES (?,'fixture:assistant','fixture',?,'','lane_update',?,?)""",
                             (pub["update_id"], json.dumps({"lane_update": pub}), number, stamp))
                insert_lane_event(conn, lane_event, operation="update", publication=number, happened=stamp)
                insert_lane_event(conn, "completion-" + phase, happened=stamp)
            with conn:
                sources(101, "earlier", earlier)
                sources(102, "cutoff-before", LANDING)
                original = tags.timestamp
                with monkeypatch.context() as patch:
                    patch.setattr(tags, "timestamp", lambda stamp=None: original(stamp or precise))
                    # Filing starts at ledger startup; restart it at the fixture's cutoff.
                    conn.execute("DELETE FROM v2_thread_filing_state WHERE source IN ('started','direct_input_started')")
                    tags.ensure_filing_started(conn)
                sources(103, "cutoff-after", LANDING)
                insert_receipt(conn, 104, request="first-before-cutoff", at="2026-01-02T01:00:00Z")
                if positions_reset:
                    conn.execute("UPDATE v2_send_receipts SET rowid=rowid-100")
                    conn.execute("DELETE FROM v2_thread_filing_state WHERE source IN ('publications','receipts','lane_events')")
        await h.store.submit(seed)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        await filing.tick(now=datetime.fromisoformat("2026-01-02T02:00:00Z"))
        messages = (await h.ledger.request("timeline", {"stream": ROOT, "kind": "direct_message"}, OPERATOR))["entries"]
        assert {row["subject_id"] for row in messages} == {"cutoff-before", "cutoff-after"}
        replies = (await h.ledger.request("timeline", {"stream": ROOT, "kind": "direct_reply"}, OPERATOR))["entries"]
        assert [row["happened_at"] for row in replies] == ["2026-01-01T23:59:50.000000Z"]
        lane = (await h.ledger.request("timeline", {"lane": "wl-example"}, OPERATOR))["entries"]
        assert {row["subject_id"] for row in lane} == {
            "update-cutoff-before", "update-cutoff-after", "completion-cutoff-before", "completion-cutoff-after"}
        def clear(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source IN ('publications','receipts','lane_events')")
        await h.store.submit(clear)
        await filing.tick(now=datetime.fromisoformat("2026-01-02T02:00:00Z"))
        assert (await h.ledger.request("timeline", {"lane": "wl-example"}, OPERATOR))["entries"] == lane
    run_filing_off(tmp_path, body)


def seed_ruling(conn, identity, *, spec="", requester=ROOT, action="spawn"):
    conn.execute("""INSERT INTO v2_assistant_lane_rulings
        (ruling_request_id,request_key,action,intent_digest,intent_json,requester_stream_id,
         requester_generation,authority_stream_id,authority_generation,created_at,deadline,state,work_item)
        VALUES (?,?,?,'digest','{}',?,'requester-generation','fixture:advisor','advisor-generation',0,1,'pending',?)""",
                 (identity, "key-" + identity, action, requester, spec))


def ruling_audit(conn, identity, *, verdict=None, reason="Proceed as scoped"):
    from datetime import datetime
    event = "ruling" if verdict else "requested"
    if verdict:
        conn.execute("UPDATE v2_assistant_lane_rulings SET ruling=?,reason=? WHERE ruling_request_id=?",
                     (verdict, reason, identity))
    return conn.execute("""INSERT INTO v2_assistant_lane_ruling_audit
        (ruling_request_id,event,actor_stream_id,actor_generation,detail,created_at)
        VALUES (?,?,'fixture:advisor','advisor-generation',?,?)""",
                        (identity, event, verdict or "", datetime.fromisoformat(LANDING).timestamp())).lastrowid


def seed_question(db, identity, *, spec="", producer=ROOT, when=LANDING, answer=None, state=None):
    card = db.create_agent_question(envelope={
        "question_id": identity, "dedup_key": "question-" + identity, "title": "Question " + identity,
        "body": "Pick a path", "producer_stream_id": producer, "spec_id": spec,
        "response_mode": "free_text",
    }, now=when)
    if state:
        set_stored_answer(db, identity, answer, state=state)
    return card


def set_stored_answer(db, identity, answer=None, *, state="answered"):
    # Exercise historical as well as current stored answer representations.
    assert db._conn.execute("""UPDATE agent_questions SET state=?,answered_at=?,answer=?
        WHERE question_id=?""", (state, LANDING, json.dumps(answer) if answer else None, identity)).rowcount == 1
    db._conn.commit()


def enable_event_filing(conn):
    with conn:
        initialize_start(conn)


def run_with_questions(tmp_path, body):
    from contextlib import closing
    from _shared.notifications_store import NotificationStore

    async def setup(h):
        path = tmp_path / "notifications.db"
        h.ledger.questions_path = str(path)
        with closing(NotificationStore(str(path))) as db:
            await h.store.submit(enable_event_filing)
            await body(h, db)
    run(tmp_path, setup)


def filed_entries(conn, *kinds):
    marks = ",".join("?" for _ in kinds)
    return {row["subject_id"]: dict(row) for row in conn.execute(
        f"SELECT * FROM v2_thread_entries WHERE entry_kind IN ({marks})", kinds)}


def source_position(conn, name):
    row = conn.execute("SELECT position FROM v2_thread_filing_state WHERE source=? AND subject_id=''",
                       (name,)).fetchone()
    return row[0] if row else None


async def enqueue_tracking(queue, identity, created_at):
    notice = await queue.enqueue(kind="work_item_tracking", dedupe_key=identity, tell_id=identity,
                                 recipient_stream_id=ROOT, body="Tracking reminder", created_at=created_at)
    assert notice["created"]
    assert notice["created_at"] == created_at


@pytest.mark.parametrize("has_eligible_notice", [True, False])
def test_notice_scan_bootstraps_at_the_slice_rollout(tmp_path, has_eligible_notice):
    async def body(h):
        from outbound_notices import OutboundNoticeQueue
        from thread_filing import NOTICES_ROLLOUT, PAGE_SIZE, ThreadLedgerFiling

        queue = OutboundNoticeQueue(h.store)
        for number in range(PAGE_SIZE + 1):
            await enqueue_tracking(queue, f"history-{number}", "2026-12-09T18:36:00.999999Z")
        if has_eligible_notice:
            await enqueue_tracking(queue, "first-admission", "2026-12-09T18:36:01Z")

        def seed_previous_release(conn):
            with conn:
                initialize_start(conn)
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=?", (NOTICES_ROLLOUT,))

        await h.store.submit(seed_previous_release)
        await h.ledger.initialize()
        assert await h.store.read_feature(lambda c: source_position(c, "notices")) == PAGE_SIZE + 1

        filing = ThreadLedgerFiling(h.ledger)
        checked = await filing.tick()
        assert checked["notices"] == int(has_eligible_notice)
        expected = {"first-admission"} if has_eligible_notice else set()
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "notice"))) == expected
        assert await h.store.read_feature(lambda c: source_position(c, "notices")) == PAGE_SIZE + 1 + len(expected)

        await enqueue_tracking(queue, "late-backdated", "2026-12-09T18:36:00.999999Z")
        await enqueue_tracking(queue, "next-admission", "2026-12-09T18:36:01.556Z")
        await h.ledger.initialize()
        restarted = ThreadLedgerFiling(h.ledger)
        assert (await restarted.tick())["notices"] == 2
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "notice"))) == expected | {"next-admission"}
        assert (await restarted.tick())["notices"] == 0

    run(tmp_path, body)


def test_notice_rebuild_keeps_existing_sources_without_replaying_skipped_history(tmp_path, monkeypatch):
    async def body(h):
        from datetime import datetime

        from outbound_notices import OutboundNoticeQueue
        from store_work_index import effective_membership_ids_conn
        from test_thread_brief import OPERATOR
        import thread_source_events
        import thread_tags as tags

        timestamp = tags.timestamp
        now = datetime.fromisoformat("2026-12-09T18:45:00Z")
        monkeypatch.setattr(tags, "timestamp", lambda value=None: timestamp(value or now))
        queue = OutboundNoticeQueue(h.store)
        await enqueue_tracking(queue, "already-filed", "2026-12-09T18:35:00Z")
        await enqueue_tracking(queue, "skipped-history", "2026-12-09T18:36:00.999999Z")
        await enqueue_tracking(queue, "recover-admission", "2026-12-09T18:36:01Z")

        def seed(conn):
            with conn:
                initialize_start(conn)
                row = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id='already-filed'").fetchone()
                thread_source_events.file_notice(conn, row, effective_membership_ids_conn(conn))
                conn.execute("""UPDATE v2_thread_filing_state SET (position,happened_at)=(
                    SELECT rowid,created_at FROM v2_outbound_notices WHERE notice_id='recover-admission')
                    WHERE source='notices'""")

        await h.store.submit(seed)
        before = await h.store.read_feature(lambda c: filed_entries(c, "notice"))
        assert set(before) == {"already-filed"}
        await h.ledger.request("rebuild", {}, OPERATOR)
        after = await h.store.read_feature(lambda c: filed_entries(c, "notice"))
        assert set(after) == {"already-filed", "recover-admission"}
        assert after["already-filed"]["pointer_json"] == before["already-filed"]["pointer_json"]

    run(tmp_path, body)


def test_route_cursor_survives_retention_and_restart(tmp_path):
    from test_assistant_owed import ASSISTANT
    from test_receipt_route_retention import move, OLD
    from retention import ROUTE_TABLE
    from store import Store
    from thread_filing import ThreadLedgerFiling, page_query
    from thread_ledger import ThreadLedger

    async def admit(store, identity, actor):
        return await store.admit_assistant_composite_input(
            stream_id=ASSISTANT, input_identity=identity, input_request_id=identity, body=identity,
            attachments=[], reply_to_message_id=None, reply_to_question_id=None, actor_stream_id=actor)

    async def body(h):
        await h.store.submit(enable_event_filing)
        await admit(h.store, "first-message", "operator:fixture")
        def intervening_event(conn):
            with conn:
                add_event(conn, "USER", LANDING)
        await h.store.submit(intervening_event)
        old = await admit(h.store, "archivable", None)

        def settle(conn):
            with conn:
                conn.execute(f"""UPDATE {ROUTE_TABLE} SET routing_state='resolved',delivery_state='landed',
                    created_at=?,updated_at=? WHERE route_id=?""", (OLD, OLD, old["route_id"]))
            return conn.execute(f"SELECT max(rowid) FROM {ROUTE_TABLE}").fetchone()[0]

        max_rowid = await h.store.submit(settle)
        await ThreadLedgerFiling(h.ledger).tick()
        assert await h.store.submit(lambda c: source_position(c, "routes")) == old["event_id"]
        assert set(await h.store.submit(lambda c: filed_entries(c, "operator_message"))) == {"first-message"}
        plan = await h.store.read_feature(lambda c: [
            row[3] for row in c.execute("EXPLAIN QUERY PLAN " + page_query("routes"), (0, 200))])
        assert any("SEARCH" in item and "event_id>?" in item for item in plan)
        assert (await move(h.store, ROUTE_TABLE))["moved"] == 1
        assert h.store.stop()
        reopened = Store(str(tmp_path / "store.db"))
        reopened.start()
        try:
            ledger = ThreadLedger(reopened)
            await ledger.initialize()
            next_route = await admit(reopened, "next-message", "operator:fixture")
            assert next_route["event_id"] > old["event_id"]
            assert await reopened.read_feature(lambda c: c.execute(
                f"SELECT rowid FROM {ROUTE_TABLE} WHERE route_id=?", (next_route["route_id"],)).fetchone()[0]) == max_rowid
            filing = ThreadLedgerFiling(ledger)
            await filing.tick()
            saved = await reopened.read_feature(lambda c: filed_entries(c, "operator_message"))
            assert set(saved) == {"first-message", "next-message"}
            await filing.tick()
            assert await reopened.read_feature(lambda c: filed_entries(c, "operator_message")) == saved
        finally:
            reopened.stop()
            h.store.start()
    run(tmp_path, body)


def test_rulings_page_raw_mixed_audit_rows(tmp_path, monkeypatch):
    from store import Store
    import thread_filing
    from thread_ledger import ThreadLedger

    async def body(h):
        verdicts = {f"ruling-{i}" for i in range(201, 801, 3)}
        read_page = thread_filing.read_page
        pages = []

        def observe(conn, source, position, **options):
            rows = read_page(conn, source, position, **options)
            if source == "rulings":
                pages.append(len(rows))
            return rows

        monkeypatch.setattr(thread_filing, "read_page", observe)

        def seed(conn):
            with conn:
                initialize_start(conn)
                for i in range(1, 886):
                    identity = f"ruling-{i}"
                    if identity in verdicts:
                        seed_ruling(conn, identity)
                    ruling_audit(conn, identity, verdict="approve" if identity in verdicts else None)
        await h.store.submit(seed)
        filing = thread_filing.ThreadLedgerFiling(h.ledger)
        for offset in (200, 400, 600, 800, 885):
            pages.clear()
            await filing.tick()
            assert pages == [85 if offset == 885 else 200]
            assert await h.store.read_feature(lambda c: source_position(c, "rulings")) == offset
            rows = await h.store.read_feature(lambda c: filed_entries(c, "ruling"))
            assert set(rows) == {key for key in verdicts if int(key.split("-")[1]) <= offset}
        assert len(rows) == 200
        assert h.store.stop()
        reopened = Store(str(tmp_path / "store.db"))
        reopened.start()
        try:
            ledger = ThreadLedger(reopened)
            await ledger.initialize()
            pages.clear()
            await thread_filing.ThreadLedgerFiling(ledger).tick()
            assert pages == []
            assert await reopened.read_feature(lambda c: filed_entries(c, "ruling")) == rows
            assert await reopened.read_feature(lambda c: c.execute(
                "SELECT count(*) FROM v2_thread_tags WHERE subject_kind='ruling'").fetchone()[0]) == 200
        finally:
            reopened.stop()
            h.store.start()
    run(tmp_path, body)


@pytest.mark.parametrize("all_answered", [False, True])
def test_waiting_questions_rotate_with_oldest_or_all_answered(tmp_path, all_answered, monkeypatch):
    import sqlite3
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        looked_up = set()
        original = sqlite3.connect

        def connect(path, *args, **kwargs):
            conn = original(path, *args, **kwargs)
            if "notifications.db" in str(path):
                def observe(sql):
                    if "FROM agent_questions WHERE question_id=" in sql:
                        looked_up.add(sql)
                conn.set_trace_callback(observe)
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)
        ids = {f"question-{i:03}" for i in range(201)}
        for identity in sorted(ids):
            seed_question(db, identity)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        await filing.tick()
        # This new card joins the wait list after the existing sweep has opened.
        seed_question(db, "earlier-during-sweep")
        await filing.tick()  # Poll the first 200 before any answer arrives.
        assert len(await h.store.read_feature(lambda c: filed_entries(c, "question"))) == 202
        expected = ids if all_answered else {"question-000"}
        for identity in expected:
            set_stored_answer(db, identity, {"text": "An answer"})
        for i in range(2):
            # A new ID sorts before the old ones and would extend an ID-ordered sweep.
            seed_question(db, f"earlier-{i:03}")
            looked_up.clear()
            await filing.tick()
            assert 0 < len(looked_up) <= 200
            if i == 0:
                assert len(looked_up) == 1 and "question-200" in next(iter(looked_up))
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "answer"))) == expected
    run_with_questions(tmp_path, body)


def test_open_question_and_pending_ruling_file_after_resolution(tmp_path):
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        seed_question(db, "open-card")

        def pending(conn):
            with conn:
                seed_ruling(conn, "pending-request")
                ruling_audit(conn, "pending-request")
        await h.store.submit(pending)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "question", "answer", "ruling"))) == {
            "open-card"}
        card = db.get_agent_question("open-card")
        db.answer_agent_question_for_notification(card["notification_id"], {
            "text": "Use the first path", "actor_class": "direct_operator",
        }, now=LANDING)

        def resolve(conn):
            with conn:
                for _ in range(200):
                    ruling_audit(conn, "pending-request")
                ruling_audit(conn, "pending-request", verdict="approve")
        await h.store.submit(resolve)
        await filing.tick()
        read_resolutions = lambda c: filed_entries(c, "answer", "ruling")
        assert set(await h.store.read_feature(read_resolutions)) == {"open-card"}
        await filing.tick()
        result = await h.store.read_feature(read_resolutions)
        assert set(result) == {"open-card", "pending-request"}
        assert result["pending-request"]["happened_at"] == "2026-01-02T00:00:00.000000Z"
    run_with_questions(tmp_path, body)


def test_pre_enable_question_cannot_file_late_answer(tmp_path):
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        seed_question(db, "before", when="2025-12-31T23:59:59.999999Z")
        seed_question(db, "at-cutoff", when=START)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        set_stored_answer(db, "before", {"text": "Too late"})
        set_stored_answer(db, "at-cutoff", {"text": "Include me"})
        await filing.tick()
        for kind in ("question", "answer"):
            assert set(await h.store.read_feature(lambda c: filed_entries(c, kind))) == {"at-cutoff"}
    run_with_questions(tmp_path, body)


@pytest.mark.parametrize("fail_once", [False, True])
def test_last_question_in_page_queue_inherits_live_tags(tmp_path, fail_once, monkeypatch):
    import sqlite3
    from test_thread_brief import GOAL, MEMBER, OPERATOR, seed_brief
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        original = sqlite3.connect
        failures = []

        def connect(path, *args, **kwargs):
            if fail_once and "notifications.db" in str(path) and len(failures) < 2:
                failures.append(path)
                raise sqlite3.OperationalError("fixture question source unavailable for this pass")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect)
        await h.store.submit(seed_brief)
        for i in range(200):
            seed_question(db, f"open-{i:03}", spec=MEMBER)
        seed_question(db, "last-card", spec=MEMBER, state="answered", answer={"text": "Last answer"})
        filing = ThreadLedgerFiling(h.ledger)
        if fail_once:
            await filing.tick()
            assert len(failures) == 2
            assert await h.store.read_feature(lambda c: source_position(c, "questions")) is None
        await filing.tick()
        assert "last-card" not in await h.store.read_feature(lambda c: filed_entries(c, "question"))
        await filing.tick()
        assert "last-card" in await h.store.read_feature(lambda c: filed_entries(c, "question"))
        assert not await h.store.read_feature(lambda c: filed_entries(c, "answer"))
        await h.ledger.request("tag.add", {"subject": "question:last-card", "tag": "none"}, OPERATOR)
        await h.ledger.request("tag.add", {"subject": "question:last-card", "tag": "goal:" + GOAL}, OPERATOR)
        for _ in range(2):
            await filing.tick()
        answers = await h.ledger.request("tags", {"subject": "answer:last-card"}, OPERATOR)
        assert [(r["target_kind"], r["target_id"], r["origin"], r["set_by"])
                for r in answers["episodes"]] == [("goal", GOAL, "event", "daemon")]
    run_with_questions(tmp_path, body)


def test_lower_question_id_and_saved_positions_across_restart(tmp_path):
    from store import Store
    from thread_filing import ThreadLedgerFiling, page_query
    from thread_ledger import ThreadLedger

    async def body(h, db):
        seed_question(db, "z-first")
        await ThreadLedgerFiling(h.ledger).tick()
        first = await h.store.read_feature(lambda c: filed_entries(c, "question"))
        assert set(first) == {"z-first"}
        plan = db._conn.execute("EXPLAIN QUERY PLAN " + page_query("questions"), (0, 200)).fetchall()
        assert any("SEARCH" in row[3] and "rowid>?" in row[3] for row in plan)
        assert await h.store.read_feature(lambda c: source_position(c, "questions")) == 1
        seed_question(db, "a-second")
        assert h.store.stop()
        reopened = Store(str(tmp_path / "store.db"))
        reopened.start()
        try:
            ledger = ThreadLedger(reopened)
            ledger.questions_path = h.ledger.questions_path
            await ledger.initialize()
            filing = ThreadLedgerFiling(ledger)
            await filing.tick()
            rows = await reopened.read_feature(lambda c: filed_entries(c, "question"))
            assert set(rows) == {"a-second", "z-first"} and rows["z-first"] == first["z-first"]
            assert await reopened.read_feature(lambda c: source_position(c, "questions")) == 2
            await filing.tick()
            assert await reopened.read_feature(lambda c: filed_entries(c, "question")) == rows
        finally:
            reopened.stop()
            h.store.start()
    run_with_questions(tmp_path, body)


def test_answer_words_author_and_terminal_states(tmp_path):
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        cases = {
            "label": ({"label": "Display label", "choice": False, "actor_class": "direct_operator"},
                      ("Display label", "operator", "")),
            "custom": ({"custom_text": "Custom text", "label": "Ignored", "actor_class": "verified_agent_relay",
                        "actor_stream_id": "fixture:relay"}, ("Custom text", "fixture:relay", "relay")),
            "selections": ({"selections": ["one", "two", "three"], "label": "Only one",
                            "actor_class": "unverified_direct_client"},
                           ("one, two, three", "unknown", "unverified_direct_client")),
            "unknown": ({"choice": 0}, ("0", "unknown", "unverified")),
            "text": ({"text": "Typed words", "custom_text": "Ignored", "actor_class": "direct_operator"},
                     ("Typed words", "operator", "")),
        }
        for key, (source, _) in cases.items():
            seed_question(db, key, state="consumed" if key == "text" else "answered", answer=source)
        seed_question(db, "dismissed-card", state="dismissed", answer={"state": "dismissed"})
        seed_question(db, "expired-card", state="expired")
        seed_question(db, "dismissed-payload", state="answered", answer={"state": "dismissed"})
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        await filing.tick()
        answers = await h.store.read_feature(lambda c: filed_entries(c, "answer"))
        assert {key: (r["opening_words"], r["author"], r["detail"]) for key, r in answers.items()} == {
            key: expected for key, (_, expected) in cases.items()}
    run_with_questions(tmp_path, body)


def test_ruling_entry_uses_audit_metadata_and_request_scope(tmp_path):
    from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR, OTHER, SIBLING, seed_brief
    from thread_filing import ThreadLedgerFiling

    async def body(h):
        await h.store.submit(seed_brief)
        await h.store.open_session("fixture", "requester", provider="codex", spec_id=OTHER)

        def seed(conn):
            with conn:
                initialize_start(conn)
                seed_ruling(conn, "scoped", spec=MEMBER, requester="fixture:requester", action="session_close")
                seed_ruling(conn, "seat-scope", requester="fixture:requester", action="advice")
                seed_ruling(conn, "no-scope", requester="fixture:missing", action="question")
                ruling_audit(conn, "scoped", verdict="deny", reason="Use  the  other lane")
                ruling_audit(conn, "seat-scope", verdict="revise")
                ruling_audit(conn, "no-scope", verdict="approve")

        await h.store.submit(seed)
        await ThreadLedgerFiling(h.ledger).tick()
        entries = await h.store.read_feature(lambda c: filed_entries(c, "ruling"))
        assert [(key, entries[key]["detail"]) for key in ("scoped", "seat-scope", "no-scope")] == [
            ("scoped", "session_close:deny"), ("seat-scope", "advice:revise"), ("no-scope", "question:approve")]
        assert entries["scoped"]["happened_at"] == "2026-01-02T00:00:00.000000Z"
        assert entries["scoped"]["author"] == "fixture:advisor" and entries["scoped"]["subject_stream"] == ""
        assert entries["scoped"]["opening_words"] == "Use the other lane"
        for identity, expected in {
            "scoped": {("goal", GOAL), ("lane", LANE)},
            "seat-scope": {("goal", SIBLING), ("lane", LANE)},
            "no-scope": {("none", "")},
        }.items():
            receipt = await h.ledger.request("tags", {"subject": "ruling:" + identity}, OPERATOR)
            assert {(r["target_kind"], r["target_id"]) for r in receipt["episodes"]} == expected
            assert {(r["origin"], r["set_by"]) for r in receipt["episodes"]} == {("event", "daemon")}
    run(tmp_path, body)


def test_question_producer_cannot_correct_question_tags(tmp_path):
    from test_thread_brief import OPERATOR
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        asker = await h.store.open_session("fixture", "asker", provider="codex")
        seed_question(db, "protected", producer="fixture:asker")
        await ThreadLedgerFiling(h.ledger).tick()
        args = {"subject": "question:protected", "tag": "goal:epic_example"}
        with pytest.raises(ValueError, match="^thread_ledger_unauthorized$"):
            await h.ledger.request("tag.add", args, {"stream_id": "fixture:asker", "token_verified": True,
                                                      "session_generation": asker["session_generation"]})
        assert (await h.ledger.request("tag.add", args, OPERATOR))["episode"]["origin"] == "correction"
    run_with_questions(tmp_path, body)


def test_question_store_unavailable_retries_without_dropping_waiters(tmp_path, monkeypatch):
    from pathlib import Path
    import sqlite3
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        seed_question(db, "pending-card")
        seed_question(db, "gone-card")
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        set_stored_answer(db, "pending-card", {"text": "Saved answer"})
        db._conn.execute("DELETE FROM agent_questions WHERE question_id='gone-card'")
        db._conn.commit()

        def independent_ruling(conn):
            with conn:
                seed_ruling(conn, "independent")
                ruling_audit(conn, "independent", verdict="approve")

        def question_state(conn):
            return [(row["subject_id"], row["position"]) for row in conn.execute(
                "SELECT * FROM v2_thread_filing_state WHERE source IN ('questions','question_wait') ORDER BY 1")]

        await h.store.submit(independent_ruling)
        saved = await h.store.read_feature(question_state)
        assert len(saved) == 3
        opens = []
        original_connect = sqlite3.connect

        def observe(path, *args, **kwargs):
            if "notifications" in str(path):
                opens.append((path, kwargs))
            return original_connect(path, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", observe)
        original_path = h.ledger.questions_path
        h.ledger.questions_path = str(tmp_path / "notifications-missing.db")
        await filing.tick()
        assert not Path(h.ledger.questions_path).exists()
        assert await h.store.read_feature(question_state) == saved
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "ruling"))) == {"independent"}
        h.ledger.questions_path = original_path
        await filing.tick()
        assert set(await h.store.read_feature(lambda c: filed_entries(c, "answer"))) == {"pending-card"}
        assert await h.store.read_feature(question_state) == [("", 2)]
        assert opens and all(str(path).endswith("?mode=ro") and flags["timeout"] == 0 and flags["uri"]
                             for path, flags in opens)
    run_with_questions(tmp_path, body)


@pytest.mark.parametrize("archived", [False, True])
def test_a_waiting_send_is_proved_again_only_when_something_changed(tmp_path, monkeypatch, archived):
    def archive_events(conn):
        import sqlite3
        from retention import EventSchema, ensure_archive_table, initialize_history_pair
        initialize_history_pair(conn)
        conn.commit()
        schema = EventSchema(conn)
        ensure_archive_table(conn.history_archive_path, schema.create_sql, schema.table)
        rows = conn.execute("SELECT * FROM main.session_event_tail").fetchall()
        with sqlite3.connect(conn.history_archive_path) as retained:
            retained.executemany(f"INSERT INTO session_event_tail ({','.join(rows[0].keys())}) "
                                 f"VALUES ({','.join('?' for _ in rows[0].keys())})", [tuple(row) for row in rows])
        with conn:
            conn.execute("DELETE FROM main.session_event_tail")

    async def body(h):
        from datetime import datetime, timedelta
        import thread_filing

        def seed(conn):
            with conn:
                initialize_start(conn)
                anchor = add_event(conn, "USER", "2026-01-02T00:10:00Z")
                proof = {"_input_proof": {"proof_event_id": anchor, "proof_session_created_at": "session-birth"}}
                insert_receipt(conn, 1, request="answered-later", meta=proof)
                insert_receipt(conn, 2, request="never-proved")

        await h.store.submit(seed)
        proved, decide = [], thread_filing._reply_decision
        monkeypatch.setattr(thread_filing, "_reply_decision",
                            lambda conn, row, *args: proved.append(row["subject_id"]) or decide(conn, row, *args))
        elapsed = [0]
        filing = thread_filing.ThreadLedgerFiling(h.ledger, clock=lambda: elapsed[0])
        now = datetime.fromisoformat("2026-01-02T01:00:00Z")

        async def tick(seconds, wall=None):
            proved.clear()
            elapsed[0] = seconds
            await filing.tick(now=now + timedelta(seconds=seconds if wall is None else wall))
            states = await h.store.submit(lambda conn: dict(conn.execute(
                "SELECT subject_id,reply_state FROM v2_thread_filing_state WHERE source='reply'")))
            return sorted(set(proved)), states

        def event(kind, *, stream=ROOT, **raw):
            def write(conn):
                with conn:
                    add_event(conn, kind, "2026-01-02T01:00:00Z", stream=stream, **raw)
            return h.store.submit(write)

        final = dict(transport="codex-rollout", phase="final_answer")
        both, waiting = ["answered-later", "never-proved"], {"answered-later": "waiting", "never-proved": "waiting"}
        assert await tick(0) == (both, waiting)
        # Nothing new, ordinary work and another stream's final leave both at rest.
        assert await tick(6) == ([], waiting)
        await event("TOOL_USE")
        await event("ASSIST_TEXT", transport="codex-rollout", phase="commentary")
        await event("ASSIST_TEXT", stream="host:other", **final)
        assert await tick(12) == ([], waiting)
        # A new receipt concerns only its own send.
        def receipt(conn):
            with conn:
                insert_receipt(conn, 3, request="never-proved", state="accepted")
        await h.store.submit(receipt)
        assert await tick(18) == (["never-proved"], waiting)
        # Without any news each is proved again after a minute, also when the wall clock was set back.
        assert await tick(59) == ([], waiting)
        assert (await tick(61, wall=20))[0] == ["answered-later"]
        # Its final settles a send at the next pass, not a minute later, also when it is already archived.
        await event("ASSIST_TEXT", **final)
        if archived:
            await h.store.submit(archive_events)
        assert (await tick(67))[1] == {"answered-later": "filed", "never-proved": "waiting"}
        # The deadline ends a rest too.
        day = 24 * 60 * 60
        landed = datetime.fromisoformat(LANDING.replace("Z", "+00:00"))
        before = (landed - now).total_seconds() + day
        assert (await tick(before - 3))[1]["never-proved"] == "waiting"
        assert (await tick(before + 3))[1]["never-proved"] == "no_reply"

    run(tmp_path, body)


@pytest.mark.parametrize("shape", ["exact", "different", "absent", "ambiguous"])
def test_queued_native_send_needs_a_matching_user_before_filing(tmp_path, shape):
    import thread_filing
    from types import SimpleNamespace
    from test_send_transcript_proof import SilentTmux, _new_comms, bare_ingest, QueueMap, HOST, NAME, STREAM
    from test_thread_direct import native_event
    import asyncio
    import thread_tags as tags

    async def body():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.ingest, comms.queue_map = bare_ingest(sessions), QueueMap()
        tmux.on_paste = lambda text: comms.queue_map.add(STREAM, text)
        request = "queued-native"
        harness = SimpleNamespace(store=store)

        def resolve(conn):
            rows = tags.receipt_rows(conn, request, STREAM)
            return thread_filing._proven_input(conn, rows, STREAM, tags.archived_event_table(conn))

        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(dict(stream_id=STREAM, message="Open the discussion", request_id=request,
                                           _auth_context=dict(operator_authenticated=True, operator_principal="operator:fixture")))
            assert result.get("provider_queued"), result
            receipt = await store.read_history(lambda c: tags.receipt_rows(c, request, STREAM).fetchall()[-1])
            assert tags.direct_receipt(receipt) and receipt["reason"] == "provider_queued"
            assert json.loads(receipt["meta_json"])["_input_proof"].get("proof_event_id") is None
            assert await store.read_history(resolve) is None
            await native_event(harness, STREAM, "Prior final", "assistant", "before-input")
            assert await store.read_history(resolve) is None
            from claude_jsonl_norm import normalize_claude_jsonl_record
            event, = normalize_claude_jsonl_record({
                "type": "attachment", "timestamp": tags.timestamp(), "uuid": "input",
                "sessionId": "native-" + NAME,
                "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                               "prompt": tmux.pastes[0]}}, host=HOST, session_name=NAME)
            event = await store.stamp_event_with_send_receipt(dict(event, stream_id=STREAM))
            assert (event["request_id"], event["receipt_id"]) == (request, receipt["receipt_id"])
            if shape == "absent":
                event.pop("request_id")
                event.pop("receipt_id")
            if shape == "different":
                event["receipt_id"] = "not-this-receipt"
            await store.append_session_event(STREAM, event, identity="input", limit=50)
            if shape == "ambiguous":
                # A surplus occurrence cannot replace or invalidate a bound input.
                first = await store.read_history(resolve)
                assert first is not None and first["identity"] == "input"
                await store.append_session_event(STREAM, dict(event, timestamp=tags.timestamp(), raw={
                    **event["raw"], "uuid": "second"}), identity="second", limit=50)
                assert (await store.read_history(resolve))["event_id"] == first["event_id"]
            if shape in {"absent", "different"}:
                assert await store.read_history(resolve) is None
                return
            from store import physical_send_user_occurrence
            proof = json.loads(receipt["meta_json"])["_input_proof"]
            pair = (request, receipt["receipt_id"])
            scope = (proof["proof_session_created_at"], proof["proof_generation"])
            for wire, lifecycle, enabled in [(tmux.pastes[0], scope, False),
                                             ("different wire", scope, True),
                                             (tmux.pastes[0], (scope[0], "other"), True)]:
                assert await store.read_history(lambda c: physical_send_user_occurrence(
                    c, STREAM, pair, wire, scope=lifecycle, allow_queued=enabled)) is None
            event = await store.read_history(resolve)
            assert event is not None and event["identity"] == "input"
            await native_event(harness, STREAM, "Correct final", "assistant", "after-input")
            final = await store.read_history(lambda conn: thread_filing.first_native_final(
                conn, resolve(conn), tags.archived_event_table(conn)))
            assert final["identity"] == "after-input"
        finally:
            store.stop()

    asyncio.run(body())


def test_question_origin_respects_scope_and_existing_classifications(tmp_path):
    import thread_tags as tags
    from test_thread_brief import GOAL, MEMBER, OPERATOR, seed_brief
    from test_thread_registry import configure, opened
    from thread_filing import ThreadLedgerFiling

    async def body(h, db):
        await configure(h)
        await h.store.submit(seed_brief)
        origin = await opened(h, "Origin")
        other = await opened(h, "Corrected")
        private, home, foreign, missing = ("thr-" + c * 32 for c in "abcd")

        def seed(conn):
            with conn:
                for identity in (private, home, foreign):
                    stream = "other:stream" if identity == foreign else h.ledger.composite_stream
                    conn.execute("INSERT INTO v2_threads(thread_id,stream_id) VALUES (?,?)", (identity, stream))
                conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?, 'one', 'operator:other', 'digest', '{}')",
                             (private,))
                conn.execute("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,0)",
                             (h.ledger.composite_stream, home))

        await h.store.submit(seed)
        for key, thread in (("ordinary", origin), ("manual", origin), ("private", private), ("home", home),
                            ("foreign", foreign), ("missing", missing), ("legacy", None)):
            card = db.create_agent_question(envelope={
                "question_id": key, "dedup_key": key, "title": "Choose", "body": "Which?",
                "producer_stream_id": ROOT, "producer_session_generation": "generation",
                "response_mode": "free_text", "spec_id": MEMBER},
                origin_thread_id=thread, now=LANDING)
            db.answer_agent_question_for_notification(card["notification_id"], {
                "text": "First", "actor_class": "direct_operator", "actor_verified": True}, now=LANDING)
        await h.ledger.request("tag.add", {"subject": "question:manual", "tag": "thread:" + other}, OPERATOR)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        await filing.tick()
        for kind in ("question", "answer"):
            def read(conn):
                return {key: tags.live_tags(conn, (kind, "", key))
                        for key in ("ordinary", "manual", "private", "home", "foreign", "missing", "legacy")}
            actual = await h.store.read_feature(read)
            assert actual["manual"] == [("thread", other)]
            assert ("goal", GOAL) in actual["legacy"]
            assert all(actual[key] == actual["legacy"] for key in ("private", "home", "foreign", "missing"))
            assert actual["ordinary"] == [*actual["legacy"], ("thread", origin)]

    run_with_questions(tmp_path, body)
