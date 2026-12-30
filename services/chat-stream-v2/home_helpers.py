"""Bind a new helper to the one Home input its parent is answering at commission."""
import hashlib
import json

import home_handover as handover
import thread_delivery_cutover
import thread_native as native
import thread_tags as tags
import thread_turn_boundary as boundary
from retention import RetentionError
from store_assistant_binding import _seat_conn
from thread_status_reminders import _tell_event


def _digest(wire):
    return hashlib.sha256(wire.encode()).hexdigest()


def bind(ledger, parent, generation, msg, conn, child, launch, intent):
    """Inside the first durable spawn intent. Unrelated launches acquire no Home rights."""
    fields = intent["open_fields"]
    if (not launch or fields.get("parent_stream_id") != parent or not fields.get("session_generation")
            or not handover.routes._installed(conn) or not handover.routes.native_mode(conn)):
        return
    stream = ledger.composite_stream
    try:
        seat = _seat_conn(conn, parent)
        if not seat or seat["session_generation"] != generation:
            return
        window = boundary.input_window(conn, parent, seat["created_at"])
        if not window or len(window[0]) != 1:
            return
        source, = window[0]
        event = json.loads(source["event_json"])
        request = event.get("request_id")
        if not request or event.get("kind") != "USER":
            return
        rows, proved = native._proof(conn, parent, request)
        if not proved or proved["event_id"] != source["event_id"] or native.body_hash(proved) != native.body_hash(source):
            return
        claim = native.winning_claim(conn, rows)
        if not claim:
            return
        key = claim["optimistic_id"]
        if not handover.active(conn, stream, key) or msg.get("home_message_id", key) != key:
            return
        data = handover.read(conn, stream, key)
        part, = [p for p in data["parts"] if p["request_id"] == request]
        if (not part.get("service_result") or not part["ongoing"] or part["state"] not in ("sending", "landed")
                or msg.get("thread_id", part["thread_id"]) != part["thread_id"]):
            return
        assignment = part["binding"]
        if not assignment:
            opening = handover.discussion._opening(conn, stream, key)
            if not part["new"] or not opening or not handover.discussion._confirmed(conn, opening):
                return
            assignment = handover.discussion._binding(opening)
        if (assignment["stream_id"], assignment["generation"]) != (parent, generation):
            return
    except (RetentionError, ValueError):
        return  # Missing evidence must not prevent a normal spawn.
    part.setdefault("helpers", []).append(dict(
        input=source["event_id"], digest=native.body_hash(source), receipt=claim["receipt_id"],
        parent=parent, generation=generation, child=child, child_generation=fields["session_generation"],
        launch=launch, wire=_digest(intent["brief"])))
    handover._save(conn, stream, key, data)


def _own(conn, link, binding):
    """Zero is also a proactive report. Require the unique delivered launch and no intervening assignment."""
    child, generation = link["child"], link["child_generation"]
    seat = _seat_conn(conn, child)
    if (not seat or not (seat["session_generation"] == seat["commissioner_generation"] == generation)
            or not (seat["parent_stream_id"] == seat["commissioner_stream_id"] == link["parent"] == binding["stream_id"])
            or link["generation"] != binding["generation"]):
        return False
    if not conn.execute("""SELECT 1 FROM v2_spawn_outcomes WHERE host=? AND session_name=?
            AND request_id=? AND state='delivered'""", (*child.split(":", 1), link["launch"])).fetchone():
        return False
    # A second commission may still be queued and absent from the transcript.
    if tags.history_query(conn, f"""SELECT 1 FROM {tags.RECEIPT_TABLE}
            WHERE to_stream_id=? AND created_at>=? AND state IN ('accepted','landed') LIMIT 1""",
            (child, seat["created_at"]), receipt_stream=child).fetchone():
        return False
    events = list(boundary.events(conn, child, seat["created_at"], boundary.INPUT, 2))
    if len(events) != 1:
        return False
    raw = json.loads(events[0]["event_json"]).get("raw") or {}
    return (raw.get("sender") == link["parent"] and raw.get("tell_id") == link["launch"]
            and _digest(raw.get("peer_wire_text", "")) == link["wire"])


def report(conn, part, source):
    """The admitted report must be this physical input, even across a daemon restart."""
    state, binding = part["follow"], part["binding"]
    first = tags.bound_event(conn, state["first"][0])
    original = boundary.input_window(conn, binding["stream_id"], first["session_created_at"], final=first)
    if not original or len(original[0]) != 1 or native.body_hash(first) != state["first"][1]:
        return
    user, = original[0]
    for link in part.get("helpers", ()):
        if (link.get("report") or link["receipt"] != part["receipt_id"] or link["input"] != user["event_id"]
                or link["digest"] != native.body_hash(user) or not _own(conn, link, binding)):
            continue
        reports = conn.execute("""SELECT * FROM v2_reports WHERE from_stream_id=? AND session_generation=?
            AND status IN ('done','error','aborted') LIMIT 2""", (link["child"], link["child_generation"])).fetchall()
        if len(reports) != 1 or reports[0]["msg_id"] != 0:
            continue
        admission = thread_delivery_cutover.report_admission(conn, dict(reports[0]))
        if (admission and admission["recipient_stream_id"] == binding["stream_id"]
                and admission["recipient_generation"] == binding["generation"]
                and _tell_event(conn, admission["notice_id"], binding["stream_id"], binding["generation"])
                == source["event_id"]):
            return link, admission["report_id"]
