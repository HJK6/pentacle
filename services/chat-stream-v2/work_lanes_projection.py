"""The one daemon projection of first-class work lanes for mobile and web.

Pure functions build the ``work_lanes.inventory`` frame from stored lane rows
(``Store.work_lane_rows``) and the in-memory session presence
(``sessions.list_open()``).  ``WorkLanesInventory`` is the signature-deduped
emitter beside ``InventoryEmitter``.  Wire contract:
``docs/reference/web_work_lanes.md`` and ``pentacle-chat-core/tests/fixtures/work-lanes-inventory.json``.
"""
from __future__ import annotations

import asyncio
import hashlib
from contextvars import copy_context; from store_host_transfer import actor_context
import math
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, NamedTuple

import work_lane_updates
from work_lane_progress import lane_state, lane_progress, seat_live, seat_working, working_spec_ids, member_status_behind
from store_work_index import member_ids
from store import FeatureReadTimeout, StoreReadBusy
from store_work_lane_episodes import LaneEpisodeSink
from _shared.lane_icons import resolve_icon
from _shared.lane_hues import resolve_hue
from _shared.notifications_store import NotificationStoreNotStarted
from _shared.summary_prose import field_line
from work_lane_worked import WorkedCache
from _shared.work_goals import goal_id, project_goals, wire_title
import work_expected_waits as expected_waits
from _shared.checkpoint_policy import detail_field_keys, policy_revision


def detail_member_keys():
    return detail_field_keys() | {"blocked_line", "checkpoint_state", "checkpoint_deficiencies", "checkpoint_revision",
        "checkpoint_policy_revision", "checkpoint_changed_at", "checkpoint_first_observed_at",
        "goal_text", "goal_text_truncated", "goal_source",
        "progress_at", "summary_line", "estimate_first", "unblocks", "recent", "latest_event", "status_behind"}

def _line(member, field_id, raw_key):
    """Whole valid label or null; a duplicate label is never valid, though raw text keeps the first."""
    if any(d.get("code") == field_id + "_duplicate" for d in member.get("checkpoint_deficiencies") or []):
        return None
    return field_line(field_id, member.get(raw_key))


LANE_FRAME_CAP = 64
BUSY_RETRY_BACKOFF_S = 1.0
# Durable seat fields the lane reconciles read; activity and display fields are not inputs.
LANE_INPUT_FIELDS = ("stream_id", "session_generation", "status", "presumed_dead_at", "offline_since_ts",
                     "pane_status", "role", "visibility", "provider", "assigned_spec_id", "spec_id", "spec_ids")


def _grants(row: dict[str, Any]) -> list[list[Any]]:
    """Attendance grant identities and provenance; grant times are not lane inputs."""
    grants = row.get("spec_binding_provenance")
    if isinstance(grants, str):
        try:
            grants = json.loads(grants)
        except ValueError:
            return [[grants]]
    if not isinstance(grants, list):
        return []
    return sorted(([grant.get("spec_id"), grant.get("provenance"), grant.get("granting_principal")]
                   if isinstance(grant, dict) else [grant] for grant in grants), key=str)


def lane_input_signature(sessions: list[dict[str, Any]]) -> str:
    return json.dumps(sorted([[*(row.get(key) for key in LANE_INPUT_FIELDS), _grants(row)] for row in sessions],
                             key=str), default=str, separators=(",", ":"))
log = logging.getLogger(__name__)
OPERATORS = "operators"  # Beside None, every lane reader, and the principal of one person.
_STATE_ORDER = {"blocked": 0, "active": 1, "paused": 2, "done": 3}


def _iso_now() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z"


