"""One desk-authored choice through the protected assistant writer."""
from datetime import datetime, timedelta, timezone
import json

import store_lifecycle_authority as authority
import thread_home
import thread_tags
from review_findings import future
from review_runs import uncertain, instant, issue, one, remember, replay, required, stamp
from sessions import VerbError


def switched(c):
    return all(thread_tags.setting(c, name) == "on" for name in
               (thread_tags.LEGACY_CUTOFF, thread_tags.APPEND_V2, thread_tags.PROTECTED_HOME))


def grant(c, rid, data, operator, actor, now):
    if not operator:
        raise VerbError("not_authorized", "operator authority required")
    if not one(c, "SELECT 1 FROM review_rules WHERE rule=? AND enabled=1", rid):
        raise VerbError("invalid_transition", "active enrollment required")
    enabled = data.get("enabled")
    if type(enabled) is not bool or enabled and not switched(c):
        raise VerbError("invalid_transition", "protected assistant writer required")
    if enabled and one(c, "SELECT 1 FROM review_scopes WHERE rule=? AND questions_enabled=0", rid):
        if uncertain(c, rid) or one(c, """SELECT 1 FROM review_runs
                WHERE rule=? AND state IN ('scheduled','running')
                UNION ALL SELECT 1 FROM review_gaps WHERE rule=?""", rid, rid):
            raise VerbError("invalid_transition", "reconcile earlier runs before first publication grant")
    stream = required(data.get("composite"))
    evidence = required(data.get("evidence"))
    if not c.execute("""UPDATE review_scopes SET questions_enabled=?,evidence=? WHERE rule=?
            AND audience='operator' AND composite=?""",
            (enabled, json.dumps([actor,now,evidence]), rid, stream)).rowcount:
        raise VerbError("invalid_transition", "unrecognized publication scope")
    settle_batches(c, rid, stream, now)
    if "reconcile" in data:
        confirm_outstanding(c, rid, data["reconcile"], actor, now, evidence)
    return {"granted": enabled}


def authorized(c, rid, finding, stream, actor, generation):
    row = one(c, """SELECT f.*,r.report,p.binding,s.questions_enabled,o.publication AS batch,
            o.receipt AS intake FROM review_findings f JOIN review_scopes s USING(rule)
        JOIN review_rules p USING(rule) JOIN review_runs r ON r.run=f.run AND r.rule=f.rule
        JOIN review_outputs o ON o.run=r.run AND o.rule=r.rule
        JOIN v2_recurring_schedules v ON v.recurring_id=f.rule
        WHERE f.finding=? AND f.rule=? AND s.composite=? AND s.audience='operator'
        AND p.enabled=1""", finding, rid, stream)
    if (not row or row["binding"] != (authority.configured(c) or {}).get("name")
            or not authority.holder_is(c, actor, generation)):
        raise VerbError("not_authorized", "current desk and operator scope required")
    return row


def guard(c, stream, key, actor, generation, payload, tags):
    """The existing reserved-key hook runs inside the publication transaction."""
    q = one(c, """SELECT q.*, f.rule FROM review_questions q JOIN review_findings f USING(finding)
        WHERE q.publication=?""", key)
    if not q:
        raise ValueError("review_publication_refused")
    row = authorized(c, q["rule"], q["finding"], stream, actor, generation)
    target = payload.get("thread_id")
    if (not row["questions_enabled"] or not switched(c) or row["state"] != "open"
            or row["revision"] != q["revision"] or q["receipt"] or q["cancelled"]
            or not target or target != q["target"] or tags != ["thread:" + target]
            or thread_home.publication_home(c, stream, target) != target
            or payload.get("message") != q["message"] or payload.get("publish_kind") != "prose"
            or payload.get("ref", "report:" + row["report"]) != "report:" + row["report"]
            or payload.get("note_type", "result") != "result" or payload.get("about_thread_id")
            or payload.get("attachment_ids") or payload.get("dashboard_link") or payload.get("evidence_refs")):
        raise ValueError("review_publication_refused")


def verified(c, row, stream):
    """Verify the original filing, including legacy batches. Never create a replacement."""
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
            or row["receipt"] and row["receipt"] != str(prior["event_id"])
            or tags != [("thread", target)]):
        raise VerbError("invalid_transition", "unverified publication filing")
    return prior


