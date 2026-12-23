"""Admission for new work assignments and the one-seat small-item claim."""
from __future__ import annotations


def small_tag(text: str) -> bool:
    from _shared.specs_parser import load_frontmatter
    tags = load_frontmatter(text).get("tags")
    return isinstance(tags, list) and "small" in tags


def small_item_message(spec_id: str) -> str:
    return (f"{spec_id} is a small item: one seat, no review round. "
            "Remove its small tag and fill the full spec to add seats.")


def work_item_not_started(spec_id: str, status: str):
    from sessions import VerbError

    return VerbError("work_item_not_started",
                     f"{spec_id} is {status}. Run python3 scripts/memory_client.py move to move it "
                     "to analysis or in_progress before assigning a seat.",
                     spec_id=spec_id, status=status, hint="python3 scripts/memory_client.py move")


def require_working_assignment_conn(conn, current, changes, spec_id, status):
    """Check a stopped item only when this write adds it to the target's items."""
    from work_attendance import WORKING_STATUSES, attendance_desk_conn, attendance_ids

    if status in WORKING_STATUSES:
        return
    if spec_id in attendance_ids(current) or spec_id not in attendance_ids({**current, **changes}):
        return
    stream_id = f"{current['host']}:{current['session_name']}"
    if (stream_id, current["session_generation"]) != attendance_desk_conn(conn):
        raise work_item_not_started(spec_id, status)

def small_item_occupied_conn(conn, spec_id: str, *, own_reservation=None) -> bool:
    """Expired intent-bearing reservations still own their recoverable seat.

    Call under the store transaction when claiming; preflight is advisory.
    Only open seats count, so a finished seat frees the item. An advisor seat
    is left out only while its exact current stream and generation is the
    recorded advisor; a reused name that is now a worker still counts. Only
    this request's reservation is excluded. A bare reservation has not claimed
    a work item.
    """
    if conn.execute(
        "SELECT 1 FROM sessions s WHERE s.assigned_spec_id=? AND s.status='open' AND NOT EXISTS ("
        "SELECT 1 FROM v2_session_generations g JOIN v2_advisor_sessions a "
        "ON a.stream_id = g.host || ':' || g.session_name AND a.generation = g.generation "
        "WHERE g.host = s.host AND g.session_name = s.session_name) LIMIT 1",
        (spec_id,),
    ).fetchone():
        return True
    host, name, request = own_reservation or (None, None, None)
    return conn.execute(
        "SELECT 1 FROM v2_stream_reservations WHERE payload IS NOT NULL "
        "AND json_extract(payload,'$.open_fields.assigned_spec_id')=? "
        "AND NOT (host IS ? AND session_name IS ? AND request_id IS ?) LIMIT 1",
        (spec_id, host, name, request),
    ).fetchone() is not None
