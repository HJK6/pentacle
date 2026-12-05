"""Filing consumes bounded source pages and uses the proven input occurrence."""
import json

import pytest

from test_assistant_owed import ROOT
from test_thread_publish_tags import run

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
    import thread_tags
    thread_tags.set_setting(conn, thread_tags.FILING, "on")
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


def test_filing_sources_are_isolated_paused_and_resumable(tmp_path, monkeypatch):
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
        queue.thread_filing = thread_filing.ThreadLedgerFiling(h.ledger)
        await queue.drain_once()
        paused = await ledger.request("timeline", {"lane": LANE}, OPERATOR)
        assert paused["paused"] and paused["entries"] == []
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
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
            receipt = await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
            assert receipt["tags"] == [] and not receipt["duplicate"]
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


def test_shared_final_unions_corrected_tags_and_audit_counts_expired_waits(tmp_path):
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
        assert [row["subject_id"] for row in rows] == [str(final_id)]
        tags = (await ledger.request("tags", {"subject": "direct_reply:" + str(final_id)}, OPERATOR))["episodes"]
        assert {row["target_id"] for row in tags} == {"epic_example", "epic_sibling"}
        audit = (await ledger.request("audit", {}, OPERATOR))["categories"]
        assert audit["none"]["by_kind"] == {"direct_message": 2}
        assert {row["subject_id"] for row in audit["no_reply"]["examples"]} == {"old-session", "unproved"}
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
        setting = {"name": "thread.filing.enabled"}
        await ledger.request("setting.set", setting | {"value": "off"}, OPERATOR)
        assert await filing.tick() == {}
        paused = await ledger.request("timeline", args, OPERATOR)
        assert paused["paused"] and paused["entries"] == snapshot["entries"] and "paused" in paused["text"]
        await ledger.request("setting.set", setting | {"value": "on"}, OPERATOR)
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
        for name in ("thread.filing.enabled", "thread.tags.required"):
            await ledger.request("setting.set", {"name": name, "value": "on"}, OPERATOR)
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
    run(tmp_path, body)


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
                    tags.set_setting(conn, tags.FILING, "on")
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
    run(tmp_path, body)
