"""Validation for deliberate proactive publications, within the write transaction."""
import json
import re
import time
import unicodedata

NOTE_TYPES = {"result", "problem", "reminder", "relay", "started", "change", "other"}
PROGRESS = {"relay", "started", "change"}
NOTE_FIELDS = ("note_type", "ref", "note_reason")
REPEAT_WINDOW_S = 24 * 3600
# Range reads pinned to idx_v2_assistant_publications_window: bounded by the
# window, never by the composite's total history (the dispatch index would be).
REPEAT_GUARD_SQL = ("SELECT event_id,canonical_payload_json FROM v2_assistant_composite_publications "
                    "INDEXED BY idx_v2_assistant_publications_window "
                    "WHERE stream_id=? AND created_at>? AND dispatch_id=''")
OTHER_NOTES_SQL = ("SELECT created_at,event_id,json_extract(canonical_payload_json,'$.ref'),"
                   "json_extract(canonical_payload_json,'$.note_reason') FROM v2_assistant_composite_publications "
                   "INDEXED BY idx_v2_assistant_publications_window "
                   "WHERE stream_id=? AND created_at>? AND dispatch_id='' "
                   "AND json_extract(canonical_payload_json,'$.note_type')='other' ORDER BY created_at DESC")


def normalize(text):
    return " ".join(re.sub(r"[*_~]", "", unicodedata.normalize("NFKC", text).lower()).split())


def window_start(seconds, now=None):
    """The publications.created_at stamp (sub-second ISO) `seconds` before now."""
    cut = (time.time() if now is None else now) - seconds
    whole = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(cut))
    return f"{whole}.{int(cut * 1_000_000) % 1_000_000:06d}Z"


def recent_proactive_notes(conn, stream_id, now=None):
    return conn.execute(REPEAT_GUARD_SQL, (stream_id, window_start(REPEAT_WINDOW_S, now))).fetchall()


def _lead_speaks(conn, stream_id, kind, record_id, note_type):
    """Whether a thread's lead says this itself. Its progress always, a result while the lead still owes one."""
    import home_handover
    import home_results
    import thread_home_route
    import thread_leads

    if note_type not in PROGRESS | {"result"} or kind not in {"tell", "report", "message"} or not thread_home_route.one_way(conn):
        return False
    if kind != "message":
        if kind == "report":
            senders = conn.execute("SELECT from_stream_id FROM v2_reports WHERE report_id=?", (record_id,))
        else:
            # A collected tell has no single sender. Follow its saved members, never its rendered text.
            senders = conn.execute("""SELECT json_extract(reply,'$.delivery.from_stream_id')
                FROM v2_tell_deliveries WHERE tell_id=?
                UNION SELECT member.source_stream_id FROM v2_outbound_notices digest
                CROSS JOIN json_each(digest.metadata,'$.member_notice_ids') ids
                CROSS JOIN v2_outbound_notices member ON member.notice_id=ids.value
                WHERE digest.tell_id=? AND digest.kind='lane_digest'""", (record_id, record_id))
        for sender, in senders:
            thread = sender and thread_leads.lead_thread_of(conn, sender)
            if thread and thread_home_route.speaking_lead(conn, thread):
                if note_type in PROGRESS or home_results.owes(conn, stream_id, thread):
                    return True
        return False
    row = conn.execute("SELECT input_identity FROM v2_assistant_composite_routes WHERE stream_id=? AND dispatch_id=?",
                       (stream_id, record_id)).fetchone()
    data = home_handover.read(conn, stream_id, row[0] if row else record_id)
    return any(part["state"] != "returned" and not part.get("result_return")
               and (note_type in PROGRESS or part["state"] != "answered" or home_results.pending(part))
               and (not part["thread_id"] or thread_home_route.speaking_lead(conn, part["thread_id"]))
               for part in (data["parts"] if data else ()))


def validate(conn, stream_id, payload):
    note_type = payload.get("note_type")
    if not isinstance(note_type, str) or note_type not in NOTE_TYPES:
        raise ValueError("assistant_publish_note_type_required")
    reason = payload.get("note_reason")
    if (note_type == "other") != ("note_reason" in payload) or note_type == "other" and (
            not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 200):
        raise ValueError("assistant_publish_reason_required")
    ref = payload.get("ref")
    if not isinstance(ref, str) or not re.fullmatch(r"(?:message|lane|report|wake|tell|owed):\S+", ref):
        raise ValueError("assistant_publish_ref_required")
    kind, record_id = ref.split(":", 1)
    if (note_type == "reminder" and kind not in {"wake", "message", "owed"}
            or note_type == "relay" and kind not in {"tell", "message"}
            or note_type == "started" and kind not in {"tell", "message", "lane"}):
        raise ValueError("assistant_publish_ref_kind_not_allowed")
    if kind == "owed" and note_type not in {"result", "problem", "reminder", "other"}:
        raise ValueError("assistant_publish_ref_kind_not_allowed")
    if kind == "message":
        from retention import history_query
        found = history_query(conn, "SELECT 1 FROM v2_assistant_composite_routes WHERE stream_id=? "
                              "AND (dispatch_id=? OR input_identity=?) LIMIT 1",
                              (stream_id, record_id, record_id)).fetchone() is not None
    else:
        found = None
    queries = {
        "owed": (("SELECT 1 FROM v2_assistant_owed WHERE owed_id=? AND stream_id=?", (record_id, stream_id)),),
        "lane": (("SELECT 1 FROM v2_assistant_composite_lanes WHERE lane_id=? AND work_state IS NOT NULL", (record_id,)),),
        "report": (("SELECT 1 FROM v2_reports WHERE report_id=?", (record_id,)),
                   ("SELECT 1 FROM v2_assistant_composite_terminal_reports WHERE report_id=?", (record_id,))),
        "wake": (("SELECT 1 FROM v2_watch_wake WHERE id=?", (record_id,)),
                 ("SELECT 1 FROM v2_schedules WHERE schedule_id=?", (record_id,)),
                 ("SELECT 1 FROM v2_recurring_schedules WHERE recurring_id=?", (record_id,))),
        "tell": (("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (record_id,)),),
    }
    if found is None:
        found = any(conn.execute(query, args).fetchone() for query, args in queries[kind])
    if not found:
        raise ValueError("assistant_publish_ref_not_found")
    if _lead_speaks(conn, stream_id, kind, record_id, note_type):
        import thread_home_route
        raise ValueError(thread_home_route.LEAD_SPEAKS)
    if note_type in {"started", "change"}:
        for row in recent_proactive_notes(conn, stream_id):
            prior = json.loads(row["canonical_payload_json"])
            if prior.get("note_type") == note_type and prior.get("ref") == ref:
                raise ValueError(f"assistant_publish_repeat:{row['event_id']}")
    target = normalize(payload.get("message") or "")
    # Only a daemon-built lead publication carries a thread identity. A
    # proactive caller can choose the same key prefix, even while posts are off.
    rows = conn.execute(
        "SELECT p.event_id,e.event_json FROM v2_assistant_composite_publications p "
        "JOIN session_event_tail e ON e.event_id=p.event_id "
        "WHERE p.stream_id=? AND e.recorded_at>=? "
        "AND json_extract(p.canonical_payload_json,'$.thread_id') IS NULL ORDER BY p.event_id DESC",
        (stream_id, time.time() - 3600))
    for row in rows:
        if normalize(str(json.loads(row["event_json"]).get("text") or "")) == target:
            raise ValueError(f"assistant_publish_duplicate_text:{row['event_id']}")
