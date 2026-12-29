"""Read-only attendance and report context on a caller's existing SQLite connection."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import PurePath

from store_specs import normalize_spec_ids, _hydrate_spec_row, _row
from work_attendance import assigned_owners_conn, attendance_conn
from store_work_index import _state_conn, _observed_record, members_conn, effective_membership_ids_conn

LABEL = "in_progress with no assigned implementation lead"
REVIEW = "Review the report outcome and current item before selecting a disposition."


def _epoch(stamp):
    if not stamp:
        return None
    try:
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return value.replace(tzinfo=timezone.utc).timestamp() if value.tzinfo is None else value.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def thread_lead_items_conn(conn, rows, desk) -> tuple[set, set]:
    """Items stored as the assignment of an open thread's current lead: with a live seat, and with one
    whose pane is not verified. For this notice only; owning, leaving and releasing need a lead role."""
    from store_specs import effective_assignment
    from thread_leads import _CURRENT as CURRENT_LEADS
    from work_attendance import item_seat, seat_live
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_threads'").fetchone():
        return set(), set()  # Threads were never used here.
    leads = {(row["lead_stream_id"], row["lead_generation"]) for row in conn.execute(CURRENT_LEADS)}
    held, unverified = set(), set()
    for row in rows:
        # A single attached tag is no assignment here.
        if (not row["assigned_spec_id"] or row["stream_id"] == desk or not item_seat(row, row["stream_id"])
                or (row["stream_id"], row["session_generation"]) not in leads):
            continue
        if seat_live(row):
            held.add(effective_assignment(row))
        elif row["pane_status"] != "pane_dead" and row["offline_since_ts"] is None:
            unverified.add(effective_assignment(row))
    return held, unverified


def unattended_work_conn(conn, *, now: float | None = None, spec_id: str | None = None,
                         snapshot: dict | None = None, decoded: dict | None = None) -> dict:
    """``snapshot`` and ``decoded`` are the membership and all observation records already
    read in this transaction; without them both are read here."""
    from work_owed import disposition_spec_ids_conn
    state = snapshot["state"] if snapshot is not None else _state_conn(conn)
    attendance = attendance_conn(conn)
    referenced = set(attendance.owners) | set(attendance.uncertain) | disposition_spec_ids_conn(conn)
    membership = (snapshot if snapshot is not None else effective_membership_ids_conn(conn))["membership"]
    for lane in conn.execute("SELECT lane_id FROM v2_assistant_composite_lanes "
                             "WHERE work_state IS NOT NULL AND work_state!='done'"):
        referenced.update(membership.get(lane[0], []))
    from work_attendance import analysis_return, attendance_rows_conn, item_lead_live
    from store_specs import effective_assignment
    seats = list(attendance_rows_conn(conn))
    receiving = {effective_assignment(row) for row in seats if item_lead_live(row)}
    thread_led, thread_unverified = thread_lead_items_conn(conn, seats, attendance.desk)
    items, omitted, analysis_orphans, analysis_stale = [], [], [], []
    selected = " WHERE spec_id=?" if spec_id is not None else ""
    records = sorted(decoded.items()) if decoded is not None else (
        (row[0], _observed_record(json.loads(row[1]), state)) for row in conn.execute(
            "SELECT spec_id,record_json FROM v2_work_item_observations" + selected + " ORDER BY spec_id",
            (spec_id,) if spec_id is not None else ()))
    for raw in records:
        record = raw[1]
        member = record["member"]
        observation = member.get("observation") or {}
        if not state["available"] or observation.get("quality") != "fresh":
            if (state["available"] and observation.get("quality") == "missing"
                    and (record.get("last_good") or {}).get("status") != "in_progress"
                    and raw[0] not in referenced):
                continue
            if (record.get("last_good") or {}).get("status") == "analysis":
                analysis_stale.append(raw[0])
            omitted.append({"spec_id": raw[0], "quality": observation.get("quality", "unknown"),
                            "error": observation.get("error")})
            continue
        if member.get("status") == "analysis" and raw[0] not in receiving and not analysis_return(record):
            analysis_orphans.append(raw[0])
        if member.get("status") != "in_progress" or attendance.owners.get(raw[0]) or raw[0] in thread_led:
            continue
        if attendance.uncertain.get(raw[0]) or raw[0] in thread_unverified:
            omitted.append({"spec_id": raw[0], "quality": "unknown", "error": "seat_liveness_unverified"})
            continue
        stem = PurePath(record.get("path") or raw[0].removeprefix("spec_")).name
        stamp = member.get("source_changed_at")
        changed = _epoch(stamp)
        items.append({"spec_id": raw[0], "repo": stem.split("__", 1)[0], "title": member.get("title"),
                      "source_changed_at": stamp if changed is not None else None,
                      "age_s": max(0, int(now - changed)) if now is not None and changed is not None else None,
                      "observation": observation})
    items.sort(key=lambda item: (_epoch(item["source_changed_at"]) is None,
                                _epoch(item["source_changed_at"]) or 0, item["spec_id"]))
    return {"label": LABEL, "available": bool(state["available"]),
            **({"analysis_stale": analysis_stale} if analysis_stale else {}),
            **({"analysis_orphans": analysis_orphans} if analysis_orphans else {}),
            "quality": "unavailable" if not state["available"] else "partial" if omitted else "fresh",
            "error": state.get("error"), "omitted_count": len(omitted), "omitted": omitted,
            "count": len(items), "counts_by_repo": dict(sorted(Counter(i["repo"] for i in items).items())),
            "items": items}


def unattended_signature(projection: dict) -> dict:
    """Hash the full population and quality, excluding observation/render clocks."""
    return {key: value for key, value in projection.items() if key != "items"} | {
        "items": [{key: value for key, value in item.items() if key not in ("age_s", "observation")}
                  for item in projection["items"]]}


def report_disposition_context_conn(conn, report: dict) -> dict:
    reporter = str(report.get("from_stream_id") or "")
    row = conn.execute("SELECT s.*,g.generation AS session_generation FROM sessions s "
                       "LEFT JOIN v2_session_generations g USING(host,session_name) "
                       "WHERE s.host || ':' || s.session_name=?", (reporter,)).fetchone()
    current = row is not None and row["session_generation"] == report.get("session_generation")
    session = _hydrate_spec_row(_row(row)) if current else {}
    ids = sorted({identity for value in (session.get("spec_ids"), session.get("qualified_spec_ids"),
                  session.get("assigned_spec_id"), session.get("spec_id"),
                  report.get("provenance_qualified_spec_ids")) for identity in normalize_spec_ids(value)})
    state = _state_conn(conn)
    members = {member["spec_id"]: member for member in members_conn(conn, {"members_json": json.dumps(ids)})}
    owners = assigned_owners_conn(conn, exclude=reporter)
    items = []
    for identity in sorted(ids):
        member = members.get(identity, {})
        observation = member.get("observation") or {}
        fresh = bool(state["available"]) and observation.get("quality") == "fresh"
        items.append({"spec_id": identity, "status": member.get("status") if fresh else "unknown",
                      "observed_at": observation.get("observed_at") if fresh else None,
                      "quality": "fresh" if fresh else "unknown", "other_owners": owners.get(identity, [])})
    return {"report_id": report.get("report_id"), "review": REVIEW,
            "bindings_quality": "known" if session and ids else "unknown", "items": items}
