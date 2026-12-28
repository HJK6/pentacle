"""Private review observations, decisions and output receipts on the scheduler writer."""
from datetime import timedelta
import json
import re
import uuid

import recurrence
from sessions import VerbError
from review_runs import acceptance, encode, instant, issue, one, required, stamp


def initialize(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS review_scopes(
        rule TEXT PRIMARY KEY, audience TEXT NOT NULL, composite TEXT, granted INTEGER DEFAULT 0,
        automated INTEGER DEFAULT 0, evidence TEXT, thread TEXT UNIQUE, opening TEXT UNIQUE);
    CREATE TABLE IF NOT EXISTS review_findings(
        finding TEXT PRIMARY KEY, rule TEXT NOT NULL, run TEXT NOT NULL, state TEXT NOT NULL,
        revision INTEGER NOT NULL, summary TEXT NOT NULL, owner TEXT NOT NULL, due TEXT,
        objective TEXT, work TEXT, link TEXT);
    CREATE INDEX IF NOT EXISTS review_pending ON review_findings(rule,due);
    CREATE TABLE IF NOT EXISTS review_observations(
        run TEXT, item TEXT, finding TEXT NOT NULL, report TEXT NOT NULL, evidence TEXT NOT NULL,
        summary TEXT NOT NULL, observed TEXT NOT NULL, PRIMARY KEY(run,item));
    CREATE INDEX IF NOT EXISTS review_sources ON review_observations(finding);
    CREATE TABLE IF NOT EXISTS review_decisions(
        finding TEXT, revision INTEGER, actor TEXT NOT NULL, at TEXT NOT NULL,
        action TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(finding,revision));
    CREATE TABLE IF NOT EXISTS review_outputs(
        run TEXT PRIMARY KEY, rule TEXT NOT NULL, publication TEXT UNIQUE, message TEXT,
        target TEXT, receipt TEXT, recorded TEXT);
    CREATE TABLE IF NOT EXISTS review_questions(
        finding TEXT NOT NULL, revision INTEGER NOT NULL, publication TEXT UNIQUE NOT NULL,
        actor TEXT NOT NULL, created TEXT NOT NULL, due TEXT NOT NULL, message TEXT NOT NULL,
        target TEXT, receipt TEXT, recorded TEXT, cancelled TEXT,
        PRIMARY KEY(finding,revision));
    """)
    # A grant to send whole reports never authorizes a decision, in either direction.
    if "questions_enabled" not in {r[1] for r in c.execute("PRAGMA table_info(review_scopes)")}:
        c.execute("ALTER TABLE review_scopes ADD COLUMN questions_enabled INTEGER DEFAULT 0")
    c.execute("UPDATE review_scopes SET granted=0,automated=0 WHERE granted OR automated")


def enroll(c, rid, data, operator):
    audience = data.get("audience", "private")
    composite = data.get("composite")
    if audience == "operator":
        if not operator:
            raise VerbError("not_authorized", "operator scope requires operator enrollment")
        composite = required(composite)
    elif audience != "private" or composite is not None:
        raise VerbError("invalid_request", "unknown review audience")
    existing = one(c, "SELECT * FROM review_scopes WHERE rule=?", rid)
    if existing:
        if (existing["audience"], existing["composite"]) != (audience, composite):
            raise VerbError("invalid_transition", "a review cannot change audiences")
        c.execute("UPDATE review_scopes SET questions_enabled=0 WHERE rule=?", (rid,))
        return
    c.execute("INSERT INTO review_scopes(rule,audience,composite) VALUES(?,?,?)",
              (rid, audience, composite))


def check_due(c, rid, now):
    rule = one(c, "SELECT recurrence_json FROM v2_recurring_schedules WHERE recurring_id=?", rid)
    if not rule:
        raise VerbError("invalid_transition", "a retired schedule cannot set a new review deadline")
    return stamp(recurrence.next_occurrence(json.loads(rule["recurrence_json"]), instant(now)))


def observe(c, run, report, now):
    """Validate every reference before inserting anything. False rejects the whole report."""
    rid, identity = run["rule"], run["run"]
    scope = one(c, "SELECT * FROM review_scopes WHERE rule=?", rid)
    items = json.loads(report["details"])["review"]["items"]
    if not scope or any("prior" in item and (not isinstance(item["prior"], str) or not one(
            c, "SELECT 1 FROM review_findings WHERE rule=? AND finding=?", rid, item["prior"])) for item in items):
        return False
    accepted = acceptance(report)
    due = stamp(recurrence.next_occurrence(json.loads(run["recurrence"]), instant(accepted)))
    fresh = False
    for item in items:
        key = item["key"].strip()
        finding = item.get("prior") or str(uuid.uuid5(uuid.UUID(identity), key))
        c.execute("INSERT INTO review_observations VALUES(?,?,?,?,?,?,?)",
                  (identity, key, finding, report["report_id"], item["evidence"].strip(), item["summary"], accepted))
        if "prior" in item:
            continue
        c.execute("""INSERT INTO review_findings(finding,rule,run,state,revision,summary,owner,due)
            VALUES(?,?,?,'open',1,?,'desk',?)""", (finding, rid, identity, item["summary"], due))
        issue(c, rid, finding, "decision_due", due)
        fresh = True
    # A report has one private intake receipt. Later desk choices have independent deadlines.
    c.execute("INSERT INTO review_outputs(run,rule,receipt,recorded) VALUES(?,?,?,?)",
              (identity, rid, report["report_id"], accepted))
    if fresh:
        issue(c, rid, "batch-" + identity, "private_findings", now)
    return True


def pending(c, run, now):
    out = one(c, "SELECT * FROM review_outputs WHERE run=?", run["run"])
    if not out:
        return False
    if not out["receipt"] and out["publication"]:
        from review_publication import recover
        scope = one(c, "SELECT composite FROM review_scopes WHERE rule=?", run["rule"])
        try:
            if recover(c, out, scope["composite"]):
                return True
        except VerbError:
            # Incomplete or conflicting evidence cannot certify a receipt.
            pass
    if not out["receipt"] and now >= stamp(instant(run["started"]) + timedelta(seconds=run["finish_s"])):
        c.execute("UPDATE review_runs SET state='failed',reason='publication_timeout',finished=? WHERE run=?",
                  (now, run["run"]))
    return True


def read(c, rid, data, now):
    if "finding" in data:
        identity = required(data["finding"])
        finding = one(c, "SELECT * FROM review_findings WHERE rule=? AND finding=?", rid, identity)
        if not finding:
            raise VerbError("not_found", "unknown finding")
        return dict(finding=finding, check=one(c, "SELECT * FROM review_issues WHERE subject=?", identity),
            observations=[dict(row) for row in c.execute(
            "SELECT * FROM review_observations WHERE finding=? ORDER BY rowid DESC LIMIT 100", (identity,))],
            questions=[dict(row) for row in c.execute(
            "SELECT * FROM review_questions WHERE finding=? ORDER BY revision DESC LIMIT 100", (identity,))],
            decisions=[dict(row) for row in c.execute(
            "SELECT * FROM review_decisions WHERE finding=? ORDER BY revision DESC LIMIT 100", (identity,))])
    after = data.get("after", "")
    if not isinstance(after, str):
        raise VerbError("invalid_request", "invalid finding cursor")
    rows = [dict(row) for row in c.execute("""SELECT * FROM review_findings
        WHERE rule=? AND finding>? AND due IS NOT NULL AND (?=0 OR due<=?)
        ORDER BY finding LIMIT 51""", (rid, after, bool(data.get("overdue")), now))]
    outputs = [dict(r) for r in c.execute("""SELECT run,publication,target,message FROM review_outputs
        WHERE rule=? AND receipt IS NULL ORDER BY rowid LIMIT 50""", (rid,))]
    outputs.extend(dict(r) for r in c.execute("""SELECT q.*,f.run FROM review_questions q
        JOIN review_findings f USING(finding) WHERE f.rule=? AND q.receipt IS NULL
        AND q.cancelled IS NULL ORDER BY q.due LIMIT 50""", (rid,)))
    return {"findings": rows[:50], "after": rows[49]["finding"] if len(rows)>50 else None,
            "pending": outputs, "scope": one(c, "SELECT * FROM review_scopes WHERE rule=?", rid)}


def future(data, now):
    try:
        due = stamp(instant(required(data.get("due"))))
        if now is None or due > now:
            return due
    except (ValueError, OverflowError):
        pass
    raise VerbError("invalid_request", "a future verification time with offset is required")


def reused_proof(c, row, evidence, now):
    """Use the same normalization for new and pre-existing references."""
    def matches(value):
        return isinstance(value, str) and value.strip() == evidence

    if matches(row["link"]) or matches(row["work"]):
        return True
    for at, detail in c.execute("SELECT at,detail FROM review_decisions WHERE finding=?", (row["finding"],)):
        prior = json.loads(detail)
        if at >= now or any(matches(prior.get(k)) for k in ("evidence", "proof", "approval", "work")):
            return True
    return any(matches(value) for value, in c.execute(
        "SELECT evidence FROM review_observations WHERE finding=?", (row["finding"],)))


def decide(c, rid, action, data, actor, now, *, operator):
    key = required(data.get("finding"))
    row = one(c, "SELECT * FROM review_findings WHERE rule=? AND finding=?", rid, key)
    if not row:
        raise VerbError("not_found", "unknown finding")
    if type(data.get("revision")) is not int or data["revision"] != row["revision"]:
        raise VerbError("generation_conflict", "read the current finding")
    scope = one(c, "SELECT * FROM review_scopes WHERE rule=?", rid)
    evidence = required(data.get("evidence"), 2048)
    state = row["state"]
    prior = one(c, "SELECT disposition FROM review_issues WHERE subject=?", key)
    proof = json.loads(prior["disposition"] or "{}") if prior else {}
    if "outstanding" in proof and proof.get("revision") == row["revision"]:
        data = dict(data, reconciliation=proof)
    if action == "accept" and state == "open":
        if scope["audience"] == "operator":
            if not operator:
                raise VerbError("not_authorized", "operator decision required")
            question = one(c, "SELECT publication FROM review_questions WHERE finding=? AND revision=?",
                           key, row["revision"])
            from review_publication import decision_key
            if (not question or
                    required(data.get("approval")) != decision_key(key, row["revision"])):
                raise VerbError("invalid_transition", "approval must match this choice")
        row.update(state="accepted", owner=required(data.get("owner")),
                   objective=required(data.get("objective")), due=future(data, now))
    elif action == "dismiss" and state in ("open", "accepted"):
        required(data.get("reason"))
        row.update(state="dismissed", due=None)
    elif action == "reopen" and state in ("resolved", "dismissed"):
        previous = one(c, "SELECT at FROM review_decisions WHERE finding=? AND revision=?", key, row["revision"])
        if state == "resolved" and not one(c, """SELECT 1 FROM review_observations
                WHERE finding=? AND observed>?""", key, previous["at"]):
            raise VerbError("invalid_transition", "supply a new observation for the regression")
        if state == "dismissed":
            if scope["audience"] == "operator" and not operator:
                raise VerbError("not_authorized", "operator decision required")
            approval = required(data.get("approval"))
            if scope["audience"] == "operator" and approval != f"reopen:{key}:{row['revision']}":
                raise VerbError("invalid_transition", "reconsideration must match the dismissed choice")
            for detail, in c.execute("SELECT detail FROM review_decisions WHERE finding=?", (key,)):
                prior = json.loads(detail).get("approval")
                if isinstance(prior, str) and prior.strip() == approval:
                    raise VerbError("invalid_transition", "supply a new approval for reconsideration")
        row.update(state="open", owner="desk", due=check_due(c, rid, now))
    elif action == "link" and state == "accepted":
        slug = required(data.get("work"))
        if not re.fullmatch(r"spec_[a-z0-9_]+__[a-z0-9_]+", slug) or row["work"] and row["work"] != slug:
            raise VerbError("invalid_transition", "retain one stable work identity")
        row["work"] = slug
        if "proof" in data:
            row["link"] = required(data["proof"])
    elif action == "verify" and state == "accepted" and type(data.get("passed")) is bool:
        if data["passed"]:
            if row["work"] and not row["link"]:
                raise VerbError("invalid_transition", "reconcile the work link first")
            if reused_proof(c, row, evidence, now):
                raise VerbError("invalid_transition", "later independent result evidence required")
            row.update(state="resolved", due=None)
        else:
            required(data.get("next_action"))
            row["due"] = future(data, now)
    else:
        raise VerbError("invalid_transition", "invalid finding transition")
    if state == "open":
        from review_publication import cancel
        cancel(c, row, now)
    row["revision"] += 1
    c.execute("""UPDATE review_findings SET state=:state,revision=:revision,owner=:owner,due=:due,
        objective=:objective,work=:work,link=:link WHERE finding=:finding""", row)
    data = {k: v.strip() if k in ("evidence", "proof", "approval", "work") and isinstance(v, str)
            else v for k, v in data.items()}
    c.execute("INSERT INTO review_decisions VALUES(?,?,?,?,?,?)",
              (key, row["revision"], actor, now, action, encode(data)))
    reason = "verification_due" if row["state"] == "accepted" else "decision_due"
    due = row["due"]
    if due and row["work"] and not row["link"]:
        reason, due = "work_link_pending", now
    c.execute("""UPDATE review_issues SET reason=?,due=?,revision=revision+1,notified=NULL,
        disposition=? WHERE subject=?""",
        (reason, due, encode(dict(actor=actor, at=now, action=action, evidence=evidence)), key))
    if not one(c, "SELECT 1 FROM review_findings WHERE run=? AND state='open'", row["run"]):
        c.execute("UPDATE review_issues SET due=NULL WHERE subject=?", ("batch-" + row["run"],))
    return row
