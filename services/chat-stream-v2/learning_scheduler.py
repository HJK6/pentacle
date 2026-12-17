"""One cheap heartbeat comparison, one bounded loop per pass. No model or worker launch here."""
import json
from uuid import uuid4

from guidance_cursor import many, one
from guidance_selector import canonical
from learning_config import fingerprint, following
from learning_loops import binding, history, issue, loop, revision, txn
from learning_readers import scan

NOTICE = "learning_due"


def active(c, host, ident, generation):
    row = loop(c, ident)
    return bool(row and row["state"] == "enabled" and not row["hold"]
                and row["generation"] == generation and row["policy"] == binding(host))


def store_run(c, ident, rev, gen, now, groups, *, covered=False):
    run = uuid4().hex
    meta = {}
    for name, (group, packets, stats, gaps, deadline) in groups.items():
        meta[name] = dict(stats, gaps=gaps, deadline=deadline, count=len(packets))
        if "position" in stats:
            meta[name]["position"] = {k: v for k, v in stats["position"].items() if k != "candidates"}
        for gap in gaps:
            issue(c, ident, run, now, "unavailable " + fingerprint(gap), "Recover this range and review it")
        for packet in packets:
            source = group["source"]
            evidence = source + ":" + packet["revision"]
            if packet.get("clipped"):
                issue(c, ident, run, now, "clipped " + evidence, "Review the linked original before closing the gap")
            c.execute("INSERT OR IGNORE INTO learning_evidence VALUES(?,?,?,?,?,?)",
                      (ident, evidence, source, canonical(packet), run, now if covered else None))
            if covered:
                c.execute("UPDATE learning_evidence SET reviewed=coalesce(reviewed,?) WHERE id=? AND evidence=?",
                          (now, ident, evidence))
            c.execute("INSERT OR IGNORE INTO learning_input VALUES(?,?,?,?)", (run, name, evidence, deadline))
    c.execute("INSERT INTO learning_run(run,id,revision,generation,at,groups,state) VALUES(?,?,?,?,?,?,'pending')",
              (run, ident, rev, gen, now, canonical(meta)))
    if not one(c, "SELECT 1 FROM learning_evidence WHERE first_run=? AND reviewed IS NULL", (run,)) and not verification(c, ident, now):
        c.execute("UPDATE learning_run SET state=? WHERE run=?", ("imported" if covered else "empty", run))
    return run


def outstanding(c, run):
    return many(c, """SELECT i.name,i.evidence,e.packet FROM learning_input i JOIN learning_run r USING(run)
        JOIN learning_evidence e ON e.id=r.id AND e.evidence=i.evidence
        WHERE i.run=? AND e.first_run=i.run AND e.reviewed IS NULL ORDER BY i.name,i.rowid""", (run,))


def verification(c, ident, now):
    return many(c, """SELECT DISTINCT f.finding,f.version,f.fields,f.deployed,f.due,f.outcome,f.observation
        FROM learning_finding f JOIN learning_support s USING(finding) JOIN learning_run r USING(run)
        WHERE r.id=? AND f.state='deployed' AND f.due<=? ORDER BY f.due""", (ident, now))


def plan(c, host, now):
    row = one(c, """SELECT l.* FROM learning_loop l WHERE state='enabled' AND hold IS NULL AND policy=? AND retry<=?
        AND EXISTS(SELECT 1 FROM learning_group g WHERE g.id=l.id AND active=1 AND due<=?)
        ORDER BY last_tick,id LIMIT 1""", (binding(host), now, now))
    if not row:
        return None
    row["groups"] = many(c, """SELECT * FROM learning_group WHERE id=? AND active=1 AND due<=? ORDER BY name""",
                         (row["id"], now))
    return row


def collect(c, host, row, now):
    cfg = revision(c, row["id"], row["revision"])
    result = {}
    for g in row["groups"]:
        name = g["name"]
        group = cfg["groups"][name]
        packets, position, stats, gaps = scan(c, host, group, json.loads(g["position"]), now)
        deadline = following(group["schedule"], g["due"], now)
        if group["source"] != "rotation" and stats["remaining"]:
            stats["continue_at"] = now + 60
        stats.update(from_due=g["due"], through=now, position=position, scope=g["scope"])
        result[name] = (group, packets, stats, gaps, deadline)
    return result


def commit(c, host, row, now, result, error=None):
    ident = row["id"]
    with txn(c):
        if not active(c, host, ident, row["generation"]):
            return
        for g in row["groups"]:
            if not one(c, """SELECT 1 FROM learning_group WHERE id=? AND name=? AND scope=?
                       AND position=? AND due=? AND active=1""",
                       (ident, g["name"], g["scope"], g["position"], g["due"])):
                return
        if error:
            c.execute("UPDATE learning_loop SET last_tick=?,fault=?,retry=? WHERE id=?", (now, error, now + 300, ident))
            issue(c, ident, None, now, error, "Check reader access and retry from unchanged boundary")
            return
        if row["fault"]:
            history(c, ident, now, ident, "recovered", row["fault"])
            c.execute("UPDATE learning_issue SET resolved=? WHERE id=? AND reason=? AND resolved IS NULL",
                      (now, ident, row["fault"]))
        c.execute("UPDATE learning_loop SET last_tick=?,fault=NULL,retry=0 WHERE id=?", (now, ident))
        run = store_run(c, ident, row["revision"], row["generation"], now, result)
        for name, (_, _, stats, _, deadline) in result.items():
            c.execute("""UPDATE learning_group SET position=?,due=?,collected=?,last_range=?
                         WHERE id=? AND name=? AND active=1""",
                      (canonical(stats["position"]), stats.get("continue_at", deadline), now, run, ident, name))
        return run


