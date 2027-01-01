"""First-class work lanes: product state on the existing composite lane rows.

A lane is first-class when ``v2_assistant_composite_lanes.work_state`` is set.
Routing ``phase`` is never read or written here; product operations and
routing operations share the lane ``version`` CAS counter.  Slice edits have separate receipts. Other
product operations write one ``v2_work_lane_events`` row, and when it has an update
kind, one ``lane_update`` publication into the composite timeline, in the same
``BEGIN IMMEDIATE`` transaction as the lane change.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
import store_call_diag
from typing import Any, Callable

log = logging.getLogger(__name__)

from store_specs import EXPLICIT_GRANTS
from work_lane_members import validate_members, validate_title
import work_lane_slices
import work_lane_updates
# LaneIconRefused is here for server.py: chat core may not import _shared.lane_icons (FEATURE-RULES.md).
from _shared.lane_icons import LANE_ICON_KEYS, LaneIconRefused, backfill_icon, match_icons, require_icon
from _shared.work_goals import EPIC_ID, derive_lane_id, goal_id, goal_progress, lane_work_status
from work_lane_progress import lane_state, seat_live, seat_working
from store_work_index import (ensure_work_index_schema, save_index_conn, member_ids, members_conn, _state_conn, _SPEC_ID_CHUNK,
                              effective_membership_conn, effective_membership_ids_conn,
                              effective_member_ids, enrich_goals_conn)
from store_work_lane_episodes import (ensure_work_lane_episodes_schema, lead_reported_done_conn,
                                       resolved_route_dispatch_map)
from work_lane_migration import upgrade_events
from assistant_policy import AssistantPolicy
from store_routing import _assistant_actor_conn, _record_publication_conn

WORK_LANE_COLUMNS = (
    ("work_state", "TEXT"),
    ("parked_at", "TEXT"),
    ("parked_reason", "TEXT"),
    ("work_state_reason", "TEXT"),
    ("blocker", "TEXT"),
    ("owner_kind", "TEXT"),
    ("title", "TEXT"),
    ("icon", "TEXT"),
    ("visible_chat_stream_id", "TEXT"),
    ("visible_chat_generation", "TEXT"),
    ("adoption_key", "TEXT"),
    ("first_admitted_at", "TEXT"),
    ("done_at", "TEXT"),
    ("last_update_id", "TEXT"),
    ("members_json", "TEXT"),
    ("no_spec_reason", "TEXT"),
    ("lead_reported_done", "INTEGER CHECK(lead_reported_done IN (0,1))"),
    ("accountable_thread_id", "TEXT"),
)
WORK_LANE_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS v2_work_lane_events (
    event_id TEXT PRIMARY KEY,
    lane_id TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK(operation IN
        ('adopt','set_state','set_lead','set_chat','set_text','set_owner','update','lead_lost','lead_handoff','set_members','item_change')),
    source_id TEXT NOT NULL,
    actor_stream_id TEXT,
    actor_generation TEXT,
    prior_state TEXT,
    next_state TEXT,
    expected_lane_version INTEGER,
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    update_kind TEXT CHECK(update_kind IS NULL OR update_kind IN
        ('major_decision','lane_started','lane_completed','lane_blocked','lane_unblocked','milestone')),
    update_id TEXT,
    publication_event_id INTEGER,
    consumed_question_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(lane_id, source_id)
)
"""
WORK_LANE_INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_work_lane_events_consumed_question "
    "ON v2_work_lane_events(consumed_question_id) WHERE consumed_question_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_v2_work_lane_events_lane ON v2_work_lane_events(lane_id, created_at)",
    # The bounded progress trail read walks this index newest first.
    "CREATE INDEX IF NOT EXISTS idx_v2_work_lane_events_trail "
    "ON v2_work_lane_events(lane_id, operation, created_at, event_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_assistant_composite_lanes_adoption_key "
    "ON v2_assistant_composite_lanes(adoption_key) WHERE adoption_key IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_work_lane_accountable_thread "
    "ON v2_assistant_composite_lanes(accountable_thread_id) WHERE accountable_thread_id IS NOT NULL "
    "AND work_state IN ('active','paused','blocked')",
)

WORK_STATES = ("active", "paused", "blocked", "done")
OPEN_WORK_STATES = ("active", "paused", "blocked")
OWNER_KINDS = ("operator", "fd")
ACTIVITY_OPERATIONS = ("adopt", "set_state", "set_lead", "set_chat", "set_text", "update", "set_members")
PRODUCT_OPERATIONS = (*ACTIVITY_OPERATIONS, "slice", "bind_thread")
UPDATE_KINDS = ("major_decision", "lane_started", "lane_completed", "lane_blocked", "lane_unblocked", "milestone")
TITLE_MAX = 120
SUMMARY_MAX = 512
UPDATE_TEXT_MAX = 280
LANE_FRAME_CAP = 64
LIST_LIMIT_MAX = 200
DAEMON_ACTOR = "daemon:reconciler"


class WorkLaneGoalUnresolved(ValueError):
    """The first named epic the daemon has not observed as a goal of this lane."""
    code = "work_lane_goal_unresolved"

    def __init__(self, epic_id: str):
        self.epic_id = epic_id
        super().__init__(f"{self.code}: {epic_id}")


MAX_GOALS = 16


def _validate_goal_ids(payload: dict[str, Any]) -> list[str]:
    """1 to 16 distinct epic ids. Missing or empty is required; any other bad shape invalid."""
    goals = payload.get("goals")
    if goals is None or (isinstance(goals, list) and not goals):
        raise ValueError("work_lane_goal_required")
    # Validate element shape/id before set() uniqueness: an unhashable dict/list
    # element would otherwise raise TypeError here instead of the specified refusal.
    if (not isinstance(goals, list) or len(goals) > MAX_GOALS
            or any(not isinstance(epic, str) or not EPIC_ID.fullmatch(epic) for epic in goals)
            or len(set(goals)) != len(goals)):
        raise ValueError("work_lane_payload_invalid")
    return goals


def _require_pending_goals_conn(conn, goals: list[str], target_lane_id: str) -> None:
    """Every named epic must sit in the work index as a valid, unique charter naming this lane.

    A charter the scan read as valid and unique but whose lane is not yet known
    is kept under the ``pending`` key (``advance_goals``). Index unavailability,
    an invalid or duplicated charter and a charter naming another lane all leave
    no matching pending facts, so adopt refuses them with the first offender.
    """
    state = _state_conn(conn)
    observations = state.get("goal_observations", {})
    for epic in goals:
        # The index being unavailable makes every pending record uncertain, so a
        # lingering pending entry never admits a lane while the scan is down.
        pending = (observations.get(epic) or {}).get("pending") if state.get("available") else None
        if not pending or (pending.get("facts") or {}).get("lane_id") != target_lane_id:
            raise WorkLaneGoalUnresolved(epic)


def _accept_goals_conn(conn, goals: list[str], lane_id: str, stamp: str) -> None:
    """Mark the named charters accepted for ``lane_id`` in the same adopt transaction.

    This changes the stored work-index state, so any index pass prepared before
    the adoption is recomputed against it by ``reconcile_work_observations``'s
    changed-base check and cannot overwrite the acceptance.
    """
    state = _state_conn(conn)
    observations = dict(state.get("goal_observations", {}))
    for epic in goals:
        record = dict(observations.get(epic) or {})
        pending = record.pop("pending", None) or {}
        record.update(facts=pending.get("facts"), source_hash=pending.get("source_hash"),
                      path=pending.get("path"), quality="fresh", error=None)
        observations[epic] = record
    state["goal_observations"] = observations
    save_index_conn(conn, state, goals_changed=True)


class WorkLaneCloseBlocked(ValueError):
    """Current effective work that prevents a manual terminal transition."""

    def __init__(self, lane, work_status):
        self.code = "work_lane_close_" + work_status
        available = lane["_work_index_available"]
        members = lane["_members"]
        goals = lane["_goals"]
        by_goal = {goal_id(epic): epic for epic in goals}
        affected_members = []
        for member in members:
            observation = member["observation"]
            quality = observation["quality"]
            status = member.get("_goal_status", member.get("status"))
            if quality == "fresh" and status in ("completed", "deprecated"):
                continue
            epic = by_goal.get(member.get("goal_id"))
            affected_members.append({"spec_id": member["spec_id"], "source": "goal" if epic else "explicit",
                                     "epic_id": epic, "status": status, "quality": quality,
                                     "error": observation.get("error")})
        affected_goals = []
        for wire, epic in by_goal.items():
            record = goals[epic]
            group = [member for member in members if member.get("goal_id") == wire]
            if record["quality"] != "fresh" or goal_progress(group)["state"] != "done":
                affected_goals.append({"epic_id": epic, "quality": record["quality"], "error": record.get("error")})
        self.details = {"lane_id": lane["lane_id"], "lane_version": lane["version"], "index_available": available,
                        "members": affected_members, "member_count": len(affected_members),
                        "goals": affected_goals, "goal_count": len(affected_goals)}
        self.details["retryable"] = True
        super().__init__("Verify unresolved members and goals, then retry after a fresh sweep.")


def require_drained(conn, lane, reader, age_reader):
    if lane_work_status(lane["_goals"], lane["_members"], lane["_work_index_available"]) == "uncertain":
        raise WorkLaneCloseBlocked(lane, "uncertain")
    _, specs, packets, unavailable = _LaneActivitySnapshot(conn, reader, age_reader).work(lane, drain=True)
    if unavailable:
        raise WorkLanePauseRefused(retryable=True, source=unavailable)
    if specs or packets:
        raise WorkLanePauseRefused(retryable=False, specs=specs, packets=packets)


def close_routing_lane_conn(conn, lane, store):
    if lane.get("work_state") is None or lane["work_state"] == "done":
        return
    require_lane_thread_drained(conn, lane)
    try:
        facts, = work_lane_rows_conn(conn, include_done=True, lane_id=lane["lane_id"],
                                    external_config=getattr(store, "external_work_config", None), activity_inputs=True)
    except _ACTIVITY_READ_ERRORS:
        raise WorkLanePauseRefused(retryable=True, source="membership_or_assignment") from None
    require_drained(conn, facts, getattr(store, "lane_presence_reader", None),
                    getattr(store, "lane_capture_age_reader", None))
    # The enclosing routing operation owns the version increment and audit receipt.
    conn.execute("UPDATE v2_assistant_composite_lanes SET work_state='done', work_state_reason='fd', "
                 "done_at=?, parked_at=NULL, parked_reason=NULL, blocker=NULL WHERE lane_id=?", (_now(), lane["lane_id"]))
    repair_hues_conn(conn)


class WorkLanePauseRefused(ValueError):
    """Pause, park or close refused before any write."""

    def __init__(self, *, retryable, specs=(), packets=(), source=None):
        self.code = "work_lane_pause_activity_unavailable" if retryable else "work_lane_pause_working"
        self.details = {"retryable": retryable}
        if retryable:
            self.details["source"] = source
            message = f"{self.code}: {source}; retry after a current observation"
        else:
            self.details.update(spec_ids=list(specs), packet_refs=list(packets))
            message = f"{self.code}: " + ", ".join([*specs, *packets])
        super().__init__(message)


class WorkLaneMemberConflict(ValueError):
    """Stable wire code with the conflicting product-lane identity kept separate."""
    code = "work_lane_member_conflict"

    def __init__(self, lane_id: str, spec_id: str):
        self.lane_id, self.spec_id = lane_id, spec_id
        super().__init__(f"{self.code}: {lane_id} ({spec_id})")


class WorkLaneMemberInUse(ValueError):
    """A member removal that would strand a live assignment needs an explicit reason."""
    code = "work_lane_member_in_use"

    def __init__(self, seats: list[dict[str, str]]):
        self.seats = seats
        named = ", ".join(f"{seat['spec_id']} assigned to {seat['stream_id']}" for seat in seats)
        super().__init__(f"{self.code}: {named}; pass --reason to remove it anyway")


def member_conflicts_conn(conn, composite_stream_id: str, members: list[str],
                          target_lane_id: str | None = None, *, refuse: bool = False,
                          editing_members: bool = False) -> list[dict[str, str]]:
    """One deterministic check, reused inside the writer transaction and previews."""
    wanted = set(members)
    snapshot = effective_membership_ids_conn(conn)
    conflicts = []
    for identity in sorted(wanted):
        target = snapshot["assigned"].get(identity)
        if target is not None and target != target_lane_id:
            if refuse and not editing_members:
                raise ValueError("work_lane_members_source_epic_required: change the source epic to move goal-derived work")
            conflicts.append({"spec_id": identity, "lane_id": target})
    if wanted:
        for raw in conn.execute(
                "SELECT lane_id,members_json FROM v2_assistant_composite_lanes "
                "WHERE stream_id=? AND work_state IS NOT NULL AND work_state!='done' ORDER BY lane_id",
                (composite_stream_id,)):
            lane = dict(raw)
            if lane["lane_id"] != target_lane_id:
                conflicts.extend({"spec_id": identity, "lane_id": lane["lane_id"]}
                                 for identity in sorted(wanted.intersection(effective_member_ids(conn, lane, snapshot))))
    if conflicts and refuse:
        raise WorkLaneMemberConflict(conflicts[0]["lane_id"], conflicts[0]["spec_id"])
    return conflicts


def _guard_open_members_conn(conn, lane, operation, payload):
    """Guard valid membership-opening requests before CAS, without side effects.

    Invalid payloads retain their existing CAS/validation ordering. Actor and
    idempotency checks have already run; all reads and the later write share
    BEGIN IMMEDIATE.
    """
    members = None
    try:
        if operation == "set_members" and lane["work_state"] != "done" and set(payload) == {"append_member"}:
            members, _ = validate_members([payload["append_member"]], None)
        elif operation == "set_members" and lane["work_state"] != "done":
            if set(payload) - {"members", "no_spec_reason", "reason"} or "members" not in payload:
                return
            snapshot = effective_membership_ids_conn(conn)
            derived = {identity for identity, target in snapshot["assigned"].items() if target == lane["lane_id"]}
            members, _ = validate_members(payload["members"], payload.get("no_spec_reason"), derived=bool(derived))
            if not derived.issubset(members):
                return
        elif operation == "set_state" and lane["work_state"] == "done" and payload.get("to") in OPEN_WORK_STATES:
            if set(payload) - {"to", "blocker", "outcome", "resolution", "reason", "next_action", "parked"}:
                return
            parking = _parking_reason(payload)
            _text(parking if parking is not None else payload.get("reason"), UPDATE_TEXT_MAX,
                  "work_lane_reason_required", required=True)
            if payload["to"] == "active":
                _require_lead_or_work_seat(lane, conn)
            if payload["to"] in {"paused", "blocked"} and parking is None:
                _text(payload.get("reason"), UPDATE_TEXT_MAX, "work_lane_reason_required", required=True)
                _text(payload.get("next_action"), UPDATE_TEXT_MAX, "work_lane_next_action_required", required=True)
            if payload["to"] == "blocked":
                _text(payload.get("blocker"), UPDATE_TEXT_MAX, "work_lane_blocker_required", required=True)
            members = effective_member_ids(conn, lane)
    except ValueError:
        return  # Let the unchanged operation validator report its original error.
    if members is not None:
        member_conflicts_conn(conn, lane["stream_id"], members, lane["lane_id"], refuse=True,
                              editing_members=operation == "set_members")


