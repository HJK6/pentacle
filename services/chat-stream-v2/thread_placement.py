"""Placement from the authenticated author's assignment and durable seat graph."""

import thread_tags as tags
from store_work_lanes import qualified_lead_lane_conn


ASSIGNMENT = "sender_assignment"


def work_placement(conn, spec, snapshot, *, basis=ASSIGNMENT, lane=None, goal=None, unknown=None):
    state = snapshot["state"]
    if spec and not goal:
        goal = tags._goal_for_spec(conn, spec, state)
    if not lane and not unknown:
        if not spec:
            if not goal:
                unknown = "no_producer_place"
        elif not state.get("available"):
            unknown = "membership_unavailable"
        elif not conn.execute("SELECT 1 FROM v2_work_item_observations WHERE spec_id=?", (spec,)).fetchone():
            unknown = "work_item_not_observed"
        else:
            lanes = tags.member_lanes(spec, snapshot)
            if len(lanes) == 1:
                lane = lanes[0]
            else:
                unknown = "several_lanes" if lanes else "no_member_lane"
    return {"work_item": spec, "goal": goal, "lane": lane, "basis": basis, "unknown": unknown}


def seat_placement(conn, stream, generation, snapshot, *, unknown=None, accepted_spec=None):
    if not generation:
        return work_placement(conn, None, snapshot, basis="unknown", unknown=unknown or "sender_unauthenticated")
    actor = tags.seat_assignment(conn, stream)
    if actor is None or actor["generation"] != generation:
        reason = unknown or (None if accepted_spec else "sender_not_found")
        return work_placement(conn, accepted_spec, snapshot, basis=ASSIGNMENT if accepted_spec else "unknown",
                              unknown=reason)
    if spec := actor["work_item"] or accepted_spec:
        return work_placement(conn, spec, snapshot, unknown=unknown)
    if unknown:
        return work_placement(conn, None, snapshot, basis="unknown", unknown=unknown)
    if lane := qualified_lead_lane_conn(conn, stream, generation):
        return work_placement(conn, None, snapshot, basis="own_lane", lane=lane)
    visited = {stream}
    parent = actor["parent_stream_id"]
    while parent and parent not in visited:
        visited.add(parent)
        row = tags.seat_assignment(conn, parent)
        if row is None or not row["generation"]:
            break
        if spec := row["work_item"]:
            return work_placement(conn, spec, snapshot, basis="parent")
        if lane := qualified_lead_lane_conn(conn, parent, row["generation"]):
            return work_placement(conn, None, snapshot, basis="parent", lane=lane)
        parent = row["parent_stream_id"]
    return work_placement(conn, None, snapshot, basis="unknown", unknown="no_assignment")


def tag_targets(placement):
    return [(kind, placement[kind]) for kind in ("goal", "lane") if placement[kind]] or [tags.NONE]
