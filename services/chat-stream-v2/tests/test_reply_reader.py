"""Reply probes must leave contextual shows free, including at the read deadline."""
import asyncio
from datetime import datetime, timedelta
import json
import threading

import pytest

from store import FeatureReadTimeout, Store
from test_thread_filing import LANDING, ROOT, add_event, initialize_start, insert_receipt
from test_thread_publish_tags import run
from thread_filing import ThreadLedgerFiling
from thread_ledger import ThreadLedger

NOW = datetime.fromisoformat("2026-01-02T01:00:00Z")
FINAL = {"transport": "codex-rollout", "phase": "final_answer"}


def seed(conn):
    with conn:
        initialize_start(conn)
        for n in range(1, 204):
            insert_receipt(conn, n, request=f"send-{n:03}")


def replies(conn):
    return [tuple(row) for row in conn.execute("""SELECT subject_id,reply_state FROM v2_thread_filing_state
        WHERE source='reply' ORDER BY subject_id""")], [tuple(row) for row in conn.execute("""
        SELECT subject_stream,subject_id,target_kind,target_id FROM v2_thread_tags
        WHERE subject_kind='direct_reply' ORDER BY id""")]


@pytest.mark.parametrize("queued", [False, True])
def test_reply_retry_rechecks_the_same_page_and_survives_restart(tmp_path, monkeypatch, queued):
    async def body(h):
        await h.store.submit(seed)
        filing = ThreadLedgerFiling(h.ledger)
        assert await filing._ask_source("receipts") == 200
        assert await filing._ask_source("receipts") == 3
        assert await filing._ask_replies(NOW) == 200
        before = await h.store.submit(replies)
        assert len(before[0]) == 203 and not before[1]
        cursor = (ROOT, "send-200"), (ROOT, "send-203")
        assert (filing.reply_start, filing.reply_end) == cursor
        rest = filing.reply_rest.copy()
        read, decide = h.store._read_feature, filing._replies_decision
        writes, probes = [], []

        def changed(conn):
            # The held snapshot predates this proof. Request order reverses event order.
            with conn:
                for n in (203, 201):
                    source = add_event(conn, "USER", LANDING)
                    add_event(conn, "ASSIST_TEXT", LANDING, **FINAL)
                    insert_receipt(conn, n + 100, request=f"send-{n}", state="accepted", meta={
                        "_input_proof": {"proof_event_id": source, "proof_session_created_at": "session-birth"}})

        def observe(conn, start, end, *args, **kwargs):
            (probes if kwargs.get("probe") else writes).append((start, end))
            return decide(conn, start, end, *args, **kwargs)

        monkeypatch.setattr(filing, "_replies_decision", observe)
        for attempt in range(1 if queued else 2):
            release, entered = threading.Event(), threading.Event()
            readers = []
            blockers = []

            def hold(conn):
                entered.set()
                assert release.wait(10)

            async def short(reader, fn, deadline_s):
                readers.append(reader)
                if queued:
                    blockers.append(asyncio.create_task(read(reader, hold, None)))
                    assert await asyncio.to_thread(entered.wait, 5)

                def stalled(conn):
                    result = fn(conn)
                    hold(conn)
                    return result
                try:
                    return await read(reader, fn if queued else stalled, 0.2)
                except FeatureReadTimeout:
                    if queued or attempt:
                        await h.store.submit(changed)
                    raise

            with monkeypatch.context() as patch:
                patch.setattr(h.store, "_read_feature", short)
                task = asyncio.create_task(filing._ask_replies(NOW))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    if queued or attempt:
                        assert await task == 3
                        assert writes == [cursor]
                        assert filing.reply_start is filing.reply_end is None
                    else:
                        assert await task == 0
                        assert not writes
                        assert (filing.reply_start, filing.reply_end) == cursor
                    saved = await h.store.submit(replies)
                finally:
                    release.set()
                    await asyncio.gather(*blockers)
                    await read(readers[0], lambda conn: None, None)
                assert filing.reply_rest == rest
                assert saved == await h.store.submit(replies)
                if not writes:
                    assert saved == before
        assert probes == ([] if queued else [cursor, cursor])
        states, links = saved
        assert states == [(f"send-{n:03}", "filed" if n in (201, 203) else "waiting") for n in range(1, 204)]
        assert links == [(ROOT, "4", "none", ""), (ROOT, "2", "none", "")]
        assert h.store.stop()
        reopened = Store(str(tmp_path / "store.db"))
        reopened.start()
        try:
            ledger = ThreadLedger(reopened, h.composite)
            await ledger.initialize()
            fresh = ThreadLedgerFiling(ledger)
            assert await reopened.submit(replies) == saved
            expired = NOW + timedelta(days=2)
            assert [await fresh._ask_replies(expired) for _ in range(3)] == [200, 1, 0]
            assert await reopened.submit(replies) == ([(key, "no_reply" if state == "waiting" else state)
                                                       for key, state in states], links)
        finally:
            reopened.stop()
            h.store.start()
    run(tmp_path, body)


