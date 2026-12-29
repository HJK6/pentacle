"""Lane-owned R6 facts; durable openings handed to an idempotent async sink."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
import store_call_diag
from typing import Literal, Protocol

from work_lane_progress import lane_progress, lane_estimate_missing, lane_status_behind, member_status_behind

log = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS v2_work_lane_episodes (
    episode_id TEXT PRIMARY KEY,
    lane_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('completed','stale','estimate_missing','lead_lost','status_behind')),
    sequence INTEGER NOT NULL CHECK(sequence >= 1),
    opened_at TEXT NOT NULL,
    cleared_at TEXT,
    emitted_ref TEXT,
    fact_json TEXT NOT NULL,
    UNIQUE(lane_id,kind,sequence)
)
"""


def ensure_work_lane_episodes_schema(conn) -> None:
    # Widen only this CHECK, preserving immutable openings and delivery proofs.
    # A savepoint is atomic both at Store startup and inside a caller transaction.
    conn.execute("SAVEPOINT work_lane_episode_constraint")
    try:
        table = "v2_work_lane_episodes"
        existing = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                                (table,)).fetchone()
        if existing and any("'" + kind + "'" not in existing[0] for kind in ("completed", "stale", "estimate_missing", "lead_lost", "status_behind")):
            indexes = [r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",
                (table,))]
            columns = ",".join('"' + r[1] + '"' for r in conn.execute(f"PRAGMA table_info({table})"))
            replacement = table + "_replacement"
            conn.execute(DDL.replace("CREATE TABLE IF NOT EXISTS " + table, "CREATE TABLE " + replacement))
            conn.execute(f"INSERT INTO {replacement} ({columns}) SELECT {columns} FROM {table} ORDER BY rowid")
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {replacement} RENAME TO {table}")
            for statement in indexes:
                conn.execute(statement)
        else:
            conn.execute(DDL)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_work_lane_episodes_open "
                     "ON v2_work_lane_episodes(lane_id,kind) WHERE cleared_at IS NULL")
        conn.execute("RELEASE work_lane_episode_constraint")
    except BaseException:
        conn.execute("ROLLBACK TO work_lane_episode_constraint")
        conn.execute("RELEASE work_lane_episode_constraint")
        raise


@dataclass(frozen=True)
class LaneEpisodeFact:
    lane_id: str
    kind: Literal["completed", "stale", "estimate_missing", "lead_lost", "status_behind"]
    episode_id: str
    opened_at: str
    items: list[str] | None = None
    family: str = "work_lane.v1"
    principal: str = "daemon:work-lanes"
    condition: str = "active"

    @property
    def code(self) -> str:
        return "lane_" + self.kind


class LaneEpisodeSink(Protocol):
    async def emit(self, fact: LaneEpisodeFact) -> str | None:
        """Commit idempotently by family/principal/episode_id; None means unavailable.

        The payload and producer identity survive clear, restart and FD handoff.
        This method runs outside every lane Store transaction, so the sink may
        itself use the same Store. An uncertain outcome must remain replayable.
        """
        ...


def resolved_route_dispatch_map(conn, lane_ids) -> dict[tuple[str, str], set[str]]:
    """``(stream_id, lane_id) -> {dispatch_id}`` for the resolved routes of the
    named lanes, in two indexed lookups for the whole pass instead of one
    correlated scan per lane.

    Identical association to ``lead_reported_done_conn``'s per-lane predicate:
    a resolved route whose ``route_json`` names the lane (the partial index
    ``idx_v2_assistant_composite_routes_lane``), or whose dispatch is bound to
    the lane by a ``lane.admit`` receipt. A malformed ``route_json`` names no lane."""
    ids = list(dict.fromkeys(lane_ids))
    marks = ",".join("?" for _ in ids)
    once: dict[tuple[str, str], set[str]] = {}
    for row in conn.execute(
        "SELECT r.stream_id, r.dispatch_id, "
        "json_extract(COALESCE(NULLIF(r.route_json,''),'{}'),'$.lane_id') AS lane_id "
        "FROM v2_assistant_composite_routes AS r WHERE r.routing_state='resolved' AND json_valid(r.route_json, 2) "
        f"AND json_extract(COALESCE(NULLIF(r.route_json,''),'{{}}'),'$.lane_id') IN ({marks})", ids):
        once.setdefault((row["stream_id"], row["lane_id"]), set()).add(row["dispatch_id"])
    for row in conn.execute(
        "SELECT o.stream_id, o.dispatch_id, o.lane_id FROM v2_assistant_composite_operations AS o "
        "JOIN v2_assistant_composite_routes AS r ON r.stream_id=o.stream_id "
        "AND r.dispatch_id=o.dispatch_id AND r.routing_state='resolved' "
        f"WHERE o.operation='lane.admit' AND o.lane_id IN ({marks})", ids):
        once.setdefault((row["stream_id"], row["lane_id"]), set()).add(row["dispatch_id"])
    return once


