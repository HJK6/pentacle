"""Durable file observations on the existing Store's single SQLite writer."""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import sqlite3
import sys
import store_call_diag
from contextlib import closing
from pathlib import Path
from typing import Any

SERVICES_ROOT = str(Path(__file__).resolve().parents[1])
if SERVICES_ROOT not in sys.path:
    sys.path.insert(0, SERVICES_ROOT)

from _shared.work_observations import advance_observation, timestamp, unresolved_member
from _shared.work_goals import advance_goals, detail_revision, goal_id
import work_lane_slices
import work_lane_updates

# Allocated immediately before the filesystem read, never ordered by wall time.
_observation_order = itertools.count(1)


def observation_order():
    return next(_observation_order)


def observed_at(state, spec_id):
    target = state.get("_targeted", {}).get(spec_id)
    baseline = state.get("snapshot_at")
    return timestamp(target[1]) if target and baseline else baseline


DDL = (
    "CREATE TABLE IF NOT EXISTS v2_item_tracking_activation (singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
    "activated_at TEXT NOT NULL,basis TEXT NOT NULL,clearance_sha256 TEXT)",
    "CREATE TABLE IF NOT EXISTS v2_item_tracking (spec_id TEXT PRIMARY KEY,occurrence INTEGER NOT NULL,"
    "opened_at TEXT NOT NULL,cleared_at TEXT,prior_clear TEXT,causes TEXT NOT NULL DEFAULT '{}',verified INTEGER NOT NULL DEFAULT 0,"
    "sequence INTEGER NOT NULL DEFAULT 0,notice_id TEXT,last_success TEXT)",
    "CREATE TABLE IF NOT EXISTS v2_goal_tracking (epic_id TEXT PRIMARY KEY,lane_id TEXT NOT NULL,"
    "occurrence TEXT NOT NULL,notice_id TEXT)",
    "CREATE TABLE IF NOT EXISTS v2_item_tracking_grace (spec_id TEXT NOT NULL, condition TEXT NOT NULL,"
    "first_seen_at TEXT NOT NULL, PRIMARY KEY(spec_id,condition))",
    "CREATE TABLE IF NOT EXISTS v2_work_item_deferrals (spec_id TEXT PRIMARY KEY, until_at TEXT NOT NULL,"
    "deferred_by TEXT NOT NULL, reason TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS v2_work_attendance_causes (spec_id TEXT NOT NULL,gate TEXT NOT NULL,"
    "stream_id TEXT,generation TEXT,seat_role TEXT,cause TEXT NOT NULL,observed_at TEXT NOT NULL,"
    "PRIMARY KEY(spec_id,gate))",
    "CREATE TABLE IF NOT EXISTS v2_work_item_observations (spec_id TEXT PRIMARY KEY, record_json TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS v2_work_index_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), state_json TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS v2_work_owed_resolutions (owed_id TEXT PRIMARY KEY, receipt_json TEXT NOT NULL)",
)
# Lane reads filter observations on these two JSON paths; the expressions
# match their statements exactly, so neither decodes every record_json.
OBSERVATION_INDEX_DDL = (
    ("v2_work_item_observations_epic",
     "CREATE INDEX IF NOT EXISTS v2_work_item_observations_epic ON v2_work_item_observations("
     "json_extract(record_json,'$.last_good._epic'), spec_id) WHERE json_type(record_json,'$.last_good._epic')='text'"),
    ("v2_work_item_observations_status",
     "CREATE INDEX IF NOT EXISTS v2_work_item_observations_status ON v2_work_item_observations("
     "json_extract(record_json,'$.member.status'))"),
)
INDEX_FIELDS = ("available", "root_configured", "snapshot_at", "last_sweep_at", "error")
log = logging.getLogger(__name__)
EMPTY_STATE = {"available": False, "root_configured": False, "snapshot_at": None,
               "last_sweep_at": None, "error": "work_index_unavailable"}


