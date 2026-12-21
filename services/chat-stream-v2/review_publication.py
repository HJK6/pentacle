"""Publish one retained batch using the current desk and the switched thread writer."""
from datetime import timedelta
import json

import store_lifecycle_authority as authority
import thread_registry
import thread_tags
from review_runs import uncertain, instant, one, remember, replay, required, stamp
from sessions import VerbError


def switched(c):
    # The older writer does not provide an authoritative destination in its payload.
    if not hasattr(thread_tags, "APPEND_V2"):
        return False
    return (thread_tags.setting(c, thread_tags.LEGACY_CUTOFF) == "on"
            and thread_tags.setting(c, thread_tags.APPEND_V2) == "on")


def grant(c, rid, data, operator, actor, now):
    if not operator:
        raise VerbError("not_authorized", "operator authority required")
    if not one(c, "SELECT 1 FROM review_rules WHERE rule=? AND enabled=1", rid):
        raise VerbError("invalid_transition", "active enrollment required")
    enabled = data.get("enabled")
    if type(enabled) is not bool or enabled and not switched(c):
        raise VerbError("invalid_transition", "switched thread writer required")
    if enabled and one(c, "SELECT 1 FROM review_scopes WHERE rule=? AND automated=0", rid):
        if uncertain(c, rid) or one(c, """SELECT 1 FROM review_runs
                WHERE rule=? AND state IN ('scheduled','running')
                UNION ALL SELECT 1 FROM review_gaps WHERE rule=?""", rid, rid):
            raise VerbError("invalid_transition", "reconcile earlier runs before first publication grant")
    evidence = required(data.get("evidence"))
    if not c.execute("""UPDATE review_scopes SET granted=?,automated=MAX(automated,?),evidence=? WHERE rule=?
            AND audience='operator' AND composite=?""",
            (enabled, enabled, json.dumps([actor,now,evidence]), rid, required(data.get("composite")))).rowcount:
        raise VerbError("invalid_transition", "unrecognized publication scope")
    return {"granted": enabled}


def authorized(c, rid, run, composite, actor, generation):
    row = one(c, """SELECT o.*,s.opening,s.thread,r.report,p.binding FROM review_outputs o
        JOIN review_scopes s USING(rule) JOIN review_rules p USING(rule)
        JOIN review_runs r ON r.run=o.run AND r.rule=o.rule
        JOIN v2_recurring_schedules v ON v.recurring_id=o.rule
        WHERE o.run=? AND o.rule=? AND s.composite=? AND s.audience='operator'
        AND s.granted=1 AND p.enabled=1 AND o.publication IS NOT NULL""", run, rid, composite)
    if (not row or row["binding"] != (authority.configured(c) or {}).get("name")
            or not authority.holder_is(c, actor, generation)):
        raise VerbError("not_authorized", "current desk and review grant required")
    return row


def destination(c, row, stream, target):
    if not (switched(c) and row["thread"] and target
            and one(c, "SELECT 1 FROM v2_threads WHERE thread_id=? AND stream_id=? AND request_id=?",
                    row["thread"], stream, row["opening"])
            and thread_registry.canonical_thread_id(c, row["thread"]) == target):
        raise ValueError("review_publication_refused")


def guard(c, stream, key, actor, generation, payload, tags):
    """Synchronous, inside the existing writer transaction. Raise on any missing proof."""
    ref = one(c, "SELECT rule,run FROM review_outputs WHERE publication=?", key)
    if not ref:
        raise ValueError("review_publication_refused")
    row = authorized(c, ref["rule"], ref["run"], stream, actor, generation)
    target = payload.get("thread_id")
    destination(c, row, stream, target)
    if (row["receipt"] or target != row["target"] or tags != ["thread:" + target]
            or payload.get("message") != row["message"] or payload.get("publish_kind") != "prose"
            or payload.get("attachment_ids") or payload.get("dashboard_link") or payload.get("evidence_refs")):
        raise ValueError("review_publication_refused")


