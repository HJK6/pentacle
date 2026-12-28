"""The thread ledger's two final-answer predicates agree with native filing for every provider."""
import json
import sqlite3

import pytest

import thread_filing
import thread_tags
import thread_turn_boundary


@pytest.mark.parametrize("transport,fields,expected", [
    ("cursor-stream-json", {"phase": "final_answer"}, False),
    ("codex-rollout", {"phase": "final_answer"}, True),
    ("codex-rollout", {"phase": "commentary"}, False),
    ("claude-jsonl", {"stop_reason": "end_turn"}, True),
    ("claude-jsonl", {"stop_reason": "tool_use"}, False),
])
def test_shared_final_matches_native_filing(transport, fields, expected):
    raw = {"transport": transport, "source_session_identity": "t1"}
    source, answer = {"kind": "USER", "raw": raw}, {"kind": "ASSIST_TEXT", "raw": {**raw, **fields}}
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("CREATE TABLE session_event_tail (event_id INTEGER PRIMARY KEY, stream_id TEXT, "
                     "session_created_at TEXT, event_json TEXT)")
        for event_id, event in enumerate((source, answer), 1):
            conn.execute("INSERT INTO session_event_tail VALUES (?, 'stream', 'birth', ?)", (event_id, json.dumps(event)))
        first = conn.execute("SELECT * FROM session_event_tail WHERE event_id=1").fetchone()
        native = thread_filing.first_native_final(conn, first, None) is not None
        sql = conn.execute(f"SELECT 1 FROM session_event_tail WHERE event_id=2 AND {thread_turn_boundary.FINAL}").fetchone() is not None
        assert (native, sql, thread_tags.is_turn_final(answer)) == (expected, expected, expected)
    finally:
        conn.close()


def test_cursor_answer_is_no_final_for_any_shared_reader(monkeypatch):
    """The readers that match a final answer by its phase alone must not meet one in a Cursor chat."""
    from cursor_stream_norm import normalize_cursor_stream_records
    from store import Store

    def said(kind, text):
        return {"type": kind, "message": {"role": kind, "content": [{"type": "text", "text": text}]}}

    lines = [said("user", "one"), said("assistant", "answer"), said("user", "two"), said("user", "three")]
    events = normalize_cursor_stream_records(list(enumerate(lines, 1)), host="h", session_name="chat", session_id="t1")
    assert [event["kind"] for event in events] == ["USER", "ASSIST_TEXT", "USER", "USER"]
    monkeypatch.setattr(thread_tags, "archived_event_table", lambda conn: None)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("CREATE TABLE session_event_tail (event_id INTEGER PRIMARY KEY, stream_id TEXT, "
                     "session_created_at TEXT, event_json TEXT)")
        for event_id, event in enumerate(events, 1):
            conn.execute("INSERT INTO session_event_tail VALUES (?, 'stream', 'birth', ?)", (event_id, json.dumps(event)))
        first = conn.execute("SELECT * FROM session_event_tail WHERE event_id=1").fetchone()
        assert thread_filing._finals_after(conn, 0, None) == {}
        assert [event["text"] for event in thread_turn_boundary._neighbors(conn, first)] == ["two", "three"]
        inputs = Store._assistant_turn_inputs_conn(None, conn, "stream", "birth", 4, "t1")
        assert [row["event_id"] for row in inputs] == [3, 1]
    finally:
        conn.close()
