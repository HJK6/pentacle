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


ASSIGNMENT_GRACE_S = 180
_GAP = "atlas.assignment:"


def _leads_home_idea(conn, row):
    """A Home discussion creates its own planner before there is a work item."""
    from thread_leads import current_lead
    from work_attendance import attendance_ids

    if row.get("role") != "planner" or attendance_ids(row):
        return False
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_home_discussions'").fetchone():
        return False
    stream, generation = row["stream_id"], row["session_generation"]
    idea = conn.execute("""SELECT thread_id FROM v2_home_discussions
        WHERE target=? AND target_generation=? AND stopped IS NULL AND thread_id IS NOT NULL""",
        (stream, generation)).fetchone()
    return idea is not None and current_lead(conn, idea[0]) == {"stream_id": stream, "generation": generation}


def assignment_gaps(conn, store, now, *, snapshot=None, seats=None, persist=False, timers=None, take_breaks=None):
    """The doctor reads current agents immediately. Only the periodic writer advances grace."""
    from message_envelopes import build_notice_body
    from store_routing import _insert_outbound_notice_conn
    from store_watch_wake import _id, _stamp
    from store_work_lanes import _presence_snapshot
    from work_activity import focus_rows, observed_work
    from work_attendance import attendance_desk_conn

    try:
        desk = attendance_desk_conn(conn)
    except ValueError:
        desk = False
    presence = _presence_snapshot(getattr(store, "lane_presence_reader", None),
                                  getattr(store, "lane_capture_age_reader", None))
    interrupted = take_breaks() if take_breaks else ()
    snapshot = snapshot or effective_membership_ids_conn(conn)
    available = bool(snapshot["state"]["available"] and presence and desk is not False)
    prior = {key: json.loads(v) for key, v in conn.execute("SELECT k,v FROM kv WHERE k GLOB 'atlas.assignment:*'")}
    current = {}
    agents = []
    if available:
        live, captured, max_age = presence
        if seats is None:
            seats = focus_rows(conn, snapshot, desk)
        for stream, row in seats.items():
            focus = row["_focus"]
            if focus is None or focus.item:
                continue
            busy = observed_work(row, live.get(stream), captured, max_age)
            if busy is None or focus.unknown:
                available = False
                continue
            if not busy or _leads_home_idea(conn, row):
                continue
            gen = row["session_generation"]
            key = _GAP + gen
            start, last = prior.get(key, (now, now))
            # A missing sweep or downtime must not stand in for continuous work.
            if gen in interrupted or not 0 <= now - last <= 120:
                start = now
            current[key] = [start, now]
            if timers is not None:
                timers[stream] = gen
            reason = "ambiguous" if focus.possible else "missing"
            agents.append({"stream_id": stream, "age_s": int(now - start), "reason": reason})
            if not persist or not desk or now - start < ASSIGNMENT_GRACE_S:
                continue
            nid = _id("assignment_gap", stream, gen)
            if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (nid,)).fetchone():
                continue
            text = (f"{stream} has been busy for at least three minutes without a clear work item "
                    f"({reason} assignment). Check pentacle doctor and confirm the current item.")
            _insert_outbound_notice_conn(
                conn, notice_id=nid, tell_id=nid, kind="assignment_gap", dedupe_key=nid,
                body=build_notice_body(nid, text), recipient_stream_id=desk[0],
                created_at=_stamp(now), metadata={"root_generation": desk[1],
                                                  "assignment_gap": stream, "agent_generation": gen})
    if persist:
        conn.executemany("DELETE FROM kv WHERE k=?", [(k,) for k in prior.keys() - current.keys()])
        conn.executemany("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                         [(k, json.dumps(v)) for k, v in current.items() if prior.get(k) != v])
    return {"available": available, "agents": sorted(agents, key=lambda a: a["stream_id"])}


def interrupt_gaps(conn, store, generations):
    # One keyed delete per generation. No change to the once-per-run receipt.
    with conn:
        conn.executemany("DELETE FROM kv WHERE k=?", [(_GAP + gen,) for gen in generations])
    store._assignment_timers = {stream: gen for stream, gen in store._assignment_timers.items()
                                if gen not in generations}
