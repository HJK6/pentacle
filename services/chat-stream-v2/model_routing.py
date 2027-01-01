"""Daemon-owned context for routing decisions. Never trust computed wire facts."""
from __future__ import annotations

import json
import logging
import time
import uuid

from _shared.spawn_profiles import catalog, resolve_spawn, SpawnProfileError
from account_store import AccountStore, transaction
from provider_accounts import AccountError
import model_routing_policy as policy
import model_routing_qa as qa
import model_routing_schedule as schedules
import model_routing_store as db
import model_routing_rpc as rpc
import qa_dispatch
from sessions import VerbError
from store_qa import QaError
from store_specs import effective_assignment, session_row_conn

PAIR = ("provider", "model", "effort")
TUPLE_FIELDS = {*PAIR, "schema", "spawn_profile", "catalog_version", "resolution_source",
                "requested_provider", "requested_model", "requested_effort"}
INTENT = {"version", "complexity", "work_function", "risk", "expected_revision", "override", "candidate", "producers", "assignment"}
WORK = ("role", "phase", "parent_stream_id", "spec_id", "spec_ids", "assigned_spec_id",
        "handoff", "handoff_from_stream_id", "resume_session_id", *qa_dispatch.FIELDS)


def manual_request(wire):
    return rpc.direct(wire.get("_auth_context") or {}) and not any(wire.get(k) for k in WORK)


def _tuple(row):
    return {"provider": row.get("provider"), "model": row.get("effective_model"),
            "effort": row.get("effective_effort")}


def _intent(value, active):
    if (not isinstance(value, dict) or value.keys() - INTENT or type(value.get("version")) is not int
            or value["version"] != 1 or "complexity" not in value):
        raise VerbError("routing_intent_invalid", "Provide v1 complexity: routine, medium, high or very_high")
    if "expected_revision" in value and (
            type(value["expected_revision"]) is not int or value["expected_revision"] != active["revision"]):
        raise VerbError("routing_revision_conflict", "Refresh the routing preview", revision=active["revision"])
    if "override" in value:
        if not isinstance(value["override"], dict):
            raise VerbError("routing_override_invalid", "Declare a model exception with an authority reference")
        for key in ("reason", "authority_ref"):
            rpc.audit_text(value["override"].get(key))
    return value


def _role(msg, source, front_desk):
    role = msg.get("role") or (source or {}).get("role") or "worker"
    if qa_dispatch.classified(msg, {"role": role, "phase": msg.get("phase")}):
        if role not in ("worker", "qa", "reviewer-advisory") or front_desk:
            raise VerbError("routing_role_conflict", "Issue QA to a reviewer or general seat")
        return "qa"
    if front_desk:
        return "front_desk"
    if msg.get("_advisor_session") is True:
        return "advisor"
    if role in ("worker", "planner", "lead", "evaluator", "nexus"):
        return "coordinator" if role == "nexus" else role
    raise VerbError("routing_role_unknown", "Choose a supported role or verify the work function")


def _context(conn, msg, intent, host, spec, role, caller, can_override):
    context = dict(role=role, phase=msg.get("phase") or None, complexity=intent["complexity"],
                   risk=intent.get("risk", "normal"), host=host, spec_id=spec,
                   caller_stream_id=caller.get("stream_id"), caller_generation=caller.get("session_generation"),
                   caller_provider=caller.get("provider"), caller_model=caller.get("effective_model"),
                   override=intent.get("override"), authorized_override=can_override, now=time.time())
    if "assignment" in intent:
        context["assignment"] = intent["assignment"]
    if role == "qa":
        context["phase"] = msg.get("phase") or "qa"
        origin = qa.origin(conn, msg, caller)
        if spec and origin["spec_id"] != spec:
            raise VerbError("routing_qa_spec_conflict", "The assignment and reviewed spec must match")
        context.update({k: origin[k] for k in ("spec_id", "producer_providers", "producer_complexity")})
        return context, origin
    if "producers" in intent or "candidate" in intent:
        raise VerbError("routing_review_required", "Use a typed QA commission for a review candidate")
    return context, {}