def recover(c, row, stream):
    prior = verified(c, row, stream)
    if not prior:
        return None
    target = row["target"]
    now = stamp(instant(prior["created_at"]))
    if "finding" in row:
        c.execute("""UPDATE review_questions SET receipt=?,recorded=? WHERE publication=?""",
                  (str(prior["event_id"]), now, row["publication"]))
        subject = row["publication"]
    else:
        run = one(c, "SELECT started,finish_s FROM review_runs WHERE run=?", row["run"])
        late = now >= stamp(instant(run["started"]) + timedelta(seconds=run["finish_s"]))
        c.execute("""UPDATE review_outputs SET receipt=?,recorded=? WHERE run=? AND receipt IS NULL""",
                  (str(prior["event_id"]), now, row["run"]))
        c.execute("""UPDATE review_runs SET state=?,reason=?,finished=? WHERE run=? AND state='running'""",
                  ("failed" if late else "completed", "publication_timeout" if late else None, now, row["run"]))
        subject = row["run"]
    c.execute("UPDATE review_issues SET due=NULL WHERE subject=?", ("output-" + subject,))
    return dict(event_id=prior["event_id"], thread_id=target, publication_key=row["publication"])


def cancel(c, finding, now):
    q = one(c, """SELECT * FROM review_questions WHERE finding=? AND revision=? AND receipt IS NULL""",
            finding["finding"], finding["revision"])
    if q:
        stream = one(c, "SELECT composite FROM review_scopes WHERE rule=?", finding["rule"])["composite"]
        if not recover(c, q, stream):
            c.execute("UPDATE review_questions SET cancelled=? WHERE publication=?", (now, q["publication"]))
            c.execute("UPDATE review_issues SET due=NULL WHERE subject=?", ("output-" + q["publication"],))


def settle_batches(c, rid, stream, now):
    """Close earlier batches as evidence for their run only, whatever became of their findings."""
    for row in c.execute("""SELECT o.* FROM review_outputs o JOIN review_runs r USING(run,rule)
            WHERE o.rule=? AND o.publication IS NOT NULL AND o.receipt IS NULL
            AND r.state NOT IN ('scheduled','running')""", (rid,)).fetchall():
        row = dict(row)
        try:
            if recover(c, row, stream):
                continue
        except VerbError:
            continue  # Conflicting evidence stays pending.
        # The batch sender is gone, so a key without a filing can no longer be sent.
        c.execute("UPDATE review_outputs SET receipt='unsent:'||publication,recorded=? WHERE run=?",
                  (now, row["run"]))
        c.execute("UPDATE review_issues SET due=NULL WHERE subject=?", ("output-" + row["run"],))


def confirm_outstanding(c, rid, data, actor, now, evidence):
    """The operator releases one historical choice. An earlier delivery never answers it."""
    if not isinstance(data, dict) or set(data) != {"finding", "revision"}:
        raise VerbError("invalid_request", "supply finding and revision")
    finding = required(data["finding"])
    old = one(c, """SELECT f.revision FROM review_outputs o JOIN review_findings f USING(run,rule)
        WHERE f.rule=? AND f.finding=? AND f.state='open' AND f.revision=1
        AND (o.publication IS NOT NULL OR o.receipt LIKE 'manual:%')""", rid, finding)
    if not old or type(data["revision"]) is not int or old["revision"] != data["revision"]:
        raise VerbError("invalid_transition", "expected an unresolved historical choice")
    proof = json.dumps(dict(outstanding=True, revision=1, actor=actor, at=now, evidence=evidence))
    if not c.execute("""UPDATE review_issues SET disposition=? WHERE subject=? AND disposition IS NULL""",
                     (proof, finding)).rowcount:
        raise VerbError("invalid_transition", "choice already reconciled")


def settle_before_reminder(c, key):
    row = one(c, """SELECT q.*,s.composite FROM review_questions q
        JOIN review_findings f USING(finding) JOIN review_scopes s USING(rule)
        WHERE q.publication=?""", key)
    return row and recover(c, row, row["composite"])


def decision_key(finding, revision):
    return f"loop-review:{finding}:{revision}"