def recover(c, row, stream):
    """An existing key with missing or inconsistent evidence can never authorize a new post."""
    prior = one(c, """SELECT stream_id,canonical_payload_json,event_id,created_at FROM v2_assistant_composite_publications
        WHERE publication_key=?""", row["publication"])
    if not prior:
        if row["receipt"]:
            raise VerbError("invalid_transition", "retained publication requires reconciliation")
        return None
    target = row["target"]
    payload = json.loads(prior["canonical_payload_json"])
    event = thread_tags.bound_event(c, prior["event_id"])
    tags = thread_tags.live_tags(c, ("publication", stream, row["publication"]))
    if (not target or prior["stream_id"] != stream or payload.get("thread_id") != target
            or payload.get("message") != row["message"] or not event or event["stream_id"] != stream
            or json.loads(event["event_json"]).get("text") != row["message"]
            or tags != [("thread", target)]):
        raise VerbError("invalid_transition", "unverified publication filing")
    now = stamp(instant(prior["created_at"]))
    run = one(c, "SELECT started,finish_s FROM review_runs WHERE run=?", row["run"])
    deadline = stamp(instant(run["started"]) + timedelta(seconds=run["finish_s"]))
    c.execute("""UPDATE review_outputs SET receipt=?,recorded=? WHERE run=? AND receipt IS NULL""",
              (str(prior["event_id"]), now, row["run"]))
    late = now >= deadline
    c.execute("""UPDATE review_runs SET state=?,reason=?,finished=? WHERE run=? AND state='running'""",
              ("failed" if late else "completed", "publication_timeout" if late else None, now, row["run"]))
    c.execute("UPDATE review_issues SET due=NULL WHERE subject=?", ("output-" + row["run"],))
    return dict(event_id=prior["event_id"], thread_id=target, publication_key=row["publication"])


async def publish(surface, msg, actor, request, digest):
    """Only an authenticated desk can request publication. The run fixes the operation key."""
    from thread_composite import _sources
    data = msg.get("data")
    if not isinstance(data, dict) or set(data) != {"run"}:
        raise VerbError("invalid_request", "supply the retained run only")
    rid, run = msg["recurring_id"], required(data["run"])
    auth = msg["_auth_context"]
    composite = getattr(surface, "review_composite", None)
    ledger = getattr(composite, "thread_ledger", None)
    if not ledger or not auth.get("token_verified") or auth.get("scoped_principal") or auth.get("dot_principal"):
        raise VerbError("not_authorized", "primary thread ledger required")
    stream = composite.config.stream_id

    def transaction(c, *, original=None, target=None):
        c.execute("BEGIN IMMEDIATE")
        try:
            row = authorized(c, rid, run, stream, actor, auth["session_generation"])
            if not replay(c, actor, request, digest):
                remember(c, actor, request, digest, {"publication": row["publication"]})
            receipt = recover(c, row, stream)
            if not receipt:
                if not switched(c):
                    raise VerbError("invalid_transition", "thread cutover required")
                if original:
                    if row["thread"] and row["thread"] != original:
                        raise ValueError("review_publication_refused")
                    c.execute("UPDATE review_scopes SET thread=? WHERE rule=?", (original, rid))
                    row["thread"] = original
                    destination(c, row, stream, target)
                    _sources(c, ledger, target)
                    c.execute("UPDATE review_outputs SET target=? WHERE run=?", (target, run))
            c.commit()
            return row, receipt
        except Exception:
            c.rollback()
            raise

    try:
        row, receipt = await surface._recurring_write(transaction)
        if not receipt:
            original = row["thread"]
            if not original:
                opened = await ledger.request("thread.open", dict(title="Review findings",
                                              request_id=row["opening"]), auth)
                original = opened["thread_id"]
            shown = await ledger.request("thread.show", {"thread_id": original}, auth)
            target = shown["canonical_thread_id"]
            if target != original:
                shown = await ledger.request("thread.show", {"thread_id": target}, auth)
            if shown["state"] != "open" or shown["canonical_thread_id"] != target or shown.get("return"):
                raise ValueError("review_publication_refused")
            row, receipt = await surface._recurring_write(
                lambda c: transaction(c, original=original, target=target))
        if not receipt:
            await composite.publish(dict(type="assistant.publish", request_id=row["publication"],
                composite_stream_id=stream, publish_kind="prose", message=row["message"],
                note_type="result", ref="report:" + row["report"], tags=["thread:" + target],
                _auth_context=auth), actor_stream_id=actor)
            _, receipt = await surface._recurring_write(transaction)
            if not receipt:
                raise ValueError("missing publication")
    except (KeyError, ValueError) as exc:
        raise VerbError("invalid_transition", "publication pending, verify authority and filing") from exc
    await surface._broadcast_recurring("recurring_updated", rid)
    return {"type": "schedule.recurring.review.ok", "recurring_id": rid, **receipt}
