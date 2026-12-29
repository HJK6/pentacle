"""`agent-orch work-lane`: read and maintain first-class work lanes.

Reads go to the daemon's `work_lanes.*` verbs.  Mutators are thin wrappers
over `assistant.operation --operation work_lane.*` with the same stable
request-id and expected-version discipline; the daemon refuses non-FD actors.
Contract: services/chat-stream-v2/docs/work-lanes.md.
"""
from __future__ import annotations

from .send_boundary import ServiceCredentialUnavailable

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

DEFAULT_COMPOSITE = os.environ.get("PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID", "").strip()


def _cli():
    from agent_orch import cli
    return cli


def _call(args: argparse.Namespace, payload: dict[str, Any]) -> dict[str, Any]:
    cli = _cli()
    return asyncio.run(cli.assistant_once(cli.load_config(), payload,
                                          timeout=float(getattr(args, "timeout", 30.0) or 30.0)))


# Only these refusals are also printed as their sentence, on stderr. Every other one is the JSON reply alone.
_SENTENCE_REFUSALS = ("work_lane_icon_required", "work_lane_icon_invalid", "work_project_icon_invalid",
                      "work_project_needs_two_lanes")


def _print_refusal(response: dict[str, Any]) -> None:
    code, error = response.get("error_code"), response.get("error")
    if code in _SENTENCE_REFUSALS and isinstance(error, str) and error != code:
        print(error, file=sys.stderr)


def _finish(response: dict[str, Any]) -> int:
    print(json.dumps(response, separators=(",", ":"), default=str))
    _print_refusal(response)
    return 0 if str(response.get("type") or "").endswith(".ok") else 1


def cmd_resolve_owed(args: argparse.Namespace) -> int:
    payload = {"type": "work.resolve_owed", "owed_id": args.owed_id, "under": args.under}
    try:
        return _finish(_call(args, payload))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - one readable CLI error line
        print(f"agent-orch work resolve-owed: {exc}", file=sys.stderr)
        return 1


def cmd_certify(args: argparse.Namespace) -> int:
    payload = {"type": "work.release.certify", "spec_id": args.spec_id, "report_id": args.report,
               "operation": args.operation,
               "expected": {"spec.md": args.expected_spec, "summary.md": args.expected_summary}}
    try:
        return _finish(_call(args, payload))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - one readable CLI error line
        print(f"agent-orch work certify: {exc}", file=sys.stderr)
        return 1


_LANE_WORDS = {"active": "In progress", "paused": "Paused", "blocked": "Blocked", "done": "Done"}

_ITEM_STAGE_WORDS = {
    "backlog": "Backlog",
    "ready_for_dev": "Ready for dev",
    "analysis": "Analysis",
    "in_progress": "Ready",
    "needs_qa": "Needs QA",
    "waiting": "Waiting",
    "blocked": "Blocked",
    "completed": "Done",
    "deprecated": "Deprecated",
}


_WAIT_WORDS = {"waiting": "Waiting until", "due": "Wait due for review since", "ended": "Wait ended early; was until",
               "question": "Wait held by an open question; until", "unverified": "Wait unverified; until"}


def _lane_word(state: str | None, parked: bool = False) -> str:
    if state == "paused" and parked:
        return "Parked"
    return _LANE_WORDS.get(state, state) if state else "-"


def _item_stage(member: dict[str, Any]) -> str:
    if member.get("status") == "waiting":
        state = (member.get("expected_wait") or {}).get("state")
        return "Waiting" if state == "waiting" else "Review due" if state in ("due", "ended") else "Unverified"
    if member.get("lead_seat"):
        return "In progress"
    status = member.get("status") or member.get("terminal")
    return _ITEM_STAGE_WORDS.get(status, status) if status else "-"


def _lane_line(lane: dict[str, Any]) -> str:
    state = lane.get("state")
    parked = lane.get("parked") if state == "paused" else None
    word = _lane_word(state, bool(parked))
    if parked:
        word = f"{word} since {parked.get('at')}: {parked.get('reason')}"
    elif state == "blocked" and lane.get("blocker"):
        word = f"{word}: {lane['blocker']}"
    if not parked and (lane.get("waiting") or {}).get("activity") == "waiting":
        word = f"{word} · Waiting until {lane['waiting']['next_check']}"
    lead = (lane.get("lead") or {}).get("stream_id") or "-"
    staffing = f"lead {lead}"
    if thread_id := lane.get("accountable_thread_id"):
        executor = (lane.get("executor") or {}).get("stream_id") or "Vacant"
        staffing = f"accountable thread {thread_id}  executor {executor}"
    chat = lane.get("visible_chat") or {}
    return (f"{lane.get('lane_id')}  v{lane.get('version')}  [{word}]  {lane.get('owner_kind')}  "
            f"{lane.get('title')}{"  project " + lane['project_id'] if lane.get('project_id') else ""}\n    {staffing}  chat {chat.get('stream_id')} ({chat.get('available')})")


