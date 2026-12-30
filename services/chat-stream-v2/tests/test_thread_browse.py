"""Opt-in browsing must not change the audit or history reader."""
import json
import sqlite3
from contextlib import closing

import pytest

import thread_lifecycle
from test_thread_filing import run_with_questions, seed_question, set_stored_answer
from test_thread_lifecycle import decision
from test_thread_publish_tags import run
from test_thread_registry import OPERATOR, command, configure, opened, tag, timeline

BROWSE = dict(overview=True, include_context=True, view="open_attention")


async def rows(h, **options):
    reply = await command(h, "list", **options)
    return {row["thread_id"]: row for row in reply["threads"]}


def test_opt_in_browse_preserves_full_and_state_reads_and_due_return(tmp_path):
    async def body(h):
        await configure(h)
        active = await opened(h, "Active")
        closed = await opened(h, "Done")
        later = await opened(h, "Later")
        await decision(h, "finish", closed, "done", evidence="Accepted")
        await decision(h, "park", later, "park", due_at="2099-01-01T00:00:00Z")
        expected = {active, closed, later}
        assert (await rows(h)).keys() == expected
        assert (await rows(h, overview=True, include_context=True)).keys() == expected
        assert (await rows(h, **BROWSE, state="finished")).keys() == {closed}
        assert (await rows(h, **BROWSE, state="parked")).keys() == {later}
        assert (await command(h, "show", closed, include_context=True))["title"] == "Done"
        assert [r["detail"] for r in await timeline(h, closed)] == ["finished", "opened"]
        assert (await rows(h, **BROWSE)).keys() == {active}

        def tick(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return thread_lifecycle.due(conn, h.ledger.composite_stream, now="2099-01-02T00:00:00Z")
        await h.ledger.write(tick)
        assert (await rows(h, **BROWSE)).keys() == {active, later}
    run(tmp_path, body)


@pytest.mark.parametrize("action", ["park", "finish"])
def test_attention_after_transition(tmp_path, action):
    async def body(h, db):
        await configure(h)
        tid = await opened(h, "Attention")
        fields = dict(evidence="Accepted") if action == "finish" else dict(due_at="2099-01-01T00:00:00Z")
        await decision(h, action, tid, "move", **fields)
        seed_question(db, "q-attention")
        await h.ledger.request("tag.add", {"subject": "question:q-attention", "tag": "thread:" + tid}, OPERATOR)
        assert (tid in await rows(h, **BROWSE)) == (action == "park")
        assert (await rows(h, overview=True, include_context=True))[tid]["waiting"]
        assert (await command(h, "show", tid, include_context=True))["waiting_for_operator"] == ["q-attention"]
        set_stored_answer(db, "q-attention", {"text": "Done"})
        await h.ledger.request("rebuild", {}, OPERATOR)
        assert tid not in await rows(h, **BROWSE)
        await h.route("unanswered")
        await tag(h, "unanswered", tid)
        assert (tid in await rows(h, **BROWSE)) == (action == "park")
        pending_only = (await rows(h, overview=True, include_context=True))[tid]
        assert pending_only["waiting"] is False
    run_with_questions(tmp_path, body)


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("actor", ["operator", "desk"])
def test_transferred_chat_message_does_not_restore_finished_row(tmp_path, monkeypatch, actor):
    from test_thread_archive import archive, show
    from test_thread_credit import ask, journey
    import thread_duties

    async def body(c):
        await ask(c, "pending")
        assert await c.states() == {"pending": "waiting"}
        assert c.tid in await rows(c.h, **BROWSE)
        item = await show(c.client, c.tid)
        if actor == "operator":
            result = await archive(c.client, item)
        else:
            result = await command(c.h, "finish", c.tid, caller=c.desk, request_id="finish",
                                   expected_revision=item["revision"], reason="Continuing in the main chat")
        assert result["state"] == "finished"
        assert await c.h.store.submit(lambda conn: thread_duties.taken(
            conn, c.ledger.composite_stream, c.tid, "direct_message", "pending", c.sid))
        assert (await rows(c.h, overview=True, include_context=True))[c.tid]["state"] == "finished"
        for client in (c.client, c.other):
            fresh = await client.rpc("thread_ledger.thread.list", **BROWSE)
            assert c.tid not in {row["thread_id"] for row in fresh["threads"]}

    journey(tmp_path, monkeypatch, body)


def test_ordinary_browse_batch_has_constant_query_count(tmp_path):
    import thread_organization

    async def body(h):
        await configure(h)
        def cost(conn):
            queries = []
            conn.set_trace_callback(queries.append)
            try:
                reply = thread_organization.overview(conn, h.ledger.composite_stream, None,
                                                     OPERATOR["operator_principal"], None, browse=True)
                assert not reply["threads"]
            finally:
                conn.set_trace_callback(None)
            return len(queries)
        costs = []
        for i in range(8):
            tid = await opened(h, f"Closed {i}")
            await command(h, "finish", tid)
            if i in (0, 7):
                costs.append(await h.store.read_feature(cost))
        assert costs[0] == costs[1]
    run(tmp_path, body)


def test_open_card_is_visible_before_the_tagging_pass(tmp_path):
    async def body(h, db):
        await configure(h)
        tid = await opened(h, "Answer needed")
        await command(h, "finish", tid)
        seed_question(db, "q-origin")
        with db._conn:
            db._conn.execute("UPDATE agent_questions SET origin_thread_id=? WHERE question_id='q-origin'", (tid,))
        assert tid not in await rows(h, **BROWSE)
        before = (await rows(h, overview=True, include_context=True))[tid]
        detail = await command(h, "show", tid, include_context=True)
        assert before["waiting"] is True and before["state"] == "finished"
        assert before["last_visible_at"]
        assert detail["thread_id"] == detail["canonical_thread_id"] == tid
        assert detail["waiting_for_operator"] == []
        await h.ledger.request("tag.add", {"subject": "question:q-origin", "tag": "thread:" + tid}, OPERATOR)
        assert tid not in await rows(h, **BROWSE)
        assert (await rows(h, overview=True, include_context=True))[tid]["waiting"] is True
        linked = await command(h, "show", tid, include_context=True)
        assert linked["waiting_for_operator"] == ["q-origin"]
        assert linked["revision"] != detail["revision"]
        set_stored_answer(db, "q-origin", {"text": "Answered"})
        assert tid not in await rows(h, **BROWSE)
        assert (await rows(h, overview=True, include_context=True))[tid]["waiting"] is False
        answered = await command(h, "show", tid, include_context=True)
        assert answered["waiting_for_operator"] == []
        assert answered["revision"] != linked["revision"]
    run_with_questions(tmp_path, body)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_parked_v2_work_survives_browse_until_explicit_settlement(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import _run
    from test_thread_record import APPEND, enable, opened as ordinary, prepare, rpc

    monkeypatch.chdir(tmp_path)
    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await ordinary(h)
        await enable(h)
        saved = await rpc(h, APPEND, thread_id=identity, request_id="needs-answer", input="Open work")
        await decision(h, "park", identity, "later", due_at="2099-01-01T00:00:00Z")
        assert identity in await rows(h, **BROWSE)

        def settle(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET answered_by_event_id=123 WHERE dispatch_id=?",
                             (saved["dispatch_id"],))
        await ledger.write(settle)
        assert identity not in await rows(h, **BROWSE)
    _run(tmp_path, journey, front_desk=True)


def test_waiting_chat_messages_use_the_receipt_indexes(tmp_path, monkeypatch):
    import thread_native

    stream, generation = "fixture:chat", "one"
    found, plans = [], []
    unfiled = thread_native.unfiled

    def traced(conn):
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            found.extend(unfiled(conn))
        finally:
            conn.set_trace_callback(None)
        query = next(sql for sql in statements if "r.actor_trusted=1 AND" in sql)
        plans.append([row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query)])
        return found

    async def body(h):
        await configure(h)
        tid = await opened(h, "Waiting")

        def seed(conn):
            with conn:
                conn.execute("INSERT INTO v2_thread_chats VALUES (?,'spawn',?,?)", (tid, stream, generation))
                conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id)
                    VALUES ('plus_started',?,?)""", (stream, tid))
                sequence = conn.execute("""INSERT INTO v2_thread_events(thread_id,operation,actor,created_at)
                    VALUES (?,'lead_set','operator:fixture','2026-01-01')""", (tid,)).lastrowid
                conn.execute("INSERT INTO v2_thread_lead_events VALUES (?,?,?,NULL,NULL)",
                             (sequence, stream, generation))
            parent = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (tid,)).fetchone()[0]
            meta = json.dumps({"_send_lifecycle": ["birth", generation], "_registered_chat": dict(
                stream_id=stream, generation=generation, thread_id=tid, registration="spawn", parent=parent,
                assignment_sequence=sequence)})
            columns = """to_stream_id,request_id,receipt_id,state,content_kind,delivery,created_at,
                actor_trusted,actor_stream_id,meta_json) VALUES (?,?,?,?,?,'text',?,'2026-01-02',1,'operator:fixture',?)"""

            def receipts(*rows):
                return [(n, stream, request, "receipt-" + request, state, state, meta) for n, request, state in rows]

            with conn:
                conn.executemany("INSERT INTO v2_send_receipts(rowid," + columns, receipts(
                    (3, "both", "accepted"), (4, "live", "accepted"), (5, "live", "landed")))
            with closing(sqlite3.connect(conn.history_archive_path)) as archive, archive:
                archive.executemany("INSERT INTO v2_send_receipts(receipt_rowid," + columns, receipts(
                    (1, "archived", "accepted"), (2, "archived", "landed"), (3, "both", "accepted")))

        await h.store.submit(seed)
        monkeypatch.setattr(thread_native, "unfiled", traced)
        assert tid in await rows(h, **BROWSE)
        assert found == [tid] * 3  # every message once, not once for each receipt
        [plan] = plans
        # Only the list of served Chats is read whole.
        assert {step for step in plan if "AUTOMATIC" in step or step.startswith("SCAN")} <= {
            "SCAN c", "SCAN v2_thread_former_chats"}, plan
        for index in ("idx_history_receipt_", "idx_archive_receipt_"):
            assert [step for step in plan if index in step and "(to_stream_id=?" in step], plan

    run(tmp_path, body)