def _card(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    return raw if isinstance(raw, dict) else {}


def _status_card(raw: Any) -> dict[str, Any]:
    card = _card(raw)
    step = None
    for item in card.get("plan") or []:
        if isinstance(item, dict) and item.get("status") in {"active", "in_progress"}:
            step = item.get("text")
            break
    return {"goal": card.get("goal"), "active_step": step, "update": card.get("update"),
            "eta_at": card.get("eta_at"), "eta_set_at": card.get("eta_set_at"),
            "updated_at": card.get("updated_at")}


def _lead(lane: dict[str, Any], presence: dict[str, Any] | None, now_iso: str) -> dict[str, Any] | None:
    if not lane.get("bound_stream_id"):
        return None
    row = lane.get("_lead_row") or {}
    live = presence or {}
    if live.get("session_generation") and live["session_generation"] != lane.get("bound_generation"):
        live = {}
    qualifies = bool(lane.get("_qualifies"))
    card = _status_card(live.get("status_card") if presence is not None else row.get("status_card"))
    eta = card.get("eta_at")
    online = bool(live.get("online")) if presence is not None else False
    return {
        "stream_id": lane["bound_stream_id"], "generation": lane.get("bound_generation"),
        "qualifies": qualifies, "status": row.get("status") or "unknown",
        "visibility": row.get("visibility") or "default",
        # Existing client team-busy field; identity/online/card remain the lead's.
        "presence": {"online": online,
                     "working": bool(lane.get("_members_working") or seat_working(live)),
                     "capture_liveness": live.get("capture_liveness") or ("idle" if online else "transport_unknown"),
                     "last_activity": live.get("last_activity")},
        "status_card": card,
        "eta_stale": bool(eta) and (not qualifies or str(eta) < now_iso),
    }


SEAT_CAP = 8
_ROLE_ORDER = {"lead": 0, "nexus": 1, "planner": 2, "worker": 3, "qa": 4}


def _activity(row: dict[str, Any]) -> str:
    """An observation of the seat, never progress, intent or a pause."""
    if not seat_live(row):
        return "offline"
    if seat_working(row, descendants=False):
        return "working"
    return "idle" if row.get("online") else "unknown"


def attributed_seats(sessions_by_stream, desk=None):
    from work_attendance import attendance_ids, item_seat

    by_spec = {}
    for stream, row in sessions_by_stream.items():
        if item_seat(row, stream, desk):
            for item in attendance_ids(row):
                by_spec.setdefault(item, []).append((stream, row))
    return by_spec


def attribute_members(members: list[dict[str, Any]], sessions_by_stream: dict[str, dict[str, Any]],
                      questions_by_spec: dict[str, dict[str, Any]] | None, *, seats_by_spec=None, executing=None) -> list[dict[str, Any]]:
    from work_attendance import reported_owner, seat_live as durable_live

    by_spec = attributed_seats(sessions_by_stream) if seats_by_spec is None else seats_by_spec
    out = []
    for member in members:
        rows = sorted(by_spec.get(member["spec_id"], []),
                      key=lambda pair: (_ROLE_ORDER.get(pair[1].get("role"), 9), pair[0]))
        seats = []
        for stream, row in rows:
            live = sessions_by_stream.get(stream)
            if live is None or live.get("session_generation") != row.get("session_generation"):
                live = row
            activity = _activity(live)
            if executing is not None and activity == "working" and executing.get(stream) != member["spec_id"]:
                activity = "idle"
            seats.append({"stream_id": stream, "role": row.get("role"), "host": row.get("host"),
                          "visibility": row.get("visibility"), "parent_stream_id": row.get("parent_stream_id"),
                          "activity": activity, "last_activity": live.get("last_activity")})
        question = (questions_by_spec or {}).get(member["spec_id"]) or {}
        lead = next(((seat, row) for seat, (_, row) in zip(seats, rows)
                     if durable_live(row) and reported_owner(row, member["spec_id"])), None)
        lead_seat = None
        if lead:
            seat, row = lead
            card = _status_card(row.get("status_card"))
            step = card["active_step"]
            if isinstance(step, str) and len(step) > 120:
                step = step[:119] + "…"
            lead_seat = {key: seat[key] for key in ("stream_id", "host", "activity")}
            lead_seat.update(provider=row.get("provider"), eta_at=card["eta_at"], active_step=step)
        # Keep lead selection independent of activity, then preserve role and stream within each group.
        seats.sort(key=lambda seat: seat["activity"] != "working")
        out.append({**member, "seats": seats[:SEAT_CAP], "seats_total": len(seats),
                    "lead_seat": lead_seat,
                    "open_questions": {"count": int(question.get("count") or 0),
                                       "first_question_id": question.get("first_question_id")}})
    return out


def _external_projection(lane):
    from datetime import datetime, timezone
    context = lane.get("_external_packets") or {}
    members = {m["spec_id"] for m in lane.get("_members", [])}
    rows = [r for r in context.get("packets", []) if r["spec_id"] in members]
    def iso(at):
        return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    summary = None
    if rows:
        summary = {"label": context["label"], **{state: sum(r["state"] == state for r in rows)
                   for state in ("working", "queued", "review")},
                   "verified_at": iso(max(r["evidence_at"] for r in rows))}
    details = {}
    order = {"working": 0, "review": 1, "queued": 2}
    for row in sorted(rows, key=lambda r: (order[r["state"]], r["tag"])):
        items = details.setdefault(row["spec_id"], [])
        if len(items) < 4:
            items.append({"label": context["label"], "ref": row["tag"], "state": row["state"],
                          "verified_at": iso(row["evidence_at"])})
    return summary, details


def project_lane(lane: dict[str, Any], presence: dict[str, Any] | None, now_iso: str,
                 *, index_available: bool | None = None, all_members: bool = False,
                 sessions_by_stream: dict[str, dict[str, Any]] | None = None,
                 questions_by_spec: dict[str, dict[str, Any]] | None = None,
                 worked_by_spec: dict[str, dict[str, Any] | None] | None = None,
                 seats_by_spec=None, activity_snapshot=None) -> dict[str, Any]:
    lane = dict(lane)
    if index_available is not None:
        lane["_work_index_available"] = index_available
    if presence is not None:
        lane["_qualifies"] = bool(lane.get("_qualifies") and seat_live(presence)
                                   and (not presence.get("session_generation")
                                        or presence["session_generation"] == lane.get("bound_generation")))
    # Presence supplies activity only; it never grants ownership or activation.
    executing = None
    lane_only = set()
    if "_attendance_rows" in lane:
        from work_activity import project_activity
        executing, lane_only = activity_snapshot or project_activity(lane["_attendance_rows"], sessions_by_stream or {})
    lane["_working_specs"] = working_spec_ids(lane, list((sessions_by_stream or {}).values()), executing=executing)
    lane["_members_working"] = bool(lane["_working_specs"] or lane.get("lane_id") in lane_only)
    # One wait verdict per member over the full membership, before any preview cap.
    wait_views = {m["spec_id"]: view for m in lane.get("_members") or []
                  if (view := expected_waits.view(m, now_iso, index_available=bool(lane.get("_work_index_available")),
                                                  questions=questions_by_spec))}
    lane["_waits"] = {spec: view["until"] for spec, view in wait_views.items() if view["state"] == "waiting"}
    if wait_views and lane.get("_detail_revision"):
        # Wait states change with the clock alone, so they are revision inputs: inventory and detail
        # projected at one instant share a revision, and an expiry changes it. Lanes without waits keep theirs.
        lane["_detail_revision"] = hashlib.sha256(json.dumps(
            [lane["_detail_revision"], sorted((spec, view["state"]) for spec, view in wait_views.items())],
            separators=(",", ":")).encode("utf-8")).hexdigest()
    state, reason = lane_state(lane)
    external_summary, external_details = _external_projection(lane)
    members = lane.get("_members") or []
    # Legacy rows without attendance or questions retain their original null signal.
    # A current service must not let a failed question read enable legacy heuristics.
    activity = "unknown" if "_attendance_rows" in lane else None
    if (sessions_by_stream is not None and lane["_members_working"]
            and (activity is not None or questions_by_spec is not None)):
        activity = "working"
    elif sessions_by_stream is not None and questions_by_spec is not None:
        member_ids = {m["spec_id"] for m in members}
        packets = (lane.get("_external_packets") or {}).get("packets", [])
        if any(p["spec_id"] in member_ids and p["state"] == "queued" for p in packets):
            activity = "waiting_on_dot"
        elif any((questions_by_spec.get(identity) or {}).get("count") for identity in member_ids):
            activity = "waiting_on_you"
        elif lane.get("work_state") == "blocked" or (not lane.get("_has_work_seat") and any(m.get("status") == "blocked" for m in members)):
            activity = "blocked"
        else:
            activity = "idle"
    waiting = None
    if lane["_waits"]:
        waiting = {"items": len(lane["_waits"]), "next_check": min(lane["_waits"].values(), key=expected_waits.epoch)}
        if activity is not None:
            # A valid wait is never the lane's blocker; a stored or other member blocker still is.
            real = lane.get("work_state") == "blocked" or (not lane.get("_has_work_seat") and any(
                m.get("status") == "blocked" and m["spec_id"] not in lane["_waits"] for m in members))
            if activity == "blocked" and not real:
                # Waiting only when every unfinished member waits; mixed work keeps its ordinary activity.
                unfinished = [m for m in members if m.get("status") not in expected_waits.TERMINAL]
                waiting["activity"] = "waiting" if all(m["spec_id"] in lane["_waits"] for m in unfinished) else "idle"
            else:
                waiting["activity"] = activity
    progress = lane_progress(lane, now_iso=now_iso, index_available=index_available, all_members=all_members)
    if "_updates" in lane:
        lane.update(_lead_etas={}, _now=now_iso)
    detail_keys = detail_member_keys()
    if sessions_by_stream is not None and lane.get("_attendance_desk", None) is not False:
        from work_attendance import reported_owner, seat_live as durable_live
        by_spec = (attributed_seats(lane.get("_attendance_rows", sessions_by_stream), lane.get("_attendance_desk"))
                   if seats_by_spec is None else seats_by_spec)
        lane["_attended_specs"] = {m["spec_id"] for m in lane.get("_members", []) if by_spec.get(m["spec_id"])}
        if "_updates" in lane:
            for spec in lane["_attended_specs"]:
                leads = sorted((pair for pair in by_spec[spec]
                                if durable_live(pair[1]) and reported_owner(pair[1], spec)),
                               key=lambda pair: (_ROLE_ORDER.get(pair[1].get("role"), 9), pair[0]))
                if leads:
                    lane["_lead_etas"][spec] = _status_card(leads[0][1].get("status_card"))["eta_at"]
        # Preserve the installed client's needs-you gate even when every
        # question-bearing member falls beyond its eight-row inventory preview.
        if not all_members and not any((questions_by_spec or {}).get(m["spec_id"], {}).get("count")
                                       for m in progress["members"]):
            question_member = next((m for m in lane.get("_members") or []
                                    if (questions_by_spec or {}).get(m["spec_id"], {}).get("count")), None)
            if question_member is not None and progress["members"]:
                progress["members"] = [*progress["members"][:-1], question_member]
        progress["members"] = attribute_members(progress["members"], sessions_by_stream, questions_by_spec, seats_by_spec=by_spec, executing=executing)
    progress["members"] = [{**{k: v for k, v in member.items()
                               if not k.startswith("_") and (all_members or k not in detail_keys | {"criteria", "checks", "acceptance_error", "transitions"})},
                             "worked": (worked_by_spec or {}).get(member["spec_id"]),
                             "lead_seat": member.get("lead_seat"),
                             "status_line": _line(member, "status", "status_text"),
                             "next_line": _line(member, "next_action", "next_action_text"),
                             **({"expected_wait": wait_views[member["spec_id"]]} if member["spec_id"] in wait_views else {}),
                             **({"blocked_line": _line(member, "blockers", "blockers_text"),
                                 "progress_at": member.get("_progress_at"),
                                 "latest_event": member.get("_latest_event"),
                                 "status_behind": member_status_behind(member, now_iso, bool(lane.get("_work_index_available"))),
                                 "criteria": member.get("criteria", []),
                                 "transitions": member.get("transitions", [])} if all_members else {})}
                            for member in progress["members"]]
    if all_members:
        for member in progress["members"]:
            if member["spec_id"] in external_details:
                member["external"] = external_details[member["spec_id"]]
            for key in detail_keys:
                member.setdefault(key, [] if key in {"checkpoint_deficiencies", "unblocks", "recent"} else None)
            if not lane.get("_work_index_available") or member.get("observation", {}).get("quality") != "fresh":
                member["checkpoint_state"] = "unverifiable"
            member["checkpoint_policy_revision"] = member.get("checkpoint_policy_revision") or policy_revision()
    lead = _lead(lane, presence, now_iso)
    if activity == "unknown" and lead:
        # Older phones discard an unknown activity and use this legacy team signal.
        lead["presence"]["working"] = False
    return {
        **({"activity": activity} if state != "done" and not lane.get("parked_at") else {}),
        **({"waiting": waiting} if waiting and state != "done" and not lane.get("parked_at") else {}),
        **({"external": external_summary} if external_summary else {}),
        "lane_id": lane["lane_id"], "title": lane.get("title"), "summary": lane.get("summary") or "",
        **({"project_id": lane["project_id"]} if lane.get("project_id") else {}),
        "icon": resolve_icon(lane.get("icon")),
        "hue": resolve_hue(lane.get("hue")),
        "state": state, "state_reason": reason, "blocker": lane.get("blocker"),
        **({"parked": {"at": lane["parked_at"][:19] + "Z", "reason": lane["parked_reason"]}}
           if state == "paused" and lane.get("parked_at") else {}),
        "owner_kind": lane.get("owner_kind"), "version": int(lane["version"]),
        "updated_at": lane.get("updated_at"), "first_admitted_at": lane.get("first_admitted_at"),
        "done_at": lane.get("done_at"),
        "lead": lead,
        **({"accountable_thread_id": lane["accountable_thread_id"], "executor": lane.get("executor")}
           if lane.get("accountable_thread_id") else {}),
        "visible_chat": {"stream_id": lane.get("visible_chat_stream_id"),
                         "generation": lane.get("visible_chat_generation"),
                         "kind": lane.get("_chat_kind") or "session",
                         "available": lane.get("_chat_available") or "unavailable"},
        "last_update": lane.get("_last_update"),
        **lane.get("_updates", {}),
        "progress_at": max((m["_progress_at"] for m in lane.get("_members") or [] if m.get("_progress_at")), default=None),
        "state_at": lane.get("_state_at"),
        **progress, **project_goals(lane, all_goals=all_members),
        **({"visibility_counts": visibility_counts(lane.get("_members") or [], sessions_by_stream, questions_by_spec,
                                                  source_available=lane.get("_work_index_available", False),
                                                  packets=(lane.get("_external_packets") or {}).get("packets", []),
                                                  waiting=lane["_waits"], executing=executing)}
           if all_members else {}),
    }


def visibility_counts(members, sessions, questions, *, source_available, packets=(), waiting=(), executing=None):
    """Distinct item counts over the complete snapshot; unknowns are explicit.

    ``blocked`` stays the raw stored count for older readers; ``waiting`` counts the
    blocked items whose expected wait is valid, so updated readers show both apart."""
    from store_specs import effective_assignment
    ids = {member["spec_id"] for member in members}
    complete = bool(source_available and all(member.get("observation", {}).get("quality") == "fresh"
                                            for member in members))
    working = (set(executing.values()) if executing is not None else
               {effective_assignment(row) for row in (sessions or {}).values() if seat_working(row, descendants=False)}) & ids
    working |= {r["spec_id"] for r in packets if r["state"] == "working"} & ids
    return {"unfinished": sum(m.get("terminal") not in {"completed", "deprecated"} for m in members) if complete else None,
            "working": len(working) if sessions is not None else None,
            "blocked": sum(m.get("status") == "blocked" for m in members) if complete else None,
            **({"waiting": sum(m["spec_id"] in waiting for m in members) if complete else None} if waiting else {}),
            "needs_answer": sum(bool((questions or {}).get(identity, {}).get("count")) for identity in ids) if questions is not None else None,
            "checkpoint_deficient": sum(m.get("checkpoint_state", "unverifiable") != "valid" for m in members) if complete else None,
            "complete": {"source": complete, "presence": sessions is not None, "questions": questions is not None}}


# The show reply carries the newest lane events; item changes reach members through
# the bounded trail, so the whole history never has to fit in one frame.
SHOW_EVENT_BOUND = 100


def page_lane_detail(shown: dict, projected: dict, *, members_limit=32,
                     members_after=None, goal_filter=None, sessions_by_stream=None, questions_by_spec=None,
                     _all_members=False) -> dict:
    """A live cursor page; aggregate/goals/revision inputs were computed uncapped."""
    from _shared.specs_parser import WORK_SPEC_ID_RE
    if type(members_limit) is not int or not 1 <= members_limit <= 32:
        raise ValueError("work_lane_members_limit_invalid")
    if members_after is not None and (not isinstance(members_after, str)
                                     or not WORK_SPEC_ID_RE.fullmatch(members_after)):
        raise ValueError("work_lane_members_cursor_invalid")
    if goal_filter is not None and (not isinstance(goal_filter, str)
                                   or goal_filter not in {goal["goal_id"] for goal in projected.get("goals", [])}):
        raise ValueError("work_lane_goal_filter_invalid")
    selected = sorted((member for member in projected["members"]
                       if goal_filter is None or member.get("goal_id") == goal_filter),
                      key=lambda member: member["spec_id"])
    total = len(selected)
    remaining = [member for member in selected if members_after is None or member["spec_id"] > members_after]
    page = remaining if _all_members else remaining[:members_limit]
    cursor = page[-1]["spec_id"] if page and len(remaining) > len(page) else None
    from work_lane_progress import progress_trail
    trail_events, unblocks = shown.get("_trail_events") or [], shown.get("_unblocks") or {}
    # The cursor sorts by ID. Keep stored positions for ordered explicit-list repairs.
    explicit_positions = {spec: i for i, spec in enumerate(member_ids(shown["lane"]))}
    page = [{**member, "unblocks": unblocks.get(member["spec_id"], [])[:4],
             "recent": progress_trail(trail_events, {member["spec_id"]})} for member in page]
    # Keep the legacy projection page, but serialize new source prose/metadata
    # only in the canonical top-level detail members, never twice per response.
    legacy_page = [{key: value for key, value in member.items() if key not in detail_member_keys()} for member in page]
    projection = {**{key: value for key, value in projected.items() if not key.startswith("_")}, "members": legacy_page, "members_total": total,
                  "members_next": cursor,
                  "recent": progress_trail(trail_events, {member["spec_id"] for member in projected["members"]})}
    if goal_filter is not None:
        # Reuse the full membership census, not this cursor page. Goal prose is
        # included once for the selected goal, never in goal previews.
        members = [member for member in projected["members"] if member.get("goal_id") == goal_filter]
        # Full activity is captured before seat caps in project_lane.
        from work_activity import project_activity
        seats = (shown.get("_projection_row") or {}).get("_attendance_rows")
        executing = project_activity(seats, sessions_by_stream or {})[0] if seats is not None else None
        goal_counts = visibility_counts(members, sessions_by_stream, questions_by_spec, executing=executing,
                                       source_available=shown.get("_work_index", {}).get("available", False),
                                       packets=(shown.get("_projection_row", {}).get("_external_packets") or {}).get("packets", []),
                                       waiting={m["spec_id"] for m in members
                                                if (m.get("expected_wait") or {}).get("state") == "waiting"})
        selected = next(goal for goal in projected["goals"] if goal["goal_id"] == goal_filter).copy()
        parked_at = selected.pop("parked_at", None)
        record = next((r for identity, r in (shown.get("_projection_row", {}).get("_goals") or {}).items()
                       if goal_id(identity) == goal_filter), {})
        facts = record.get("facts", {})
        detail = facts.get("_detail") or {}
        if parked_at is not None:
            selected["parked"] = {"at": parked_at, "reason": facts["parked_reason"]}
        projection["selected_goal"] = {**selected, "visibility_counts": goal_counts, **detail,
                                       "summary_line": detail.get("summary_line"),
                                       "recent": progress_trail(trail_events, {member["spec_id"] for member in members}),
                                       "source": {"epic_id": facts.get("epic_id"),
                                                  "revision": record.get("source_hash")}}
    lane = {key: value for key, value in shown["lane"].items()
            if not key.startswith("_") and key not in {"members", "members_json", "hue_open_order"}}
    lane["work_state_reason"] = projected.get("state_reason")
    lane["members"] = [member["spec_id"] for member in page]
    response = {"type": "work_lanes.show.ok", "lane": lane, "projection": projection,
                "events": shown["events"][-SHOW_EVENT_BOUND:], "events_total": len(shown["events"]),
                "updates": shown["updates"], "members": page,
                "members_total": total, "members_next": cursor,
                "explicit_member_positions": {m["spec_id"]: explicit_positions[m["spec_id"]] for m in page
                                              if m["spec_id"] in explicit_positions},
                "detail_revision": projected.get("detail_revision"),
                "work_index": shown["_work_index"]}
    if "slices" in shown:
        response.update(slices=shown["slices"], slice_links=shown["slice_links"])
    # Use the actual normal response encoding's conservative ASCII size too:
    # either encoding must fit the transport ceiling, never truncate goals.
    if not _all_members and len(json.dumps(response).encode("utf-8")) > 4 * 1024 * 1024:
        raise ValueError("work_lane_show_too_large")
    return response


def server_order(lanes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """blocked, active, paused (then done); within a group updated_at desc, then lane_id."""
    out = sorted(lanes, key=lambda lane: lane["lane_id"])
    out.sort(key=lambda lane: str(lane.get("updated_at") or ""), reverse=True)
    out.sort(key=lambda lane: _STATE_ORDER.get(lane["state"], 9))
    return out


def project_lanes(rows: list[dict[str, Any]], presence_by_stream: dict[str, dict[str, Any]] | None,
                  now_iso: str | None = None, *, index_available: bool | None = None,
                  questions_by_spec: dict[str, dict[str, Any]] | None = None,
                  worked_by_spec: dict[str, dict[str, Any] | None] | None = None) -> list[dict[str, Any]]:
    now_iso = now_iso or _iso_now()
    presence = presence_by_stream or {}
    by_desk = {}
    activity = {}
    lanes = []
    for row in rows:
        desk = row.get("_attendance_desk")
        attendance = row.get("_attendance_rows", presence_by_stream)
        key = (desk, id(attendance))
        if attendance is not None and desk is not False and key not in by_desk:
            by_desk[key] = attributed_seats(attendance, desk)
            if "_attendance_rows" in row:
                from work_activity import project_activity
                activity[key] = project_activity(attendance, presence)
        lanes.append(project_lane(row, presence.get(str(row.get("bound_stream_id") or "")), now_iso,
                                  index_available=index_available, sessions_by_stream=presence_by_stream,
                                  questions_by_spec=questions_by_spec, worked_by_spec=worked_by_spec,
                                  seats_by_spec=by_desk.get(key), activity_snapshot=activity.get(key)))
    return server_order(lanes)


class _InventoryFrame(dict):
    """Transient pre-cap evidence, separate from the serialized inventory."""


def build_frame(rows: list[dict[str, Any]], presence_by_stream: dict[str, dict[str, Any]] | None,
                *, now_iso: str | None = None, cap: int = LANE_FRAME_CAP,
                work_index: dict[str, Any] | None = None,
                asked: dict[str, list[dict[str, Any]]] | None = None,
                worked_by_spec: dict[str, dict[str, Any] | None] | None = None) -> dict[str, Any]:
    now_iso = now_iso or _iso_now()

    def project(rows, questions):
        return project_lanes(rows, presence_by_stream, now_iso,
                             index_available=bool(work_index["available"]) if work_index is not None else None,
                             questions_by_spec=questions, worked_by_spec=worked_by_spec)
    questions = questions_for(asked, None)
    lanes = [lane for lane in project(rows, questions) if lane["state"] != "done"]
    counts = {"open": len(lanes), "active": 0, "paused": 0, "blocked": 0}
    for lane in lanes:
        counts[lane["state"]] += 1
    frame_lanes = lanes[:cap]
    included = {lane["lane_id"] for lane in frame_lanes}
    projects = []
    for project in (rows[0].get("_projects", []) if rows else []):
        selected = [lane_id for lane_id in project["lanes"] if lane_id in included]
        if selected:
            projects.append({key: project[key] for key in ("project_id", "title", "icon", "version")} | {"lanes": selected})
    frame = _InventoryFrame(type="work_lanes.inventory", lanes=frame_lanes, projects=projects, counts=counts,
                            truncated=len(lanes) > cap, generated_at=now_iso,
                            work_index=work_index or {"available": False, "root_configured": False,
                                "snapshot_at": None, "last_sweep_at": None, "error": "work_index_unavailable"})
    # None is not known yet: a page keeps what it was told last.
    frame["question_places"] = None if asked is None else _question_places(frame_lanes, rows, questions)
    readers = {}
    shown = [row for row in rows if row["lane_id"] in included]
    for reader in {q["reader"] for entry in (asked or {}).values() for q in entry} - {None, ""}:
        own = questions_for(asked, reader)
        other = {spec for spec in own if own[spec] != questions.get(spec)}
        touched = [row for row in shown if any(m["spec_id"] in other for m in row.get("_members") or [])]
        readers[reader] = {"lanes": project(touched, own), "question_places": _question_places(frame_lanes, rows, own)}
    if readers:
        frame["_readers"] = readers
    from work_activity import paused_candidates
    frame.waking = _waking_lanes(lanes)
    frame.paused = paused_candidates(rows)
    return frame


def _question_places(lanes, rows, questions):
    """Where each item with an open question is, Later included: the first of the shown lanes that names it."""
    rows = {row["lane_id"]: row for row in rows}
    places = {}
    for lane in lanes:
        row = rows[lane["lane_id"]]
        goals = {goal_id(identity): wire_title(record["facts"]["title"])
                 for identity, record in (row.get("_goals") or {}).items()}
        for member in row.get("_members") or []:
            spec = member["spec_id"]
            if spec not in questions or spec in places:
                continue
            goal = member.get("goal_id") if member.get("goal_id") in goals else None
            places[spec] = {"lane_id": lane["lane_id"], "goal_id": goal, "goal_title": goals.get(goal),
                            "title": member.get("title")}
    return places


def questions_for(asked, reader):
    """What one reader may know: the questions of each item that need an answer now, and the oldest of them.

    `reader` is the principal of a person who is signed in, OPERATORS for any of them, None for everyone else.
    An item whose questions all wait for Later stays with a count of 0. One only others are asked about is absent."""
    if asked is None:
        return None
    mine = {None, *((OPERATORS, reader) if reader else ())}
    out = {}
    for spec, entry in asked.items():
        seen = [question for question in entry if question["reader"] in mine]
        if seen:
            due = [question["question_id"] for question in seen if question["now"]]
            out[spec] = {"count": len(due), "first_question_id": due[-1] if due else None}  # newest first
    return out


def reader_view(frame, reader):
    """Whose copy of a frame this reader gets: the person's own, the one for operators, or None for the common one."""
    views = frame.get("_readers") or {}
    return reader if reader in views else OPERATORS if reader and OPERATORS in views else None


def frame_for_reader(frame, reader):
    """Settle a frame for one reader. Every sender of a frame goes through here."""
    shown = {key: value for key, value in frame.items() if key != "_readers"}
    if view := reader_view(frame, reader):
        own = frame["_readers"][view]
        lanes = {lane["lane_id"]: lane for lane in own["lanes"]}
        shown.update(question_places=own["question_places"],
                     lanes=[lanes.get(lane["lane_id"], lane) for lane in frame["lanes"]])
    return shown


def _waking_lanes(lanes):
    return {lane["lane_id"] for lane in lanes
            if lane.get("state") == "paused" and not lane.get("parked") and lane.get("activity") == "working"}


def presence_index(open_sessions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row.get("stream_id") or ""): row for row in open_sessions if isinstance(row, dict)}


class _SessionPresence(dict):
    """Use one actual observer rotation and timestamp for list, detail and goal pages."""


def session_presence(sessions):
    from store_work_lanes import _presence_snapshot
    try:
        rows = sessions.list_open()
        reader = getattr(getattr(sessions, "store", None), "lane_capture_age_reader", None)
        observed = _presence_snapshot(lambda: rows, reader)
        if not observed:
            return None
        by_stream, now, max_age = observed
        result = _SessionPresence(by_stream)
        result.window = now, max_age
        return result
    except (OSError, RuntimeError, TypeError, ValueError):
        log.exception("work lane session inventory unavailable")
        return None


def _inventory_presence(sessions):
    presence = session_presence(sessions)
    if presence is None:
        # The coalesced refresh retries before publishing a partial inventory.
        raise StoreReadBusy("work lane presence unavailable")
    return presence


def frame_signature(frame: dict[str, Any]) -> str:
    # Scan, observation and worked-pass clocks stay on the frame; alone they are not a change.
    body = {k: v for k, v in frame.items() if k != "generated_at"}
    for key in ("snapshot_at", "last_sweep_at"):
        (body.get("work_index") or {}).pop(key, None)
    for lane in [*(body.get("lanes") or []), *(lane for own in (body.get("_readers") or {}).values() for lane in own["lanes"])]:
        presence = (lane.get("lead") or {}).get("presence")
        if isinstance(presence, dict):
            presence.pop("last_activity", None)
        for member in lane.get("members") or []:
            (member.get("observation") or {}).pop("observed_at", None)
            (member.get("worked") or {}).pop("as_of", None)
            for seat in member.get("seats") or []:
                seat.pop("last_activity", None)
    return json.dumps(body, sort_keys=True, default=str)


class _ItemMemo(NamedTuple):
    store: Any
    worker: Any
    specs: Any
    epoch: int
    order: int
    started: float
    declarations: dict
    guard: tuple


class WorkLanesInventory:
    """Signature-deduped ``work_lanes.inventory`` emitter (sibling of ``InventoryEmitter``)."""

    def __init__(self, store: Any, sessions: Any,
                 broadcast: Callable[[dict[str, Any]], Awaitable[None]], *, specs: Any = None,
                 sweep_interval_s: float | None = None, settle_s: float | None = None,
                 refresh_min_s: float | None = None,
                 episode_sink: LaneEpisodeSink | None = None) -> None:
        self.store = store
        self.sessions = sessions
        self.broadcast = broadcast
        self.specs = specs
        self.episode_sink = episode_sink
        self._gap_breaks = set()
        self._paused = {}
        self._waking = set()
        self.sweep_interval_s = float(sweep_interval_s if sweep_interval_s is not None else
                                      os.environ.get("WORK_INDEX_SWEEP_S", "60"))
        self.settle_s = float(settle_s if settle_s is not None else os.environ.get("WORK_INDEX_SETTLE_S", "300"))
        if (not math.isfinite(self.sweep_interval_s) or not math.isfinite(self.settle_s)
                or self.sweep_interval_s <= 0 or self.settle_s < 0):
            raise ValueError("work_index_interval_invalid")
        # Minimum spacing between drain passes. Each pass rereads current state,
        # so waiting coalesces a burst into one pass that sees the latest state.
        self.refresh_min_s = float(refresh_min_s if refresh_min_s is not None else
                                   os.environ.get("WORK_LANES_REFRESH_MIN_S", "2"))
        if not math.isfinite(self.refresh_min_s) or self.refresh_min_s < 0:
            raise ValueError("work_lanes_refresh_interval_invalid")
        # Optional async reader of open operator questions keyed by spec (main wires notify).
        self.open_questions: Callable[[], Awaitable[dict[str, list[dict[str, Any]]]]] | None = None
        self.open_goal_questions: Callable[[], Awaitable[frozenset[str]]] | None = None
        self._last_pass = float("-inf")
        self._last_sweep = float("-inf")
        self._index_dirty = specs is not None
        self.update_clients = set()
        self._last_signature: str | None = None
        self._updates_signature = None
        self._lock = asyncio.Lock()
        self._force_emit = False
        self._dirty = False
        self._emit_dirty = False
        self._updates_dirty = False
        self._input_signature: str | None = None
        # Reconcile passes started and finished; waiters wait for a pass, not for emit work.
        self._reconciles_started = 0
        self._reconciles_done = 0
        self._reconcile_done = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._periodic: asyncio.Task[None] | None = None
        # Standalone emitters without a file index keep their existing refresh
        # behavior. A file-index emitter waits for main's core-ready start.
        self._running = specs is None
        self._epoch = 0
        self._index_lock = asyncio.Lock()
        self._retry_timer: asyncio.TimerHandle | None = None
        self._retry_ready: Callable[[], bool] | None = None
        self._item_memo = None
        self._watcher_start: asyncio.Task[None] | None = None
        path = getattr(store, "path", None)
        root = getattr(specs, "memory_root", None)
        from lane_publication import publisher_root
        if root is not None:
            store.lane_publisher_root = publisher_root(root)
        self.worked = WorkedCache(Path(path).parent if path and path != ":memory:" else None,
                                  Path(root) / "work" if root else None, changed=self.request_emit)

    async def observe_items(self, ids, *, view=None):
        """Return only the identities checked, or True after a complete refresh."""
        from store_work_index import observation_order
        ids = frozenset(ids)
        if not ids:
            return ids
        store, specs, epoch = self.store, self.specs, self._epoch
        worker = getattr(store, "_thread", None)

        def current():
            return (self.store is store and self.specs is specs and epoch == self._epoch
                    and getattr(store, "_thread", None) is worker)

        for _ in range(2):
            if not current():
                raise RuntimeError("work_index_changed")
            saved = self._item_memo
            if (saved is None or saved.store is not store or saved.worker is not worker
                    or saved.specs is not specs or saved.epoch != epoch or saved.order != store._full_read
                    or time.monotonic() - saved.started >= 600):
                break
            order = observation_order()
            scan = await asyncio.to_thread(specs.scan_work_items, ids, (saved.declarations, saved.guard), view)
            if scan is None:
                break
            outcome = await store.observe_work_items(scan, order=order, full_read=saved.order,
                                                     settle_s=self.settle_s, current=current)
            if outcome == "applied" and current():
                return ids
            if outcome != "retry":
                break
        if not current():
            raise RuntimeError("work_index_changed")
        await self.observe_for_close()
        if specs is None or not current():
            from sessions import VerbError
            raise VerbError("work_observation_changed", "Work index changed during refresh. Retry the command.")
        return True

    async def refresh_for_close(self):
        """Wait through the reconcile pass this call requests, not later emit work."""
        self._index_dirty = True
        await asyncio.shield(self._reconciled(self._request_reconcile()))
        if self.specs is not None and self._index_dirty:
            raise RuntimeError("work_index_refresh_pending")

    async def observe_for_close(self):
        """Apply the requested index observation without awaiting projection tails."""
        if self.specs is None:
            # Standalone inventories only refresh their projection.
            self.refresh()
            return
        self._index_dirty = True
        rejected = False
        try:
            # Marks arriving during an accepted scan need another pass. On
            # rejection keep the mark for the next trigger without spinning.
            while self._index_dirty:
                if not await self.reconcile_index():
                    from sessions import VerbError
                    rejected = True
                    raise VerbError("work_observation_changed",
                                    "Work changed during refresh. Retry the command.")
        finally:
            if not rejected:
                self.refresh()

    def refresh(self) -> None:
        """Coalesced, non-blocking: reconcile lanes from changed inputs, then emit if changed.

        Called on lane writes, reports, closes, boot, the watcher and the periodic
        pass; one task drains repeated calls so no caller waits on it.
        """
        self._dirty = True
        self._start_drain()

    def request_emit(self) -> None:
        """Coalesced re-emit with current overlays; runs no reconcile."""
        self._emit_dirty = True
        self._start_drain()

    def request_updates(self):
        # Wait registration may hold a seat lock. Use the existing unlocked drain.
        if self.update_clients:
            self._updates_dirty = True
            self._start_drain()

    def force_emit(self) -> None:
        """Send the next frame even if unchanged, for a reply that left out work_lanes."""
        self._force_emit = True
        self.request_emit()

    def sessions_changed(self) -> None:
        """Record edges before the delayed frame can mask a complete short turn."""
        from work_activity import session_edges
        rows = self.sessions.list_open()
        breaks, waking = session_edges(self.store, rows, self._paused)
        self._gap_breaks.update(breaks)
        if waking - self._waking or lane_input_signature(rows) != self._input_signature:
            self._waking.update(waking)
            self.refresh()
        else:
            self.request_emit()

    def _request_reconcile(self) -> int:
        """Request a reconcile now; returns the number of the pass that will consume it."""
        target = self._reconciles_started + 1
        self.refresh()
        return target

    async def _reconciled(self, target: int) -> None:
        """Wait until reconcile pass ``target`` has finished, never for later emit work."""
        while self._reconciles_done < target and self._task is not None and not self._task.done():
            self._reconcile_done.clear()
            # A drain that ends or is cancelled first must not strand the waiter.
            finished = asyncio.ensure_future(self._reconcile_done.wait())
            try:
                await asyncio.wait({finished, self._task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                finished.cancel()

    def _start_drain(self) -> None:
        if (self._running or self.specs is None) and (self._task is None or self._task.done()):
            context = copy_context(); context.run(actor_context.set, None)
            self._task = asyncio.create_task(self._drain(), context=context)

    async def _drain(self) -> None:
        while (self._running or self.specs is None) and (self._dirty or self._emit_dirty or self._updates_dirty):
            wait = self._last_pass + self.refresh_min_s - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            updates_only = self._updates_dirty and not (self._dirty or self._emit_dirty)
            self._updates_dirty = False
            reconcile, self._dirty, self._emit_dirty = self._dirty, False, False
            self._last_pass = time.monotonic()
            reconciled = False
            try:
                # A reconcile takes interruptions in its writer, after all waiting reads.
                if not reconcile and self._gap_breaks:
                    breaks, self._gap_breaks = self._gap_breaks, set()
                    try:
                        await self.store.reconcile_work_lane_episodes(
                            None, gap_breaks=breaks, interrupt_only=True)
                    except Exception:
                        self._gap_breaks.update(breaks)
                        raise
                if updates_only:
                    async with self._lock:
                        await self._push_updates()
                    continue
                if not reconcile:
                    await self.emit_if_changed()
                    continue
                # Recorded before the reads, so a change during this pass reconciles again.
                self._reconciles_started += 1
                self._input_signature = lane_input_signature(list(_inventory_presence(self.sessions).values()))
                try:
                    await self.reconcile_index()
                    # Complete, settle and reopen lanes from their goals before the
                    # episode alerts and the frame are built from the new state.
                    await self.store.reconcile_lane_lifecycle()
                    questions = await self.questions_by_spec()
                    await self.store.reconcile_work_lane_episodes(
                        self.episode_sink, question_specs=None if questions is None else frozenset(questions),
                        goal_questions=await self.goal_questions(), gap_breaks=self._gap_breaks,
                    )
                    reconciled = True
                except Exception:
                    # The next inventory observation retries rather than skipping as unchanged.
                    self._input_signature = None
                    raise
                if self.worked.needs_refresh():
                    # The census only needs the member spec IDs, not enriched lane
                    # rows; resolve them once per TTL window (WorkedCache.ttl_s,
                    # 1800 s default) without decoding observations.
                    self.worked.refresh(await self.store.work_lane_census_spec_ids())
                await self.emit_if_changed()
            except (StoreReadBusy, FeatureReadTimeout):
                self._emit_dirty = True
                if reconcile and not reconciled: self._dirty = True
                log.warning("work lanes refresh busy; retrying")
                self._last_pass = time.monotonic() + max(0.0, BUSY_RETRY_BACKOFF_S - self.refresh_min_s)
            except Exception:  # noqa: BLE001 - a lane refresh must not break session paths
                log.exception("work lanes refresh failed")
            finally:
                if reconcile:
                    self._reconciles_done = self._reconciles_started
                    self._reconcile_done.set()

    def _cancel_index_retry(self) -> None:
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        self._retry_ready = None

    def _retry_after_hold(self, current: Callable[[], bool]) -> None:
        # Close waiters own _index_dirty. A timer only requests a normal drain.
        def wake():
            self._retry_timer = None
            if self._running and current():
                self._retry_ready = current
                self.refresh()

        self._cancel_index_retry()
        self._retry_timer = asyncio.get_running_loop().call_later(min(15, self.sweep_interval_s / 2), wake)

    async def reconcile_index(self, *, force_sweep: bool = False, force_scan: bool = False) -> bool:
        """False means this pass was rejected. Another accepted pass can consume a queued mark."""
        if self.specs is None:
            return False
        async with self._index_lock:
            sweep = force_sweep or time.monotonic() - self._last_sweep >= self.sweep_interval_s
            retry = not (sweep or self._index_dirty or force_scan)
            if retry:
                ready, self._retry_ready = self._retry_ready, None
                if ready is None or not self._running or not ready():
                    return True
            store, specs, epoch = self.store, self.specs, self._epoch
            worker = getattr(store, "_thread", None)
            root = getattr(store, "lane_publisher_root", None)

            def current():
                return (store is self.store and specs is self.specs and epoch == self._epoch
                        and worker is getattr(store, "_thread", None)
                        and root == getattr(store, "lane_publisher_root", None))

            self._index_dirty = False
            started = time.monotonic()
            try:
                from lane_publication import scan_revision
                revision = await asyncio.to_thread(scan_revision, root) if root else None
                if retry and not revision:
                    return False
                from store_work_index import observation_order
                order = observation_order()
                guard = getattr(specs, "observation_guard", None)
                before = await asyncio.to_thread(guard) if guard else None
                scan = await asyncio.to_thread(specs.scan_work_observations)
                memo = None
                if before and scan.get("available") and before == await asyncio.to_thread(guard):
                    declarations = await asyncio.to_thread(specs.observation_declarations)
                    memo = _ItemMemo(store, worker, specs, epoch, order, started, declarations, before)
                scan = dict(scan, _read_order=order)
                if root and revision and revision == await asyncio.to_thread(scan_revision, root):
                    scan["publisher_revision"] = revision
                elif retry:
                    return False  # Never replace a stored observation with an unverified retry.
                log.info("work index phase=worktree_sweep duration_s=%.6f", time.monotonic() - started)
                if not current() or (retry and not self._running):
                    if not retry:
                        self._index_dirty = True
                    return False
                started = time.monotonic()
                result = await store.reconcile_work_observations(scan, settle_s=self.settle_s, sweep=sweep)
                if not result or result.get("stale_scan") or not current():
                    if not retry:
                        self._index_dirty = True
                    return False
                if result.get("skipped"):
                    self._index_dirty = True
                self._item_memo = memo
                if guard:
                    specs._observed_declarations = memo.declarations if memo else {}
                log.info("work index phase=work_observation_apply duration_s=%.6f", time.monotonic() - started)
            except BaseException:
                if not retry:
                    self._index_dirty = True
                raise
            if sweep:
                self._last_sweep = time.monotonic()
            if root and self._running:
                if scan.get("publisher_revision"):
                    self._cancel_index_retry()
                elif sweep and not force_scan:
                    self._retry_after_hold(current)
            return True

    def start(self, interval_s: float = 60.0) -> None:
        if self._periodic is not None:
            return
        loop = asyncio.get_running_loop()
        self._running = True
        if self.specs is not None:
            def changed(_ids):
                def mark():
                    if self._running:
                        self._index_dirty = True
                        self.refresh()
                loop.call_soon_threadsafe(mark)
            self.specs.changed_callback = changed
            specs = self.specs
            epoch = self._epoch
            def attach_watcher() -> None:
                try:
                    specs.start()
                finally:
                    # Cleanup stays in the attaching worker: cancelling its
                    # asyncio await cannot abandon a late native watcher.
                    if not self._running or epoch != self._epoch or specs is not self.specs:
                        specs.stop()
            self._watcher_start = asyncio.create_task(asyncio.to_thread(attach_watcher),
                                                      name="work-index-watcher-start")
        async def periodic() -> None:
            while True:
                # The due timestamp is recorded after the scan. Align the interval
                # with that reconcile pass so the next tick cannot skip it; emit-only
                # work on the shared task never holds the deadline back.
                await asyncio.shield(self._reconciled(self._request_reconcile()))
                await asyncio.sleep(min(interval_s, self.sweep_interval_s))
        if self._periodic is None:
            self._periodic = asyncio.create_task(periodic())
            self.refresh()

    async def stop(self) -> None:
        self._running = False
        self._cancel_index_retry()
        self._epoch += 1
        self._item_memo = None
        await self.worked.stop()
        tasks = [task for task in (self._periodic, self._task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.specs is not None:
            await asyncio.to_thread(self.specs.stop)
        # Attachment owns its final stop if it overlapped shutdown; do not
        # cancel its to_thread await and abandon a newly attached watcher.
        if self._watcher_start is not None:
            await asyncio.shield(self._watcher_start)
        self._periodic = self._task = self._watcher_start = None

    async def goal_questions(self) -> frozenset[str] | None:
        if self.open_goal_questions is None:
            return None
        try:
            return await self.open_goal_questions()
        except NotificationStoreNotStarted:  # The service is still starting. The next pass asks again.
            return None
        except Exception:  # An unavailable question store defers every goal reminder.
            log.exception("work lanes goal question attribution unavailable")
            return None

    async def questions_by_spec(self) -> dict[str, list[dict[str, Any]]] | None:
        """For everyone together. Nothing of it leaves the service before `questions_for` or `frame_for_reader`."""
        if self.open_questions is None:
            return None
        try:
            return await self.open_questions()
        except (StoreReadBusy, FeatureReadTimeout):  # Who may see them is not known yet. The caller asks again.
            raise StoreReadBusy("lane question readers unavailable") from None
        except NotificationStoreNotStarted:  # The service is still starting. The next pass asks again.
            return None
        except Exception:  # noqa: BLE001 - an unavailable question source yields unknown
            log.exception("work lanes question attribution unavailable")
            return None

    async def feed(self, msg):
        if msg["type"] == "work_lanes.updates":
            return await self.store.read_feature(lambda conn: work_lane_updates.page(conn, msg))
        result = await self.store._external_work_txn(lambda conn: work_lane_updates.mark(conn, msg))
        if result["marked"]:
            await self.updates_changed()
        return result

    async def updates_changed(self):
        # The write has committed. A failed inventory read must not lose its reply.
        try:
            async with self._lock:
                await self._push_updates()
        except Exception:
            log.exception("lane update push failed, retrying on the next pass")
            self.request_emit()

    async def _source_snapshot(self, *, include_done=False, read=False, with_updates=False):
        if with_updates:
            return await self.store.work_lane_snapshot(include_done=include_done, read=read, with_updates=True)
        snapshot = getattr(self.store, "work_lane_snapshot", None)
        if snapshot is not None:
            return await snapshot(include_done=include_done, read=read)
        # Compatibility for consumers implementing the older Store protocol.
        return await self.store.work_lane_rows(include_done=include_done), await self.store.work_index_status()

    async def current(self, *, read=False, with_updates=False) -> dict[str, Any]:
        rows, work_index, *extra = await self._source_snapshot(read=read, with_updates=with_updates)
        frame = build_frame(rows, _inventory_presence(self.sessions), work_index=work_index,
                            worked_by_spec=self.worked.values, asked=await self.questions_by_spec())
        if extra:
            frame.update(extra[0])
        return frame

    async def list(self, *, include_done: bool = False, limit: int = 200,
                   before_updated_at: str | None = None, before_lane_id: str | None = None,
                   members: bool = False, with_updates=False, reader: str | None = None) -> dict[str, Any]:
        """Page by the compound key (updated_at, lane_id) descending, so ties never drop lanes."""
        key = lambda lane: (str(lane.get("updated_at") or ""), lane["lane_id"])  # noqa: E731
        def select_rows(rows):
            ordered = sorted(rows, key=key, reverse=True)
            if before_updated_at:
                cursor = (before_updated_at, before_lane_id or "\uffff")
                ordered = [row for row in ordered if key(row) < cursor]
            return ordered[:limit]
        rows, work_index, *extra = await self._source_snapshot(include_done=include_done, read=True,
                                                              with_updates=with_updates)
        lanes = project_lanes(rows, session_presence(self.sessions),
                              worked_by_spec=self.worked.values,
                              questions_by_spec=questions_for(await self.questions_by_spec(), reader))
        page = select_rows(lanes)
        more = sorted(lanes, key=key, reverse=True)
        if before_updated_at:
            cursor = (before_updated_at, before_lane_id or "\uffff")
            more = [lane for lane in more if key(lane) < cursor]
        last = page[-1] if page and len(more) > limit else None
        return {"type": "work_lanes.list.ok", "include_done": include_done, "lanes": server_order(page),
                "next_before_updated_at": str(last.get("updated_at") or "") if last else None,
                "next_before_lane_id": last["lane_id"] if last else None,
                "work_index": work_index, **(extra[0] if extra else {})}

    async def _push_updates(self, force=False, frame=None):
        if not self.update_clients:
            return False
        if frame is None:
            frame = await self.current(read=True, with_updates=True)
        signature = frame_signature(json.loads(json.dumps(frame, default=str)))
        if signature == self._updates_signature and not force:
            return False
        await self.broadcast(frame)
        self._updates_signature = signature
        return True

    async def emit_if_changed(self) -> bool:
        async with self._lock:
            # Both projections share one database snapshot, presence map and question read.
            updates = None
            if self.update_clients:
                rows, index, extra = await self._source_snapshot(read=True, with_updates=True)
                inputs = dict(presence_by_stream=_inventory_presence(self.sessions), work_index=index,
                              worked_by_spec=self.worked.values, asked=await self.questions_by_spec())
                updates = {**build_frame(rows, **inputs), **extra}
                for row in rows:
                    row.pop("_updates", None)
                frame = build_frame(rows, **inputs)
            else:
                frame = await self.current(read=True)
            # A busy edge can wake a paused lane without a durable session edit.
            # Recheck only on entry, never on every heartbeat or a held lane loop.
            waking = frame.waking if isinstance(frame, _InventoryFrame) else _waking_lanes(frame["lanes"])
            self._paused = getattr(frame, "paused", {})
            if waking - self._waking:
                self.refresh()
            self._waking = waking
            signature = frame_signature(json.loads(json.dumps(frame, default=str)))
            force = self._force_emit
            if signature == self._last_signature and not force:
                return await self._push_updates(frame=updates)
            self._last_signature, self._force_emit = signature, False
            await self.broadcast(frame)
            await self._push_updates(force, updates)
            return True
