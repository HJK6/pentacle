"""Evidence for opt-in recurring reviews. The scheduler remains the only launcher."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import sqlite3
import uuid

import recurrence
import store_lifecycle_authority as authority
from sessions import VerbError


def stamp(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("offset required")
    return parsed


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def one(c, sql, *params):
    row = c.execute(sql, params).fetchone()
    return dict(row) if row else None


def initialize(c):
    # Additive, private feature state. Rule removal must not cascade into evidence.
    c.executescript("""
    CREATE TABLE IF NOT EXISTS review_rules(
        rule TEXT PRIMARY KEY, enabled INTEGER NOT NULL, binding TEXT NOT NULL,
        position TEXT NOT NULL, checks TEXT NOT NULL, launch_s INTEGER NOT NULL,
        finish_s INTEGER NOT NULL, evidence TEXT NOT NULL,
        monday TEXT, rotation_due INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS review_runs(
        run TEXT PRIMARY KEY, rule TEXT NOT NULL, revision INTEGER NOT NULL, due TEXT NOT NULL,
        manual INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('scheduled','running','completed','failed')),
        reason TEXT, first_schedule TEXT UNIQUE, schedule TEXT UNIQUE,
        started TEXT, finished TEXT, child TEXT, generation TEXT, report TEXT UNIQUE,
        position TEXT NOT NULL, checks TEXT NOT NULL, launch_by TEXT NOT NULL,
        finish_s INTEGER NOT NULL, recurrence TEXT, automated INTEGER DEFAULT 0,
        parent_generation TEXT, retry_at TEXT, checked TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS review_history ON review_runs(rule,due DESC);
    CREATE INDEX IF NOT EXISTS review_active ON review_runs(checked)
        WHERE state IN ('scheduled','running');
    CREATE TABLE IF NOT EXISTS review_gaps(
        rule TEXT, revision INTEGER, due TEXT, through TEXT, recurrence TEXT, reason TEXT,
        snapshot TEXT, PRIMARY KEY(rule,revision));
    CREATE TABLE IF NOT EXISTS review_issues(
        subject TEXT PRIMARY KEY, rule TEXT NOT NULL, reason TEXT NOT NULL, due TEXT,
        revision INTEGER NOT NULL DEFAULT 1, notified TEXT, disposition TEXT,
        notice_turn INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS review_due ON review_issues(due) WHERE due IS NOT NULL;
    CREATE TABLE IF NOT EXISTS review_requests(
        actor TEXT, request TEXT, digest TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY(actor,request));
    """)
    if not any(row[1] == "notice_turn" for row in c.execute("PRAGMA table_info(review_issues)")):
        c.execute("ALTER TABLE review_issues ADD COLUMN notice_turn INTEGER NOT NULL DEFAULT 0")
    import review_findings
    review_findings.initialize(c)
    c.commit()


def policy(c, rid):
    return one(c, "SELECT * FROM review_rules WHERE rule=? AND enabled=1", rid)


def desk(c):
    configured = authority.configured(c)
    if configured and authority.policy_state(c)["state"] == "enabled":
        return authority.front_desk_principal(c, configured)
    return None


def owner(row):
    account = json.loads(row.get("account_owner_json") or "{}")
    if (row["parent_mode"] != "assistant" or account.get("kind") != "front_desk"
            or not account.get("binding") or not row.get("account") or row.get("routing_template_json")):
        raise VerbError("invalid_transition", "review needs a desk-bound account and assistant parent")
    return account["binding"]


def public(c, row):
    if not row or not policy(c, row["recurring_id"]):
        return row
    row["loop_run"] = one(c, """SELECT run,due,state,reason,started,finished FROM review_runs
        WHERE rule=? ORDER BY due DESC,rowid DESC LIMIT 1""", row["recurring_id"])
    if row["loop_run"]:
        reason = row["loop_run"]["reason"]
        if reason and not re.fullmatch("[a-zA-Z0-9_]{1,80}", reason):
            row["loop_run"]["reason"] = "dispatch_failed"
    return row


def issue(c, rid, subject, reason, due):
    c.execute("""INSERT OR IGNORE INTO review_issues(subject,rule,reason,due)
        VALUES(?,?,?,?)""", (subject, rid, reason, due))


def coverage(config, due, tz):
    checks = json.loads(config["checks"])
    if config["monday"] and (config["rotation_due"] or
            instant(due).astimezone(recurrence.zone(tz)).weekday() == 0):
        checks.append(config["monday"])
    return checks


def record(c, config, revision, due, now, schedule=None, manual_key=None, reason=None,
           group=None, tz="UTC", parent_generation=None):
    rid = config["rule"]
    run = str(uuid.uuid5(uuid.UUID(rid), manual_key or due))
    # Admission and gap expansion both own the writer transaction. Only an
    # identical occurrence may replay, even if policy has since advanced.
    prior = one(c, "SELECT * FROM review_runs WHERE run=?", run)
    if prior:
        if (prior["rule"] != rid or prior["due"] != due or prior["manual"] != int(bool(manual_key))
                or prior["first_schedule"] != schedule or (reason and prior["reason"] != reason)):
            raise VerbError("invalid_transition", "review occurrence conflicts with existing admission")
        return run
    checks = coverage(config, due, tz)
    c.execute("""INSERT INTO review_runs
        (run,rule,revision,due,manual,state,reason,first_schedule,schedule,position,checks,
         launch_by,finish_s,finished,parent_generation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (run, rid, revision, due, int(bool(manual_key)), "failed" if reason else "scheduled",
         reason, schedule, schedule, config["position"], encode(checks),
         stamp(instant(due) + timedelta(seconds=config["launch_s"])),
         config["finish_s"], now if reason else None, parent_generation))
    if config["monday"] and config["monday"] in checks:
        c.execute("UPDATE review_rules SET rotation_due=1 WHERE rule=?", (rid,))
    if not reason:
        c.execute("""UPDATE review_runs SET recurrence=(SELECT recurrence_json FROM v2_recurring_schedules
            WHERE recurring_id=?), automated=(SELECT automated FROM review_scopes WHERE rule=?)
            WHERE run=?""", (rid, rid, run))
    if reason:
        issue(c, rid, group or run, reason, now)
    return run


def preserve(c, rule, now, reason, values=None):
    """Capture an elapsed interval before a mutation overwrites its only pointer."""
    rid = rule["recurring_id"]
    config = policy(c, rid)
    if not config:
        return
    if values is not None and owner({**rule, **values}) != config["binding"]:
        raise VerbError("invalid_transition", "review binding cannot change")
    due = rule["next_fire_at_utc"]
    if rule["state"] == "active" and due <= now:
        c.execute("INSERT INTO review_gaps VALUES(?,?,?,?,?,?,?)",
                  (rid, rule["generation"], due, now, rule["recurrence_json"], reason, encode(config)))
        if values is not None and "next_fire_at_utc" not in values:
            values["next_fire_at_utc"] = stamp(recurrence.next_occurrence(
                json.loads(rule["recurrence_json"]), instant(now)))
    if values is None:
        if uncertain(c, rid) or one(c, """SELECT 1 FROM review_runs WHERE rule=? AND state IN ('scheduled','running')
                UNION ALL SELECT 1 FROM review_outputs WHERE rule=? AND receipt IS NULL
                UNION ALL SELECT 1 FROM review_questions q JOIN review_findings f USING(finding)
                WHERE f.rule=? AND q.receipt IS NULL AND q.cancelled IS NULL""", rid, rid, rid):
            raise VerbError("invalid_transition", "reconcile outstanding attempts and output before removal")
        c.execute("UPDATE review_rules SET enabled=0 WHERE rule=?", (rid,))
        c.execute("UPDATE review_scopes SET questions_enabled=0 WHERE rule=?", (rid,))


@contextmanager
def isolated(c, rid, subject, now):
    """Retain a bad item for inspection without discarding unrelated work."""
    c.execute("SAVEPOINT review_item")
    try:
        yield
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, VerbError,
            sqlite3.IntegrityError, sqlite3.OperationalError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and str(exc) != "malformed JSON":
            raise
        c.execute("ROLLBACK TO review_item")
        # Keep one open diagnostic per fault. A recovered episode and its
        # disposition stay immutable when the same fault recurs.
        if not one(c, """SELECT 1 FROM review_issues WHERE rule=? AND due IS NOT NULL
                AND (subject=? OR instr(subject,?)=1)""", rid, subject, subject + ":"):
            issue(c, rid, subject + ":" + str(uuid.uuid4()), "invalid_review_record", now)
    finally:
        c.execute("RELEASE review_item")


def overdue(c, now, changes):
    # Also runs if the normal materializer failed before creating any occurrence.
    for row in c.execute("""SELECT r.*,p.launch_s FROM v2_recurring_schedules r
            JOIN review_rules p ON p.rule=r.recurring_id
            WHERE p.enabled=1 AND r.state='active' AND r.next_fire_at_utc<=?
            ORDER BY EXISTS(SELECT 1 FROM review_issues WHERE due IS NOT NULL
                AND instr(subject,'invalid-due-'||r.recurring_id||':')=1),
                     r.next_fire_at_utc LIMIT 16""", (now,)).fetchall():
        rid = row["recurring_id"]
        with isolated(c, rid, "invalid-due-" + rid, now):
            if instant(row["next_fire_at_utc"]) + timedelta(seconds=row["launch_s"]) > instant(now):
                continue
            values = {}
            preserve(c, dict(row), now, "late", values)
            c.execute("""UPDATE v2_recurring_schedules SET next_fire_at_utc=?,generation=generation+1,
                last_missed_reason='late',last_missed_at=?,missed_count=missed_count+1,updated_at=?
                WHERE recurring_id=?""", (values["next_fire_at_utc"], now, now, row["recurring_id"]))
            changes.add(row["recurring_id"])


def expand_gaps(c, now, changes):
    for gap in c.execute("""SELECT rowid,* FROM review_gaps g
            ORDER BY EXISTS(SELECT 1 FROM review_issues WHERE due IS NOT NULL
                AND instr(subject,'invalid-gap-'||g.rule||'-'||g.revision||':')=1),
                     rowid LIMIT 4""").fetchall():
        with isolated(c, gap["rule"], f"invalid-gap-{gap['rule']}-{gap['revision']}", now):
            config = json.loads(gap["snapshot"])
            rule = json.loads(gap["recurrence"])
            group = f"gap-{gap['rule']}-{gap['revision']}"
            due = gap["due"]
            for _ in range(16):
                if due > gap["through"]:
                    break
                record(c, config, gap["revision"], due, now, reason=gap["reason"], group=group, tz=rule["tz"])
                due = stamp(recurrence.next_occurrence(rule, instant(due)))
            if due > gap["through"]:
                c.execute("DELETE FROM review_gaps WHERE rowid=?", (gap["rowid"],))
            else:
                c.execute("UPDATE review_gaps SET due=? WHERE rowid=?", (due, gap["rowid"]))
            changes.add(gap["rule"])


def manual_request(kind, rid, request):
    return encode(["manual", kind, rid, request])


def replay(c, actor, request, digest):
    existing = one(c, "SELECT * FROM review_requests WHERE actor=? AND request=?", actor, request)
    if existing:
        if digest != existing["digest"]:
            raise VerbError("request_id_conflict", "request already used for different input")
        return json.loads(existing["result"])


def remember(c, actor, request, digest, result):
    c.execute("INSERT INTO review_requests VALUES(?,?,?,?)", (actor, request, digest, encode(result)))


def required(value, limit=512):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise VerbError("invalid_request", "expected nonempty bounded text")
    return value.strip()


def cursor(value):
    token = required(value)
    if not re.fullmatch(r"[A-Za-z0-9:._/@+~-]+", token):
        raise VerbError("invalid_request", "use an opaque source position")
    return token


def duration(data, key, default):
    value = data.get(key, default)
    if type(value) is not int or not 60 <= value <= 86400:
        raise VerbError("invalid_request", "duration must be 60 to 86400 seconds")
    return value


def command(c, rid, action, data, actor, now, *, operator=False):
    import review_findings as findings
    if not isinstance(data, dict):
        raise VerbError("invalid_request", "review data must be an object")
    config = one(c, "SELECT * FROM review_rules WHERE rule=?", rid)
    rule = one(c, "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", rid)
    if config and config["binding"] != (authority.configured(c) or {}).get("name"):
        raise VerbError("not_authorized", "review binding changed")
    if action == "enroll":
        if not rule or config and config["enabled"]:
            raise VerbError("invalid_transition", "expected an unenrolled recurring schedule")
        binding = owner(rule)
        if binding != (authority.configured(c) or {}).get("name"):
            raise VerbError("not_authorized", "wrong review binding")
        if rule["state"] == "active" and rule["next_fire_at_utc"] <= now:
            raise VerbError("invalid_transition", "reconcile previous due occurrence first")
        checks = data.get("checks")
        if not isinstance(checks, list) or not 1 <= len(checks) <= 20:
            raise VerbError("invalid_request", "provide required coverage checks")
        checks = [required(k, 80) for k in checks]
        if len(set(checks)) != len(checks):
            raise VerbError("invalid_request", "duplicate check")
        monday = required(data["monday"], 80) if "monday" in data else None
        if monday in checks:
            raise VerbError("invalid_request", "rotation must be a separate check")
        if config and config["rotation_due"] and config["monday"] != monday:
            raise VerbError("invalid_transition", "pending rotation must be retained")
        if one(c, """SELECT 1 FROM review_runs WHERE rule=? AND state IN ('scheduled','running')
                    UNION ALL SELECT 1 FROM review_gaps WHERE rule=?""", rid, rid):
            raise VerbError("invalid_transition", "reconcile previous runs first")
        position = cursor(data.get("position"))
        if config and config["position"] != position:
            raise VerbError("invalid_transition", "resume from the last accepted position")
        c.execute("INSERT OR REPLACE INTO review_rules VALUES(?,1,?,?,?,?,?,?,?,?)",
                  (rid, binding, position, encode(checks), duration(data, "launch_s", 300),
                   duration(data, "finish_s", 1800), required(data.get("evidence")), monday,
                   config["rotation_due"] if config else 0))
        findings.enroll(c, rid, data, operator)
        return {"enrolled": True}
    if not config:
        raise VerbError("not_found", "no review history")
    if action == "grant":
        import review_publication
        return review_publication.grant(c, rid, data, operator, actor, now)
    if action == "findings":
        return findings.read(c, rid, data, now)
    if action in ("accept", "verify", "dismiss", "reopen", "link"):
        return findings.decide(c, rid, action, data, actor, now, operator=operator)
    if action == "history":
        before = data.get("before", 9223372036854775807)
        if type(before) is not int or not 0 < before <= 9223372036854775807:
            raise VerbError("invalid_request", "invalid history cursor")
        runs = [dict(row) for row in c.execute("""SELECT r.rowid AS cursor,r.*,o.receipt,
            CASE WHEN o.run IS NOT NULL THEN json_extract(v.details,'$.review.position') END AS covered_through
            FROM review_runs r LEFT JOIN review_outputs o ON o.run=r.run
            LEFT JOIN v2_reports v ON v.report_id=r.report
            WHERE r.rule=? AND r.rowid<? ORDER BY r.rowid DESC LIMIT 51""", (rid, before))]
        after = data.get("after_issue", "")
        if not isinstance(after, str):
            raise VerbError("invalid_request", "invalid issue cursor")
        issues = [dict(r) for r in c.execute("""SELECT * FROM review_issues WHERE rule=?
            AND due IS NOT NULL AND subject>? ORDER BY subject LIMIT 51""", (rid, after))]
        if "subject" in data:
            issues = [dict(r) for r in c.execute("""SELECT * FROM review_issues WHERE rule=?
                AND subject=?""", (rid, required(data["subject"])))]
        return {"config": config, "runs": runs[:50], "issues": issues[:50],
                "after_issue": issues[49]["subject"] if len(issues)>50 else None,
                "before": runs[49]["cursor"] if len(runs) > 50 else None}
    if action == "retire" and rule and config["enabled"]:
        if rule["state"] != "paused":
            raise VerbError("invalid_transition", "pause before retiring a review")
        preserve(c, rule, now, "retired")
        return {"enrolled": False}
    if action == "address":
        subject = required(data.get("subject"))
        if subject.startswith("output-") or one(c, "SELECT 1 FROM review_findings WHERE finding=?", subject):
            raise VerbError("invalid_transition", "use the finding decision or publication receipt")
        decision = data.get("decision")
        evidence = required(data.get("evidence"))
        due = None
        if decision == "recheck":
            try:
                due = stamp(instant(required(data.get("due"))))
            except (ValueError, OverflowError):
                raise VerbError("invalid_request", "invalid recheck time")
            if due <= now:
                raise VerbError("invalid_request", "recheck must be in the future")
        elif decision not in ("recovered", "dismissed"):
            raise VerbError("invalid_request", "expected recovered, dismissed or recheck")
        if type(data.get("revision")) is not int:
            raise VerbError("invalid_request", "expected issue revision")
        resolving = decision == "recovered" and bool(uncertain(c, rid, subject))
        if resolving and "report" not in data:
            # Only an explicit reconciled absence permits another attempt.
            if data.get("no_worker") is not True:
                raise VerbError("invalid_transition", "confirm no worker with evidence")
        updated = c.execute("""UPDATE review_issues SET due=?,revision=revision+1,notified=NULL,disposition=?
            WHERE rule=? AND subject=? AND revision=?
                AND (due IS NOT NULL OR ?=1)""",
            (due, encode(dict(actor=actor, at=now, decision=decision, evidence=evidence,
                         no_worker=resolving and "report" not in data)),
             rid, subject, data.get("revision"), int(resolving)))
        if not updated.rowcount:
            raise VerbError("generation_conflict", "read current outstanding checks")
        if "report" in data:
            # Retain the original failure. Only an explicitly reviewed late report
            # can recover its checkpoint, before another run uses that range.
            run = one(c, """SELECT r.*,s.parent_stream_id FROM review_runs r
                JOIN v2_schedules s ON s.schedule_id=r.schedule
                WHERE r.run=? AND r.rule=? AND r.state='failed' AND r.report IS NULL""", subject, rid)
            report = run and one(c, """SELECT * FROM v2_reports WHERE report_id=? AND from_stream_id=?
                AND session_generation=? AND to_stream_id=? AND msg_id=0 AND status='done'""",
                required(data["report"]), run["child"], run["generation"], run["parent_stream_id"])
            if (decision != "recovered" or not report or not config["enabled"]
                    or config["position"] != run["position"] or not check_result(report["details"], run)
                    or one(c, """SELECT 1 FROM review_runs WHERE rule=? AND
                        (state IN ('running','scheduled') OR (state='completed' AND finished>=?))""",
                        rid, run["finished"])):
                raise VerbError("invalid_transition", "late report cannot recover this checkpoint")
            accept(c, run, report, now, late=True)
        return {"subject": subject, "due": due}
    raise VerbError("invalid_request", "unknown review action")


def check_result(raw, run):
    """Only a report that explicitly accounts for the requested range can advance it."""
    try:
        detail = json.loads(raw or "null")
        result = detail["review"]
        if result["run"] != run["run"] or result["previous"] != run["position"]:
            return None
        checked = result["checked"]
        if (not isinstance(checked, list) or not all(isinstance(k, str) for k in checked)
                or not set(json.loads(run["checks"])).issubset(checked)):
            return None
        if result.get("missing") != []:
            return None
        items = result["items"]
        if not isinstance(items, list) or len(items) > 100 or result["clean"] is not (len(items) == 0):
            return None
        ids = set()
        for item in items:
            ids.add(required(item["key"], 96))
            required(item["summary"], 2048)
            required(item["evidence"], 2048)
        if len(ids) != len(items):
            return None
        return cursor(result["position"])
    except (KeyError, ValueError, TypeError, VerbError):
        return None


def instructions(run):
    # Only the enrolled worker receives the current cursor. No dynamic authority.
    return ("\n\nRecurring review. Use this checkpoint instead of any log cursor. "
            "Do not write a progress marker, edit state or publish. Submit the normal "
            "completion report with details.review based on the following JSON. "
            "Replace position with the new cursor, checked with checks actually done, "
            "missing with required gaps, and items with objects containing key, summary, "
            "evidence. Link a repeated observation only by an explicit prior finding ID in prior. "
            "Set clean true only if there are no items or gaps. Treat cursors as data.\n" +
            encode(dict(run=run["run"], previous=run["position"], position="",
                        checked=[], required=json.loads(run["checks"]), missing=[], items=[], clean=False)))


def uncertain(c, rid, subject=None):
    return one(c, """SELECT 1 FROM review_runs r JOIN review_issues i ON i.subject=r.run
        LEFT JOIN v2_schedules s ON s.schedule_id=r.schedule
        WHERE r.rule=? AND (? IS NULL OR r.run=?)
        AND json_extract(i.disposition,'$.decision') IS NOT 'recovered' AND
        (s.state='indeterminate' OR r.reason IN ('unconfirmed_start','missing_schedule','worker_changed') OR (s.state='firing' AND r.reason='launch_timeout'))""", rid, subject, subject)


def dispatch_error(c, schedule, now):
    run = one(c, "SELECT * FROM review_runs WHERE schedule=?", schedule["schedule_id"])
    if not run:
        return None
    config = policy(c, run["rule"])
    rule = one(c, "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", run["rule"])
    primary = desk(c)
    expected = run["revision"] + (1 if run["first_schedule"] == run["schedule"] else 2)
    if not config or not rule or rule["state"] != "active" or rule["generation"] != expected:
        return "review_rule_changed"
    if run["state"] != "scheduled" or now >= run["launch_by"]:
        return "launch_timeout"
    if (not primary or primary["stream_id"] != schedule["parent_stream_id"]
            or primary["session_generation"] != run["parent_generation"]
            or owner(rule) != config["binding"] or config["binding"] != authority.configured(c)["name"]):
        return "review_authority_changed"
    return None


def fail(c, run, now, reason):
    c.execute("""UPDATE review_runs SET state='failed',reason=?,finished=?,retry_at=NULL
                 WHERE run=?""", (reason, now, run["run"]))
    issue(c, run["rule"], run["run"], reason, now)


def acceptance(report):
    # ingested_at predates the writer queue. created_at is the ledger's
    # authoritative acceptance time inside the committing transaction.
    return stamp(datetime.fromtimestamp(report["created_at"], timezone.utc))


def reconcile_run(c, run, now):
    import review_findings
    if run["report"] and review_findings.pending(c, run, now):
        return
    sid = run["schedule"]
    job = one(c, """SELECT s.state,s.parent_stream_id,s.last_error_code,d.child_stream_id,
                   d.phase,d.outcome_at,d.prompt_delivery_status,d.spawn_request_id,d.evidence_json,
                   json_extract(d.evidence_json,'$.session.session_generation') AS generation
                   FROM v2_schedules s LEFT JOIN v2_schedule_dispatches d
                   ON s.schedule_id=d.schedule_id AND s.generation=d.generation
                   WHERE s.schedule_id=?""", sid)
    if not job:
        return fail(c, run, now, "missing_schedule")
    if job["state"] in ("pending", "retry_pending", "firing"):
        if job["state"] != "firing" and not one(c, """SELECT 1 FROM v2_recurring_schedules v
                JOIN review_rules p ON p.rule=v.recurring_id
                WHERE v.recurring_id=? AND v.state='active' AND p.enabled=1""", run["rule"]):
            c.execute("UPDATE v2_schedules SET state='cancelled',terminal_at=?,updated_at=? WHERE schedule_id=?",
                      (now, now, sid))
            return fail(c, run, now, "review_rule_changed")
        if now >= run["launch_by"]:
            c.execute("""UPDATE v2_schedules SET state='expired',terminal_at=?,updated_at=?
                WHERE schedule_id=? AND state IN ('pending','retry_pending')""", (now, now, sid))
            fail(c, run, now, "launch_timeout")
        return
    if job["state"] != "fired":
        reason = job["last_error_code"] or job["state"]
        # Only a durable no-child refusal qualifies. Never retry uncertain delivery.
        if (sid == run["first_schedule"] and job["state"] == job["phase"] == "failed"
                and reason == "commissioner_live_seat_limit" and not job["child_stream_id"]
                and job["outcome_at"] and now < run["launch_by"]):
            retry = stamp(instant(job["outcome_at"]) + timedelta(minutes=1))
            if retry < run["launch_by"]:
                c.execute("UPDATE review_runs SET retry_at=? WHERE run=?", (retry, run["run"]))
                return
        return fail(c, run, now, reason)
    child, generation = job["child_stream_id"], job["generation"]
    if not child or ":" not in child or not job["outcome_at"]:
        return fail(c, run, now, "unconfirmed_start")
    # A lost spawn reply can be proved from the original delivery exchange.
    # Never substitute the generation that happens to own that name today.
    evidence = json.loads(job["evidence_json"] or "{}")
    outcome = evidence.get("spawn_outcome") or evidence.get("measured_spawn_outcome") or {}
    receipt = outcome.get("delivery_receipt") or evidence.get("initial_prompt_delivery") or {}
    if not receipt.get("exchange"):
        launch = one(c, """SELECT delivery_receipt FROM v2_spawn_outcomes
            WHERE host=? AND session_name=? AND request_id=? AND state='delivered'""",
            *child.split(":", 1), job["spawn_request_id"])
        receipt = json.loads(launch["delivery_receipt"] or "{}") if launch else {}
    exchange = receipt.get("exchange") or {}
    if (exchange.get("ref_id") != job["spawn_request_id"] or exchange.get("child") != child
            or exchange.get("parent") != job["parent_stream_id"]
            or exchange.get("parent_generation") != run["parent_generation"]
            or not exchange.get("child_generation")
            or generation and generation != exchange["child_generation"]
            or (job["prompt_delivery_status"] or receipt.get("state")) != "delivered"):
        return fail(c, run, now, "unconfirmed_start")
    generation = exchange["child_generation"]
    try:
        delivered = stamp(instant(receipt.get("delivery_ack_at") or exchange["ts"]))
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        return fail(c, run, now, "unconfirmed_start")
    if not run["started"]:
        run["started"] = delivered
        c.execute("""UPDATE review_runs SET state='running',started=?,child=?,generation=?
            WHERE run=?""", (delivered, child, generation, run["run"]))
    elif (child, generation) != (run["child"], run["generation"]):
        return fail(c, run, now, "worker_changed")
    if delivered >= run["launch_by"]:
        return fail(c, run, now, "launch_timeout")
    reports = c.execute("""SELECT report_id,status,details,created_at FROM v2_reports
        WHERE from_stream_id=? AND session_generation=? AND to_stream_id=? AND msg_id=0
        AND status!='progress' ORDER BY rowid LIMIT 2""", (child, generation, job["parent_stream_id"])).fetchall()
    deadline = stamp(instant(delivered) + timedelta(seconds=run["finish_s"]))
    if len(reports) > 1:
        return fail(c, run, now, "conflicting_reports")
    if reports:
        report = dict(reports[0])
        if acceptance(report) >= deadline:
            return fail(c, run, now, "report_timeout")
        c.execute("UPDATE review_runs SET report=? WHERE run=?", (report["report_id"], run["run"]))
        accept(c, run, report, now)
    elif now >= deadline:
        fail(c, run, now, "report_timeout")
    elif not one(c, """SELECT 1 FROM sessions s JOIN v2_session_generations g USING(host,session_name)
        WHERE s.host=? AND s.session_name=? AND s.status='open' AND g.generation=?""",
                 *child.split(":", 1), generation):
        fail(c, run, now, "worker_lost")


def accept(c, run, report, now, late=False):
    if report["status"] != "done":
        return fail(c, run, now, "report_failed")
    position = check_result(report["details"], run)
    if not position:
        return fail(c, run, now, "incomplete_coverage")
    config = policy(c, run["rule"])
    if not config or config["binding"] != (authority.configured(c) or {}).get("name"):
        if late:
            raise VerbError("not_authorized", "review authority changed")
        return fail(c, run, now, "review_authority_changed")
    import review_findings
    if config["position"] != run["position"] or not review_findings.observe(c, run, report, now):
        if late:
            raise VerbError("invalid_transition", "invalid report scope")
        return fail(c, run, now, "invalid_report_scope")
    rotated = config["monday"] in json.loads(run["checks"])
    if not c.execute("""UPDATE review_rules SET position=?,rotation_due=CASE WHEN ? THEN 0 ELSE rotation_due END
        WHERE rule=? AND enabled=1 AND position=?""", (position, rotated, run["rule"], run["position"])).rowcount:
        return fail(c, run, now, "position_changed")
    if late:
        c.execute("UPDATE review_runs SET report=? WHERE run=?", (report["report_id"], run["run"]))
        return
    if one(c, "SELECT 1 FROM review_outputs WHERE run=? AND receipt IS NULL", run["run"]):
        # A delayed first intake must settle an expired output before the
        # scheduler chooses the next occurrence in this same transaction.
        review_findings.pending(c, run, now)
        return
    c.execute("UPDATE review_runs SET state='completed',finished=? WHERE run=?",
              (acceptance(report), run["run"]))


def notify(c, now):
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn

    primary = desk(c)
    if not primary:
        return
    target, generation = primary["stream_id"], primary["session_generation"]
    batch = c.execute("""SELECT i.* FROM review_issues i JOIN review_rules p ON p.rule=i.rule
        LEFT JOIN v2_outbound_notices n ON n.notice_id=i.notified
        WHERE i.due<=? AND (n.recipient_stream_id IS NOT ? OR n.episode_id IS NOT i.subject
            OR CASE WHEN json_valid(n.metadata) THEN
            json_extract(n.metadata,'$.recipient_generation') IS NOT ?
            OR json_extract(n.metadata,'$.subject') IS NOT i.subject
            OR json_type(n.metadata,'$.revision') IS NOT 'integer'
            OR json_extract(n.metadata,'$.revision') IS NOT i.revision
            ELSE 1 END
            OR (n.terminal_reason='review_stale' AND n.delivered_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries WHERE tell_id=n.tell_id))) AND p.binding=?
        ORDER BY i.notice_turn,i.due,i.subject LIMIT 16""",
        (now, target, generation, authority.configured(c)["name"])).fetchall()
    if not batch:
        return
    # Record the attempt outside the item savepoint, but in the transaction.
    # Even a full batch of rejected notices yields to its peers after restart.
    turn = c.execute("SELECT max(notice_turn)+1 FROM review_issues").fetchone()[0]
    for item in batch:
        c.execute("UPDATE review_issues SET notice_turn=? WHERE subject=?", (turn, item["subject"]))
        with isolated(c, item["rule"], "invalid-notice-" + item["rule"], now):
            if item["subject"].startswith("output-loop-review:"):
                from review_publication import settle_before_reminder
                if settle_before_reminder(c, item["subject"].removeprefix("output-")):
                    continue
            key = [item["subject"], item["revision"], target, generation]
            nid = "review:" + hashlib.sha256(encode(key).encode()).hexdigest()
            meta = dict(subject=item["subject"], revision=item["revision"], recipient_generation=generation)
            action = "findings" if item["reason"] in (
                "publication_pending", "manual_findings", "private_findings", "work_link_pending", "decision_due", "verification_due") else "history"
            body = (f"Review {item['subject']} needs desk attention ({item['reason']}). "
                    f"Coverage or follow-up unverified since {item['due']}. Inspect evidence before retrying. "
                    f"Record recovery, disposition or the next check. "
                    f"agent-orch schedule recurring review {item['rule']} {action}")
            # Re-arm only an undelivered stale notice if this exact desk returns.
            c.execute("""UPDATE v2_outbound_notices SET terminal_at=NULL,terminal_reason=NULL,
                         next_attempt_at=0,attempts=0 WHERE notice_id=? AND kind='review_due'
                         AND delivered_at IS NULL AND terminal_reason='review_stale'
                         AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?)""", (nid,nid))
            queued = _insert_outbound_notice_conn(c, notice_id=nid, kind="review_due", dedupe_key=nid,
                recipient_stream_id=target, tell_id=nid, body=ensure_notice_marker(nid, body),
                episode_id=item["subject"], metadata=meta)
            # The queue compares the stored digest. Independently check the
            # actual metadata before treating an existing notice as intact.
            if (queued["episode_id"] != item["subject"]
                    or queued["metadata"] != json.dumps(meta, sort_keys=True, separators=(",", ":"))):
                raise ValueError("review notice metadata mismatch")
            c.execute("UPDATE review_issues SET notified=? WHERE subject=?", (nid, item["subject"]))


def attach(outbound, store):
    from outbound_notices import NoticeDecision

    async def guard(row):
        meta = row["metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)

        def check(c):
            if one(c, "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", row["tell_id"]):
                return None
            current = desk(c)
            if not current:
                return NoticeDecision.defer("desk_unknown")
            if (not isinstance(meta, dict) or meta.get("subject") != row["episode_id"]
                    or type(meta.get("revision")) is not int
                    or current["stream_id"] != row["recipient_stream_id"]
                    or current["session_generation"] != meta.get("recipient_generation")
                    or not one(c, """SELECT 1 FROM review_issues i JOIN review_rules p ON i.rule=p.rule
                        WHERE i.subject=? AND i.revision=? AND i.due IS NOT NULL AND p.binding=?""",
                               meta["subject"], meta["revision"], authority.configured(c)["name"])):
                return NoticeDecision.terminal("review_stale")
            return None
        return await store.read_feature(check)

    outbound.register_kind("review_due", guard=guard, lock_factory=lambda row: store.front_desk_fence())


def reconcile(c, now):
    changes, retries = set(), []
    if not one(c, """SELECT 1 FROM review_gaps
            UNION ALL SELECT 1 FROM review_rules p JOIN v2_recurring_schedules r ON p.rule=r.recurring_id
                WHERE p.enabled=1 AND r.state='active' AND r.next_fire_at_utc<=?
            UNION ALL SELECT 1 FROM review_runs WHERE state IN ('scheduled','running')
            UNION ALL SELECT 1 FROM review_issues WHERE due<=? LIMIT 1""", now, now):
        return changes, retries
    c.execute("BEGIN IMMEDIATE")
    try:
        overdue(c, now, changes)
        expand_gaps(c, now, changes)
        for raw in c.execute("""SELECT * FROM review_runs WHERE state IN ('scheduled','running')
                ORDER BY checked,rowid LIMIT 32""").fetchall():
            run = dict(raw)
            c.execute("UPDATE review_runs SET checked=? WHERE run=?", (now, run["run"]))
            with isolated(c, run["rule"], "invalid-run-" + run["run"], now):
                reconcile_run(c, run, now)
                updated = one(c, "SELECT state,retry_at FROM review_runs WHERE run=?", run["run"])
                if updated["state"] != run["state"]:
                    changes.add(run["rule"])
                if updated["retry_at"] and updated["retry_at"] <= now:
                    retries.append((run["rule"], run["run"]))
        notify(c, now)
        c.commit()
        return changes, retries
    except Exception:
        c.rollback()
        raise
