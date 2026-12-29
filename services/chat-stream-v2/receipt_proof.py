"""Evidence-only receipt reconciliation; private preimages never leave verification."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

HOT_ROW_LIMIT = 60_000
ARCHIVE_USER_LIMIT = 5_000
ARCHIVE_SECONDS = 3.0
PENDING_DELIVERIES = frozenset({"accepted", "committed_pending_proof", "proof_pending", "proof_unavailable"})
#: A confirmed-death close ended this pasted, unproven send (S2 PR 3 sweep).
SWEPT_REASON = "seat_closed_unproven"
# Final for its message ID: the name may belong to another session by now.
STALE_RECIPIENT = "stale_session_generation"
IDENTITY_FIELDS = ("to_stream_id", "request_id", "receipt_id", "wire_digest", "display_text",
                   "content_kind", "attachments_json", "optimistic_id", "from_stream_id",
                   "actor_stream_id", "actor_trusted", "meta_json")


def unsubmitted(rows):
    from store import _attachment_failure_identity

    last = rows[-1]
    return (last["state"] == last["delivery"] == "not_landed"
            and all(not r["submission_confirmed"] and r["attempts"] in (None, 0)
                    and r["delivery"] in ("accepted", "not_landed") for r in rows)
            and (json.loads(last["meta_json"]).get("pool_input_not_started") is True
                 or _attachment_failure_identity(rows) is not None))


def never_arrived(rows):
    """An attempt that ended as not landed, with no input of the receiver bound to it."""
    last = rows[-1]
    return (last["state"] == last["delivery"] == "not_landed" and not any(
        r["submission_confirmed"] or (json.loads(r["meta_json"]).get("_input_proof") or {}).get(
            "proof_event_id") is not None for r in rows))


def winning_claim(conn, rows, *, interrupted=False):
    """Use only a unique winning physical claim after attempts that never arrived."""
    from store import _send_is_alias, _send_logical_identity, _send_attempt_lifecycle

    attempts = {}
    for row in rows:
        if _send_is_alias(row):
            return None
        attempts.setdefault(row["receipt_id"], []).append(row)
    if not attempts:
        return None
    *prior, winner = attempts.values()
    # At replacement only a possible input creates work. Once recorded,
    # its immutable interruption pointer survives a later transport result.
    if interrupted and unsubmitted(winner):
        return None
    claim = winner[0]
    if claim["state"] != "accepted" or claim["delivery"] != "accepted":
        return None
    scope = _send_attempt_lifecycle(conn, winner)
    for earlier in prior:
        first = earlier[0]
        if (not (unsubmitted(earlier) or never_arrived(earlier)) or earlier[-1]["receipt_rowid"] >= claim["receipt_rowid"]
                or first["state"] != "accepted" or _send_attempt_lifecycle(conn, earlier) != scope
                or _send_logical_identity(first) != _send_logical_identity(claim)
                or first["wire_digest"] != claim["wire_digest"]
                or json.loads(first["meta_json"]).get("_registered_chat") !=
                   json.loads(claim["meta_json"]).get("_registered_chat")):
            return None
    return claim


def verified_original_generation(value, target, request_id):
    if type(value) is dict and "protocol" in value:
        if set(value) != {"protocol", "logical_id", "target", "generation", "sequence"}:
            return None
        logical, committed, generation, sequence = (value[k] for k in
            ("logical_id", "target", "generation", "sequence"))
        if (value["protocol"] != "voice-v1" or
                type(logical) is not str or not re.fullmatch(
                    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", logical) or
                type(committed) is not str or not 1 <= len(committed) <= 160 or committed != target or
                type(generation) is not str or not 1 <= len(generation) <= 128 or
                type(sequence) is not int or not 1 <= sequence <= 1000):
            return None
        try:
            packed = json.dumps([logical, committed, generation, sequence],
                                ensure_ascii=False, separators=(",", ":"))
            expected = "voice-send-" + hashlib.sha256(packed.encode("utf-8")).hexdigest()[:40]
            return generation if hmac.compare_digest(expected, request_id) else None
        except (ValueError, TypeError, UnicodeError):
            return None
    # Preserve the original relay-only four-field derivation unchanged.
    if type(value) is not dict or set(value) != {"logical_id", "target", "generation", "sequence"}:
        return None
    logical, committed, generation, sequence = (value[k] for k in
                                               ("logical_id", "target", "generation", "sequence"))
    if (type(logical) is not str or not 1 <= len(logical) <= 256 or
            type(committed) is not str or committed != target or
            type(generation) is not str or not 1 <= len(generation) <= 128 or
            type(sequence) is not int or not 1 <= sequence <= 1000):
        return None
    try:
        expected = "dot-email-" + hashlib.sha256(
            (logical + committed + generation + str(sequence)).encode()).hexdigest()[:40]
        return generation if hmac.compare_digest(expected, request_id) else None
    except (ValueError, TypeError, UnicodeError):
        return None


def epoch(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def immutable_identity(row):
    # Admission owns client metadata. Delivery may add private proof and replay
    # provenance. Keep every other field, including unknown client keys.
    meta = row["meta_json"]
    try:
        decoded = json.loads(meta)
        if isinstance(decoded, dict):
            meta = json.dumps({k: v for k, v in decoded.items()
                               if k not in {"_input_proof", "_replay_source", "_send_lifecycle", "pool_input"}},
                              sort_keys=True, separators=(",", ":"))
    except (ValueError, TypeError):
        pass
    return tuple(meta if k == "meta_json" else row[k] for k in IDENTITY_FIELDS)


def pending(row):
    try:
        return (row["state"] == "accepted" and row["delivery"] in PENDING_DELIVERIES
                and row["reason"] != "front_desk_held" and row["content_kind"] == "text"
                and json.loads(row["attachments_json"]) == []
                and bool(row["wire_digest"]) and bool(row["display_text"]))
    except (ValueError, TypeError):
        return False


def proved_pending_precedence(rows):
    """Reuse confirmed delivery only within one immutable pending-only attempt."""
    proofs = [i for i, row in enumerate(rows) if row["state"] == "landed"
              and row["delivery"] == "landed" and row["submission_confirmed"]]
    if not proofs:
        return None, False
    i = proofs[-1]
    proof = rows[i]
    followers = rows[i + 1:]
    if followers and all(
            immutable_identity(r) == immutable_identity(proof) and
            (n in proofs or (r["state"] == "accepted" and
                             r["delivery"] in PENDING_DELIVERIES and
                             r["reason"] != "front_desk_held"))
            for n, r in enumerate(rows)):
        return proof, False
    return None, bool(followers)


def bound_input_proof(receipt, birth, generation):
    """Read ingest's durable, lifecycle-bound proof for this receipt."""
    meta = json.loads(receipt["meta_json"])
    binding = meta.get("_input_proof") if isinstance(meta, dict) else None
    if not isinstance(binding, dict):
        return None
    anchor = binding.get("proof_event_id")
    watermark = binding.get("proof_watermark")
    if (binding.get("proof_state") == "proven"
            and binding.get("to_stream_id") == receipt["to_stream_id"]
            and binding.get("proof_session_created_at") == birth
            and binding.get("proof_generation") == generation
            and binding.get("proof_watermark_state") == "reachable"
            and type(anchor) is int and type(watermark) is int
            and 0 <= watermark < anchor <= (1 << 63) - 1):
        return binding
    return None