def _print_members(members):
    for member in members:
        ac = (f"{member['ac_checked']}/{member['ac_total']}" if member.get("ac_total") is not None else "unknown")
        estimate = member.get("estimate")
        hours = f"{estimate['p25']}–{estimate['p75']}h (median {estimate['median']})" if estimate else "unknown"
        print(f"    {member['spec_id']}  {_item_stage(member)}  AC {ac}  estimate {hours}  "
              f"[{(member.get('observation') or {}).get('quality', 'unknown')}]")
        wait = member.get("expected_wait")
        if wait:
            word = _WAIT_WORDS.get(wait.get("state"), wait.get("state"))
            ended = f" ({wait['ended_reason']})" if wait.get("ended_reason") else ""
            by = f" (registered by {wait['by']})" if wait.get("by") else ""
            print(f"      {word} {wait.get('until') or 'unknown'}{by}{ended}: {wait.get('reason') or ''}")
            if member.get("next_line"):
                print(f"      Next check: {member['next_line']}")
        if member.get("shipped"):
            print(f"      Shipped: {member['shipped'].get('report_id') or json.dumps(member['shipped'], default=str)}")
        from _shared.checkpoint_policy import FIELDS
        for field in FIELDS:
            if member.get(field.wire_key):
                print(f"      {field.label}: {member[field.wire_key]}")
        for key in ("worked", "lead_seat", "checks", "criteria", "transitions", "checkpoint_state", "checkpoint_deficiencies",
                    "checkpoint_changed_at", "checkpoint_first_observed_at", "goal_text",
                    "progress_at", "summary_line", "estimate_first", "unblocks", "recent"):
            if key in member:
                print(f"      {key}: {json.dumps(member[key], ensure_ascii=False, default=str)}")


def cmd_unattended(args: argparse.Namespace) -> int:
    try:
        response = _call(args, {"type": "work.unattended"})
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work unattended: {exc}", file=sys.stderr)
        return 1
    if args.json or not str(response.get("type") or "").endswith(".ok"):
        return _finish(response)
    work = response["unattended_work"]
    print(f"{work['count']} {work['label']} [{work['quality']}]; omitted {work['omitted_count']}")
    if work.get("error"):
        print(f"    {work['error']}")
    for item in work["items"]:
        age = f"{item['age_s']}s" if item.get("age_s") is not None else "unknown"
        print(f"    {item['spec_id']}  {item['repo']}  age {age}")
    return 0


def add_work_parser(subparsers) -> None:
    parser = subparsers.add_parser("work", help="read work attendance or defer a blocked item")
    sub = parser.add_subparsers(dest="work_command", required=True)
    unattended = sub.add_parser("unattended", help="in_progress without an assigned implementation lead")
    unattended.add_argument("--json", action="store_true")
    unattended.add_argument("--timeout", type=float, default=30.0)
    unattended.set_defaults(func=cmd_unattended)
    resolve = sub.add_parser("resolve-owed", help="record which seat continues an ended assignment")
    resolve.add_argument("owed_id", help="the occurrence ID from work owed")
    resolve.add_argument("--under", required=True, help="stream ID of the continuing seat")
    resolve.add_argument("--timeout", type=float, default=30.0)
    resolve.set_defaults(func=cmd_resolve_owed)
    certify = sub.add_parser("certify", help="as the accountable lead, request one item's close from your release report")
    certify.add_argument("spec_id")
    certify.add_argument("--report", required=True, help="your done report whose release section covers the item")
    certify.add_argument("--operation", choices=("completed", "deprecated", "tracked", "handed_off"), default="completed")
    certify.add_argument("--expected-spec", required=True, help="current spec.md revision")
    certify.add_argument("--expected-summary", required=True, help="current summary.md revision")
    certify.add_argument("--timeout", type=float, default=30.0)
    certify.set_defaults(func=cmd_certify)
    owed = sub.add_parser("owed", help="unresolved dispositions from ended lead assignments")
    owed.add_argument("--json", action="store_true")
    owed.add_argument("--timeout", type=float, default=30.0)
    owed.set_defaults(func=cmd_owed)
    retire = sub.add_parser("retire-observation", help="desk only: compare one observation with a JSON receipt on stdin")
    retire.add_argument("--timeout", type=float, default=30.0)
    retire.set_defaults(func=cmd_retire_observation)
    defer = sub.add_parser("defer", help="defer a blocked item's idle reminder, register an expected wait, or clear either")
    defer.add_argument("spec_id")
    action = defer.add_mutually_exclusive_group(required=True)
    action.add_argument("--until", help="follow-up timestamp with a timezone, within the next 14 days "
                                        "(60 days with --expected-wait)")
    action.add_argument("--clear", action="store_true")
    defer.add_argument("--reason", help="why the item is waiting, including the outside party")
    defer.add_argument("--expected-wait", action="store_true",
                       help="a scheduled observation, shown as Waiting: needs the next check in the item's Next "
                            "action and returns the item for review when due or when evidence ends it early")
    defer.add_argument("--renew", action="store_true",
                       help="replace an expected wait after reviewing the current evidence; record the new reason "
                            "and date in Tracking. Refused until a due review has been delivered")
    defer.add_argument("--timeout", type=float, default=30.0)
    defer.set_defaults(func=cmd_defer)


