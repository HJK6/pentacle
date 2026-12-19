"""Owner-authorized recovery of a private answer refused before any native tell."""
import json

import thread_tags as tags


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_direct_answers (
        attempt_id INTEGER NOT NULL REFERENCES v2_thread_direct_attempts(attempt_id),
        notification_id TEXT NOT NULL, question_id TEXT NOT NULL, notice_id TEXT NOT NULL,
        acknowledged INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(attempt_id, notification_id))""")
    if "acknowledged" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_thread_direct_answers)")}:
        conn.execute("ALTER TABLE v2_thread_direct_answers ADD COLUMN acknowledged INTEGER NOT NULL DEFAULT 0")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_answers_pending
                    ON v2_thread_direct_answers(acknowledged) WHERE acknowledged=0""")


def pending(conn, path, lead):
    if not lead or not path:
        return []
    # Questions retain the original asking generation even when delivery moves.
    transferred = [r[0] for r in conn.execute("""SELECT d.notification_id FROM v2_thread_direct_answers d
        JOIN v2_thread_direct_attempts a USING(attempt_id) WHERE a.stream_id=? AND a.generation=?""",
                                               (lead["stream_id"], lead["generation"]))]
    with tags.open_questions(path) as db:
        return db.execute("""SELECT q.*, n.resolution FROM agent_questions q
            LEFT JOIN notifications n USING(notification_id)
            WHERE (q.producer_stream_id=? OR q.notification_id IN (SELECT value FROM json_each(?)))
            AND q.state IN ('open','answered')""", (lead["stream_id"], json.dumps(transferred))).fetchall()


def _unsent(conn, nid, lead):
    # A terminal generation refusal occurs in the queue guard before transport.
    # Fail closed on any earlier attempt, lease, proof, tell or other disposition.
    notice = conn.execute("""SELECT * FROM v2_outbound_notices n WHERE n.kind='notification_answer'
        AND n.recipient_stream_id=? AND json_extract(n.metadata,'$.notification_id')=?
        AND json_extract(n.metadata,'$.producer_session_generation')=?
        AND n.terminal_at IS NOT NULL AND n.terminal_reason='question_producer_gone'
        AND n.attempts=1 AND n.lease_owner IS NULL AND n.proof_binding IS NULL AND n.delivered_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=n.tell_id)""",
                          (lead["stream_id"], nid, lead["generation"])).fetchone()
    if not notice:
        raise ValueError("thread_direct_question_pending")
    return notice


def reserve(conn, path, lead, attempt, requested):
    questions = pending(conn, path, lead)
    if set(requested) != {row["question_id"] for row in questions}:
        raise ValueError("thread_direct_question_pending")
    for row in questions:
        resolution = json.loads(row["resolution"] or "{}")
        if (row["state"] != "answered" or resolution.get("delivery_status") != "failed"
                or resolution.get("delivery_reason") != "question_producer_gone"):
            raise ValueError("thread_direct_question_pending")
        notice = _unsent(conn, row["notification_id"], lead)
        if json.loads(notice["metadata"])["question_id"] != row["question_id"]:
            raise ValueError("thread_direct_question_pending")
        conn.execute("""INSERT INTO v2_thread_direct_answers
                     (attempt_id,notification_id,question_id,notice_id) VALUES (?,?,?,?)""",
                     (attempt["attempt_id"], row["notification_id"], row["question_id"], notice["notice_id"]))


def check_replay(conn, attempt, requested):
    saved = {row[0] for row in conn.execute(
        "SELECT question_id FROM v2_thread_direct_answers WHERE attempt_id=?", (attempt["attempt_id"],))}
    if saved != set(requested):
        raise ValueError("thread_direct_request_conflict")


def bind(conn, attempt, generation):
    """Move the same notice and tell key in the transaction binding the replacement."""
    from store_host_transfer import _readdress

    previous = {"stream_id": attempt["previous_stream_id"], "generation": attempt["previous_generation"]}
    for row in conn.execute("SELECT * FROM v2_thread_direct_answers WHERE attempt_id=?", (attempt["attempt_id"],)):
        notice = _unsent(conn, row["notification_id"], previous)
        if notice["notice_id"] != row["notice_id"]:
            raise ValueError("thread_direct_question_pending")
        owner = dict(json.loads(notice["metadata"]), producer_stream_id=attempt["stream_id"],
                     producer_session_generation=generation)
        _readdress(conn, notice, attempt["stream_id"], owner)
        conn.execute("""UPDATE v2_outbound_notices SET terminal_at=NULL, terminal_reason=NULL,
                     last_error=NULL, next_action=NULL, next_attempt_at=0, attempts=0 WHERE notice_id=?""",
                     (notice["notice_id"],))


def recipient(conn, nid, producer):
    from thread_direct import membership
    identity = membership(conn, producer)
    if identity is None:
        return None
    return conn.execute("""SELECT a.* FROM v2_thread_direct_answers d
        JOIN v2_thread_direct_attempts a USING(attempt_id)
        JOIN v2_thread_direct_turns t USING(turn_id)
        WHERE d.notification_id=? AND t.thread_id=? AND a.generation IS NOT NULL
        ORDER BY a.attempt_id DESC LIMIT 1""", (nid, identity)).fetchone()


def waiting_for_input(conn, owner):
    from thread_direct import _receipt, audience, membership
    stream = owner["producer_stream_id"]
    attempt = recipient(conn, owner["notification_id"], stream)
    if attempt is None:
        return False
    turn = conn.execute("SELECT * FROM v2_thread_direct_turns WHERE turn_id=?", (attempt["turn_id"],)).fetchone()
    receipt, _ = _receipt(conn, turn, attempt, audience(conn, membership(conn, stream)))
    return not receipt or not receipt["submission_confirmed"] or receipt["delivery"] != "landed"


def completed(conn, after, limit):
    """Replay committed queue completions only. No send or queue claim occurs here."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_thread_direct_answers'").fetchone():
        return []
    return [dict(row) for row in conn.execute("""SELECT d.rowid AS transfer_row, n.*
        FROM v2_thread_direct_answers d JOIN v2_thread_direct_attempts a USING(attempt_id)
        JOIN v2_outbound_notices n ON n.notice_id=d.notice_id
        WHERE d.acknowledged=0 AND d.rowid>? AND n.kind='notification_answer'
        AND n.delivered_at IS NOT NULL AND n.terminal_at IS NULL AND n.recipient_stream_id=a.stream_id
        AND json_extract(n.metadata,'$.notification_id')=d.notification_id
        AND json_extract(n.metadata,'$.question_id')=d.question_id
        AND json_extract(n.metadata,'$.producer_session_generation')=a.generation
        ORDER BY d.rowid LIMIT ?""", (after, limit))]


def acknowledge(conn, notice_id, stream):
    # Both notifications-store writes are idempotent. Mark the matching transfer
    # last so a crash on either side of the store boundary is recoverable.
    with conn:
        conn.execute("""UPDATE v2_thread_direct_answers SET acknowledged=1
            WHERE notice_id=? AND attempt_id IN (SELECT attempt_id FROM v2_thread_direct_attempts
            WHERE stream_id=?)""", (notice_id, stream))
