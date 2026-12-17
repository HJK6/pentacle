"""Learning loop storage and single-use, conversation-bound management gate."""
from __future__ import annotations

import json
import secrets

from guidance_cursor import one
from guidance_selector import canonical
from learning_config import INCIDENTS, bounded, exact, fingerprint, key, next_due, require, unique, validate
from retro_proposals import message_key, moment, txn as txn

DDL = (
    """CREATE TABLE IF NOT EXISTS learning_loop (
    id TEXT PRIMARY KEY, revision INTEGER, generation INTEGER, state TEXT, hold TEXT,
    safety TEXT, policy TEXT, last_tick REAL, retry REAL DEFAULT 0, fault TEXT)""",
    """CREATE TABLE IF NOT EXISTS learning_revision (
    id TEXT, revision INTEGER, config TEXT, digest TEXT, at REAL, PRIMARY KEY(id,revision))""",
    """CREATE TABLE IF NOT EXISTS learning_group (
    id TEXT, name TEXT, scope TEXT, position TEXT, due REAL, collected REAL, reviewed REAL,
    last_range TEXT, active INTEGER, PRIMARY KEY(id,name,scope))""",
    """CREATE TABLE IF NOT EXISTS learning_input_proof (
    route_id TEXT PRIMARY KEY, stream TEXT, event_id INTEGER, payload_digest TEXT, input_identity TEXT)""",
    """CREATE TABLE IF NOT EXISTS learning_candidate (
    ticket TEXT PRIMARY KEY, proposal TEXT, shown TEXT, staged REAL, consumed REAL, receipt TEXT UNIQUE, stream TEXT)""",
    """CREATE TABLE IF NOT EXISTS learning_run (
    run TEXT PRIMARY KEY, id TEXT, revision INTEGER, generation INTEGER, at REAL,
    groups TEXT, state TEXT, reason TEXT, reviewed REAL, notice TEXT, serial INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS learning_evidence (
    id TEXT, evidence TEXT, source TEXT, packet TEXT, first_run TEXT, reviewed REAL,
    PRIMARY KEY(id,evidence))""",
    """CREATE TABLE IF NOT EXISTS learning_input (
    run TEXT, name TEXT, evidence TEXT, deadline REAL, PRIMARY KEY(run,name,evidence))""",
    """CREATE TABLE IF NOT EXISTS learning_attempt (
    attempt TEXT PRIMARY KEY, run TEXT, kind TEXT, generation INTEGER, state TEXT, started REAL,
    receipt TEXT UNIQUE, finished REAL, actor TEXT, seat_generation TEXT, shared INTEGER,
    records TEXT, result TEXT, grant_ref TEXT)""",
    """CREATE TABLE IF NOT EXISTS learning_issue (
    issue TEXT PRIMARY KEY, id TEXT, run TEXT, at REAL, reason TEXT, next_action TEXT, resolved REAL)""",
    """CREATE TABLE IF NOT EXISTS learning_transition (
    ticket TEXT PRIMARY KEY, id TEXT, phase TEXT, snapshot TEXT, at REAL)""",
    """CREATE TABLE IF NOT EXISTS learning_finding (
    finding TEXT PRIMARY KEY, symptom TEXT, version INTEGER, fields TEXT, state TEXT,
    shown TEXT, decision TEXT, owner TEXT, receipt TEXT, deployed TEXT, due REAL, outcome TEXT,
    observation TEXT)""",
    """CREATE TABLE IF NOT EXISTS learning_support (
    finding TEXT, run TEXT, evidence TEXT, PRIMARY KEY(finding,run,evidence))""",
    """CREATE TABLE IF NOT EXISTS learning_history (
    seq INTEGER PRIMARY KEY, id TEXT, at REAL, subject TEXT, event TEXT, detail TEXT)""",
    "CREATE INDEX IF NOT EXISTS learning_due ON learning_group(active,due)",
    "CREATE INDEX IF NOT EXISTS learning_backlog ON learning_run(id,state,at)",
    "CREATE INDEX IF NOT EXISTS learning_attempt_run ON learning_attempt(run)",
    "CREATE INDEX IF NOT EXISTS learning_input_lookup ON learning_input(evidence,run)",
)


