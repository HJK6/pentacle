"""File a seat's request, which names no recipient, and deliver it by subscription rows."""

from collections import Counter
from hashlib import sha256
import json

from store_work_index import effective_membership_ids_conn
from thread_placement import seat_placement, tag_targets, work_placement
import thread_delivery_resolver as resolver
import thread_subscription as subscriptions
import thread_tags as tags

TABLE = "v2_thread_requests"
LEADS = "v2_thread_lane_row_leads"
NOTICE_KIND = "thread_delivery"  # The one outbox carrier for resolver deliveries.
ACTIONS = frozenset({"request", "rows.list", "rows.set", "rows.remove"})
WRITES = frozenset({"request", "rows.set", "rows.remove"})
OFF = "thread_request_off: Requests are off. Tell your lane lead, or the front desk if you have none, as before."
UNAUTHORIZED = "thread_ledger_unauthorized"
FLOOR = ("request", "blocked")
ROW_KINDS = frozenset({"request"})
ROW_TIMINGS = ("immediate", "record_only", "dropped")
MAX_WORDS = 2000


def initialize(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        sender_stream_id TEXT NOT NULL, request_id TEXT NOT NULL, sender_generation TEXT NOT NULL,
        words TEXT NOT NULL, blocked INTEGER NOT NULL CHECK(blocked IN (0,1)), place_override TEXT,
        placement TEXT NOT NULL, decisions TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(sender_stream_id, request_id))""")
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_thread_requests_created ON {TABLE}(created_at)")
    # The lead binding a lane row was set under. The row applies only while that binding leads the lane.
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {LEADS} (
        row_id TEXT PRIMARY KEY NOT NULL, lead_stream_id TEXT NOT NULL, lead_generation TEXT NOT NULL)""")
    # Request delivery must not depend on the shadow recorder seeding the defaults.
    subscriptions.add_defaults(conn, [row for row in resolver.defaults() if row[1] == "request"])


def delivery_id(subject, role):
    return "thread-request:" + sha256(json.dumps([*subject, role]).encode()).hexdigest()


def entry(row):
    if row is None:
        return None
    pointer = {"request_id": row["request_id"], "sender_generation": row["sender_generation"],
               "placement": json.loads(row["placement"]), "decisions": json.loads(row["decisions"])}
    if row["place_override"]:
        pointer["override"] = json.loads(row["place_override"])
    return tags.Entry(("request", row["sender_stream_id"], row["request_id"]), "request", row["created_at"],
                      row["sender_stream_id"], row["words"], pointer, detail="blocked" if row["blocked"] else "none")


def _row(conn, identity, stream):
    return conn.execute(f"SELECT * FROM {TABLE} WHERE request_id=? AND sender_stream_id=?",
                        (identity, stream)).fetchone()


def resolve(conn, identity, stream):
    return entry(_row(conn, identity, stream))


def stored_decisions(conn, subject):
    row = _row(conn, subject[2], subject[1])
    return json.loads(row["decisions"]) if row is not None else None


def _lane_exists(conn, lane):
    return isinstance(lane, str) and tags.LANE_ID.fullmatch(lane) and conn.execute(
        "SELECT 1 FROM v2_assistant_composite_lanes WHERE lane_id=?", (lane,)).fetchone() is not None


def _placement(conn, actor, generation, lane, goal):
    snapshot = effective_membership_ids_conn(conn)
    if lane is not None:
        if not _lane_exists(conn, lane):
            raise ValueError("thread_request_place_invalid")
        return work_placement(conn, None, snapshot, basis="override", lane=lane), {"lane": lane}
    if goal is not None:
        record = snapshot["state"].get("goal_observations", {}).get(goal) if isinstance(goal, str) else None
        if record is None:
            raise ValueError("thread_request_place_invalid")
        lane = (record.get("facts") or {}).get("lane_id")
        lane = lane if _lane_exists(conn, lane) else None
        return work_placement(conn, None, snapshot, basis="override", goal=goal, lane=lane,
                              unknown=None if lane else "goal_without_lane"), {"goal": goal}
    return seat_placement(conn, actor, generation, snapshot), None