def enqueue(c, desk, row, reason):
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn
    nid = "learning:" + fingerprint([row["id"], row["generation"], row["run"], row["serial"], reason])
    if one(c, "SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (nid,)):
        return
    meta = dict(id=row["id"], generation=row["generation"], run=row["run"], reason=reason, serial=row["serial"],
                recipient_generation=desk[1])
    body = (f"[learning] {row['id']} {reason} {row['run']}. Inspect current status and holds. "
            "Only the current desk may reserve an attempt after checking approval, model grant and capacity. "
            "Reconcile any prior send before acting.")
    _insert_outbound_notice_conn(c, notice_id=nid, kind=NOTICE, dedupe_key=nid, recipient_stream_id=desk[0],
                                 tell_id=nid, body=ensure_notice_marker(nid, body), episode_id=row["run"], metadata=meta)
    if reason == "due":
        c.execute("UPDATE learning_run SET notice=? WHERE run=?", (nid, row["run"]))


def notify(c, host, fleet, now):
    with txn(c):
        desk = fleet.current_desk(c)
        if not desk:
            return
        for row in many(c, """SELECT l.id,l.generation,l.hold,l.fault,l.state,i.issue AS run,0 AS serial
                FROM learning_loop l JOIN learning_issue i ON i.id=l.id AND i.resolved IS NULL
                WHERE l.policy=? AND (l.hold=i.issue OR l.fault=i.reason) ORDER BY i.at DESC LIMIT 8""", (binding(host),)):
            enqueue(c, desk, row, "incident")
        rows = many(c, """WITH due AS (SELECT r.run,r.id,l.generation,r.serial,r.notice,r.state,r.at,
                   row_number() OVER (PARTITION BY r.id ORDER BY r.at,r.rowid) AS ordinal,
                   (SELECT min(value ->> '$.deadline') FROM json_each(r.groups)) AS deadline
            FROM learning_run r JOIN learning_loop l USING(id)
            WHERE l.state='enabled' AND l.hold IS NULL AND l.policy=? AND r.state IN ('pending','reserved','running','failed')
            AND (r.state='pending' AND r.notice IS NULL OR r.state='failed' OR
                (SELECT min(value ->> '$.deadline') FROM json_each(r.groups))<=?)
            AND NOT EXISTS (SELECT 1 FROM v2_outbound_notices n WHERE n.kind='learning_due'
                AND n.episode_id=r.run AND json_extract(n.metadata,'$.generation')=l.generation
                AND json_extract(n.metadata,'$.serial')=r.serial
                AND json_extract(n.metadata,'$.reason') IN ('overdue','failed')))
            SELECT * FROM due ORDER BY ordinal,at LIMIT 16""", (binding(host), now))
        for row in rows:
            if row["state"] == "pending" and not row["notice"]:
                enqueue(c, desk, row, "due")
            elif row["state"] == "failed":
                enqueue(c, desk, row, "failed")
            elif row["deadline"] <= now:
                enqueue(c, desk, row, "overdue")


async def tick(feature, fleet, now):
    host = feature.learning
    if not feature.ready or not host:
        return
    row = await feature.read(lambda c: plan(c, host, now))
    if row:
        try:
            result = await feature.store.read_feature(lambda c: collect(c, host, row, now), slow=True)
        except Exception as exc:
            code = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("learning_") else type(exc).__name__
            await feature.write(lambda c: commit(c, host, row, now, None, code))
        else:
            await feature.write(lambda c: commit(c, host, row, now, result))
    await feature.write(lambda c: notify(c, host, fleet, now))


def attach(outbound, feature, fleet):
    from outbound_notices import NoticeDecision

    async def guard(row):
        meta = row["metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)

        def check(c):
            if one(c, "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (row["tell_id"],)):
                return None  # receipt recovery only
            if not feature.learning or not fleet:
                return NoticeDecision.defer("learning_unavailable")
            desk = fleet.current_desk(c)
            if not desk:
                return NoticeDecision.defer("desk_unknown")
            if desk != (row["recipient_stream_id"], meta["recipient_generation"]):
                return NoticeDecision.defer("desk_moved")
            if meta["reason"] == "incident":
                current = loop(c, meta["id"])
                if current and one(c, "SELECT 1 FROM learning_issue WHERE issue=? AND resolved IS NULL", (meta["run"],)):
                    return None
            elif active(c, feature.learning, meta["id"], meta["generation"]):
                run = one(c, "SELECT state,notice FROM learning_run WHERE run=?", (meta["run"],))
                if run and (meta["reason"] == "failed" and run["state"] == "failed" or
                            run["state"] == "pending" and row["notice_id"] == run["notice"] or
                            meta["reason"] == "overdue" and run["state"] in ("pending", "reserved", "running")):
                    return None
            return NoticeDecision.terminal("learning_stale")
        return await feature.read(check)
    outbound.register_kind(NOTICE, guard=guard, lock_factory=lambda row: feature.learning_lock)
