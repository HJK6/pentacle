"""Durable admission for an operator follow-up in an existing public thread.

This module reserves intent only. Dispatch and filing must consume this same
binding before the operation can be exposed on the wire.
"""

import hashlib

import thread_direct
import thread_leads
import thread_registry
import thread_tags as tags


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_public_appends (
        request_id TEXT PRIMARY KEY NOT NULL,
        thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        operator TEXT NOT NULL, lead_stream_id TEXT NOT NULL,
        lead_generation TEXT NOT NULL, input_digest TEXT NOT NULL)""")


def reserve(conn, ledger, args, auth, *, is_standing=None):
    """Reserve the immutable target and payload in the caller's transaction."""
    actor = thread_direct.operator(auth)
    key = thread_direct._key(args.get("request_id"))
    body = thread_direct._input(args.get("input"))
    identity = args.get("thread_id")
    if not isinstance(identity, str):
        raise ValueError("thread_not_found")
    # Absence or ambiguity of the standing-review classifier is not evidence
    # that a source is public. The owning feature supplies the real hook.
    if is_standing is None:
        raise ValueError("thread_public_append_audience_unavailable")
    try:
        standing = is_standing(conn, identity)
    except Exception as exc:
        raise ValueError("thread_public_append_audience_unavailable") from exc
    if standing is not False:
        raise ValueError("thread_public_append_unauthorized" if standing is True
                         else "thread_public_append_audience_unavailable")
    thread_registry.require_enabled(conn)
    current = thread_registry._show(conn, ledger.composite_stream, identity)
    if thread_direct.audience(conn, identity) is not None:
        raise ValueError("thread_public_append_unauthorized")
    if current["state"] != "open" or current.get("merged_into") is not None:
        raise ValueError("thread_transition_invalid")
    lead = thread_leads.current_lead(conn, identity)
    if lead is None or args.get("expected_lead") != lead or not thread_leads.seat_active(conn, **lead):
        raise ValueError("thread_public_append_stale_lead")
    if tags.setting(conn, tags.FILING) != "on":
        raise ValueError("thread_public_append_filing_disabled")
    digest = hashlib.sha256(body.encode()).hexdigest()
    expected = (identity, actor, lead["stream_id"], lead["generation"], digest)
    prior = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()
    if prior is not None:
        actual = tuple(prior[k] for k in ("thread_id", "operator", "lead_stream_id", "lead_generation", "input_digest"))
        if actual != expected:
            raise ValueError("thread_public_append_request_conflict")
        return dict(prior)
    if tags.receipt_rows(conn, key, lead["stream_id"]).fetchone() is not None:
        raise ValueError("thread_public_append_request_conflict")
    conn.execute("INSERT INTO v2_thread_public_appends VALUES (?,?,?,?,?,?)", (key, *expected))
    return dict(conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone())
