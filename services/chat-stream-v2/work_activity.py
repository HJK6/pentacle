"""Resolve active attendance separately from authority, ownership and execution fences."""
from __future__ import annotations

from collections import defaultdict
import json
from typing import NamedTuple

from store_specs import UNASSIGNED, effective_assignment
from work_attendance import WORKING_STATUSES, attendance_ids, attendance_rows_conn, item_seat
from work_lane_progress import seat_live, seat_working


class Focus(NamedTuple):
    item: str | None = None
    lane: str | None = None
    possible: tuple[str, ...] = ()
    unknown: bool = False


def _review(conn, row):
    """Only a unique outstanding typed commission for this incarnation can identify a task."""
    if row.get("role") != "qa":
        return None
    reviews = conn.execute("""
        SELECT DISTINCT q.spec_id FROM v2_qa_commissions q
        WHERE q.reviewer=? AND q.generation=? AND q.report_id IS NULL AND NOT EXISTS (
            SELECT 1 FROM v2_reports r WHERE r.from_stream_id=q.reviewer AND r.msg_id=q.msg_id
              AND r.session_generation=q.generation AND r.status!='progress') LIMIT 2""",
        (row["stream_id"], row["session_generation"])).fetchall()
    return reviews[0][0] if len(reviews) == 1 else None


def resolve(row, members, placement, task=None):
    ids = attendance_ids(row)
    current = effective_assignment(row)
    known = {key: members[key].get("status") for key in ids if key in members
             and (members[key].get("observation") or {}).get("quality") == "fresh"}
    active = {key for key in ids if known.get(key) in WORKING_STATUSES}
    item = task if task in active else current if current in active else None
    unknown = item is None and len(known) != len(ids)
    if not item and not unknown and len(active) == 1:
        item = next(iter(active))
    candidates = tuple(sorted(ids if unknown else active))
    destinations = {lane for key in candidates for lane in placement.get(key, (None,))}
    only_lane = next(iter(destinations)) if not unknown and len(destinations) == 1 else None
    return Focus(item, only_lane if not item else None, candidates, unknown)


def focus_rows(conn, snapshot, desk, *, rows=None):
    """Use full membership even for a one-lane read. Fetch only missing attached records."""
    from store_work_index import effective_membership_conn

    if rows is None:
        rows = attendance_rows_conn(conn, include_unbound=True)
    seats = {row["stream_id"]: row for row in rows}
    members = dict(snapshot.get("members", {}))
    available = snapshot["state"]["available"]
    needed = {key for row in seats.values() for key in attendance_ids(row)} - members.keys()
    if needed and available:
        members.update(effective_membership_conn(conn, spec_ids=needed, snapshot=snapshot)["members"])
    placement = defaultdict(list)
    for lane, keys in snapshot["membership"].items():
        for key in keys:
            placement[key].append(lane)
    for stream, row in seats.items():
        # An open seat can retain an assignment across disconnection. Terminal
        # item evidence retires that pointer even when the seat cannot claim work.
        eligible = desk is not False and item_seat(row, stream, desk)
        assigned = effective_assignment(row)
        record = members.get(assigned, {})
        if (eligible and available and record.get("status") in ("completed", "deprecated")
                and (record.get("observation") or {}).get("quality") == "fresh"):
            row["_retired"] = assigned
        if not eligible or not seat_live(row):
            row["_focus"] = None
        elif not available:
            row["_focus"] = Focus(unknown=True, possible=tuple(sorted(attendance_ids(row))))
        else:
            row["_focus"] = resolve(row, members, placement, _review(conn, row))
    return seats


def observed_work(row, live, now, max_age):
    """Missing or expired capture is unknown. A child's activity is never its parent's."""
    generation = row.get("session_generation")
    if not generation or not live or live.get("session_generation") != generation:
        return None
    stamp = live.get("capture_observed_at")
    if (live.get("capture_generation") != generation or live.get("capture_liveness") != "idle"
            or type(stamp) not in (int, float) or not 0 <= now - stamp <= max_age
            or type(live.get("working")) is not bool or not seat_live(live)):
        return None
    return seat_working(live, descendants=False)


