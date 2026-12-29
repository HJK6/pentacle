"""QA-specific admission and spec-issue verbs; never infer intent from prose."""

from __future__ import annotations

import hashlib
import json
import logging

from sessions import VerbError
from store_qa import QaError

log = logging.getLogger("chat_streamd_v2.qa_dispatch")
BUG_REF = "spec_pentacle__qa_dispatch_reject_counter_2026_09"

FIELDS = ("qa_spec_id", "qa_surface", "qa_cycle")


def classified(msg, row):
    return any(msg.get(k) is not None for k in FIELDS) or any(
        str(row.get(k) or "").lower() == "qa" for k in ("role", "phase")
    )


async def warn_unclassified_verdict(store, report):
    """Warn that a verdict came from a seat the counter cannot see; never refuse.

    A seat commissioned with QA fields has a commission row and is counted.
    """
    try:
        commissioned = await store.read_feature(lambda conn: conn.execute(
            "SELECT 1 FROM v2_qa_commissions WHERE reviewer=? AND generation=? LIMIT 1",
            (report.get("from_stream_id"), report.get("session_generation"))).fetchone())
    except Exception:  # noqa: BLE001 - a warning never fails the ingest
        commissioned = None
    if commissioned:
        return
    log.warning(
        "subsystem=qa_dispatch event=qa_verdict_unclassified_seat stream_id=%s report_id=%s qa_verdict=%s",
        report.get("from_stream_id"),
        report.get("report_id"),
        report.get("qa_verdict"),
        extra={
            "subsystem": "qa_dispatch",
            "event": "qa_verdict_unclassified_seat",
            "stream_id": report.get("from_stream_id"),
            "report_id": report.get("report_id"),
            "qa_verdict": report.get("qa_verdict"),
        },
    )


async def actor(store, msg):
    auth = msg.get("_auth_context")
    if isinstance(auth, dict):
        owner = auth.get("stream_id") if auth.get("token_verified") else None
        verified_generation = auth.get("session_generation") if owner else None
    else:
        token = msg.get("stream_token")
        state = (
            await store.stream_token_state(hashlib.sha256(token.encode()).hexdigest())
            if isinstance(token, str) and token
            else None
        )
        owner = (
            state.get("stream_id")
            if state
            and state.get("status") == "open"
            and state.get("token_hash_version") == "sha256:v1"
            else None
        )
        verified_generation = state.get("session_generation") if owner else None
    claims = [msg.get(k) for k in ("from_stream_id", "caller_stream_id") if msg.get(k)]
    if not owner and not claims and msg.get("stream_token") is None and not (isinstance(auth, dict) and auth.get("stream_id")):
        return "", ""
    if not owner or any(value != owner for value in claims):
        raise VerbError(
            "qa_unauthorized", "QA mutation requires a verified matching caller token"
        )
    host, name = owner.split(":", 1)
    row = await store.fetch_session(host, name)
    if not row or row.get("status") != "open":
        raise VerbError("qa_unauthorized", "QA caller is not open")
    if verified_generation is not None and row["session_generation"] != verified_generation:
        raise VerbError("qa_unauthorized", "QA caller generation changed")
    expected = msg.get("_qa_owner_generation")
    if expected is not None and row["session_generation"] != expected:
        raise VerbError("qa_unauthorized", "scheduled QA owner generation changed")
    return owner, row["session_generation"]


async def ruling_actor(store, msg):
    """A `--ruling` adjudication: only the operator or the bound front desk."""
    auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
    if auth.get("operator_authenticated") and not auth.get("token_verified"):
        return str(auth.get("operator_principal") or "operator"), "operator"
    owner, generation = await actor(store, msg)
    if not owner or not await store.lifecycle_authority_holder(owner, generation):
        raise VerbError("qa_unauthorized", "a ruling requires the bound front desk or the operator")
    return owner, generation