def cmd_owed(args: argparse.Namespace) -> int:
    try:
        response = _call(args, {"type": "work.owed"})
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work owed: {exc}", file=sys.stderr)
        return 1
    if args.json or not str(response.get("type") or "").endswith(".ok"):
        return _finish(response)
    work = response["owed_dispositions"]
    print(f"{work['total']} dispositions owed [{work['quality']}]; digest {work['digest_delivery']}")
    for item in work["items"]:
        suffix = f"  owed ID {item['owed_id']}" if item.get("owed_id") else ""
        print(f"    {item['spec_id']}  {item['closing_stream_id']}  {item['quality']}  parent {item['parent_stream_id']}{suffix}")
    return 0


def cmd_retire_observation(args):
    fields = json.load(sys.stdin)
    if not isinstance(fields, dict) or set(fields) != {"spec_id", "expected", "revisions", "next_action"}:
        print("Supply the complete observation receipt.", file=sys.stderr)
        return 2
    return _finish(_call(args, {"type": "work.wait.retire", **fields}))


def cmd_defer(args: argparse.Namespace) -> int:
    payload = {"type": "work.defer", "spec_id": args.spec_id}
    if args.renew and not args.expected_wait:
        print("agent-orch work defer: --renew applies only to --expected-wait", file=sys.stderr)
        return 2
    if args.clear:
        if args.reason is not None or args.expected_wait:
            print("agent-orch work defer: --clear cannot be combined with --reason or --expected-wait", file=sys.stderr)
            return 2
        payload["clear"] = True
    else:
        if not args.reason or not args.reason.strip():
            print("agent-orch work defer: --until requires --reason", file=sys.stderr)
            return 2
        payload.update(until=args.until, reason=args.reason)
        if args.expected_wait:
            payload["expected_wait"] = True
        if args.renew:
            payload["renew"] = True
    try:
        response = _call(args, payload)
        if args.expected_wait and not str(response.get("type") or "").endswith(".ok"):
            # Registration failed: say so, the item keeps its raw Blocked state, and give the retry.
            retry = " ".join(["agent-orch work defer", args.spec_id, "--until", args.until, "--reason",
                              json.dumps(args.reason), "--expected-wait"] + (["--renew"] if args.renew else []))
            print(f"agent-orch work defer: expected wait not registered ({response.get('error_code')}): "
                  f"{response.get('error')}. The item is still Blocked. Fix the cause, then retry: {retry}",
                  file=sys.stderr)
        return _finish(response)
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - one readable CLI error line
        print(f"agent-orch work defer: {exc}", file=sys.stderr)
        return 1