def initialize(c, host=None):
    for sql in DDL:
        c.execute(sql)
    if host:
        # The route store retains the scoped text in its paired archive. Pin only its
        # authenticated event linkage before the shorter hot event tail rolls over.
        c.execute("CREATE TEMP TABLE IF NOT EXISTS learning_subject(stream TEXT, actor TEXT, policy TEXT)")
        c.execute("DELETE FROM learning_subject")
        c.execute("INSERT INTO learning_subject VALUES(?,?,?)", (host["stream"], host["operator"], binding(host)))
        c.execute("""CREATE TEMP TRIGGER IF NOT EXISTS learning_preserve_link AFTER INSERT
            ON main.v2_assistant_composite_routes WHEN EXISTS (
              SELECT 1 FROM learning_subject s JOIN learning_loop l ON l.policy=s.policy
              JOIN learning_revision r ON r.id=l.id AND r.revision=l.revision, json_each(r.config,'$.groups') g
              WHERE s.stream=NEW.stream_id AND s.actor=NEW.actor_stream_id AND l.state='enabled'
              AND l.hold IS NULL AND json_extract(g.value,'$.source')='activity'
              AND json_extract(g.value,'$.start')<=unixepoch(NEW.created_at))
            BEGIN INSERT OR IGNORE INTO learning_input_proof
            SELECT NEW.route_id,NEW.stream_id,NEW.event_id,NEW.payload_digest,NEW.input_identity
            FROM session_event_tail WHERE stream_id=NEW.stream_id AND event_id=NEW.event_id
            AND identity='assistant-input:'||NEW.input_identity; END""")


def history(c, ident, now, subject, event, detail):
    c.execute("INSERT INTO learning_history(id,at,subject,event,detail) VALUES(?,?,?,?,?)",
              (ident, now, subject, event, canonical(detail)))


def issue(c, ident, run, now, reason, action):
    token = fingerprint([ident, run, reason])
    prior = one(c, "SELECT issue FROM learning_issue WHERE id=? AND run IS ? AND reason=? AND resolved IS NULL",
                (ident, run, reason))
    if prior:
        return prior["issue"]
    if one(c, "SELECT issue FROM learning_issue WHERE issue=?", (token,)):
        token = fingerprint([token, now])
    c.execute("INSERT OR IGNORE INTO learning_issue VALUES(?,?,?,?,?,?,NULL)",
              (token, ident, run, now, reason, action))
    return token


def loop(c, ident):
    return one(c, "SELECT * FROM learning_loop WHERE id=?", (key(ident),))


def revision(c, ident, number):
    row = one(c, "SELECT * FROM learning_revision WHERE id=? AND revision=?", (ident, number))
    require(row and fingerprint(json.loads(row["config"])) == row["digest"], "revision")
    return json.loads(row["config"])


def scope(group):
    return fingerprint({k: group[k] for k in ("source", "filters", "start", "sample")})


def binding(host):
    return fingerprint({k: host[k] for k in ("stream", "operator", "repository")})


def recorded_reply(c, stream, message):
    """Only a matching, privately published candidate or registered finding can receive a proactive reply."""
    if not message.startswith("publication:"):
        return False
    return bool(one(c, """SELECT 1 FROM v2_assistant_composite_publications p
        WHERE stream_id=? AND publication_key=? AND publish_kind='prose' AND (
        EXISTS (SELECT 1 FROM learning_candidate WHERE stream=p.stream_id AND p.publication_key='learning-'||ticket AND shown=json_extract(p.canonical_payload_json,'$.message'))
        OR EXISTS (SELECT 1 FROM learning_history WHERE subject=? AND event='shown'
        AND json_extract(detail,'$.message')=json_extract(p.canonical_payload_json,'$.message')))""",
                    (stream, message.removeprefix("publication:"), message)))


def publication(c, host, message, expected):
    row = one(c, """SELECT created_at,canonical_payload_json,event_id FROM v2_assistant_composite_publications
                   WHERE stream_id=? AND publication_key=? AND publish_kind='prose'""",
              (host["stream"], message_key(message).removeprefix("publication:")))
    require(row and json.loads(row["canonical_payload_json"]).get("message") == expected, "not_shown")
    return row


