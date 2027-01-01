"""Authenticated model routing Settings queries and edits."""
from __future__ import annotations

import asyncio
import json
import math
import time
import uuid

from _shared.spawn_profiles import catalog
from account_pool_control import operator
from account_store import transaction
import model_routing_policy as policy
import model_routing_store as db
from sessions import VerbError
from store_assistant_binding import _seat_conn
import store_lifecycle_authority as authority
from store_qa import QaError


def direct(auth):
    return (operator(auth) and not any(auth.get(k) for k in (
        "scoped_principal", "token_verified", "stream_id", "service_authenticated", "dot_principal")))


async def verify_operator(auth, registry):
    if not direct(auth):
        return
    try:
        credential = (await asyncio.to_thread(registry.load)).credentials.get(auth["credential_id"])
    except Exception:
        credential = None
    if not credential or credential.get("revoked_at") or credential.get("scope"):
        raise VerbError("routing_operator_stale", "Reconnect with a current direct operator credential")


def is_desk(conn, row):
    return bool(row and authority.configured(conn)
                and authority.holder_is(conn, row.get("stream_id"), row.get("session_generation")))


def actor(conn, auth):
    if direct(auth):
        return {"kind": "operator"}
    if auth.get("token_verified") is True and auth.get("session_generation"):
        stream = auth.get("stream_id")
        row = _seat_conn(conn, stream)
        if row and row["status"] == "open" and row["session_generation"] == auth["session_generation"]:
            return {**row, "stream_id": stream, "kind": "seat"}
        raise VerbError("routing_actor_stale", "Refresh the caller generation")
    if auth.get("service_authenticated") and auth.get("service_actor"):
        return {"kind": "service", "service_actor": auth["service_actor"]}
    raise VerbError("routing_unauthorized", "Use a current seat or direct operator connection")


def audit_text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise VerbError("routing_reason_required", "Provide a short reason or authority reference")
    import re
    if re.search(r"(?i)(?:password|secret|token|bearer|api.key)\s*[:= ]|(?:^|\s)(?:~/|/|[a-z]:\\)", value):
        raise VerbError("routing_private_text", "Omit private paths and credentials")
    return authority.scrub(value, 512)


def _proposed(msg, active, cat):
    if "target_revision" in msg:
        raise VerbError("routing_invalid_snapshot", "Select a saved snapshot or a draft")
    mode = msg.get("mode", active["mode"])
    if mode not in ("off", "compare", "enforce"):
        raise VerbError("routing_invalid_mode", "Choose off, compare or enforce")
    draft = msg.get("policy", active["policy"])
    if draft is None:
        raise VerbError("routing_no_policy", "Provide a complete policy")
    return {"mode": mode, "policy": policy.validate_policy(draft, cat)}


def _snapshot(conn, msg, active, cat):
    if "target_revision" in msg:
        number = msg["target_revision"]
        if type(number) is not int or "policy" in msg or "mode" in msg:
            raise VerbError("routing_invalid_snapshot", "Provide only the prior revision")
        msg = db.current(conn, number)
    return _proposed(msg, active, cat)


def _preview(snapshot, context, cat):
    identifier = uuid.uuid4().hex
    if snapshot["policy"] is None:
        return dict(decision_id=identifier, error_code="routing_no_policy")
    try:
        # Simulated actors and approvals have no authority outside this pure call.
        outcome = policy.resolve(snapshot["policy"], {**context, "now": time.time()}, cat)
        if context.get("approved_tuple"):
            bind_grant(outcome, context)
        return dict(outcome, decision_id=identifier)
    except (policy.RoutingError, VerbError) as exc:
        return dict(decision_id=identifier, error_code=exc.code, error=str(exc))


