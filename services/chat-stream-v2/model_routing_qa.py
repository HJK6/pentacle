"""Verified producer provenance and candidate-bound QA on the daemon Store."""

from __future__ import annotations

import json
import re
import time

from store_qa import QaError, _current, _lane_lead_owns, _session
from store_specs import effective_assignment

CLASSES = ("routine", "medium", "high", "very_high")
DIGEST = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)
SPEC = re.compile(r"spec_[a-z0-9][a-z0-9_-]*__[a-z0-9][a-z0-9_-]*")
PRODUCERS = "v2_model_routing_qa_producers"
PREDECESSORS = "v2_model_routing_qa_predecessors"
CANDIDATES = "v2_model_routing_qa_candidates"
REVIEWS = "v2_model_routing_qa_reviews"
MIGRATION = "v2_model_routing_qa_migration"
ATTESTATIONS = "v2_model_routing_qa_attestations"


def install(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {PRODUCERS} (
        spec_id TEXT NOT NULL, work_phase TEXT NOT NULL, stream_id TEXT NOT NULL,
        generation TEXT NOT NULL, provider TEXT, model TEXT, complexity TEXT,
        kind TEXT NOT NULL, role TEXT, commissioner TEXT, commissioner_generation TEXT, accepted_at REAL NOT NULL,
        PRIMARY KEY(spec_id,work_phase,stream_id,generation))""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {PREDECESSORS} (
        stream_id TEXT NOT NULL, generation TEXT NOT NULL, prior_stream TEXT NOT NULL,
        prior_generation TEXT NOT NULL, review_only INTEGER NOT NULL,
        PRIMARY KEY(stream_id,generation))""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS {PREDECESSORS}_prior
        ON {PREDECESSORS}(prior_stream,prior_generation)""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {CANDIDATES} (
        spec_id TEXT NOT NULL, work_phase TEXT NOT NULL, candidate TEXT NOT NULL,
        owner TEXT NOT NULL, owner_generation TEXT NOT NULL, submissions TEXT NOT NULL,
        evidence_ref TEXT, reason TEXT, created_at REAL NOT NULL,
        PRIMARY KEY(spec_id,work_phase,candidate))""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {REVIEWS} (
        reviewer TEXT NOT NULL, generation TEXT NOT NULL, msg_id INTEGER NOT NULL,
        spec_id TEXT NOT NULL, surface TEXT NOT NULL, cycle INTEGER NOT NULL,
        work_phase TEXT NOT NULL, candidate TEXT NOT NULL, producers TEXT NOT NULL,
        providers TEXT NOT NULL, producer_complexity TEXT, complexity TEXT NOT NULL, risk TEXT NOT NULL,
        reviewer_provider TEXT, reviewer_model TEXT, reviewer_effort TEXT,
        request_id TEXT, receipt_id TEXT, decision_id TEXT, revision INTEGER NOT NULL,
        repair INTEGER NOT NULL, started INTEGER NOT NULL, superseded INTEGER NOT NULL DEFAULT 0,
        report_id TEXT UNIQUE,
        PRIMARY KEY(reviewer,generation,msg_id))""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS {REVIEWS}_scope
        ON {REVIEWS}(spec_id,surface,cycle,work_phase)""")
    conn.execute(f"""CREATE UNIQUE INDEX IF NOT EXISTS {REVIEWS}_send
        ON {REVIEWS}(reviewer,generation,request_id) WHERE receipt_id IS NOT NULL""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {MIGRATION} (
        spec_id TEXT NOT NULL, work_phase TEXT NOT NULL, stream_id TEXT NOT NULL,
        generation TEXT NOT NULL, provider TEXT, model TEXT,
        PRIMARY KEY(spec_id,work_phase,stream_id,generation))""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {ATTESTATIONS} (
        spec_id TEXT NOT NULL, work_phase TEXT NOT NULL, candidate TEXT NOT NULL,
        actor TEXT NOT NULL, generation TEXT NOT NULL, evidence_ref TEXT NOT NULL, reason TEXT NOT NULL,
        submissions TEXT NOT NULL, confirmed_at REAL NOT NULL)""")


def current(conn):
    from model_routing_store import current as routing_current
    return routing_current(conn)


def _identity(row):
    return row.get("stream_id"), row.get("session_generation")


def _work_phase(row):
    return "spec" if row.get("phase") in {"spec", "analysis", "planning", "planner"} or (
        not row.get("phase") and row.get("role") == "planner") else "implementation"


def _review_phase(msg):
    phase = msg.get("phase") or "qa"
    if phase not in {"spec", "qa"}:
        raise QaError("qa_invalid_phase", "QA phase must be spec or qa")
    return "spec" if phase == "spec" else "implementation"


def _review_launch(msg, row):
    return bool(msg.get("_routing_qa_handoff") or any(msg.get(key) is not None for key in (
        "qa_spec_id", "qa_surface", "qa_cycle")) or row.get("role") == "qa" or row.get("phase") == "qa")


def snapshot_legacy(conn):
    """Freeze discoverable legacy assignments before session rows can change."""
    initialized = conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES ('model_routing_qa.snapshot','1')")
    if initialized.rowcount != 1:
        return
    for raw in conn.execute("""SELECT host,session_name FROM sessions
        WHERE assigned_spec_id IS NOT NULL OR spec_id IS NOT NULL"""):
        row = _session(conn, f"{raw['host']}:{raw['session_name']}")
        if not row or _review_launch({}, row):
            continue
        sid, generation = _identity(row)
        spec = effective_assignment(row)
        if spec and generation:
            conn.execute(f"INSERT OR IGNORE INTO {MIGRATION} VALUES (?,?,?,?,?,?)",
                         (spec, _work_phase(row), sid, generation, row.get("provider"), row.get("effective_model")))


def _desk(conn, actor):
    from work_attendance import attendance_desk_conn

    try:
        return bool(actor and _identity(actor) == attendance_desk_conn(conn))
    except ValueError:
        return False


def _operator(msg):
    from model_routing_rpc import direct
    return direct(msg.get("_auth_context") or {})


def check_coordination(conn, msg, actor):
    """An optional coordination designation is a work authority decision."""
    if msg.get("coordination_only") is not None and type(msg["coordination_only"]) is not bool:
        raise QaError("qa_coordination_invalid", "coordination_only must be boolean")
    if msg.get("coordination_only") and not (_operator(msg) or _desk(conn, actor)):
        raise QaError("qa_coordination_unauthorized", "coordination designation requires the operator or current desk")


def _add_participant(conn, row, spec, phase, kind, *, resolved=None, actor=None):
    sid, generation = _identity(row)
    resolved, actor = resolved or {}, actor or {}
    provider = row.get("provider") or resolved.get("provider")
    model = row.get("effective_model") or resolved.get("model")
    complexity = resolved.get("complexity")
    if complexity not in CLASSES:
        complexity = None
    conn.execute(f"""INSERT INTO {PRODUCERS} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(spec_id,work_phase,stream_id,generation) DO UPDATE SET
        provider=COALESCE({PRODUCERS}.provider,excluded.provider),
        model=COALESCE({PRODUCERS}.model,excluded.model),
        complexity=COALESCE({PRODUCERS}.complexity,excluded.complexity),
        kind=CASE WHEN {PRODUCERS}.kind='coordination' THEN excluded.kind ELSE {PRODUCERS}.kind END
        """, (spec, phase, sid, generation, provider, model, complexity, kind, row.get("role"),
              actor.get("stream_id") or row.get("commissioner_stream_id"),
              actor.get("session_generation") or row.get("commissioner_generation"), time.time()))


def record(conn, row, msg):
    """Append only from accepted spawn/assignment transactions using resolved facts."""
    sid, generation = _identity(row)
    if not sid or not generation:
        return
    review_only = _review_launch(msg, row) and not msg.get("_routing_qa_assignment")
    predecessor = msg.get("_routing_qa_predecessor") or msg.get("_routing_qa_handoff") or {}
    prior = predecessor.get("stream_id"), predecessor.get("generation")
    if all(prior) and prior != (sid, generation):
        conn.execute(f"INSERT OR IGNORE INTO {PREDECESSORS} VALUES (?,?,?,?,?)",
                     (sid, generation, *prior, int(review_only)))
    if review_only:
        finish_handoff(conn, row, msg)
        return
    spec = effective_assignment(row)
    if not spec:
        return
    auth = msg.get("_auth_context") or {}
    actor = _session(conn, auth.get("stream_id")) if auth.get("token_verified") else None
    if actor and actor["session_generation"] != auth.get("session_generation"):
        actor = None
    if _operator(msg):
        actor = {"stream_id": "operator", "session_generation": "operator"}
    kind = "work"
    if msg.get("coordination_only") is True:
        if _operator(msg) or _desk(conn, actor):
            kind = "coordination"
    resolved = msg.get("_routing_qa_resolution") or {}
    if msg.get("_routing_qa_assignment") and "complexity" not in resolved:
        facts = conn.execute(f"""SELECT complexity FROM {PRODUCERS}
            WHERE stream_id=? AND generation=? AND complexity IS NOT NULL""", (sid, generation))
        classes = [entry[0] for entry in facts if entry[0] in CLASSES]
        if classes:
            resolved = {**resolved, "complexity": max(classes, key=CLASSES.index)}
    phase = _work_phase(row)
    if all(prior):
        # An inherited assignment may use a different launch phase; retain the
        # phase and complexity of the earlier work in addition to new work.
        for entry in conn.execute(f"""SELECT work_phase,complexity FROM {PRODUCERS}
            WHERE spec_id=? AND stream_id=? AND generation=? AND kind!='coordination'""", (spec, *prior)):
            classes = [value for value in (entry["complexity"], resolved.get("complexity")) if value in CLASSES]
            inherited = {**resolved, "complexity": max(classes, key=CLASSES.index) if classes else None}
            _add_participant(conn, row, spec, entry["work_phase"], "work", resolved=inherited, actor=actor)
    parent = row.get("commissioner_stream_id"), row.get("commissioner_generation")
    inherited = [] if row.get("phase") or not all(parent) or kind == "coordination" else conn.execute(
        f"""SELECT DISTINCT work_phase FROM {PRODUCERS}
            WHERE spec_id=? AND stream_id=? AND generation=? AND kind!='coordination'""", (spec, *parent)).fetchall()
    for work_phase in {entry[0] for entry in inherited} or {phase}:
        _add_participant(conn, row, spec, work_phase, kind, resolved=resolved, actor=actor)


def record_assignment(conn, row, msg, spec):
    """A successful explicit assign call commissions production for the spec."""
    auth = msg.get("_auth_context") or {}
    if not (_operator(msg) or auth.get("token_verified")):
        if current(conn)["mode"] == "enforce":
            raise QaError("qa_unauthorized", "governed assignment requires a verified caller")
        return
    actor = _session(conn, auth.get("stream_id")) if auth.get("token_verified") else None
    if not _operator(msg) and (
            not actor or actor["status"] != "open" or actor["session_generation"] != auth.get("session_generation")):
        if current(conn)["mode"] == "enforce":
            raise QaError("qa_unauthorized", "assignment caller generation changed")
        return
    if current(conn)["mode"] == "enforce":
        check_coordination(conn, msg, actor)
    record(conn, {**row, "assigned_spec_id": spec}, {**msg, "_routing_qa_assignment": True})


def _producer_ids(values):
    if not isinstance(values, list) or not values or len(values) > 256:
        raise QaError("qa_producer_required", "supply the verified producer stream and generation for this candidate")
    identities = set()
    for item in values:
        if not isinstance(item, dict) or set(item) != {"stream_id", "generation"}:
            raise QaError("qa_producer_invalid", "each producer needs only a stream_id and generation")
        sid, gen = item["stream_id"], item["generation"]
        if (not isinstance(sid, str) or sid.count(":") != 1 or not all(sid.split(":"))
                or not isinstance(gen, str) or not gen.strip() or max(len(sid), len(gen)) > 256):
            raise QaError("qa_producer_invalid", "producer stream or generation is invalid")
        identities.add((sid, gen))
    return identities


def _wire_ids(identities):
    return [{"stream_id": sid, "generation": generation} for sid, generation in sorted(identities)]


def _candidate(conn, spec, phase, candidate):
    return conn.execute(f"""SELECT * FROM {CANDIDATES}
        WHERE spec_id=? AND work_phase=? AND candidate=?""", (spec, phase, candidate)).fetchone()


def _live_actor(conn, msg, actor, spec, phase):
    sid, generation = _identity(actor)
    if not sid and _operator(msg):
        return {"stream_id": "operator", "session_generation": "operator"}
    current_actor = _session(conn, sid)
    if not current_actor or current_actor["status"] != "open" or _identity(current_actor) != (sid, generation):
        raise QaError("qa_unauthorized", "candidate submission requires the current verified work owner")
    if _desk(conn, current_actor) or _lane_lead_owns(conn, current_actor, spec):
        return current_actor
    role = current_actor.get("role")
    if (effective_assignment(current_actor) != spec
            or role not in {"lead", "nexus", "planner"}
            or (role == "planner" and phase != "spec")):
        raise QaError("qa_unauthorized", "candidate submission requires the current verified work owner")
    return current_actor


def _participants(conn, spec, phase):
    return {(row["stream_id"], row["generation"]): dict(row) for row in conn.execute(
        f"SELECT * FROM {PRODUCERS} WHERE spec_id=? AND work_phase=? AND kind!='coordination'", (spec, phase))}


def _lineage(conn, identities, *, production_only=False, predecessors_only=False):
    """Use exact generation edges; stale stream names do not inherit authority."""
    seen, pending = set(), list(identities)
    condition = " AND review_only=0" if production_only else ""
    while pending:
        sid, generation = edge = pending.pop()
        if edge in seen:
            continue
        seen.add(edge)
        predecessors = conn.execute(
            f"SELECT prior_stream,prior_generation FROM {PREDECESSORS} WHERE stream_id=? AND generation=?{condition}", edge)
        pending.extend(tuple(row) for row in predecessors)
        if not production_only:
            pending.extend(tuple(row) for row in conn.execute(
                """SELECT t.source,t.source_generation FROM v2_host_transfer_seats t
                   JOIN v2_host_transfers b USING(command_id)
                   WHERE t.target=? AND t.target_generation=? AND t.ready=1 AND b.state='complete'""", edge))
        if not predecessors_only:
            pending.extend(tuple(row) for row in conn.execute(
                f"SELECT stream_id,generation FROM {PREDECESSORS} WHERE prior_stream=? AND prior_generation=?{condition}",
                (sid, generation)))
    return seen


def independent(conn, reviewer, provenance, *, predecessor=None):
    identities = _producer_ids(provenance["producers"])
    reviewer_lineage = _lineage(conn, {_identity(reviewer)}, predecessors_only=True)
    if predecessor:
        reviewer_lineage |= _lineage(conn, {(predecessor.get("stream_id"), predecessor.get("generation"))},
                                    predecessors_only=True)
    if identities & reviewer_lineage:
        raise QaError("qa_reviewer_is_producer", "the reviewer or its predecessor produced this work")


def _unattributed_packets(conn, spec, attributed):
    rows = conn.execute("""SELECT watch_id,tag FROM v2_external_work_packets
        WHERE spec_id=? AND state NOT IN ('ignored','unlinked')""", (spec,))
    return {(row["watch_id"], row["tag"]) for row in rows} - attributed


def _context(conn, spec, phase, candidate, submitted, saved):
    participants = _participants(conn, spec, phase)
    if saved:
        attestation = json.loads(saved["submissions"])
        submitted |= _producer_ids(attestation["producers"])
        packets = {tuple(pair) for pair in attestation.get("packets", [])}
    else:
        packets = set()
    if _unattributed_packets(conn, spec, packets):
        raise QaError("qa_external_producer_unverified", "the linked external work packet needs candidate and producer evidence")
    missing_legacy = conn.execute(f"""SELECT 1 FROM {MIGRATION} m WHERE m.spec_id=? AND m.work_phase=?
        AND NOT EXISTS (SELECT 1 FROM {PRODUCERS} p WHERE p.spec_id=m.spec_id AND p.work_phase=m.work_phase
                        AND p.stream_id=m.stream_id AND p.generation=m.generation) LIMIT 1""", (spec, phase)).fetchone()
    if missing_legacy:
        raise QaError("qa_legacy_unconfirmed", "the owner must confirm the recovered producer assignments")
    if submitted - participants.keys():
        raise QaError("qa_producer_unverified", "a submitted producer generation has no verified assignment for this work")
    identities = _lineage(conn, participants, production_only=True, predecessors_only=True)
    # Older predecessors without an assignment record require a verified
    # migration. An already recorded different work scope is not participation.
    for sid, gen in identities - participants.keys():
        recorded = conn.execute(f"SELECT 1 FROM {PRODUCERS} WHERE stream_id=? AND generation=? LIMIT 1", (sid, gen)).fetchone()
        if not recorded:
            raise QaError("qa_producer_unverified", "a contributing generation has no recoverable assignment")
    if not participants:
        raise QaError("qa_producer_required", "there is no verified producer for this work")
    providers = sorted({row["provider"] for row in participants.values()}, key=lambda value: value or "")
    classes = [row["complexity"] for row in participants.values() if row["complexity"] in CLASSES]
    return {"spec_id": spec, "work_phase": phase, "candidate": candidate, "producers": _wire_ids(participants),
            "producer_providers": providers, "producer_complexity": max(classes, key=CLASSES.index) if classes else None}


def _scope(msg):
    routing = msg.get("routing")
    routing = routing if isinstance(routing, dict) else {}
    spec, surface, cycle = (msg.get(key) for key in ("qa_spec_id", "qa_surface", "qa_cycle"))
    if (not isinstance(spec, str) or not SPEC.fullmatch(spec) or not isinstance(surface, str)
            or not surface.strip() or len(surface) > 256 or type(cycle) is not int or cycle < 1):
        raise QaError("qa_scope_required", "governed QA requires a canonical spec, named surface and explicit cycle")
    digest = routing.get("candidate")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise QaError("qa_candidate_required", "governed QA requires the exact 40- or 64-hex candidate")
    return spec, surface.strip(), cycle, _review_phase(msg), digest.lower(), _producer_ids(routing.get("producers"))


def origin(conn, msg, actor):
    """Read the currently verified producer union and its candidate binding."""
    spec, surface, cycle, phase, candidate, submitted = _scope(msg)
    if cycle != _current(conn, spec, surface):
        raise QaError("qa_cycle_changed", "review cycle changed; fetch the current scope and retry")
    if handoff := msg.get("_routing_qa_handoff"):
        source = _session(conn, handoff.get("stream_id"))
        saved = _latest(conn, handoff.get("stream_id"), handoff.get("generation"),
                        scope=(spec, surface, cycle, phase))
        if (not source or source["status"] != "open" or source["session_generation"] != handoff.get("generation")
                or not saved or tuple(saved[key] for key in ("spec_id", "surface", "cycle", "work_phase", "candidate"))
                != (spec, surface, cycle, phase, candidate)):
            raise QaError("qa_handoff_stale", "the predecessor no longer holds this review commission")
        owner = {"stream_id": saved["coordinator"], "session_generation": saved["coordinator_generation"]}
    else:
        owner = _live_actor(conn, msg, actor, spec, phase)
    saved = _candidate(conn, spec, phase, candidate)
    provenance = _context(conn, spec, phase, candidate, submitted, saved)
    return {**provenance, "surface": surface, "cycle": cycle, "owner": owner["stream_id"],
            "owner_generation": owner["session_generation"], "submissions": _wire_ids(submitted)}


def _latest(conn, sid, gen, *, scope=None):
    values = [sid, gen]
    clause = ""
    if scope is not None:
        clause = " AND q.spec_id=? AND q.surface=? AND q.cycle=? AND q.work_phase=?"
        values.extend(scope)
    return conn.execute(f"""SELECT q.*,c.coordinator,c.coordinator_generation,c.phase,c.created_at
        FROM {REVIEWS} q JOIN v2_qa_commissions c USING(reviewer,generation,msg_id)
        WHERE q.reviewer=? AND q.generation=? AND q.started=1 AND q.superseded=0{clause}
        ORDER BY c.created_at DESC,c.msg_id DESC LIMIT 1""", values).fetchone()


def _review_decision(conn, review):
    if not review or not review["decision_id"]:
        return {}
    record = conn.execute("SELECT receipt FROM routing_decisions WHERE decision_id=?",
                          (review["decision_id"],)).fetchone()
    if not record:
        raise QaError("qa_commission_stale", "missing routing decision for this review")
    return json.loads(record[0])


def repair_assignment(conn, target, origin):
    scope = tuple(origin[k] for k in ("spec_id", "surface", "cycle", "work_phase"))
    return _review_decision(conn, _latest(conn, *_identity(target), scope=scope)).get("assignment")


def handoff_intent(conn, source):
    """The verified predecessor supplies its outstanding scope and saved intent."""
    sid, gen = _identity(source)
    outstanding = conn.execute(f"""SELECT q.*,c.phase FROM {REVIEWS} q
        JOIN v2_qa_commissions c USING(reviewer,generation,msg_id)
        JOIN v2_qa_surfaces b ON q.spec_id=b.spec_id AND q.surface=b.surface AND q.cycle=b.cycle
        WHERE q.reviewer=? AND q.generation=? AND q.started=1 AND q.superseded=0 AND q.report_id IS NULL
        LIMIT 2""", (sid, gen)).fetchall()
    if not outstanding:
        return None
    if len(outstanding) != 1:
        raise QaError("qa_handoff_ambiguous", "multiple outstanding review commissions need explicit replacement")
    saved = outstanding[0]
    producers = json.loads(saved["producers"])
    # The commission stores the declaration used for grant matching. Its
    # exact decision, not a generic session launch, carries the effective floor.
    decision = _review_decision(conn, saved)
    assignment = decision.get("assignment")
    minimum = decision.get("complexity")
    if not saved["decision_id"] and "assignment_rules" not in (current(conn).get("policy") or {}):
        minimum = saved["complexity"]
    if minimum not in CLASSES:
        raise QaError("qa_commission_stale", "missing effective complexity for this review")
    return {
        "qa_spec_id": saved["spec_id"], "qa_surface": saved["surface"], "qa_cycle": saved["cycle"],
        "phase": saved["phase"] or "qa",
        "_routing_qa_handoff": {"stream_id": sid, "generation": gen, "minimum": minimum},
        "routing": {"version": 1, "complexity": saved["complexity"], "risk": saved["risk"],
                    "candidate": saved["candidate"], "producers": producers,
                    **({"assignment": assignment} if assignment else {})},
    }


def review(conn, reviewer, generation, msg_id):
    return conn.execute(f"SELECT * FROM {REVIEWS} WHERE reviewer=? AND generation=? AND msg_id=?",
                        (reviewer, generation, msg_id)).fetchone()


def has_review(conn, reviewer, generation):
    return conn.execute(f"SELECT 1 FROM {REVIEWS} WHERE reviewer=? AND generation=? AND started=1 LIMIT 1",
                        (reviewer, generation)).fetchone() is not None


def repair_eligible(conn, reviewer, generation, provenance):
    scope = tuple(provenance[key] for key in ("spec_id", "surface", "cycle", "work_phase"))
    prior = _latest(conn, reviewer, generation, scope=scope)
    if not prior or prior["candidate"] == provenance["candidate"] or not prior["report_id"]:
        return False
    report = conn.execute("SELECT qa_verdict FROM v2_reports WHERE report_id=?", (prior["report_id"],)).fetchone()
    if not report or report["qa_verdict"] != "reject":
        return False
    _assert_reviewer_tuple(prior, _session(conn, reviewer) or {})
    return True


def _effective_tuple(row):
    return row.get("provider"), row.get("effective_model"), row.get("effective_effort")


def admit_review(conn, msg, target, provenance, msg_id, *, revision, repair):
    if msg.get("_routing_qa_receipt"):
        sid, generation = _identity(target)
        request_id = msg.get("request_id")
        used = conn.execute(f"""SELECT 1 FROM {REVIEWS} WHERE reviewer=? AND generation=?
            AND request_id=? AND receipt_id IS NOT NULL
            UNION ALL SELECT 1 FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? LIMIT 1""",
                            (sid, generation, request_id, sid, request_id)).fetchone()
        if used:
            raise QaError("qa_commission_conflict", "the send request ID already binds a different input")
    spec, phase, candidate = (provenance[key] for key in ("spec_id", "work_phase", "candidate"))
    saved = _candidate(conn, spec, phase, candidate)
    submission = {"producers": provenance["submissions"]}
    if saved:
        submission["packets"] = json.loads(saved["submissions"]).get("packets", [])
    conn.execute(f"""INSERT INTO {CANDIDATES} VALUES (?,?,?,?,?,?,NULL,NULL,?)
        ON CONFLICT(spec_id,work_phase,candidate) DO UPDATE SET submissions=excluded.submissions""",
        (spec, phase, candidate, provenance["owner"], provenance["owner_generation"], json.dumps(submission), time.time()))
    intent = msg.get("routing") or {}
    decision = msg.get("_model_routing") or {}
    actual = _effective_tuple(target)
    conn.execute(f"""INSERT INTO {REVIEWS}
        (reviewer,generation,msg_id,spec_id,surface,cycle,work_phase,candidate,producers,
         providers,producer_complexity,complexity,risk,reviewer_provider,reviewer_model,reviewer_effort,
         request_id,receipt_id,decision_id,revision,repair,started)
         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (*_identity(target), msg_id, spec, provenance["surface"], provenance["cycle"], phase, candidate,
         json.dumps(provenance["producers"]), json.dumps(provenance["producer_providers"]),
         provenance["producer_complexity"], intent.get("complexity") or "medium", intent.get("risk") or "normal",
         *(decision.get(key) or value for key, value in zip(("provider", "model", "effort"), actual)),
         msg.get("request_id"), msg.get("_routing_qa_receipt"), decision.get("decision_id"), revision, int(repair), 0))
    conn.execute(f"""UPDATE {REVIEWS} SET superseded=1 WHERE spec_id=? AND surface=? AND cycle=?
        AND work_phase=? AND candidate!=? AND report_id IS NULL""",
        (spec, provenance["surface"], provenance["cycle"], phase, candidate))


