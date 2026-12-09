"""Subscription policy for filed events. The shadow observer is its only caller."""

from dataclasses import dataclass

from account_notices import PRIMARY_KINDS
from assistant_lane_rulings import _ACTION_KINDS
from store_lifecycle_authority import front_desk_principal, front_desk_spec
from store_work_lanes import _session_conn, work_lane_lead_qualifies

TIMING_ORDER = {"immediate": 0, "next_wake": 1, "record_only": 2, "dropped": 3}
IMMEDIATE_NOTICES = PRIMARY_KINDS | {
    "account_cap_blocker", "account_pool_cap_warning", "account_pool_meter_problem",
    "account_pool_meter_recovered", "dispatch_no_reply", "external_work_due",
    "fleet_snapshot", "operator_close_children", "owed_due", "screen_lease_contended",
    "screen_lease_revoked", "spawn_delivery_failed", "wake_missed", "work_item_tracking_desk",
    "assistant_lane_ruling_overdue", "assistant_lane_ruling_withdrawn", "assistant_lane_ruling_unruled",
    "assistant_lane_ruling_unproven", "assistant_authority_lost", "assistant_authority_restored",
    "advisor_session_failed", "advisor_answer",
}
HELD_NOTICES = {
    "account_cap_reminder", "account_control_parent", "account_control_child",
    "account_control_summary", "asset_review", "assistant_composite_authority",
    "assistant_composite_authority_request", "assistant_lane_ruling_request",
    "assistant_restore", "authority_restore_exhausted", "authority_restore_ineligible",
    "authority_restore_inhibited", "authority_restore_rate_limited", "codex_capacity_exhausted",
    "context_advisory", "daemon_restart", "error_alert", "fd_turn_budget", "gate_queue",
    "guidelines", "heartbeat_silence", "reconciler", "role_baseline", "screen_monitor", "send_swept",
    "status_card", "status_card_combined", "watch", "wmi_daily_brief",
} - IMMEDIATE_NOTICES


def defaults():
    for detail in sorted(IMMEDIATE_NOTICES):
        yield "desk", "notice", detail, "immediate"
    for detail in sorted(HELD_NOTICES):
        yield "desk", "notice", detail, "next_wake"
    yield "desk", "notice", "tree_idle", "dropped"
    for action in sorted(_ACTION_KINDS):
        for verdict in ("approve", "revise", "deny"):
            yield "desk", "ruling", f"{action}:{verdict}", "immediate"
    yield "lane_owner", "notice", "work_item_tracking", "immediate"
    yield "parent", "report", "done", "immediate"
    yield "parent", "failure", "report", "immediate"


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


def resolve(event, rows, *, desk, owner, led, parent):
    if event.address_rule:
        return (Delivery("direct", event.address, "immediate", event.address_rule),) if event.address else ()
    if event.subject[0] == "delivery" or event.kind == "delivery":
        return ()

    bindings = {"desk": desk, "lane_owner": owner, "parent": parent}
    applicable = (row for row in rows if _matches(event, row, led)
                  and (event.subject[0] != "report" or row["role"] == "parent"))
    selected = []
    roles, seats = set(), set()
    for row in sorted(applicable, key=_precedence):
        role = row["role"]
        target = bindings[role]
        if not target or role in roles or target[0] in seats:
            continue
        roles.add(role)
        seats.add(target[0])
        selected.append(Delivery(role, target, row["timing"], row["id"], bool(row["is_default"])))
    return tuple(selected)