def _decision(active, context, origin, identifier, *, retained=None):
    cat = catalog()
    if retained is not None:
        outcome = policy.check_retained(active["policy"], context, cat, **retained)
    else:
        outcome = policy.resolve(active["policy"], context, cat)
    chosen = {k: outcome[k] for k in PAIR}
    actual = resolve_spawn(**chosen, host=context["host"])
    if any(actual[k] != chosen[k] for k in PAIR):
        raise VerbError("routing_catalog_changed", "Refresh the model and destination catalog")
    receipt = {k: context.get(k) for k in (
        "host", "role", "phase", "spec_id", "caller_stream_id", "caller_generation",
        "caller_provider", "caller_model", "risk")}
    receipt.update({k: origin[k] for k in (
        "producers", "candidate", "producer_providers", "surface", "cycle") if k in origin})
    if "assignment_rules" in active["policy"]:
        receipt["source_digest"] = active["policy"]["assignment_rules"]["source_digest"]
        if "assignment" in context:
            receipt["assignment"] = context["assignment"]
    if context.get("override"):
        receipt["exception"] = {k: rpc.audit_text(context["override"][k]) for k in ("reason", "authority_ref")}
    return dict(receipt, **outcome, declared_complexity=context["complexity"], revision=active["revision"],
                decision_id=identifier, catalog_version=cat.get("catalog_version"), outcome="selected")


def _handoff(conn, msg, caller, privileged):
    source_id = msg.get("handoff_from_stream_id")
    if not isinstance(source_id, str) or ":" not in source_id:
        raise VerbError("routing_handoff_source", "An open predecessor is required")
    source = session_row_conn(conn, *source_id.split(":", 1))
    if not source or source["status"] != "open" or not source["session_generation"]:
        raise VerbError("routing_handoff_source", "Refresh the source generation")
    if not privileged and caller.get("stream_id") != source_id:
        raise VerbError("routing_handoff_owner", "The retiring seat or bound desk must classify the handoff")
    prior = db.for_session(conn, source_id, source["session_generation"])
    # CLI nulls denote omitted handoff fields. Explicit conflicts still fail.
    msg = {k: v for k, v in msg.items()
           if v is not None or k not in (*qa_dispatch.FIELDS, "phase", "role")}
    saved = qa.handoff_intent(conn, source)
    previous = None
    commission = None
    assignment = None
    if saved:
        previous = {**saved["routing"], "complexity": saved["_routing_qa_handoff"]["minimum"]}
        assignment = previous.get("assignment")
        if any(k in msg and msg[k] != saved[k] for k in (*qa_dispatch.FIELDS, "phase")):
            raise VerbError("routing_qa_handoff_conflict", "Keep the same open review")
        supplied = msg.get("routing", {})
        if not isinstance(supplied, dict) or any(k in supplied and supplied[k] != saved["routing"][k]
                                                  for k in ("candidate", "producers")):
            raise VerbError("routing_qa_handoff_conflict", "Keep the same candidate and producers")
        msg = {**msg, **saved, "routing": {**saved["routing"], **supplied}}
    elif prior and prior.get("outcome") == "accepted" and prior.get("declared_complexity"):
        if "routing" not in msg:
            msg = {**msg, "routing": {"version": 1, "complexity": prior["declared_complexity"], "risk": prior["risk"]}}
        previous = prior
        assignment = prior.get("assignment")
        if assignment and prior["role"] != "qa":
            if (msg.get("role", source.get("role")) != source.get("role")
                    or prior["spec_id"] != effective_assignment(source)):
                raise VerbError("routing_assignment_stale", "Keep the verified predecessor assignment")
        # A verified work function outlives its first worker generation. Never
        # derive this authority from a claimed role or a simulated decision.
        if prior["role"] in ("advisor", "solver"):
            commission = prior
    if previous and previous.get("risk") == "elevated" and isinstance(msg.get("routing"), dict):
        if msg["routing"].get("risk", "elevated") != "elevated":
            raise VerbError("routing_assignment_stale", "Keep the predecessor risk classification")
        msg = {**msg, "routing": {**msg["routing"], "risk": "elevated"}}
    if assignment:
        supplied = msg.get("routing")
        if not isinstance(supplied, dict) or supplied.get("assignment", assignment) != assignment:
            raise VerbError("routing_assignment_stale", "Keep the predecessor assignment")
        msg = {**msg, "routing": {**supplied, "assignment": assignment}}
    predecessor = {"stream_id": source_id, "generation": source["session_generation"]}
    minimum = previous.get("complexity") if previous else None
    return {**msg, "_routing_qa_predecessor": predecessor}, source, commission, assignment, minimum


