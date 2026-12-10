"""The primary desk's opt-in delivery of events from led work lanes."""

from hashlib import sha256
import json

from front_desk_digest import HELD_KIND
from outbound_notices import ensure_notice_marker
from store_lifecycle_authority import front_desk_principal, front_desk_spec
from store_routing import _insert_outbound_notice_conn
from store_work_lanes import _session_conn, work_lane_lead_qualifies
import thread_tags as tags

LEGACY_KEY = "thread.subscription.spec_completion"
ROWS_KEY = "thread.subscription.rows"
NOTICE_KIND = "spec_completion_subscription"
TIMINGS = {"immediate", "next_wake"}
ACTIONS = {"subscription.get", "subscription.list", "subscription.set", "subscription.remove"}
DETAILS = {
    "spec_completion": None,
    "lane_update": {"lane_blocked", "lane_unblocked", "milestone", "major_decision"},
    "tell": {"blocker"},
    "failure": None,
}
SOURCE_TABLES = {
    "spec_completion": tags.LANE_EVENT_TABLE,
    "lane_update": tags.PUBLICATION_TABLE,
    "tell": "v2_tell_deliveries",
    "notice": "v2_outbound_notices",
}
INVALID = "thread_subscription_invalid"


TABLE = "v2_thread_subscriptions"
MIGRATION = "thread_subscriptions_table_v1"


def _decode(stored):
    try:
        return json.loads(stored) if stored is not None else None
    except (TypeError, ValueError):
        return False


def _preimage_rows(saved):
    current = _decode(saved[ROWS_KEY])
    if current is not None:
        return current if isinstance(current, list) else []
    legacy = _decode(saved[LEGACY_KEY])
    if (not isinstance(legacy, dict) or not isinstance(legacy.get("lane_id"), str)
            or not tags.LANE_ID.fullmatch(legacy["lane_id"])
            or not isinstance(legacy.get("timing"), str) or legacy["timing"] not in TIMINGS
            or type(legacy.get("after_position")) is not int or legacy["after_position"] < 0):
        return []
    return [{"lane": legacy["lane_id"], "kind": "spec_completion", "detail": None,
             "timing": legacy["timing"], "after_position": legacy["after_position"]}]


def initialize(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        id TEXT PRIMARY KEY NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('desk','lane_owner','parent')),
        selector TEXT NOT NULL CHECK(selector IN ('lane','all_led_lanes','goal','work_item','any')),
        selector_value TEXT NOT NULL,
        kind TEXT NOT NULL, detail TEXT,
        timing TEXT NOT NULL CHECK(timing IN ('immediate','next_wake','record_only','dropped')),
        after_position INTEGER NOT NULL CHECK(after_position >= 0),
        set_by TEXT NOT NULL, set_at TEXT NOT NULL,
        is_default INTEGER NOT NULL CHECK(is_default IN (0,1)),
        CHECK((selector IN ('any','all_led_lanes')) = (selector_value = '')),
        CHECK(selector != 'any' OR (is_default = 1 AND detail IS NOT NULL))
    )""")
    if conn.execute("SELECT 1 FROM v2_thread_filing_state WHERE source=?", (MIGRATION,)).fetchone():
        return
    saved = dict.fromkeys((ROWS_KEY, LEGACY_KEY))
    saved.update(tuple(row) for row in conn.execute("SELECT k,v FROM kv WHERE k IN (?,?)", tuple(saved)))
    stamp = tags.timestamp()
    for row in _preimage_rows(saved):
        _save_desk_row(conn, row, "migration", stamp)
    conn.execute("""INSERT INTO v2_thread_filing_state(source,happened_at,reply_state)
        VALUES (?,?,?)""", (MIGRATION, stamp, json.dumps(saved)))
    conn.execute("DELETE FROM kv WHERE k IN (?,?)", tuple(saved))


def _row_id(role, selector, value, kind, detail, default=False):
    return json.dumps((role, selector, value, kind, detail, default), separators=(",", ":"))


def _save_desk_row(conn, row, actor, stamp):
    lane, kind, detail = row["lane"], row["kind"], row["detail"]
    selector = "all_led_lanes" if lane is None else "lane"
    identity = _row_id("desk", selector, lane or "", kind, detail)
    conn.execute(f"""INSERT INTO {TABLE}
        (id,role,selector,selector_value,kind,detail,timing,after_position,set_by,set_at,is_default)
        VALUES (?,'desk',?,?,?,?,?,?,?,?,0)
        ON CONFLICT(id) DO UPDATE SET timing=excluded.timing,set_by=excluded.set_by,set_at=excluded.set_at""",
                 (identity, selector, lane or "", kind, detail, row["timing"], row["after_position"], actor, stamp))


def _delete_desk_row(conn, row):
    conn.execute(f"DELETE FROM {TABLE} WHERE id=?", (row["id"],))


def lane_rows(conn, lane):
    return [dict(row) for row in conn.execute(f"""SELECT * FROM {TABLE} WHERE role='lane_owner'
        AND selector='lane' AND selector_value=? AND is_default=0 ORDER BY rowid""", (lane,))]


def save_lane_row(conn, lane, kind, detail, timing, actor):
    """Set a lane owner's exact row. An edit keeps its cutoff; a new row starts after the newest entry."""
    identity = _row_id("lane_owner", "lane", lane, kind, detail)
    after = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM v2_thread_entries").fetchone()[0]
    conn.execute(f"""INSERT INTO {TABLE}
        (id,role,selector,selector_value,kind,detail,timing,after_position,set_by,set_at,is_default)
        VALUES (?,'lane_owner','lane',?,?,?,?,?,?,?,0)
        ON CONFLICT(id) DO UPDATE SET timing=excluded.timing,set_by=excluded.set_by,set_at=excluded.set_at""",
                 (identity, lane, kind, detail, timing, after, actor, tags.timestamp()))
    return dict(conn.execute(f"SELECT * FROM {TABLE} WHERE id=?", (identity,)).fetchone())