def verify_assignment(conn, policy_data, context, *, authorized):
    """Verify assignment authority and live lane membership before routing."""
    if "assignment" not in context:
        return
    if not authorized or not isinstance(context.get("spec_id"), str) or not context["spec_id"].strip():
        raise VerbError("routing_assignment_forbidden", "Bind this assignment to authorized work")
    policy.assignment_case(policy_data, context)
    facts = context["assignment"]
    for value in facts.values():
        audit_text(value)
    if "lane_id" in facts:
        from store_work_index import effective_member_ids
        lane = conn.execute("SELECT * FROM v2_assistant_composite_lanes WHERE lane_id=? "
                            "AND work_state='active'", (facts["lane_id"],)).fetchone()
        if not lane or context["spec_id"] not in effective_member_ids(conn, dict(lane)):
            raise VerbError("routing_assignment_stale", "Refresh the dedicated advisor lane and work")


def authorize(conn, settings, context, origin, key, *, privileged, inherited=False, approved=None,
              continuing=None):
    fields = dict(stream_id=context["caller_stream_id"], generation=context["caller_generation"],
                  role=context["role"], host=context["host"], spec_id=context["spec_id"], spawn_key=key,
                  phase=context["phase"], expected_revision=settings["revision"])
    governed = "assignment_rules" in settings["policy"]
    if governed:
        fields.update(assignment=context.get("assignment"), complexity=context["complexity"])
        if context["role"] == "qa":
            fields.update({k: origin[k] for k in ("surface", "cycle", "candidate")})
    scope = db.scope(fields)
    grant = approved or db.approval(conn, scope, time.time(), continuing=continuing)
    if grant:
        context["approved_tuple"] = grant
    verify_assignment(conn, settings["policy"], context, authorized=privileged or inherited or bool(grant))
    if governed and grant and isinstance(context.get("override"), dict):
        # An exact desk grant can authorize a frontier choice without delegating other overrides.
        if (context["role"] == "qa" and all(context["override"].get(k) == grant[k] for k in policy.TUPLE_FIELDS)
                and grant["effort"] == "high"):
            context["authorized_override"] = True
    return scope


def bind_grant(receipt, context, scope=None):
    if receipt["desk_approval_required"] or ("assignment" in context and "approved_tuple" in context):
        if any(context["approved_tuple"][k] != receipt[k] for k in policy.TUPLE_FIELDS):
            raise VerbError("routing_approval_denied", "Refresh the exact assignment grant")
        if scope is not None:
            receipt["approval_id"] = scope


def _authenticated_case(conn, supplied, caller, auth, admin, snapshot, active):
    case = {k: v for k, v in supplied.items()
            if k in ("host", "role", "phase", "spec_id", "complexity", "risk", "override", "assignment")}
    case.update(caller_stream_id=caller.get("stream_id"), caller_generation=caller.get("session_generation"),
                caller_provider=caller.get("provider"), caller_model=caller.get("effective_model"),
                authorized_override=admin)
    if "assignment" in case and case.get("role") not in policy.ROLES:
        raise VerbError("routing_role_unknown", "Provide the assigned role")
    origin = {}
    if case.get("role") == "qa" and "assignment_rules" in snapshot["policy"]:
        import model_routing_qa as qa
        phase = case.get("phase") or "qa"
        message = dict(qa_spec_id=case.get("spec_id"), qa_surface=supplied.get("surface"),
                       qa_cycle=supplied.get("cycle"), phase=phase,
                       routing={k: supplied.get(k) for k in ("candidate", "producers")})
        if caller["kind"] == "operator":
            message["_auth_context"] = auth
        origin = qa.origin(conn, message, caller)
        case.update(phase=phase, producer_providers=origin["producer_providers"],
                    producer_complexity=origin["producer_complexity"])
    # Only an unchanged live snapshot can use a real, unspent grant.
    key = supplied.get("spawn_key")
    if (isinstance(key, str) and key and snapshot["policy"] == active["policy"]
            and snapshot["mode"] == active["mode"]):
        for field in ("role", "host", "phase", "spec_id", "complexity"):
            case.setdefault(field, None)
        authorize(conn, active, case, origin, key, privileged=admin)
    else:
        verify_assignment(conn, snapshot["policy"], case, authorized=admin)
    return case