def ensure_work_index_schema(conn) -> None:
    for statement in DDL:
        conn.execute(statement)
    work_lane_slices.ensure_schema(conn)
    from work_expected_waits import ensure_schema
    ensure_schema(conn)
    for name, statement in OBSERVATION_INDEX_DDL:
        try:
            conn.execute(statement)
        except sqlite3.OperationalError as exc:
            # A malformed stored record cannot be indexed; reads then scan as before.
            log.warning("work index: %s not built: %s", name, exc)


def member_ids(lane: dict) -> list[str]:
    return json.loads(lane.get("members_json") or "[]")


def effective_membership_ids_conn(conn, *, targeted_epics=None) -> dict:
    """Canonical membership without decoding observation records on the writer.

    SQLite extracts only the retained source epic identity. Full member facts
    are decoded separately by readers that actually render/aggregate them.
    """
    state = _state_conn(conn)
    lanes = [dict(row) for row in conn.execute(
        "SELECT lane_id,members_json FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL")]
    known_lanes = {lane["lane_id"] for lane in lanes}
    scoped, wire_ids, assigned = {}, {}, {}
    for identity, record in state.get("goal_observations", {}).items():
        facts = record.get("facts") or {}
        if facts.get("lane_id") not in known_lanes:
            continue
        wire_id = goal_id(identity)
        if wire_id in wire_ids:
            raise ValueError("work_goal_id_collision")
        wire_ids[wire_id] = identity
        scoped[identity] = record
    if scoped:
        pairs = targeted_epics.items() if targeted_epics is not None else conn.execute(
            "SELECT spec_id,json_extract(record_json,'$.last_good._epic') "
            "FROM v2_work_item_observations WHERE json_type(record_json,'$.last_good._epic')='text'")
        for identity, epic in pairs:
            goal = scoped.get(epic)
            if goal is not None:
                assigned[identity] = goal["facts"]["lane_id"]
    derived_ids: dict[str, list[str]] = {}
    for spec, target in assigned.items():
        derived_ids.setdefault(target, []).append(spec)
    membership = {}
    for lane in lanes:
        identity = lane["lane_id"]
        legacy_order = [spec for spec in member_ids(lane) if spec not in assigned or assigned[spec] == identity]
        derived = sorted(derived_ids.get(identity, ()))
        membership[identity] = list(dict.fromkeys([*legacy_order, *derived]))
    return {"state": state, "goals": scoped, "assigned": assigned, "membership": membership}


_SPEC_ID_CHUNK = 500


def _decode_observations(conn, spec_ids, state: dict, episode_phases=None) -> dict:
    """Decode the named observation rows (every row for `None`), each a fresh tree.

    A fresh `json.loads` per identity is the independent per-identity copy: the
    scan-clock overlay (`_observed_record`) and any later caller mutation land on
    that copy and nowhere else. A named id with no row is simply absent, and
    duplicate ids decode once. Runs on the caller's connection and transaction.
    """
    if spec_ids is None:
        return {spec_id: _observed_record(json.loads(record_json), state)
                for spec_id, record_json in conn.execute("SELECT spec_id,record_json FROM v2_work_item_observations")}
    ids = list(dict.fromkeys(spec_ids))
    records = {}
    for start in range(0, len(ids), _SPEC_ID_CHUNK):
        chunk = ids[start:start + _SPEC_ID_CHUNK]
        marks = ",".join("?" for _ in chunk)
        sql = f"SELECT spec_id,record_json FROM v2_work_item_observations WHERE spec_id IN ({marks})"
        if episode_phases is None:
            for spec_id, record_json in conn.execute(sql, chunk):
                records[spec_id] = _observed_record(json.loads(record_json), state)
            continue
        if not episode_phases.get("_lane_query_attempted"):
            episode_phases["_lane_query_attempted"] = True
            with store_call_diag.episode_phase(episode_phases, "lane_observation_query"):
                cursor = conn.execute(sql, chunk)
        else:
            cursor = conn.execute(sql, chunk)
        for row, record in store_call_diag.sampled_observation_rows(cursor, episode_phases, "lane", json.loads):
            records[row[0]] = _observed_record(record, state)
    return records