def cmd_updates(args: argparse.Namespace) -> int:
    selectors = {key: getattr(args, key) for key in ("lane_id", "goal_id", "before", "limit")
                 if getattr(args, key) is not None}
    try:
        response = _call(args, {"type": "work_lanes.updates", **selectors})
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch work-lane updates: {exc}", file=sys.stderr)
        return 1
    if args.json or response.get("type") != "work_lanes.updates.ok":
        return _finish(response)
    for row in response["rows"]:
        print(f"{row['ts']}  {row['lane_title']}  {row['text']}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    try:
        response = _call(args, {"type": "work_lanes.list", "include_done": bool(args.include_done),
                                "limit": args.limit, **({"members": True} if args.members else {})})
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work-lane list: {exc}", file=sys.stderr)
        return 1
    if args.json or not str(response.get("type") or "").endswith(".ok"):
        return _finish(response)
    lanes = response.get("lanes") or []
    open_count = sum(1 for lane in lanes if lane.get("state") != "done")
    print(f"{open_count} open lane(s)")
    for lane in lanes:
        print(_lane_line(lane))
        if args.members:
            _print_members(lane.get("members", []))
    return 0


def _complete_members(args, request, response):
    """Accumulate one coherent live revision, with at most one automatic restart."""
    restarted = False
    while True:
        first = response
        if first.get("type") != "work_lanes.show.ok":
            return first
        if "members_total" not in first and "members_next" not in first:
            return first  # Preserve complete legacy response shapes verbatim.
        revision = first.get("detail_revision")
        members = list(first.get("members") or [])
        explicit_positions = dict(first.get("explicit_member_positions") or {})
        cursor = first.get("members_next")
        seen = {member["spec_id"] for member in members}
        if len(seen) != len(members):
            raise ValueError("lane detail duplicated a member; retry the complete read")
        cursors = set()
        while cursor is not None:
            if cursor in cursors:
                raise ValueError("lane detail cursor did not advance")
            cursors.add(cursor)
            page = _call(args, {**request, "members_after": cursor})
            if page.get("type") != "work_lanes.show.ok":
                return page
            if (page.get("detail_revision") != revision
                    or (page.get("lane") or {}).get("version") != (first.get("lane") or {}).get("version")):
                if restarted:
                    raise ValueError("lane detail changed twice; retry the complete read")
                restarted = True
                response = _call(args, request)
                break
            explicit_positions.update(page.get("explicit_member_positions") or {})
            for member in page.get("members") or []:
                if member["spec_id"] in seen:
                    raise ValueError("lane detail duplicated a member; retry the complete read")
                seen.add(member["spec_id"])
                members.append(member)
            cursor = page.get("members_next")
        else:
            total = first.get("members_total", len(members))
            if total != len(members):
                raise ValueError("lane detail incomplete; retry the complete read")
            result = {**first, "members": members, "members_next": None}
            if isinstance(first.get("projection"), dict):
                result["projection"] = {**first["projection"], "members": members, "members_next": None}
            if isinstance(first.get("lane"), dict):
                result["lane"] = {**first["lane"], "members": [member["spec_id"] for member in members]}
                if "explicit_member_positions" in first:
                    result["explicit_member_positions"] = explicit_positions
                    result["lane"]["explicit_members"] = sorted(explicit_positions, key=explicit_positions.__getitem__)
            return result


def cmd_show(args: argparse.Namespace) -> int:
    try:
        request = {"type": "work_lanes.show", "lane_id": args.lane_id,
                   **({"goal_id": args.goal_id} if getattr(args, "goal_id", None) else {}),
                   **({"members": True} if args.members else {})}
        response = _call(args, request)
        if args.members:
            response = _complete_members(args, request, response)
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work-lane show: {exc}", file=sys.stderr)
        return 1
    if args.json or not str(response.get("type") or "").endswith(".ok"):
        return _finish(response)
    lane = response.get("projection") or {}
    stored = response.get("lane") or {}
    print(_lane_line(lane) if lane else stored.get("lane_id"))
    stored_word = _lane_word(stored.get("work_state"), bool(stored.get("parked_at")))
    reason = stored.get("work_state_reason")
    if reason and reason not in {"lead_lost", "lead_lost_unreconciled", "recovering"}:
        stored_word = f"{stored_word} ({reason})"
    print(f"    stored {stored_word}  owner_kind={stored.get('owner_kind')}  version={stored.get('version')}")
    print(f"    icon: {lane.get('icon') or '-'}")
    for key in ("visibility_counts", "selected_goal", "goal_classes", "goal_counts", "waiting", "goal_view_classes",
                "goal_view_counts", "progress_at", "state_at", "goals", "default_goal", "recent"):
        if key in lane:
            print(f"    {key}: {json.dumps(lane[key], ensure_ascii=False, default=str)}")
    _print_members(response.get("members", lane.get("members", [])))
    for event in response.get("events") or []:
        update = f"  -> {event.get('update_kind')} {event.get('update_id')}" if event.get("update_kind") else ""
        prior = _lane_word(event.get("prior_state"))
        following = _lane_word(event.get("next_state"))
        print(f"    {event.get('created_at')}  {event.get('operation')}  "
              f"{prior}->{following}  {event.get('event_id')}{update}")
    return 0


def _operation(args: argparse.Namespace, operation: str, payload: dict[str, Any], *,
               lane: bool = True) -> int:
    message: dict[str, Any] = {
        "type": "assistant.operation", "request_id": args.request_id,
        "composite_stream_id": args.composite_stream_id, "dispatch_id": "none",
        "operation": "work_lane." + operation, "payload": payload,
    }
    if lane:
        message["lane_id"] = args.lane_id
        message["expected_lane_version"] = args.expected_version
    try:
        return _finish(_call(args, message))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work-lane: {exc}", file=sys.stderr)
        return 1


def cmd_slice_edit(args: argparse.Namespace) -> int:
    payload = {"action": args.slice_action}
    for key in ("slice_id", "name", "goal_id"):
        if hasattr(args, key):
            payload[key] = getattr(args, key)
    return _operation(args, "slice", payload)


def cmd_slices(args: argparse.Namespace) -> int:
    try:
        response = _call(args, {"type": "work_lanes.show", "lane_id": args.lane_id, "with_slices": True})
        if response.get("type") != "work_lanes.show.ok":
            return _finish(response)
        if "slices" not in response or "slice_links" not in response:
            raise ValueError("daemon does not support lane slices")
        projection = response["projection"]
        goals = projection["goals"]
        if len(goals) != projection["goals_total"]:
            raise ValueError("incomplete lane detail")
        direct = []
        slices = [dict(record, goals=[]) for record in response["slices"]]
        by_id = {record["slice_id"]: record["goals"] for record in slices}
        for goal in goals:
            sid = response["slice_links"].get(goal["goal_id"])
            (direct if sid is None else by_id[sid]).append(goal)
        version = response["lane"]["version"]
        if args.json:
            return _finish({"type": "work_lanes.slices.ok", "lane_id": args.lane_id, "version": version,
                            "direct": direct, "slices": slices})
        print(f"{args.lane_id}  v{version}")
        def show(label, group):
            print(f"  {label} ({len(group)})")
            for goal in group:
                print(f"    {goal['goal_id']}  {goal['title']}")
        show("Direct", direct)
        for record in slices:
            show(f"{record['name']}  {record['slice_id']}", record["goals"])
        return 0
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work-lane slices: {exc}", file=sys.stderr)
        return 1


def cmd_set_state(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"to": args.to}
    if getattr(args, "parked", False):
        if args.to != "paused":
            print("agent-orch work-lane set-state: --parked requires --to paused", file=sys.stderr)
            return 2
        payload["parked"] = True
    for key in ("blocker", "outcome", "resolution", "reason", "next_action", "accountable_thread_id"):
        if getattr(args, key, None):
            payload[key] = getattr(args, key)
    return _operation(args, "set_state", payload)


def cmd_bind_thread(args: argparse.Namespace) -> int:
    return _operation(args, "bind_thread", {"accountable_thread_id": args.accountable_thread_id})


def _pointer(stream_id: str | None, generation: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"stream_id": stream_id}
    if generation:
        out["generation"] = generation
    return out


def cmd_set_lead(args: argparse.Namespace) -> int:
    if args.clear and args.lead_stream_id:
        print("agent-orch work-lane set-lead: use --clear or --lead-stream-id, not both", file=sys.stderr)
        return 2
    if not args.clear and not (args.lead_stream_id and args.lead_generation):
        print("agent-orch work-lane set-lead: --lead-stream-id and --lead-generation are required", file=sys.stderr)
        return 2
    payload: dict[str, Any] = {"lead": None if args.clear else
                               {"stream_id": args.lead_stream_id, "generation": args.lead_generation}}
    if args.chat_stream_id:
        payload["visible_chat"] = _pointer(args.chat_stream_id, args.chat_generation)
    return _operation(args, "set_lead", payload)


def cmd_set_chat(args: argparse.Namespace) -> int:
    return _operation(args, "set_chat", {"visible_chat": _pointer(args.chat_stream_id, args.chat_generation)})


def cmd_set_text(args: argparse.Namespace) -> int:
    payload = {k: getattr(args, k) for k in ("title", "summary", "icon") if getattr(args, k, None) is not None}
    if not payload:
        print("agent-orch work-lane set-text: give --title, --summary or --icon", file=sys.stderr)
        return 2
    return _operation(args, "set_text", payload)


def cmd_icons(args: argparse.Namespace) -> int:
    """List the lane symbols from the shared table; no daemon."""
    from _shared.lane_icons import TABLE, match_icons
    rows = {row["key"]: row for row in TABLE["icons"]}
    if args.match is not None:
        rows = {key: rows[key] for key in match_icons(args.match)}
    if args.json:
        print(json.dumps({"icons": [{key: row[key] for key in ("key", "label", "group", "keywords")}
                                    for row in rows.values()]}, separators=(",", ":")))
        return 0
    for group in TABLE["groups"]:
        members = [row for row in rows.values() if row["group"] == group]
        if members:
            print(group)
            for row in members:
                print(f"  {row['key']:<12}{row['label']}: {', '.join(row['keywords'])}")
    if not rows:
        print("No symbol matches. See all with: agent-orch work-lane icons")
    return 0


def cmd_set_members(args: argparse.Namespace) -> int:
    members = args.member or []
    payload = {"members": members, "no_spec_reason": args.no_spec_reason}
    if args.reason:
        payload["reason"] = args.reason
    return _operation(args, "set_members", payload)


def cmd_add_member(args: argparse.Namespace) -> int:
    try:
        for attempt in range(2):
            shown = _call(args, {"type": "work_lanes.show", "lane_id": args.lane_id})
            if shown.get("type") != "work_lanes.show.ok":
                return _finish(shown)
            version = shown["lane"]["version"]
            request_id = args.request_id or "add-member:" + hashlib.sha256(
                json.dumps([args.lane_id, args.spec_id, version], separators=(",", ":")).encode()).hexdigest()
            response = _call(args, {
                "type": "assistant.operation", "request_id": request_id,
                "composite_stream_id": args.composite_stream_id, "dispatch_id": "none",
                "operation": "work_lane.set_members", "lane_id": args.lane_id,
                "expected_lane_version": version, "payload": {"append_member": args.spec_id},
            })
            if attempt == 0 and response.get("error_code") == "assistant_lane_version_conflict":
                continue
            return _finish(response)
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work-lane add-member: {exc}", file=sys.stderr)
        return 1


def cmd_update(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"kind": args.kind, "source_id": args.source_id, "summary": args.summary}
    if args.goal_id is not None:
        payload["goal_id"] = args.goal_id
    if args.grouped_source_ids:
        payload["grouped_source_ids"] = [s for s in args.grouped_source_ids.split(",") if s]
    return _operation(args, "update", payload)


def cmd_adopt(args: argparse.Namespace) -> int:
    if bool(args.preview) == bool(args.apply):
        print("agent-orch work-lane adopt: give exactly one of --preview or --apply <json-file>", file=sys.stderr)
        return 2
    if args.epic and not args.preview:
        print("agent-orch work-lane adopt: --epic requires --preview", file=sys.stderr)
        return 2
    if args.preview:
        try:
            return _finish(_call(args, {"type": "work_lanes.adopt_preview",
                                        "composite_stream_id": args.composite_stream_id,
                                        **({"epic": args.epic} if args.epic else {})}))
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"agent-orch work-lane adopt: {exc}", file=sys.stderr)
            return 1
    try:
        entries = json.loads(Path(args.apply).read_text())
    except (OSError, ValueError) as exc:
        print(f"agent-orch work-lane adopt: cannot read {args.apply}: {exc}", file=sys.stderr)
        return 2
    if isinstance(entries, dict):
        entries = entries.get("candidates")
    if not isinstance(entries, list):
        print("agent-orch work-lane adopt: --apply file must be a list (or {candidates:[...]})", file=sys.stderr)
        return 2
    # `new_lane_id` is display-only in a preview candidate and is dropped here.
    allowed = {"adoption_key", "title", "summary", "owner_kind", "work_state", "blocker", "lead",
               "visible_chat", "lane_id", "emit_started", "members", "no_spec_reason", "goals",
               "accountable_thread_id", "icon"}
    failures = 0
    for entry in entries:
        if not isinstance(entry, dict):
            failures += 1
            continue
        payload = {k: v for k, v in entry.items() if k in allowed and v is not None}
        message = {"type": "assistant.operation", "request_id": "adopt:" + str(entry.get("adoption_key") or ""),
                   "composite_stream_id": args.composite_stream_id, "dispatch_id": "none",
                   "operation": "work_lane.adopt", "payload": payload}
        if "accountable_thread_id" in payload and "lane_id" in payload and "expected_lane_version" in entry:
            message["expected_lane_version"] = entry["expected_lane_version"]
        try:
            response = _call(args, message)
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            response = {"type": "error", "error": str(exc)}
        print(json.dumps({"adoption_key": entry.get("adoption_key"), "response": response},
                         separators=(",", ":"), default=str))
        _print_refusal(response)
        if not str(response.get("type") or "").endswith(".ok"):
            failures += 1
    return 0 if failures == 0 else 1