def test_final_search_skips_the_interval_already_checked_on_this_page(tmp_path, monkeypatch):
    import thread_filing

    async def body(h):
        def waiting(conn):
            with conn:
                initialize_start(conn)
                for n in range(1, 9):
                    event = add_event(conn, "USER", LANDING)
                    insert_receipt(conn, n, meta={"_input_proof": {
                        "proof_event_id": event, "proof_session_created_at": "session-birth"}})
        await h.store.submit(waiting)
        filing = ThreadLedgerFiling(h.ledger)
        assert await filing._ask_source("receipts") == 8
        searches = []
        original = thread_filing._first_final

        def observe(conn, table, *args, **kwargs):
            searches.append(table)
            return original(conn, table, *args, **kwargs)

        monkeypatch.setattr(thread_filing, "_first_final", observe)
        assert await filing._ask_replies(NOW) == 8
        assert searches.count("main.session_event_tail") == 1
        assert await filing._ask_replies(NOW) == 8
        assert searches.count("main.session_event_tail") == 1
        await h.store.submit(lambda conn: (add_event(conn, "ASSIST_TEXT", LANDING, **FINAL), conn.commit()))
        assert await filing._ask_replies(NOW) == 8
        assert searches.count("main.session_event_tail") == 2
        assert await h.store.submit(replies) == ([(f"request-{n}", "waiting") for n in range(1, 9)], [])
    run(tmp_path, body)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_contextual_show_during_filing_and_at_both_deadlines(tmp_path, monkeypatch, caplog):
    import server
    import store
    import thread_tags as tags
    from test_shared_answering import file_store
    from test_thread_plus_manual import show
    from test_thread_plus_title_lane import _run, unanswered_turn

    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with unanswered_turn(h, tmp_path, monkeypatch, "title_nudge") as (c, first):
            for name in (*tags.ROLLING_REQUIRES, tags.ROLLING):
                await h.store.put(name, "on")
            assert h.store._history_binding
            monkeypatch.setattr(server, "REQUEST_STORE_DIAG_SLOW_SECONDS", -1)
            caplog.set_level("INFO", logger="chat_streamd_v2.server")

            def records():
                return [json.loads(m.partition(" ")[2]) for m in caplog.messages
                        if m.startswith("request_store_diag ") and "thread_ledger.thread.show" in m]

            for case in ("filing", "queued", "running"):
                entered, release = threading.Event(), threading.Event()

                def hold(conn, *args, **kwargs):
                    entered.set()
                    assert release.wait(10)

                caplog.clear()
                with monkeypatch.context() as patch:
                    if case == "filing":
                        decide = c.filing._replies_decision

                        def held(*args, **kwargs):
                            hold(*args, **kwargs)
                            return decide(*args, **kwargs)

                        patch.setattr(c.filing, "_replies_decision", held)
                        blocker = asyncio.create_task(c.filing._ask_replies(NOW))
                    elif case == "queued":
                        blocker = asyncio.create_task(h.store._read_feature(h.store._operator, hold, None))
                    else:
                        blocker = None
                        original = h.store.read_feature

                        async def delayed(fn, **kwargs):
                            if kwargs.get("slow"):
                                return await original(hold, slow=True)
                            return await original(fn, **kwargs)
                        patch.setattr(h.store, "read_feature", delayed)
                    try:
                        if blocker:
                            assert await asyncio.to_thread(entered.wait, 5)
                        if case != "filing":
                            patch.setattr(store, "FEATURE_READ_DEADLINE_S", 0.2)
                        result = await asyncio.wait_for(show(c.client, c.tid), 1)
                        assert entered.is_set()
                        if case == "filing":
                            assert result["append_protocol"] == "composite_v2"
                            assert not blocker.done()
                        else:
                            assert result["error_code"] == "thread_ledger_source_unavailable"
                    finally:
                        release.set()
                        if blocker:
                            await blocker
                await h.store._read_feature(h.store._operator, lambda conn: None, None)
                async with asyncio.timeout(2):
                    while not records():
                        await asyncio.sleep(0.01)
                [row] = records()
                assert c.tid not in json.dumps(row)
                *earlier, read = row["reader_waits"]
                # Both reads of the request share the operator reader, so a held one stops the first.
                assert len(earlier) == (case != "queued")
                assert {wait["reader"] for wait in row["reader_waits"]} == {"operator"}
                assert read["timed_out"] == (case != "filing")
                if case == "queued":
                    assert 150 <= read["queue_ms"] <= 200 and read["execution_ms"] == 0
                if case == "running":
                    assert read["execution_ms"] > 0
                    assert read["queue_ms"] + read["execution_ms"] == pytest.approx(200, abs=10)
            assert await c.links() == {"first": first}
    _run(tmp_path, journey, front_desk=True)