def effective_membership_conn(conn, *, spec_ids=None, snapshot: dict | None = None, episode_phases=None,
                              decoded: dict | None = None) -> dict:
    """Enrich the canonical identity resolver for member/goal projection; no I/O.

    `spec_ids` names the identities whose observations are decoded (the union of
    `effective_member_ids` over the lanes a caller renders); the maps then hold
    exactly those that have a row. `None` decodes every row -- the decode-all
    mode kept for the test oracle. `snapshot` is an ids-level snapshot already
    read in the same transaction. `decoded` collects the decoded records for later
    readers of the same transaction.
    """
    snapshot = snapshot if snapshot is not None else effective_membership_ids_conn(conn)
    state, scoped = snapshot["state"], snapshot["goals"]
    if episode_phases is None:
        records = _decode_observations(conn, spec_ids, state)
    else:
        with store_call_diag.episode_phase(episode_phases, "observation_fetch_decode"):
            records = _decode_observations(conn, spec_ids, state, episode_phases)
    if decoded is not None:
        decoded.update(records)
    members = {}
    for identity, record in records.items():
        member = dict(record["member"])
        last_good = record.get("last_good") or {}
        epic = last_good.get("_epic")
        # Diagnostics keep the current missing/ambiguous status. Goal counts
        # retain the known source contribution through settle and restart.
        if last_good.get("status") is not None:
            member["_goal_status"] = last_good["status"]
        goal = scoped.get(epic)
        if goal is not None:
            member["goal_id"] = goal_id(epic)
            if goal["quality"] != "fresh" and member["observation"]["quality"] == "fresh":
                member["observation"] = {**member["observation"], "quality": "stale",
                                         "error": goal.get("error") or "work_goal_source_uncertain"}
        if record.get("progress_changed_at"):
            member["_progress_changed_at"] = record["progress_changed_at"]
        member["_progress_at"] = record.get("progress_at")
        member["_progress_source_revisions"] = record.get("progress_source_revisions")
        member["_progress_epoch"] = record.get("progress_epoch")
        members[identity] = member
    return {**snapshot, "records": records, "members": members}


def effective_member_ids(conn, lane: dict, snapshot: dict | None = None) -> list[str]:
    if not lane.get("lane_id"):
        return member_ids(lane)  # Explicit report-context selection, not a lane.
    snapshot = snapshot if snapshot is not None else effective_membership_ids_conn(conn)
    return snapshot["membership"].get(lane["lane_id"], [])


def _decoded_snapshot(conn, lane: dict, snapshot: dict | None) -> dict:
    """A snapshot carrying the lane's decoded members, decoding only what is missing."""
    if snapshot is not None and "members" in snapshot:
        return snapshot
    ids_snapshot = snapshot if snapshot is not None else effective_membership_ids_conn(conn)
    return effective_membership_conn(conn, spec_ids=effective_member_ids(conn, lane, ids_snapshot),
                                     snapshot=ids_snapshot)


def members_conn(conn, lane: dict, snapshot: dict | None = None) -> list[dict]:
    snapshot = _decoded_snapshot(conn, lane, snapshot)
    return [snapshot["members"].get(identity) or unresolved_member(identity)
            for identity in effective_member_ids(conn, lane, snapshot)]