def cmd_lane_id(args: argparse.Namespace) -> int:
    try:
        response = _call(args, {"type": "work_lanes.lane_id",
                                "composite_stream_id": args.composite_stream_id,
                                "adoption_key": args.adoption_key})
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"agent-orch work-lane lane-id: {exc}", file=sys.stderr)
        return 1
    if args.json:
        return _finish(response)
    if str(response.get("type") or "").endswith(".ok"):
        print(response.get("lane_id"))
        return 0
    print(json.dumps(response, separators=(",", ":"), default=str), file=sys.stderr)
    return 1


def cmd_estimate_preview(args: argparse.Namespace) -> int:
    """Read only an explicit synthetic/captured root and a complete stdin manifest."""
    from _shared.specs_parser import WORK_SPEC_ID_RE
    from _shared.specs_service import SpecsSubsystem
    # Reuse the daemon's pure aggregate without importing Store/server or config.
    service = Path(__file__).resolve().parents[2] / "chat-stream-v2"
    if str(service) not in sys.path:
        sys.path.insert(0, str(service))
    from work_lane_progress import estimate_projection

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("duplicate JSON key")
            value[key] = item
        return value

    def invalid_constant(value):
        raise ValueError("nonfinite JSON number")

    try:
        if not args.memory_root:
            raise ValueError("memory root must be explicit and nonempty")
        value = json.load(sys.stdin, object_pairs_hook=pairs, parse_constant=invalid_constant)
        if (not isinstance(value, dict) or set(value) != {"schema", "lanes"}
                or value["schema"] != "work_lane_estimate_manifest_v1" or not isinstance(value["lanes"], list)):
            raise ValueError("invalid manifest schema")
        seen = set()
        for lane in value["lanes"]:
            if not isinstance(lane, dict) or set(lane) != {"composite_stream_id", "lane_id", "state", "members_total", "members"}:
                raise ValueError("invalid lane fields")
            if any(not isinstance(lane[k], str) or not lane[k].strip() for k in ("composite_stream_id", "lane_id")):
                raise ValueError("invalid lane identity")
            if lane["state"] not in ("active", "paused", "blocked", "done"):
                raise ValueError("invalid lane state")
            count, members = lane["members_total"], lane["members"]
            if (type(count) is not int or count < 0 or not isinstance(members, list)
                    or count != len(members) or any(not isinstance(m, str) or not WORK_SPEC_ID_RE.fullmatch(m) for m in members)
                    or len(set(members)) != count):
                raise ValueError("invalid lane membership/count")
            key = lane["composite_stream_id"], lane["lane_id"]
            if key in seen:
                raise ValueError("duplicate lane identity")
            seen.add(key)
    except (ValueError, TypeError, OSError) as exc:
        print(f"agent-orch work-lane estimate-preview: {exc}", file=sys.stderr)
        return 2
    scanner = SpecsSubsystem(memory_root=args.memory_root, session_summaries=lambda: [],
                             changed_callback=lambda ids: None, debounce_s=0)
    # Captured snapshots have no wall-clock quiet window. A fixed upper bound
    # ignores age while preserving before/after signatures and conflict checks.
    result = estimate_projection(value["lanes"], scanner.scan_work_observations(now=sys.float_info.max))
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 1 if result["errors"] else 0