from store_work_index import index_status_conn
from store_lane_hues import (ensure_lane_hues_schema, enter_open_conn, prepare_hues_conn,
                             repair_hues_conn, hue_transaction)


def ensure_latest_report_schema(conn) -> None:
    from work_report_freshness import ensure_schema
    from release_accountability import ensure_schema as ensure_release_schema
    ensure_schema(conn)
    ensure_release_schema(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS v2_work_item_latest_report ("
                 "spec_id TEXT PRIMARY KEY, kind TEXT NOT NULL, at TEXT NOT NULL, report_id TEXT NOT NULL)")


def record_latest_report_conn(conn, report: dict, *, bindings=()) -> bool:
    """Report ingest for the lane read model: the item's latest event, and an early end to its wait."""
    from work_expected_waits import end_for_report_conn
    changed = _record_latest_report_conn(conn, report, bindings)
    end_for_report_conn(conn, report)
    return changed


def _record_latest_report_conn(conn, report: dict, bindings) -> bool:
    attribution = (report.get("usage_snapshot") or {}).get("attribution") or {}
    assigned = (report.get("status_freshness") or {}).get("spec_id")
    spec_id = assigned or attribution.get("spec_id")
    if (report.get("status") != "done" or report.get("completion_kind") == "seat_only"
            or attribution.get("mode") != "exclusive_primary" or not spec_id):
        return False
    kind = {"accept": "review_passed", "reject": "review_failed"}.get(report.get("qa_verdict"), "reported_done")
    multiple = len(report.get("provenance_qualified_spec_ids") or ()) > 1
    if multiple and kind in ("review_passed", "review_failed"):
        # An inherited assignment or the first usage item can describe unrelated work.
        if not assigned or not any(b["spec_id"] == assigned and b["provenance"] in EXPLICIT_GRANTS
                                   for b in bindings):
            return False
    if multiple and kind == "reported_done" and report.get("completion_kind") != "implementation_ready":
        # Assignment and usage describe the seat. Neither scopes an ordinary
        # multi-item report. Release entries were validated at report ingest.
        details = report.get("details")
        release = details.get("release") if isinstance(details, dict) else None
        if not release or len(release) != 1 or release[0]["outcome"] not in ("deployed", "accepted"):
            return False
        spec_id = release[0]["spec_id"]
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(report["created_at"]))
    return bool(conn.execute("INSERT INTO v2_work_item_latest_report (spec_id,kind,at,report_id) VALUES (?,?,?,?) "
        "ON CONFLICT(spec_id) DO UPDATE SET kind=excluded.kind,at=excluded.at,report_id=excluded.report_id "
        "WHERE excluded.at >= v2_work_item_latest_report.at",
        (spec_id, kind, at, report["report_id"])).rowcount)


def enrich_latest_reports_conn(conn, members: list[dict]) -> None:
    ids = list(dict.fromkeys(member["spec_id"] for member in members))
    reports = {}
    for start in range(0, len(ids), _SPEC_ID_CHUNK):
        chunk = ids[start:start + _SPEC_ID_CHUNK]
        marks = ",".join("?" for _ in chunk)
        reports.update((row[0], row[1:]) for row in conn.execute(f"""SELECT l.spec_id,l.kind,l.at,l.report_id,
            json_extract(r.status_freshness,'$.covers_event'),
            json_extract(r.status_freshness,'$.spec_id'),
            json_extract(r.status_freshness,'$.report_id'),
            json_extract(r.status_freshness,'$.source_revisions'), r.created_at
            FROM v2_work_item_latest_report l LEFT JOIN v2_reports r USING(report_id)
            WHERE l.spec_id IN ({marks})""", chunk))
    from work_expected_waits import rows_conn
    waits = rows_conn(conn, ids)
    for member in members:
        if member["spec_id"] in waits:
            member["_wait"] = waits[member["spec_id"]]
        row = reports.get(member["spec_id"])
        member["_latest_event"] = {"kind": row[0], "at": row[1]} if row else None
        member["_latest_report_id"] = row[2] if row else None
        member["_latest_report_epoch"] = row[7] if row else None
        if row and row[3] and row[4] == member["spec_id"] and row[5] == row[2]:
            member["_status_reflected_report"] = row[2]
        if row and row[6] and row[4] == member["spec_id"] and row[5] == row[2]:
            if json.loads(row[6]) == member.get("_progress_source_revisions"):
                # A delayed scan of the already reported edit is not an update after the report.
                member["_progress_precedes_report"] = row[2]