def enrich_goals_conn(conn, lane: dict, snapshot: dict | None = None) -> None:
    snapshot = _decoded_snapshot(conn, lane, snapshot)
    lane_id = lane["lane_id"]
    goals = {identity: record for identity, record in snapshot["goals"].items()
             if record["facts"]["lane_id"] == lane_id}
    ids = effective_member_ids(conn, lane, snapshot)
    enriched_by_id = {}
    for member in lane.get("_members", []):
        enriched_by_id.setdefault(member["spec_id"], member)
    members = []
    for identity in ids:
        record = snapshot["records"].get(identity) or {}
        member = snapshot["members"].get(identity) or unresolved_member(identity)
        observation = member.get("observation") or {}
        enriched = enriched_by_id.get(identity, {})
        wait = enriched.get("_wait")
        members.append((identity, (record.get("last_good") or {}).get("_epic"), member.get("goal_id"),
                        record.get("source_hash"), observation.get("quality"), observation.get("error"),
                        member.get("checkpoint_revision"), member.get("checkpoint_policy_revision"),
                        ((enriched.get("_latest_event") or {}).get("kind"), (enriched.get("_latest_event") or {}).get("at"),
                         enriched.get("_latest_report_id")))
                       # A registered, renewed or ended wait is a detail input; rows without one hash as before.
                       + (((wait["until_at"], wait["reason"], wait["ended_at"]),) if wait else ()))
    goal_inputs = [(identity, record.get("source_hash"), record["quality"], record.get("error"))
                   for identity, record in goals.items()]
    lane["_goals"] = goals
    lane["_detail_revision"] = detail_revision(members, goal_inputs, snapshot["state"])