def add_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("work-lane", help="read and maintain first-class work lanes")
    sub = parser.add_subparsers(dest="work_lane_command", required=True)

    p = sub.add_parser("estimate-preview", help="offline remaining-work projection; no daemon or writes")
    p.add_argument("--memory-root", required=True)
    p.add_argument("--lanes-json", required=True, choices=("-",), help="complete manifest on stdin")
    p.set_defaults(func=cmd_estimate_preview)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--composite-stream-id", default=DEFAULT_COMPOSITE or None, required=not DEFAULT_COMPOSITE,
                       help="assistant composite stream id (default: PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID)")
        p.add_argument("--timeout", type=float, default=30.0)

    def mutator(name: str, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("lane_id")
        p.add_argument("--expected-version", type=int, required=True)
        p.add_argument("--request-id", required=True, help="stable id; retry with the same id")
        common(p)
        return p

    p = sub.add_parser("updates", help="read recent lane updates without marking them seen")
    p.add_argument("lane_id", nargs="?")
    p.add_argument("--goal-id")
    p.add_argument("--limit", type=int)
    p.add_argument("--before", type=int)
    p.add_argument("--json", action="store_true")
    p.add_argument("--timeout", type=float, default=30.0)
    p.set_defaults(func=cmd_updates)

    p = sub.add_parser("list", help="open lanes in server order")
    p.add_argument("--include-done", action="store_true")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--json", action="store_true")
    p.add_argument("--members", action="store_true", help="include member work facts")
    common(p)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="one lane with its events and updates")
    p.add_argument("lane_id")
    p.add_argument("--json", action="store_true")
    p.add_argument("--members", action="store_true", help="include member work facts")
    p.add_argument("--goal-id", help="filter members to one projected goal")
    common(p)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("adopt", help="preview adoption candidates or apply an FD-edited list")
    p.add_argument("--preview", action="store_true")
    p.add_argument("--apply", metavar="JSON_FILE")
    p.add_argument("--epic", help="expand this epic once in the preview")
    common(p)
    p.set_defaults(func=cmd_adopt)

    p = sub.add_parser("lane-id", help="print the lane id a new adopt of an adoption key would assign")
    p.add_argument("--adoption-key", required=True)
    p.add_argument("--json", action="store_true")
    common(p)
    p.set_defaults(func=cmd_lane_id)

    p = sub.add_parser("slices", help="list direct goals and named slices, including empty groups")
    p.add_argument("lane_id")
    p.add_argument("--json", action="store_true")
    common(p)
    p.set_defaults(func=cmd_slices)

    for action in ("create", "rename", "remove"):
        p = mutator("slice-" + action, f"FD: {action} a lane slice")
        if action != "create":
            p.add_argument("slice_id")
        if action != "remove":
            p.add_argument("name")
        p.set_defaults(func=cmd_slice_edit, slice_action=action)

    p = mutator("set-slice", "FD: place one goal in a slice or directly on the lane")
    p.add_argument("goal_id")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--slice-id")
    target.add_argument("--clear", action="store_true")
    p.set_defaults(func=cmd_slice_edit, slice_action="set")

    p = mutator("set-state", "FD: set active|paused|blocked|done")
    p.add_argument("--to", required=True, choices=("active", "paused", "blocked", "done"))
    p.add_argument("--blocker")
    p.add_argument("--outcome")
    p.add_argument("--resolution")
    p.add_argument("--reason", required=True, help="reason for the state change")
    p.add_argument("--next-action", help="required resume condition when pausing or blocking a lane")
    _cli().accept_retired_option(p, "--confirmation-question-id", takes_value=True)
    p.add_argument("--parked", action="store_true", help="park a drained lane or reopen Closed into Parked with a reason, without starting work")
    p.add_argument("--accountable-thread-id", help="explicit owner when reopening an unmapped lane")
    p.set_defaults(func=cmd_set_state)

    p = mutator("bind-thread", "FD: bind an existing open lane to its accountable thread")
    p.add_argument("accountable_thread_id")
    p.set_defaults(func=cmd_bind_thread)

    p = mutator("set-lead", "FD: link the lead (hidden lead/nexus allowed; never resumes)")
    p.add_argument("--lead-stream-id")
    p.add_argument("--lead-generation")
    p.add_argument("--clear", action="store_true")
    p.add_argument("--chat-stream-id")
    p.add_argument("--chat-generation")
    p.set_defaults(func=cmd_set_lead)

    p = mutator("set-chat", "FD: set the visible-chat destination")
    p.add_argument("--chat-stream-id", required=True)
    p.add_argument("--chat-generation")
    p.set_defaults(func=cmd_set_chat)

    p = mutator("set-text", "FD: lane title/summary/icon")
    p.add_argument("--title")
    p.add_argument("--summary")
    p.add_argument("--icon", help="symbol key; list them with `agent-orch work-lane icons`")
    p.set_defaults(func=cmd_set_text)

    p = sub.add_parser("icons", help="list the lane symbols by group; reads the shared table, no daemon")
    p.add_argument("--match", metavar="WORDS", help="only the symbols these words match (grouped; --json lists them best first)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_icons)

    p = sub.add_parser("add-member", help="FD: append one resolved spec, retrying one version conflict")
    p.add_argument("lane_id")
    p.add_argument("spec_id")
    p.add_argument("--request-id", help="stable id (default: hash of lane, spec and current version)")
    common(p)
    p.set_defaults(func=cmd_add_member)

    p = mutator("set-members", "FD: replace ordered lane membership")
    p.add_argument("--member", action="append", help="canonical spec id; repeat in membership order")
    p.add_argument("--no-spec-reason", help="required when the member list is empty")
    p.add_argument("--reason", help="required to remove a spec a live seat is assigned to")
    p.set_defaults(func=cmd_set_members)

    p = mutator("update", "FD: explicit major_decision or milestone update")
    p.add_argument("--kind", required=True, choices=("major_decision", "milestone"))
    p.add_argument("--source-id", required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--goal-id", help="projected goal of this lane")
    p.add_argument("--grouped-source-ids", help="comma-separated folded milestone ids")
    p.set_defaults(func=cmd_update)
