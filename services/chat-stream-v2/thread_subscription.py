"""The primary desk's opt-in delivery of completions from one exact lane."""

from hashlib import sha256
import json

from front_desk_digest import HELD_KIND
from outbound_notices import ensure_notice_marker
from store_lifecycle_authority import front_desk_principal, front_desk_spec
from store_routing import _insert_outbound_notice_conn
from store_work_lanes import _session_conn, work_lane_lead_qualifies
import thread_tags as tags

KEY = "thread.subscription.spec_completion"
NOTICE_KIND = "spec_completion_subscription"
TIMINGS = {"immediate", "next_wake"}
ACTIONS = {"subscription.get", "subscription.set", "subscription.remove"}


def preference(conn):
    row = conn.execute("SELECT v FROM kv WHERE k=?", (KEY,)).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    if (not isinstance(data, dict) or not isinstance(data.get("lane_id"), str)
            or not tags.LANE_ID.fullmatch(data["lane_id"])
            or not isinstance(data.get("timing"), str) or data["timing"] not in TIMINGS
            or type(data.get("after_position")) is not int or data["after_position"] < 0):
        return None
    return data


def _lane(conn, composite, lane_id):
    if composite is None:
        return None
    row = conn.execute("""SELECT bound_stream_id,bound_generation FROM v2_assistant_composite_lanes
        WHERE lane_id=? AND stream_id=? AND work_state IS NOT NULL""",
        (lane_id, composite.config.stream_id)).fetchone()
    return dict(row) if row is not None else None


def _effective(conn, composite, selected):
    if selected is None or tags.setting(conn, tags.FILING) != "on":
        return None
    lane = _lane(conn, composite, selected["lane_id"])
    if lane is None:
        return None
    try:
        desk = front_desk_principal(conn, front_desk_spec(composite))
    except ValueError:
        return None
    if desk is None:
        return None
    recipient = desk["stream_id"], desk["session_generation"]
    digest = composite.front_desk_digest
    if digest.binding() != recipient:
        return None
    if selected["timing"] == "next_wake" and (
            digest.mode != "on" or not digest.enabled() or digest.deadline_s() != 3600):
        return None
    return lane, recipient


def _delivery_id(identity):
    return NOTICE_KIND + ":" + sha256(("primary\0" + identity).encode()).hexdigest()


def _admitted(conn, identity):
    row = conn.execute("""SELECT reply_state FROM v2_thread_filing_state
        WHERE source=? AND subject_id=? AND subject_stream=''""",
        (NOTICE_KIND, identity)).fetchone()
    return row[0] if row else None


def _get_decision(conn, identity):
    if not isinstance(identity, str) or not identity:
        raise ValueError("thread_subscription_event_invalid")
    timing = _admitted(conn, identity)
    if timing:
        return {"decision": "subscription", "event_id": identity, "timing": timing,
                "notice_id": _delivery_id(identity)}
    event = conn.execute(f"SELECT rowid AS filing_rowid,* FROM {tags.LANE_EVENT_TABLE} WHERE event_id=?",
                         (identity,)).fetchone()
    if tags.completion_entry(event) is None:
        raise ValueError("thread_subscription_event_invalid")
    cursor = conn.execute("SELECT position FROM v2_thread_filing_state WHERE source='lane_events'").fetchone()
    decision = "default" if cursor and cursor[0] >= event["filing_rowid"] else "pending"
    return {"decision": decision, "event_id": identity}


def request(conn, composite, action, args):
    selected = preference(conn)
    if action == "subscription.set":
        lane, timing = args.get("lane"), args.get("timing")
        if (not isinstance(lane, str) or not tags.LANE_ID.fullmatch(lane)
                or _lane(conn, composite, lane) is None
                or not isinstance(timing, str) or timing not in TIMINGS):
            raise ValueError("thread_subscription_invalid")
        after = (selected["after_position"] if selected and selected["lane_id"] == lane else
                 conn.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {tags.LANE_EVENT_TABLE}").fetchone()[0])
        selected = {"lane_id": lane, "timing": timing, "after_position": after}
        conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                     (KEY, json.dumps(selected)))
    elif action == "subscription.remove":
        conn.execute("DELETE FROM kv WHERE k=?", (KEY,))
        selected = None
    elif "event_id" in args:
        result = _get_decision(conn, args["event_id"])
        return result | {"text": f"{result['event_id']} {result['decision']}"}
    result = {"lane": selected["lane_id"] if selected else None, "kind": "spec_completion",
              "timing": selected["timing"] if selected else None,
              "effective_timing": selected["timing"] if _effective(conn, composite, selected) else None}
    return result | {"text": f"spec_completion {result['lane'] or 'unset'} "
                             f"{result['timing'] or 'unset'} (effective: {result['effective_timing'] or 'inactive'})"}


def admit(conn, composite, row, entry, selected):
    if (selected is None or row["lane_id"] != selected["lane_id"] or entry.kind != "spec_completion"
            or row["filing_rowid"] <= selected["after_position"] or _admitted(conn, row["event_id"])):
        return
    effective = _effective(conn, composite, selected)
    if effective is None:
        return
    lane, (target, generation) = effective
    lead = lane["bound_stream_id"]
    # The owner route has custody when the primary desk is responsible or ownership cannot be proved.
    if not lead or lead == target or not work_lane_lead_qualifies(lane, _session_conn(conn, lead)):
        return
    timing = selected["timing"]
    identity = row["event_id"]
    notice_id = _delivery_id(identity)
    body = f"Work item completed: {entry.detail}\nLane event: {identity}"
    _insert_outbound_notice_conn(conn, notice_id=notice_id, tell_id=notice_id, dedupe_key=notice_id,
        kind=NOTICE_KIND if timing == "immediate" else HELD_KIND, recipient_stream_id=target,
        body=ensure_notice_marker(notice_id, body), metadata={"root_generation": generation, "lane_event_id": identity,
                             "logical_delivery_id": notice_id})
    conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_id,position,happened_at,reply_state)
        VALUES (?,?,?,?,?)""", (NOTICE_KIND, identity, row["filing_rowid"], tags.timestamp(), timing))
