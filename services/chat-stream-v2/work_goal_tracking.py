"""Hourly all-deprecated goal reminders on the work tracking outbox."""
from __future__ import annotations

from collections import defaultdict
import json
import os
import re
import uuid

from _shared.work_goals import goal_id, wire_title
from outbound_notices import ensure_notice_marker
from store_routing import _insert_outbound_notice_conn
from work_item_tracking import KIND, REPEAT_SECONDS, epoch, timing

QUESTION_PREFIX = "agent-question:goal-disposition:"
QUESTION_KEY = re.compile(re.escape(QUESTION_PREFIX) + r"g_[0-9a-f]{24}:[0-9a-f]{32}")
QUESTION_BINDING = "_front_desk_goal_disposition"
NOTICE_KEY = "goal_tracking"


def enabled():
    return os.environ.get("PENTACLE_GOAL_TRACKING_RELEASE", "1") == "1"


def _question_key(epic, occurrence):
    return f"{QUESTION_PREFIX}{goal_id(epic)}:{occurrence}"


def _count(epic, record, members, state):
    """A positive count qualifies. Zero is a verified clear. None is unknown."""
    if not state["available"] or record.get("quality") != "fresh":
        return None
    if record["facts"].get("parked_at"):
        return 0
    if any(member["observation"]["quality"] != "fresh" for member in members):
        return None
    if any(member["status"] != "deprecated" for member in members):
        return 0
    uncertain = state.get("uncertain_work_goals")
    if uncertain is None or epic in uncertain:
        return None
    return len(members)


def _members_by_goal(lane):
    grouped = defaultdict(list)
    for member in lane["_members"]:
        if member.get("goal_id"):
            grouped[member["goal_id"]].append(member)
    return grouped


def _cancel_unattempted(conn, notice_id, stamp):
    # An attempted tell retains its original evidence-only settlement.
    return conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='tracking_superseded'
        WHERE notice_id=? AND delivered_at IS NULL AND terminal_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=v2_outbound_notices.tell_id)""",
        (stamp, notice_id)).rowcount > 0


def _retire(conn, epic, notice_id, stamp):
    _cancel_unattempted(conn, notice_id, stamp)
    conn.execute("DELETE FROM v2_goal_tracking WHERE epic_id=?", (epic,))


def reconcile(conn, lanes, state, stamp, desk, questions, repeat_seconds=None):
    opened = {row["epic_id"]: row for row in conn.execute("SELECT * FROM v2_goal_tracking")}
    if not enabled():
        for current in opened.values():
            _cancel_unattempted(conn, current["notice_id"], stamp)
        return
    if questions is None or not state["available"]:
        return
    if repeat_seconds is None:
        repeat_seconds = timing("WORK_ALERT_REPEAT_S", REPEAT_SECONDS)
    for lane in lanes:
        members = _members_by_goal(lane)
        for epic, record in lane["_goals"].items():
            current = opened.pop(epic, None)
            identity = goal_id(epic)
            count = 0 if lane["work_state"] == "done" else _count(epic, record, members[identity], state)
            if current is not None and (count == 0 or current["lane_id"] != lane["lane_id"]):
                _retire(conn, epic, current["notice_id"], stamp)
                current = None
            if not count:
                continue
            if current is None:
                occurrence = uuid.uuid4().hex
                conn.execute("INSERT INTO v2_goal_tracking(epic_id,lane_id,occurrence) VALUES (?,?,?)",
                             (epic, lane["lane_id"], occurrence))
                previous = None
            else:
                occurrence = current["occurrence"]
                previous = conn.execute("SELECT delivered_at,terminal_at,metadata FROM v2_outbound_notices WHERE notice_id=?",
                                        (current["notice_id"],)).fetchone()
            key = _question_key(epic, occurrence)
            if not desk or key in questions:
                continue
            if previous:
                if previous["delivered_at"]:
                    if epoch(stamp) - epoch(previous["delivered_at"]) < repeat_seconds:
                        continue
                elif not previous["terminal_at"]:
                    if (json.loads(previous["metadata"])["deprecated_count"] == count
                            or not _cancel_unattempted(conn, current["notice_id"], stamp)):
                        continue  # Keep a single pending logical reminder through retries.
            notice_id = "goal-tracking:" + uuid.uuid4().hex
            title = wire_title(record["facts"]["title"])
            body = ensure_notice_marker(notice_id,
                f"Work tracking for lane {lane['title']} ({lane['lane_id']})\n"
                f"Goal {title} ({identity}, {epic}) has {count} deprecated work item(s). "
                "Remove the goal from the lane, add replacement work, or park the goal through the publisher. "
                f"If an operator decision is needed, use a fresh question ID and dedup key {key}.")
            _insert_outbound_notice_conn(conn, notice_id=notice_id, tell_id=notice_id,
                kind=KIND, dedupe_key=notice_id, recipient_stream_id=desk["stream_id"],
                episode_id=f"{identity}/{occurrence}", body=body, created_at=stamp,
                metadata={NOTICE_KEY: True, "epic_id": epic, "lane_id": lane["lane_id"],
                          "occurrence": occurrence, "deprecated_count": count,
                          "root_generation": desk["session_generation"]})
            conn.execute("UPDATE v2_goal_tracking SET notice_id=? WHERE epic_id=?", (notice_id, epic))

    for epic, current in opened.items():
        record = state.get("goal_observations", {}).get(epic, {})
        lane = next((lane for lane in lanes if lane["lane_id"] == current["lane_id"]), None)
        if (lane is not None and lane["work_state"] == "done"
                or state["available"] and record.get("quality") == "fresh"
                and record["facts"]["lane_id"] is None):
            _retire(conn, epic, current["notice_id"], stamp)


def owns_notice(conn, notice_id, meta):
    return enabled() and conn.execute(
        "SELECT 1 FROM v2_goal_tracking WHERE epic_id=? AND occurrence=? AND notice_id=?",
        (meta["epic_id"], meta["occurrence"], notice_id)).fetchone() is not None


def check_input(conn, notice_id, metadata, questions):
    from sessions import VerbError
    from store_work_index import effective_membership_ids_conn
    from store_work_lanes import work_lane_rows_conn

    epic = metadata["epic_id"]
    if (not owns_notice(conn, notice_id, metadata) or questions is None
            or _question_key(epic, metadata["occurrence"]) in questions):
        raise VerbError("tracking_changed", "await current goal and question observations")
    snapshot = effective_membership_ids_conn(conn)
    rows = work_lane_rows_conn(conn, lane_id=metadata["lane_id"], ids_snapshot=snapshot)
    for lane in rows:
        record = lane["_goals"].get(epic)
        if (record and _count(epic, record, _members_by_goal(lane)[goal_id(epic)], snapshot["state"])
                == metadata["deprecated_count"]):
            return
    raise VerbError("tracking_changed", "the goal no longer has a verified deprecated-only membership")
