"""Stored, bounded goal and lane briefs."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from assistant_brief import CAP_BYTES, clip, epoch
from store_work_index import effective_membership_conn, effective_membership_ids_conn
from store_work_lanes import lane_executor_conn, lane_row_conn
from _shared.work_goals import goal_progress
from _shared.work_observations import unresolved_member
from thread_ledger import _goal_lanes, entry_line, progress, progress_text, timeline_rows
import thread_tags as tags

GROUPS = {
    "Messages": ("operator_message", "publication", "direct_message", "direct_reply"),
    "Lane updates": ("lane_update",),
    "Completions": ("spec_completion",),
    "Questions and answers": ("question", "answer"),
    "Rulings": ("ruling",),
}


@dataclass
class Section:
    header: str
    lines: list[tuple[float, str]] = field(default_factory=list)


@dataclass
class Target:
    lane: dict | None
    goal: dict | None
    goals: dict
    members: dict
    memberships: dict


def _target_facts(conn, target):
    kind, identity = target
    snapshot = effective_membership_ids_conn(conn)
    goals = snapshot["state"].get("goal_observations", {})
    if kind == "lane":
        lane = lane_row_conn(conn, identity, snapshot)
        if lane is None:
            raise ValueError("thread_lane_not_found")
        goal = None
        selected = {key: value for key, value in goals.items()
                    if (value.get("facts") or {}).get("lane_id") == identity}
        identities = lane["members"]
    else:
        goal = goals.get(identity)
        if goal is None:
            raise ValueError("thread_goal_not_found")
        lane_id = (goal.get("facts") or {}).get("lane_id")
        lane = lane_row_conn(conn, lane_id, snapshot) if lane_id else None
        selected = {identity: goal}
        identities = [row[0] for row in conn.execute(
            """SELECT spec_id FROM v2_work_item_observations
            WHERE json_type(record_json,'$.last_good._epic')='text'
            AND json_extract(record_json,'$.last_good._epic')=? ORDER BY spec_id""", (identity,))]
    details = effective_membership_conn(conn, spec_ids=identities, snapshot=snapshot)
    members = {key: details["members"].get(key) or unresolved_member(key) for key in identities}
    memberships = {key: (row.get("last_good") or {}).get("_epic") for key, row in details["records"].items()}
    return Target(lane, goal, selected, members, memberships)


def _member_counts(members):
    counts = Counter(member.get("_goal_status") or member.get("status") or "unknown" for member in members)
    return ", ".join(f"{status} {n}" for status, n in sorted(counts.items())) or "none"


def _legacy_lead(conn, lane):
    if lane and (lead := lane_executor_conn(conn, lane)):
        return lead["stream_id"]
    return None


def _lead(conn, lane):
    from thread_delivery_resolver import lane_owner

    binding, _ = lane_owner(conn, lane.get("lane_id") if lane else None, None)
    return binding[0] if binding else None


def _header(conn, target, facts):
    kind, identity = target
    if kind == "goal":
        goal = facts.goal
        title = (goal.get("facts") or {}).get("title") or identity
        members = list(facts.members.values())
        state = goal_progress(members, certain=goal.get("quality") == "fresh")["state"]
        lane = facts.lane["lane_id"] if facts.lane else "none"
        return Section(f"{clip(title)} ({identity}) {state} lane {lane} | members {_member_counts(members)}")
    lane = facts.lane
    lead = _lead(conn, lane) or "none"
    items = []
    for key, goal in sorted(facts.goals.items()):
        group = [member for spec, member in facts.members.items() if facts.memberships.get(spec) == key]
        title = (goal.get("facts") or {}).get("title") or key
        items.append((epoch(goal.get("observed_at")), f"  {clip(title)} ({key}) | members {_member_counts(group)}"))
    return Section(f"{clip(lane['title'] or identity)} ({identity}) {lane['work_state']} lead {lead}", items)


def _owed(conn, target, facts, stream):
    rows = conn.execute("""SELECT o.owed_id,o.spec_id,o.lane_id,o.label,o.due_at,o.created_at,w.owed_id IS NOT NULL AS classified
        FROM v2_assistant_owed o LEFT JOIN v2_assistant_owed_work w ON w.owed_id=o.owed_id
        WHERE o.stream_id=? AND o.state='open' AND o.owed_id NOT IN (SELECT owed_id FROM v2_promise_threads) ORDER BY o.created_at DESC,o.owed_id""", (stream,)).fetchall()
    # A promise can need several specs and a spec can serve several promises: any active link to a member counts once.
    # Classified promises match by active links only; their original target and any lane input are audit history.
    linked = set()
    for row in conn.execute("""SELECT DISTINCT l.owed_id FROM v2_assistant_owed_links l JOIN v2_assistant_owed o ON o.owed_id=l.owed_id
            WHERE o.stream_id=? AND o.state='open' AND l.state='active'""", (stream,)):
        found = conn.execute("SELECT spec_id FROM v2_assistant_owed_links WHERE owed_id=? AND state='active'", (row[0],))
        if any(spec in facts.members for spec, in found):
            linked.add(row[0])
    lines = [(epoch(row["created_at"]),
              f"  {row['owed_id']} {clip(row['label'])} due {row['due_at'] or 'none'}")
             for row in rows if row["owed_id"] in linked or not row["classified"] and (
                 row["spec_id"] in facts.members or target == ("lane", row["lane_id"]))]
    return Section(f"Owed ({len(lines)})", lines)


def _thread(conn, target):
    lanes = _goal_lanes(tags._state_conn(conn)) if target[0] == "lane" else None
    sections = []
    for label, kinds in GROUPS.items():
        rows = timeline_rows(conn, target, limit=5, kinds=kinds, goal_lanes=lanes)
        sections.append(Section(label, [(epoch(row["happened_at"]), "  " + entry_line(row)) for row in rows]))
    return sections


def _gaps(conn, target, facts, now):
    lines = []
    if target[0] == "lane" and not _lead(conn, facts.lane):
        lines.append("no live lead")
    if target[0] == "goal" and facts.lane is None:
        lines.append("no lane")
    if not facts.members:
        lines.append("no members")
    stale = sum(member.get("observation", {}).get("quality") != "fresh" for member in facts.members.values())
    if stale:
        lines.append(f"{stale} members have observations that are not fresh")
    if not facts.lane or conn.execute(
        """SELECT 1 FROM v2_work_lane_events WHERE lane_id=? AND julianday(created_at)>=julianday(?)
        AND update_kind IN ('major_decision','milestone') LIMIT 1""",
        (facts.lane["lane_id"], tags.timestamp(now - timedelta(days=30)))).fetchone() is None:
        lines.append("no major decision or milestone in 30 days")
    # The gap lines have no age and are always retained under the size cap.
    return Section("\n".join("Gap " + line for line in lines))


def _unavailable(label, exc):
    return Section(f"{label} unavailable ({getattr(exc, 'code', type(exc).__name__)})")


def _section(label, builder, *args):
    try:
        return builder(*args)
    except Exception as exc:
        return _unavailable(label, exc)


def _render(heading, sections):
    fixed = len(heading.encode())
    fixed += sum(1 + len(section.header.encode()) for section in sections if section.header)
    remaining = CAP_BYTES - fixed
    # Keep the newest lines across all sections, then render in section order.
    items = sorted(((at, section, i, line) for section, part in enumerate(sections)
                    for i, (at, line) in enumerate(part.lines)), reverse=True)
    chosen = set()
    for _, section, index, line in items:
        size = 1 + len(line.encode())
        if size > remaining:
            break
        chosen.add((section, index))
        remaining -= size
    text = [heading]
    for section, part in enumerate(sections):
        if part.header:
            text.append(part.header)
        text.extend(line for i, (_, line) in enumerate(part.lines) if (section, i) in chosen)
    return "\n".join(text).encode()[:CAP_BYTES].decode(errors="ignore")


def read_sections(conn, composite, target, now):
    stream = composite.config.stream_id if composite else None
    reached, paused = progress(conn)
    try:
        facts = _target_facts(conn, target)
    except Exception as exc:
        header, owed, gaps = (_unavailable(label, exc) for label in ("Header", "Owed", "Gaps"))
        facts = None
    else:
        header = _section("Header", _header, conn, target, facts)
        owed = _section("Owed", _owed, conn, target, facts, stream)
        gaps = _section("Gaps", _gaps, conn, target, facts, now)
    thread = _section("Thread", _thread, conn, target)
    return reached, paused, facts, header, owed, thread, gaps


def handler_brief(conn, composite, target, actor, generation):
    import thread_leads, thread_organization, thread_promises
    identity = thread_leads.lead_thread_of(conn, actor)
    if identity and thread_promises.handler(conn, actor, generation, identity):
        filing = thread_organization.filing(conn, identity)
        if target in (("lane", filing["home_lane"]), ("goal", filing["goal"])):
            rows = thread_promises.view(conn, composite.config.stream_id, identity, composite.owed.stamp())
            if rows:
                return {"promises": rows, "text": "\n".join(
                    f"{p['owed_id']} r{p['revision']} {clip(p['label'])} "
                    f"{'Overdue' if p['overdue'] else 'Due'} {p['due_at']}" for p in rows)}
    raise ValueError("thread_ledger_unauthorized")


async def brief(ledger, target, auth):
    sections = await ledger.read_brief_facts(target, auth, datetime.now(timezone.utc))
    if isinstance(sections, dict):
        return sections
    reached, paused, facts, header, owed, thread, gaps = sections
    try:
        notify = getattr(ledger.server, "notify", None)
        if facts is None or notify is None:
            raise RuntimeError("thread_question_store_unavailable")
        rows = await notify._db.call("list_agent_questions", open_only=True)
        lines = [(epoch(row.get("created_at")),
                  f"  {clip(row['question_id'])} {clip(row['spec_id'])}")
                 for row in rows if row.get("spec_id") in facts.members]
        questions = Section(f"Questions ({len(lines)})", lines)
    except Exception as exc:
        questions = _unavailable("Questions", exc)
    groups = thread if isinstance(thread, list) else [thread]
    text = _render(progress_text(reached, paused), [header, owed, questions, *groups, gaps])
    return {"reached": reached, "paused": paused, "text": text}