def ordered_account(conn, profile, host, provider, *, now, requested=None, meter=None, attempt=None):
    """Read one consistent inventory. Neither selection nor comparison changes a default."""
    from provider_cli_pin import check

    order = profile["assignment_rules"]["account"][provider]
    accounts = AccountStore(conn, meter or {}, initialize=False)
    proof = []
    try:
        # readback computes account_pool_control.eligibility from these same readings.
        pools = {p["pool_id"]: p for p in accounts.readback(now=now)["quota_pools"]
                 if p["provider"] == provider}
        for alias in order:
            if attempt is not None:
                attempt.clear()
            binding = accounts.available_alias(host, provider, alias)
            if attempt is not None:
                attempt.update(alias=alias, pool_id=binding.pool_id)
            check(accounts, binding)
            pool = pools[binding.pool_id]
            if proof and proof[0]["pool_id"] == binding.pool_id:
                raise VerbError("routing_account_forbidden", "Fallback requires a separate pool")
            control, result = pool["cap"] or {}, pool["eligibility"]
            if result["code"] == "account_pool_blocked":
                raise VerbError(result["code"], "The account pool is blocked")
            if (control.get("stop_pct") is None or not pool["fresh"]
                    or pool["latest_observation"] != pool["observation"]):
                raise VerbError("account_pool_meter_unavailable", "Require a current limit and fresh usage")
            proof.append(dict(pool_id=binding.pool_id, generation=binding.generation,
                              revision=result["control_revision"], reset_id=result.get("reset_id")))
            if result["eligible"]:
                if requested is not None and requested != alias:
                    raise VerbError("routing_account_forbidden", "Keep the approved account order")
                return dict(host=host, provider=provider, alias=alias, generation=binding.generation,
                            pool_id=binding.pool_id, controls=proof)
            if result["code"] != "account_pool_cap_reached" or alias == order[-1] or requested == alias:
                raise VerbError(result["code"], "Account is ineligible for this start")
    except AccountError as exc:
        if attempt is not None and (refused := getattr(exc, "attempted_account", None)):
            attempt.update(alias=refused["account"], pool_id=refused["pool_id"])
        raise VerbError(str(exc), "Refresh the active account binding and CLI pin") from None


def _check_account(settings, row, proposed=None):
    rules = settings["policy"].get("assignment_rules")
    binding = row.get("account_binding") or {}
    if not rules:
        return
    if settings["policy"]["version"] == 2:
        if (proposed and row.get("provider") == proposed["provider"]
                and all(binding.get(k) == proposed[k] for k in ("host", "provider", "alias", "pool_id", "generation"))):
            return
    elif binding.get("alias") == rules["account"]:
        return
    raise VerbError("routing_account_forbidden", "The resolved account does not match the approved policy")