def _exact_bound_tell(copies, receipt, binding):
    """All copies of the occurrence must agree on their identity and payload."""
    fields = ("event_id", "stream_id", "session_created_at", "event_key", "event_json", "identity")
    if len({tuple(row[field] for field in fields) for row in copies}) != 1:
        return False
    row = copies[0]
    if (row["stream_id"] != receipt["to_stream_id"]
            or row["session_created_at"] != binding["proof_session_created_at"]):
        return False
    event = json.loads(row["event_json"])
    if (not isinstance(event, dict) or event.get("kind") != "TELL"
            or event.get("stream_id") != receipt["to_stream_id"]
            or event.get("request_id") != receipt["request_id"]
            or event.get("receipt_id") != receipt["receipt_id"]
            or event.get("session_generation", binding["proof_generation"]) != binding["proof_generation"]):
        return False
    raw = event.get("raw")
    if not isinstance(raw, dict) or raw.get("tell_id") != receipt["request_id"]:
        return False
    wire = raw.get("peer_wire_text")
    return isinstance(wire, str) and wire == binding.get("wire_text") and (
        hashlib.sha256(wire.encode()).hexdigest() == binding.get("wire_sha256"))


def find_bound_event(conn, anchor, *, retained=False):
    table = "receipt_archive.session_event_tail" if retained else "session_event_tail"
    return conn.execute(
        f"SELECT *,json_extract(event_json,'$.kind') AS event_kind FROM {table} WHERE event_id=?",
        (anchor,)).fetchone()