def lead_reported_done_conn(conn, lane: dict, route_dispatch_ids: set | None = None) -> bool | None:
    """Only persisted, resolved routing evidence can establish a report fact.

    ``route_dispatch_ids`` is this lane's resolved-route dispatch set. A caller
    reconciling many lanes passes it from ``resolved_route_dispatch_map`` so the
    per-lane scan runs once per pass; omitting it falls back to the single-lane
    query with the same answer."""
    # Same predicate as store_routing._assistant_route_lane_conn (route_json
    # names the lane, or a lane.admit receipt binds its dispatch).
    if route_dispatch_ids is None:
        route_dispatch_ids = {r["dispatch_id"] for r in conn.execute(
            "SELECT r.dispatch_id FROM v2_assistant_composite_routes AS r "
            "WHERE r.stream_id=? AND r.routing_state='resolved' AND ("
            "json_extract(COALESCE(NULLIF(r.route_json,''),'{}'),'$.lane_id')=? "
            "OR EXISTS (SELECT 1 FROM v2_assistant_composite_operations AS o "
            "WHERE o.stream_id=r.stream_id AND o.dispatch_id=r.dispatch_id "
            "AND o.lane_id=? AND o.operation='lane.admit'))",
            (lane["stream_id"], lane["lane_id"], lane["lane_id"]))}
    if not route_dispatch_ids:
        return None
    prior = lane.get("lead_reported_done")
    prior = None if prior is None else bool(prior)
    pointer = lane.get("completion_report_id")
    if not pointer:
        return False
    report = conn.execute("SELECT * FROM v2_assistant_composite_terminal_reports "
                          "WHERE report_id=? AND stream_id=? AND lane_id=?",
                          (pointer, lane["stream_id"], lane["lane_id"])).fetchone()
    lead = lane.get("_lead_row")
    if (report is not None and report["dispatch_id"] in route_dispatch_ids
            and (report["actor_stream_id"], report["actor_generation"]) ==
                (lane.get("bound_stream_id"), lane.get("bound_generation"))
            and lead is not None and lead.get("session_generation") == lane.get("bound_generation")):
        return True
    return prior