def replies(c, host, messages):
    """A later correction, withdrawal or ambiguous reply invalidates earlier consent."""
    from retention import history_query
    targets = [message_key(m) for m in messages]
    cur = history_query(c, f"""SELECT r.input_identity,r.event_id,r.body,r.created_at,r.reply_to_message_id,
        r.route_json,e.identity FROM v2_assistant_composite_routes r LEFT JOIN session_event_tail e
        ON e.stream_id=r.stream_id AND e.event_id=r.event_id WHERE r.stream_id=? AND r.actor_stream_id=?
        AND r.reply_to_message_id IN ({','.join('?' for _ in targets)}) ORDER BY r.created_at DESC,r.event_id DESC LIMIT 100""",
                        (host["stream"], host["operator"], *targets))
    for row in cur:
        reply = dict(zip((d[0] for d in cur.description), row))
        require(reply["identity"] == "assistant-input:" + reply["input_identity"]
                and not json.loads(reply["route_json"] or "{}").get("desk_dispatch"), "approval_origin")
        yield reply


def latest_reply(c, host, messages):
    reply = next(replies(c, host, messages), None)
    require(reply, "approval_missing")
    return reply


def prepare(c, host, request):
    """Validate the request before asking readers for an inventory."""
    from learning_migration import snapshot, producer
    allowed = {"add", "edit", "enable", "disable", "retire", "release", "cutover", "rollback"}
    action = request.get("action")
    require(action in allowed, "action")
    fields = ["action", "id", "revision", "generation"]
    if action in ("add", "edit"):
        fields.append("config")
    if action in ("enable", "cutover"):
        fields.append("safety")
        unique(request.get("safety"), INCIDENTS)
    if action in ("cutover", "rollback"):
        fields.append("reconciliation")
    exact(request, *fields)
    ident = key(request["id"])
    old = loop(c, ident)
    base = [bounded(request[f], 0, 2**31) for f in ("revision", "generation")]
    require(base == ([old["revision"], old["generation"]] if old else [0, 0]), "stale")
    require((old is None) == (action == "add") and (not old or old["state"] != "retired"), "state")
    if old:
        require(old["policy"] == binding(host), "policy")
        if action == "edit" and producer(c) == ident:
            require(sum(g["source"] == "changes" for g in request["config"]["groups"].values()) == 1,
                    "rollback_before_removing_producer")
        if action in ("enable", "cutover", "retire"):
            require(old["state"] == "paused", "pause_first")
        if action == "disable":
            require(old["state"] == "enabled", "state")
        if action == "release":
            require(old["hold"], "no_hold")
    cfg = request["config"] if "config" in request else revision(c, ident, old["revision"])
    require(isinstance(cfg, dict) and cfg.get("id") == ident, "config")
    data = dict(request, config=cfg, digest=validate(cfg, host), authority=binding(host),
                hold=old and old["hold"], nonce=secrets.token_hex(12))
    if action in ("cutover", "rollback"):
        data["legacy"] = snapshot(c, host, data)
    return data


def presentation(data):
    ticket = fingerprint(data)
    shown = "Learning settings\n" + canonical(data) + "\nReply exactly with approve " + ticket
    return dict(ticket=ticket, request_id="learning-" + ticket, proposal=data, shown=shown)


def stage(c, candidate, now, stream):
    c.execute("INSERT INTO learning_candidate VALUES(?,?,?,?,NULL,NULL,?)",
              (candidate["ticket"], canonical(candidate["proposal"]), candidate["shown"], now, stream))
    return candidate


def install_groups(c, cfg, previous, now):
    ident = cfg["id"]
    c.execute("UPDATE learning_group SET active=0 WHERE id=?", (ident,))
    for name, group in cfg["groups"].items():
        prior = previous.get(name)
        keep = prior and prior["schedule"] == group["schedule"] and scope(prior) == scope(group)
        c.execute("""INSERT INTO learning_group(id,name,scope,position,due,active) VALUES(?,?,?,'{}',?,1)
            ON CONFLICT(id,name,scope) DO UPDATE SET active=1,due=CASE WHEN ? THEN due ELSE excluded.due END""",
                  (ident, name, scope(group), next_due(group["schedule"], now), bool(keep)))


