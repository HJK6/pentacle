"""An input window reads a session back to the preceding final and no further."""

from datetime import datetime, timezone
import json
import sqlite3

import pytest

from retention import ARCHIVE_IDENTITY_INDEX, ensure_archive_table
from store import SESSION_EVENT_TAIL_DDL, SESSION_EVENT_TAIL_IDENTITY_DDL, SESSION_EVENT_TAIL_INDEX_DDL
from test_thread_filing import LANDING, ROOT, add_event, initialize_start, insert_receipt
from test_thread_publish_tags import run
from thread_filing import ThreadLedgerFiling
import thread_tags as tags
import thread_turn_boundary as boundary

SEAT, BIRTH = "fixture-host:v2-test", "session-birth"
FINAL = {"transport": "claude-jsonl", "stop_reason": "end_turn"}
LIVE, ARCHIVE = "main", "receipt_archive"
NOW = datetime(2026, 1, 2, 1, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    path = tmp_path / "archive.db"
    ensure_archive_table(path, SESSION_EVENT_TAIL_DDL, "session_event_tail")
    conn = sqlite3.connect(tmp_path / "store.db", timeout=0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    for statement in (SESSION_EVENT_TAIL_DDL, SESSION_EVENT_TAIL_INDEX_DDL, SESSION_EVENT_TAIL_IDENTITY_DDL):
        conn.execute(statement)
    conn.execute("ATTACH DATABASE ? AS receipt_archive", (str(path),))
    conn.execute(f"CREATE INDEX receipt_archive.{ARCHIVE_IDENTITY_INDEX} "
                 "ON session_event_tail(stream_id,session_created_at,identity)")
    monkeypatch.setattr(tags, "archived_event_table", lambda _: "receipt_archive.session_event_tail")
    yield conn
    conn.close()


def add(conn, number, kind, place=LIVE, *, text="", body=None, when=None, **raw):
    body = body or json.dumps({"kind": kind, "text": text, "raw": {"source_session_identity": "native", **raw}})
    conn.execute(f"INSERT INTO {place}.session_event_tail VALUES (?,?,?,?,?,?,0,?)",
                 (number, SEAT, BIRTH, f"key-{number}", body,
                  when or f"2026-01-01T00:{number // 60:02}:{number % 60:02}Z", f"identity-{number}"))


def window(conn, **options):
    found = boundary.input_window(conn, SEAT, BIRTH, **options)
    return found and ([row["event_id"] for row in found[0]], found[1] and found[1]["event_id"])


def event(conn, number):
    return conn.execute("SELECT * FROM main.session_event_tail WHERE event_id=?", (number,)).fetchone()


@pytest.mark.parametrize("place", [LIVE, ARCHIVE])
def test_the_turn_before_the_preceding_final_is_not_read(conn, place):
    """The reader may step one matching event ahead, so the unreadable one is a turn away."""
    add(conn, 1, "USER", place, body="unreadable")
    add(conn, 2, "USER", place)
    add(conn, 3, "ASSIST_TEXT", place, **FINAL)
    add(conn, 4, "USER", place)
    add(conn, 5, "TOOL_RESULT")
    add(conn, 6, "ASSIST_TEXT", **FINAL)
    assert window(conn, final=event(conn, 6)) == ([4], 3)


@pytest.mark.parametrize("damaged,stops", [(1, False), (2, True), (3, True)])
def test_a_conflict_stops_only_the_window_that_reads_it(conn, damaged, stops):
    for place in (LIVE, ARCHIVE):
        for number, kind, raw in ((1, "USER", {}), (2, "ASSIST_TEXT", FINAL), (3, "USER", {})):
            add(conn, number, kind, place, text=place if number == damaged else "same", **raw)
    if stops:
        with pytest.raises(ValueError, match="^thread_status_event_proof_conflict$"):
            window(conn)
    else:
        assert window(conn) == ([3], 2)


def test_live_and_archived_events_form_one_window(conn):
    add(conn, 1, "ASSIST_TEXT", ARCHIVE, **FINAL)
    add(conn, 2, "USER", ARCHIVE)
    for place in (LIVE, ARCHIVE):
        add(conn, 3, "TELL", place)
    add(conn, 4, "USER", ARCHIVE, is_sidechain=True)
    add(conn, 5, "USER")
    add(conn, 6, "ASSIST_TEXT", **FINAL)
    assert window(conn) is None
    assert window(conn, final=event(conn, 6)) == ([2, 3, 5], 1)


@pytest.mark.parametrize("others,complete", [(103, True), (104, False), (105, False)])
def test_a_window_without_a_final_ends_at_the_row_budget(conn, others, complete):
    for number in range(1, others + 1):
        add(conn, number, "USER", ARCHIVE if number % 2 else LIVE, source_session_identity="other")
    add(conn, 200, "USER")
    assert window(conn, same_transcript=True) == (([200], None) if complete else None)


@pytest.fixture(params=["conflict", "time", "text"])
def failed(request, conn):
    """A window that fails after its first event. Its error is kept, as the store keeps it until its next call."""
    kind = request.param
    for place in (LIVE, ARCHIVE):    # Neither read may be at its end when the error comes.
        for number in (1, 2, 3):
            add(conn, number, "USER", place)
    add(conn, 4, "USER", body="unreadable" if kind == "text" else None)
    add(conn, 5, "ASSIST_TEXT" if kind == "time" else "TELL", **FINAL)
    add(conn, 6, "USER", when="not a time" if kind == "time" else None)
    if kind == "conflict":
        add(conn, 6, "USER", ARCHIVE, text="other")
    add(conn, 7, "TELL")
    conn.commit()

    def fail():
        with pytest.raises((ValueError, sqlite3.OperationalError)) as error:
            window(conn)
        return error
    return fail


def commit_elsewhere(tmp_path):
    other = sqlite3.connect(tmp_path / "store.db", timeout=0)
    with other:
        other.execute("INSERT INTO session_event_tail VALUES (900,'other','','key','{}','',0,NULL)")
    other.close()


def test_a_failed_window_leaves_the_writer_free(conn, failed, tmp_path):
    with pytest.raises(RuntimeError), conn:
        conn.execute("BEGIN IMMEDIATE")
        kept = failed()
        raise RuntimeError
    commit_elsewhere(tmp_path)
    conn.execute("BEGIN IMMEDIATE")
    conn.rollback()
    conn.execute("DETACH DATABASE receipt_archive")
    assert kept.value


def test_a_failed_window_leaves_no_old_snapshot(conn, failed, tmp_path):
    conn.execute("BEGIN")
    kept = failed()
    conn.rollback()
    commit_elsewhere(tmp_path)
    assert conn.execute("SELECT count(*) FROM main.session_event_tail WHERE event_id=900").fetchone()[0] == 1
    assert kept.value


@pytest.mark.parametrize("side", ["reader", "writer"])
def test_a_failed_reply_check_leaves_the_store_free(tmp_path, side):
    """The same through the store's own reader and writer, which keep the error of the last call."""
    async def body(h):
        def seed(conn):
            path = conn.history_archive_path
            ensure_archive_table(path, SESSION_EVENT_TAIL_DDL, "session_event_tail")
            with conn:
                initialize_start(conn)
                for minute in (6, 7, 8):    # The reads must not be at their end when the error comes.
                    add_event(conn, "TELL", f"2026-01-02T00:0{minute}:00Z")
                source = add_event(conn, "USER", "2026-01-02T00:10:00Z")
                add_event(conn, "ASSIST_TEXT", "2026-01-02T00:20:00Z", **FINAL)
                insert_receipt(conn, 1, meta={"_input_proof": {
                    "proof_event_id": source, "proof_session_created_at": "session-birth"}})
                conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,happened_at,reply_state)
                    VALUES ('reply',?,'request-1',?,'waiting')""", (ROOT, LANDING))
                row = conn.execute("SELECT * FROM session_event_tail WHERE event_id=?", (source,)).fetchone()
            archive = sqlite3.connect(path)
            with archive:
                archive.execute("INSERT INTO session_event_tail VALUES (?,?,?,?,?,?,?,?)",
                                [*row[:4], row["event_json"].replace('"text": "USER"', '"text": "other"'), *row[5:]])
            archive.close()
        await h.store.submit(seed)

        filing = ThreadLedgerFiling(h.ledger)
        with pytest.raises(ValueError, match="^thread_status_event_proof_conflict$"):
            await filing._ask_replies(NOW)
        commit_elsewhere(tmp_path)

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return count(conn)

        def count(conn):
            return conn.execute("SELECT count(*) FROM main.session_event_tail WHERE event_id=900").fetchone()[0]
        assert await (h.store.submit(write) if side == "writer" else h.store.read_feature(count, slow=True)) == 1
    run(tmp_path, body)


def test_shared_final_search_matches_independent_searches_across_archive_and_transcripts(conn):
    from thread_filing import first_native_final

    for n in (1, 2, 5, 6, 9, 10):
        add(conn, n, "USER")
    add(conn, 3, "USER", source_session_identity="other")
    add(conn, 4, "ASSIST_TEXT", ARCHIVE, **FINAL)
    add(conn, 7, "ASSIST_TEXT", ARCHIVE, source_session_identity="other", **FINAL)
    add(conn, 8, "ASSIST_TEXT", **FINAL)
    archived = "receipt_archive.session_event_tail"
    windows = {}
    # Filing order is by request key and can go backwards in event order.
    for n, expected in [(5, 8), (6, 8), (1, 4), (2, 4), (3, 7), (9, None), (10, None), (5, 8)]:
        source = event(conn, n)
        final = first_native_final(conn, source, archived, windows)
        assert final == first_native_final(conn, source, archived)
        assert (final and final["event_id"]) == expected


@pytest.mark.parametrize("case", ["two", "no-request", "tell", "previous-final", "next-final"])
def test_only_native_questions_can_cross_a_clock_step(conn, case):
    add(conn, 1, "ASSIST_TEXT", **FINAL)
    for number, second in [(2, 3), (3, 2)]:
        kind = "TELL" if case == "tell" and number == 3 else "USER"
        if case == "previous-final":
            second = number - 2
        if case == "next-final":
            second = number + 2
        request = None if case == "no-request" and number == 2 else str(number)
        body = json.dumps(dict(kind=kind, request_id=request, text="input", raw={"source_session_identity": "native"}))
        add(conn, number, kind, body=body, when=f"2026-01-01T00:00:0{second}Z")
    add(conn, 4, "ASSIST_TEXT", **FINAL)
    assert window(conn, final=event(conn, 4)) is None
    assert window(conn, final=event(conn, 4), native_receipts=True) == (([2, 3], 1) if case == "two" else None)
