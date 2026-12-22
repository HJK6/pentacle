"""Optional, read-time directions on the primary assistant's authorized history."""

import hashlib
import json
import sqlite3

from _shared.advisor_rule import OPERATOR_ORIGIN
from retention import RetentionError
import thread_direct
import thread_home
import thread_record
import thread_registry
import thread_tags as tags


def strip_origins(page):
    """Remove values supplied by any source other than this read."""
    return [
        {**event, "raw": {key: value for key, value in event["raw"].items()
                          if key != "thread_origin"}}
        if isinstance(event.get("raw"), dict) and "thread_origin" in event["raw"] else event
        for event in page
    ]


def _authorized(ledger, stream, auth):
    if (not ledger or not auth or not auth.get("credential_id")
            or not callable(auth.get("current_operator")) or not thread_home._is_primary(ledger, stream)):
        return False
    try:
        thread_record.operator(ledger, auth)
        return True
    except ValueError:
        return False


def _destination(conn, stream, identity, subject):
    """Check the same physical registry and ordinary audience used by operator show."""
    if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
        return False
    thread_home.require_ordinary_subject(conn, subject)
    thread_home.require_ordinary(conn, identity)
    current = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    return bool(current and current["state"] in {"open", "parked", "finished"}
                and thread_registry.canonical_thread_id(conn, identity) == identity
                and thread_direct.audience(conn, identity) is None)


def _stored_event(conn, stream, message, sequence, kind):
    row = tags.bound_event(conn, sequence)
    identity = ("assistant-input:" + message if kind == "USER"
                else "assistant-publish:" + message.removeprefix("publication:"))
    if row is None or row["stream_id"] != stream or row["identity"] != identity:
        return None
    event = json.loads(row["event_json"])
    if (event.get("stream_id"), event.get("message_id"), event.get("provider"), event.get("kind")) == (
            stream, message, "composite", kind):
        return event


def _input(conn, stream, message, sequence):
    routes = tags.history_query(conn, f"""SELECT * FROM {tags.ROUTE_TABLE}
        WHERE stream_id=? AND input_identity=? AND event_id=?""", (stream, message, sequence)).fetchall()
    if len(routes) != 1:
        return None
    route = routes[0]
    actor = route["actor_stream_id"]
    admission = json.loads(route["route_json"] or "{}")
    if (route["operator_origin"] != OPERATOR_ORIGIN or tags.operator_entry(route) is None
            or route["routing_state"] != "resolved" or route["delivery_state"] != "landed"
            or not route["dispatch_id"] or admission.get("admission_mode") != "direct_primary"
            or admission.get("home_thread_id") is not None):
        return None
    event = _stored_event(conn, stream, message, sequence, "USER")
    raw = event and event.get("raw")
    if (not isinstance(raw, dict) or raw.get("actor_stream_id") != actor
            or raw.get("assistant_composite") is not True or raw.get("input_identity") != message
            or raw.get("input_request_id") != route["input_request_id"]):
        return None
    receipts = tags.receipt_rows(conn, route["input_request_id"], stream).fetchall()
    if len(receipts) != 1:
        return None
    receipt = receipts[0]
    if (not receipt["receipt_id"] or not tags.direct_receipt(receipt) or receipt["submission_confirmed"] != 1
            or receipt["actor_stream_id"] != actor or receipt["optimistic_id"] != message):
        return None
    subject = ("operator_message", stream, message)
    destinations = [identity for kind, identity in tags.live_tags(conn, subject) if kind == "thread"]
    if len(destinations) == 1 and _destination(conn, stream, destinations[0], subject):
        return {"direction": "for", "thread_id": destinations[0]}


def _publication(conn, stream, message, sequence):
    if not message.startswith("publication:"):
        return None
    key = message.removeprefix("publication:")
    row = conn.execute(f"""SELECT * FROM {tags.PUBLICATION_TABLE}
        WHERE stream_id=? AND publication_key=? AND event_id=? AND merged_into_event_id IS NULL""",
                       (stream, key, sequence)).fetchone()
    if row is None:
        return None
    canonical = row["canonical_payload_json"]
    if hashlib.sha256(canonical.encode()).hexdigest() != row["payload_digest"]:
        return None
    payload = json.loads(canonical)
    identity, writer = payload.get("thread_id"), payload.get("published_by")
    if (payload.get("composite_stream_id") != stream or not isinstance(writer, dict)
            or set(writer) != {"stream_id", "generation"}
            or not all(isinstance(value, str) and value for value in writer.values())):
        return None
    event = _stored_event(conn, stream, message, sequence, "ASSIST_TEXT")
    raw = event and event.get("raw")
    if (not isinstance(raw, dict) or raw.get("published_by") != writer
            or raw.get("assistant_composite") is not True
            or raw.get("actor_stream_id") != writer["stream_id"]
            or not isinstance(raw.get("thread"), dict) or raw["thread"].get("id") != identity
            or event.get("publish_kind") != row["publish_kind"]
            or payload.get("publish_kind") != row["publish_kind"]):
        return None
    if _destination(conn, stream, identity, ("publication", stream, key)):
        return {"direction": "from", "thread_id": identity}


def _annotate(conn, stream, page):
    thread_registry.require_enabled(conn)
    result = []
    for event in page:
        identity, sequence = event.get("message_id"), event.get("daemon_seq")
        origin = None
        if (event.get("stream_id") == stream and event.get("provider") == "composite"
                and isinstance(identity, str) and type(sequence) is int and sequence > 0):
            try:
                if event.get("kind") == "USER":
                    origin = _input(conn, stream, identity, sequence)
                elif event.get("kind") == "ASSIST_TEXT":
                    origin = _publication(conn, stream, identity, sequence)
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError,
                    sqlite3.Error, RetentionError):
                # A malformed or unavailable proof concerns only this occurrence.
                pass
        result.append({**event, "raw": {**event["raw"], "thread_origin": origin}}
                      if origin and isinstance(event.get("raw"), dict) else event)
    return result


async def enrich_page(ledger, stream, page, auth):
    """One bounded read of current evidence; recheck the original socket after it."""
    page = strip_origins(page)
    if not _authorized(ledger, stream, auth):
        return page
    try:
        result = await ledger.store.read_feature(lambda conn: _annotate(conn, stream, page))
    except (TimeoutError, OSError, ValueError, sqlite3.Error, RetentionError):
        return page
    return result if _authorized(ledger, stream, auth) else page
