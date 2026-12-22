"""Durable, desk-only notice for refused promise actions."""

import hashlib
import json
import re

KIND = "thread_promise_refusal"
DIRECT_REQUIRED = "thread_promise_direct_required"
REASONS = {
    DIRECT_REQUIRED: "Use a separate post in the original conversation. Answer pending questions separately.",
    "thread_promise_unavailable": "Verify the current visible owner, original conversation and audience.",
    "assistant_owed_due_invalid": "Give a concrete future next update time in a separate post.",
    "assistant_owed_work_unmet": "Verify the promised result and its exact deployment receipt before posting.",
    "thread_promise_revision_conflict": "Read the current promise revision before posting.",
    "thread_promise_delivery_uncertain": "Reconcile the original reminder receipt. Hold any new send.",
}
FALLBACK = "Verify the authorized direct post and current promise state before trying again."


def _actor(auth):
    if auth.get("scoped_principal") or auth.get("dot_principal"):
        return None
    if auth.get("token_verified") is True and auth.get("session_generation") and auth.get("stream_id"):
        return auth["stream_id"]
    if auth.get("operator_authenticated") is True and auth.get("current_operator"):
        return auth.get("operator_principal")
    return None


def _request_key(action, args):
    # Only the declared logical identity contributes. Retries may arrive on a
    # different connection or with a new transport request_id.
    if action == "thread.post":
        return [args.get("thread_id"), args.get("key")]
    if action == "thread.reply":
        return [args.get("message_id"), args.get("state")]
    if action == "thread.answer.v2":
        return [args.get("thread_id"), args.get("original_request_id")]
    if action.startswith("assistant.owed."):
        return [args.get("owed_id") or args.get("publication_key") or args.get("message_id")]
    return [args.get("request_id")]


def _enqueue(conn, owner, action, actor, reference, code, oid=None, *, probe=False):
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn

    stream = owner.composite.config.stream_id
    digest = hashlib.sha256(json.dumps([stream, action, actor, reference], sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()
    key = KIND + ":" + digest
    if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (key,)).fetchone():
        return False
    if probe:
        return True
    seat = owner.binding(conn)
    target = seat.get("stream_id") or stream
    reason = code if code in REASONS else "thread_promise_refused"
    identifier = oid if oid else "request " + digest[:20]
    body = f"Promise action refused for {identifier} ({reason}). {REASONS.get(code, FALLBACK)}"
    _insert_outbound_notice_conn(conn, notice_id=key, kind=KIND, dedupe_key=key,
                                 recipient_stream_id=target, tell_id=key, body=ensure_notice_marker(key, body),
                                 source_stream_id=stream, episode_id=digest,
                                 metadata={"generation": seat.get("generation"), "guarded_input": True})
    return True


def record(conn, owner, action, args, auth, exc):
    actor = _actor(auth)
    if not actor or not owner:
        return
    from assistant_composite import primary_assistant_name
    if owner.composite.config.name != primary_assistant_name():
        return

    code = str(exc).split(":", 1)[0]
    oid = args.get("owed_id")
    # A raw caller can supply another conversation's ID. Only attach an ID the
    # current desk can already look up. Other failures carry an opaque reference.
    allowed_id = None
    if isinstance(oid, str) and re.fullmatch(r"owed-[0-9a-f]{12}", oid):
        from thread_promises import binding
        stream = owner.composite.config.stream_id
        seat = owner.binding(conn)
        if (actor, auth.get("session_generation")) == (seat.get("stream_id"), seat.get("generation")):
            if not binding(conn, oid) and conn.execute(
                    "SELECT 1 FROM v2_assistant_owed WHERE stream_id=? AND owed_id=?", (stream, oid)).fetchone():
                allowed_id = oid
            elif owner.home_scope(conn, auth):
                found = binding(conn, oid)
                if found and found["home"] and found["thread_id"] == owner.home_scope(conn, auth):
                    allowed_id = oid
    with conn:
        _enqueue(conn, owner, action, actor, _request_key(action, args), code, oid=allowed_id)


def uncertain(conn, owner, oid, revision, *, probe=False):
    return _enqueue(conn, owner, "promise.reminder", "daemon", [oid, revision],
                    "thread_promise_delivery_uncertain", oid, probe=probe)


def desk_pair(conn, front_desk):
    from assistant_composite import primary_assistant_name
    from store_lifecycle_authority import front_desk_principal

    if not front_desk or front_desk["name"] != primary_assistant_name():
        return None
    try:
        desk = front_desk_principal(conn, front_desk)
    except ValueError:
        return None
    return (desk["stream_id"], desk["session_generation"]) if desk else None


def retarget(conn, row, meta, front_desk):
    """An uncertain attempt remains bound to its original pane and tell key."""
    from thread_promise_notices import evidence
    state, _ = evidence(conn, row, meta)
    if state in {"unknown", "conflict", "delivered"}:
        return None
    pair = desk_pair(conn, front_desk)
    if not pair:
        return "defer"
    prior = row["recipient_stream_id"], meta.get("generation")
    saved = conn.execute("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (row["tell_id"],)).fetchone()
    if state == "negative" or state == "unreserved" and saved:
        # A negative receipt or an unreserved preparation proves no input.
        # Keep that receipt and issue a new physical key under the same notice.
        meta["prior_tell_id"] = row["tell_id"]
        meta["physical_attempt"] = meta.get("physical_attempt", 0) + 1
        tell_id = f"{row['notice_id']}:{meta['physical_attempt']}"
    elif prior == pair:
        return None
    else:
        tell_id = row["tell_id"]
    meta["generation"] = pair[1]
    conn.execute("""UPDATE v2_outbound_notices
        SET recipient_stream_id=?,metadata=?,tell_id=?,attempts=1,proof_binding=NULL
        WHERE notice_id=?""", (pair[0], json.dumps(meta, sort_keys=True), tell_id, row["notice_id"]))
    return "retargeted"