def _place_text(placement):
    parts = [f"{label} {placement[key]}" for key, label in
             (("work_item", "work item"), ("lane", "lane"), ("goal", "goal")) if placement.get(key)]
    return ", ".join(parts) if parts else f"no place ({placement.get('unknown') or 'unknown'})"


def active_rows(conn, rules, owner):
    """Drop lane rows set under a lead binding that no longer leads their lane."""
    bound = {row[0]: (row[1], row[2]) for row in conn.execute(f"SELECT * FROM {LEADS}")}
    return [row for row in rules if row["role"] != "lane_owner" or row["is_default"]
            or bound.get(row["id"]) == owner]


def _result(row):
    stored = entry(row)
    decisions = stored.pointer["decisions"]
    sent = [f"{item['role']} {item['recipient'][0]} {item['timing']}" for item in decisions["deliveries"]]
    text = (f"Request {row['request_id']} filed in {_place_text(stored.pointer['placement'])}: "
            + ("; ".join(sent) if sent else f"no delivery ({decisions['reason']})"))
    return {"request_id": row["request_id"], "subject": list(stored.subject),
            "placement": stored.pointer["placement"], "deliveries": decisions["deliveries"],
            "reason": decisions["reason"], "text": text}


def _validate(args):
    words, identity, blocked = args.get("words"), args.get("request_id"), args.get("blocked", False)
    words = words.strip() if isinstance(words, str) else ""
    if (not 0 < len(words) <= MAX_WORDS or not isinstance(identity, str) or not tags.GENERIC_ID.fullmatch(identity)
            or type(blocked if blocked is not None else False) is not bool
            or (args.get("lane") is not None and args.get("goal") is not None)):
        raise ValueError("thread_request_invalid")
    return words, identity, bool(blocked)


