"""Subscription policy for filed events, used by the shadow observer and request delivery."""

from dataclasses import dataclass

from account_notices import PRIMARY_KINDS
from assistant_lane_rulings import _ACTION_KINDS
from store_lifecycle_authority import front_desk_principal, front_desk_spec
from store_work_lanes import _session_conn, qualified_lead_lane_conn, work_lane_lead_qualifies
from thread_placement import ASSIGNMENT
from thread_source_events import AUTHORITY_RESTORE_NOTICES, RULING_PREFIXES

TIMING_ORDER = {"immediate": 0, "next_wake": 1, "record_only": 2, "dropped": 3}
UPGRADED_DESK_IMMEDIATE = {"daemon_restart", "gate_queue", "screen_monitor", "wmi_daily_brief"}
# The ruling projection below only specializes typed result carriers. Those
# bypass desk digest admission unless the actual result is a clean spawn.
IMMEDIATE_NOTICES = PRIMARY_KINDS | set(RULING_PREFIXES.values()) | AUTHORITY_RESTORE_NOTICES | UPGRADED_DESK_IMMEDIATE | {
    "account_cap_blocker", "account_pool_cap_warning", "account_pool_meter_problem",
    "account_pool_meter_recovered", "dispatch_no_reply", "assistant_filing_deferred", "external_work_due",
    "fleet_gap", "fleet_check_fault", "fleet_snapshot", "guidance_batch", "guidelines", "operator_close_children", "owed_due", "screen_lease_contended",
    "screen_lease_revoked", "spawn_delivery_failed", "wake", "wake_missed",
    "wake_urgent", "work_item_tracking_desk",
    "assistant_lane_ruling_overdue",
}
HELD_NOTICES = {
    "account_cap_reminder", "account_control_parent", "account_control_child",
    "account_control_summary", "asset_review", "assistant_composite_authority",
    "assistant_composite_authority_request", "assistant_lane_ruling_request",
    "assistant_restore", "codex_capacity_exhausted",
    "context_advisory", "daemon_restart", "error_alert", "fd_turn_budget",
    "heartbeat_silence", "reconciler", "role_baseline", "send_swept",
    "status_card", "status_card_combined", "watch",
} - IMMEDIATE_NOTICES


def defaults():
    for detail in sorted(IMMEDIATE_NOTICES):
        yield "desk", "notice", detail, "immediate"
    for detail in sorted(HELD_NOTICES):
        yield "desk", "notice", detail, "next_wake"
    yield "desk", "notice", "tree_idle", "dropped"
    yield "desk", "notice", "context_advisory:other_seat", "dropped"
    for action in sorted(_ACTION_KINDS):
        for verdict in ("approve", "revise", "deny"):
            yield "desk", "ruling", f"{action}:{verdict}", "immediate"
    yield "lane_owner", "notice", "work_item_tracking", "immediate"
    yield "parent", "report", "done", "immediate"
    yield "parent", "failure", "report", "immediate"
    yield "lane_owner", "failure", "report", "immediate"
    yield "lane_owner", "lane_update", "lane_blocked", "immediate"
    yield "desk", "notice", "error_alert:immediate", "immediate"
    yield "lane_owner", "request", "none", "immediate"
    yield "lane_owner", "request", "blocked", "immediate"
    yield "desk", "request", "blocked", "immediate"


@dataclass(frozen=True)
class Event:
    subject: tuple
    kind: str
    detail: str
    place: dict
    sender: str
    position: int
    address_rule: str | None = None
    address: tuple | None = None
    recipient_lane_id: str | None = None


@dataclass(frozen=True)
class Delivery:
    role: str
    seat: tuple
    timing: str
    rule: str
    is_default: bool = False


def desk_binding(conn, composite):
    try:
        principal = front_desk_principal(conn, front_desk_spec(composite))
    except ValueError:
        return None
    return (principal["stream_id"], principal["session_generation"]) if principal else None


def lane_owner(conn, lane_id, desk):
    """Return the effective owner and whether the lane has a qualifying lead."""
    lane = conn.execute("""SELECT bound_stream_id,bound_generation FROM v2_assistant_composite_lanes
        WHERE lane_id=? AND work_state IS NOT NULL""", (lane_id,)).fetchone() if lane_id else None
    if lane is not None:
        lane = dict(lane)
        stream = lane["bound_stream_id"]
        if stream and work_lane_lead_qualifies(lane, _session_conn(conn, stream)):
            return (stream, lane["bound_generation"]), True
    return desk, False


def led_lane(conn, stream, generation):
    """Return the open lane this exact seat generation leads (lane_owner's lead predicate, open lanes only)."""
    return qualified_lead_lane_conn(conn, stream, generation) if stream and generation else None


def _matches(event, row, led):
    selector = row["selector"]
    if row["kind"] != event.kind or row["detail"] not in (None, event.detail):
        return False
    if not row["is_default"] and event.position <= row["after_position"]:
        return False
    if selector == "any":
        return bool(row["is_default"])
    if selector == "all_led_lanes":
        return led
    return bool(event.place.get(selector)) and event.place[selector] == row["selector_value"]


def _precedence(row):
    return (TIMING_ORDER[row["timing"]], row["detail"] is None,
            row["selector"] in {"any", "all_led_lanes"}, row["is_default"], row["id"])


def resolve(event, rows, *, desk, owner, led, parent, thread_lead=None):
    selected = []
    if event.address_rule and event.address:
        direct = Delivery("direct", event.address, "immediate", event.address_rule)
        # A filed blocker to its own lane lead can also admit a managed desk copy.
        if ((event.address_rule, event.kind, event.detail) != ("addressed_tell", "tell", "blocker")
                or event.place.get("basis") != ASSIGNMENT
                or event.recipient_lane_id != event.place.get("lane")
                or not led or event.address != owner):
            return (direct,)
        selected.append(direct)
        rows = (row for row in rows if row["role"] == "desk" and not row["is_default"]
                and row["selector"] in {"lane", "all_led_lanes"})
    if event.subject[0] == "delivery" or event.kind == "delivery":
        return ()

    bindings = {"desk": desk, "lane_owner": owner, "parent": parent, "thread_lead": thread_lead}
    applicable = [row for row in rows if _matches(event, row, led)
                  and (event.subject[0] != "report" or row["role"] == "parent"
                       or (row["role"] == "lane_owner" and event.kind == "failure" and event.place.get("lane")))]
    # A matching user-set row replaces its subscriber's defaults for this event.
    chosen = {row["role"] for row in applicable if not row["is_default"]}
    applicable = [row for row in applicable if not (row["is_default"] and row["role"] in chosen)]
    roles = set()
    seats = {item.seat[0] for item in selected}
    for row in sorted(applicable, key=lambda row: (event.subject[0] == "report" and row["role"] != "parent",
                                                   _precedence(row))):
        role = row["role"]
        target = bindings[role]
        if not target or role in roles or target[0] in seats:
            continue
        roles.add(role)
        seats.add(target[0])
        selected.append(Delivery(role, target, row["timing"], row["id"], bool(row["is_default"])))
    return tuple(selected)
