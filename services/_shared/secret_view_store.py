"""Single-use approval records in the question database. Never store a reply or signature."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from _shared import secret_view as sv


def init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS secret_view_audit (
          id INTEGER PRIMARY KEY, at TEXT NOT NULL, question_id TEXT NOT NULL,
          attempt_id TEXT NOT NULL, asker TEXT NOT NULL, store TEXT NOT NULL, name TEXT NOT NULL,
          credential_id TEXT, key_fingerprint TEXT, outcome TEXT NOT NULL, UNIQUE(attempt_id, outcome))""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS secret_view_challenges (
          challenge_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, store TEXT NOT NULL, name TEXT NOT NULL,
          credential_id TEXT NOT NULL, key_id TEXT NOT NULL, key_fingerprint TEXT NOT NULL,
          asker_stream_id TEXT NOT NULL, asker_generation TEXT NOT NULL, nonce TEXT NOT NULL,
          expires_at INTEGER NOT NULL, state TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_secret_view_request ON secret_view_challenges(request_id, state)")
    # A crash after claiming an authorized read cannot re-enable the request.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_secret_view_once ON secret_view_challenges(request_id) "
                 "WHERE state IN ('reading','used','failed')")


def audit(conn, qid, asker, outcome, phone=None):
    if outcome not in sv.OUTCOMES:
        raise ValueError("invalid outcome")
    phone = phone or {}
    stored = conn.execute("SELECT envelope FROM agent_questions WHERE question_id=?", (qid,)).fetchone()
    view = json.loads(stored[0])["card"]["secret_view"]
    attempt = phone.get("challenge_id") or f"{outcome}:{qid}"
    insert = "INSERT OR IGNORE" if phone.get("keyless") else "INSERT"
    conn.execute(f"{insert} INTO secret_view_audit(at,question_id,attempt_id,asker,store,name,credential_id,"
                 "key_fingerprint,outcome) VALUES (?,?,?,?,?,?,?,?,?)",
                 (datetime.now(timezone.utc).isoformat(), qid, attempt, asker, view["store"], view["name"],
                  phone.get("credential_id"), phone.get("key_fingerprint"), outcome))


def asked_audit(conn, envelope):
    audit(conn, envelope["question_id"], envelope["producer_stream_id"], "asked")


def closing_audit(conn, question, outcome, *, credential_id=None):
    # Declining uses the authenticated session, not an approval key.
    audit(conn, question["question_id"], question["producer_stream_id"], outcome,
          {"credential_id": credential_id})
    conn.execute("DELETE FROM secret_view_challenges WHERE request_id=?", (question["question_id"],))


class ChallengeUsed(Exception):
    pass


def finish(conn, row, outcome, now):
    """Run inside resolve_notification's answer transaction. A lost commit releases nothing."""
    if outcome == "shown" and now >= row["expires_at"]:
        raise ChallengeUsed
    changed = conn.execute("UPDATE secret_view_challenges SET state=? WHERE challenge_id=? "
                           "AND request_id=? AND state='reading'",
                           ("used" if outcome == "shown" else "failed", row["challenge_id"], row["request_id"]))
    if changed.rowcount != 1:
        raise ChallengeUsed
    conn.execute("DELETE FROM secret_view_challenges WHERE request_id=?", (row["request_id"],))
    audit(conn, row["request_id"], row["asker_stream_id"],
          "could_not_read" if outcome == "failed" else outcome, row)


class SecretViewStoreMixin:
    def secret_view_no_key(self, qid, asker, credential):
        with self._lock, self._conn:
            self._require_open()
            audit(self._conn, qid, asker, "approval_refused",
                  {"challenge_id": json.dumps(["keyless", qid, credential]), "credential_id": credential,
                   "keyless": True})

    def secret_view_open_challenge(self, row, now, live_id):
        """Reuse a pending approval only on the same socket. A committed read bars all phones."""
        with self._lock, self._conn:
            self._require_open()
            self._conn.execute("BEGIN IMMEDIATE")
            qid = row["request_id"]
            # Closure removes challenge rows. An open racing the transaction must still lose.
            if not self._conn.execute("SELECT 1 FROM agent_questions WHERE question_id=? AND state='open'",
                                      (qid,)).fetchone():
                raise ChallengeUsed
            if self._conn.execute("SELECT 1 FROM secret_view_challenges WHERE request_id=? "
                                  "AND state IN ('reading','used','failed')", (qid,)).fetchone():
                raise ChallengeUsed
            if live_id:
                existing = self._conn.execute(
                    "SELECT * FROM secret_view_challenges WHERE challenge_id=? AND request_id=? "
                    "AND credential_id=? AND key_id=? AND key_fingerprint=? AND store=? AND name=? "
                    "AND state='pending' AND expires_at>?",
                    (live_id, qid, row["credential_id"], row["key_id"], row["key_fingerprint"],
                     row["store"], row["name"], now)).fetchone()
                if existing is not None:
                    return dict(existing)
            self._conn.execute("DELETE FROM secret_view_challenges WHERE request_id=? "
                               "AND credential_id=? AND state='pending'", (qid, row["credential_id"]))
            self._conn.execute("INSERT INTO secret_view_challenges VALUES "
                               "(:challenge_id,:request_id,:store,:name,:credential_id,:key_id,"
                               ":key_fingerprint,:asker_stream_id,:asker_generation,:nonce,:expires_at,'pending')", row)
            return row

    def secret_view_begin_try(self, cid, qid, credential, now):
        """Spend before verification. A bad signature requires another tap and nonce."""
        with self._lock, self._conn:
            self._require_open()
            changed = self._conn.execute(
                "UPDATE secret_view_challenges SET state='trying' WHERE challenge_id=? AND request_id=? "
                "AND credential_id=? AND state='pending' AND expires_at>?", (cid, qid, credential, now))
            if not changed.rowcount:
                raise ChallengeUsed
            cur = self._conn.execute("SELECT * FROM secret_view_challenges WHERE challenge_id=?", (cid,))
            return dict(zip([c[0] for c in cur.description], cur.fetchone()))

    def secret_view_refused(self, row):
        with self._lock, self._conn:
            self._require_open()
            changed = self._conn.execute(
                "DELETE FROM secret_view_challenges WHERE challenge_id=? AND state='trying'",
                (row["challenge_id"],))
            if changed.rowcount:
                audit(self._conn, row["request_id"], row["asker_stream_id"], "approval_refused", row)

    def secret_view_claim_read(self, cid, now):
        with self._lock, self._conn:
            self._require_open()
            changed = self._conn.execute(
                "UPDATE secret_view_challenges SET state='reading' WHERE challenge_id=? AND state='trying' "
                "AND expires_at>? AND EXISTS (SELECT 1 FROM agent_questions WHERE question_id=secret_view_challenges.request_id "
                "AND state='open')", (cid, now))
            if changed.rowcount != 1:
                raise ChallengeUsed

    def secret_view_abandoned(self, running):
        """Recover interrupted verification attempts and reads without racing active handlers."""
        with self._lock:
            self._require_open()
            cur = self._conn.execute("SELECT * FROM secret_view_challenges WHERE state IN ('trying','reading')")
            columns = [c[0] for c in cur.description]
            return [dict(zip(columns, row)) for row in cur if row[0] not in running]

    def secret_view_audit_rows(self):
        with self._lock:
            self._require_open()
            cur = self._conn.execute("SELECT * FROM secret_view_audit ORDER BY id")
            return [dict(zip([c[0] for c in cur.description], row)) for row in cur]
