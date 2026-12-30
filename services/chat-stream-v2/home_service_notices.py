"""Prove a separate housekeeping turn between Home result checks."""
import json

from outbound_notices import recipient_generation_key
from store_assistant_binding import _seat_conn
from tell_proof import delivery_wire, matching_tells
from thread_status_reminders import _tell_event


def _context(conn, delivery, stream, birth):
    # Context advisories are direct daemon tells. The job durably records the
    # exact target and birth before trying to submit the advisory.
    origin = delivery.get("notice_source") or {}
    if origin.get("detail") != "context_advisory" or delivery.get("from_stream_id"):
        return False
    subject = origin.get("subject_stream")
    seat = subject and _seat_conn(conn, subject)
    if not seat or seat["session_generation"] != origin.get("subject_generation"):
        return False
    row = conn.execute("SELECT basis FROM v2_nudge_state WHERE stream_id=? AND kind='context_advisory'",
                       (subject,)).fetchone()
    if not row:
        return False
    basis = json.loads(row[0])
    address = json.dumps([stream, birth], separators=(",", ":"))
    attempt = basis.get("deliveries", {}).get(address) or {}
    return (basis.get("generation") == seat["created_at"] and attempt.get("tell_id") == delivery["tell_id"]
            and attempt.get("message") == delivery["text"])


def _outbox(conn, delivery, stream, generation):
    from thread_work_notice import HELP

    key = delivery["tell_id"]
    row = conn.execute("""SELECT kind,metadata FROM v2_outbound_notices
        WHERE notice_id=? AND tell_id=? AND recipient_stream_id=? AND body=?""",
        (delivery["outbound_notice_id"], key, stream, delivery["text"])).fetchone()
    if not row:
        return
    kind, meta = row["kind"], json.loads(row["metadata"])
    if kind in ("wake", "wake_urgent"):
        owners = conn.execute("""SELECT DISTINCT owner,owner_generation FROM v2_watch_facts
            WHERE notice_id=? AND kind='wake'""", (delivery["outbound_notice_id"],))
        if meta.get("owner_generation") == generation and list(map(tuple, owners)) == [(stream, generation)]:
            return kind
        return
    elif kind == "thread_delivery":
        if not (key.startswith(HELP) and meta.get("delivery_path") in ("thread_work", "work_lane")
                and meta.get("thread_work_prepared")):
            return
    elif kind not in ("thread_status_reminder", "title_nudge", "thread_plus_title"):
        return
    if meta.get(recipient_generation_key(kind)) == generation:
        return kind


def proven(conn, binding, source):
    """Wire equality just narrows lookup. Require the producer and the single physical occurrence."""
    stream, generation = binding["stream_id"], binding["generation"]
    wire = delivery_wire(json.loads(source["event_json"]))
    for row in matching_tells(conn, stream, wire):
        delivery = json.loads(row["reply"])["delivery"]
        if (delivery.get("sender_kind") in ("peer", "operator") or delivery.get("front_desk_attachment")
                or delivery.get("tell_id") != row["tell_id"]):
            continue
        if delivery.get("outbound_notice_id"):
            kind = _outbox(conn, delivery, stream, generation)
        else:
            kind = "context_advisory" if _context(conn, delivery, stream, source["session_created_at"]) else None
        if kind and _tell_event(conn, row["tell_id"], stream, generation, notice_kind=kind) == source["event_id"]:
            return row["tell_id"]