def _resolve(conn, wire, settings, options, identifier, *, recheck=False, approved=None):
    host, schedule = options["host"], options.get("schedule")
    auth = wire.get("_auth_context") or {}
    caller = rpc.actor(conn, auth)
    desk = rpc.is_desk(conn, caller)
    privileged = rpc.direct(auth) or desk
    can_override = desk or (rpc.direct(auth) and not schedule)
    key = wire.get("idempotency_key") or wire.get("request_id")
    dispatch = schedules.schedule_dispatch(conn, wire, host, recheck=recheck)
    if dispatch:
        if not dispatch.get("routing") or not dispatch["owner"]:
            raise VerbError("model_routing_schedule_intent", "Reclassify the pending schedule before dispatch")
        caller = dispatch["owner"]
        can_override = bool(dispatch.get("pin_actor"))
    elif str(key).startswith("schedule:"):
        raise VerbError("model_routing_schedule_proof", "Only the scheduler can use this key")
    elif schedule and wire.get("_routing_schedule_owner"):
        owner = wire["_routing_schedule_owner"]
        caller = schedules._current_seat(conn, owner) if owner["kind"] == "seat" else owner
    if wire.get("_advisor_session") is True:
        # The durable request binds its owner independently of the service actor.
        request = conn.execute(
            "SELECT r.requester_stream_id,r.requester_generation FROM v2_advisor_sessions a "
            "JOIN v2_assistant_lane_rulings r USING(ruling_request_id) "
            "WHERE a.stream_id=? AND a.generation=? AND a.ended_at IS NULL AND r.state='pending' "
            "AND a.stream_id=r.authority_stream_id AND a.generation=r.authority_generation",
            (f"{host}:{wire.get('session_name')}", wire.get("_session_generation"))).fetchone()
        if not request:
            raise VerbError("routing_actor_stale", "Refresh the advisor commission")
        caller = rpc.actor(conn, dict(stream_id=request[0], session_generation=request[1], token_verified=True))
    if caller.get("routing_integrity") == "mismatch":
        raise VerbError("routing_actor_mismatch", "Repair the caller's launch identity")
    if wire.get("command"):
        raise VerbError("routing_command_forbidden", "Use the managed provider launcher")
    if wire.get("coordination_only") is not None:
        qa.check_coordination(conn, wire, caller)
    msg, source, commission, inherited, minimum = wire, None, None, None, None
    if wire.get("handoff"):
        msg, source, commission, inherited, minimum = _handoff(conn, wire, caller, privileged)
        if options.get("preview") and not options.get("spec_id"):
            options = {**options, "spec_id": effective_assignment(source)}
    role = _role(msg, source, options.get("front_desk"))
    manual = manual_request(wire)
    if "routing" in msg:
        if TUPLE_FIELDS.intersection(wire):
            raise VerbError("routing_tuple_conflict", "Omit prefilled model fields and send one intent")
        intent = _intent(msg["routing"], settings)
    elif manual or settings["mode"] == "compare":
        intent = {"version": 1, "complexity": "medium"}
    else:
        raise VerbError("routing_intent_required", "Supply the work complexity with the upgraded client")
    if commission:
        function = commission["role"]
        if (role != "worker" or intent.get("work_function", function) != function
                or options.get("spec_id") != commission.get("spec_id")
                or msg.get("phase", commission.get("phase")) != commission.get("phase")):
            raise VerbError("routing_function_forbidden", "Keep the verified work function, assignment and phase")
        role = function
        if commission.get("phase"):
            msg = {**msg, "phase": commission["phase"]}
    elif "work_function" in intent:
        function = intent["work_function"]
        assigned = options.get("spec_id")
        lead = caller.get("role") == "lead" and assigned and effective_assignment(caller) == assigned
        if (role != "worker" or function not in ("advisor", "solver")
                or not (lead or rpc.is_desk(conn, caller) or rpc.direct(auth))):
            raise VerbError("routing_function_forbidden", "Only a verified lead or desk may commission this function")
        role = function
    context, origin = _context(conn, msg, intent, host, options.get("spec_id"), role, caller, can_override)
    if minimum and "assignment_rules" in settings["policy"]:
        context["predecessor_minimum"] = minimum
    if inherited and not msg.get("_routing_qa_handoff") and context["spec_id"] != effective_assignment(source):
        raise VerbError("routing_assignment_stale", "Keep the verified predecessor work")
    scope = rpc.authorize(conn, settings, context, origin, key, approved=approved, inherited=bool(inherited),
                          privileged=rpc.is_desk(conn, caller) or (rpc.direct(auth) and not dispatch))
    if (role == "coordinator" and context.get("assignment")
            and context["assignment"]["nexus_name"] != msg.get("session_name")):
        raise VerbError("routing_assignment_stale", "Commission the named coordinator separately")
    receipt = _decision(settings, context, origin, identifier)
    rpc.bind_grant(receipt, context, scope)
    if context.get("override"):
        receipt["exception"]["actor"] = ("bound_desk" if desk or dispatch else
                                          "operator" if rpc.direct(auth) else "scoped_grant")
    if source:
        receipt["predecessor"] = msg["_routing_qa_predecessor"]
    chosen = {k: receipt[k] for k in PAIR}
    if settings["policy"]["version"] == 2 and not options.get("preview"):
        attempt = {}
        try:
            receipt["proposed_account"] = ordered_account(
                conn, settings["policy"], host, chosen["provider"], requested=wire.get("account"),
                now=time.time(), meter=options.get("meter"), attempt=attempt)
        except VerbError as exc:
            if settings["mode"] != "compare":
                raise
            receipt["error_code"] = exc.code
            if attempt:
                receipt["proposed_account"] = attempt
    if settings["mode"] == "compare":
        return {**wire, "_model_routing": dict(receipt, outcome="comparison")}
    if "routing" not in msg and any(wire.get(k) != chosen[k] for k in PAIR):
        raise VerbError("routing_tuple_conflict", "Use the expected route or confirm an exception", expected=chosen)
    return {**msg, **chosen, "_model_routing": receipt, "_routing_qa_resolution": receipt}