def save_index_conn(conn, state, *, goals_changed=False):
    """One transaction for every index writer, including boot and disposition updates."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    if goals_changed:
        work_lane_slices.reconcile(conn, state)
    conn.execute("INSERT INTO v2_work_slice_writer VALUES (1)")
    try:
        conn.execute("INSERT INTO v2_work_index_state(singleton,state_json) VALUES (1,?) "
                     "ON CONFLICT(singleton) DO UPDATE SET state_json=excluded.state_json",
                     (json.dumps(state, separators=(",", ":")),))
    finally:
        conn.execute("DELETE FROM v2_work_slice_writer")


def _state_conn(conn) -> dict:
    row = conn.execute("SELECT state_json FROM v2_work_index_state WHERE singleton=1").fetchone()
    return json.loads(row[0]) if row else dict(EMPTY_STATE)



def index_status_conn(conn, *, state=None) -> dict:
    if state is None:
        state = _state_conn(conn)
    result = {key: state.get(key) for key in INDEX_FIELDS}
    if result.get("error") is None:
        if any(record.get("quality") != "fresh" for record in state.get("goal_observations", {}).values()):
            result["error"] = "work_goal_source_uncertain"
        elif state.get("goal_source_errors"):
            result["error"] = "work_goal_source_invalid"
    return result


def _candidate(scan: dict, spec_id: str, prior: dict | None) -> dict:
    if not scan["available"]:
        return {"quality": "stale", "error": scan.get("error") or "work_root_unavailable"}
    candidates = scan["candidates"].get(spec_id, [])
    if len(candidates) > 1:
        return {"quality": "ambiguous", "error": "work_declared_id_ambiguous"}
    if candidates:
        return candidates[0]
    if prior and prior.get("path") in scan["errors"]:
        return scan["errors"][prior["path"]]
    return {"quality": "missing", "error": "work_file_missing"}


def _observed_record(record: dict, state: dict) -> dict:
    """Fresh members share the last committed scan clock, including after boot."""
    observation = record["member"]["observation"]
    if observation["quality"] == "fresh" and state.get("snapshot_at") is not None:
        observation["observed_at"] = observed_at(state, record["member"]["spec_id"])
    return record


def progress_backfill_conn(conn) -> dict | None:
    """One-time progress times for records written before they were kept.

    Only stored stage changes and checked-count rises count; null means unknown.
    """
    if not conn.execute("SELECT 1 FROM v2_work_item_observations "
                        "WHERE json_type(record_json,'$.progress_at') IS NULL LIMIT 1").fetchone():
        return None
    rows = conn.execute(
        "SELECT json_extract(payload_json,'$.spec_id'),MAX(created_at) FROM v2_work_lane_events "
        "WHERE operation='item_change' AND (json_extract(payload_json,'$.prior.status') "
        "IS NOT json_extract(payload_json,'$.next.status') OR json_extract(payload_json,'$.next.ac_checked') "
        "> json_extract(payload_json,'$.prior.ac_checked')) GROUP BY 1")
    return {spec_id: stamp[:19] + "Z" for spec_id, stamp in rows if spec_id and stamp}


def _prepare_records(rows, state: dict, scan: dict, *, settle_s: float, sweep: bool, known_lanes: set[str],
                     backfill: dict | None = None, partial=False, skip=()):
    """Compute a delta without retaining a second decoded population or a cache."""
    known_ids = set()
    delta = {}
    accepted = False
    now = float(scan["scanned_at"])
    goals = state.get("goal_observations", {})
    if not partial:
        goals = advance_goals(goals, scan, known_lanes)

    def advance(spec_id, stored):
        nonlocal accepted
        previous = stored
        if stored is not None and "progress_at" not in stored:
            previous = {**stored, "progress_at": (backfill or {}).get(spec_id)}
        candidate = _candidate(scan, spec_id, previous)
        if candidate["quality"] == "fresh":
            facts = candidate["facts"]
            epic = facts.get("_epic")
            goal = goals.get(epic)
            # Legacy unscoped charters keep their explicit-lane compatibility.
            # Invalid newly assigned/scoped references retain last-good facts.
            if ((epic and (goal is None or not goal.get("facts")))
                    or facts.get("_epic_error") and (goal is None or (goal.get("facts") or {}).get("lane_id") is not None)):
                candidate = {"quality": "stale", "error": "work_goal_reference_unresolved"}
        record, transition = advance_observation(spec_id, previous, candidate,
            now=now, settle_s=settle_s, sweep=sweep)
        if (candidate["quality"] == "fresh" and previous and state.get("available")
                and previous["member"]["observation"]["quality"] == "fresh"
                and "status_line" in previous["member"]
                and previous["member"].get("checkpoint_policy_revision") == record["member"].get("checkpoint_policy_revision")
                and previous["member"]["status_line"] != record["member"].get("status_line")):
            after = state.get("_last_scan_at")
            if target := state.get("_targeted", {}).get(spec_id):
                after = target[1]  # previous read of this item, even across a skipped full pass
            record["status_change"] = {"after": after,
                                       "value": record["member"].get("status_line"),
                                       "revision": (record.get("document_revisions") or {}).get("summary.md")}
        accepted |= candidate["quality"] == "fresh"
        if previous is not None:
            prior_quality = previous["member"]["observation"]["quality"]
            quality = record["member"]["observation"]["quality"]
            if prior_quality == quality == "fresh":
                # The committed snapshot advances this clock for all fresh rows.
                previous["member"]["observation"]["observed_at"] = record["member"]["observation"]["observed_at"]
            elif (quality in ("missing", "ambiguous") and prior_quality == quality
                  and previous.get("incident") == record.get("incident")
                  and previous["bad_sweeps"] >= 2
                  and now - previous["bad_since"] >= settle_s):
                # Once settled, counting more sweeps cannot change the decision.
                record["bad_sweeps"] = previous["bad_sweeps"]
        if record != stored:
            delta[spec_id] = (json.dumps(record, separators=(",", ":")),
                              transition, record["member"]["obs_rev"])

    for spec_id, raw in rows:
        known_ids.add(spec_id)
        if spec_id not in skip:
            advance(spec_id, _observed_record(json.loads(raw), state))
    for spec_id in scan["candidates"].keys() - known_ids - set(skip):
        advance(spec_id, None)
    known_ids.update(scan["candidates"])
    return state, known_ids, delta, accepted, goals, known_lanes


def _prepare_file(path: str, scan: dict, *, settle_s: float, sweep: bool):
    """Read one coherent SQLite snapshot, then release it before CPU preparation."""
    with closing(sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        state = _state_conn(conn)
        rows = conn.execute("SELECT spec_id,record_json FROM v2_work_item_observations").fetchall()
        known_lanes = {row[0] for row in conn.execute(
            "SELECT lane_id FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL")}
        backfill = progress_backfill_conn(conn)
    return _prepare_records(rows, state, scan, settle_s=settle_s, sweep=sweep, known_lanes=known_lanes,
                            backfill=backfill)


def _write_delta(conn, delta, fault):
    transitions = []
    for spec_id in sorted(delta):
        raw, transition, revision = delta[spec_id]
        conn.execute("INSERT INTO v2_work_item_observations(spec_id,record_json) VALUES (?,?) "
                     "ON CONFLICT(spec_id) DO UPDATE SET record_json=excluded.record_json",
                     (spec_id, raw))
        if fault is not None:
            fault()
        if transition:
            transitions.append((spec_id, transition, revision))
            if transition["prior"]["status"] == "blocked" and transition["next"]["status"] != "blocked":
                conn.execute("DELETE FROM v2_work_item_deferrals WHERE spec_id=?", (spec_id,))
    return transitions


def _emit_changes(conn, lanes, snapshot, scan, transitions, now):
    from store_work_lanes import _insert_event
    changes = 0
    by_lane = {lane["lane_id"]: lane for lane in lanes}
    for spec_id, transition, revision in transitions:
        changes += 1
        for lane_id, identities in snapshot["membership"].items():
            if spec_id not in identities:
                continue
            lane = by_lane[lane_id]
            event_id = f"item:{lane_id}:{spec_id}:{revision}"
            _insert_event(conn, event_id=event_id, lane=lane, operation="item_change",
                          source_id=event_id, actor="daemon:index", generation=None,
                          prior=lane["work_state"], nxt=lane["work_state"], expected=None,
                          payload=transition, stamp=timestamp(now))
            if snapshot["assigned"].get(spec_id) == lane_id:
                # Only a fresh candidate produces a transition. Reuse its facts off the JSON path.
                facts = _candidate(scan, spec_id, None)["facts"]
                work_lane_updates.item_change(conn, event_id, lane_id, transition, facts, timestamp(now))
    return changes


class WorkIndexStoreMixin:
    _work_index_fault = None
    _full_read = 0

    async def work_owed(self, *, now=None, root_binding=None):
        from work_owed import owed_dispositions_conn
        return await self.submit(lambda conn: owed_dispositions_conn(conn, now=now, root_binding=root_binding))

    async def lead_close_context(self, stream, generation, *, pending_only=True, observation_available=True):
        from work_owed import lead_close_context_conn
        return await self.submit(lambda conn: lead_close_context_conn(conn, stream, generation, pending_only=pending_only,
                                                                     observation_available=observation_available))

    async def lead_close_contexts(self, stream, generation, *, observation_available=True):
        from work_owed import lead_close_contexts_conn
        return await self.submit(lambda conn: lead_close_contexts_conn(
            conn, stream, generation, observation_available=observation_available))

    async def front_desk_disposition_custody(self, stream, generation):
        from work_owed import front_desk_custody_conn
        def write(conn):
            front_desk_custody_conn(conn, stream, generation)
            conn.commit()
        return await self.submit(write)

    async def work_unattended(self, *, now: float | None = None) -> dict:
        import time
        from work_unattended import assignment_gaps, unattended_work_conn
        def read(conn):
            snapshot = effective_membership_ids_conn(conn)
            work = unattended_work_conn(conn, now=now, snapshot=snapshot)
            work["assignment_gaps"] = assignment_gaps(conn, self, time.time() if now is None else now,
                                                      snapshot=snapshot)
            return work
        return await self.submit(read)

    async def work_index_status(self) -> dict[str, Any]:
        return await self.submit(index_status_conn)

    async def mark_work_index_pending(self) -> None:
        """Boot availability only: keep last-good facts, history and clocks intact."""
        def mark(conn):
            state = _state_conn(conn)
            state.pop("_targeted", None)
            state.update(available=False, error="work_index_unavailable")
            save_index_conn(conn, state)
            conn.commit()
        await self.submit(mark)

    async def observe_work_items(self, scan, *, order, full_read, settle_s, current):
        return await self.reconcile_work_observations(
            scan, settle_s=settle_s, sweep=False, targeted=(order, full_read, current))

    def _item_observation_writer(self, scan, settle_s, order, full_read, current):
        """Apply only fresh, already indexed rows under unchanged goal membership."""
        from work_owed import reconcile_dispositions_conn
        now = scan["scanned_at"]
        ids = scan["candidates"].keys()

        def apply(conn):
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not current() or full_read != self._full_read:
                    return "retry"
                state = _state_conn(conn)
                if not state.get("available") or not state.get("snapshot_at") or not ids:
                    return "fallback"
                targets = state.setdefault("_targeted", {})
                rows = []
                for spec in sorted(ids):
                    if spec in targets and targets[spec][0] >= order:
                        return "retry"
                    if now < max(state.get("_last_scan_at", 0), targets.get(spec, (0, 0))[1]):
                        return "fallback"
                    row = conn.execute("SELECT record_json FROM v2_work_item_observations WHERE spec_id=?",
                                       (spec,)).fetchone()
                    prior = json.loads(row[0]) if row else {}
                    candidate = _candidate(scan, spec, prior)
                    facts = candidate.get("facts") or {}
                    epic = facts.get("_epic")
                    goal = state.get("goal_observations", {}).get(epic)
                    if (not prior.get("last_good") or "progress_at" not in prior
                            or candidate["quality"] != "fresh" or facts.get("_epic_error")
                            or prior["last_good"].get("_epic") != epic
                            or epic and (not goal or not goal.get("facts") or goal.get("pending")
                                         or goal.get("quality") != "fresh")):
                        return "fallback"
                    rows.append((spec, row[0]))
                _, _, delta, _, _, _ = _prepare_records(
                    rows, state, scan, settle_s=settle_s, sweep=False, known_lanes=set(), partial=True)
                transitions = _write_delta(conn, delta, self._work_index_fault)
                targets.update({spec: [order, now] for spec in ids})
                save_index_conn(conn, state)
                if transitions:
                    lanes = [dict(row) for row in conn.execute(
                        "SELECT * FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL")]
                    epics = {spec: scan["candidates"][spec][0]["facts"].get("_epic") for spec in ids}
                    membership = effective_membership_ids_conn(conn, targeted_epics=epics)
                    _emit_changes(conn, lanes, membership, scan, transitions, now)
                reconcile_dispositions_conn(conn, now)
                if not current():
                    return "retry"
                conn.commit()
                return "applied"
            finally:
                if conn.in_transaction:
                    conn.rollback()
        return apply

    async def reconcile_work_observations(self, scan: dict, *, settle_s: float, sweep: bool,
                                          targeted=None) -> dict | str:
        """Serialize both kinds of observation on the same work index writer."""
        if targeted is not None:
            return await self.submit(self._item_observation_writer(scan, settle_s, *targeted))
        order = scan.get("_read_order") or observation_order()
        now = float(scan["scanned_at"])
        fault = self._work_index_fault
        worker = self._thread
        prepared = None
        if self.path not in ("", ":memory:"):
            def writer_barrier(_conn):
                # Wait for previously admitted writes and schema initialization.
                pass

            await self.submit(writer_barrier)
            prepared = await asyncio.to_thread(_prepare_file, self.path, scan,
                                                settle_s=settle_s, sweep=sweep)
        if worker is not self._thread:
            raise RuntimeError("work index Store changed during preparation")

        def apply(conn):
            if worker is not self._thread:
                raise RuntimeError("work index Store changed during preparation")
            conn.execute("BEGIN IMMEDIATE")
            try:
                state = _state_conn(conn)
                targets = state.get("_targeted", {})
                skipped = {k: v for k, v in targets.items() if v[0] >= order}
                if (now <= state.get("_last_scan_at", float("-inf")) or order <= self._full_read
                        or any(seq < order and stamp > now for seq, stamp in targets.values())):
                    conn.rollback()
                    return {"changed": 0, "stale_scan": True}
                lanes = [dict(row) for row in conn.execute(
                    "SELECT * FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL")]
                previous_membership = effective_membership_ids_conn(conn)["membership"]
                had_snapshot = bool(state.get("snapshot_at"))
                holders: dict[str, list[dict]] = {}
                for lane in lanes:
                    for spec_id in member_ids(lane):
                        holders.setdefault(spec_id, []).append(lane)
                current = prepared
                # Assignment metadata shares this JSON row but does not change
                # the observation snapshot used by off-loop preparation.
                from work_owed import STATE_KEY, reconcile_dispositions_conn
                def observation_state(value):
                    return {key: field for key, field in value.items() if key != STATE_KEY}
                known_lanes = {lane["lane_id"] for lane in lanes}
                if (skipped or current is None or observation_state(current[0]) != observation_state(state)
                        or current[5] != known_lanes):
                    # Memory Stores and a concurrent accepted scan use the same
                    # oracle here. Never publish a delta against a changed base.
                    current = _prepare_records(conn.execute(
                        "SELECT spec_id,record_json FROM v2_work_item_observations").fetchall(),
                        state, scan, settle_s=settle_s, sweep=sweep, known_lanes=known_lanes,
                        backfill=progress_backfill_conn(conn), skip=skipped)
                _, known_ids, delta, accepted, goals, _ = current
                # Membership may have changed while the read-only snapshot was
                # prepared. Resolve new unknown members against this transaction.
                for spec_id in holders.keys() - known_ids:
                    record, transition = advance_observation(spec_id, None, _candidate(scan, spec_id, None),
                        now=now, settle_s=settle_s, sweep=sweep)
                    delta[spec_id] = (json.dumps(record, separators=(",", ":")),
                                      transition, record["member"]["obs_rev"])
                transitions = _write_delta(conn, delta, fault)
                if skipped:
                    state["_targeted"] = skipped
                else:
                    state.pop("_targeted", None)
                state["publisher_revision"] = None if skipped else scan.get("publisher_revision")
                if state["publisher_revision"] or not getattr(self, "lane_publisher_root", None):
                    state.pop("publisher_missed_sweeps", None)
                elif sweep:
                    state["publisher_missed_sweeps"] = min(3, state.get("publisher_missed_sweeps", 0) + 1)
                state.update(available=scan["available"], root_configured=scan["root_configured"],
                             error=scan.get("error"), _last_scan_at=now,
                             goal_observations=goals, goal_source_errors=scan.get("goal_errors", {}),
                             uncertain_work_goals=scan.get("uncertain_work_goals"))
                if accepted or (scan["available"] and state.get("snapshot_at") is None):
                    state["snapshot_at"] = timestamp(now)
                if sweep:
                    state["last_sweep_at"] = timestamp(now)
                save_index_conn(conn, state, goals_changed=True)
                snapshot = effective_membership_ids_conn(conn)
                # Keep a diagnostic until the arrival leaves or the desk reopens.
                arrivals = {}
                for lane in lanes:
                    lid = lane["lane_id"]
                    if lane["work_state"] != "done" or not had_snapshot:
                        continue
                    prior = set(state.get("closed_arrivals", {}).get(lid, ()))
                    current_ids = set(snapshot["membership"][lid])
                    added = current_ids - set(previous_membership[lid])
                    if retained := (prior | added) & current_ids:
                        arrivals[lid] = sorted(retained)
                if arrivals != state.get("closed_arrivals", {}):
                    state["closed_arrivals"] = arrivals
                    save_index_conn(conn, state)
                # Source-derived replacement is the same completion boundary as
                # explicit set_members, even if the replacement is all terminal.
                for lane in lanes:
                    identity = lane["lane_id"]
                    if set(previous_membership.get(identity, [])) != set(snapshot["membership"].get(identity, [])):
                        conn.execute("UPDATE v2_work_lane_episodes SET cleared_at=? "
                                     "WHERE lane_id=? AND kind='completed' AND cleared_at IS NULL",
                                     (timestamp(now), identity))
                changes = _emit_changes(conn, lanes, snapshot, scan, transitions, now)
                reconcile_dispositions_conn(conn, now)
                conn.commit()
                self._full_read = order
                return {"changed": changes, "stale_scan": False, **({"skipped": sorted(skipped)} if skipped else {})}
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(apply)