class WorkLaneEpisodesStoreMixin:
    _tracking_question_specs: frozenset[str] | None = None

    async def reconcile_work_lane_episodes(self, sink: LaneEpisodeSink | None, *,
                                           now_iso: str | None = None,
                                           question_specs: frozenset[str] | None = None,
                                           goal_questions: frozenset[str] | None = None,
                                           gap_breaks: set[str] | None = None,
                                           interrupt_only: bool = False) -> None:
        if interrupt_only:
            # Emit-only passes reset interrupted timers without evaluating the inventory.
            if gap_breaks:
                from work_unattended import interrupt_gaps
                await self.submit(lambda conn: interrupt_gaps(conn, self, gap_breaks))
            return

        from store_work_index import effective_membership_ids_conn
        from store_work_lanes import _now, work_lane_rows_conn
        stamp = now_iso or _now()

        phases = {}

        def evaluate(conn):
            # Publish this process-local snapshot on the same writer as the input fence.
            self._tracking_question_specs = None
            interrupted = set()

            def take_breaks():
                # The event loop only adds to this set during a reconcile. Consume
                # edges with the writer snapshot, leaving later events for the next pass.
                if gap_breaks:
                    interrupted.update(gap_breaks)
                    gap_breaks.difference_update(interrupted)
                return interrupted

            with store_call_diag.episode_phase(phases, "begin_wait"):
                conn.execute("BEGIN IMMEDIATE")
            try:
                # Re-read membership, observations, lead and routing in this writer
                # transaction; never apply a projection captured before set_members.
                # Done lanes have no new openings. A retained open episode
                # can still clear. Report facts and the drain stay unconditional.
                open_episodes = {(r["lane_id"], r["kind"]): r for r in conn.execute(
                    "SELECT * FROM v2_work_lane_episodes WHERE cleared_at IS NULL")}
                open_episode_lanes = {lane_id for lane_id, _ in open_episodes}
                import work_item_tracking as tracking
                per_item = tracking.activate(conn, stamp)
                snapshot = effective_membership_ids_conn(conn)
                # Each observation is decoded once in this transaction and dropped with it.
                decoded = {} if per_item else None
                with store_call_diag.episode_phase(phases, "lane_rows_inclusive"):
                    lanes = work_lane_rows_conn(conn, include_done=True, activity_inputs=per_item, attendance_inputs=True,
                                                ids_snapshot=snapshot,
                                                external_config=getattr(self, "external_work_config", None),
                                                episode_phases=phases, decoded=decoded)
                from work_unattended import assignment_gaps
                timers = {}
                assignment_gaps(conn, self, tracking.epoch(now_iso or _now()), snapshot=snapshot,
                                persist=True, timers=timers, take_breaks=take_breaks,
                                seats=lanes[0]["_attendance_rows"] if lanes else None)
                if per_item:
                    with store_call_diag.episode_phase(phases, "item_tracking_inclusive"):
                        tracking.reconcile(conn, lanes, stamp, getattr(self, "tracking_repeat_seconds", None),
                                           question_specs=question_specs, episode_phases=phases,
                                           snapshot=snapshot, decoded=decoded)
                    import work_goal_tracking
                    from store_lifecycle_authority import configured, front_desk_principal
                    try:
                        desk = front_desk_principal(conn, configured(conn))
                    except ValueError:
                        desk = None
                    with store_call_diag.episode_phase(phases, "goal_tracking_inclusive"):
                        work_goal_tracking.reconcile(conn, lanes, snapshot["state"], stamp, desk, goal_questions,
                                                     getattr(self, "tracking_repeat_seconds", None))
                for lane in lanes:
                    conn.execute("UPDATE v2_assistant_composite_lanes SET lead_reported_done=? WHERE lane_id=?",
                                 (lane["_lead_reported_done"], lane["lane_id"]))
                    if lane["work_state"] == "done" and lane["lane_id"] not in open_episode_lanes:
                        continue
                    facts = lane_progress(lane, now_iso=stamp)
                    for kind, condition in (("completed", facts["completion_pending"]),
                                            ("estimate_missing", lane_estimate_missing(lane)),
                                            ("status_behind", False if per_item else lane_status_behind(lane, stamp))):
                        key = (lane["lane_id"], kind)
                        current = open_episodes.get(key)
                        if condition is False and current is not None:
                            conn.execute("UPDATE v2_work_lane_episodes SET cleared_at=? WHERE episode_id=?",
                                         (stamp, current["episode_id"]))
                            del open_episodes[key]
                        elif condition is True and current is None:
                            sequence = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM v2_work_lane_episodes "
                                                    "WHERE lane_id=? AND kind=?", (lane["lane_id"], kind)).fetchone()[0]
                            episode_id = f"{lane['lane_id']}:{kind}:{sequence}"
                            items = sorted((m for m in lane.get("_members", []) if member_status_behind(m, stamp, True)),
                                           key=lambda m: (m["_latest_event"]["at"], m["spec_id"]))[:3] if kind == "status_behind" else None
                            fact = LaneEpisodeFact(lane["lane_id"], kind, episode_id, stamp,
                                                   items=[m["spec_id"] for m in items] if items is not None else None)
                            fact_data = asdict(fact)
                            if kind != "status_behind":
                                fact_data.pop("items")
                            conn.execute("INSERT INTO v2_work_lane_episodes "
                                         "(episode_id,lane_id,kind,sequence,opened_at,emitted_ref,fact_json) "
                                         "VALUES (?,?,?,?,?,NULL,?)",
                                         (episode_id, lane["lane_id"], kind, sequence, stamp,
                                          json.dumps(fact_data, sort_keys=True, separators=(",", ":"))))
                            open_episodes[key] = {"episode_id": episode_id}
                # A clear is silent but does not discard an unhanded opening.
                pending = [dict(r) for r in conn.execute("SELECT episode_id,fact_json FROM v2_work_lane_episodes "
                           "WHERE emitted_ref IS NULL AND kind NOT IN ('stale','lead_lost') "
                           "AND (?=0 OR kind!='status_behind') ORDER BY lane_id,kind,sequence", (per_item,))]
                conn.commit()
                self._assignment_timers = timers
                self._tracking_question_specs = question_specs
                return pending
            except BaseException:
                if gap_breaks is not None:
                    gap_breaks.update(interrupted)
                conn.rollback()
                raise

        evaluate._episode_phase_ms = phases
        pending = await self.submit(evaluate)
        if sink is None:
            return
        for row in pending:
            try:
                ref = await sink.emit(LaneEpisodeFact(**json.loads(row["fact_json"])))
                if ref is None:
                    continue
                if not isinstance(ref, str) or not ref:
                    raise ValueError("work_lane_episode_ref_invalid")

                def latch(conn):
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        conn.execute("UPDATE v2_work_lane_episodes SET emitted_ref=? "
                                     "WHERE episode_id=? AND fact_json=? AND emitted_ref IS NULL",
                                     (ref, row["episode_id"], row["fact_json"]))
                        conn.commit()
                    except BaseException:
                        conn.rollback()
                        raise
                await self.submit(latch)
            except Exception:
                # The existing drain is the only retry opportunity. A sink may
                # have committed before failing: keep the identical fact pending.
                log.exception("work lane episode handoff incomplete: %s", row["episode_id"])