def _translated(exc):
    return VerbError(exc.code, str(exc), **getattr(exc, "extra", {}))


ERRORS = (VerbError, QaError, policy.RoutingError, SpawnProfileError)


def preview_handoff(conn, case, auth, active):
    """Resolve an authenticated transfer without admission, delivery or grant consumption."""
    identifier = uuid.uuid4().hex
    wire = dict(_auth_context=auth, handoff=True, handoff_from_stream_id=case["handoff_from_stream_id"],
                role=case.get("role"), phase=case.get("phase"), idempotency_key=case.get("spawn_key"),
                routing={**{k: case[k] for k in INTENT if k in case}, "version": 1})
    if "surface" in case or "cycle" in case:
        wire.update(qa_spec_id=case.get("spec_id"), qa_surface=case.get("surface"), qa_cycle=case.get("cycle"))
    options = dict(preview=True, host=case.get("host"), spec_id=case.get("spec_id"))
    try:
        result = _resolve(conn, wire, active, options, identifier)["_model_routing"]
    except ERRORS as exc:
        return dict(decision_id=identifier, error_code=exc.code, error=str(exc))
    return {k: result[k] for k in (*PAIR, "complexity", "reasons", "qa_mode", "override",
                                   "desk_approval_required", "sources", "decision_id")}


def _compare(conn, msg, active, options, identifier):
    # Never return a simulated wire, use it for a handoff, or spend its grant.
    try:
        return _resolve(conn, dict(msg), active, options, identifier)["_model_routing"]
    except Exception as exc:
        code = exc.code if isinstance(exc, ERRORS) else "routing_comparison_failed"
        auth = msg.get("_auth_context") or {}
        return dict(decision_id=identifier, revision=active["revision"], error_code=code,
                    outcome="comparison", host=options["host"], spec_id=options.get("spec_id"),
                    role=msg.get("role"), caller_stream_id=auth.get("stream_id"),
                    caller_generation=auth.get("session_generation"))


def _comparison(receipt, row, error=None):
    binding = row.get("account_binding") or {}
    account = {k: binding[k] for k in ("alias", "pool_id", "revision", "generation") if k in binding}
    actual = _tuple(row) if not error or row.get("provider") else {}
    if error:
        actual.update(getattr(error, "routing_attempt", {}), error_code=error.code)
    proposed = {k: receipt[k] for k in (*PAIR, "error_code") if k in receipt}
    if selection := receipt.get("proposed_account"):
        proposed.update(account=selection["alias"], pool_id=selection["pool_id"])
    if account:
        actual.update(account=account.get("alias"), pool_id=account.get("pool_id"))
    fields = []
    if actual.get("error_code") != proposed.get("error_code"):
        fields.append("refusal")
    fields.extend(k for k in PAIR if k in actual and k in proposed and actual[k] != proposed[k])
    if "account" in proposed and ("account" in actual or not error) and any(
            actual.get(k) != proposed[k] for k in ("account", "pool_id")):
        fields.append("account")
    return dict(receipt, stream_id=row.get("stream_id"), generation=row.get("session_generation"),
                actual=actual, account=account, proposed=proposed, differences=fields)