def _approve(conn, msg, active, who, reason, cat):
    fields = ("stream_id", "generation", "host", "spec_id", "role", "spawn_key", "provider", "model", "effort")
    if not all(isinstance(msg.get(k), str) and msg[k].strip() == msg[k] and msg[k] for k in fields):
        raise VerbError("routing_approval_invalid", "Bind one complete work request and tuple")
    row = _seat_conn(conn, msg["stream_id"])
    now, expires = time.time(), msg.get("expires_at")
    if (not row or row["status"] != "open" or row["session_generation"] != msg["generation"]
            or type(expires) not in (int, float) or not math.isfinite(expires) or expires <= now):
        raise VerbError("routing_approval_stale", "Check the requesting generation and expiry")
    approved = {k: msg[k] for k in ("provider", "model", "effort")}
    context = dict(role=msg["role"], spec_id=msg["spec_id"], caller_stream_id=msg["stream_id"],
                   caller_generation=msg["generation"], now=now, host=msg["host"],
                   phase=msg.get("phase") or ("qa" if msg["role"] == "qa" else None))
    if active["policy"] and "assignment_rules" in active["policy"]:
        if msg["role"] not in policy.ROLES:
            raise VerbError("routing_approval_invalid", "Choose a governed role")
        if msg.get("complexity") not in policy.COMPLEXITIES:
            raise VerbError("routing_approval_invalid", "Bind the approval to the requested complexity")
        if msg["role"] == "qa" and (not all(isinstance(msg.get(k), str) and msg[k] for k in ("surface", "candidate"))
                                    or type(msg.get("cycle")) is not int or msg["cycle"] < 1):
            raise VerbError("routing_approval_invalid", "Bind the exact review surface, cycle and candidate")
        if "assignment" in msg:
            context["assignment"] = msg["assignment"]
            verify_assignment(conn, active["policy"], context, authorized=True)
    elif any(k in msg for k in ("assignment", "complexity", "surface", "cycle", "candidate")):
        raise VerbError("routing_approval_invalid", "Use assignment fields only with assignment rules")
    if not active["policy"] or not (policy.requires_approval(
            policy.validate_policy(active["policy"], cat), context, cat, approved) or "assignment" in context):
        raise VerbError("routing_approval_denied", "Only exact desk-required grants can be approved")
    key = db.scope(msg)
    if not conn.execute(
        "INSERT OR IGNORE INTO routing_approvals VALUES(?,?,?,?,?,?,NULL,?)",
        (key, who, db.canonical(approved), expires, reason, audit_text(msg.get("authority_ref")), now),
    ).rowcount:
        raise VerbError("routing_approval_exists", "Use the existing approval or a fresh request key")
    return dict(approval_id=key, revision=active["revision"], expires_at=expires)


def _focus(conn, msg, active, cat, who):
    """The operator stages a revision-bound snapshot. Only the current desk can apply it."""
    auth = msg.get("_auth_context") or {}
    if msg["action"] == "authorize_focus":
        after = _snapshot(conn, msg, active, cat)
        digest = db.digest([active["revision"], after])
        if (not direct(auth) or "enforce" in (active["mode"], after["mode"])
                or "policy" not in msg or "mode" not in msg or after["policy"]["version"] != 2
                or msg.get("confirm_policy") != digest
                or msg.get("confirm_source") != after["policy"]["assignment_rules"]["source_digest"]):
            raise VerbError("routing_confirmation_required", "Confirm the exact off or compare profile preview")
        approval = dict(revision=active["revision"], confirm_policy=digest,
                        provider=after["policy"]["preferred_provider"], mode=after["mode"])
        conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES ('model_routing.focus',?)", (
            db.canonical(dict(approval, policy=after["policy"], reason=audit_text(msg.get("reason")))),))
        return approval

    if any(k in msg for k in ("policy", "mode", "target_revision")):
        raise VerbError("routing_invalid_snapshot", "Select only the authorized focus")
    row = conn.execute("SELECT v FROM kv WHERE k='model_routing.focus'").fetchone()
    grant = json.loads(row[0]) if row else {}
    if (not grant or grant["revision"] != active["revision"] or msg.get("provider") != grant["provider"]
            or "enforce" in (active["mode"], grant["mode"])
            or msg.get("confirm_policy", grant["confirm_policy"]) != grant["confirm_policy"]):
        raise VerbError("routing_confirmation_required", "Obtain a current operator confirmation for this focus")
    after = _snapshot(conn, grant, active, cat)
    if db.digest([active["revision"], after]) != grant["confirm_policy"]:
        raise VerbError("routing_confirmation_required", "Refresh the exact operator preview")
    return dict(db.publish(conn, active, after, who, grant["reason"], None),
                provider=grant["provider"], confirm_policy=grant["confirm_policy"])