def file(conn, composite, args, *, role, actor, generation):
    if role == "operator" or not generation:
        raise ValueError("thread_request_sender_required")
    if tags.setting(conn, tags.FILING) != "on" or tags.setting(conn, tags.REQUEST_DELIVERY) != "on":
        raise ValueError(OFF)
    words, identity, blocked = _validate(args)
    if (saved := _row(conn, identity, actor)) is not None:
        if (saved["words"], bool(saved["blocked"])) != (words, blocked):
            raise ValueError("thread_request_conflict")
        return _result(saved)

    placement, override = _placement(conn, actor, generation, args.get("lane"), args.get("goal"))
    stamp = tags.timestamp()
    pending = json.dumps({"deliveries": [], "reason": None})
    conn.execute(f"""INSERT INTO {TABLE} (sender_stream_id,request_id,sender_generation,words,blocked,
        place_override,placement,decisions,created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (actor, identity, generation, words, int(blocked), json.dumps(override) if override else None,
         json.dumps(placement, sort_keys=True), pending, stamp))
    filed = entry(_row(conn, identity, actor))
    tags.ensure_entry(conn, filed)
    if not tags.live_tags(conn, filed.subject):
        tags.add_tags(conn, filed, tag_targets(placement), origin="default")
    position = conn.execute(f"SELECT rowid FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", filed.subject).fetchone()[0]

    desk = resolver.desk_binding(conn, composite)
    owner, led = resolver.lane_owner(conn, placement.get("lane"), desk)
    sender = (actor, generation)
    if owner == sender:
        # A lead's own need goes up to the desk, as an unled lane's would. The lane's
        # rows are bound to the lead, so they do not govern this fallback.
        owner, led = desk, False
    rules = active_rows(conn, subscriptions.rows(conn, all_roles=True) + subscriptions.rows(conn, defaults=True), owner)
    event = resolver.Event(filed.subject, "request", filed.detail,
                           {key: placement.get(key) for key in ("lane", "goal", "work_item")}, actor, position)
    from thread_delivery_cutover import enabled, lead_timing

    timing_on = enabled(conn, tags.SUBSCRIBER_TIMING)
    deliveries = []
    for decision in resolver.resolve(event, rules, desk=desk, owner=owner, led=led, parent=None):
        if decision.seat[0] == actor:
            continue
        timing, fallback = lead_timing(conn, decision.timing, composite.front_desk_digest)
        notice = delivery_id(filed.subject, decision.role) if timing == "immediate" or timing_on else None
        outcome = {"role": decision.role, "recipient": list(decision.seat), "timing": timing,
                   "rule": decision.rule, "default": decision.is_default, "delivery_id": notice}
        if fallback:
            outcome.update(requested_timing=decision.timing, timing_reason=fallback)
        deliveries.append(outcome)
        if notice:
            label = "Request blocked" if blocked else "Request"
            body = (f"{label} from {actor} in {_place_text(placement)}\n{words}\n"
                    f"Request {identity}. Answer with agent-orch tell {actor}.")
            subscriptions.notify(conn, notice, filed.subject, decision.seat, body, kind=NOTICE_KIND,
                                 event=("request", filed.detail), timing=timing, lane=placement.get("lane"))
    reason = None
    if not deliveries:
        reason = "desk_unavailable" if desk is None else "sender_is_recipient" if desk[0] == actor else "rows_silenced"
    conn.execute(f"UPDATE {TABLE} SET decisions=? WHERE sender_stream_id=? AND request_id=?",
                 (json.dumps({"deliveries": deliveries, "reason": reason}, sort_keys=True), actor, identity))
    return _result(_row(conn, identity, actor))


def _row_out(row, binding=None, overriding=None, active=True):
    out = {key: row[key] for key in ("kind", "detail", "timing", "set_by", "set_at", "is_default")}
    out["is_default"] = bool(out["is_default"])
    if binding is not None:
        out["lead"] = list(binding)
        out["active"] = active
    if overriding is not None:
        out["overrides"] = {"kind": overriding["kind"], "detail": overriding["detail"], "timing": overriding["timing"]}
    return out


def _row_line(row):
    line = f"{row['kind']}:{row['detail']} {row['timing']}"
    if row["is_default"]:
        return line + " (default)"
    line += f" (set by {row['set_by']} at {row['set_at']}" + ("" if row["active"] else ", inactive: lead changed") + ")"
    if row.get("overrides") and row["active"]:
        line += f"\n  overrides default {row['overrides']['kind']}:{row['overrides']['detail']} {row['overrides']['timing']}"
    return line


def rows(conn, composite, action, args, *, role, actor, generation):
    lane = args.get("lane")
    owner, led = resolver.lane_owner(conn, lane, None) if isinstance(lane, str) else (None, False)
    if role not in {"operator", "desk"} and not (led and owner == (actor, generation)):
        raise ValueError(UNAUTHORIZED)
    if not _lane_exists(conn, lane):
        raise ValueError("thread_rows_invalid")
    defaults = [row for row in subscriptions.rows(conn, defaults=True) if row["role"] == "lane_owner"]

    if action == "rows.list":
        bound = {row[0]: (row[1], row[2]) for row in conn.execute(f"SELECT * FROM {LEADS}")}
        listed = []
        for row in subscriptions.lane_rows(conn, lane):
            binding = bound.get(row["id"])
            match = next((item for item in defaults if (item["kind"], item["detail"]) == (row["kind"], row["detail"])), None)
            listed.append(_row_out(row, binding or ("", ""), match, active=led and binding == owner))
        listed.extend(_row_out(row) for row in defaults)
        return {"lane": lane, "rows": listed, "text": "\n".join(map(_row_line, listed))}

    kind, detail, timing = args.get("kind"), args.get("detail"), args.get("timing")
    if kind not in ROW_KINDS and (kind, detail) not in {("failure", "report"), ("lane_update", "lane_blocked")}:
        raise ValueError("thread_rows_kind_unavailable: this event kind has no editable lane rows")
    if not isinstance(detail, str) or not tags.GENERIC_ID.fullmatch(detail):
        raise ValueError("thread_rows_invalid")
    floor = (kind, detail) in {FLOOR, ("failure", "report"), ("lane_update", "lane_blocked")}
    if action == "rows.set":
        from thread_delivery_cutover import enabled

        next_wake = timing == "next_wake" and enabled(conn, tags.SUBSCRIBER_TIMING)
        if timing == "next_wake" and not next_wake:
            raise ValueError("thread_rows_timing_unavailable: next wake for lane owners is not available yet")
        if timing not in ROW_TIMINGS and not next_wake:
            raise ValueError("thread_rows_invalid")
        if floor and timing != "immediate":
            raise ValueError("thread_rows_floor: blocked requests always reach the lane owner immediately")
        if not led:
            raise ValueError("thread_rows_unled: the lane has no lead to receive its rows")
        row = subscriptions.save_lane_row(conn, lane, kind, detail, timing, actor)
        conn.execute(f"INSERT INTO {LEADS} VALUES (?,?,?) ON CONFLICT(row_id) DO UPDATE SET "
                     "lead_stream_id=excluded.lead_stream_id, lead_generation=excluded.lead_generation",
                     (row["id"], *owner))
        result = _row_out(row, owner, next((item for item in defaults if (item["kind"], item["detail"]) == (kind, detail)), None))
        return {"row": result, "text": _row_line(result)}

    identity = subscriptions.delete_lane_row(conn, lane, kind, detail)
    if identity:
        conn.execute(f"DELETE FROM {LEADS} WHERE row_id=?", (identity,))
        return {"removed": True, "text": "Row removed. The default applies again."}
    if floor:
        raise ValueError("thread_rows_floor: blocked requests always reach the lane owner immediately")
    if any((item["kind"], item["detail"]) == (kind, detail) for item in defaults):
        raise ValueError("thread_rows_default: default rows cannot be removed")
    return {"removed": False, "text": "No matching row."}


def request(conn, composite, action, args, *, role, actor, generation):
    if action == "request":
        return file(conn, composite, args, role=role, actor=actor, generation=generation)
    return rows(conn, composite, action, args, role=role, actor=actor, generation=generation)


def audit(conn, since=None):
    where, params = ("WHERE created_at>=?", (since,)) if since else ("", ())
    bases, reasons, deliveries, undelivered = Counter(), Counter(), Counter(), Counter()
    timing_fallbacks = Counter()
    total = 0
    for row in conn.execute(f"SELECT placement,decisions FROM {TABLE} {where}", params):
        total += 1
        placement, decisions = json.loads(row[0]), json.loads(row[1])
        bases[placement.get("basis") or "unknown"] += 1
        if placement.get("unknown"):
            reasons[placement["unknown"]] += 1
        for item in decisions["deliveries"]:
            deliveries[f"{item['role']}:{item['timing']}"] += 1
            if reason := item.get("timing_reason"):
                timing_fallbacks[reason] += 1
        if decisions["reason"]:
            undelivered[decisions["reason"]] += 1
    return {"filed": total, "bases": dict(bases), "reasons": dict(reasons),
            "deliveries": dict(deliveries), "undelivered": dict(undelivered),
            "timing_fallbacks": dict(timing_fallbacks)}


def audit_lines(coverage):
    def counts(values):
        return ", ".join(f"{key} {count}" for key, count in sorted(values.items())) or "none"
    return [f"requests filed {coverage['filed']}; placed by {counts(coverage['bases'])}",
            f"requests unplaced reasons {counts(coverage['reasons'])}",
            f"request deliveries {counts(coverage['deliveries'])}; undelivered {counts(coverage['undelivered'])}",
            f"request timing fallbacks {counts(coverage['timing_fallbacks'])}"]