def apply(c, host, args, now):
    from learning_migration import transition, producer
    exact(args, "ticket", "message", "input")
    row = one(c, "SELECT * FROM learning_candidate WHERE ticket=? AND consumed IS NULL", (args["ticket"],))
    require(row, "spent_or_missing")
    p = json.loads(row["proposal"])
    require(fingerprint(p) == args["ticket"] and binding(host) == p["authority"]
            and row["shown"] == presentation(p)["shown"] and row["stream"] == host["stream"], "tampered")
    ident, action, cfg = p["id"], p["action"], p["config"]
    old = loop(c, ident)
    rev, gen = p["revision"], p["generation"]
    require((not old and not rev and not gen) or old and (old["revision"], old["generation"], old["hold"]) ==
            (rev, gen, p["hold"]), "stale")
    require(args["message"] == "publication:learning-" + args["ticket"], "not_shown")
    shown = publication(c, host, args["message"], row["shown"])
    reply = latest_reply(c, host, [args["message"]])
    require(reply["input_identity"] == args["input"] and reply["body"].strip() == "approve " + args["ticket"]
            and reply["event_id"] > shown["event_id"] and moment(shown["created_at"]).timestamp() >= row["staged"],
            "consent")
    require(not one(c, "SELECT 1 FROM learning_candidate WHERE receipt=?", (args["input"],)), "replay")
    require(validate(cfg, host) == p["digest"], "tampered")
    state = old["state"] if old else "paused"
    hold = p["hold"]
    safety = old["safety"] if old and action == "release" else "[]"
    if action in ("add", "edit"):
        previous = revision(c, ident, rev)["groups"] if rev else {}
        rev += 1
        c.execute("INSERT INTO learning_revision VALUES(?,?,?,?,?)", (ident, rev, canonical(cfg), p["digest"], now))
        install_groups(c, cfg, previous, now)
    elif action in ("enable", "cutover"):
        state = "enabled"
        safety = canonical(p["safety"])
    elif action in ("disable", "rollback"):
        state = "paused"
    elif action == "retire":
        require(producer(c) != ident, "rollback_first")
        state = "retired"
        c.execute("UPDATE learning_group SET active=0 WHERE id=?", (ident,))
    elif action == "release":
        c.execute("UPDATE learning_issue SET resolved=? WHERE issue=?", (now, hold))
        hold = None
    if action in ("cutover", "rollback"):
        hold = transition(c, host, p, args["ticket"], now)
    if state == "enabled" and any(g["source"] == "changes" for g in cfg["groups"].values()):
        require(producer(c), "cutover_required")
    c.execute("""INSERT INTO learning_loop(id,revision,generation,state,hold,safety,policy) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,generation=excluded.generation,
        state=excluded.state,hold=excluded.hold,safety=excluded.safety,retry=0""",
              (ident, rev, gen + 1, state, hold, safety, binding(host)))
    # A new generation invalidates queued wakes. Only unattempted notices may be reissued.
    c.execute("""UPDATE learning_run SET notice=NULL,serial=serial+1 WHERE id=? AND state='pending'
        AND notice IN (SELECT notice_id FROM v2_outbound_notices WHERE attempts=0 AND delivered_at IS NULL
        AND lease_owner IS NULL AND tell_id NOT IN (SELECT tell_id FROM v2_tell_deliveries))""", (ident,))
    c.execute("UPDATE learning_candidate SET consumed=?,receipt=? WHERE ticket=?", (now, args["input"], args["ticket"]))
    history(c, ident, now, args["ticket"], action, dict(args, revision=rev, generation=gen + 1))
    return loop(c, ident)


def incident(c, ident, run, reason, now):
    require(reason in INCIDENTS, "incident")
    current = loop(c, ident)
    require(current and current["state"] != "retired", "state")
    issue_id = issue(c, ident, run, now, reason, "Desk must reconcile and obtain approval to release")
    if current["hold"] != issue_id:
        disable = reason in json.loads(current["safety"])
        c.execute("""UPDATE learning_loop SET hold=?,generation=generation+1,safety='[]',
                     state=CASE WHEN ? THEN 'paused' ELSE state END WHERE id=?""", (issue_id, disable, ident))
        history(c, ident, now, issue_id, "safety_disable" if disable else "hold", reason)
    return {"hold": issue_id, "state": loop(c, ident)["state"]}
