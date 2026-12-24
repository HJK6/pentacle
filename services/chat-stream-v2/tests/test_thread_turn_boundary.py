"""An input window reads a session back to the preceding final and no further."""

import json
import sqlite3

import pytest

from retention import ARCHIVE_IDENTITY_INDEX, ensure_archive_table
from store import SESSION_EVENT_TAIL_DDL, SESSION_EVENT_TAIL_IDENTITY_DDL, SESSION_EVENT_TAIL_INDEX_DDL
import thread_tags as tags
import thread_turn_boundary as boundary

SEAT, BIRTH = "fixture-host:v2-test", "session-birth"
FINAL = {"transport": "claude-jsonl", "stop_reason": "end_turn"}
LIVE, ARCHIVE = "main", "receipt_archive"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    path = tmp_path / "archive.db"
    ensure_archive_table(path, SESSION_EVENT_TAIL_DDL, "session_event_tail")
    conn = sqlite3.connect(tmp_path / "store.db")
    conn.row_factory = sqlite3.Row
    for statement in (SESSION_EVENT_TAIL_DDL, SESSION_EVENT_TAIL_INDEX_DDL, SESSION_EVENT_TAIL_IDENTITY_DDL):
        conn.execute(statement)
    conn.execute("ATTACH DATABASE ? AS receipt_archive", (str(path),))
    conn.execute(f"CREATE INDEX receipt_archive.{ARCHIVE_IDENTITY_INDEX} "
                 "ON session_event_tail(stream_id,session_created_at,identity)")
    monkeypatch.setattr(tags, "archived_event_table", lambda _: "receipt_archive.session_event_tail")
    yield conn
    conn.close()


def add(conn, number, kind, place=LIVE, *, text="", body=None, **raw):
    body = body or json.dumps({"kind": kind, "text": text, "raw": {"source_session_identity": "native", **raw}})
    conn.execute(f"INSERT INTO {place}.session_event_tail VALUES (?,?,?,?,?,?,0,?)",
                 (number, SEAT, BIRTH, f"key-{number}", body, f"2026-01-01T00:{number // 60:02}:{number % 60:02}Z",
                  f"identity-{number}"))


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