async def publish(surface, msg, actor, request, digest):
    """Save the desk's exact question before handing it to the ordinary assistant writer."""
    data = msg.get("data")
    auth = msg["_auth_context"]
    composite = getattr(surface, "review_composite", None)
    if (not getattr(composite, "thread_ledger", None) or not auth.get("token_verified")
            or auth.get("stream_id") != actor or not auth.get("session_generation")
            or auth.get("scoped_principal") or auth.get("dot_principal")):
        raise VerbError("not_authorized", "primary desk required")
    identity = {"finding", "revision"}
    if (not isinstance(data, dict) or set(data) not in (identity, identity | {"question", "evidence", "due"})
            or type(data["revision"]) is not int):
        raise VerbError("invalid_request", "supply one finding, revision, question, evidence and due date")
    rid, stream = msg["recurring_id"], composite.config.stream_id
    finding, revision = required(data["finding"]), data["revision"]
    message = None
    if "question" in data:
        message = required(data["question"]) + "\n\n" + required(data["evidence"])
    key = decision_key(finding, revision)

    def transaction(c):
        c.execute("BEGIN IMMEDIATE")
        try:
            row = authorized(c, rid, finding, stream, actor, auth["session_generation"])
            now = stamp(datetime.now(timezone.utc))
            q = one(c, "SELECT * FROM review_questions WHERE publication=?", key)
            if not q:
                if not message:
                    raise VerbError("not_found", "no saved question")
                if not row["questions_enabled"]:
                    raise VerbError("not_authorized", "desk questions disabled")
                # A reopened choice is new. Only the first revision can have been in an earlier batch.
                if row["revision"] == 1 and (row["batch"] or row["intake"] != row["report"]):
                    previous = one(c, "SELECT disposition FROM review_issues WHERE subject=?", finding)
                    if not json.loads(previous["disposition"] or "{}").get("outstanding"):
                        raise VerbError("invalid_transition", "reconcile historical decision before sending")
                c.execute("""INSERT INTO review_questions(finding,revision,publication,actor,created,due,message)
                    VALUES(?,?,?,?,?,?,?)""", (finding, revision, key, actor, now, future(data, now), message))
                q = one(c, "SELECT * FROM review_questions WHERE publication=?", key)
                issue(c, rid, "output-" + key, "publication_pending", q["due"])
            elif message and (q["message"] != message or q["due"] != future(data, None)):
                raise VerbError("request_id_conflict", "the decision is immutable")
            if not replay(c, actor, request, digest):
                remember(c, actor, request, digest, {"publication": key})
            receipt = recover(c, q, stream)
            if not receipt:
                if q["cancelled"] or row["state"] != "open" or row["revision"] != revision:
                    raise VerbError("generation_conflict", "this question is no longer open")
                target = thread_home._owner(c, stream)
                if not q["target"] and target:
                    c.execute("UPDATE review_questions SET target=? WHERE publication=?", (target, key))
                    q["target"] = target
                if not (target and target == q["target"] and switched(c) and row["questions_enabled"]):
                    q["target"] = None  # Commit only the intent. Never fall back to another destination.
            c.commit()
            return q, row["report"], receipt
        except Exception:
            c.rollback()
            raise

    def alert(c):
        # Advance only this still-pending reminder. Do not re-arm a delivered notice.
        with c:
            c.execute("""UPDATE review_issues SET due=MIN(due,?) WHERE rule=? AND subject=?
                AND due IS NOT NULL""", (stamp(datetime.now(timezone.utc)), rid, "output-" + key))

    q, report, receipt = await surface._recurring_write(transaction)
    if not receipt:
        try:
            if not q["target"]:
                raise VerbError("invalid_transition", "question pending, verify protected destination")
            await composite.publish(dict(type="assistant.publish", request_id=key,
                composite_stream_id=stream, publish_kind="prose", message=q["message"],
                note_type="result", ref="report:" + report, tags=["thread:" + q["target"]],
                _auth_context=auth), actor_stream_id=actor)
            _, _, receipt = await surface._recurring_write(transaction)
            if not receipt:
                raise ValueError("missing publication")
        except (KeyError, ValueError, VerbError) as exc:
            await surface._recurring_write(alert)
            raise VerbError("invalid_transition", "question pending, verify authority and receipt") from exc
    await surface._broadcast_recurring("recurring_updated", rid)
    return {"type": "schedule.recurring.review.ok", "recurring_id": rid, **receipt}