def delete_lane_row(conn, lane, kind, detail):
    identity = _row_id("lane_owner", "lane", lane, kind, detail)
    return identity if conn.execute(f"DELETE FROM {TABLE} WHERE id=?", (identity,)).rowcount else None


def notify(conn, notice_id, subject, recipient, body, *, kind, event, timing="immediate", lane=None):
    """Queue or stage a generation-fenced decision without altering its source."""
    stream, generation = recipient
    metadata = {"thread_subject": list(subject), "root_generation": generation,
                "logical_delivery_id": notice_id, "thread_event_kind": event[0], "thread_event_detail": event[1]}
    if timing != "immediate":
        metadata["delivery_disposition"] = timing
    if timing == "next_wake":
        metadata.update(front_desk_reserved=True, subscriber_lane=lane)
    _insert_outbound_notice_conn(conn, notice_id=notice_id, tell_id=notice_id, dedupe_key=notice_id,
        kind=kind, recipient_stream_id=stream, body=ensure_notice_marker(notice_id, body), metadata=metadata)
    if timing in {"record_only", "dropped"}:
        conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='resolved_without_input'
            WHERE notice_id=? AND terminal_at IS NULL""", (tags.timestamp(), notice_id))


def add_defaults(conn, defaults, *, upgrade_desk_immediate=()):
    stamp = tags.timestamp()
    conn.executemany(f"""INSERT INTO {TABLE}
        (id,role,selector,selector_value,kind,detail,timing,after_position,set_by,set_at,is_default)
        VALUES (?,?,'any','',?,?,?,0,'daemon',?,1)
        ON CONFLICT(id) DO NOTHING""",
        [(_row_id(role, "any", "", kind, detail, True), role, kind, detail, timing, stamp)
         for role, kind, detail, timing in defaults])
    conn.executemany(f"""UPDATE {TABLE} SET timing='immediate'
        WHERE id=? AND role='desk' AND kind='notice' AND is_default=1 AND timing='next_wake'""",
        [(_row_id("desk", "any", "", "notice", detail, True),) for detail in upgrade_desk_immediate])


def rows(conn, *, defaults=False, all_roles=False):
    scope = "" if all_roles or defaults else " AND role='desk' AND selector IN ('lane','all_led_lanes')"
    return [dict(row) for row in conn.execute(f"""SELECT *,
        CASE WHEN selector='lane' THEN selector_value END AS lane
        FROM {TABLE} WHERE is_default=? {scope} ORDER BY rowid""", (int(defaults),))]


def _lane(conn, composite, lane_id):
    if composite is None or lane_id is None:
        return None
    row = conn.execute("""SELECT bound_stream_id,bound_generation FROM v2_assistant_composite_lanes
        WHERE lane_id=? AND stream_id=? AND work_state IS NOT NULL""",
        (lane_id, composite.config.stream_id)).fetchone()
    return dict(row) if row is not None else None


def _desk_recipient(conn, composite):
    if composite is None or tags.setting(conn, tags.FILING) != "on":
        return None
    try:
        desk = front_desk_principal(conn, front_desk_spec(composite))
    except ValueError:
        return None
    if desk is None:
        return None
    recipient = desk["stream_id"], desk["session_generation"]
    return recipient if composite.front_desk_digest.binding() == recipient else None


def _timing_available(digest, timing):
    return timing != "next_wake" or (digest.mode == "on" and digest.enabled() and digest.deadline_s() == 3600)


def _delivery_id(identity, namespace=""):
    key = json.dumps([namespace, identity]) if namespace else identity
    prefix = "primary-entry" if namespace else "primary"
    return NOTICE_KIND + ":" + sha256((prefix + "\0" + key).encode()).hexdigest()


def _admitted(conn, identity, namespace=""):
    row = conn.execute("""SELECT reply_state FROM v2_thread_filing_state
        WHERE source=? AND subject_id=? AND subject_stream=?""",
        (NOTICE_KIND, identity, namespace)).fetchone()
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


def _validate_filters(lane, all_led, kind, detail, timing, *, typed_timing=False):
    details = DETAILS | {"notice": None} if typed_timing else DETAILS
    timings = TIMINGS | {"record_only", "dropped"} if typed_timing else TIMINGS
    if (type(all_led) is not bool or (all_led and lane is not None)
            or (lane is not None and (not isinstance(lane, str) or not tags.LANE_ID.fullmatch(lane)))
            or (kind is not None and (not isinstance(kind, str) or kind not in details))
            or (timing is not None and (not isinstance(timing, str) or timing not in timings))
            or (detail is not None and (kind is None or not isinstance(detail, str)
                                        or not tags.GENERIC_ID.fullmatch(detail)
                                        or (details[kind] is not None and detail not in details[kind])))):
        raise ValueError(INVALID)


def _row_result(conn, composite, row, recipient):
    lane, kind, detail, timing = (row[key] for key in ("lane", "kind", "detail", "timing"))
    effective = recipient and (lane is None or _lane(conn, composite, lane) is not None)
    selector = row.get("selector") or ("all_led_lanes" if lane is None else "lane")
    return {"lane": lane, "all_led_lanes": selector == "all_led_lanes",
            "role": "desk", "selector": selector, "selector_value": lane or "", "is_default": False,
            "kind": kind, "detail": detail, "timing": timing,
            "effective_timing": timing if effective and _timing_available(composite.front_desk_digest, timing) else None}


def _default_result(row):
    return {key: row[key] for key in ("role", "selector", "selector_value", "kind", "detail", "timing", "is_default")}


def _default_line(row):
    return f"{row['kind']}:{row['detail']} {row['selector']} {row['timing']} (role: {row['role']}, default)"


def _row_line(row):
    selector = row["kind"] + (":" + row["detail"] if row["detail"] else "")
    return (f"{selector} {row['lane'] or 'all led lanes'} {row['timing']} "
            f"(effective: {row['effective_timing'] or 'inactive'}, role: {row['role']})")


def _completion_preference_result(conn, composite, row):
    if row is None:
        return {"lane": None, "kind": "spec_completion", "timing": None, "effective_timing": None,
                "text": "spec_completion unset unset (effective: inactive)"}
    result = _row_result(conn, composite, row, _desk_recipient(conn, composite))
    result["text"] = _row_line(result)
    del result["all_led_lanes"], result["detail"]
    return result


def request(conn, composite, action, args, *, actor="operator"):
    if action == "subscription.get" and "event_id" in args:
        result = _get_decision(conn, args["event_id"])
        return result | {"text": f"{result['event_id']} {result['decision']}"}
    saved = rows(conn)
    lane, kind, detail, timing = (args.get(key) for key in ("lane", "kind", "detail", "timing"))
    all_led = args.get("all_led_lanes", False)
    from thread_delivery_cutover import enabled

    typed_timing = enabled(conn, tags.SUBSCRIBER_TIMING)
    _validate_filters(lane, all_led, kind, detail, timing, typed_timing=typed_timing or action != "subscription.set")

    if action == "subscription.list":
        recipient = _desk_recipient(conn, composite)
        matches = [_row_result(conn, composite, row, recipient) for row in saved
                   if (row["lane"] == lane or (lane is None and not all_led))
                   and (kind is None or row["kind"] == kind)
                   and (detail is None or row["detail"] == detail)
                   and (timing is None or row["timing"] == timing)]
        defaults = [_default_result(row) for row in rows(conn, defaults=True)
                    if lane is None and not all_led
                    and (kind is None or kind == row["kind"])
                    and (detail is None or detail == row["detail"])
                    and (timing is None or timing == row["timing"])]
        lines = [*map(_row_line, matches), *map(_default_line, defaults)]
        return {"rows": matches, "defaults": defaults, "text": "\n".join(lines) or "No subscription rows."}

    completion_rows = [row for row in saved if row["lane"] and row["kind"] == "spec_completion" and row["detail"] is None]
    if action == "subscription.get":
        if len(completion_rows) > 1:
            raise ValueError(INVALID)
        return _completion_preference_result(conn, composite, next(iter(completion_rows), None))

    implicit = kind is None and detail is None and not all_led
    if action == "subscription.remove" and lane is None and implicit and timing is None:
        if len(completion_rows) > 1:
            raise ValueError(INVALID)
        selected = next(iter(completion_rows), None)
        if selected:
            _delete_desk_row(conn, selected)
        result = _completion_preference_result(conn, composite, None)
    else:
        if lane is None and not all_led:
            raise ValueError(INVALID)
        kind = kind or "spec_completion"
        previous = next((row for row in saved if (row["lane"], row["kind"], row["detail"]) ==
                         (lane, kind, detail)), None)
        if action == "subscription.set":
            if timing is None or (lane is not None and _lane(conn, composite, lane) is None):
                raise ValueError(INVALID)
            if implicit and previous is None:
                if len(completion_rows) > 1:
                    raise ValueError(INVALID)
                if completion_rows:
                    _delete_desk_row(conn, completion_rows[0])
            if previous is None:
                table = SOURCE_TABLES.get(kind, "v2_thread_entries")
                after = conn.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {table}").fetchone()[0]
                previous = {"lane": lane, "kind": kind, "detail": detail, "after_position": after}
            previous["timing"] = timing
            _save_desk_row(conn, previous, actor, tags.timestamp())
            if implicit:
                result = _completion_preference_result(conn, composite, previous)
            else:
                result = _row_result(conn, composite, previous, _desk_recipient(conn, composite))
                result["text"] = _row_line(result)
        else:
            removed = previous is not None and (timing is None or previous["timing"] == timing)
            if removed:
                _delete_desk_row(conn, previous)
            result = {"removed": removed, "text": "Subscription removed." if removed else "No matching subscription row."}

    return result


def legacy_decision(conn, composite, entry, selected, *, lane_id, position):
    if not selected or lane_id is None or entry.kind not in DETAILS:
        return
    details = DETAILS[entry.kind]
    if details is not None and entry.detail not in details:
        return
    timings = {row["timing"] for row in selected
               if row["timing"] in TIMINGS and row["lane"] in (None, lane_id) and row["kind"] == entry.kind
               and row["detail"] in (None, entry.detail) and position > row["after_position"]}
    if not timings:
        return
    recipient = _desk_recipient(conn, composite)
    lane = _lane(conn, composite, lane_id)
    if recipient is None or lane is None:
        return
    target, generation = recipient
    lead = lane["bound_stream_id"]
    if not lead or lead == target or not work_lane_lead_qualifies(lane, _session_conn(conn, lead)):
        return
    timing = "immediate" if "immediate" in timings else "next_wake"
    if not _timing_available(composite.front_desk_digest, timing):
        return

    return recipient, timing


def admit(conn, composite, entry, selected, *, lane_id, position, event_id=None):
    decision = legacy_decision(conn, composite, entry, selected, lane_id=lane_id, position=position)
    if decision is not None:
        queue_copy(conn, entry, *decision, lane_id=lane_id, position=position, event_id=event_id)


def queue_copy(conn, entry, recipient, timing, *, lane_id, position, event_id, resolved=False):
    target, generation = recipient
    subject_kind, stream, subject_id = entry.subject
    namespace = "" if event_id is not None else json.dumps([subject_kind, stream])
    identity = event_id if event_id is not None else subject_id
    if _admitted(conn, identity, namespace):
        return

    notice_id = _delivery_id(identity, namespace)
    if entry.kind == "spec_completion":
        body = f"Work item completed: {entry.detail}\nLane event: {identity}"
    else:
        label = f"{entry.kind}:{entry.detail}" if entry.detail else entry.kind
        body = f"{label} in {lane_id}\n{entry.text}\nSource: {identity}"
    kind = HELD_KIND if timing == "next_wake" else "thread_delivery" if resolved else NOTICE_KIND
    if timing in {"record_only", "dropped"}:
        notify(conn, notice_id, entry.subject, recipient, body, kind=kind, event=(entry.kind, entry.detail),
               timing=timing)
    else:
        source = ({"thread_subject": list(entry.subject)} if resolved or not event_id
                  else {"lane_event_id": event_id})
        metadata = {**source, "root_generation": generation, "logical_delivery_id": notice_id}
        if kind == "thread_delivery":
            metadata["managed_desk_copy"] = True
        _insert_outbound_notice_conn(conn, notice_id=notice_id, tell_id=notice_id, dedupe_key=notice_id,
            kind=kind, recipient_stream_id=target, body=ensure_notice_marker(notice_id, body), metadata=metadata)
    conn.execute("""INSERT INTO v2_thread_filing_state
        (source,subject_stream,subject_id,position,happened_at,reply_state) VALUES (?,?,?,?,?,?)""",
        (NOTICE_KIND, namespace, identity, position, tags.timestamp(), timing))