def _dispatch(conn, msg, cat):
    auth = msg.get("_auth_context") or {}
    caller = actor(conn, auth)
    if caller["kind"] == "service":
        raise VerbError("routing_unauthorized", "Service connections cannot manage policy")
    admin = direct(auth) or is_desk(conn, caller)
    active = db.current(conn)
    action = msg.get("action")
    if action == "get":
        public = {k: cat[k] for k in ("catalog_version", "models", "available_models") if k in cat}
        return dict(active, catalog=public, can_write=admin, can_confirm=direct(auth))
    if action == "history":
        return dict(history=db.history(conn))
    if action == "differences":
        if not admin:
            raise VerbError("routing_forbidden", "Only the desk or direct operator may inspect comparisons")
        rows = conn.execute("""SELECT receipt FROM routing_decisions
            WHERE json_array_length(receipt,'$.differences') > 0 ORDER BY rowid DESC LIMIT 100""")
        fields = ("decision_id", "revision", "stream_id", "generation", "role", "spec_id", "msg_id",
                  "actual", "account", "proposed", "differences", "delivery_outcome")
        decisions = (db.selection_only(json.loads(row[0])) for row in rows)
        return dict(differences=[{k: v for k, v in decision.items() if k in fields} for decision in decisions])
    if action == "decision":
        if not isinstance(msg.get("decision_id"), str):
            raise VerbError("routing_decision_unknown", "Provide a decision ID")
        row = conn.execute("SELECT receipt FROM routing_decisions WHERE decision_id=?",
                           (msg.get("decision_id"),)).fetchone()
        if row:
            receipt = json.loads(row[0])
            if admin or (caller["stream_id"], caller["session_generation"]) in (
                    (receipt.get("caller_stream_id"), receipt.get("caller_generation")),
                    (receipt.get("stream_id"), receipt.get("generation"))):
                return dict(decision=db.review_outcome(conn, db.selection_only(receipt)))
        raise VerbError("routing_decision_unknown", "Check the decision ID and caller")
    if action == "preview":
        cases = msg.get("cases", [])
        if not isinstance(cases, list) or len(cases) > 256 or not all(isinstance(c, dict) for c in cases):
            raise VerbError("routing_cases_invalid", "Provide up to 256 context objects")
        after = _snapshot(conn, msg, active, cat)
        handoff = None
        if msg.get("use_requester") is True:
            if len(cases) != 1:
                raise VerbError("routing_cases_invalid", "Provide one request for an authenticated preview")
            if caller.get("routing_integrity") == "mismatch":
                raise VerbError("routing_actor_mismatch", "Repair the caller's launch identity")
            if "handoff_from_stream_id" in cases[0]:
                from model_routing import preview_handoff
                if after["policy"] != active["policy"] or after["mode"] != active["mode"]:
                    raise VerbError("routing_invalid_snapshot", "Preview a handoff against current settings")
                handoff = preview_handoff(conn, cases[0], auth, active)
            else:
                cases = [_authenticated_case(conn, cases[0], caller, auth, admin, after, active)]
        source = after["policy"].get("assignment_rules", {}).get("source_digest")
        return dict(revision=active["revision"], proposed=after,
                    **({"confirm_source": source} if source else {}),
                    confirm_policy=db.digest([active["revision"], after]),
                    results=[dict(current=handoff, proposed=handoff)] if handoff else [
                        dict(current=_preview(active, case, cat),
                             proposed=_preview(after, case, cat)) for case in cases])
    if not admin and action != "qa_attest_legacy":
        raise VerbError("routing_forbidden", "Only the bound desk or direct operator may write")
    if action == "focus" and (caller["kind"] != "seat" or not is_desk(conn, caller)):
        raise VerbError("routing_forbidden", "Only the current desk can switch focus")
    who = ("operator" if direct(auth) else caller["stream_id"] + "@" + caller["session_generation"])
    request_id = msg.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
        raise VerbError("routing_request_required", "Supply a stable request ID")
    fingerprint = db.digest([who, auth.get("operator_principal") if direct(auth) else None,
                             {k: v for k, v in msg.items() if not k.startswith("_")
                              and k not in ("stream_token", "token", "local_admin_token")}])
    key = db.digest(request_id)
    prior = conn.execute("SELECT fingerprint,response FROM routing_writes WHERE request_id=?", (key,)).fetchone()
    if prior:
        if fingerprint != prior[0]:
            raise VerbError("idempotency_key_conflict", "Request ID already used for a different edit")
        return json.loads(prior[1])
    expected = msg.get("expected_revision", active["revision"] if action == "focus" else None)
    if type(expected) is not int or expected != active["revision"]:
        raise VerbError("routing_revision_conflict", "Refresh policy before saving", revision=active["revision"])
    reason = audit_text(msg.get("reason")) if action != "focus" else None
    if action in ("focus", "authorize_focus"):
        result = _focus(conn, msg, active, cat, who)
    elif action == "qa_attest_legacy":
        import model_routing_qa
        result = model_routing_qa.attest_legacy(conn, {**msg, "reason": reason}, caller)
    elif action == "approve":
        result = _approve(conn, msg, active, who, reason, cat)
    elif action in ("publish", "rollback"):
        if ((action == "publish" and not ("policy" in msg and "mode" in msg and "target_revision" not in msg))
                or (action == "rollback" and "target_revision" not in msg)):
            raise VerbError("routing_invalid_snapshot", "Publish a complete snapshot or select a prior revision")
        after = _snapshot(conn, msg, active, cat)
        if "enforce" in (active["mode"], after["mode"]):
            source = after["policy"].get("assignment_rules", {}).get("source_digest")
            if (not direct(auth) or msg.get("confirm_policy") != db.digest([active["revision"], after])
                    or (source and msg.get("confirm_source") != source)):
                raise VerbError("routing_confirmation_required", "Operator must confirm the exact preview")
        elif any((state["policy"] or {}).get("version") == 2 for state in (active, after)):
            if not (direct(auth) and after["mode"] == "off"):
                raise VerbError("routing_confirmation_required", "Use the approved desk focus switch")
        if after["mode"] == "enforce":
            import model_routing_qa
            model_routing_qa.require_legacy_ready(conn)
        result = db.publish(conn, active, after, who, reason, msg.get("target_revision"))
    else:
        raise VerbError("routing_action_unknown", "Unknown routing operation")
    conn.execute("INSERT INTO routing_writes VALUES(?,?,?)", (key, fingerprint, db.canonical(result)))
    return result


def read_only(msg):
    return msg.get("action") in ("get", "history", "decision", "preview", "differences")


def dispatch(conn, msg):
    try:
        if read_only(msg):
            # The Store feature reader already owns a consistent read snapshot.
            return {"type": "model_routing.ok", **_dispatch(conn, msg, catalog())}
        with transaction(conn):
            return {"type": "model_routing.ok", **_dispatch(conn, msg, catalog())}
    except (policy.RoutingError, QaError) as exc:
        raise VerbError(exc.code, str(exc), **getattr(exc, "extra", {})) from None
