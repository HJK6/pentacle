"""Generation-bound QA commissions and adjudicated reject cycles (Store worker only)."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import sqlite3
import time
import threading
from typing import Any

from store_specs import _session_row, effective_assignment, normalize_spec_ids


class QaError(ValueError):
    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code, self.extra = code, extra


SPEC_SOURCE_FIELDS = (
    "created_at", "session_generation", "status", "role", "parent_stream_id",
    "handoff_from_stream_id", "spec_id", "spec_ids", "qualified_spec_ids",
    "assigned_spec_id", "phase",
    "spec_binding_provenance", "requested_model", "requested_effort",
    "effective_model", "effective_effort", "provider",
)


def spec_binding_source(row):
    """Exact consumed lifecycle/binding inputs, excluding mutable telemetry."""
    return None if row is None else {key: row.get(key) for key in SPEC_SOURCE_FIELDS}


class SpecInputsUnavailable(ValueError):
    pass


class _SpecCommitConnection:
    """Operation-local abandonment guard, including nested context commits."""
    def __init__(self, conn, check, after_commit=None):
        self._conn, self._check = conn, check
        self._after_commit = after_commit

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, *args, **kwargs):
        self._check()
        return self._conn.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        self._check()
        return self._conn.executemany(*args, **kwargs)

    def commit(self):
        self._check()
        had_transaction = self._conn.in_transaction
        result = self._conn.commit()
        if had_transaction and self._after_commit is not None:
            self._after_commit()
        return result

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, kind, value, traceback):
        if kind is None:
            try:
                self._check()
            except BaseException:
                self._conn.rollback()
                raise
        had_transaction = self._conn.in_transaction
        result = self._conn.__exit__(kind, value, traceback)
        if kind is None and had_transaction and self._after_commit is not None:
            self._after_commit()
        return result


class _SpecLookup:
    def __init__(self, values):
        self.values = dict(values)

    def __call__(self, value):
        if value not in self.values:
            raise SpecInputsUnavailable("spec_identity_unavailable")
        return self.values[value]



def initialize(conn):
    from model_routing_qa import install

    install(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_qa_surfaces (
        spec_id TEXT NOT NULL, surface TEXT NOT NULL, cycle INTEGER NOT NULL CHECK(cycle > 0),
        PRIMARY KEY(spec_id,surface))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_qa_commissions (
        reviewer TEXT NOT NULL, generation TEXT NOT NULL, msg_id INTEGER NOT NULL,
        coordinator TEXT NOT NULL, coordinator_generation TEXT NOT NULL,
        spec_id TEXT NOT NULL, surface TEXT NOT NULL, cycle INTEGER NOT NULL,
        payload_hash TEXT NOT NULL, report_id TEXT UNIQUE, adjudicated_valid INTEGER NOT NULL DEFAULT 0,
        reason TEXT, actor TEXT, created_at REAL NOT NULL,
        PRIMARY KEY(reviewer,generation,msg_id))""")
    if "phase" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_qa_commissions)")}:
        conn.execute("ALTER TABLE v2_qa_commissions ADD COLUMN phase TEXT")
    if "desk_name" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_qa_commissions)")}:
        conn.execute("ALTER TABLE v2_qa_commissions ADD COLUMN desk_name TEXT")
    conn.execute("""CREATE INDEX IF NOT EXISTS v2_qa_active
        ON v2_qa_commissions(spec_id,surface,cycle,adjudicated_valid)""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS v2_qa_adjudications (
        id INTEGER PRIMARY KEY, report_id TEXT NOT NULL, adjudicated_valid INTEGER NOT NULL,
        actor TEXT NOT NULL, actor_generation TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL)"""
    )
    if "ruling_id" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_qa_adjudications)")}:
        conn.execute("ALTER TABLE v2_qa_adjudications ADD COLUMN ruling_id TEXT")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS v2_qa_adjudication_ruling
        ON v2_qa_adjudications(report_id,ruling_id) WHERE ruling_id IS NOT NULL""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_qa_diagnoses (
        diagnosis_id TEXT PRIMARY KEY, spec_id TEXT NOT NULL, surface TEXT NOT NULL,
        cycle INTEGER NOT NULL, diagnosis TEXT NOT NULL, pivot TEXT NOT NULL,
        actor TEXT NOT NULL, actor_generation TEXT NOT NULL, report_ids TEXT NOT NULL,
        created_at REAL NOT NULL, UNIQUE(spec_id,surface,cycle))""")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(v2_schedules)")}
    for column, kind in (
        ("qa_spec_id", "TEXT"),
        ("qa_surface", "TEXT"),
        ("qa_cycle", "INTEGER"),
        ("qa_owner_generation", "TEXT"),
    ):
        if column not in columns:
            conn.execute(f"ALTER TABLE v2_schedules ADD COLUMN {column} {kind}")


def _session(conn, stream):
    if not isinstance(stream, str) or ":" not in stream:
        return None
    return _session_row(
        conn,
        conn.execute(
            "SELECT * FROM sessions WHERE host=? AND session_name=?",
            stream.split(":", 1),
        ).fetchone(),
    )


def _text(value, field, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise QaError(
            "qa_invalid_request",
            f"{field} must be nonempty text of at most {limit} characters",
        )
    return value


def _scope(msg):
    spec = _text(msg.get("spec_id"), "spec_id", 256)
    surface = msg.get("surface")
    if not isinstance(surface, str) or not surface.strip():
        raise QaError("qa_invalid_request", "surface must be nonempty text")
    cycle = msg.get("cycle", 1)
    if type(cycle) is not int or cycle < 1:
        raise QaError("qa_invalid_request", "cycle must be a positive integer")
    return spec, surface, cycle


def _current(conn, spec, surface):
    row = conn.execute(
        "SELECT cycle FROM v2_qa_surfaces WHERE spec_id=? AND surface=?",
        (spec, surface),
    ).fetchone()
    return row[0] if row else 1


def _unnamed_surface(conn, spec):
    """Count an unnamed review with the spec's one named surface, else one default.

    Surfaces carry no closed state, so every recorded surface of the spec counts
    as open; a `<spec>:` prefix marks a derived default, never a named surface.
    """
    named = [
        r[0]
        for r in conn.execute("SELECT surface FROM v2_qa_surfaces WHERE spec_id=?", (spec,))
        if not r[0].startswith(f"{spec}:")
    ]
    return named[0] if len(named) == 1 else f"{spec}:unknown"


def _rejects(conn, spec, surface, cycle):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM v2_qa_commissions WHERE spec_id=? AND surface=? "
            "AND cycle=? AND adjudicated_valid=1 ORDER BY report_id",
            (spec, surface, cycle),
        )
    ]


def _pending_rejects(conn, spec, surface, cycle):
    """Select one adjudicatable pending reject per open commission."""
    pending = {}
    commissions = conn.execute(
        "SELECT * FROM v2_qa_commissions WHERE spec_id=? AND surface=? "
        "AND cycle=? AND report_id IS NULL",
        (spec, surface, cycle),
    ).fetchall()
    for commission in commissions:
        key = tuple(commission[k] for k in ("reviewer", "generation", "msg_id"))
        reports = conn.execute(
            "SELECT * FROM v2_reports WHERE from_stream_id=? AND session_generation=? "
            "AND status='done' AND qa_verdict='reject' ORDER BY created_at",
            (commission["reviewer"], commission["generation"]),
        )
        for report in reports:
            if not _adjudicatable(conn, report):
                continue
            resolved, _ = _commission_for_report(conn, report)
            if resolved is not None and tuple(
                resolved[k] for k in ("reviewer", "generation", "msg_id")
            ) == key:
                pending[key] = report["report_id"]
                break
    return pending


def _check_cycle(conn, spec, surface, cycle, limits=True):
    current = _current(conn, spec, surface)
    if cycle != current:
        raise QaError(
            "qa_cycle_conflict",
            "expected cycle is stale",
            cycle=current,
            spec_id=spec,
            surface=surface,
        )
    if limits:
        pending = _pending_rejects(conn, spec, surface, cycle)
        if len(pending) >= 2:
            report_ids = sorted(pending.values())
            raise QaError(
                "qa_adjudication_required",
                "adjudicate these reject reports (--valid or --void) before another QA commission",
                spec_id=spec,
                surface=surface,
                cycle=cycle,
                report_ids=report_ids,
                commands=[
                    f"agent-orch spec-issue adjudicate {rid} --spec-id {spec} "
                    f"--surface {surface} --cycle {cycle} --valid|--void --reason '<reason>'"
                    for rid in report_ids
                ],
            )
        reports = _rejects(conn, spec, surface, cycle)
        if len(reports) >= 2:
            raise QaError(
                "qa_dispatch_reject_limit",
                "record spec-issue diagnose with a diagnosis and pivot before another QA commission",
                spec_id=spec,
                surface=surface,
                cycle=cycle,
                report_ids=[r["report_id"] for r in reports],
                diagnosis_owner=_diagnosis_owner(conn, spec, reports),
            )


def _custody_edge(conn, prior, successor):
    """One proven host-transfer handoff: pointer, ready completed seat, generations."""
    if successor.get("handoff_from_stream_id") != prior["stream_id"]:
        return False
    # target is UNIQUE, so at most one seat row can name this successor.
    row = conn.execute(
        "SELECT s.source_generation,s.target_generation FROM v2_host_transfer_seats s "
        "JOIN v2_host_transfers t USING(command_id) "
        "WHERE s.source=? AND s.target=? AND s.ready=1 AND t.state='complete'",
        (prior["stream_id"], successor["stream_id"]),
    ).fetchone()
    return bool(
        row
        and prior["session_generation"]
        and successor["session_generation"]
        and row[0] == prior["session_generation"]
        and row[1] == successor["session_generation"]
    )


def _lane_lead_owns(conn, actor, spec):
    """The verified bound lead of a live lane whose membership names `spec`."""
    from store_work_index import effective_member_ids, effective_membership_ids_conn
    from store_work_lanes import lane_executor_conn
    lanes = [dict(r) for r in conn.execute(
        "SELECT * FROM v2_assistant_composite_lanes WHERE bound_stream_id=? AND bound_generation=? "
        "AND work_state IN ('active','paused','blocked')",
        (actor["stream_id"], actor["session_generation"]))]
    if not lanes:
        return False
    snapshot = effective_membership_ids_conn(conn)
    return any(spec in effective_member_ids(conn, lane, snapshot) and lane_executor_conn(conn, lane)
               for lane in lanes)


def _authorized_lineage(conn, actor, commission):
    """Current ancestors and explicit handoff chains; never a shared tag alone."""
    origin = commission["coordinator"]
    if actor["stream_id"] == origin:
        return actor["session_generation"] == commission["coordinator_generation"]
    seen = set()
    authorities = set()
    cursor = _session(conn, origin)
    # Only the original coordinator generation supplies its ancestor edge.
    if cursor and cursor["session_generation"] == commission["coordinator_generation"]:
        authorities.add(origin)
        while (
            cursor
            and cursor.get("parent_stream_id")
            and cursor["stream_id"] not in seen
        ):
            seen.add(cursor["stream_id"])
            parent = cursor["parent_stream_id"]
            if parent == actor["stream_id"]:
                return True
            authorities.add(parent)
            cursor = _session(conn, parent)
    seen = set()
    cursor = actor
    while cursor and cursor["stream_id"] not in seen:
        seen.add(cursor["stream_id"])
        prior = cursor.get("handoff_from_stream_id")
        if not prior:
            break
        if prior == origin:
            original = _session(conn, origin)
            return bool(
                original
                and original["session_generation"]
                == commission["coordinator_generation"]
            )
        cursor = _session(conn, prior)
    # A verified host-transfer successor of the coordinator or an ancestor.
    current = _session(conn, actor["stream_id"])
    if not current or current["session_generation"] != actor["session_generation"]:
        return False
    seen = set()
    while current["stream_id"] not in seen:
        seen.add(current["stream_id"])
        prior = _session(conn, current.get("handoff_from_stream_id"))
        if not prior or not _custody_edge(conn, prior, current):
            return False
        if prior["stream_id"] in authorities:
            return True
        current = prior
    return False


def _handoff_edge(conn, prior, successor):
    """A recorded handoff pointer; a seat of an unfinished host transfer is not one."""
    if successor.get("handoff_from_stream_id") != prior["stream_id"]:
        return False
    transfer = conn.execute(
        "SELECT 1 FROM v2_host_transfer_seats WHERE source=? AND target=?",
        (prior["stream_id"], successor["stream_id"]),
    ).fetchone()
    return transfer is None or _custody_edge(conn, prior, successor)


def _successors(conn, prior, edge):
    rows = conn.execute("SELECT * FROM sessions WHERE handoff_from_stream_id=?", (prior["stream_id"],))
    return [s for s in (_session_row(conn, r) for r in rows) if s and edge(conn, prior, s)]


def _holders(conn, start, edge, spec, phases):
    """Open role-eligible seats ending each `edge` chain from `start`; a seat
    that handed off is a former owner, never a holder."""
    holders, seen, frontier = set(), set(), list(start)
    while frontier:
        row = frontier.pop()
        if row["stream_id"] in seen:
            continue
        seen.add(row["stream_id"])
        successors = _successors(conn, row, edge)
        if successors:
            frontier.extend(successors)
            continue
        role = str(row.get("role") or "").lower()
        if (
            row.get("status") == "open"
            and row.get("session_generation")
            and role in {"lead", "nexus", "planner"}
            # An unassigned planner, or any planner over a non-SPEC reject, never holds.
            and (role != "planner" or (effective_assignment(row) == spec and phases == {"spec"}))
        ):
            holders.add((row["stream_id"], row["session_generation"]))
    return holders


def _commission_holders(conn, commission, spec, phases):
    """The commissioner or its handoff successor; for a closed commissioner without
    one, a verified host-transfer successor of a proven ancestor."""
    origin = _session(conn, commission["coordinator"])
    if not origin or origin["session_generation"] != commission["coordinator_generation"]:
        return set()
    holders = _holders(conn, [origin], _handoff_edge, spec, phases)
    if holders or origin.get("status") == "open":
        return holders
    seen = {origin["stream_id"]}
    cursor = _session(conn, origin.get("parent_stream_id"))
    while cursor and cursor["stream_id"] not in seen:
        seen.add(cursor["stream_id"])
        holders |= _holders(conn, _successors(conn, cursor, _custody_edge), _custody_edge, spec, phases)
        cursor = _session(conn, cursor.get("parent_stream_id"))
    return holders


def _bound_assistant(conn):
    from store_lifecycle_authority import configured, effective
    from v2_runtime import primary_assistant_name

    binding = configured(conn)
    if not binding or binding["name"] != primary_assistant_name():
        return None
    try:
        authority = effective(conn, binding)
    except ValueError:
        return None
    desk = authority["holder_stream_id"], authority["holder_generation"]
    if not all(desk) or _session(conn, desk[0]).get("role") != "assistant":
        return None
    return binding["name"], desk


def _desk_diagnosis_owner(conn, rejects):
    """Verify the desk at admission and follow only committed primary binding changes."""
    binding = _bound_assistant(conn) if len(rejects) >= 2 else None
    if not binding:
        return None
    name, desk = binding
    for report in rejects:
        origin = report["coordinator"], report["coordinator_generation"]
        if report["desk_name"] is None:
            # Older commissions predate the admission snapshot. Require positive evidence.
            prior = conn.execute(
                "SELECT target_stream_id,target_generation FROM v2_lifecycle_authority_audit "
                "WHERE action='fd_binding_change' AND result='applied' AND created_at<? "
                "ORDER BY id DESC LIMIT 1", (report["created_at"],)
            ).fetchone()
            if not prior or tuple(prior) != origin:
                return None
        elif report["desk_name"] != name:
            return None
        owner = desk
        for change in conn.execute(
            "SELECT prior_stream_id,prior_generation,target_stream_id,target_generation "
            "FROM v2_lifecycle_authority_audit WHERE action='fd_binding_change' "
            "AND result='applied' AND created_at>=? ORDER BY id DESC", (report["created_at"],)
        ):
            if tuple(change[2:]) != owner or not all(change[:2]):
                return None
            owner = tuple(change[:2])
        if owner != origin:
            return None
    return desk


def _diagnosis_owner(conn, spec, rejects):
    """The one recommended diagnosis owner common to every counted commission,
    or why there is none. Shown in the refusal and `show`; also the only caller
    the diagnose spec-carry exception admits."""
    if len(rejects) < 2:
        return None
    desk = _desk_diagnosis_owner(conn, rejects)
    if desk:
        return {"status": "resolved", "stream_id": desk[0], "generation": desk[1]}
    phases = {str(r.get("phase") or "").lower() for r in rejects}
    per_report = {r["report_id"]: _commission_holders(conn, r, spec, phases) for r in rejects}
    common = set.intersection(*per_report.values())
    if len(common) == 1:
        stream, generation = next(iter(common))
        return {"status": "resolved", "stream_id": stream, "generation": generation}
    if common:
        return {
            "status": "ambiguous",
            "reason": "several current owners are common to every counted commission",
            "candidates": sorted(stream for stream, _ in common),
        }
    return {
        "status": "absent",
        "reason": "no open eligible commissioner or verified successor is common to every counted commission",
        "holders": {rid: sorted(stream for stream, _ in held) for rid, held in per_report.items()},
    }


def _owns_diagnosis(conn, row, spec, surface, cycle):
    owner = _diagnosis_owner(conn, spec, _rejects(conn, spec, surface, cycle))
    return bool(
        owner
        and owner["status"] == "resolved"
        and (owner["stream_id"], owner["generation"]) == (row["stream_id"], row["session_generation"])
    )


def _adjudicatable(conn, report):
    """Whether a durable reject carries the existing typed review evidence."""
    if not report or report["status"] != "done" or report["qa_verdict"] != "reject":
        return False
    evidence = json.loads(report["extras"] or "{}").get("qa_review", {})
    from model_routing_qa import bound_report

    return not (
        not isinstance(evidence, dict)
        or not isinstance(evidence.get("reviewed_scope"), str)
        or not evidence["reviewed_scope"].strip()
        or (evidence.get("candidate_identity") != report["target_sha"] and not bound_report(conn, report, evidence))
        or re.fullmatch(
            r"[a-f0-9]{64}", str(evidence.get("gate_evidence_digest") or "")
        ) is None
        or re.fullmatch(r"[a-fA-F0-9]{40}", str(report["target_sha"] or "")) is None
    )


def _commission_for_report(conn, report):
    """Resolve a representative or unambiguous commission within its generation."""
    commissions = conn.execute(
        "SELECT * FROM v2_qa_commissions WHERE reviewer=? AND generation=? ORDER BY msg_id",
        (report["from_stream_id"], report["session_generation"]),
    ).fetchall()
    review = json.loads(report["extras"] or "{}").get("qa_review", {})
    if "commission_msg_id" in review:
        # Explicit repair identity wins over a reused report msg_id (often 0).
        # Never fall back when the requested generation-bound commission is
        # absent or malformed: a typo must not consume another commission.
        msg_id = review["commission_msg_id"]
        if type(msg_id) is not int or msg_id < 0:
            return None, [row["msg_id"] for row in commissions]
        for commission in commissions:
            if commission["msg_id"] == msg_id:
                return commission, [msg_id]
        return None, [row["msg_id"] for row in commissions]
    for commission in commissions:
        if commission["report_id"] == report["report_id"]:
            return commission, [commission["msg_id"]]
    for commission in commissions:
        if commission["msg_id"] == report["msg_id"]:
            return commission, [commission["msg_id"]]
    open_commissions = [row for row in commissions if row["report_id"] is None]
    if len(open_commissions) == 1:
        commission = open_commissions[0]
        return commission, [commission["msg_id"]]
    if not open_commissions and len(commissions) == 1:
        commission = commissions[0]
        return commission, [commission["msg_id"]]
    return None, [row["msg_id"] for row in open_commissions]


class QaStoreMixin:
    async def _resolve_spec_inputs(self, ids, *, warn_single=False, admission=False):
        """Bound submissions, including single-only callers, before to_thread.

        An abandoned worker retains its slot until completion. Missing batch
        entries and exceptions are unavailable, never synchronous fallbacks.
        """
        ids = list(dict.fromkeys(ids))
        if not ids:
            return _SpecLookup({})
        single = self._spec_identity_resolver
        batch = getattr(self, "_spec_identities_resolver", None)
        if not callable(single) and not callable(batch) and warn_single:
            return _SpecLookup({value: None for value in ids})
        if not callable(single) and not callable(batch):
            raise SpecInputsUnavailable("spec_identity_unavailable")
        active = getattr(self, "_spec_workers", 0)
        if active >= 8:
            raise SpecInputsUnavailable("spec_resolution_overloaded")
        self._spec_workers = active + 1
        def singles(values):
            result = {}
            for value in values:
                try:
                    result[value] = single(value)
                except Exception:
                    if not warn_single:
                        raise
                    result[value] = None
            return result
        async def run():
            try:
                service = getattr(batch, "__self__", None)
                if service is not None and hasattr(service, "spec_resolution_snapshot"):
                    from _shared.specs_service import spec_resolution_view
                    view = await spec_resolution_view(service, ids=ids, admission=admission)
                    values = {value: view.canonical_spec_identity(value) for value in ids}
                else:
                    values = await asyncio.to_thread(
                        batch if callable(batch) else singles, ids)
                if not isinstance(values, dict) or any(value not in values for value in ids):
                    raise SpecInputsUnavailable("spec_identity_unavailable")
                return _SpecLookup(values)
            except Exception:
                raise SpecInputsUnavailable("spec_identity_unavailable") from None
            finally:
                self._spec_workers -= 1
        task = asyncio.create_task(run())
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        return await asyncio.shield(task)

    async def _submit_spec_commit(self, callback, *, cancel_owner=None):
        """Do not execute an abandoned queued binding/report/QA write."""
        caller = cancel_owner if cancel_owner is not None else asyncio.current_task()
        abandoned = threading.Event()
        committed = False
        def after_commit():
            nonlocal committed
            committed = True
        def check():
            if committed:
                return
            if abandoned.is_set() or (caller is not None and caller.cancelling()):
                raise asyncio.CancelledError()
        def checked(conn):
            check()
            try:
                # Only the shielded report caller supplies its original owner.
                # Once its first commit succeeds, later cancellation must not
                # interrupt the return path to roster projection. Other callers
                # retain the existing abandonment checks.
                return callback(_SpecCommitConnection(
                    conn, check, after_commit if cancel_owner is not None else None,
                ))
            except BaseException:
                conn.rollback()
                raise
        try:
            return await self.submit(checked)
        except asyncio.CancelledError:
            abandoned.set()
            raise

    def _qa_source(self, conn, spec, surface, actor, reviewer=None, report_id=None):
        commissions = [dict(row) for row in conn.execute(
            "SELECT * FROM v2_qa_commissions WHERE spec_id=? AND surface=? ORDER BY reviewer,generation,msg_id",
            (spec, surface))]
        pending = [actor, reviewer, *(row["coordinator"] for row in commissions)]
        sources = {}
        while pending:
            stream = pending.pop()
            if not stream or stream in sources:
                continue
            row = _session(conn, stream)
            sources[stream] = spec_binding_source(row)
            if row:
                pending.extend((row.get("parent_stream_id"), row.get("handoff_from_stream_id")))
        report = conn.execute("SELECT * FROM v2_reports WHERE report_id=?", (report_id,)).fetchone() if report_id else None
        return (sources, commissions, _current(conn, spec, surface), dict(report) if report else None,
                [dict(row) for row in conn.execute(
                    "SELECT * FROM v2_qa_diagnoses WHERE spec_id=? AND surface=? ORDER BY cycle", (spec, surface))])

    async def _qa_spec_lookup(self, spec, actor, reviewer=None, target_specs=(), *, surface="", report_id=None):
        def capture(conn):
            return self._qa_source(conn, spec, surface, actor, reviewer, report_id)
        source = await self.submit(capture)
        caller, target = source[0].get(actor) or {}, source[0].get(reviewer) or {}
        ids = [spec, *normalize_spec_ids(
            caller.get("qualified_spec_ids") or caller.get("spec_ids"), caller.get("spec_id"))]
        ids += normalize_spec_ids(target.get("spec_ids"), target.get("spec_id")) if reviewer else list(target_specs or ())
        if str(caller.get("role") or "").lower() == "planner" and effective_assignment(caller):
            ids.append(effective_assignment(caller))
        lookup = await self._resolve_spec_inputs(ids)
        def check(conn):
            if capture(conn) != source:
                raise SpecInputsUnavailable("spec_inputs_changed")
        lookup.check = check
        return lookup

    def _qa_actor(self, conn, actor, generation, spec, resolver=None, carry_exempt=None, *, desk_owner=False):
        """Only verified desk ownership can substitute for both role and spec carry."""
        row = _session(conn, actor)
        if (
            not row
            or row.get("status") != "open"
            or row.get("session_generation") != generation
        ):
            raise QaError(
                "qa_unauthorized", "caller lifecycle is not open and verified"
            )
        if not desk_owner and str(row.get("role") or "").lower() not in {"lead", "nexus", "planner"}:
            raise QaError(
                "qa_unauthorized", "a lead, Nexus or assigned SPEC-QA planner is required"
            )
        if not callable(resolver) or resolver(spec) != spec:
            raise QaError(
                "qa_spec_mismatch", "spec_id must be a resolved canonical identity"
            )
        specs = normalize_spec_ids(
            row.get("qualified_spec_ids") or row.get("spec_ids"), row.get("spec_id")
        )
        if not desk_owner and spec not in {resolver(s) for s in specs} and not (carry_exempt and carry_exempt(row)):
            raise QaError("qa_spec_mismatch", "caller does not carry this spec")
        if str(row.get("role") or "").lower() == "planner":
            assigned = effective_assignment(row)
            if not assigned or resolver(assigned) != spec:
                raise QaError("qa_unauthorized", "planner must be assigned this spec")
        return row

    @staticmethod
    def _qa_planner_phase(owner, phase):
        if str(owner.get("role") or "").lower() == "planner" and phase != "spec":
            raise QaError("qa_unauthorized", "planner authority is limited to commissioned SPEC-phase QA")

    async def qa_admit(
        self,
        *,
        scope,
        actor,
        actor_generation,
        reviewer,
        generation,
        msg_id,
        payload_hash,
        target_specs,
        check_only=False,
        existing_reviewer=False,
        prepare_only=False,
        phase=None,
        routing_message=None,
    ):
        scope, target_specs = copy.deepcopy(scope), copy.deepcopy(target_specs)
        routing_message = copy.deepcopy(routing_message or {})
        if type(msg_id) is not int or msg_id < 0:
            raise QaError("qa_invalid_request", "msg_id must be a nonnegative integer")
        if existing_reviewer:
            target = await self.submit(lambda conn: _session(conn, reviewer))
            if not target or target.get("status") != "open":
                raise QaError("qa_reviewer_unavailable", "QA reviewer is not open")
            generation = target.get("session_generation")
        source_owner, source_target = await self.submit(lambda conn: (
            _session(conn, actor) if actor else None,
            _session(conn, reviewer) if existing_reviewer else None))
        identity_inputs = normalize_spec_ids(target_specs)
        for source in (source_owner or {}, source_target or {}):
            identity_inputs += normalize_spec_ids(source.get("qualified_spec_ids") or source.get("spec_ids"),
                                                  source.get("spec_id"))
            if effective_assignment(source):
                identity_inputs.append(effective_assignment(source))
        if isinstance(scope.get("spec_id"), str) and scope["spec_id"].strip():
            identity_inputs += normalize_spec_ids([scope["spec_id"]])
        identity_inputs = list(dict.fromkeys(identity_inputs))
        resolution_available = True
        try:
            identities = (await self._resolve_spec_inputs(identity_inputs, admission=True)).values
        except SpecInputsUnavailable:
            identities, resolution_available = {}, False

        def canonical(value):
            return identities.get(value) or ""

        comparison = None

        def op(conn, *, transaction=True, validate_only=False):
            nonlocal comparison
            import model_routing_qa as routing_qa
            from sessions import VerbError

            audit = None
            if transaction:
                conn.execute("BEGIN IMMEDIATE")
            try:
                owner = _session(conn, actor) if actor else {}
                if actor and (not owner or owner.get("status") != "open" or owner.get("session_generation") != actor_generation):
                    raise QaError("qa_unauthorized", "caller lifecycle is not open and verified")
                target = {"stream_id": reviewer, "session_generation": generation, "phase": phase}
                reviewer_specs = target_specs
                reviewer_phase = phase
                if existing_reviewer:
                    target = _session(conn, reviewer)
                    if not target or target.get("status") != "open" or target.get("session_generation") != generation:
                        raise QaError("qa_reviewer_unavailable", "QA reviewer generation changed")
                    reviewer_phase = target.get("phase")
                    reviewer_specs = normalize_spec_ids(target.get("spec_ids"), target.get("spec_id"))
                if reviewer == actor:
                    raise QaError("qa_spec_mismatch", "reviewer must be independent")
                reviewer_phase = str(reviewer_phase or "").strip().lower() or None
                raw_candidates = normalize_spec_ids(reviewer_specs)
                candidates = {canonical(value) for value in raw_candidates}
                owner_specs = normalize_spec_ids(owner.get("qualified_spec_ids") or owner.get("spec_ids"), owner.get("spec_id"))
                owner_candidates = {canonical(value) for value in owner_specs}
                assigned = canonical(effective_assignment(owner)) if effective_assignment(owner) else ""
                hint = scope.get("spec_id")
                hint_ids = normalize_spec_ids([hint]) if isinstance(hint, str) and hint.strip() else []
                named_given = hint is not None and not (isinstance(hint, str) and not hint.strip())
                prior = None
                if not check_only:
                    prior = conn.execute(
                        "SELECT * FROM v2_qa_commissions WHERE reviewer=? AND generation=? AND msg_id=?",
                        (reviewer, generation, msg_id),
                    ).fetchone()
                # A named target that does not resolve matches nothing, and a
                # malformed or unknown name never falls back to another item.
                # Unavailable resolution keeps admitting the unknown spec.
                named = canonical(hint_ids[0]) if len(hint_ids) == 1 else ""
                if named_given and not named and resolution_available:
                    raise QaError("qa_spec_mismatch", "the named review spec does not resolve")
                if prior:
                    # An exact replay keeps the spec it was first commissioned
                    # on; actor, payload and routing are still compared below.
                    # Naming another item, also on one stored blank, is not
                    # a replay.
                    spec = prior["spec_id"]
                    if named and named != spec:
                        raise QaError("qa_commission_conflict", "review commission cannot be rebound")
                elif (raw_candidates and named_given and resolution_available
                      and (len(raw_candidates) > 1 or "" not in candidates)):
                    # A review keeps the work item it was sent for, which must
                    # be one of the reviewer's. A single item that does not
                    # resolve keeps admitting as before.
                    if not named or named not in candidates:
                        raise QaError("qa_spec_mismatch", "the named review spec is not one of the reviewer's specs")
                    spec = named
                elif raw_candidates:
                    if "" not in candidates and len(candidates) == 1:
                        spec = next(iter(candidates))
                    elif assigned and "" not in candidates and assigned in candidates:
                        spec = assigned
                    else:
                        spec = ""
                elif assigned:
                    spec = assigned
                elif owner_specs and "" not in owner_candidates and len(owner_candidates) == 1:
                    spec = next(iter(owner_candidates))
                elif len(hint_ids) == 1:
                    spec = canonical(hint_ids[0])
                else:
                    spec = ""
                named_surface = scope.get("surface")
                if isinstance(named_surface, str) and named_surface.strip():
                    surface = named_surface.strip()
                elif prior and prior["spec_id"] == spec:
                    # A replay keeps the surface it was first commissioned on.
                    surface = prior["surface"]
                else:
                    surface = _unnamed_surface(conn, spec) if spec else ""
                cycle = _current(conn, spec, surface) if spec or surface else 1
                state = routing_qa.current(conn)
                governed = state["mode"] == "enforce"
                governed_prior = routing_qa.review(conn, reviewer, generation, msg_id) if prior else None
                # A send to an existing reviewer need not name a phase. A planner
                # commissions a spec review only for its own assigned planning work.
                if (existing_reviewer and not reviewer_phase and not routing_message.get("phase")
                        and assigned and assigned == spec and owner.get("role") == "planner"
                        and routing_qa._work_phase(owner) == "spec"):
                    reviewer_phase = prior["phase"] if prior else "spec"
                review_msg = {**routing_message, "phase": reviewer_phase}
                if existing_reviewer and (governed or governed_prior or "routing" in routing_message):
                    audit = dict(revision=state["revision"], role="qa", spec_id=spec, surface=surface,
                                 cycle=cycle, stream_id=reviewer, generation=generation, msg_id=msg_id,
                                 actual=dict(provider=target.get("provider"), model=target.get("effective_model"),
                                             effort=target.get("effective_effort")),
                                 caller_stream_id=actor or None, caller_generation=actor_generation or None)
                    # An already admitted, candidate-bound retry remains readable
                    # after rollback. Never interpret new intent as a legacy send.
                    if not governed and not governed_prior and "routing" in routing_message:
                        raise QaError("routing_inactive", "Use preview until model routing is enabled")
                request_payload_hash = payload_hash
                if governed or governed_prior:
                    declared_phase = routing_message.get("phase")
                    if declared_phase and reviewer_phase and declared_phase != reviewer_phase:
                        raise QaError("qa_invalid_phase", "QA phase conflicts with the target session phase")
                    review_msg["phase"] = reviewer_phase = reviewer_phase or declared_phase or "qa"
                    # Include original declared intent. Policy revision, actor context,
                    # eventual route and transport request ID do not change a replay.
                    import hashlib
                    intent = json.dumps([
                        payload_hash, review_msg.get("qa_cycle"), review_msg.get("routing"),
                        review_msg.get("phase"), bool(review_msg.get("urgent")),
                    ], sort_keys=True, separators=(",", ":"))
                    request_payload_hash = hashlib.sha256(intent.encode()).hexdigest()
                if not check_only:
                    if prior:
                        expected = (
                            actor, actor_generation, spec, surface, request_payload_hash,
                        )
                        if governed_prior and routing_qa._operator(review_msg):
                            expected = ("operator", "operator", spec, surface, request_payload_hash)
                        actual = tuple(prior[k] for k in ("coordinator", "coordinator_generation", "spec_id", "surface", "payload_hash"))
                        if expected != actual:
                            raise QaError("qa_commission_conflict", "review commission cannot be rebound")
                        if governed and not governed_prior:
                            raise QaError("qa_commission_legacy", "legacy commission requires a new candidate-bound message ID")
                        if transaction:
                            conn.commit()
                        result = dict(prior)
                        if governed_prior:
                            result.update(governed=True, duplicate=True, request_id=governed_prior["request_id"],
                                          receipt_id=governed_prior["receipt_id"],
                                          decision_id=governed_prior["decision_id"], revision=governed_prior["revision"],
                                          phase=reviewer_phase, started=bool(governed_prior["started"]))
                        return result
                coordinator, coordinator_generation = actor, actor_generation
                decision = {}
                if governed:
                    if not spec or canonical(review_msg.get("qa_spec_id")) != spec:
                        raise QaError("qa_spec_mismatch", "the review spec must match the verified target scope")
                    provenance = routing_qa.origin(conn, review_msg, owner)
                    if audit:
                        audit.update(candidate=provenance["candidate"], producers=provenance["producers"],
                                     producer_providers=provenance["producer_providers"], phase=reviewer_phase)
                    if (provenance["spec_id"], provenance["surface"], provenance["cycle"]) != (spec, surface, cycle):
                        raise QaError("qa_spec_mismatch", "the admitted QA scope differs from the producer scope")
                    routing_qa.independent(conn, target, provenance, predecessor=review_msg.get("_routing_qa_handoff"))
                    coordinator, coordinator_generation = provenance["owner"], provenance["owner_generation"]
                    repair = False
                    if existing_reviewer:
                        from model_routing import check_reviewer

                        repair = routing_qa.repair_eligible(conn, reviewer, generation, provenance)
                        review_msg["_routing_meter"] = getattr(self, "routing_meter", {})
                        decision = check_reviewer(conn, review_msg, target, owner, repair=repair) or {}
                        review_msg["_model_routing"] = decision
                if spec or surface:
                    _check_cycle(conn, spec, surface, cycle, limits=True)
                if not check_only and not validate_only:
                    _text(generation, "reviewer generation", 256)
                    if spec or surface:
                        conn.execute("INSERT OR IGNORE INTO v2_qa_surfaces VALUES (?,?,1)", (spec, surface))
                    binding = _bound_assistant(conn)
                    desk_name = binding[0] if binding and binding[1] == (coordinator, coordinator_generation) else ""
                    conn.execute(
                        "INSERT INTO v2_qa_commissions "
                        "(reviewer,generation,msg_id,coordinator,coordinator_generation,spec_id,surface,cycle,payload_hash,created_at,phase,desk_name) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (reviewer, generation, msg_id, coordinator, coordinator_generation, spec, surface,
                         cycle, request_payload_hash, time.time(), reviewer_phase, desk_name),
                    )
                    if governed:
                        routing_qa.admit_review(conn, review_msg, target, provenance, msg_id,
                                                revision=state["revision"], repair=repair)
                if transaction:
                    conn.commit()
                    if existing_reviewer and state["mode"] == "compare" and not (check_only or validate_only):
                        from model_routing import compare_reviewer
                        comparison = compare_reviewer(
                            conn, state, dict(review_msg, qa_spec_id=spec, qa_surface=surface, qa_cycle=cycle),
                            target, owner, msg_id)
                result = {"spec_id": spec, "surface": surface, "cycle": cycle,
                          "coordinator_generation": coordinator_generation, "generation": generation}
                if governed:
                    result.update(governed=True, coordinator=coordinator, msg_id=msg_id,
                                  phase=reviewer_phase, request_id=review_msg.get("request_id"),
                                  decision_id=decision.get("decision_id"), revision=state["revision"])
                return result
            except BaseException as exc:
                if transaction:
                    conn.rollback()
                    if audit and isinstance(exc, (QaError, VerbError)) and not (validate_only or check_only):
                        # Keep the refusal, never any partially admitted commission.
                        import uuid
                        import model_routing_store as decisions
                        failure = dict(audit, decision_id=uuid.uuid4().hex, outcome="refused", error_code=exc.code)
                        conn.execute("BEGIN IMMEDIATE")
                        decisions.record(conn, failure)
                        conn.commit()
                        exc.extra.update(decision_id=failure["decision_id"], revision=state["revision"])
                raise

        if prepare_only:
            await self._submit_spec_commit(lambda conn: op(conn, validate_only=True))
            return lambda conn: op(conn, transaction=False)
        result = await self._submit_spec_commit(op)
        if comparison:
            self.model_routing.comparisons.offer(comparison)
        return result

    async def qa_issue(self, verb, msg, *, actor="", actor_generation="", ruling_authority=False):
        """`ruling_authority` is set only by qa_dispatch after it verified the
        bound front desk or the operator for a frame carrying `ruling_id`."""
        msg = copy.deepcopy(msg)
        spec, surface, cycle = _scope(msg)

        def op(conn):
            conn.execute("BEGIN IMMEDIATE")
            try:
                if verb == "show":
                    current = _current(conn, spec, surface)
                    rejects = _rejects(conn, spec, surface, current)
                    result = {
                        "spec_id": spec,
                        "surface": surface,
                        "cycle": current,
                        "report_ids": [r["report_id"] for r in rejects],
                        "diagnosis_owner": _diagnosis_owner(conn, spec, rejects),
                        "commissions": [
                            dict(r)
                            for r in conn.execute(
                                "SELECT * FROM v2_qa_commissions WHERE spec_id=? AND surface=? ORDER BY created_at",
                                (spec, surface),
                            )
                        ],
                        "diagnoses": [
                            dict(r)
                            for r in conn.execute(
                                "SELECT * FROM v2_qa_diagnoses WHERE spec_id=? AND surface=? ORDER BY cycle",
                                (spec, surface),
                            )
                        ],
                        "adjudications": [
                            dict(r)
                            for r in conn.execute(
                                "SELECT a.* FROM v2_qa_adjudications a WHERE a.report_id IN "
                                "(SELECT report_id FROM v2_qa_commissions WHERE spec_id=? AND surface=? "
                                "AND report_id IS NOT NULL) ORDER BY a.id",
                                (spec, surface),
                            )
                        ],
                    }
                else:
                    resolve.check(conn)
                    ruling_id = (_text(msg.get("ruling_id"), "ruling_id", 128)
                                 if ruling_authority and verb == "adjudicate" else None)
                    # Only diagnosis accepts a desk commission verified for every counted report.
                    exempt = ((lambda row: _owns_diagnosis(conn, row, spec, surface, cycle))
                              if verb == "diagnose" else None)
                    desk_owner = False
                    if verb == "diagnose":
                        rejects = _rejects(conn, spec, surface, cycle)
                        desk_owner = (actor, actor_generation) == _desk_diagnosis_owner(conn, rejects)
                    caller = None if ruling_id else self._qa_actor(conn, actor, actor_generation, spec, resolve,
                                                                   carry_exempt=exempt, desk_owner=desk_owner)
                    if verb == "adjudicate":
                        report_id = _text(msg.get("report_id"), "report_id", 256)
                        valid = msg.get("adjudicated_valid")
                        if type(valid) is not bool:
                            raise QaError(
                                "qa_invalid_request",
                                "adjudicated_valid must be boolean",
                            )
                        reason = _text(msg.get("reason"), "reason")
                        report = conn.execute(
                            "SELECT * FROM v2_reports WHERE report_id=?", (report_id,)
                        ).fetchone()
                        if not _adjudicatable(conn, report):
                            if (
                                not report
                                or report["status"] != "done"
                                or report["qa_verdict"] != "reject"
                            ):
                                raise QaError(
                                    "qa_report_invalid",
                                    "a durable done reject report is required",
                                )
                            raise QaError(
                                "qa_report_invalid",
                                "report must bind candidate, reviewed scope and gate evidence digest",
                            )
                        commission, candidate_msg_ids = _commission_for_report(conn, report)
                        if not commission or tuple(
                            commission[k] for k in ("spec_id", "surface", "cycle")
                        ) != (spec, surface, cycle):
                            raise QaError(
                                "qa_report_binding_mismatch",
                                "report generation/commission does not match scope",
                                candidate_msg_ids=candidate_msg_ids,
                            )
                        if caller is not None:
                            self._qa_planner_phase(caller, commission["phase"])
                        # A desk/operator ruling, or the bound lead of the lane that
                        # owns the spec, reaches a commission outside its lineage.
                        if report["from_stream_id"] == actor or (
                            caller is not None and commission["coordinator"]
                            and not _authorized_lineage(conn, caller, commission)
                            and not _lane_lead_owns(conn, caller, spec)
                        ):
                            raise QaError(
                                "qa_unauthorized",
                                "caller does not own this QA commission",
                            )
                        if commission["report_id"] not in (None, report_id):
                            raise QaError(
                                "qa_commission_report_conflict",
                                "commission already selected its representative report",
                                report_id=commission["report_id"],
                            )
                        prior = conn.execute(
                            "SELECT * FROM v2_qa_adjudications WHERE report_id=? AND ruling_id=?",
                            (report_id, ruling_id),
                        ).fetchone() if ruling_id else None
                        if prior is not None and bool(prior["adjudicated_valid"]) != valid:
                            raise QaError(
                                "qa_ruling_conflict",
                                "ruling already recorded a different verdict for this report",
                                ruling_id=ruling_id,
                            )
                        changed = prior is None and (
                            commission["report_id"] is None
                            or bool(commission["adjudicated_valid"]) != valid
                        )
                        if changed:
                            conn.execute(
                                "UPDATE v2_qa_commissions SET report_id=?,adjudicated_valid=?,reason=?,actor=? WHERE reviewer=? AND generation=? AND msg_id=?",
                                (
                                    report_id,
                                    int(valid),
                                    reason,
                                    actor,
                                    commission["reviewer"],
                                    commission["generation"],
                                    commission["msg_id"],
                                ),
                            )
                        if changed or (ruling_id and prior is None):
                            # A ruling is recorded even when the verdict is unchanged;
                            # the commission row is then left untouched.
                            conn.execute(
                                "INSERT INTO v2_qa_adjudications(report_id,adjudicated_valid,actor,actor_generation,reason,created_at,ruling_id) VALUES(?,?,?,?,?,?,?)",
                                (
                                    report_id,
                                    int(valid),
                                    actor,
                                    actor_generation,
                                    reason,
                                    time.time(),
                                    ruling_id,
                                ),
                            )
                        result = {
                            "report_id": report_id,
                            "adjudicated_valid": valid,
                            "spec_id": spec,
                            "surface": surface,
                            "cycle": cycle,
                            "changed": changed,
                        }
                        if ruling_id:
                            stored = prior or conn.execute(
                                "SELECT * FROM v2_qa_adjudications WHERE report_id=? AND ruling_id=?",
                                (report_id, ruling_id),
                            ).fetchone()
                            result.update(ruling_id=ruling_id, replayed=prior is not None,
                                          adjudication=dict(stored))
                    elif verb == "diagnose":
                        ident = _text(msg.get("diagnosis_id"), "diagnosis_id", 128)
                        diagnosis = _text(msg.get("diagnosis"), "diagnosis")
                        pivot = _text(msg.get("pivot"), "pivot")
                        for counted in rejects:
                            self._qa_planner_phase(caller, counted["phase"])
                        prior = conn.execute(
                            "SELECT * FROM v2_qa_diagnoses WHERE diagnosis_id=?",
                            (ident,),
                        ).fetchone()
                        if prior:
                            if tuple(
                                prior[k]
                                for k in (
                                    "spec_id",
                                    "surface",
                                    "cycle",
                                    "diagnosis",
                                    "pivot",
                                    "actor",
                                    "actor_generation",
                                )
                            ) != (
                                spec,
                                surface,
                                cycle,
                                diagnosis,
                                pivot,
                                actor,
                                actor_generation,
                            ):
                                raise QaError(
                                    "qa_diagnosis_conflict",
                                    "diagnosis id has different content",
                                )
                            result = dict(prior)
                        else:
                            _check_cycle(conn, spec, surface, cycle, False)
                            if len(rejects) < 2:
                                raise QaError(
                                    "qa_diagnosis_not_required",
                                    "two valid rejects are required",
                                )
                            if not desk_owner and not all(
                                _authorized_lineage(conn, caller, r) for r in rejects
                            ):
                                raise QaError(
                                    "qa_unauthorized",
                                    "caller does not own the counted commissions",
                                )
                            ids = json.dumps([r["report_id"] for r in rejects])
                            conn.execute(
                                "INSERT INTO v2_qa_diagnoses VALUES(?,?,?,?,?,?,?,?,?,?)",
                                (
                                    ident,
                                    spec,
                                    surface,
                                    cycle,
                                    diagnosis,
                                    pivot,
                                    actor,
                                    actor_generation,
                                    ids,
                                    time.time(),
                                ),
                            )
                            conn.execute(
                                "UPDATE v2_qa_surfaces SET cycle=cycle+1 WHERE spec_id=? AND surface=?",
                                (spec, surface),
                            )
                            result = {
                                "diagnosis_id": ident,
                                "spec_id": spec,
                                "surface": surface,
                                "cycle": cycle,
                                "report_ids": ids,
                            }
                        result["next_cycle"] = cycle + 1
                    else:
                        raise QaError("qa_invalid_request", "unknown spec-issue verb")
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise

        if verb == "show":
            return await self.submit(op)
        for attempt in range(2):
            try:
                resolve = await self._qa_spec_lookup(spec, actor, surface=surface, report_id=msg.get("report_id"))
                return await self._submit_spec_commit(op)
            except SpecInputsUnavailable as exc:
                if attempt:
                    raise QaError("qa_spec_unavailable", str(exc)) from None
