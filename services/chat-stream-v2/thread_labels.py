"""Names and colors for the primary history rows a client holds, without reading those pages again."""

import json
import sqlite3

import assistant_thread_origins as origins
import thread_leads
import thread_organization
import thread_record
import thread_registry
import thread_tags as tags
from retention import RetentionError

READ = "labels.read"
ANSWER = f"thread_ledger.{READ}.ok"
MAX_ROWS = 500
MAX_BYTES = 64 * 1024
MAX_REQUEST_ID = 200
UNAUTHORIZED = "thread_labels_unauthorized"
UNAVAILABLE = "thread_ledger_source_unavailable"


def _bytes(value):
    from server import _json_bytes

    return len(_json_bytes(value))


def _origin(conn, stream, sequence):
    """The history page's own proof for one row. Its quoted text and any other fact stay on that page."""
    row = tags.bound_event(conn, sequence)
    if row is None or row["stream_id"] != stream:
        return None
    event = json.loads(row["event_json"])
    message, prove = event["message_id"], {"USER": origins._input, "ASSIST_TEXT": origins._publication}.get(event["kind"])
    if (event["stream_id"], event["provider"]) != (stream, "composite") or not isinstance(message, str) or prove is None:
        return None
    origin = prove(conn, stream, message, sequence)
    if origin is None:
        return None
    if origin["direction"] == "for":
        label = {"direction": "for", "thread_ids": origin.get("thread_ids") or [origin["thread_id"]]}
    elif origin["direction"] == "from":
        label = {"direction": "from", "thread_id": origin["thread_id"]}
        if "parent" in origin:
            parent = origin["parent"]
            label["parent"] = {key: parent[key] for key in ("stream_id", "message_id", "daemon_seq") if key in parent}
    else:
        return None
    for field in ("sent_thread_ids", "handover"):
        if field in origin:
            label[field] = origin[field]
    return {"message_id": message, "thread_origin": label}


def _thread(conn, ledger, stream, identity, auth):
    row = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    canonical = thread_registry.canonical_thread_id(conn, identity)
    filing = thread_organization.filing(conn, identity)
    lead = thread_leads.current_lead(conn, identity)
    show = {**dict(row), "merged_into": canonical if canonical != identity else None, "lead": lead,
            "lead_qualifies": thread_leads.qualifies(conn, identity)}
    ledger.advertise_reply(conn, show, auth, thread_record.PROTOCOL)
    return {"title": row["title"], "home_lane": filing["home_lane"], "color_key": filing["color_key"],
            "state": row["state"], "merged_into": show["merged_into"], "can_reply": _can_reply(show)}


def _can_reply(show):
    """What both apps read from thread.show, except whether they hold the lead's session themselves."""
    if show["merged_into"] is not None:
        return False
    if "chat" in show:
        return show["state"] == "open" and show["lead_qualifies"] and show["chat"] == show["lead"]
    if show["append_protocol"] == thread_record.PROTOCOL:
        return show["state"] in ("open", "parked")
    return show["state"] == "open" and show["lead_qualifies"] and show["append_target"] is not None


def _label(conn, stream, sequence):
    try:
        return _origin(conn, stream, sequence)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
        return None  # As on the history page, a malformed proof concerns only this row.


def _envelope(request_id):
    return {"type": ANSWER, **({"request_id": request_id} if request_id is not None else {})}


def _added(held, new):
    """The encoded bytes by which `new` entries make the object `held` longer."""
    return _bytes(new) - len("{}") + bool(held and new)


def _labels(conn, ledger, stream, rows, auth, request_id):
    """Everything known about the rows before `next_row`, as far as it fits into one answer."""
    result = {"threads": {}, "rows": {}}
    # Room for the longest `next_row` is always kept, so a label fits or not whatever else is asked for.
    size = _bytes({**_envelope(request_id), **result, "next_row": 2**63 - 1})
    for sequence in rows:
        label = _label(conn, stream, sequence)
        if label is None:
            continue
        origin = label["thread_origin"]
        named = origin["thread_ids"] if origin["direction"] == "for" else [origin["thread_id"]]
        threads = {key: _thread(conn, ledger, stream, key, auth) for key in named if key not in result["threads"]}
        size += _added(result["rows"], {str(sequence): label}) + _added(result["threads"], threads)
        if size > MAX_BYTES:
            if sequence == rows[0]:
                raise ValueError("thread_labels_too_large")
            result["next_row"] = sequence
            break
        result["rows"][str(sequence)] = label
        result["threads"].update(threads)
    return result


async def read(ledger, args, auth):
    stream, rows, request_id = args.get("stream_id"), args.get("rows"), args.get("request_id")
    if (not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ROWS or len(set(map(str, rows))) != len(rows)
            or any(type(row) is not int or not 0 < row < 2**63 for row in rows)
            or request_id is not None and not (isinstance(request_id, str) and len(request_id) <= MAX_REQUEST_ID
                                               and request_id.isprintable())):
        raise ValueError("thread_labels_invalid")
    if not origins._authorized(ledger, stream, auth):
        raise ValueError(UNAUTHORIZED)
    if not ledger.server.shows_stream(args, stream):
        raise ValueError("unknown_session")
    try:
        result = await ledger.store.read_feature(
            lambda conn: _labels(conn, ledger, stream, rows, auth, request_id), slow=True)
        # As on the history page, a filing or a scope can change while the read runs.
        confirmed = not result["rows"] or await ledger.store.read_feature(
            lambda conn: all(_label(conn, stream, int(row)) == label for row, label in result["rows"].items()), slow=True)
    except (TimeoutError, OSError, sqlite3.Error, RetentionError) as exc:
        raise ValueError(UNAVAILABLE) from exc
    if not origins._authorized(ledger, stream, auth):
        raise ValueError(UNAUTHORIZED)
    if not confirmed:
        raise ValueError(UNAVAILABLE)
    return result


async def frames(ledger, answer, args, auth):
    """The answer as sent. The guard of the history page checks the right once more under the send lock."""
    from server import _EncodedFrame, _json_bytes

    def encoded(value, **guarded):
        payload = _json_bytes(value)
        return _EncodedFrame(value["type"], payload.decode("utf-8"), wire_bytes=len(payload), **guarded)

    envelope = _envelope(args.get("request_id"))
    yield encoded({**envelope, **answer}, refusal=encoded(refused(envelope)), origin_guard=lambda:
                  ledger.assistant_thread_origins_authorized(args.get("stream_id"), auth))


def refused(envelope):
    """Nothing but labels is in the answer, so all of it goes when the right is gone."""
    return {**envelope, "type": f"thread_ledger.{READ}.error", "error_code": UNAUTHORIZED, "error": UNAUTHORIZED}