def project_activity(seats, sessions):
    """Return identified items per busy agent, plus lanes with no unique item."""
    from store_work_lanes import _presence_snapshot
    by_stream, lane_only = {}, set()
    window = getattr(sessions, "window", None)
    if window is None:
        snapshot = _presence_snapshot(lambda: list(sessions.values()))
        if not snapshot:
            return by_stream, lane_only
        window = snapshot[1:]
    now, max_age = window
    for stream, row in seats.items():
        focus = row.get("_focus")
        live = sessions.get(stream)
        if not focus or not observed_work(row, live, now, max_age):
            continue
        if focus.item:
            by_stream[stream] = focus.item
        elif focus.lane:
            lane_only.add(focus.lane)
    return by_stream, lane_only


def draining(conn):
    return {key.removeprefix("atlas.drain:"): set(json.loads(value))
            for key, value in conn.execute("SELECT k,v FROM kv WHERE k GLOB 'atlas.drain:*'")}


def retire(activity, *, write, retired=None):
    """Same snapshot for the preflight and writer. Release the pointer, never its cleanup fence."""
    guards = draining(activity.conn)
    changed = False
    for stream, row in activity.seats().items():
        gen = row["session_generation"]
        prior = guards.pop(gen, set())
        old = row.get("_retired")
        if not gen or not (old or prior):
            continue
        try:
            live, now, max_age = activity._presence()
            idle = observed_work(row, live.get(stream), now, max_age) is False
        except ValueError:
            idle = False
        pending = set() if idle else prior | ({old} if old else set())
        if not old and pending == prior:
            continue
        if not write:
            return True
        changed = True
        if old:
            # BEGIN IMMEDIATE already fences the snapshot. Also compare the raw
            # pointer (including legacy NULL) and generation before the change.
            cleared = activity.conn.execute("""UPDATE sessions SET assigned_spec_id=?
                WHERE host=? AND session_name=? AND status='open' AND assigned_spec_id IS ?
                AND EXISTS (SELECT 1 FROM v2_session_generations g WHERE g.host=sessions.host
                  AND g.session_name=sessions.session_name AND g.generation=?)""",
                (UNASSIGNED, row["host"], row["session_name"], row["assigned_spec_id"], gen))
            if cleared.rowcount != 1:
                raise ValueError("assignment_changed")
            if retired is not None:
                retired.append((stream, gen, old))
        if pending:
            activity.conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                                  ("atlas.drain:" + gen, json.dumps(sorted(pending))))
        elif prior:
            activity.conn.execute("DELETE FROM kv WHERE k=?", ("atlas.drain:" + gen,))
    if guards and write:
        activity.conn.executemany("DELETE FROM kv WHERE k=?", [("atlas.drain:" + gen,) for gen in guards])
    return changed or bool(guards)


def paused_candidates(rows):
    """Remember only eligible agents for paused lanes, before any presentation cap."""
    lanes = {row["lane_id"] for row in rows if row.get("work_state") == "paused"
             and not row.get("archived_at") and not row.get("parked_at")}
    if not lanes:
        return {}
    by_item = defaultdict(set)
    for row in rows:
        if row["lane_id"] in lanes:
            for member in row.get("_members") or ():
                by_item[member["spec_id"]].add(row["lane_id"])
    # A service frame shares a single attendance snapshot across every lane.
    result = {}
    for stream, seat in rows[0].get("_attendance_rows", {}).items():
        focus = seat.get("_focus")
        if focus:
            targets = by_item.get(focus.item) if focus.item else lanes.intersection((focus.lane,))
            if targets:
                result[stream] = (seat["session_generation"], targets)
    return result


def session_edges(store, rows, paused):
    """Collect short turns and idle periods before the emitter coalesces its frames."""
    from store_work_lanes import _presence_snapshot

    timers = getattr(store, "_assignment_timers", {})
    if not timers and not paused:
        return set(), set()
    snapshot = _presence_snapshot(lambda: rows, getattr(store, "lane_capture_age_reader", None))
    if not snapshot:
        return set(timers.values()), set()
    live, now, max_age = snapshot

    def busy(stream, generation):
        return observed_work({"session_generation": generation}, live.get(stream), now, max_age)

    interrupted = {gen for stream, gen in timers.items() if not busy(stream, gen)}
    waking = {lane for stream, (gen, lanes) in paused.items() if busy(stream, gen) for lane in lanes}
    return interrupted, waking
