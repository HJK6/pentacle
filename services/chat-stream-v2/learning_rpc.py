"""Authenticated private desk operations. The wire never accepts a host, reader path, or grant principal."""
import json
import time

from guidance_cursor import many, one
from learning_config import exact, examples, key, require, validate
from learning_loops import apply, incident, loop, prepare, presentation, revision, stage, txn
from learning_scheduler import verification
from learning_usage import reconcile

READS = {"list", "status", "history", "validate", "examples", "inventory", "usage", "packet", "preview", "receipt"}
WRITES = {"stage", "apply", "incident", "reserve", "confirm", "finish", "show", "decide", "revise",
          "claim", "settle", "verify", "recover", "defer"}


def status(c, host, ident, now):
    row = loop(c, ident)
    require(row, "missing")
    row["config"] = revision(c, ident, row["revision"])
    row["safety"] = json.loads(row["safety"])
    row["owner"] = "desk"
    row["groups"] = many(c, "SELECT * FROM learning_group WHERE id=? ORDER BY active DESC,name", (ident,))
    for g in row["groups"]:
        g["position"] = json.loads(g["position"])
        g["position"].pop("candidates", None)
        g.update(one(c, """SELECT count(DISTINCT e.evidence) AS backlog,min(r.at) AS oldest,min(i.deadline) AS deadline
            FROM learning_run r JOIN learning_input i USING(run)
            JOIN learning_evidence e ON e.id=r.id AND e.evidence=i.evidence
            WHERE r.id=? AND i.name=? AND e.reviewed IS NULL AND r.run=e.first_run
            AND json_extract(r.groups,?)=?""", (ident, g["name"], '$."' + g["name"] + '".scope', g["scope"])))
        g["age"] = now - g["oldest"] if g["oldest"] is not None else None
    row["coverage"] = one(c, """SELECT count(*) AS collected,count(reviewed) AS reviewed,
        count(*)-count(reviewed) AS backlog FROM learning_evidence WHERE id=?""", (ident,))
    row["issues"] = many(c, "SELECT * FROM learning_issue WHERE id=? AND resolved IS NULL ORDER BY at", (ident,))
    row["recent"] = many(c, """SELECT run,revision,generation,state,at,reason,reviewed FROM learning_run
                           WHERE id=? ORDER BY rowid DESC LIMIT 10""", (ident,))
    row["outstanding"] = many(c, """SELECT run,state,reason,at FROM learning_run WHERE id=?
        AND state IN ('reserved','pending','running','held','failed') ORDER BY at LIMIT 50""", (ident,))
    row["outcomes"] = many(c, """SELECT DISTINCT f.finding,f.version,f.state,f.owner,f.receipt,f.deployed,f.due,f.outcome
            FROM learning_finding f JOIN learning_support USING(finding) JOIN learning_run USING(run) WHERE id=?""", (ident,))
    row["dispositions"] = {}
    for item in row["outcomes"]:
        state = item["state"]
        row["dispositions"][state] = row["dispositions"].get(state, 0) + 1
    row["overdue_verification"] = verification(c, ident, now)
    row["migration"] = one(c, "SELECT ticket,phase,at FROM learning_transition WHERE id=? ORDER BY rowid DESC LIMIT 1", (ident,))
    row["obligations"] = one(c, "SELECT detail FROM learning_history WHERE id=? AND event='import' ORDER BY seq DESC LIMIT 1",
                             (ident,))
    row["usage"] = reconcile(c, host, ident)
    row["usage"].pop("attempts")
    return row


def read(c, host, action, args, now):
    from learning_reviews import packet, preview
    if action == "list":
        return many(c, "SELECT id,revision,generation,state,hold,fault FROM learning_loop ORDER BY id")
    if action == "examples":
        exact(args, "commit", "since", "zone", "model")
        return examples(**args)
    if action == "receipt":
        return one(c, "SELECT ticket,receipt,consumed FROM learning_candidate WHERE ticket=?", (args["ticket"],))
    if action == "validate":
        return {"digest": validate(args["config"], host)}
    if action == "preview":
        return preview(c, args)
    if action == "packet":
        return packet(c, args["run"], now)
    ident = key(args["id"])
    if action == "status":
        return status(c, host, ident, now)
    if action == "history":
        return dict(events=many(c, "SELECT * FROM learning_history WHERE id=? AND seq>? ORDER BY seq LIMIT 100",
                                (ident, args.get("after", 0))),
                    runs=many(c, "SELECT rowid,* FROM learning_run WHERE id=? AND rowid>? ORDER BY rowid LIMIT 100",
                              (ident, args.get("after_run", 0))),
                    revisions=many(c, "SELECT * FROM learning_revision WHERE id=? ORDER BY revision", (ident,)))
    if action == "usage":
        return reconcile(c, host, ident, run=args.get("run"), since=args.get("since"), until=args.get("until"))
    raise ValueError("learning_action")


async def request(feature, composite, msg, auth):
    host = feature.learning
    if feature.ready and not host and msg.get("action") == "list":
        def inactive(c):
            composite.owed.authorize(c, auth, True)
            return {"result": [], "inactive": True}
        return await feature.read(inactive)
    require(host and feature.ready and composite.config.stream_id == host["stream"], "inactive")
    action, args = msg.get("action"), msg.get("args", {})
    require(isinstance(action, str) and action in READS | WRITES and isinstance(args, dict), "action")
    host = dict(host, desk=lambda c: composite.owed.binding(c).get("generation"))

    def authorize(c):
        composite.owed.authorize(c, auth, True)
        if auth.get("operator_authenticated"):
            require(auth.get("operator_principal") == host["operator"], "principal")

    def inspect(c):
        authorize(c)
        if action == "stage":
            return prepare(c, host, args)
        if action == "inventory":
            exact(args, "config")
            validate(args["config"], host)
            return args
        return read(c, host, action, args, time.time())

    def mutate(c):
        from learning_reviews import operate
        with txn(c):
            authorize(c)
            now = time.time()
            if action == "stage":
                return stage(c, candidate, now, host["stream"])
            if action == "apply":
                return apply(c, host, args, now)
            if action == "incident":
                return incident(c, args["id"], args.get("run"), args["reason"], now)
            if action in ("reserve", "claim"):
                require(auth.get("token_verified") and not auth.get("operator_authenticated"), "desk_only")
            return operate(c, host, action, args, now)

    try:
        if action in READS or action == "stage":
            candidate = await feature.store.read_feature(inspect, slow=True)
            if action == "inventory" or action == "stage" and candidate["action"] in ("add", "edit", "enable", "cutover"):
                from learning_readers import inventory
                require(not feature.inventory_lock.locked(), "inventory_busy")
                async with feature.inventory_lock:
                    counts = await inventory(feature.store, host, candidate["config"], time.time())
                if action == "inventory":
                    await feature.read(authorize)
                    return {"result": counts}
                candidate["inventory"] = counts
            if action == "stage":
                candidate = presentation(candidate)
            if action in READS:
                return {"result": candidate}
        async with feature.learning_lock:
            return {"result": await feature.write(mutate)}
    except (KeyError, TypeError, AttributeError, OverflowError, IndexError) as exc:
        raise ValueError("learning_argument") from exc