async def _record_comparison(ctl, comparison):
    def write(conn):
        with transaction(conn):
            # Deliberately leave the unique launch binding empty. A simulation
            # is never predecessor evidence, even after the mode changes.
            db.record(conn, comparison)
    try:
        await ctl.store._submit_spec_commit(write)
    except Exception:
        logging.getLogger(__name__).warning("Routing comparison unavailable for %s", comparison["decision_id"])


def compare_reviewer(conn, active, msg, target, owner, msg_id):
    """Observe a committed legacy send without admitting a governed commission."""
    identifier = uuid.uuid4().hex
    try:
        # A legacy send cannot carry a routed candidate. Report the actual
        # missing evidence instead of inventing a candidate or actor token.
        try:
            qa.origin(conn, msg, owner)
        except QaError as exc:
            proposal = dict(role="qa", decision_id=identifier, revision=active["revision"],
                            outcome="comparison", spec_id=msg["qa_spec_id"], msg_id=msg_id,
                            caller_stream_id=owner.get("stream_id"), caller_generation=owner.get("session_generation"),
                            error_code=exc.code)
            with transaction(conn):
                db.record(conn, _comparison(proposal, target))
    except Exception:
        logging.getLogger(__name__).warning("Routing review comparison unavailable for %s", identifier)


async def prepare(ctl, msg, host, *, schedule=False, binding=None, front_desk=False, continuity=False):
    options = dict(host=host, spec_id=effective_assignment(binding or msg), schedule=schedule, front_desk=front_desk)
    options["meter"] = getattr(ctl.store, "routing_meter", {})
    identifier = uuid.uuid4().hex

    # Admission can persist a refusal and must see ordered assignment and
    # approval writes. Use the same cancellable spec writer as QA admission.
    def prepare_decision(conn):
        active = db.current(conn)
        mode, revision = active["mode"], active["revision"]
        manual_local = (msg.get("provider") in ("cursor", "gemini") and host == ctl.sessions.local_host
                        and manual_request(msg))
        if manual_local and msg.get("command") and mode == "enforce":
            raise VerbError("routing_command_forbidden", "Use the standalone provider launcher")
        if continuity or manual_local:
            if "routing" in msg:
                raise VerbError("routing_continuity_conflict", "Retain the original launch identity")
            return {**msg, "_routing_continuity": True, "_routing_wire": msg}
        if mode != "enforce" and "routing" not in msg:
            if mode == "off" or schedule:
                return msg
            comparison = _compare(conn, msg, active, options, identifier)
            return {**msg, "_routing_comparison": comparison, "_routing_wire": msg}
        try:
            if mode != "enforce" and "routing" in msg:
                raise VerbError("routing_inactive", "Use preview until model routing is enabled")
            routed = _resolve(conn, msg, active, options, identifier)
        except ERRORS as exc:
            auth = msg.get("_auth_context") or {}
            failure = dict(decision_id=identifier, revision=revision, error_code=exc.code, host=host,
                           caller_stream_id=auth.get("stream_id"), caller_generation=auth.get("session_generation"),
                           outcome="refused")
            if not schedule:
                with transaction(conn):
                    db.record(conn, failure)
            error = _translated(exc)
            error.extra.update(decision_id=identifier, revision=revision)
            raise error from None
        return {**routed, "_routing_wire": msg, "_routing_options": options}

    return await ctl.store._submit_spec_commit(prepare_decision)