def _assert_same_producers(row, provenance):
    if (json.loads(row["producers"]) != provenance["producers"]
            or json.loads(row["providers"]) != provenance["producer_providers"]
            or row["producer_complexity"] != provenance["producer_complexity"]):
        raise QaError("qa_producers_changed", "producer assignments changed; commission a current review")


def _assert_reviewer_tuple(admitted, actual):
    expected = tuple(admitted[key] for key in ("reviewer_provider", "reviewer_model", "reviewer_effort"))
    if any(want is not None and want != observed for want, observed in zip(expected, _effective_tuple(actual))):
        raise QaError("qa_reviewer_identity_changed", "the reviewer tuple differs from its admitted identity")


def _supersede(conn, row):
    conn.execute(f"""UPDATE {REVIEWS} SET superseded=1
        WHERE spec_id=? AND surface=? AND cycle=? AND work_phase=? AND report_id IS NULL
          AND (candidate!=? OR (reviewer=? AND generation=? AND msg_id!=? AND started=1))""",
        (row["spec_id"], row["surface"], row["cycle"], row["work_phase"], row["candidate"],
         row["reviewer"], row["generation"], row["msg_id"]))


def start_review(conn, target, msg, actor, msg_id, *, policy_check=None, continuing=False):
    """Order the one permitted effect against current policy and producer state."""
    row = review(conn, *_identity(target), msg_id)
    if not row or row["superseded"]:
        raise QaError("qa_commission_stale", "the review commission is no longer available")
    if bool(row["started"]) != continuing:
        raise QaError("qa_commission_replayed", "the review commission already started")
    state = current(conn)
    if state["mode"] != "enforce" or state["revision"] != row["revision"]:
        raise QaError("qa_policy_changed", "routing policy changed before review delivery")
    provenance = origin(conn, msg, actor)
    _assert_same_producers(row, provenance)
    _assert_reviewer_tuple(row, target)
    independent(conn, target, provenance, predecessor=msg.get("_routing_qa_handoff"))
    if policy_check is not None:
        decision = policy_check(conn, msg, target, actor, repair=bool(row["repair"]),
                                **({"continuing": True} if continuing else {}))
        if not continuing and decision and decision.get("approval_id"):
            from model_routing_store import consume
            consume(conn, decision["approval_id"], decision["decision_id"])
    if continuing:
        return
    conn.execute(f"UPDATE {REVIEWS} SET started=1 WHERE reviewer=? AND generation=? AND msg_id=?",
                 (*_identity(target), msg_id))
    _supersede(conn, row)