async def admit(
    store,
    msg,
    *,
    row,
    reviewer,
    generation,
    msg_id,
    check_only=False,
    handoff=False,
    existing_reviewer=False,
    receipt_id=None,
):
    if existing_reviewer and "routing" in msg and not any(msg.get(key) is not None for key in FIELDS):
        raise VerbError("routing_review_required", "Supply a typed QA commission for a routed send")
    if not classified(msg, row):
        return None
    if handoff and not msg.get("_routing_qa_handoff"):
        from model_routing_qa import current

        if await store.read_feature(lambda conn: current(conn)["mode"]) == "enforce":
            raise VerbError("qa_handoff_unbound", "Commission a fresh independent reviewer or hand off an open review")
        return None
    if existing_reviewer and not any(msg.get(key) is not None for key in FIELDS):
        return None
    owner, owner_generation = await actor(store, msg)
    # Semantic send retries exclude transport request identity; changed bodies
    # under the same msg id are a conflict, not a fresh commission.
    payload = {
        k: msg[k]
        for k in (
            "text",
            "message",
            "initial_prompt",
            "initial_prompt_blob_sha",
            "attachments",
            "inbox",
        )
        if k in msg
    }
    payload_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    try:
        return await store.qa_admit(
            scope={
                "spec_id": msg.get("qa_spec_id"),
                "surface": msg.get("qa_surface"),
            },
            actor=owner,
            actor_generation=owner_generation,
            reviewer=reviewer,
            generation=generation,
            msg_id=msg_id,
            payload_hash=payload_hash,
            target_specs=row.get("spec_ids") or [row.get("spec_id")],
            check_only=check_only,
            existing_reviewer=existing_reviewer,
            phase=row.get("phase"),
            routing_message={**msg, "_routing_qa_receipt": receipt_id} if receipt_id else msg,
        )
    except QaError as exc:
        log.info(
            "subsystem=qa_dispatch bug_ref=%s refusal=%s",
            BUG_REF,
            exc.code,
            extra={"subsystem": "qa_dispatch", "bug_ref": BUG_REF, "refusal": exc.code},
        )
        raise VerbError(exc.code, str(exc), **exc.extra) from exc


async def start_existing_review(store, msg, reviewer, commission, *, continuing=False):
    """Recheck the admitted commission in the Store writer before provider input."""
    from model_routing import check_reviewer
    from model_routing_qa import start_review
    from store_qa import _session

    def start(conn):
        with conn:
            target = _session(conn, reviewer) or {}
            if (target.get("status") != "open"
                    or target.get("session_generation") != commission["generation"]):
                raise QaError("qa_reviewer_generation_conflict", "QA reviewer changed before input")
            authenticated = {}
            if commission["coordinator_generation"] != "operator":
                authenticated = _session(conn, commission["coordinator"]) or {}
                if authenticated.get("session_generation") != commission["coordinator_generation"]:
                    raise QaError("qa_unauthorized", "QA owner generation changed before input")
            start_review(conn, target, {**msg, "phase": commission["phase"],
                                        "_routing_meter": getattr(store, "routing_meter", {})}, authenticated,
                         commission["msg_id"], policy_check=check_reviewer, continuing=continuing)

    try:
        return await store._submit_spec_commit(start)
    except QaError as exc:
        raise VerbError(exc.code, str(exc), phase="not_started", **exc.extra) from exc
    except VerbError as exc:
        raise VerbError(exc.code, str(exc), **{**exc.extra, "phase": "not_started"}) from exc


async def scope_warning(store, reviewer, generation):
    """Report missing commission scope without refusing a successful spawn."""
    try:
        if not generation:
            return "QA commission scope is unknown."
        row = await store.submit(lambda conn: conn.execute(
            "SELECT spec_id,surface FROM v2_qa_commissions WHERE reviewer=? AND generation=? AND msg_id=0",
            (reviewer, generation)).fetchone())
        if row is not None and (row[0] or row[1]):
            return None
    except Exception:
        pass
    return "QA commission scope is unknown."


async def issue(store, msg):
    verb = str(msg["type"]).rsplit(".", 1)[-1]
    ruling = verb == "adjudicate" and msg.get("ruling_id") is not None
    if ruling:
        owner, generation = await ruling_actor(store, msg)
    else:
        owner, generation = await actor(store, msg) if verb != "show" else ("", "")
    if verb != "show" and not owner:
        raise VerbError("qa_unauthorized", "QA mutation requires a verified matching caller token")
    try:
        result = await store.qa_issue(
            verb, msg, actor=owner, actor_generation=generation, ruling_authority=ruling
        )
    except QaError as exc:
        log.info(
            "subsystem=qa_dispatch bug_ref=%s refusal=%s",
            BUG_REF,
            exc.code,
            extra={"subsystem": "qa_dispatch", "bug_ref": BUG_REF, "refusal": exc.code},
        )
        raise VerbError(exc.code, str(exc), **exc.extra) from exc
    return {"type": f"coordination.spec_issue.{verb}.ok", **result}
