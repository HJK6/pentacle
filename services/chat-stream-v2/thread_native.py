"""Registered Chat evidence. The filing row remains the only pending state."""

import hashlib
import json

import store_routing as routing
import thread_answer
import thread_chat
import thread_filing as filing
import thread_tags as tags
import thread_turn_boundary as boundary


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_native_declarations (
        stream TEXT NOT NULL, birth TEXT NOT NULL, previous INTEGER NOT NULL,
        selector TEXT NOT NULL UNIQUE, anchor TEXT NOT NULL, members TEXT NOT NULL,
        PRIMARY KEY(stream,birth,previous))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_native_finals (
        event_id INTEGER PRIMARY KEY, stream TEXT NOT NULL, thread_id TEXT NOT NULL,
        generation TEXT NOT NULL, selector TEXT NOT NULL, event_hash TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_native_members (
        stream TEXT NOT NULL, request_id TEXT NOT NULL, receipt_id TEXT NOT NULL,
        source_event INTEGER NOT NULL UNIQUE, source_hash TEXT NOT NULL,
        event_id INTEGER NOT NULL REFERENCES v2_thread_native_finals(event_id),
        PRIMARY KEY(stream,request_id))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_native_answer ON v2_thread_native_members(event_id)")


def body_hash(row):
    return hashlib.sha256(row["event_json"].encode()).hexdigest()


def _registered(conn, stream):
    return conn.execute("SELECT 1 FROM v2_thread_chats WHERE stream_id=?", (stream,)).fetchone() is not None


def _binding(conn, stream, generation=None):
    try:
        return thread_chat.send_binding(conn, stream, generation)
    except ValueError:
        return None


def _revision(conn, assignment, request, source, receipts, *, historical=False):
    stream, thread = assignment["stream_id"], assignment["thread_id"]
    event = json.loads(source["event_json"])
    receipt = next((r for r in receipts if tags.direct_receipt(r) and r["submission_confirmed"]), None)
    if not receipt or not receipts or receipt["receipt_id"] != receipts[0]["receipt_id"]:
        return None
    meta = json.loads(receipt["meta_json"])
    original = json.loads(receipts[0]["meta_json"]).get("_registered_chat")
    if (original != meta.get("_registered_chat") or original and (
            original["thread_id"] != thread or original["generation"] != assignment["generation"]
            or original["stream_id"] != stream or original["registration"] != assignment["registration"]
            or original["parent"] != assignment["parent"] or not historical and original != assignment)):
        return None
    if not assignment["registration"].startswith(thread_chat.DESK_CHAT):
        chat = thread_chat._plus(conn, thread)
        if not chat or chat["actor"] != receipt["actor_stream_id"]:
            return None
    proof = meta.get("_input_proof") or {}
    if (proof.get("proof_generation") != assignment["generation"] or event.get("receipt_id") != receipt["receipt_id"]
            or event.get("request_id") != request or receipt["actor_stream_id"] != receipts[0]["actor_stream_id"]):
        return None
    if not original:
        # For old claims require a witnessed registration predating admission.
        start = conn.execute("""SELECT position FROM v2_thread_filing_state
            WHERE source IN ('plus_started','desk_chat_started') AND subject_stream=? AND subject_id=?""",
            (stream, thread)).fetchone()
        if not start or receipts[0]["receipt_rowid"] <= start[0]:
            return None
        if not historical and conn.execute("""SELECT count(*) FROM v2_thread_events
                WHERE thread_id=? AND operation='lead_set'""", (thread,)).fetchone()[0] != 1:
            return None
    subject = ("direct_message", stream, request)
    if tags.live_tags(conn, subject) != [("thread", thread)]:
        return None
    tag = conn.execute(f"""SELECT id FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}
        AND retired_at IS NULL AND origin='default'""", subject).fetchone()
    if not tag:
        return None
    return [receipt["receipt_id"], source["event_id"], body_hash(source), receipt["actor_stream_id"], tag[0]]


def _proof(conn, stream, request):
    rows = tags.receipt_rows(conn, request, stream).fetchall()
    source = filing._proven_input(conn, rows, stream, tags.archived_event_table(conn), strict=True)
    return rows, source


def _complete(conn, assignment, birth, previous, final, revisions):
    """A landed queue row without its USER can still change the apparent interval."""
    stream = assignment["stream_id"]
    for row in tags.history_query(conn, f"""SELECT request_id,meta_json FROM {tags.RECEIPT_TABLE}
            WHERE to_stream_id=? AND actor_trusted=1 AND actor_stream_id LIKE 'operator:%'
            AND state='landed' AND submission_confirmed=1 AND reason='provider_queued'""",
            (stream,), receipt_stream=stream):
        if row["request_id"] in revisions:
            continue
        proof = json.loads(row["meta_json"]).get("_input_proof") or {}
        if (proof.get("proof_session_created_at"), proof.get("proof_generation")) != (birth, assignment["generation"]):
            continue
        if final and (proof.get("proof_watermark") or 0) >= final["event_id"]:
            continue
        _, user = _proof(conn, stream, row["request_id"])
        if not user or not previous or user["event_id"] > previous["event_id"]:
            return False
    return True


def window(conn, assignment, *, final=None):
    stream = assignment["stream_id"]
    seat = thread_chat._seat_conn(conn, stream)
    if not seat:
        return None
    birth = seat["created_at"]
    interval = boundary.input_window(conn, stream, birth, final=final)
    if interval is None:
        return None
    inputs, previous = interval
    revisions = {}
    for user in inputs:
        event = json.loads(user["event_json"])
        request = event.get("request_id")
        if event["kind"] != "USER" or not request or request in revisions:
            return None
        if not conn.execute(f"""SELECT 1 FROM v2_thread_filing_state f WHERE source='reply'
                AND subject_stream=? AND subject_id=? AND {routing.DIRECT_PENDING}""", (stream, request)).fetchone():
            return None
        rows, source = _proof(conn, stream, request)
        if source is None or source["event_id"] != user["event_id"]:
            return None
        revision = _revision(conn, assignment, request, user, rows)
        if not revision:
            return None
        revisions[request] = revision
    if (len({v[3] for v in revisions.values()}) != 1 or
            not _complete(conn, assignment, birth, previous, final, revisions)):
        return None
    return (stream, birth, previous["event_id"] if previous else 0), revisions


def pending(conn, thread, writer):
    assignment = _binding(conn, writer["stream_id"], writer["generation"])
    if assignment and assignment["thread_id"] == thread and (turn := window(conn, assignment)):
        key, revisions = turn
        return thread_answer.freeze(conn, "native", thread, assignment, writer["stream_id"], revisions,
                                    [json.dumps(key)])


def declare(conn, ledger, fields, writer):
    if not {"message_id", "reply_set", "next_final"} <= fields.keys() <= {
            "message_id", "reply_set", "next_final", "reply_subset"}:
        raise ValueError("thread_reply_invalid")
    anchor = fields["message_id"]
    members, frozen = thread_answer.select(conn, fields, "native", anchor)
    assignment = _binding(conn, writer["stream_id"], writer["generation"])
    if not assignment or assignment != frozen["assignment"] or assignment["parent"] != ledger.composite_stream:
        raise ValueError("thread_lead_unverified")
    digest = fields["reply_set"]
    saved = conn.execute("SELECT * FROM v2_thread_native_declarations WHERE selector=?", (digest,)).fetchone()
    if saved:
        if saved["anchor"] != anchor or json.loads(saved["members"]) != members:
            raise ValueError("thread_reply_conflict")
    else:
        turn = window(conn, assignment)
        if not turn or frozen["revisions"] != turn[1] or frozen["labels"] != [json.dumps(turn[0])]:
            raise ValueError("thread_reply_set_stale")
        if not conn.execute("INSERT OR IGNORE INTO v2_thread_native_declarations VALUES (?,?,?,?,?,?)",
                            (*turn[0], digest, anchor, json.dumps(members))).rowcount:
            raise ValueError("thread_reply_conflict")
    return dict(reply_set=digest, members=members, duplicate=bool(saved))


def decision(conn, row, archived):
    stream, request = row["subject_stream"], row["subject_id"]
    assignment = _binding(conn, stream)
    if not assignment:
        return None
    _, source = _proof(conn, stream, request)
    if not source:
        return None
    final = filing.first_native_final(conn, source, archived)
    if not final or tags.instant(final["event_ts"]) > tags.instant(row["happened_at"]) + filing.REPLY_WINDOW:
        return None
    turn = window(conn, assignment, final=final)
    if not turn or request not in turn[1]:
        return None
    key, revisions = turn
    declaration = conn.execute("""SELECT * FROM v2_thread_native_declarations
        WHERE stream=? AND birth=? AND previous=?""", key).fetchone()
    if declaration:
        args = dict(reply_set=declaration["selector"], reply_subset=json.loads(declaration["members"]))
        members, frozen = thread_answer.select(conn, args, "native", declaration["anchor"])
        if frozen["assignment"] != assignment or frozen["revisions"] != revisions or request not in members:
            return None
        selector = declaration["selector"]
    elif len(revisions) == 1:
        members, selector = [request], "singleton"
    else:
        return None
    if has_projection(conn, stream, final["event_id"]):
        return None
    return "native", (assignment, final, selector, {k: revisions[k] for k in members})


def has_projection(conn, stream, event):
    # Only an explicit reviewed union may reuse a pre-link projection.
    subject = ("direct_reply", stream, str(event))
    return bool(conn.execute("SELECT 1 FROM v2_thread_native_finals WHERE event_id=?", (event,)).fetchone()
        or conn.execute(f"SELECT 1 FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject).fetchone()
        or conn.execute(f"SELECT 1 FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}", subject).fetchone())


def commit(conn, assignment, final, selector, revisions, prior=()):
    stream, thread = assignment["stream_id"], assignment["thread_id"]
    event_id = final["event_id"]
    conn.execute("INSERT INTO v2_thread_native_finals VALUES (?,?,?,?,?,?)",
                 (event_id, stream, thread, assignment["generation"], selector, body_hash(final)))
    entry = tags.direct_reply_entry(final)
    if not prior:
        if not entry or tags.live_tags(conn, entry.subject):
            raise ValueError("thread_reply_conflict")
        tags.add_tags(conn, entry, [("thread", thread)], origin="default")
    routing.record_member_receipts(conn, stream, event_id, revisions, prior=prior)