def finish_handoff(conn, target, msg):
    handoff = msg.get("_routing_qa_handoff")
    accepted = review(conn, *_identity(target), 0)
    if not accepted or accepted["started"] or accepted["superseded"]:
        return
    _assert_reviewer_tuple(accepted, target)
    conn.execute(f"UPDATE {REVIEWS} SET started=1 WHERE reviewer=? AND generation=? AND msg_id=0",
                 _identity(target))
    _supersede(conn, accepted)
    if handoff:
        conn.execute(f"""UPDATE {REVIEWS} SET superseded=1 WHERE reviewer=? AND generation=?
            AND spec_id=? AND surface=? AND cycle=? AND work_phase=? AND report_id IS NULL""",
            (handoff["stream_id"], handoff["generation"], accepted["spec_id"], accepted["surface"],
             accepted["cycle"], accepted["work_phase"]))


def validate_verdict(conn, row, fields, *, authenticated_generation=None):
    if fields.get("qa_verdict") not in {"accept", "reject"}:
        return
    sid, gen = _identity(row)
    evidence = (fields.get("extras") or {}).get("qa_review")
    evidence = evidence if isinstance(evidence, dict) else {}
    commission_id = evidence.get("commission_msg_id")
    admitted = review(conn, sid, gen, commission_id) if type(commission_id) is int and commission_id >= 0 else None
    if not admitted:
        if current(conn)["mode"] != "enforce" and not conn.execute(
            f"SELECT 1 FROM {REVIEWS} WHERE reviewer=? AND generation=?", (sid, gen)).fetchone():
            return
        raise QaError("qa_report_binding_mismatch", "the verdict requires its exact governed commission message ID")
    if not authenticated_generation or authenticated_generation != gen or row.get("status") != "open":
        raise QaError("qa_verdict_unauthorized", "the verdict requires the reviewer's current authenticated generation")
    if (fields.get("status") != "done" or not admitted["started"] or admitted["superseded"]
            or admitted["report_id"] or admitted["cycle"] != _current(conn, admitted["spec_id"], admitted["surface"])):
        raise QaError("qa_verdict_stale", "this review commission cannot accept a verdict")
    candidate = str(evidence.get("candidate_identity") or "").lower()
    target_sha = str(fields.get("target_sha") or "").lower()
    if (candidate != admitted["candidate"] or (len(candidate) == 40 and target_sha != candidate)
            or not str(evidence.get("reviewed_scope") or "").strip()
            or not re.fullmatch(r"[a-f0-9]{64}", str(evidence.get("gate_evidence_digest") or ""))):
        raise QaError("qa_report_binding_mismatch", "the verdict must bind the admitted candidate and review evidence")
    spec, phase = admitted["spec_id"], admitted["work_phase"]
    claimed = json.loads(admitted["producers"])
    provenance = _context(conn, spec, phase, candidate, _producer_ids(claimed), _candidate(conn, spec, phase, candidate))
    _assert_same_producers(admitted, provenance)
    independent(conn, row, provenance)
    _assert_reviewer_tuple(admitted, row)
    if fields.get("provenance_routing_integrity") == "mismatch":
        raise QaError("qa_reviewer_identity_changed", "the verdict came from a quarantined reviewer identity")
    if admitted["decision_id"]:
        fields["extras"] = {**fields["extras"], "qa_review": {
            **evidence, "model_routing_decision_id": admitted["decision_id"], "model_routing_revision": admitted["revision"],
        }}
    conn.execute(f"UPDATE {REVIEWS} SET report_id=? WHERE reviewer=? AND generation=? AND msg_id=?",
                 (fields["report_id"], sid, gen, commission_id))