def has_retained_event_tail(conn):
    return bool(conn.execute("SELECT 1 FROM pragma_database_list WHERE name='receipt_archive'").fetchone()
                and conn.execute("SELECT 1 FROM receipt_archive.sqlite_schema "
                                 "WHERE type='table' AND name='session_event_tail'").fetchone())


def revalidate_bound_tell(conn, hot, archive, receipt, binding):
    """Recheck a TELL at the writer decision against the current hot and retained rows."""
    anchor = binding["proof_event_id"]
    observed = [row for row in archive if row["event_id"] == anchor and "event_kind" in row]
    if hot is not None:
        observed.append(hot)
    if not any(row["event_kind"] == "TELL" for row in observed):
        return False

    # Receipt history already attached and validated this read-only archive.
    archived_events = conn.execute(
        "SELECT 1 FROM receipt_archive.sqlite_schema WHERE type='table' AND name='session_event_tail'"
    ).fetchone() is not None
    current = [row for row in (find_bound_event(conn, anchor),
                               find_bound_event(conn, anchor, retained=True) if archived_events else None)
               if row is not None]
    return bool(current) and _exact_bound_tell(observed + current, receipt, binding)


def scan_archive(path: Path, target: str, birth: str, claim: float | None, *,
                 anchor: int | None = None, scan_users: bool = True):
    if not path.is_file():
        return [], True
    deadline = time.monotonic() + ARCHIVE_SECONDS
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=ARCHIVE_SECONDS)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            rows = []
            if anchor is not None:
                row = find_bound_event(conn, anchor)
                if row is not None:
                    rows.append({**dict(row), "proof_store": "archive"})
                    if row["event_kind"] == "TELL":
                        return rows, True  # An exact TELL never needs the wider USER scan.
            if not scan_users:
                return rows, True
            cursor = conn.execute(
                "SELECT * FROM session_event_tail WHERE stream_id=? AND session_created_at=? "
                "AND recorded_at>=? AND json_extract(event_json,'$.kind')='USER'",
                (target, birth, claim))
            for count, row in enumerate(cursor):
                if count >= ARCHIVE_USER_LIMIT or time.monotonic() >= deadline:
                    return [], False
                rows.append({**dict(row), "proof_store": "archive"})
            return rows, True
    except (sqlite3.Error, OSError, ValueError):
        return [], False


def decide(rows, receipt, birth, claim, digest, *, generation):
    groups = {}
    for row in rows:
        try:
            event = json.loads(row["event_json"])
            if event.get("kind") != "USER" or float(row["recorded_at"]) < claim:
                continue
            # Retention copies an event before deleting it, so one physical
            # event (same id and bytes) can be found in both stores.
            key = row.get("identity") or (row["event_id"], row["event_json"])
            groups.setdefault(key, []).append((row, event))
        except (ValueError, TypeError, KeyError):
            return False, "lookup_incomplete"
    matches = 0
    for copies in groups.values():
        signatures, candidate = [], False
        for row, event in copies:
            text = event.get("text", "")
            when = epoch(event.get("timestamp") or row.get("event_ts"))
            if type(text) is not str:
                return False, "lookup_incomplete"
            wire = digest(text)
            match = text == receipt["display_text"] or wire == receipt["wire_digest"]
            candidate |= match
            event_generation = event.get("session_generation", generation)
            if not isinstance(event_generation, str):
                return False, "lifecycle_unproven"
            signatures.append((wire, when, row["session_created_at"], event.get("stream_id"),
                               event.get("request_id"), event.get("receipt_id"),
                               event_generation))
        if not candidate:
            continue
        if len(set(signatures)) != 1:
            return False, "conflicting_copies"
        _, when, lifecycle, target, request_id, receipt_id, event_generation = signatures[0]
        if lifecycle != birth or target != receipt["to_stream_id"] or event_generation != generation:
            return False, "lifecycle_unproven"
        if when is None or int(when) < claim:
            return False, "event_time_unproven"
        if ((request_id and request_id != receipt["request_id"]) or
                (receipt_id and receipt_id != receipt["receipt_id"])):
            return False, "stamped_other_request"
        matches += 1
    return (matches == 1, "proved" if matches == 1 else
            "ambiguous_identities" if matches > 1 else "no_proof")
