"""Execution follows the effective assignment, never a portfolio tag."""
import json
import time

from store_specs import UNASSIGNED, carried_assignment, effective_assignment
from store_work_index import effective_membership_ids_conn


def held_specs(conn):
    held = list(conn.execute(
        "SELECT lane_id,work_state FROM v2_assistant_composite_lanes "
        "WHERE work_state='done' OR (work_state='paused' AND parked_at IS NOT NULL) ORDER BY lane_id"))
    if not held:
        return {}
    membership = effective_membership_ids_conn(conn)["membership"]
    return {spec: (lane, "closed" if state == "done" else "parked")
            for lane, state in held for spec in membership[lane]}


def require_start(conn, spec):
    from sessions import VerbError
    if spec and (reason := held_specs(conn).get(spec)):
        lane, state = reason
        remedy = "reopen and unpark" if state == "closed" else "unpark"
        raise VerbError("work_lane_" + state, f"{lane} is {state}. Ask the front desk to {remedy} before starting.",
                        lane_id=lane, spec_id=spec, retryable=True)


def schedule_spec(conn, row):
    ids = json.loads(row["owner_spec_ids_json"])
    source = row["handoff_from_stream_id"]
    if source:
        from store import _session_for_stream_conn
        carried = carried_assignment(_session_for_stream_conn(conn, source))
        if carried == UNASSIGNED:
            return None
        if carried in ids:
            return carried
    return ids[0] if ids else None


def pending_specs(conn):
    # Claims without a pane intent expire with the reservation. Durable intent
    # remains executable through recovery, even if its original TTL elapsed.
    specs = {schedule_spec(conn, row) for row in conn.execute(
        "SELECT * FROM v2_schedules WHERE state='firing'")}
    for payload, spec in conn.execute(
            "SELECT r.payload,k.v FROM v2_stream_reservations r "
            "LEFT JOIN kv k ON k.k='lane.claim:'||r.host||':'||r.session_name "
            "WHERE r.expires_at>=? OR r.payload IS NOT NULL OR r.tmux_created=1", (time.time(),)):
        if spec:
            specs.add(spec)
        if payload:
            intent = json.loads(payload)
            if not intent.get("lane_provisioning"):
                specs.add(effective_assignment(intent.get("open_fields")))
    return specs


def lane_alerts(conn, observations):
    """Include unexpected arrivals and surviving execution in the desk digest."""
    from store_work_index import _state_conn
    from work_attendance import attendance_rows_conn
    state = _state_conn(conn)
    alerts = []
    if state.get("publisher_missed_sweeps", 0) >= 3:
        alerts.append({"cause": "publisher_revision_unavailable"})
    held = held_specs(conn)
    if not held:
        return alerts
    for lane, specs in state.get("closed_arrivals", {}).items():
        for spec in specs:
            if held.get(spec) == (lane, "closed"):
                alerts.append({"lane_id": lane, "spec_id": spec, "cause": "closed_arrival"})
    executing = pending_specs(conn)
    executing.update(spec for (spec,) in conn.execute(
        "SELECT spec_id FROM v2_external_work_packets WHERE state IN ('working','queued')"))
    for seat in attendance_rows_conn(conn):
        observed = observations.get(seat["stream_id"]) or {}
        if (observed.get("session_generation") == seat["session_generation"]
                and (observed.get("working") or observed.get("background_busy"))):
            executing.add(effective_assignment(seat))
    for spec in sorted(held.keys() & executing):
        lane, state = held[spec]
        alerts.append({"lane_id": lane, "spec_id": spec, "cause": "execution_while_" + state})
    return alerts