def ensure_work_lane_schema(conn: sqlite3.Connection) -> None:
    """Additive migration only: nullable columns, a new table, partial indexes."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(v2_assistant_composite_lanes)")}
    for column, ddl in WORK_LANE_COLUMNS:
        if column not in present:
            conn.execute(f"ALTER TABLE v2_assistant_composite_lanes ADD COLUMN {column} {ddl}")
    upgrade_events(conn, WORK_LANE_EVENTS_DDL)
    work_lane_updates.ensure_schema(conn)
    from store_work_projects import ensure_work_project_schema
    ensure_work_project_schema(conn)
    ensure_work_index_schema(conn)
    ensure_latest_report_schema(conn)
    ensure_work_lane_episodes_schema(conn)
    for ddl in WORK_LANE_INDEX_DDL:
        conn.execute(ddl)
    ensure_lane_hues_schema(conn)


def _now() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _readable_title(text: Any, fallback: str) -> str:
    """Derive an operator-readable lane title within TITLE_MAX.

    Whole text when it fits; otherwise its first sentence when that fits;
    otherwise a word-boundary cut with an ellipsis. Never a mid-word cut: the
    preview's title is what the FD adopts, and the full text stays in summary."""
    whole = " ".join(str(text or "").split()) or fallback
    if len(whole) <= TITLE_MAX:
        return whole
    first = re.split(r"(?<=[.;!?])\s", whole, maxsplit=1)[0].strip()
    if 0 < len(first) <= TITLE_MAX:
        return first
    cut = whole[: TITLE_MAX - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-") + "\u2026"


def _text(value: Any, limit: int, code: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ValueError(code)
        return None
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(code)
    value = value.strip()
    return value or None


def _parking_reason(payload: dict[str, Any]) -> str | None:
    """Validate the optional pause-only flag and its bounded, trimmed record."""
    if "parked" in payload and (type(payload["parked"]) is not bool or payload.get("to") != "paused"):
        raise ValueError("work_lane_payload_invalid")
    if not payload.get("parked"):
        return None
    value = payload.get("reason")
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("work_lane_reason_required")
    if not isinstance(value, str):
        raise ValueError("work_lane_parked_reason_invalid")
    value = value.strip()
    if len(value) > 160 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("work_lane_parked_reason_invalid")
    return value


def _split(stream_id: str) -> tuple[str, str]:
    host, sep, name = str(stream_id or "").partition(":")
    return (host, name) if sep and host and name else ("", "")


def _session_conn(conn: sqlite3.Connection, stream_id: str) -> dict[str, Any] | None:
    host, name = _split(stream_id)
    if not host:
        return None
    row = conn.execute(
        "SELECT s.*, g.generation AS session_generation FROM sessions s "
        "LEFT JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name "
        "WHERE s.host=? AND s.session_name=?", (host, name),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["stream_id"] = stream_id
    out["_fd_backend"] = fd_backend_conn(conn, stream_id)
    return out


def _protected(row: dict[str, Any] | None) -> bool:
    """``AssistantPolicy.protects(row)`` for every configured assistant."""
    return AssistantPolicy(None, "").protects(row)


def _is_composite(row: dict[str, Any] | None) -> bool:
    return bool(row) and (row.get("provider") == "composite"
                          or str(row.get("stream_id") or "").endswith(":assistant"))


def _binding_streams_conn(conn: sqlite3.Connection, env_binding: dict[str, str] | None) -> set[str]:
    """Current and every recorded direct-primary binding stream."""
    streams: set[str] = set()
    if env_binding and env_binding.get("stream_id"):
        streams.add(str(env_binding["stream_id"]))
    for row in conn.execute("SELECT stream_id FROM v2_assistant_direct_binding"):
        if row[0]:
            streams.add(str(row[0]))
    for row in conn.execute("SELECT old_binding_json,new_binding_json FROM v2_assistant_rebind_audit"):
        for raw in row:
            try:
                value = json.loads(raw) if raw else None
            except ValueError:
                value = None
            if isinstance(value, dict) and value.get("stream_id"):
                streams.add(str(value["stream_id"]))
    return streams


def lead_static_eligible(row: dict[str, Any] | None) -> bool:
    """A dedicated lead/nexus, independent of management ownership or visibility."""
    if row is None or _is_composite(row) or _protected(row) or row.get("_fd_backend"):
        return False
    return (row.get("role") in {"lead", "nexus"}
            and row.get("visibility", "default") in {"default", "visible", "nested", "hidden"})


def work_lane_lead_qualifies(lane: dict[str, Any], row: dict[str, Any] | None) -> bool:
    """The one lead predicate (operation guard, reconciler and projection)."""
    if not lane.get("bound_stream_id") or row is None:
        return False
    if not seat_live(row) or row.get("session_generation") != lane.get("bound_generation"):
        return False
    return lead_static_eligible(row)


def open_accountable_lane_conn(conn, thread_id):
    return conn.execute(
        "SELECT * FROM v2_assistant_composite_lanes WHERE accountable_thread_id=? "
        "AND accountable_thread_id IS NOT NULL AND work_state IN ('active','paused','blocked')",
        (thread_id,)).fetchone()


def open_accountable_lanes_conn(conn):
    return conn.execute(
        "SELECT * FROM v2_assistant_composite_lanes WHERE accountable_thread_id IS NOT NULL "
        "AND work_state IN ('active','paused','blocked')").fetchall()


def _accountable_thread(conn, lane, thread_id):
    from thread_direct import audience, membership, reserved_name
    from thread_registry import CURRENT, canonical_thread_id, thread_source_ids
    from thread_tags import THREAD_ID

    if not isinstance(thread_id, str) or not THREAD_ID.fullmatch(thread_id):
        raise ValueError("work_lane_accountable_thread_invalid")
    source = conn.execute(CURRENT + " AND t.thread_id=?", (lane["stream_id"], thread_id)).fetchone()
    if not source or source["state"] not in ("open", "parked") or canonical_thread_id(conn, thread_id) != thread_id:
        raise ValueError("work_lane_accountable_thread_invalid")
    for identity in thread_source_ids(conn, thread_id):
        member = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (identity,)).fetchone()
        streams = conn.execute("SELECT DISTINCT subject_stream FROM v2_thread_tags "
                               "WHERE target_kind='thread' AND target_id=? AND retired_at IS NULL", (identity,))
        if (member is None or member["stream_id"] != lane["stream_id"] or audience(conn, identity) is not None
                or any(reserved_name(row[0]) or membership(conn, row[0]) is not None for row in streams if row[0])):
            raise ValueError("work_lane_accountable_thread_invalid")
    if (other := open_accountable_lane_conn(conn, thread_id)) and other["lane_id"] != lane["lane_id"]:
        raise ValueError("work_lane_accountable_thread_conflict")


def _bound_pair(lane):
    return lane.get("bound_stream_id"), lane.get("bound_generation")


def _lead_pair(lead):
    return (lead["stream_id"], lead["generation"]) if lead else (None, None)


def _binding_columns(lead):
    stream, generation = _lead_pair(lead)
    return {"bound_stream_id": stream, "bound_generation": generation, "bound_backend_kind": "lead" if lead else None}


def _thread_lead(conn, thread_id, *, retained=False):
    import thread_leads

    lookup = thread_leads.retained_lead if retained else thread_leads.current_lead
    return lookup(conn, thread_id)


def lane_executor_conn(conn, lane, *, retained=False):
    """A projection is never proof on its own. Check the source and staffing again."""
    from thread_direct import membership, reserved_name
    from thread_leads import lead_thread_of, seat_active

    lane = dict(lane)
    thread_id = lane.get("accountable_thread_id")
    stream, generation = _bound_pair(lane)
    if not stream or not generation or (thread_id and lane.get("work_state") not in OPEN_WORK_STATES):
        return None
    try:
        if thread_id:
            _accountable_thread(conn, lane, thread_id)
            lead = _thread_lead(conn, thread_id, retained=retained)
            if (_lead_pair(lead) != (stream, generation) or lane.get("bound_backend_kind") != "lead"
                    or not seat_active(conn, stream, generation) or lead_thread_of(conn, stream) != thread_id
                    or membership(conn, stream) is not None or reserved_name(stream)
                    or other_open_lane_conn(conn, lane["lane_id"], stream, generation)):
                return None
        if work_lane_lead_qualifies(lane, _session_conn(conn, stream)):
            return {"stream_id": stream, "generation": generation}
    except ValueError:
        return None
    return None


def _ownership_changes(conn, lane, payload, *, operation):
    """Validate before any state, membership, goal, or publication mutation."""
    import thread_duties
    import thread_tags as tags

    mode = tags.setting(conn, tags.LANE_OWNERSHIP)
    old_owner = lane.get("accountable_thread_id")
    explicit = "accountable_thread_id" in payload
    if not old_owner and not explicit:
        if mode == "on" and not thread_duties.lane_held(conn, lane["stream_id"], lane["lane_id"]):
            raise ValueError("work_lane_accountable_thread_required")
        return {}
    if explicit and ((operation == "bind_thread" and mode == "off")
                     or (operation != "bind_thread" and not old_owner and mode != "on")):
        raise ValueError("work_lane_accountable_thread_writes_disabled")
    owner = payload["accountable_thread_id"] if explicit else old_owner
    if old_owner and owner != old_owner:
        raise ValueError("work_lane_accountable_thread_conflict")
    if old_owner and operation == "bind_thread":
        raise ValueError("work_lane_accountable_thread_already_bound")
    _accountable_thread(conn, lane, owner)
    lead = _thread_lead(conn, owner, retained=True)
    previous = _bound_pair(lane)
    if not old_owner:
        if (previous[0] or operation == "bind_thread") and previous != _lead_pair(lead):
            raise ValueError("work_lane_accountable_lead_conflict")
        if previous[0] and lane.get("bound_backend_kind") != "lead":
            raise ValueError("work_lane_accountable_lead_conflict")
    if lead:
        from thread_direct import membership, reserved_name
        from thread_leads import lead_thread_of, seat_active
        if (lead_thread_of(conn, lead["stream_id"]) != owner or membership(conn, lead["stream_id"]) is not None
                or reserved_name(lead["stream_id"])):
            raise ValueError("work_lane_accountable_lead_conflict")
        seat = _session_conn(conn, lead["stream_id"])
        if seat_active(conn, **lead) and seat_live(seat):
            require_work_lane_binding_conn(conn, lane["lane_id"], lead["stream_id"], lead["generation"],
                                           check_assignment=False)
    return {"accountable_thread_id": owner, **_binding_columns(lead)}


def require_accountable_lane_census(conn):
    import thread_duties

    for row in conn.execute("SELECT * FROM v2_assistant_composite_lanes WHERE work_state IN ('active','paused','blocked')"):
        lane = dict(row)
        owner = lane["accountable_thread_id"]
        if not owner and thread_duties.lane_held(conn, lane["stream_id"], lane["lane_id"]):
            continue
        if not owner:
            raise ValueError(f"work_lane_accountable_thread_required: {lane['lane_id']}")
        _accountable_thread(conn, lane, owner)
        lead = _thread_lead(conn, owner, retained=True)
        if (_bound_pair(lane) != _lead_pair(lead)
                or lead and lane["bound_backend_kind"] != "lead"):
            raise ValueError(f"work_lane_accountable_lead_conflict: {lane['lane_id']}")


def require_accountable_source_retained(conn, thread_id):
    if open_accountable_lane_conn(conn, thread_id):
        raise ValueError("thread_accountable_lane_open")


def release_accountable_thread_conn(conn, lane, actor, generation, key):
    """The finish of its thread ends the accountability. State, executor and members stay as they are."""
    stamp = _now()
    conn.execute("UPDATE v2_assistant_composite_lanes SET accountable_thread_id=NULL, version=version+1, updated_at=? "
                 "WHERE lane_id=?", (stamp, lane["lane_id"]))
    _insert_event(conn, event_id=key, lane=lane, operation="set_owner", source_id=key, actor=actor, generation=generation,
                  prior=lane["work_state"], nxt=lane["work_state"], expected=lane["version"], stamp=stamp,
                  payload={"accountable_thread_id": None, "prior_accountable_thread_id": lane["accountable_thread_id"]})


def require_lane_thread_drained(conn, lane):
    if thread_id := lane.get("accountable_thread_id"):
        from thread_lifecycle import check_close, check_pending
        check_pending(conn, lane["stream_id"], thread_id)
        check_close(conn, thread_id, None, None)


def validate_accountable_staffing_conn(conn, thread_id, stream, generation):
    if (lane := open_accountable_lane_conn(conn, thread_id)) is not None:
        from thread_direct import membership, reserved_name

        _accountable_thread(conn, lane, thread_id)
        require_work_lane_binding_conn(conn, lane["lane_id"], stream, generation, check_assignment=False)
        candidate = {"bound_stream_id": stream, "bound_generation": generation}
        if (reserved_name(stream) or membership(conn, stream) is not None
                or not work_lane_lead_qualifies(candidate, _session_conn(conn, stream))):
            raise ValueError("work_lane_lead_ineligible")


def sync_accountable_staffing_conn(conn, thread_id, sequence, actor, generation, *, handoff=False):
    """Copy the assignment after the authoritative event in the same transaction."""
    row = open_accountable_lane_conn(conn, thread_id)
    if row is None:
        return None
    lane = dict(row)
    lead = _thread_lead(conn, thread_id, retained=True)
    if _bound_pair(lane) == _lead_pair(lead):
        return None
    changes = _binding_columns(lead)
    if handoff and lead and lane["visible_chat_stream_id"] == lane["bound_stream_id"]:
        changes.update(visible_chat_stream_id=lead["stream_id"], visible_chat_generation=lead["generation"])
    stamp = _now()
    conn.execute("UPDATE v2_assistant_composite_lanes SET "
                 + ", ".join(f"{key}=?" for key in changes)
                 + ", version=version+1, updated_at=? WHERE lane_id=?",
                 (*changes.values(), stamp, lane["lane_id"]))
    key = f"thread-staffing:{lane['lane_id']}:{sequence}"
    prior = dict(zip(("stream_id", "generation"), _bound_pair(lane))) if lane["bound_stream_id"] else None
    _insert_event(conn, event_id=key, lane=lane, operation="lead_handoff" if handoff else "set_lead",
                  source_id=key, actor=actor, generation=generation, prior=lane["work_state"],
                  nxt=lane["work_state"], expected=lane["version"], stamp=stamp,
                  payload={"lead": lead, "prior_lead": prior, "thread_assignment_event": sequence})
    return {"lane_id": lane["lane_id"], "event_id": key}


class WorkLaneLeadAlreadyBound(ValueError):
    code = "work_lane_lead_already_bound"

    def __init__(self, lane_id):
        self.other_lane_id = lane_id
        self.extra = {"other_lane_id": lane_id}
        super().__init__(f"{self.code}: {lane_id}")


def other_open_lane_conn(conn, lane_id, stream, generation):
    if stream and generation:
        row = conn.execute("SELECT lane_id FROM v2_assistant_composite_lanes "
                           "WHERE work_state IN ('active','paused','blocked') AND lane_id!=? "
                           "AND bound_stream_id=? AND bound_generation=? ORDER BY lane_id LIMIT 1",
                           (lane_id, stream, generation)).fetchone()
        if row:
            return row[0]
    return None



def qualified_lead_lane_conn(conn, stream, generation):
    lane = other_open_lane_conn(conn, "", stream, generation)
    if lane and lane_executor_conn(conn, conn.execute(
            "SELECT * FROM v2_assistant_composite_lanes WHERE lane_id=?", (lane,)).fetchone()):
        return lane
    return None

def require_work_lane_binding_conn(conn, lane_id, stream, generation, *, open_lane=True, check_assignment=True):
    seat = _session_conn(conn, stream)
    if seat is None or seat.get("session_generation") != generation:
        raise ValueError("work_lane_lead_unknown")
    if not lead_static_eligible(seat):
        raise ValueError("work_lane_lead_ineligible")
    if open_lane and (other := other_open_lane_conn(conn, lane_id, stream, generation)):
        raise WorkLaneLeadAlreadyBound(other)
    if check_assignment:
        row = conn.execute("SELECT accountable_thread_id FROM v2_assistant_composite_lanes WHERE lane_id=?",
                           (lane_id,)).fetchone()
        if row and row[0] and _lead_pair(_thread_lead(conn, row[0], retained=True)) != (stream, generation):
            raise ValueError("work_lane_accountable_lead_conflict")


def reopen_lead_changes(conn, lane):
    other = other_open_lane_conn(conn, lane["lane_id"], lane.get("bound_stream_id"), lane.get("bound_generation"))
    return ({"bound_stream_id": None, "bound_generation": None, "bound_backend_kind": None}, other) if other else ({}, None)


def fd_backend_conn(conn, stream_id, front_desk=None):
    """Authenticated current bindings, never role/title/caller assertions."""
    if conn.execute("SELECT 1 FROM v2_assistant_direct_binding WHERE stream_id=?", (stream_id,)).fetchone():
        return True
    front_desk = front_desk or getattr(conn, "lifecycle_front_desk", None)
    if front_desk:
        from store_assistant_binding import _binding_conn
        binding = _binding_conn(conn, front_desk["env_binding"], name=front_desk["name"], include_target=False)
        return binding.get("stream_id") == stream_id
    return False




def _chat_available(conn: sqlite3.Connection, lane: dict[str, Any]) -> tuple[str, str]:
    """(kind, available) of the lane's visible-chat pointer."""
    target = lane.get("visible_chat_stream_id")
    if not target:
        return "session", "unavailable"
    if target == lane.get("stream_id"):
        return "composite", "open"
    row = _session_conn(conn, target)
    if row is None or row.get("session_generation") != lane.get("visible_chat_generation"):
        return "session", "unavailable"
    # Re-apply the pointer validator: a chat that became hidden, protected,
    # composite or a direct-primary binding is unavailable, never a destination.
    if ((row.get("visibility") or "default") not in ("default", "visible") or _is_composite(row)
            or _protected(row) or target in _binding_streams_conn(conn, None)):
        return "session", "unavailable"
    if row.get("status") == "open":
        return "session", "open"
    tail = conn.execute(
        "SELECT 1 FROM session_event_tail WHERE stream_id=? LIMIT 1", (target,),
    ).fetchone()
    return "session", ("history" if tail is not None else "unavailable")


def _validate_chat_pointer_conn(conn, lane_stream_id: str, chat: Any,
                                env_binding: dict[str, str] | None) -> tuple[str, str | None]:
    if not isinstance(chat, dict) or set(chat) - {"stream_id", "generation"}:
        raise ValueError("work_lane_visible_chat_invalid")
    stream = str(chat.get("stream_id") or "")
    generation = chat.get("generation")
    if stream == lane_stream_id:
        if generation not in (None, ""):
            raise ValueError("work_lane_visible_chat_invalid")
        return stream, None
    row = _session_conn(conn, stream)
    if (row is None or not generation or row.get("session_generation") != generation
            or (row.get("visibility") or "default") not in ("default", "visible")
            or _is_composite(row) or _protected(row)
            or stream in _binding_streams_conn(conn, env_binding)):
        raise ValueError("work_lane_visible_chat_invalid")
    return stream, str(generation)


def visible_chat_readable_conn(conn, stream_id: str, generation: str | None,
                               env_binding: dict[str, str] | None) -> bool:
    """Closed-history read exception: the pointer of a first-class lane, re-validated now."""
    row = _session_conn(conn, stream_id)
    if row is None or row.get("status") == "open" or not generation:
        return False
    lane = conn.execute(
        "SELECT stream_id FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL "
        "AND visible_chat_stream_id=? AND visible_chat_generation=? LIMIT 1", (stream_id, generation),
    ).fetchone()
    if lane is None:
        return False
    try:
        _validate_chat_pointer_conn(conn, lane["stream_id"], {"stream_id": stream_id, "generation": generation},
                                    env_binding)
    except ValueError:
        return False
    return True


def lane_row_conn(conn, lane_id: str, snapshot: dict | None = None) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM v2_assistant_composite_lanes WHERE lane_id=?", (lane_id,)).fetchone()
    if row is None:
        return None
    lane = dict(row)
    lane.pop("hue_open_order", None)
    if lane.get("accountable_thread_id"):
        lane["executor"] = lane_executor_conn(conn, lane, retained=True)
    else:
        lane.pop("accountable_thread_id", None)
    lane["work_state_reason"] = lane_state(lane)[1]
    # An optional same-transaction identity snapshot lets a caller resolve
    # membership once; every other caller keeps the default fresh resolution.
    lane["members"] = effective_member_ids(conn, lane, snapshot)
    return lane


def _event_out(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = json.loads(out.pop("payload_json") or "{}")
    if out.get("operation") == "set_owner" and "accountable_thread_id" in out["payload"]:
        out["operation"] = "bind_thread"
    return out


TRAIL_EVENT_BOUND = 500
# An item change never moves the lane's state or publishes an update. Lookups for either
# leave these rows out through the trail index; ``+created_at`` keeps the planner on it.
_NOT_ITEM_CHANGE = "(operation<'item_change' OR operation>'item_change')"


def trail_events_conn(conn, lane_id: str) -> list[dict[str, Any]]:
    """The lane's newest item changes, newest first, never its whole history."""
    return [{"event_id": row[0], "created_at": row[1], "payload": json.loads(row[2])} for row in conn.execute(
        "SELECT event_id,created_at,payload_json FROM v2_work_lane_events WHERE lane_id=? AND operation='item_change' "
        "ORDER BY created_at DESC, event_id DESC LIMIT ?", (lane_id, TRAIL_EVENT_BOUND))]


def unblocks_conn(conn) -> dict[str, list[dict[str, Any]]]:
    """Work currently in blocked, by each spec its source ``blocked_by`` names."""
    from _shared.work_goals import wire_title
    result: dict[str, list[dict[str, Any]]] = {}
    for spec_id, raw, title in conn.execute(
            "SELECT spec_id,json_extract(record_json,'$.last_good._blocked_by'),json_extract(record_json,'$.member.title') "
            "FROM v2_work_item_observations WHERE json_extract(record_json,'$.member.status')='blocked' "
            "AND json_type(record_json,'$.last_good._blocked_by')='array' ORDER BY spec_id"):
        for target in dict.fromkeys(json.loads(raw)):
            entries = result.setdefault(target, [])
            if len(entries) < 4:
                # The goal title clip keeps the detail member inside its byte bound.
                entries.append({"spec_id": spec_id, "title": wire_title(title) if isinstance(title, str) else None})
    return result


def lane_events_conn(conn, lane_id: str, after: str | None = None, tail: bool = False) -> list[dict[str, Any]]:
    """The lane's events in order. With ``after`` (a ``.delta`` read) only the newest
    ones from that event on, never fewer than the show tail. Without a known ``after``,
    all of them, or only the show tail with ``tail``."""
    anchor = after and conn.execute("SELECT created_at,rowid FROM v2_work_lane_events WHERE lane_id=? AND event_id=?",
                                    (lane_id, after)).fetchone()
    if not anchor and not tail:
        return [_event_out(r) for r in conn.execute(
            "SELECT * FROM v2_work_lane_events WHERE lane_id=? ORDER BY created_at, rowid", (lane_id,))]
    from work_lanes_projection import SHOW_EVENT_BOUND
    newer = conn.execute("SELECT COUNT(*) FROM v2_work_lane_events WHERE lane_id=? AND (created_at,rowid)>=(?,?)",
                         (lane_id, *anchor)).fetchone()[0] if anchor else 0
    return [_event_out(r) for r in reversed(conn.execute(
        "SELECT * FROM v2_work_lane_events WHERE lane_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (lane_id, max(newer, SHOW_EVENT_BOUND))).fetchall())]


def work_lane_rows_conn(conn, *, include_done: bool = False, lane_id: str | None = None, external_config=None,
                        ids_snapshot: dict | None = None, activity_inputs: bool = False,
                        attendance_inputs: bool = False, episode_phases=None,
                        decoded: dict | None = None) -> list[dict[str, Any]]:
    states = WORK_STATES if include_done else OPEN_WORK_STATES
    # The coherent reader shares one identity resolution across its lane reads,
    # the filtered projection and the packet snapshot; other callers resolve here.
    reuse = ids_snapshot is not None
    ids_snapshot = ids_snapshot if reuse else effective_membership_ids_conn(conn)
    index_available = bool(ids_snapshot["state"]["available"])
    marks = ",".join("?" for _ in states)
    condition = f"work_state IN ({marks})" + (" AND lane_id=?" if lane_id is not None else "")
    parameters = (*states, lane_id) if lane_id is not None else states
    with store_call_diag.episode_phase(episode_phases, "lane_query_fetch"):
        lanes = [dict(r) for r in conn.execute(
            f"SELECT * FROM v2_assistant_composite_lanes WHERE {condition}", parameters)]
    # Decode observations on demand: only the identities the selected lanes name.
    # This runs on the caller's connection and transaction (BEGIN IMMEDIATE in the
    # reconcile pass), so the rows it reads are the ones that transaction sees.
    named = [identity for lane in lanes for identity in effective_member_ids(conn, lane, ids_snapshot)]
    snapshot = effective_membership_conn(conn, spec_ids=named, snapshot=ids_snapshot,
                                         episode_phases=episode_phases, decoded=decoded)
    route_dispatch_map = resolved_route_dispatch_map(conn, [lane["lane_id"] for lane in lanes])
    if activity_inputs:
        external, external_known = _activity_packets_conn(conn, external_config)
    else:
        from store_external_work import current_packets_conn
        # Reuse the already-resolved snapshot and decoded observations for the packet
        # terminal filter only on the coherent reader; other callers resolve fresh.
        external, external_known = current_packets_conn(conn, config=external_config,
                                    snapshot=ids_snapshot if reuse else None,
                                    decoded=snapshot["members"] if reuse else None,
                                    decoded_ids=set(named) if reuse else None), False
    from work_attendance import attendance_desk_conn
    try:
        desk = attendance_desk_conn(conn)
    except ValueError:
        desk = False  # A corrupt binding cannot identify a potential desk seat.
    from work_activity import focus_rows
    attendance = focus_rows(conn, snapshot, desk) if attendance_inputs and lanes else {}
    for lane in lanes:
        lane["_attendance_desk"] = desk
        if attendance_inputs:
            lane["_attendance_rows"] = attendance
        lane["_members"] = members_conn(conn, lane, snapshot)
    enrich_latest_reports_conn(conn, [member for lane in lanes for member in lane["_members"]])
    for lane in lanes:
        lane["_external_packets"] = external
        lane["_activity_external_known"] = external_known
        enrich_goals_conn(conn, lane, snapshot)
        lane["_work_index_available"] = index_available
        lane["_has_work_seat"] = _has_work_seat_conn(conn, lane)
        lane["_has_external_work"] = _has_external_work(lane)
        marks = ",".join("?" for _ in ACTIVITY_OPERATIONS)
        fd_stamp = conn.execute(
            f"SELECT MAX(created_at) FROM v2_work_lane_events WHERE lane_id=? AND operation IN ({marks})",
            (lane["lane_id"], *ACTIVITY_OPERATIONS)).fetchone()[0]
        lane["_fd_updated_at"] = fd_stamp or lane.get("first_admitted_at")
        # Entry into the current state; renames and membership edits keep their state.
        state_at = conn.execute(
            f"SELECT created_at FROM v2_work_lane_events WHERE lane_id=? AND {_NOT_ITEM_CHANGE} AND next_state IS NOT NULL "
            "AND prior_state IS NOT next_state ORDER BY +created_at DESC, rowid DESC LIMIT 1",
            (lane["lane_id"],)).fetchone()
        lane["_state_at"] = state_at[0][:19] + "Z" if state_at else None
        lead = _session_conn(conn, lane["bound_stream_id"]) if lane.get("bound_stream_id") else None
        lane["_lead_row"] = lead
        if lane.get("accountable_thread_id"):
            lane["executor"] = lane_executor_conn(conn, lane, retained=True)
            lane["_qualifies"] = bool(lane["executor"] and lane["executor"] == _thread_lead(
                conn, lane["accountable_thread_id"]))
        else:
            lane["_qualifies"] = work_lane_lead_qualifies(lane, lead)
        lane["_lead_reported_done"] = lead_reported_done_conn(
            conn, lane, route_dispatch_ids=route_dispatch_map.get((lane["stream_id"], lane["lane_id"]), set()))
        lane["_chat_kind"], lane["_chat_available"] = _chat_available(conn, lane)
        last = conn.execute(
            "SELECT update_id,update_kind,publication_event_id,created_at FROM v2_work_lane_events "
            f"WHERE lane_id=? AND {_NOT_ITEM_CHANGE} AND update_id IS NOT NULL ORDER BY +created_at DESC, rowid DESC LIMIT 1",
            (lane["lane_id"],)).fetchone()
        lane["_last_update"] = ({"update_id": last[0], "kind": last[1], "event_id": last[2], "ts": last[3]}
                                if last else None)
    return lanes


def work_lane_census_ids_conn(conn) -> set[str]:
    """The due worked-time census: the union of effective member IDs over the
    product lanes, resolved once from the canonical identity snapshot.

    Unlike ``work_lane_rows_conn`` this builds no enriched rows and decodes no
    observation records, reports, goals, routes, packets, hues or events -- it
    only needs the spec IDs the ledger pass reads. The union is taken over the
    same ``WORK_STATES`` lanes the enriched reader selects, not the wider
    ``work_state IS NOT NULL`` population, so a representable noncanonical state
    never leaks its members; assignment resolution still sees the full population.
    All reads run inside one connection-local read transaction so the lane and
    epic SELECTs observe a single committed snapshot (a concurrent membership
    commit yields the complete old or new answer, never a mix).
    """
    marks = ",".join("?" for _ in WORK_STATES)
    conn.execute("BEGIN")
    try:
        membership = effective_membership_ids_conn(conn)["membership"]
        eligible = {row[0] for row in conn.execute(
            f"SELECT lane_id FROM v2_assistant_composite_lanes WHERE work_state IN ({marks})", WORK_STATES)}
    finally:
        conn.rollback()
    return {spec_id for lane_id, identities in membership.items()
            if lane_id in eligible for spec_id in identities}


class _WorkLanesStoreMixin:
    """Store methods for first-class work lanes (mixed into ``Store``)."""

    # Test hook: raised after the lane UPDATE and before the publication insert.
    _work_lane_fault: Callable[[str], None] | None = None

    async def apply_work_lane_operation(
        self, *, stream_id: str, request_id: str, operation: str, lane_id: str | None,
        expected_lane_version: int | None, payload: dict[str, Any], actor_stream_id: str,
        actor_generation: str, binding_name: str, env_binding: dict[str, str] | None,
        resolved_append: str | None = None, project: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if project is not None:
            from store_work_projects import WorkProjects
            apply = WorkProjects.transaction(
                stream_id=stream_id, request_id=request_id, operation=operation, payload=payload,
                actor_stream_id=actor_stream_id, actor_generation=actor_generation,
                binding_name=binding_name, env_binding=env_binding,
                fault=getattr(self, "_work_project_fault", None), **project)
            async with self.session_graph_lock:
                return await self.submit(apply)
        if operation not in PRODUCT_OPERATIONS or not request_id or not isinstance(payload, dict):
            raise ValueError("work_lane_operation_invalid")
        if (operation != "adopt" and not lane_id) or ((operation != "adopt" or expected_lane_version is not None)
                and type(expected_lane_version) is not int):
            raise ValueError("work_lane_operation_invalid")
        identity = {"stream_id": stream_id, "operation": operation, "lane_id": lane_id,
                    "expected_lane_version": expected_lane_version, "payload": payload,
                    "actor_stream_id": actor_stream_id}
        if operation == "slice":
            identity["actor_generation"] = actor_generation
        # Preserve retries of old requests whose event digest included the retired input.
        legacy_digest = _digest(identity) if operation != "slice" and "operator_confirmation" in payload else None
        if legacy_digest:
            payload = {key: value for key, value in payload.items() if key != "operator_confirmation"}
            identity["payload"] = payload
        digest = _digest(identity)
        fault = self._work_lane_fault
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = _apply_conn(conn, stream_id=stream_id, request_id=request_id, operation=operation,
                                     lane_id=lane_id, expected=expected_lane_version, payload=payload,
                                     actor=actor_stream_id, generation=actor_generation,
                                     binding_name=binding_name, env_binding=env_binding,
                                     digest=digest, legacy_digest=legacy_digest, fault=fault, resolved_append=resolved_append,
                                     activity_reader=getattr(self, "lane_presence_reader", None),
                                     capture_age_reader=getattr(self, "lane_capture_age_reader", None),
                                     external_config=getattr(self, "external_work_config", None))
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
        async with self.session_graph_lock:
            if operation == "set_state" and (payload.get("to") == "done" or payload.get("parked")):
                from lane_publication import ordered
                replay = ("SELECT 1 FROM v2_work_lane_events WHERE event_id=?", (request_id,))
                return await self.submit(ordered(self, _op, replay=replay))
            return await self.submit(_op)


    async def lane_provisioning_allowed(self, auth, *, execution_spec=None):
        """Resolve promptless FD privilege or check the ordinary start under the graph lock."""
        def check(conn):
            from work_attendance import require_start
            sid = auth.get("stream_id")
            row = _session_conn(conn, sid) if sid else None
            if (auth.get("token_verified") and row and seat_live(row)
                    and row.get("session_generation") == auth.get("session_generation")
                    and fd_backend_conn(conn, sid, getattr(self, "lifecycle_front_desk", None))):
                return True
            if execution_spec:
                require_start(conn, execution_spec)
            return False
        return await self.submit(check)


    async def work_item_seats(self, spec_id: str) -> list[dict[str, Any]]:
        from work_attendance import item_seats_conn

        return await self.read_feature(lambda conn: item_seats_conn(conn, spec_id))

    async def get_work_lane(self, lane_id: str, *, read: bool = False,
                            events_after: str | None = None, events_tail: bool = False, with_updates: bool = False,
                            with_slices: bool = False) -> dict[str, Any] | None:
        def _op(conn):
            # Match the base early-out: an absent lane returns before any global
            # read, so a fault reading unrelated index state cannot turn a missing
            # lane into an error. Present rows keep the single shared resolution.
            if conn.execute("SELECT 1 FROM v2_assistant_composite_lanes WHERE lane_id=?",
                            (lane_id,)).fetchone() is None:
                return None
            # Resolve canonical membership once and share it across both lane
            # reads and the filtered projection within this coherent read.
            snapshot = effective_membership_ids_conn(conn)
            lane = lane_row_conn(conn, lane_id, snapshot)
            if lane is None or lane.get("work_state") is None:
                return None
            events = lane_events_conn(conn, lane_id, events_after, events_tail)
            updates = [{"update_id": r[0], "kind": r[1], "event_id": r[2], "ts": r[3], "source_id": r[4]}
                       for r in conn.execute(
                "SELECT update_id,update_kind,publication_event_id,created_at,source_id FROM v2_work_lane_events "
                f"WHERE lane_id=? AND {_NOT_ITEM_CHANGE} AND update_kind IS NOT NULL ORDER BY +created_at, rowid", (lane_id,))]
            row = next(iter(work_lane_rows_conn(conn, include_done=True, lane_id=lane_id,
                       external_config=getattr(self, "external_work_config", None), ids_snapshot=snapshot,
                       attendance_inputs=True)), None)
            from store_work_projects import shown_projects_conn
            for project in shown_projects_conn(conn):
                if row is not None and lane_id in project["lanes"]:
                    row["project_id"] = project["project_id"]
                    break
            # Membership already decoded the full index in this read transaction.
            state = snapshot["state"]
            if with_updates and row:
                work_lane_updates.screens(conn, [row], detail=True, state=state)
            internal_members = row["_members"] if row is not None else members_conn(conn, lane, snapshot)
            # Public Store members retain the observation contract. Projection
            # keeps its private last-good/freshness inputs in _projection_row.
            public_members = [{key: value for key, value in member.items() if not key.startswith("_")}
                              for member in internal_members]
            total = conn.execute("SELECT COUNT(*) FROM v2_work_lane_events WHERE lane_id=?", (lane_id,)).fetchone()[0]
            return {"lane": lane, "events": events, "events_total": total, "updates": updates,
                    "members": public_members,
                    **(work_lane_slices.detail(conn, lane_id) if with_slices else {}),
                    "_projection_row": row, "_work_index": index_status_conn(conn, state=state),
                    "_trail_events": trail_events_conn(conn, lane_id), "_unblocks": unblocks_conn(conn)}
        def coherent(conn):
            with hue_transaction(conn, begin="BEGIN"):
                return _op(conn)
        if with_updates:
            return await self.read_feature(coherent)
        return await (self.read if read else self.submit)(coherent)

    async def work_item_lane_membership(self, spec_id: str) -> dict:
        """Admission uses effective membership in every state, in one store read."""
        def read(conn):
            from store_work_index import index_status_conn
            status = index_status_conn(conn)
            if status["available"] is False:
                return {"available": False, "lane_ids": []}
            snapshot = effective_membership_ids_conn(conn)
            ids = [row["lane_id"] for row in conn.execute(
                "SELECT * FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL ORDER BY lane_id")
                if spec_id in effective_member_ids(conn, dict(row), snapshot)]
            return {"available": status["available"], "lane_ids": ids}
        return await self.submit(read)

    async def open_lanes_for_spec(self, spec_id: str) -> list[dict[str, Any]]:
        """Non-done product lanes whose membership names this canonical spec."""
        def _op(conn):
            snapshot = effective_membership_ids_conn(conn)
            result = []
            for row in conn.execute(
                    "SELECT * FROM v2_assistant_composite_lanes WHERE work_state IN ('active','paused','blocked') ORDER BY lane_id"):
                lane = dict(row)
                identities = effective_member_ids(conn, lane, snapshot)
                if spec_id in identities:
                    result.append({"lane_id": lane["lane_id"], "version": int(lane["version"]),
                                   "title": lane["title"], "members": identities})
            return result
        return await self.submit(_op)

    async def work_lane_rows(self, *, include_done: bool = False) -> list[dict[str, Any]]:
        # Internal attendance/episode/aggregation readers never allocate hues.
        return await self.submit(lambda conn: work_lane_rows_conn(conn, include_done=include_done, external_config=getattr(self, "external_work_config", None)))

    async def work_lane_census_spec_ids(self) -> set[str]:
        """Spec IDs the due worked-time census reads; no enriched projection."""
        return await self.submit(work_lane_census_ids_conn)

    async def work_lane_snapshot(self, *, include_done: bool = False, read: bool = False, with_updates=False):
        """Read rows and index status in one coherent transaction."""
        def _op(conn):
            with hue_transaction(conn, begin="BEGIN"):
                rows = work_lane_rows_conn(conn, include_done=include_done, attendance_inputs=True,
                                           external_config=getattr(self, "external_work_config", None))
                from store_work_projects import shown_projects_conn
                projects = shown_projects_conn(conn)
                mapping = {lane_id: p["project_id"] for p in projects for lane_id in p["lanes"]}
                for row in rows:
                    if row["lane_id"] in mapping:
                        row["project_id"] = mapping[row["lane_id"]]
                    row["_projects"] = projects
                if with_updates:
                    return rows, index_status_conn(conn), work_lane_updates.screens(conn, rows)
                return rows, index_status_conn(conn)
        if with_updates:
            return await self.read_feature(_op)
        return await (self.read if read else self.submit)(_op)

    async def work_lane_handoff(self, predecessor: str, successor: str, *, check_only=False, guard=None) -> list[dict[str, Any]]:
        """The predecessor's current open-lane binding follows the successor. `guard(conn)` can refuse the move."""
        def _op(conn):
            conn.execute("BEGIN IMMEDIATE")
            try:
                if guard is not None:
                    guard(conn)
                prev = _session_conn(conn, predecessor)
                succ = _session_conn(conn, successor)
                if not prev or not prev.get("session_generation") or not succ or not succ.get("session_generation"):
                    conn.commit()
                    return []
                from work_attendance import require_analysis_custody
                require_analysis_custody(conn, prev, succ)
                import thread_leads
                # Check before question transfer and again under the binding write lock.
                # Only the exact predecessor moves. Even a stale successor binding reserves its seat.
                thread_id = thread_leads.lead_thread_of(conn, predecessor)
                lead = _thread_lead(conn, thread_id, retained=True) if thread_id else None
                if lead and lead["generation"] == prev["session_generation"]:
                    other = thread_leads.lead_thread_of(conn, successor)
                    if other is not None and other != thread_id:
                        raise thread_leads.ThreadLeadError("thread_lead_successor_conflict")
                    thread_leads.require_ruled(conn, thread_id)
                    thread_leads.require_may_take_thread(conn, successor, succ["session_generation"])
                    validate_accountable_staffing_conn(conn, thread_id, successor, succ["session_generation"])
                if check_only:
                    conn.commit()
                    return []
                moved = []
                for lane in [dict(r) for r in conn.execute(
                        "SELECT * FROM v2_assistant_composite_lanes WHERE work_state IN ('active','paused','blocked') "
                        "AND accountable_thread_id IS NULL AND bound_stream_id=? AND bound_generation=?",
                        (predecessor, prev["session_generation"]))]:
                    require_work_lane_binding_conn(conn, lane["lane_id"], successor, succ["session_generation"])
                    if (not work_lane_lead_qualifies({**lane, "bound_stream_id": successor,
                                                     "bound_generation": succ["session_generation"]}, succ)
                            or fd_backend_conn(conn, successor, getattr(self, "lifecycle_front_desk", None))):
                        raise ValueError("work_lane_lead_ineligible")
                    stamp = _now()
                    source = f"lead_handoff:{lane['lane_id']}:{successor}:{succ['session_generation']}"
                    if conn.execute("SELECT 1 FROM v2_work_lane_events WHERE event_id=?", (source,)).fetchone():
                        continue
                    chat = {}
                    if lane.get("visible_chat_stream_id") == predecessor:
                        chat = {"visible_chat_stream_id": successor,
                                "visible_chat_generation": succ["session_generation"]}
                    sets = ", ".join(f"{k}=?" for k in chat)
                    conn.execute(
                        "UPDATE v2_assistant_composite_lanes SET bound_stream_id=?, bound_generation=?,"
                        " bound_backend_kind='lead', version=version+1, updated_at=?"
                        + (", " + sets if sets else "") + " WHERE lane_id=?",
                        (successor, succ["session_generation"], stamp, *chat.values(), lane["lane_id"]))
                    payload = {"from": {"stream_id": predecessor, "generation": lane.get("bound_generation")},
                               "to": {"stream_id": successor, "generation": succ["session_generation"]},
                               "visible_chat_followed": bool(chat)}
                    _insert_event(conn, event_id=source, lane=lane, operation="lead_handoff", source_id=source,
                                  actor=DAEMON_ACTOR, generation=None, prior=lane["work_state"],
                                  nxt=lane["work_state"], expected=lane["version"], payload=payload, stamp=stamp)
                    moved.append({"lane_id": lane["lane_id"], "event_id": source})
                sequence = thread_leads.follow_seat(conn, predecessor, prev["session_generation"],
                                                    successor, succ["session_generation"])
                if sequence and (mapped := open_accountable_lane_conn(conn, thread_id)) is not None:
                    moved.append({"lane_id": mapped["lane_id"], "event_id": f"thread-staffing:{mapped['lane_id']}:{sequence}"})
                conn.commit()
                return moved
            except BaseException:
                conn.rollback()
                raise
        if check_only:
            return await self.submit(_op)
        # Normal handoff holds the graph. Direct transfers also serialize
        # with the physical check-in input until Enter has settled.
        from thread_promise_notices import writer
        async with writer(self):
            return await self.submit(_op, settle_on_cancel=True)

    async def work_lane_history_readable(self, stream_id: str, generation: str | None,
                                         env_binding: dict[str, str] | None) -> bool:
        return await self.submit(lambda conn: visible_chat_readable_conn(conn, stream_id, generation, env_binding))

    async def work_lane_preview_conflicts(self, *, composite_stream_id: str,
                                          candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return await self.submit(lambda conn: [dict(candidate, member_conflicts=member_conflicts_conn(
            conn, composite_stream_id, candidate.get("members") or [], candidate.get("lane_id")))
            for candidate in candidates])

    async def work_lane_adopt_preview(self, *, composite_stream_id: str,
                                      env_binding: dict[str, str] | None) -> list[dict[str, Any]]:
        def _op(conn):
            return _adopt_preview_conn(conn, composite_stream_id, env_binding)
        return await self.submit(_op)

    async def reconcile_lane_lifecycle(self) -> dict[str, Any]:
        """Reconcile certain idle, working and completed lanes without changing explicit holds."""
        config, reader = getattr(self, "external_work_config", None), getattr(self, "lane_presence_reader", None)
        try:
            presence = _presence_snapshot(reader and (lambda: copy.deepcopy(reader())),
                                          getattr(self, "lane_capture_age_reader", None))
            due = None if presence is False else await self.read_feature(
                lambda conn: _lifecycle_would_change_conn(conn, config, presence))
        except Exception:  # noqa: BLE001 - unknown: the writer pass decides
            due = None
        if due is False:
            return {"completed": [], "settled": [], "reopened": [], "resumed": []}

        retired = []

        def _op(conn, *, allow_completion=True):
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = _reconcile_lane_lifecycle_conn(
                    conn, allow_completion=allow_completion, retired=retired, external_config=getattr(self, "external_work_config", None),
                    activity_reader=getattr(self, "lane_presence_reader", None),
                    capture_age_reader=getattr(self, "lane_capture_age_reader", None))
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
        from lane_publication import ordered
        result = await self.submit(ordered(self, _op, automatic=True))
        refresh = getattr(self, "lane_assignment_retired", None)
        if refresh:
            for stream, generation, old in retired:
                refresh(stream, generation, old)
        return result

    async def lane_id_for(self, adoption_key: str, composite_stream_id: str) -> str:
        """The lane id a new adopt of ``adoption_key`` would assign; writes nothing."""
        key = _text(adoption_key, 300, "work_lane_adoption_key_invalid", required=True)
        if not key.startswith(("spec:", "stream:", "request:")):
            raise ValueError("work_lane_adoption_key_invalid")
        return derive_lane_id(composite_stream_id, key)


def _insert_event(conn, *, event_id, lane, operation, source_id, actor, generation, prior, nxt,
                  expected, payload, stamp, digest=None, update_kind=None, update_id=None,
                  publication_event_id=None) -> None:
    conn.execute(
        """INSERT INTO v2_work_lane_events(event_id,lane_id,stream_id,operation,source_id,actor_stream_id,
           actor_generation,prior_state,next_state,expected_lane_version,payload_json,payload_digest,
           update_kind,update_id,publication_event_id,consumed_question_id,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (event_id, lane["lane_id"], lane["stream_id"], operation, source_id, actor, generation, prior, nxt,
         expected, _canonical(payload), digest or _digest(payload), update_kind, update_id,
         publication_event_id, None, stamp),
    )


def _publish_update_conn(conn, *, lane: dict[str, Any], kind: str, source_type: str, source_id: str,
                         summary: str, prior_state: str | None, actor: str, generation: str,
                         grouped_ids: list[str] | None, stamp: str,
                         finished_thread: str | None = None) -> tuple[str, int, dict[str, Any]]:
    update_id = f"lane-update:{lane['lane_id']}:{source_id}"
    source = {"type": source_type, "id": source_id}
    if grouped_ids:
        source["grouped_ids"] = list(grouped_ids)
    lane_update = {"update_id": update_id, "lane_id": lane["lane_id"], "kind": kind, "summary": summary,
                   "source": source, "state": lane.get("work_state"), "prior_state": prior_state,
                   "owner_kind": lane.get("owner_kind"), "title": lane.get("title"), "ts": stamp}
    if finished_thread:
        lane_update["thread_id"] = finished_thread
    canonical = {"composite_stream_id": lane["stream_id"], "publish_kind": "lane_update",
                 "message": summary, "lane_update": lane_update}
    # Freeze membership at publication. Filing may run after a lane has closed.
    if lane.get("accountable_thread_id"):
        canonical["thread_id"] = lane["accountable_thread_id"]
    event = {
        "stream_id": lane["stream_id"], "provider": "composite", "kind": "ASSIST_TEXT", "text": summary,
        "message_id": "publication:" + update_id, "reply_to_message_id": None, "reply_to_question_id": None,
        "publish_kind": "lane_update", "attachments": [], "timestamp": stamp,
        "raw": {"assistant_composite": {"published_by": {"stream_id": actor, "generation": generation}},
                "publish_kind": "lane_update", "dispatch_id": "", "actor_stream_id": actor,
                "lane_update": lane_update},
    }
    stored = _record_publication_conn(
        conn, stream_id=lane["stream_id"], publication_key=update_id, dispatch_id="",
        reply_to_message_id=None, reply_to_question_id=None, publish_kind="lane_update",
        attachment_ids=[], evidence_refs=[], canonical_payload=canonical, event=event,
    )
    if stored.get("duplicate"):
        raise ValueError("work_lane_update_duplicate")
    return update_id, int(stored["event_id"]), stored["event"]


def _require_qualifying_lead(lane: dict[str, Any], conn) -> None:
    if lane.get("accountable_thread_id"):
        if not lane_executor_conn(conn, lane):
            raise ValueError("work_lane_visible_lead_required")
        return
    lead = _session_conn(conn, lane["bound_stream_id"]) if lane.get("bound_stream_id") else None
    if not work_lane_lead_qualifies(lane, lead):
        raise ValueError("work_lane_visible_lead_required")


def _assigned_seats_conn(conn, spec_ids: list[str]) -> list[dict[str, str]]:
    """Open seats whose effective work assignment is one of these specs (same transaction)."""
    if not spec_ids:
        return []
    marks = ",".join("?" for _ in spec_ids)
    return [{"spec_id": r[0], "stream_id": f"{r[1]}:{r[2]}"} for r in conn.execute(
        "SELECT COALESCE(assigned_spec_id, spec_id), host, session_name FROM sessions WHERE status='open' AND ("
        f"assigned_spec_id IN ({marks}) OR (assigned_spec_id IS NULL AND spec_id IN ({marks})"
        " AND json_valid(spec_ids) AND json_array_length(spec_ids)=1)) ORDER BY host, session_name",
        (*spec_ids, *spec_ids))]


_ACTIVITY_READ_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RuntimeError)

def _activity_packets_conn(conn, config):
    """Read authority separately from the inventory's empty disabled projection."""
    from store_external_work import current_packets_conn
    if config is None or getattr(config, "status", None) == "disabled":
        return {"label": "", "packets": []}, True
    if getattr(config, "status", None) != "enabled" or not getattr(config, "watch_id", None):
        return {"label": "", "packets": []}, False
    try:
        result = current_packets_conn(conn, config=config)
        packets = result["packets"]
        if (not isinstance(packets, list) or any(not isinstance(row, dict)
                or not isinstance(row.get("tag"), str) or not row["tag"] or row.get("state") not in {"queued", "working", "review"}
                or not isinstance(row.get("spec_id"), str) or not row["spec_id"] for row in packets)):
            raise ValueError("invalid external packet snapshot")
        return result, True
    except _ACTIVITY_READ_ERRORS:
        return {"label": "", "packets": []}, False


def _presence_snapshot(reader, capture_age_reader=None):
    """Observed rows by stream, the clock and the capture age limit, or False when unavailable."""
    try:
        from presence import PresenceConfig
        from reconciler import ReconcileConfig
        observed = reader() if reader else None
        if not isinstance(observed, (list, tuple)):
            raise ValueError("activity presence unavailable")
        rows = {}
        for row in observed:
            if not isinstance(row, dict) or not isinstance(row.get("stream_id"), str):
                raise ValueError("invalid activity presence")
            identity = row["stream_id"]
            if identity in rows:
                raise ValueError("duplicate activity presence")
            rows[identity] = row
        if capture_age_reader is not None:
            max_age = capture_age_reader(observed)
        else:
            max_age = PresenceConfig.from_env().capture_rotation_age_s(
                sum(row.get("provider") != "composite" for row in observed),
                ReconcileConfig.from_env().interval_s)
        return rows, time.time(), max_age
    except _ACTIVITY_READ_ERRORS:
        return False


class _LaneActivitySnapshot:
    """Read each source once in the caller's current Store transaction."""

    def __init__(self, conn, reader, capture_age_reader=None, presence=None):
        self.conn = conn
        self.reader = reader
        self.capture_age_reader = capture_age_reader
        self.assignments = {}
        self.claims = None
        self.presence = presence

    def seats(self):
        if not hasattr(self, "_seats"):
            from work_activity import focus_rows
            from work_attendance import attendance_desk_conn
            snapshot = getattr(self, "snapshot", None) or effective_membership_ids_conn(self.conn)
            self._seats = focus_rows(self.conn, snapshot, attendance_desk_conn(self.conn))
        return self._seats

    def _assignments(self, *, automatic):
        from store_specs import effective_assignment
        if automatic not in self.assignments:
            from work_activity import draining
            guards = {} if automatic else draining(self.conn)
            grouped = {}
            for row in self.seats().values():
                focus = row["_focus"]
                keys = set()
                if automatic and focus:
                    keys.update([focus.item] if focus.item else focus.possible)
                if not automatic and row["provider"] != "composite":
                    # Keep execution fences even while terminal cleanup is running.
                    keys.add(effective_assignment(row))
                    keys.update(guards.get(row["session_generation"], ()))
                    keys.discard(None)
                for key in keys:
                    grouped.setdefault(key, []).append(row)
            self.assignments[automatic] = grouped
        return self.assignments[automatic]

    def _presence(self):
        if self.presence is None:
            # False is kept: a failed reader is not retried for another lane in this snapshot.
            self.presence = _presence_snapshot(self.reader, self.capture_age_reader)
        if self.presence is False:
            raise ValueError("activity presence unavailable")
        return self.presence

    def work(self, lane, *, automatic=False, drain=False):
        from work_attendance import WORKING_STATUSES

        # Placement may be retained from a last-good epic after a newer
        # source scan fails (even when the charter itself is fresh).
        if (not lane.get("_work_index_available") or any(
                goal.get("quality") != "fresh" for goal in (lane.get("_goals") or {}).values()) or any(
                (m.get("observation") or {}).get("error") == "work_goal_reference_unresolved"
                or ((automatic or m.get("goal_id") is not None)
                    and (m.get("observation") or {}).get("quality") != "fresh")
                for m in lane.get("_members") or [])):
            return False, (), (), "membership"
        if not lane.get("_activity_external_known"):
            return False, (), (), "external_work"
        members = {row["spec_id"] for row in lane["_members"]}
        working_members = ({row["spec_id"] for row in lane["_members"] if row.get("status") in WORKING_STATUSES}
                           if automatic else members)
        packets = [row for row in lane["_external_packets"]["packets"] if row["spec_id"] in members]
        blocking = {"working", "queued"} if drain else {"working"}
        working_specs = {row["spec_id"] for row in packets if row["state"] in blocking}
        has_seats = False
        missing_capture = local_work = False
        try:
            if drain:
                from lane_execution import pending_specs
                if self.claims is None:
                    self.claims = pending_specs(self.conn)
                working_specs.update(members & self.claims)
            assignments = self._assignments(automatic=automatic)
            for identity in sorted(working_members):
                for row in assignments.get(identity, ()):
                    generation = row["session_generation"]
                    if not generation:
                        return False, (), (), "assignment_generation"
                    disconnected = (row["pane_status"] == "pane_dead" or row["offline_since_ts"] is not None
                                    or row["presumed_dead_at"])
                    try:
                        live, now, max_age = self._presence()
                    except _ACTIVITY_READ_ERRORS:
                        if disconnected:
                            continue
                        return False, (), (), "presence"
                    observed = live.get(row["stream_id"])
                    if automatic:
                        # A dead pane for this generation is conclusive even if its last capture was busy.
                        if (observed and observed.get("session_generation") == generation
                                and observed.get("pane_status") == "pane_dead"):
                            continue
                        from work_activity import observed_work
                        busy = observed_work(row, observed, now, max_age)
                        if busy is None:
                            missing_capture = True
                            continue
                        focus = row["_focus"]
                        if not focus.item and focus.lane != lane["lane_id"]:
                            # An ambiguous worker can prevent a false pause, never wake a lane.
                            has_seats |= busy
                            continue
                        has_seats |= busy or bool(focus.item and row.get("assigned_spec_id"))
                        if busy:
                            local_work = True
                            working_specs.add(identity)
                        continue
                    if not observed or observed.get("session_generation") != generation:
                        if disconnected:
                            continue
                        return False, (), (), "presence"
                    if observed.get("pane_status") == "pane_dead" or (
                            observed.get("online") is not True and (disconnected
                                or observed.get("offline_since_ts") is not None or observed.get("presumed_dead_at"))):
                        continue
                    stamp = observed.get("capture_observed_at")
                    if (observed.get("capture_generation") != generation
                            or observed.get("capture_liveness") != "idle"
                            or type(stamp) not in (int, float) or not 0 <= now - stamp <= max_age
                            or type(observed.get("working")) is not bool):
                        return False, (), (), "presence"
                    has_seats = True
                    if seat_working(observed, descendants=False):
                        working_specs.add(identity)
        except _ACTIVITY_READ_ERRORS:
            return False, (), (), "assignment_or_presence"
        working_packets = tuple(sorted(row["tag"] for row in packets if row["state"] in blocking))
        # One verified agent suffices. Preserve the external-only rule when local inputs are missing.
        if missing_capture and not local_work:
            return False, (), (), "presence"
        return bool(has_seats or packets), tuple(sorted(working_specs)), working_packets, None


def _has_work_seat_conn(conn, lane: dict[str, Any]) -> bool:
    members = lane.get("_members")
    if members is None:
        enriched = next(iter(work_lane_rows_conn(conn, include_done=True, lane_id=lane["lane_id"])), None)
        members = enriched.get("_members", []) if enriched else []
    ids = [m["spec_id"] for m in members if m.get("status") not in ("completed", "deprecated")]
    for assigned in _assigned_seats_conn(conn, ids):
        row = _session_conn(conn, assigned["stream_id"])
        if row and seat_live(row) and not (_is_composite(row) or _protected(row) or row.get("_fd_backend")) and row.get("role") != "planner":
            return True
    return False


def _require_lead_or_work_seat(lane, conn):
    if not _has_work_seat_conn(conn, lane) and not _has_external_work(lane):
        _require_qualifying_lead(lane, conn)


def _has_external_work(lane):
    ids = {m["spec_id"] for m in lane.get("_members") or []}
    return any(row["spec_id"] in ids for row in (lane.get("_external_packets") or {}).get("packets", []))


def _lane_work_status_conn(conn, lane_id: str) -> str:
    """'finished' | 'unfinished' | 'uncertain' for one enriched lane row."""
    row = next(iter(work_lane_rows_conn(conn, include_done=True, lane_id=lane_id)), None)
    if row is None:
        return "uncertain"
    return lane_work_status(row.get("_goals") or {}, row.get("_members") or [],
                            bool(row.get("_work_index_available")))


def _replace_members_conn(conn, lane, payload):
    if set(payload) - {"members", "no_spec_reason", "reason"} or "members" not in payload:
        raise ValueError("work_lane_payload_invalid")
    snapshot = effective_membership_ids_conn(conn)
    prior_members = effective_member_ids(conn, lane, snapshot)
    derived = {identity for identity, target in snapshot["assigned"].items() if target == lane["lane_id"]}
    members, reason = validate_members(payload["members"], payload.get("no_spec_reason"), derived=bool(derived))
    if not derived.issubset(members):
        raise ValueError("work_lane_members_source_epic_required: keep goal-derived work or change its source epic")
    legacy = [identity for identity in members if identity not in derived]
    removal_reason = _text(payload.get("reason"), UPDATE_TEXT_MAX, "work_lane_payload_invalid")
    in_use = _assigned_seats_conn(conn, [identity for identity in prior_members if identity not in members])
    if members == prior_members and reason == lane.get("no_spec_reason"):
        raise ValueError("work_lane_members_unchanged")
    event_payload = {"members": members, "no_spec_reason": reason}
    if in_use:
        # Removing a live assignment is explicit, never silent (A7).
        if not removal_reason:
            raise WorkLaneMemberInUse(in_use)
        event_payload.update(reason=removal_reason, assigned_seats=in_use)
    return legacy, event_payload, members != prior_members


def _apply_conn(conn, *, stream_id, request_id, operation, lane_id, expected, payload, actor, generation,
                binding_name, env_binding, digest, legacy_digest, fault, resolved_append=None, finished_thread=None,
                activity_reader=None, capture_age_reader=None, external_config=None) -> dict[str, Any]:
    from store_assistant_binding import _binding_conn
    binding = _binding_conn(conn, env_binding or {}, name=binding_name, include_target=False)
    if (not actor or not generation or binding.get("stream_id") != actor
            or binding.get("generation") != generation):
        raise ValueError("work_lane_actor_unverified")
    try:
        _assistant_actor_conn(conn, actor, generation)
    except ValueError as exc:
        raise ValueError("work_lane_actor_unverified") from exc
    receipt = conn.execute("SELECT * FROM v2_work_slice_events WHERE event_id=?", (request_id,)).fetchone()
    if receipt is not None:
        if operation != "slice" or receipt["payload_digest"] != digest:
            raise ValueError("work_lane_idempotency_conflict")
        return {"duplicate": True, "event": dict(_event_out(receipt), operation="slice"),
                "lane": lane_row_conn(conn, receipt["lane_id"]), "update": None}
    prior = conn.execute("SELECT * FROM v2_work_lane_events WHERE event_id=?", (request_id,)).fetchone()
    if prior is not None:
        if prior["payload_digest"] not in (digest, legacy_digest):
            raise ValueError("work_lane_idempotency_conflict")
        event = _event_out(prior)
        lane = lane_row_conn(conn, prior["lane_id"])
        return {"duplicate": True, "event": event, "lane": lane,
                "update": ({"update_id": event["update_id"], "event_id": event["publication_event_id"]}
                           if event.get("update_id") else None)}
    stamp = _now()
    if operation == "adopt":
        lane, prior_state, update = _adopt_conn(conn, stream_id=stream_id, request_id=request_id,
                                                payload=payload, actor=actor, generation=generation,
                                                env_binding=env_binding, stamp=stamp, expected=expected)
        source_id = request_id
        event_payload = payload
    else:
        lane = lane_row_conn(conn, lane_id)
        if lane is None or lane["stream_id"] != stream_id or lane.get("work_state") is None:
            raise ValueError("work_lane_not_found")
        needs_activity = operation == "set_state" and payload.get("to") in ("paused", "done")
        if operation == "set_state":
            try:
                enriched = next(iter(work_lane_rows_conn(conn, include_done=True, lane_id=lane_id,
                    external_config=external_config, activity_inputs=needs_activity)), None)
            except _ACTIVITY_READ_ERRORS:
                if needs_activity:
                    raise WorkLanePauseRefused(retryable=True, source="membership_or_assignment") from None
                raise
            if enriched:
                lane.update({key: enriched[key] for key in ("_members", "_goals", "_work_index_available",
                            "_external_packets", "_has_work_seat", "_has_external_work", "_activity_external_known")})
        if operation == "update" and str(payload.get("source_id")).startswith("thread-finish:"):
            # One finish makes one card, whoever records it second.
            row = conn.execute("SELECT * FROM v2_work_lane_events WHERE lane_id=? AND source_id=?",
                               (lane["lane_id"], payload["source_id"])).fetchone()
            if row is not None:
                event = _event_out(row)
                return {"duplicate": True, "event": event, "lane": lane,
                        "update": {"update_id": event["update_id"], "event_id": event["publication_event_id"]}}
        _guard_open_members_conn(conn, lane, operation, payload)
        if expected != int(lane["version"]):
            raise ValueError("assistant_lane_version_conflict")
        prior_state = lane["work_state"]
        source_id = request_id
        event_payload = payload
        update = None
        changes: dict[str, Any] = {}
        if operation == "slice":
            if prior_state == "done":
                raise ValueError("work_lane_closed")
            event_payload = work_lane_slices.apply(conn, lane_id, payload, TITLE_MAX)
        elif operation == "set_state":
            allowed = {"to", "blocker", "outcome", "resolution", "reason", "next_action", "parked",
                       "accountable_thread_id"}
            if set(payload) - allowed or payload.get("to") not in WORK_STATES:
                raise ValueError("work_lane_payload_invalid")
            to = payload["to"]
            if "accountable_thread_id" in payload and (prior_state != "done" or to not in OPEN_WORK_STATES):
                raise ValueError("work_lane_payload_invalid")
            if to in OPEN_WORK_STATES:
                if prior_state == "done" or not lane.get("accountable_thread_id"):
                    changes.update(_ownership_changes(conn, lane, payload, operation="set_state"))
                else:
                    _accountable_thread(conn, lane, lane["accountable_thread_id"])
            if prior_state == "done" and changes.get("accountable_thread_id"):
                member_conflicts_conn(conn, lane["stream_id"], lane["members"], lane_id, refuse=True)
            parking = _parking_reason(payload)
            if prior_state == "done" and to in OPEN_WORK_STATES and parking is None:
                reopen_status = _lane_work_status_conn(conn, lane["lane_id"])
                if reopen_status == "finished":
                    raise ValueError("work_lane_goal_required")
                if reopen_status == "uncertain":
                    raise ValueError("work_lane_goal_unresolved")
            was_parked = prior_state == "paused" and bool(lane.get("parked_at"))
            park_changed = to == "paused" and was_parked != (parking is not None)
            if to == prior_state and not park_changed:
                raise ValueError("work_lane_state_unchanged")
            _text(parking if parking is not None else payload.get("reason"), UPDATE_TEXT_MAX,
                  "work_lane_reason_required", required=True)
            if to == "paused" and parking is None:
                _text(payload.get("next_action"), UPDATE_TEXT_MAX, "work_lane_next_action_required", required=True)
                _, specs, packets, unavailable = _LaneActivitySnapshot(conn, activity_reader, capture_age_reader).work(lane)
                if unavailable:
                    raise WorkLanePauseRefused(retryable=True, source=unavailable)
                if specs:
                    raise WorkLanePauseRefused(retryable=False, specs=specs, packets=packets)
            if parking is not None:
                require_drained(conn, lane, activity_reader, capture_age_reader)
            changes.update(parked_at=stamp if parking is not None else None, parked_reason=parking)
            changes["work_state"] = to
            changes["work_state_reason"] = "reopened" if prior_state == "done" else "fd"
            if prior_state == "done" and to in OPEN_WORK_STATES:
                if not changes.get("accountable_thread_id"):
                    binding_changes, other = reopen_lead_changes(conn, lane)
                    changes.update(binding_changes)
                    if other:
                        event_payload = dict(event_payload, lead_cleared_for_lane=other)
            if to == "active":
                _require_lead_or_work_seat({**lane, **changes}, conn)
                if lane.get("bound_stream_id") == actor:
                    raise ValueError("work_lane_lead_ineligible")
            if to == "blocked":
                _text(payload.get("next_action"), UPDATE_TEXT_MAX, "work_lane_next_action_required", required=True)
            if prior_state == "blocked" and to == "active":
                _text(payload.get("resolution"), UPDATE_TEXT_MAX, "work_lane_resolution_required", required=True)
            if to == "blocked":
                blocker = _text(payload.get("blocker"), UPDATE_TEXT_MAX, "work_lane_blocker_required",
                                required=True)
                changes["blocker"] = blocker
                update = ("lane_blocked", "transition", blocker)
            else:
                changes["blocker"] = None
            if to == "done":
                require_lane_thread_drained(conn, lane)
                outcome = _text(payload.get("outcome"), UPDATE_TEXT_MAX, "work_lane_outcome_required",
                                required=True)
                require_drained(conn, lane, activity_reader, capture_age_reader)
                changes.update(done_at=stamp, work_state_reason="fd")
                update = ("lane_completed", "transition", outcome)
            elif prior_state == "blocked" and to in ("active", "paused"):
                resolution = _text(payload.get("resolution"), UPDATE_TEXT_MAX, "work_lane_payload_invalid")
                update = ("lane_unblocked", "transition",
                          resolution or f"Blocker cleared: {lane.get('blocker') or ''}"[:UPDATE_TEXT_MAX])
            if prior_state == "blocked":
                event_payload = dict(event_payload, cleared_blocker=lane.get("blocker"))
            if prior_state == "done":
                update = None  # D6: reopen emits no update, whatever the reopened state
        elif operation == "set_lead":
            if set(payload) - {"lead", "visible_chat"} or "lead" not in payload:
                raise ValueError("work_lane_payload_invalid")
            lead = payload["lead"]
            if lane.get("accountable_thread_id") and lead is None and _thread_lead(
                    conn, lane["accountable_thread_id"], retained=True):
                raise ValueError("work_lane_accountable_lead_conflict")
            if lead is None:
                changes.update(bound_stream_id=None, bound_generation=None, bound_backend_kind=None)
            else:
                if not isinstance(lead, dict) or set(lead) != {"stream_id", "generation"}:
                    raise ValueError("work_lane_payload_invalid")
                if lead["stream_id"] == actor:
                    raise ValueError("work_lane_lead_ineligible")
                require_work_lane_binding_conn(conn, lane["lane_id"], str(lead["stream_id"]), lead["generation"],
                                               open_lane=prior_state in OPEN_WORK_STATES)
                changes.update(bound_stream_id=lead["stream_id"], bound_generation=lead["generation"],
                               bound_backend_kind="lead")
            if prior_state == "active" and lead is not None:
                _require_qualifying_lead({**lane, **changes}, conn)
            if "visible_chat" in payload:
                chat, chat_gen = _validate_chat_pointer_conn(conn, stream_id, payload["visible_chat"], env_binding)
                changes.update(visible_chat_stream_id=chat, visible_chat_generation=chat_gen)
            event_payload = dict(payload, prior_lead={"stream_id": lane.get("bound_stream_id"),
                                                      "generation": lane.get("bound_generation")})
        elif operation == "set_chat":
            if set(payload) != {"visible_chat"}:
                raise ValueError("work_lane_payload_invalid")
            chat, chat_gen = _validate_chat_pointer_conn(conn, stream_id, payload["visible_chat"], env_binding)
            changes.update(visible_chat_stream_id=chat, visible_chat_generation=chat_gen)
        elif operation == "set_text":
            if not payload or set(payload) - {"title", "summary", "icon"}:
                raise ValueError("work_lane_payload_invalid")
            if "title" in payload:
                changes["title"] = validate_title(payload["title"], current=lane.get("title"))
            if "summary" in payload:
                changes["summary"] = _text(payload["summary"], SUMMARY_MAX, "work_lane_payload_invalid") or ""
            # Checked on every text write, so none leaves a lane without a symbol.
            icon = require_icon(payload["icon"] if "icon" in payload else lane.get("icon"),
                                changes.get("title", lane.get("title")))
            if "icon" in payload:
                changes["icon"] = icon
        elif operation == "set_members":
            if "append_member" in payload:
                if set(payload) != {"append_member"}:
                    raise ValueError("work_lane_payload_invalid")
                target = payload["append_member"]
                validate_members([target], None)
                snapshot = effective_membership_ids_conn(conn)
                if target in effective_member_ids(conn, lane, snapshot):
                    raise ValueError("work_lane_members_unchanged")
                if target != resolved_append:
                    raise ValueError("work_lane_member_unresolved")
                legacy = [*member_ids(lane), target]
                event_payload = {"no_spec_reason": None}
                membership_changed = True
            else:
                legacy, event_payload, membership_changed = _replace_members_conn(conn, lane, payload)
            if prior_state == "done" and set(legacy).difference(member_ids(lane)):
                from sessions import VerbError
                raise VerbError("work_lane_closed", f"{lane_id} is Closed. Reopen into Parked or choose an open lane.")
            changes.update(members_json=_canonical(legacy), no_spec_reason=event_payload["no_spec_reason"])
            if membership_changed:
                conn.execute("UPDATE v2_work_lane_episodes SET cleared_at=? "
                             "WHERE lane_id=? AND kind='completed' AND cleared_at IS NULL",
                             (stamp, lane["lane_id"]))
        elif operation == "update":
            if set(payload) - {"kind", "source_id", "summary", "grouped_source_ids", "goal_id"} \
                    or payload.get("kind") not in ("major_decision", "milestone"):
                raise ValueError("work_lane_payload_invalid")
            source_id = _text(payload.get("source_id"), 200, "work_lane_payload_invalid", required=True)
            summary = _text(payload.get("summary"), UPDATE_TEXT_MAX, "work_lane_payload_invalid", required=True)
            if "goal_id" in payload:
                goal = payload["goal_id"]
                if not isinstance(goal, str) or work_lane_updates.goals(conn).get(goal, {}).get("lane_id") != lane_id:
                    raise ValueError("work_lanes_invalid")
                event_payload = {k: v for k, v in payload.items() if k != "goal_id"}
            grouped = payload.get("grouped_source_ids")
            if grouped is not None and (not isinstance(grouped, list)
                                        or not all(isinstance(g, str) and g for g in grouped)):
                raise ValueError("work_lane_payload_invalid")
            if conn.execute("SELECT 1 FROM v2_work_lane_events WHERE lane_id=? AND source_id=?",
                            (lane["lane_id"], source_id)).fetchone():
                raise ValueError("work_lane_update_duplicate")
            update = (payload["kind"], "decision" if payload["kind"] == "major_decision" else "milestone",
                      summary, grouped)
        elif operation == "bind_thread":
            if set(payload) != {"accountable_thread_id"} or prior_state not in OPEN_WORK_STATES:
                raise ValueError("work_lane_payload_invalid")
            changes.update(_ownership_changes(conn, lane, payload, operation=operation))
        changes["version"] = int(lane["version"]) + 1
        if operation != "slice":
            changes["updated_at"] = stamp
        sets = ", ".join(f"{k}=?" for k in changes)
        cur = conn.execute(f"UPDATE v2_assistant_composite_lanes SET {sets} WHERE lane_id=? AND version=?",
                           (*changes.values(), lane["lane_id"], lane["version"]))
        if cur.rowcount != 1:
            raise ValueError("assistant_lane_version_conflict")
        lane = lane_row_conn(conn, lane["lane_id"])
        if operation == "set_members" and "append_member" in payload:
            event_payload["members"] = lane["members"]
    if operation == "adopt" or (operation == "set_state" and
            (prior_state == "done") != (lane["work_state"] == "done")):
        if operation == "adopt" or lane["work_state"] != "done":
            enter_open_conn(conn, lane["lane_id"])
            prepare_hues_conn(conn, [lane["lane_id"]])
        repair_hues_conn(conn)
        lane = lane_row_conn(conn, lane["lane_id"])
    if fault is not None:
        fault(operation)
    if operation == "slice":
        conn.execute("INSERT INTO v2_work_slice_events(event_id,lane_id,actor_stream_id,actor_generation,"
                     "expected_lane_version,payload_json,payload_digest,created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (request_id, lane_id, actor, generation, expected, _canonical(event_payload), digest, stamp))
        receipt = conn.execute("SELECT * FROM v2_work_slice_events WHERE event_id=?", (request_id,)).fetchone()
        return {"duplicate": False, "event": dict(_event_out(receipt), operation="slice"),
                "lane": lane, "update": None}
    update_ref = None
    update_kind = update_id = publication_event_id = None
    published = None
    if update is not None:
        kind, source_type, summary = update[0], update[1], update[2]
        grouped = update[3] if len(update) > 3 else None
        update_id, publication_event_id, published = _publish_update_conn(
            conn, lane=lane, kind=kind, source_type=source_type, source_id=source_id, summary=summary,
            prior_state=prior_state, actor=actor, generation=generation, grouped_ids=grouped, stamp=stamp,
            finished_thread=finished_thread)
        work_lane_updates.append(conn, update_id, lane["lane_id"],
                                 payload.get("goal_id") if operation == "update" else None, kind, summary, stamp,
                                 thread=finished_thread)
        update_kind = kind
        conn.execute("UPDATE v2_assistant_composite_lanes SET last_update_id=? WHERE lane_id=?",
                     (update_id, lane["lane_id"]))
        lane["last_update_id"] = update_id
        update_ref = {"update_id": update_id, "event_id": publication_event_id}
    _insert_event(conn, event_id=request_id, lane=lane, operation="set_owner" if operation == "bind_thread" else operation,
                  source_id=source_id,
                  actor=actor, generation=generation, prior=prior_state, nxt=lane.get("work_state"),
                  expected=expected, payload=event_payload, stamp=stamp, digest=digest,
                  update_kind=update_kind, update_id=update_id, publication_event_id=publication_event_id)
    event = _event_out(conn.execute("SELECT * FROM v2_work_lane_events WHERE event_id=?",
                                    (request_id,)).fetchone())
    return {"duplicate": False, "event": event, "lane": lane, "update": update_ref,
            "publication": published}


def _adopt_conn(conn, *, stream_id, request_id, payload, actor, generation, env_binding, stamp, expected):
    allowed = {"adoption_key", "title", "summary", "owner_kind", "work_state", "blocker", "lead",
               "visible_chat", "lane_id", "emit_started", "evidence", "members", "no_spec_reason", "goals",
               "accountable_thread_id", "icon"}
    if set(payload) - allowed:
        raise ValueError("work_lane_payload_invalid")
    key = _text(payload.get("adoption_key"), 300, "work_lane_adoption_key_invalid", required=True)
    if not key.startswith(("spec:", "stream:", "request:")):
        raise ValueError("work_lane_adoption_key_invalid")
    if conn.execute("SELECT 1 FROM v2_assistant_composite_lanes WHERE adoption_key=?", (key,)).fetchone():
        raise ValueError("work_lane_adoption_key_exists")
    title = validate_title(payload.get("title"))
    if conn.execute("SELECT 1 FROM v2_assistant_composite_lanes WHERE title=? "
                    "AND work_state IN ('active','paused','blocked')", (title,)).fetchone():
        raise ValueError("work_lane_title_conflict")
    icon = require_icon(payload.get("icon"), title)
    summary = _text(payload.get("summary"), SUMMARY_MAX, "work_lane_payload_invalid") or ""
    owner = payload.get("owner_kind", "fd")
    if owner not in OWNER_KINDS:
        raise ValueError("work_lane_payload_invalid")
    state = payload.get("work_state")
    if state not in OPEN_WORK_STATES:
        raise ValueError("work_lane_payload_invalid")
    blocker = None
    if state == "blocked":
        blocker = _text(payload.get("blocker"), UPDATE_TEXT_MAX, "work_lane_blocker_required", required=True)
    if "visible_chat" not in payload:
        raise ValueError("work_lane_visible_chat_invalid")
    chat, chat_gen = _validate_chat_pointer_conn(conn, stream_id, payload["visible_chat"], env_binding)
    lead = payload.get("lead")
    bound = (None, None, None)
    if lead is not None:
        if not isinstance(lead, dict) or set(lead) != {"stream_id", "generation"}:
            raise ValueError("work_lane_payload_invalid")
        if lead["stream_id"] == actor:
            raise ValueError("work_lane_lead_ineligible")
        bound = (lead["stream_id"], lead["generation"], "lead")
    emit = payload.get("emit_started", False)
    if not isinstance(emit, bool):
        raise ValueError("work_lane_payload_invalid")
    target_id = payload.get("lane_id")
    # The lane id the charter must name: the existing routing row for a promotion,
    # the derived id for a new lane. Both are checked before any write.
    target_lane_id = str(target_id) if target_id is not None else derive_lane_id(stream_id, key)
    goals = _validate_goal_ids(payload)
    _require_pending_goals_conn(conn, goals, target_lane_id)
    # Valid observed goals justify a lane, so goals-only adoption needs no members
    # and no no_spec_reason (spec Creation 1.6); missing goals already refused above.
    members, reason = validate_members(payload.get("members", []), payload.get("no_spec_reason"),
                                       allow_empty_without_reason=True)
    columns = {"work_state": state, "work_state_reason": "fd", "blocker": blocker, "owner_kind": owner,
               "title": title, "icon": icon, "visible_chat_stream_id": chat, "visible_chat_generation": chat_gen,
               "adoption_key": key, "first_admitted_at": stamp, "updated_at": stamp,
               "members_json": _canonical(members), "no_spec_reason": reason}
    if bound[0] is not None or target_id is None:
        columns.update(bound_stream_id=bound[0], bound_generation=bound[1], bound_backend_kind=bound[2])
    if target_id is not None:
        existing = lane_row_conn(conn, str(target_id))
        if existing is None or existing["stream_id"] != stream_id or existing.get("work_state") is not None:
            raise ValueError("work_lane_adopt_target_invalid")
        promoted = {**existing, **columns}
        ownership = _ownership_changes(conn, promoted, payload, operation="adopt")
        if ownership:
            if expected != existing["version"]:
                raise ValueError("assistant_lane_version_conflict")
            if _bound_pair(existing)[0] and _bound_pair(existing) != _bound_pair(promoted):
                raise ValueError("work_lane_accountable_lead_conflict")
        columns.update(ownership)
        promoted.update(ownership)
        if promoted.get("bound_stream_id"):
            if promoted.get("bound_backend_kind") != "lead":
                raise ValueError("work_lane_lead_ineligible")
            require_work_lane_binding_conn(conn, target_lane_id, promoted["bound_stream_id"], promoted["bound_generation"])
        if state == "active":
            _require_qualifying_lead(promoted, conn)
        member_conflicts_conn(conn, stream_id, members, existing["lane_id"], refuse=True)
        if summary:
            columns["summary"] = summary
        columns["version"] = int(existing["version"]) + 1
        sets = ", ".join(f"{k}=?" for k in columns)
        conn.execute(f"UPDATE v2_assistant_composite_lanes SET {sets} WHERE lane_id=?",
                     (*columns.values(), existing["lane_id"]))
        lane_id = existing["lane_id"]
    else:
        columns.update(_ownership_changes(conn, {**columns, "lane_id": target_lane_id, "stream_id": stream_id},
                                          payload, operation="adopt"))
        if bound[0]:
            require_work_lane_binding_conn(conn, target_lane_id, bound[0], bound[1])
        if state == "active":
            _require_qualifying_lead({**columns, "lane_id": target_lane_id, "stream_id": stream_id}, conn)
        member_conflicts_conn(conn, stream_id, members, refuse=True)
        lane_id = target_lane_id
        columns.update(lane_id=lane_id, stream_id=stream_id, phase="discussion", summary=summary,
                       version=1, created_at=stamp)
        names = ",".join(columns)
        conn.execute(f"INSERT INTO v2_assistant_composite_lanes({names}) VALUES ({','.join('?' for _ in columns)})",
                     tuple(columns.values()))
    # Accept the named charters for this lane inside the one adopt transaction,
    # so `work-lane show` returns the goals from the moment the lane exists.
    _accept_goals_conn(conn, goals, lane_id, stamp)
    lane = lane_row_conn(conn, lane_id)
    if state == "active":
        _require_qualifying_lead(lane, conn)
    update = None
    if emit:
        goal = summary.split("\n", 1)[0] if summary else ""
        update = ("lane_started", "adoption", (title + (f" — {goal}" if goal else ""))[:UPDATE_TEXT_MAX])
    return lane, None, update


def _adopt_preview_conn(conn, composite_stream_id: str, env_binding) -> list[dict[str, Any]]:
    from store_specs import _hydrate_spec_row
    bindings = _binding_streams_conn(conn, env_binding)
    adopted_streams = {r[0] for r in conn.execute(
        "SELECT adoption_key FROM v2_assistant_composite_lanes WHERE adoption_key IS NOT NULL")}
    out: list[dict[str, Any]] = []
    for raw in conn.execute(
            "SELECT s.*, g.generation AS session_generation FROM sessions s "
            "LEFT JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name "
            "WHERE s.status='open' ORDER BY s.created_at, s.host, s.session_name"):
        row = _hydrate_spec_row(dict(raw))
        sid = f"{row['host']}:{row['session_name']}"
        row["stream_id"] = sid
        if (row.get("visibility") or "default") not in ("default", "visible") or _is_composite(row) \
                or _protected(row) or sid in bindings:
            continue
        try:
            spec_ids = row.get("spec_ids") or []
        except ValueError:
            spec_ids = []
        if not (row.get("role") in ("lead", "nexus") or (not row.get("parent_stream_id") and spec_ids)):
            continue
        key = f"stream:{sid}"
        if key in adopted_streams:
            continue
        lane = {"bound_stream_id": sid, "bound_generation": row.get("session_generation")}
        try:
            provenance = row.get("spec_binding_provenance") or []
        except ValueError:
            provenance = []
        out.append({
            "adoption_key": key, "title": _readable_title(row.get("title") or row.get("objective"), sid),
            # Display-only: the id a new-lane adopt would assign. `adopt --apply`
            # never sends it, and a new-lane entry carries no `lane_id`.
            "new_lane_id": derive_lane_id(composite_stream_id, key),
            "lead": {"stream_id": sid, "generation": row.get("session_generation")},
            "visible_chat": {"stream_id": sid, "generation": row.get("session_generation")},
            "owner_kind": None,
            "members": row.get("qualified_spec_ids") or [],
            "member_sources": provenance,
            "no_spec_reason": None,
            "work_state": "active" if work_lane_lead_qualifies(lane, row) else "paused",
            "evidence": {
                "parent_stream_id": row.get("parent_stream_id"), "role": row.get("role"),
                "role_source": row.get("role_source"),
                "granting_principals": [p.get("granting_principal") for p in provenance if isinstance(p, dict)],
                "opened_by_host_id": row.get("opened_by_host_id"),
                "handoff_from_stream_id": row.get("handoff_from_stream_id"),
                "admit_route": False, "spec_ids": spec_ids,
            },
        })
    for raw in conn.execute(
            "SELECT * FROM v2_assistant_composite_lanes WHERE stream_id=? AND work_state IS NULL "
            "AND phase IN ('discussion','execution','waiting') ORDER BY created_at, lane_id",
            (composite_stream_id,)):
        lane = dict(raw)
        lead_row = _session_conn(conn, lane["bound_stream_id"]) if lane.get("bound_stream_id") else None
        qualified = _hydrate_spec_row(lead_row) if lead_row else {}
        admit = conn.execute(
            "SELECT payload_json FROM v2_assistant_composite_operations WHERE lane_id=? AND operation='lane.admit' "
            "ORDER BY created_at LIMIT 1", (lane["lane_id"],)).fetchone()
        has_admit = admit is not None
        try:
            request_message_id = json.loads(admit[0]).get("request_message_id") if admit else None
        except (ValueError, AttributeError):
            request_message_id = None
        out.append({
            # One request may admit several lanes; the lane id keeps each key unique
            # under the UNIQUE adoption_key index (prefix stays `request:` for the apply validator).
            "adoption_key": (f"request:{request_message_id}:{lane['lane_id']}" if request_message_id
                             else f"request:{lane['lane_id']}"),
            "lane_id": lane["lane_id"],
            "expected_lane_version": lane["version"],
            "title": _readable_title(lane.get("summary"), lane["lane_id"]), "summary": lane.get("summary") or "",
            "lead": ({"stream_id": lane["bound_stream_id"], "generation": lane["bound_generation"]}
                     if lane.get("bound_stream_id") and lead_static_eligible(lead_row) else None),
            "visible_chat": {"stream_id": composite_stream_id},
            "owner_kind": None,
            "work_state": "active" if work_lane_lead_qualifies(lane, lead_row) else "paused",
            "members": qualified.get("qualified_spec_ids") or [],
            "member_sources": qualified.get("spec_binding_provenance") or [],
            "no_spec_reason": None,
            "evidence": {"phase": lane["phase"], "admit_route": has_admit,
                         "bound_backend_kind": lane.get("bound_backend_kind")},
        })
    for candidate in out:
        candidate["suggested_icon"] = next(iter(match_icons(candidate["title"])), None)
        candidate["member_conflicts"] = member_conflicts_conn(
            conn, composite_stream_id, candidate["members"], candidate.get("lane_id"))
    return out


def _open_completed_episode_conn(conn, lane_id: str, stamp: str) -> None:
    """Open one ``completed`` episode so the FD gets the existing alert once.

    An uncleared ``completed`` episode opened under today's rule before the
    release is kept; no second one is opened while the lane stays done."""
    if conn.execute("SELECT 1 FROM v2_work_lane_episodes WHERE lane_id=? AND kind='completed' "
                    "AND cleared_at IS NULL", (lane_id,)).fetchone():
        return
    sequence = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM v2_work_lane_episodes "
                            "WHERE lane_id=? AND kind='completed'", (lane_id,)).fetchone()[0]
    episode_id = f"{lane_id}:completed:{sequence}"
    fact = {"lane_id": lane_id, "kind": "completed", "episode_id": episode_id, "opened_at": stamp,
            "family": "work_lane.v1", "principal": "daemon:work-lanes", "condition": "active"}
    conn.execute("INSERT INTO v2_work_lane_episodes "
                 "(episode_id,lane_id,kind,sequence,opened_at,emitted_ref,fact_json) VALUES (?,?,?,?,?,NULL,?)",
                 (episode_id, lane_id, "completed", sequence, stamp,
                  json.dumps(fact, sort_keys=True, separators=(",", ":"))))


def _complete_lane_conn(conn, lane: dict[str, Any], stamp: str) -> None:
    """An open lane with no unfinished work becomes done, without a publication."""
    new_version = int(lane["version"]) + 1
    goals = sorted((lane.get("_goals") or {}).keys())
    cur = conn.execute(
        "UPDATE v2_assistant_composite_lanes SET work_state='done', work_state_reason='goals_done',"
        " done_at=?, blocker=NULL, parked_at=NULL, parked_reason=NULL, version=?, updated_at=? "
        "WHERE lane_id=? AND version=?", (stamp, new_version, stamp, lane["lane_id"], lane["version"]))
    if cur.rowcount != 1:
        raise ValueError("assistant_lane_version_conflict")
    event_id = f"lifecycle:done:{lane['lane_id']}:{new_version}"
    _insert_event(conn, event_id=event_id, lane=lane, operation="set_state", source_id=event_id,
                  actor=DAEMON_ACTOR, generation=None, prior=lane["work_state"], nxt="done",
                  expected=None, payload={"to": "done", "auto": "goals_done", "goals": goals}, stamp=stamp)
    _open_completed_episode_conn(conn, lane["lane_id"], stamp)
    repair_hues_conn(conn)


def backfill_lane_icons(conn) -> None:
    """Give every product lane without a valid symbol one from its title, at every start.

    Only the column changes: no version, event or timestamp, so lane ages stay. There is
    no marker, so a row written while an older service ran is repaired at the next start."""
    rows = conn.execute("SELECT lane_id,title,icon FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL").fetchall()
    conn.executemany("UPDATE v2_assistant_composite_lanes SET icon=? WHERE lane_id=?",
                     [(backfill_icon(title), lane_id) for lane_id, title, icon in rows if icon not in LANE_ICON_KEYS])


def repair_duplicate_lane_leads(conn):
    stamp = _now()
    if not conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES ('work_lane_duplicate_leads_repaired',?)",
                        (stamp,)).rowcount:
        return
    kept = {}
    rows = conn.execute("SELECT * FROM v2_assistant_composite_lanes WHERE work_state IN ('active','paused','blocked') "
                        "AND bound_stream_id IS NOT NULL AND bound_generation IS NOT NULL "
                        "ORDER BY accountable_thread_id IS NOT NULL DESC,julianday(updated_at) DESC,updated_at DESC,lane_id").fetchall()
    for lane in rows:
        pair = (lane["bound_stream_id"], lane["bound_generation"])
        keep = kept.setdefault(pair, lane["lane_id"])
        if keep == lane["lane_id"] or lane["accountable_thread_id"]:
            continue
        conn.execute("UPDATE v2_assistant_composite_lanes SET bound_stream_id=NULL,bound_generation=NULL,"
                     "bound_backend_kind=NULL,version=version+1,updated_at=? WHERE lane_id=?", (stamp, lane["lane_id"]))
        event = f"lifecycle:repair-lead:{lane['lane_id']}:{lane['version'] + 1}"
        _insert_event(conn, event_id=event, lane=lane, operation="set_lead", source_id=event,
                      actor=DAEMON_ACTOR, generation=None, prior=lane["work_state"], nxt=lane["work_state"],
                      expected=lane["version"], payload={"lead": None, "duplicate_lead_kept_on": keep}, stamp=stamp)


def _lifecycle_lane_rows_conn(conn, external_config=None, *, activity=None) -> list[dict[str, Any]]:
    """Every product lane that is not done, with just the inputs the lifecycle rule needs.

    Lighter than ``work_lane_rows_conn``: only membership, goals and index
    availability, never the lead, chat, hue, episode or trail projection. The
    rule never changes a done lane, so its items are not read."""
    ids_snapshot = effective_membership_ids_conn(conn)
    index_available = bool(ids_snapshot["state"]["available"])
    lanes = [dict(row) for row in conn.execute(
        "SELECT * FROM v2_assistant_composite_lanes WHERE work_state!='done'")]
    named = [identity for lane in lanes for identity in effective_member_ids(conn, lane, ids_snapshot)]
    snapshot = effective_membership_conn(conn, spec_ids=named, snapshot=ids_snapshot)
    if activity is not None:
        activity.snapshot = snapshot
    external, external_known = _activity_packets_conn(conn, external_config)
    for lane in lanes:
        lane.pop("hue_open_order", None)
        lane["_members"] = members_conn(conn, lane, snapshot)
        lane["_external_packets"] = external
        lane["_activity_external_known"] = external_known
        enrich_latest_reports_conn(conn, lane["_members"])
        enrich_goals_conn(conn, lane, snapshot)
        lane["_work_index_available"] = index_available
    return lanes


def _lifecycle_change(lane: dict[str, Any], activity: _LaneActivitySnapshot) -> str | None:
    """Automatic completion and verified work transitions never lift an explicit hold."""
    if lane.get("archived_at") or lane.get("parked_at") or lane["work_state"] == "done":
        return None
    status = lane_work_status(lane.get("_goals") or {}, lane.get("_members") or [],
                              bool(lane.get("_work_index_available")))
    state = lane["work_state"]
    if state in OPEN_WORK_STATES:
        if status == "finished":
            try:
                require_lane_thread_drained(activity.conn, lane)
            except ValueError:
                return None
            _, working, packets, unknown = activity.work(lane, drain=True)
            return None if working or packets or unknown else "complete"
        import thread_tags as tags
        if tags.setting(activity.conn, tags.LANE_OWNERSHIP) == "on" and not lane.get("accountable_thread_id"):
            return None
        if state in {"active", "paused"} and not lane.get("parked_at"):
            present, working, _, unavailable = activity.work(lane, automatic=True)
            if not unavailable:
                if state == "paused" and working:
                    return "resume"
                if state == "active" and not present and activity.presence is not False:
                    # A refresh with no presence source has no evidence of
                    # post-restart execution, even when the durable scan is empty.
                    try:
                        activity._presence()
                    except _ACTIVITY_READ_ERRORS:
                        return None
                    return "pause"
    return None


def _lifecycle_would_change_conn(conn, external_config, presence) -> bool:
    """Read-only: does any lane have a transition due? Stops at the first."""
    from work_activity import retire
    activity = _LaneActivitySnapshot(conn, None, presence=presence)
    lanes = _lifecycle_lane_rows_conn(conn, external_config, activity=activity)
    return retire(activity, write=False) or any(_lifecycle_change(lane, activity) for lane in lanes)


def _reconcile_lane_lifecycle_conn(conn, external_config=None, activity_reader=None, capture_age_reader=None,
                                   *, allow_completion=True, retired=None) -> dict[str, Any]:
    stamp = _now()
    completed: list[str] = []
    settled: list[str] = []
    reopened: list[str] = []
    resumed: list[str] = []
    from work_activity import retire
    activity = _LaneActivitySnapshot(conn, activity_reader, capture_age_reader)
    try:
        lanes = _lifecycle_lane_rows_conn(conn, external_config, activity=activity)
        activity.seats()
    except _ACTIVITY_READ_ERRORS:
        # An unavailable membership read is not a known empty lane.
        return {"completed": completed, "settled": settled, "reopened": reopened, "resumed": resumed}
    retire(activity, write=True, retired=retired)
    for lane in lanes:
        change = _lifecycle_change(lane, activity)
        if change == "complete" and allow_completion:
            _complete_lane_conn(conn, lane, stamp)
            completed.append(lane["lane_id"])
        elif change in {"resume", "pause"}:
            state, reason = ("active", "work_started") if change == "resume" else ("paused", "work_stopped")
            version = int(lane["version"]) + 1
            cur = conn.execute("UPDATE v2_assistant_composite_lanes SET work_state=?, work_state_reason=?, "
                               "version=?, updated_at=? WHERE lane_id=? AND version=?",
                               (state, reason, version, stamp, lane["lane_id"], lane["version"]))
            if cur.rowcount != 1:
                raise ValueError("assistant_lane_version_conflict")
            event_id = f"lifecycle:{change}:{lane['lane_id']}:{version}"
            _insert_event(conn, event_id=event_id, lane=lane, operation="set_state", source_id=event_id,
                          actor=DAEMON_ACTOR, generation=None, prior=lane["work_state"], nxt=state, expected=None,
                          payload={"to": state, "auto": reason}, stamp=stamp)
            if change == "resume":
                resumed.append(lane["lane_id"])
    return {"completed": completed, "settled": settled, "reopened": reopened, "resumed": resumed}


def new_request_id(prefix: str = "wl") -> str:
    return f"{prefix}-{uuid.uuid4().hex}"
