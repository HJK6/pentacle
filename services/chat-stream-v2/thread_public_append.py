"""Durable admission for an operator follow-up in an existing public thread.

This module reserves intent only. Dispatch and filing must consume this same
binding before the operation can be exposed on the wire.
"""

import hashlib
import json

import thread_direct
import thread_leads
import thread_registry
import thread_tags as tags


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_public_origins (
        thread_id TEXT PRIMARY KEY NOT NULL REFERENCES v2_threads(thread_id),
        stream_id TEXT NOT NULL, actor TEXT NOT NULL, actor_generation TEXT NOT NULL,
        opening_sequence INTEGER UNIQUE NOT NULL REFERENCES v2_thread_events(sequence))""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS v2_thread_public_origins_no_update
        BEFORE UPDATE ON v2_thread_public_origins BEGIN SELECT RAISE(ABORT,'immutable thread origin'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS v2_thread_public_origins_no_delete
        BEFORE DELETE ON v2_thread_public_origins BEGIN SELECT RAISE(ABORT,'immutable thread origin'); END""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_public_appends (
        request_id TEXT PRIMARY KEY NOT NULL,
        thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        operator TEXT NOT NULL, lead_stream_id TEXT NOT NULL,
        lead_generation TEXT NOT NULL, input_digest TEXT NOT NULL)""")


def record_public_open(conn, stream, identity, actor, generation):
    """Record a newly created desk opening in its registry transaction."""
    if not all(isinstance(value, str) and value for value in (stream, identity, actor, generation)):
        raise ValueError("thread_public_append_audience_unavailable")
    row = conn.execute("""SELECT e.sequence,e.actor,e.actor_generation,t.stream_id
        FROM v2_thread_events e JOIN v2_threads t USING(thread_id)
        WHERE e.thread_id=? AND e.operation='opened'""", (identity,)).fetchall()
    if (len(row) != 1 or (row[0]["stream_id"], row[0]["actor"], row[0]["actor_generation"])
            != (stream, actor, generation) or thread_direct.audience(conn, identity) is not None):
        raise ValueError("thread_public_append_audience_unavailable")
    conn.execute("INSERT INTO v2_thread_public_origins VALUES (?,?,?,?,?)",
                 (identity, stream, actor, generation, row[0]["sequence"]))


def ordinary_sources(conn, ledger, identity):
    """Require an immutable positive origin for every linked thread source."""
    if ledger.composite is None or not ledger.composite_stream:
        raise ValueError("thread_public_append_audience_unavailable")
    try:
        canonical = thread_registry.canonical_thread_id(conn, identity)
        sources = thread_registry.thread_source_ids(conn, identity)
    except (TypeError, ValueError) as exc:
        raise ValueError("thread_public_append_audience_unavailable") from exc
    if not sources or sources[0] != canonical or identity not in sources:
        raise ValueError("thread_public_append_audience_unavailable")
    for source in sources:
        row = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (source,)).fetchone()
        openings = conn.execute("""SELECT sequence,actor,actor_generation FROM v2_thread_events
            WHERE thread_id=? AND operation='opened' ORDER BY sequence""", (source,)).fetchall()
        origin = conn.execute("SELECT * FROM v2_thread_public_origins WHERE thread_id=?", (source,)).fetchone()
        if (row is None or row["stream_id"] != ledger.composite_stream or len(openings) != 1
                or origin is None or (origin["stream_id"], origin["actor"], origin["actor_generation"],
                                      origin["opening_sequence"]) != (
                    row["stream_id"], openings[0]["actor"], openings[0]["actor_generation"], openings[0]["sequence"])
                or not origin["actor"] or not origin["actor_generation"]
                or thread_direct.audience(conn, source) is not None):
            raise ValueError("thread_public_append_unauthorized")
        for tag in conn.execute("""SELECT DISTINCT subject_stream FROM v2_thread_tags
                WHERE target_kind='thread' AND target_id=? AND retired_at IS NULL""", (source,)):
            stream = tag[0]
            if stream and (thread_direct.reserved_name(stream) or thread_direct.membership(conn, stream) is not None):
                raise ValueError("thread_public_append_unauthorized")
    return sources


def reserve(conn, ledger, args, auth, *, is_standing=None):
    """Reserve the immutable target and payload in the caller's transaction."""
    actor = thread_direct.operator(auth)
    key = thread_direct._key(args.get("request_id"))
    body = thread_direct._input(args.get("input"))
    identity = args.get("thread_id")
    if not isinstance(identity, str):
        raise ValueError("thread_not_found")
    thread_registry.require_enabled(conn)
    sources = ordinary_sources(conn, ledger, identity)
    # A future standing integration must install its authoritative classifier;
    # unknown or unavailable results must never be read as ordinary.
    if is_standing is not None:
        for source in sources:
            try:
                standing = is_standing(conn, source)
            except Exception as exc:
                raise ValueError("thread_public_append_audience_unavailable") from exc
            if standing is not False:
                raise ValueError("thread_public_append_unauthorized" if standing is True
                                 else "thread_public_append_audience_unavailable")
    digest = hashlib.sha256(body.encode()).hexdigest()
    prior = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()
    if prior is not None:
        if prior["operator"] != actor or prior["thread_id"] != identity:
            raise ValueError("thread_public_append_unauthorized")
        expected_lead = {"stream_id": prior["lead_stream_id"], "generation": prior["lead_generation"]}
        if prior["input_digest"] != digest or args.get("expected_lead") != expected_lead:
            raise ValueError("thread_public_append_request_conflict")
        status = reconcile(conn, ledger, args, auth, is_standing=is_standing)
        # A replay can read its own evidence, but it does not grant permission
        # to submit again. A later delivery path must re-admit before effects.
        return dict(prior) | {"reconcile_only": True, "state": status["state"]}
    current = thread_registry._show(conn, ledger.composite_stream, identity)
    if current["state"] != "open" or current.get("merged_into") is not None:
        raise ValueError("thread_transition_invalid")
    lead = thread_leads.current_lead(conn, identity)
    if lead is None or args.get("expected_lead") != lead or not thread_leads.seat_active(conn, **lead):
        raise ValueError("thread_public_append_stale_lead")
    if tags.setting(conn, tags.FILING) != "on":
        raise ValueError("thread_public_append_filing_disabled")
    expected = (identity, actor, lead["stream_id"], lead["generation"], digest)
    if tags.receipt_rows(conn, key, lead["stream_id"]).fetchone() is not None:
        raise ValueError("thread_public_append_request_conflict")
    conn.execute("INSERT INTO v2_thread_public_appends VALUES (?,?,?,?,?,?)", (key, *expected))
    return dict(conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()) | {"reconcile_only": False}


def reconcile(conn, ledger, args, auth, *, is_standing=None):
    """Read one reservation without authorizing another physical send."""
    actor = thread_direct.operator(auth)
    key = thread_direct._key(args.get("request_id"))
    row = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()
    if row is None or row["operator"] != actor or row["thread_id"] != args.get("thread_id"):
        raise ValueError("thread_public_append_unauthorized")
    sources = ordinary_sources(conn, ledger, row["thread_id"])
    if is_standing is not None:
        for source in sources:
            try:
                standing = is_standing(conn, source)
            except Exception as exc:
                raise ValueError("thread_public_append_audience_unavailable") from exc
            if standing is not False:
                raise ValueError("thread_public_append_unauthorized" if standing is True
                                 else "thread_public_append_audience_unavailable")
    receipts = tags.receipt_rows(conn, key, row["lead_stream_id"]).fetchall()
    matching = [receipt for receipt in receipts if receipt["actor_trusted"] == 1
                and receipt["actor_stream_id"] == actor and isinstance(receipt["display_text"], str)
                and hashlib.sha256(receipt["display_text"].encode()).hexdigest() == row["input_digest"]]
    landed = next((receipt for receipt in matching if receipt["submission_confirmed"] == 1
                   and receipt["state"] == receipt["delivery"] == "landed"), None)
    proof_rows = []
    for receipt in matching:
        if landed is None or receipt["receipt_id"] != landed["receipt_id"]:
            continue
        try:
            meta = json.loads(receipt["meta_json"] or "{}")
            evidence = meta.get("_input_proof") or {}
            if (evidence.get("proof_generation") == row["lead_generation"]
                    and type(evidence.get("proof_event_id")) is int and evidence["proof_event_id"] > 0
                    and isinstance(evidence.get("proof_session_created_at"), str)
                    and evidence["proof_session_created_at"]):
                proof_rows.append(receipt)
        except (TypeError, ValueError, AttributeError):
            continue
    from thread_filing import _proven_input
    proof = _proven_input(conn, proof_rows, row["lead_stream_id"], tags.archived_event_table(conn)) if proof_rows else None
    return {"thread_id": row["thread_id"], "request_id": key,
            "state": "landed" if landed is not None and proof else "unresolved"}