def bound_report(conn, report, evidence):
    """Recognize digest candidates in legacy report consumers by a writer binding."""
    msg_id = evidence.get("commission_msg_id")
    if type(msg_id) is not int or msg_id < 0:
        return False
    row = review(conn, report["from_stream_id"], report["session_generation"], msg_id)
    return bool(row and row["report_id"] == report["report_id"]
                and row["candidate"] == str(evidence.get("candidate_identity") or "").lower())


def _legacy_producer(conn, spec, phase, sid, generation):
    row = _session(conn, sid)
    if (row and row["session_generation"] == generation and effective_assignment(row) == spec
            and _work_phase(row) == phase and not _review_launch({}, row)):
        return row
    recovered = conn.execute(f"""SELECT * FROM {MIGRATION}
        WHERE spec_id=? AND work_phase=? AND stream_id=? AND generation=?""", (spec, phase, sid, generation)).fetchone()
    if recovered is not None:
        return {**dict(recovered), "session_generation": generation, "effective_model": recovered["model"]}
    # A never-reassigned current row or a retained implementation-ready
    # checkpoint can establish spec membership. Generation history alone
    # verifies identity but says nothing about the work it performed.
    if phase == "implementation":
        report = conn.execute("""SELECT effective_model FROM v2_reports
            WHERE from_stream_id=? AND session_generation=? AND status='done'
              AND completion_kind='implementation_ready'
              AND json_extract(extras,'$.work_checkpoint.spec_id')=?
              AND json_extract(extras,'$.work_checkpoint.session_generation')=?
            LIMIT 1""", (sid, generation, spec, generation)).fetchone()
        if report is not None:
            history = conn.execute("""SELECT provider FROM v2_session_generation_history
                WHERE host=? AND session_name=? AND generation=?""", (*sid.split(":", 1), generation)).fetchone()
            return {"stream_id": sid, "session_generation": generation, "effective_model": report[0],
                    "provider": history[0] if history else None}
    return None