def _check(conn, msg, row, *, consume=False, delivery=False):
    receipt = msg.get("_model_routing")
    if not receipt or receipt["outcome"] == "comparison":
        if not msg.get("_routing_continuity") and db.mode(conn) == "enforce":
            raise VerbError("routing_revision_conflict", "Routing was enabled during admission. Retry with intent")
        return
    current = db.current(conn)
    if current["revision"] != receipt["revision"] or current["mode"] != "enforce":
        raise VerbError("routing_revision_conflict", "Policy changed before launch. Refresh the request")
    _check_account(current, row, receipt.get("proposed_account"))
    if receipt["role"] == "coordinator" and receipt.get("assignment"):
        expected = f'{receipt["host"]}:{receipt["assignment"]["nexus_name"]}'
        actual = row.get("stream_id") or f'{row.get("host")}:{row.get("session_name")}'
        if actual != expected:
            raise VerbError("routing_assignment_stale", "Commission the named coordinator separately")
    chosen = {k: receipt[k] for k in PAIR}
    approved = chosen if delivery and receipt.get("approval_id") else None
    try:
        checked = _resolve(conn, msg["_routing_wire"], current, msg["_routing_options"], receipt["decision_id"],
                           recheck=True, approved=approved)["_model_routing"]
    except ERRORS as exc:
        raise _translated(exc) from None
    if checked != receipt:
        raise VerbError("routing_context_changed", "The actor, grants, catalog or producers changed")
    if _tuple(row) != chosen or row.get("routing_integrity") == "mismatch":
        raise VerbError("routing_identity_mismatch", "The launch tuple differs from the authorized decision")
    if receipt.get("role") == "qa":
        try:
            qa.independent(conn, row, receipt, predecessor=msg.get("_routing_qa_predecessor") or msg.get("_routing_qa_handoff"))
        except QaError as exc:
            raise _translated(exc) from None
    if consume and receipt.get("approval_id"):
        db.consume(conn, receipt["approval_id"], receipt["decision_id"])


def admission(msg, row, previous):
    def commit(conn):
        _check(conn, msg, row)
        if previous:
            previous(conn)
        receipt = msg.get("_model_routing")
        if receipt:
            db.record(conn, dict(receipt, stream_id=row["stream_id"], generation=row["session_generation"]),
                      row["stream_id"], row["session_generation"])
    return commit


async def refused(ctl, msg, exc, *, name, selected=None):
    if comparison := msg.get("_routing_comparison"):
        # A claim or admission can fail after selection. Keep the attempted
        # tuple and binding even if the current default has changed since.
        observed = _comparison(comparison, selected or {}, exc)
        observed["stream_id"] = f"{comparison['host']}:{name}"
        await _record_comparison(ctl, observed)
        return None
    receipt = msg.get("_model_routing")
    if not receipt or receipt["outcome"] == "comparison":
        return None
    failure = dict(receipt, outcome="refused", error_code=exc.code)
    exc.extra.update(decision_id=receipt["decision_id"], revision=receipt["revision"])

    def record(conn):
        with transaction(conn):
            prior = conn.execute("SELECT receipt FROM routing_decisions WHERE decision_id=?",
                                 (receipt["decision_id"],)).fetchone()
            if not prior:
                db.record(conn, failure)
            else:
                previous = json.loads(prior[0])
                if previous["outcome"] != "accepted":
                    db.update(conn, {**previous, **failure})
    await ctl.store._submit_spec_commit(record)
    return failure


async def effect(ctl, msg, row, *, delivery=False):
    if msg.get("_model_routing") and msg["_model_routing"]["outcome"] != "comparison":
        verifier = getattr(ctl, "routing_operator_registry", None)
        if verifier:
            await rpc.verify_operator(msg.get("_auth_context") or {}, verifier())
    def authorize(conn):
        with transaction(conn):
            receipt = msg.get("_model_routing")
            observed = row
            if delivery and receipt and receipt["outcome"] != "comparison":
                observed = session_row_conn(conn, *row["stream_id"].split(":", 1))
                if (not observed or observed.get("status") != "open"
                        or observed["session_generation"] != row["session_generation"]):
                    raise VerbError("routing_generation_stale", "Refresh the launch generation")
            _check(conn, msg, observed, consume=not delivery, delivery=delivery)
            if not receipt:
                return
            stored = db.for_session(conn, row["stream_id"], row["session_generation"])
            if not stored or stored["decision_id"] != receipt["decision_id"]:
                raise VerbError("routing_decision_stale", "Unverified launch generation")
            if receipt["outcome"] != "comparison":
                if stored["outcome"] != ("dispatched" if delivery else "selected"):
                    raise VerbError("routing_decision_used", "Reconcile the prior launch before retrying")
                stored["outcome"] = "delivering" if delivery else "dispatched"
                db.update(conn, stored)
    await ctl.store._submit_spec_commit(authorize)