def _recover_packet(conn, packet, spec, phase, candidate, actor):
    if not isinstance(packet, dict) or set(packet) != {"watch_id", "tag", "evidence_ref", "producers"}:
        raise QaError("qa_external_producer_unverified", "supply the linked packet, its evidence and producers")
    watch, tag, evidence = (packet[key] for key in ("watch_id", "tag", "evidence_ref"))
    if not all(isinstance(value, str) and 0 < len(value) <= 512 for value in (watch, tag, evidence)):
        raise QaError("qa_external_producer_unverified", "external packet evidence reference is invalid")
    linked = conn.execute("""SELECT 1 FROM v2_external_work_packets
        WHERE watch_id=? AND tag=? AND spec_id=? AND state NOT IN ('ignored','unlinked')""",
                          (watch, tag, spec)).fetchone()
    # The observation is entered through the authenticated external-work
    # ledger. The queue digest or an exact evidence reference must name the
    # review candidate, and its observation must refer to this same packet.
    observations = conn.execute("""SELECT json_extract(result,'$.state.observation') FROM v2_external_work_records
        WHERE watch_id=? AND json_extract(result,'$.state.observation.current_packet_ref')=?
        ORDER BY recorded_at DESC""", (watch, tag))
    valid = False
    for raw in observations:
        observation = json.loads(raw[0])
        refs = observation.get("evidence_refs") or []
        if evidence in refs and (candidate == observation.get("queue_sha256") or candidate in refs):
            valid = True
            break
    if not linked or not valid:
        raise QaError("qa_external_producer_unverified", "linked external evidence does not identify this packet and candidate")
    identities = _producer_ids(packet["producers"])
    for sid, generation in identities:
        row = _legacy_producer(conn, spec, phase, sid, generation)
        if row is None:
            history = conn.execute("""SELECT provider FROM v2_session_generation_history
                WHERE host=? AND session_name=? AND generation=?""", (*sid.split(":", 1), generation)).fetchone()
            if history is None:
                raise QaError("qa_external_producer_unverified", "external producer has no authenticated generation history")
            row = {"stream_id": sid, "session_generation": generation, "provider": history[0]}
        _add_participant(conn, row, spec, phase, "external", actor=actor)
    return (watch, tag), identities


def attest_legacy(conn, msg, actor):
    """Reconcile a candidate to retained assignments under current authority."""
    spec, surface, cycle, phase, candidate, submitted = _scope(msg)
    owner = _live_actor(conn, msg, actor, spec, phase)
    reason, evidence = msg.get("reason"), msg.get("evidence_ref")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
        raise QaError("qa_legacy_evidence_required", "legacy confirmation needs a bounded reason")
    if (not isinstance(evidence, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", evidence)
            or (not re.fullmatch(r"[a-fA-F0-9]{64}", evidence)
                and not conn.execute("SELECT 1 FROM v2_reports WHERE report_id=?", (evidence,)).fetchone())):
        raise QaError("qa_legacy_evidence_required", "supply a retained report ID or SHA-256 evidence digest")
    if cycle != _current(conn, spec, surface):
        raise QaError("qa_cycle_changed", "legacy confirmation must identify the current cycle")
    saved = _candidate(conn, spec, phase, candidate)
    packets = (msg.get("external_packets") or [])
    if not isinstance(packets, list) or len(packets) > 32:
        raise QaError("qa_external_producer_unverified", "external packets must be a bounded list")
    previous = json.loads(saved["submissions"]) if saved else {}
    packet_keys = {tuple(pair) for pair in previous.get("packets", [])}
    for packet in packets:
        key, external = _recover_packet(conn, packet, spec, phase, candidate, owner)
        packet_keys.add(key)
        submitted |= external
    submitted |= {(row[0], row[1]) for row in conn.execute(
        f"SELECT stream_id,generation FROM {MIGRATION} WHERE spec_id=? AND work_phase=?", (spec, phase))}
    if previous:
        submitted |= _producer_ids(previous["producers"])
    for sid, generation in submitted - _participants(conn, spec, phase).keys():
        row = _legacy_producer(conn, spec, phase, sid, generation)
        if row is None:
            raise QaError("qa_producer_unverified", "a legacy producer generation cannot be established from retained work history")
        _add_participant(conn, row, spec, phase, "legacy", actor=owner)
    encoded = json.dumps({"producers": _wire_ids(submitted), "packets": sorted(packet_keys)})
    conn.execute(f"""INSERT INTO {CANDIDATES} VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(spec_id,work_phase,candidate) DO UPDATE SET
        owner=excluded.owner, owner_generation=excluded.owner_generation, submissions=excluded.submissions,
        evidence_ref=excluded.evidence_ref, reason=excluded.reason""",
        (spec, phase, candidate, *_identity(owner), encoded, evidence, reason, time.time()))
    conn.execute(f"INSERT INTO {ATTESTATIONS} VALUES (?,?,?,?,?,?,?,?,?)",
                 (spec, phase, candidate, *_identity(owner), evidence, reason, encoded, time.time()))
    return origin(conn, msg, actor)


def require_legacy_ready(conn):
    """The enforce publication cannot skip an active legacy candidate."""
    scopes = set()
    for row in conn.execute(f"""SELECT DISTINCT m.spec_id,m.work_phase FROM {MIGRATION} m
        LEFT JOIN v2_work_item_observations o USING(spec_id)
        LEFT JOIN sessions s ON m.stream_id=s.host||':'||s.session_name
        LEFT JOIN v2_session_generations g ON s.host=g.host AND s.session_name=g.session_name
        WHERE json_extract(o.record_json,'$.member.status') IN ('in_progress','needs_qa')
           OR (s.status='open' AND g.generation=m.generation
               AND COALESCE(s.assigned_spec_id,s.spec_id)=m.spec_id)"""):
        scopes.add(tuple(row))
    for row in conn.execute(f"""SELECT DISTINCT c.spec_id,c.phase FROM v2_qa_commissions c
        JOIN v2_qa_surfaces b ON c.spec_id=b.spec_id AND c.surface=b.surface AND c.cycle=b.cycle
        JOIN sessions s ON c.reviewer=s.host||':'||s.session_name AND s.status='open'
        JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name AND g.generation=c.generation
        LEFT JOIN {REVIEWS} r USING(reviewer,generation,msg_id)
        WHERE r.reviewer IS NULL AND c.report_id IS NULL AND c.spec_id!=''"""):
        scopes.add((row[0], "spec" if row[1] == "spec" else "implementation"))
    scopes.update((row[0], "implementation") for row in conn.execute("""SELECT DISTINCT spec_id
        FROM v2_external_work_packets WHERE spec_id IS NOT NULL AND state NOT IN ('closed','ignored','unlinked')"""))
    unresolved = []
    for spec, phase in sorted(scopes):
        accepted = False
        for candidate in conn.execute(f"""SELECT * FROM {CANDIDATES}
            WHERE spec_id=? AND work_phase=? AND evidence_ref IS NOT NULL""", (spec, phase)):
            try:
                _context(conn, spec, phase, candidate["candidate"], set(), candidate)
            except QaError:
                continue
            accepted = True
            break
        if not accepted:
            unresolved.append({"spec_id": spec, "phase": phase})
    if unresolved:
        raise QaError("qa_legacy_unconfirmed", "active work has unconfirmed legacy producer records",
                      unresolved=unresolved[:64], unresolved_count=len(unresolved))