async def accepted(ctl, msg, row):
    def record(conn):
        with transaction(conn):
            receipt = msg.get("_model_routing")
            if receipt:
                latest = session_row_conn(conn, *row["stream_id"].split(":", 1))
                if (not latest or latest["status"] != "open"
                        or latest.get("session_generation") != row["session_generation"]):
                    raise VerbError("routing_generation_stale", "Refresh the launch generation")
                if receipt["outcome"] != "comparison":
                    _check(conn, msg, latest, delivery=True)
                binding = latest.get("account_binding") or {}
                stored = dict(receipt, stream_id=row["stream_id"], generation=row["session_generation"],
                              actual=_tuple(latest), account={k: binding[k] for k in (
                                  "alias", "pool_id", "revision", "generation") if k in binding})
                if stored["outcome"] != "comparison":
                    stored["outcome"] = "accepted"
                db.update(conn, stored)
            try:
                qa.record(conn, row, msg)
            except QaError as exc:
                raise _translated(exc) from None
            return stored if receipt else None
    result = await ctl.store._submit_spec_commit(record)
    if comparison := msg.get("_routing_comparison"):
        result = _comparison(comparison, row)
        await _record_comparison(ctl, result)
    return result


def check_reviewer(conn, msg, row, actor, *, repair=False, continuing=False):
    active = db.current(conn)
    if active["mode"] != "enforce":
        return None
    try:
        intent = _intent(msg.get("routing"), active)
        if "work_function" in intent:
            raise VerbError("routing_role_conflict", "Use a typed review without another work function")
        context, origin = _context(conn, msg, intent, row["host"], msg.get("qa_spec_id"), "qa", actor,
                                   rpc.is_desk(conn, actor) or rpc.direct(msg.get("_auth_context") or {}))
        identifier = db.digest(["review", msg.get("request_id"), msg.get("msg_id", 0),
                                row["stream_id"], row["session_generation"], active["revision"],
                                origin["candidate"], origin["owner"], origin["owner_generation"]])
        inherited = qa.repair_assignment(conn, row, origin) if repair else None
        if inherited:
            if context.get("assignment", inherited) != inherited:
                raise VerbError("routing_assignment_stale", "Keep the verified review assignment")
            context["assignment"] = inherited
        scope = rpc.authorize(conn, active, context, origin, msg.get("request_id"), inherited=bool(inherited),
                              privileged=context["authorized_override"], continuing=identifier if continuing else None)
        receipt = _decision(active, context, origin, identifier, retained=_tuple(row) if repair else None)
        if active["policy"]["version"] == 2:
            receipt["proposed_account"] = ordered_account(
                conn, active["policy"], row["host"], receipt["provider"], now=time.time(),
                meter=msg.get("_routing_meter"))
        _check_account(active, row, receipt.get("proposed_account"))
        rpc.bind_grant(receipt, context, scope)
        if row.get("routing_integrity") == "mismatch" or _tuple(row) != {k: receipt[k] for k in PAIR}:
            raise VerbError("routing_reviewer_mismatch", "Commission an eligible independent reviewer")
        binding = row.get("account_binding") or {}
        stored = dict(receipt, stream_id=row["stream_id"], generation=row["session_generation"],
                      msg_id=msg.get("msg_id", 0), outcome="admitted", actual=_tuple(row),
                      account={k: binding[k] for k in ("alias", "pool_id", "revision", "generation") if k in binding})
        prior = conn.execute("SELECT receipt FROM routing_decisions WHERE decision_id=?", (identifier,)).fetchone()
        if not prior:
            db.record(conn, stored)
        elif json.loads(prior[0]) != stored:
            raise VerbError("routing_context_changed", "Refresh the reviewer decision")
        return stored
    except ERRORS as exc:
        raise _translated(exc) from None
