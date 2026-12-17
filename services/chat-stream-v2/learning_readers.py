"""Read bounded evidence from a pinned accepted tree or the private composite's own linked records."""
from __future__ import annotations

import asyncio
import json
import math
import posixpath
import re
from collections import Counter

import guidance_selector as selector
from guidance_cursor import many, stamp
from guidance_selector import canonical, digest
from learning_config import PRIVATE, fingerprint, require
from retro_proposals import moment

ROOTS = {"guidance": ("AGENTS.md", "agents/", "docs/config/", "docs/agents/", "work/README.md"),
         "projects": ("docs/projects/",), "abilities": ("docs/abilities/",),
         "skills": ("skills/",), "work": ("work/",)}
WORK = re.compile(r"^(goal|scope|decisions?|custom|outcomes?|retro|results?|non-goals|target state)\b", re.I)
CORRECTION = re.compile(r"\b(no|wrong|instead|actually|correct(?:ion)?|missed|again|should|revert|stop|"
                        r"meant|asked|forgot|rather|still|never|don't|not|why|prefer|next time|please fix)\b", re.I)
EXCLUDED = ["generated catalogs", "logs", "private material", "credentials", "work tracking", "raw evidence"]
LINK = re.compile(r"\]\(([^)#\s]+\.md)(?:#[^)]*)?\)")


def excerpt(value, limit=700):
    if not isinstance(value, str):
        return None
    lines = []
    for line in value.splitlines():
        if PRIVATE.search(line) or re.search(r"(?i)https?://\S+[?@]|(?:^|\s)[\w.-]*(?:key|token|pass)\s*[:=]", line):
            lines.append("[redacted]")
        else:
            lines.append(line)
    return "\n".join(lines)[:limit]


def allowed(path, filters):
    if (not path.endswith(".md") or not re.fullmatch(r"[\w./ -]+", path) or ".." in path
            or re.search(r"(?i)secret|credential|private|personal|contact|catalog|_artifacts|payment|/log\.md", path)):
        return False
    if path.startswith("work/") and path != "work/README.md":
        return "work" in filters and bool(re.fullmatch(r"work/[^/]+/[^/]+/(spec|summary)\.md", path))
    return any(selector.in_scope(path, ROOTS[f]) for f in filters)


def project(body, path):
    if not body:
        return ""
    body = re.sub(r"\A---\r?\n.*?\n---\r?\n", "", body, count=1, flags=re.S)
    if path.startswith("work/") and path != "work/README.md":
        body = "\n".join(t for _, h, t in selector.sections(body) if WORK.match(h))
    return body


def memory_packet(path, section, rev, adjacent, filters, tree):
    before, after = rev["before"], rev["after"]
    links = set()
    for text in (before, after):
        for name in LINK.findall(text or ""):
            linked = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
            if allowed(linked, filters):
                links.add(linked)
    provenance = rev.get("operator_source") or {}
    return dict(path=path, section=excerpt(section), sha=rev["sha"], revision=rev["rev_id"],
                hashes=[digest(before), digest(after)], before=excerpt(before, 2000), after=excerpt(after, 2000),
                adjacent=[excerpt(a["text"], 400) for a in adjacent], intent=excerpt(rev.get("subject")),
                instructions=[excerpt(x) for x in provenance.get("instructions", [])],
                links=[dict(path=p, available=p in tree) for p in sorted(links)[:12]],
                clipped=max(len(before or ""), len(after or "")) > 2000)


def linked_context(blobs, packet, head, filters):
    """Only first-hop links named by this projection, resolved at its frozen high-water mark."""
    context = {}
    for link in packet["links"][:4]:
        path = link["path"]
        if not link["available"] or not allowed(path, filters):
            continue
        body, error = blobs.get(head, path)
        if error:
            link["unavailable"] = error
            continue
        cite = "linked:" + fingerprint([head, path, digest(body)])
        context[cite] = dict(path=path, sha=head, hash=digest(body), excerpt=excerpt(project(body, path), 500))
        link["citation"] = cite
    packet["supporting"] = context


def memory(host, group, position, *, dry=False):
    repo, filters = host["repository"], group["filters"]
    rotation = group["source"] == "rotation"
    head = position.get("head") or selector.resolve(repo, "HEAD")
    require(head and selector.resolve(repo, head), "history_missing")
    base = position.get("cursor", group["start"])
    scopes = tuple(sorted({p for f in filters for p in ROOTS[f]}))
    cfg = selector.Config(repo, scopes=scopes, max_commits=256)
    tree = sorted({p for p in selector.text(repo, "ls-tree", "-r", "--name-only", "-z", head, "--", *scopes).split("\0")
                   if allowed(p, filters)})
    packets, gaps, stats = [], [], dict(exclusions=EXCLUDED, tree=len(tree), head=head, start=base)
    blobs = selector.Blobs(repo)
    try:
        if rotation:
            index = position.get("index", 0)
            end = len(tree) if dry else min(len(tree), index + group["limit"])
            cycle = position.get("cycle", 1)
            for path in tree[index:end]:
                body, error = blobs.get(head, path)
                if error:
                    gaps.append([path, head, error])
                    continue
                projected = project(body, path)
                if not projected.strip():
                    continue
                rev = dict(before=None, after=projected, sha=head, rev_id=fingerprint([path, digest(body), cycle]))
                packet = memory_packet(path, "(inventory)", rev, [], filters, tree)
                packet.update(cycle=cycle, blob=digest(body))
                packets.append(packet)
            position = (dict(head=head, index=end, cycle=cycle) if end < len(tree) else dict(cycle=cycle + 1))
            stats.update(remaining=len(tree) - end, cycle=cycle, index=index)
        else:
            require(selector.resolve(repo, base) and selector.is_ancestor(repo, base, head), "history_missing")
            to, more = (head, False) if dry else selector.bound_head(cfg, base, head)
            for commit in selector.read_range(cfg, base, to):
                for status, path, old in commit["touches"]:
                    # A rename crossing the approved boundary is a deletion or an addition.
                    touches = [("D", old), ("A", path)] if old else [(status, path)]
                    for kind, name in touches:
                        if not allowed(name, filters):
                            continue
                        work = name.startswith("work/") and name != "work/README.md"
                        for section, heading, bt, at, flags in selector.revisions(blobs, commit, kind, name, None):
                            if set(flags) & {"blob_missing", "blob_too_large", "not_text"}:
                                gaps.append([name, commit["sha"], flags])
                                continue
                            if work and not WORK.match(heading):
                                continue
                            if heading in ("(preamble)", "(file)"):
                                bt, at = project(bt, name), project(at, name)
                            if bt == at:
                                continue
                            rev = dict(sha=commit["sha"], before=bt, after=at, subject=commit["subject"],
                                       operator_source=selector.operator_source(commit),
                                       rev_id=digest(f'{name}\0{section}\0{commit["sha"]}')[:16])
                            adjacent = [] if work or kind == "D" else selector.neighbours(blobs, commit["sha"], name, section)
                            packet = memory_packet(name, section, rev, adjacent, filters, tree)
                            packet["deleted"] = kind == "D"
                            packets.append(packet)
            position = dict(cursor=to, **({"head": head} if more else {}))
            stats.update(to=to, remaining=more)
        for packet in packets:
            linked_context(blobs, packet, head, filters)
    finally:
        blobs.close()
    return packets, position, stats, gaps


def actions(c, host, r, high, filters):
    stream = host["stream"]
    dispatch = r["dispatch_id"]
    refs = (stream, dispatch, high)
    ops = many(c, """SELECT operation_id,operation,prior_phase,next_phase,created_at,
        json_extract(payload_json,'$.rationale') AS rationale FROM v2_assistant_composite_operations
        WHERE stream_id=? AND dispatch_id=? AND created_at<=? ORDER BY created_at,operation_id""", refs)
    for op in ops:
        op["rationale"] = excerpt(op["rationale"])
    pubs = many(c, """SELECT publication_key,created_at,publish_kind,
        json_extract(canonical_payload_json,'$.response_state') AS response FROM v2_assistant_composite_publications
        WHERE stream_id=? AND dispatch_id=? AND created_at<=? ORDER BY created_at,publication_key""", refs)
    owed = many(c, """SELECT owed_id,due_at,state,created_at,closed_at,closed_kind FROM v2_assistant_owed o
        WHERE stream_id=? AND created_at<=? AND (source_kind='message' AND source_id=? OR
        EXISTS (SELECT 1 FROM json_each(o.source_ids) WHERE value=?)) AND NOT EXISTS
        (SELECT 1 FROM v2_assistant_owed_followup f WHERE f.owed_id=o.owed_id AND f.kind='task') ORDER BY owed_id""",
                (stream, high, r["input_identity"], r["input_identity"]))
    reports = many(c, """SELECT t.report_id,t.created_at,t.actor_stream_id,t.actor_generation,
        p.status,p.completion_kind,p.reason FROM v2_assistant_composite_terminal_reports t
        LEFT JOIN v2_reports p ON p.report_id=t.report_id AND p.from_stream_id=t.actor_stream_id
        AND p.session_generation=t.actor_generation WHERE t.stream_id=? AND t.dispatch_id=? AND t.created_at<=?
        ORDER BY t.report_id""", refs)
    handoffs, costs = [], []
    for report in reports:
        report["reason"] = excerpt(report["reason"])
        seat = report.pop("actor_stream_id"), report.pop("actor_generation")
        handoffs.extend(many(c, """SELECT host,idempotency_key,created_at FROM v2_assistant_handoff_receipts
            WHERE source_stream_id=? AND source_generation=? AND created_at BETWEEN ? AND ? ORDER BY created_at""",
                             (*seat, moment(r["created_at"]).timestamp(), moment(high).timestamp())))
        if "costs" in filters:
            for row in many(c, """SELECT provider,native_session_id,record_key,tokens FROM v2_usage_records
                               WHERE stream_id=? AND generation=? ORDER BY native_session_id,record_key""", seat):
                costs.append(dict(checkpoint=fingerprint([row[k] for k in ("provider", "native_session_id", "record_key")]),
                                  provider=row["provider"], tokens=json.loads(row["tokens"]), scope="linked seat only"))
    repeated = {k: n for k, n in Counter(op["operation"] for op in ops).items() if n > 1}
    late = [o["owed_id"] for o in owed if o["due_at"] and (o["closed_at"] or high) > o["due_at"]]
    return dict(operations=ops, publications=pubs, owed=owed, reports=reports, transfers=handoffs,
                repeated=repeated, late=late, checkpoints=costs)


def prior(c, host, r, high):
    return many(c, """SELECT DISTINCT v.proposal_id,v.version,v.digest,d.decision_id,d.verb,
            f.feedback_id,f.kind,x.state AS implementation FROM v2_retro_report h
        JOIN v2_retro_proposal p USING(report_id) JOIN v2_retro_version v USING(proposal_id)
        LEFT JOIN v2_retro_decision d ON d.proposal_id=p.proposal_id AND d.version=v.version AND d.created_at<=?
        LEFT JOIN v2_retro_feedback f ON f.proposal_id=p.proposal_id AND f.version=v.version AND f.created_at<=?
        LEFT JOIN v2_retro_dispatch x ON x.proposal_id=p.proposal_id AND x.version=v.version
        WHERE h.conversation_id=? AND v.created_at<=? AND (d.source_message_id=? OR f.source_message_id=?
        OR h.report_message_id=? OR EXISTS (SELECT 1 FROM json_each(v.evidence) WHERE value IN (?,?)))
        ORDER BY v.proposal_id,v.version,d.decision_id,f.feedback_id""",
                (high, high, host["stream"], high, r["input_identity"], r["input_identity"],
                 r["reply_to_message_id"], r["input_identity"], r["dispatch_id"]))


def activity(c, host, group, position, now):
    from retention import history_query
    start = stamp(group["start"])
    high = position.get("high", stamp(now))
    after = position.get("after", ["", ""])
    low = position.get("through", start)
    # Revisit earlier inputs to catch late outcomes even when route.updated_at did not change.
    # Stable projection hashes collapse identical observations. Freeze each pass before paging.
    cur = history_query(c, """SELECT r.route_id,r.input_identity,r.event_id,r.dispatch_id,r.created_at,r.updated_at,
        r.routing_state,r.delivery_state,r.reply_to_message_id,r.body,
        coalesce(e.identity,'assistant-input:'||p.input_identity) AS identity
        FROM v2_assistant_composite_routes r LEFT JOIN session_event_tail e
        ON e.stream_id=r.stream_id AND e.event_id=r.event_id
        LEFT JOIN learning_input_proof p ON p.route_id=r.route_id AND p.stream=r.stream_id
        AND p.payload_digest=r.payload_digest AND p.event_id=r.event_id AND p.input_identity=r.input_identity
        WHERE r.stream_id=? AND r.actor_stream_id=? AND r.created_at BETWEEN ? AND ?
        AND (r.created_at,r.route_id)>(?,?) AND NOT coalesce(json_extract(r.route_json,'$.desk_dispatch'),0)
        AND (r.updated_at>=? OR r.routing_state!='resolved' OR r.delivery_state IN ('failed','uncertain')
          OR r.dispatch_id IN (
            SELECT dispatch_id FROM v2_assistant_composite_operations WHERE stream_id=? AND created_at>=?
            UNION SELECT dispatch_id FROM v2_assistant_composite_publications WHERE stream_id=? AND created_at>=?
            UNION SELECT dispatch_id FROM v2_assistant_composite_terminal_reports WHERE stream_id=?)
          OR r.input_identity IN (SELECT source_id FROM v2_assistant_owed WHERE stream_id=?
              AND (closed_at IS NULL OR closed_at>=?))
          OR r.input_identity IN (SELECT source_message_id FROM v2_retro_feedback WHERE created_at>=?
              UNION SELECT source_message_id FROM v2_retro_decision WHERE created_at>=?))
        ORDER BY r.created_at,r.route_id LIMIT 201""",
        (host["stream"], host["operator"], start, high, *after, low, host["stream"], low, host["stream"], low,
         host["stream"], host["stream"], low, low, low))
    rows = [dict(zip((d[0] for d in cur.description), row)) for row in cur]
    more = len(rows) > 200
    if more:
        rows.pop()
    packets, ordinary, gaps = [], [], []
    for r in rows:
        if r.pop("identity") != "assistant-input:" + r["input_identity"]:
            gaps.append([r["route_id"], r["event_id"], "event unavailable"])
            continue
        if r["updated_at"] > high:
            gaps.append([r["route_id"], r["event_id"], "updated beyond frozen window"])
            continue
        raw = r.pop("body")
        match = CORRECTION.search(re.sub(r'"[^"]*"|“[^”]*”', lambda m: " " * len(m[0]), raw))
        i = max(0, match.start() - 180) if match else 0
        r["request"] = excerpt(raw, len(raw))[i:i + 700]
        r["clipped"] = len(raw) > 700
        if "decisions" in group["filters"]:
            r["prior"] = prior(c, host, r, high)
        if "actions" in group["filters"]:
            r.update(actions(c, host, r, high, group["filters"]))
        reasons = dict(correction=bool(match), reply=bool(r["reply_to_message_id"]), feedback=bool(r.get("prior")),
                       incomplete=r["routing_state"] != "resolved" or r["delivery_state"] in ("uncertain", "failed"),
                       repeated=bool(r.get("repeated")), late=bool(r.get("late")),
                       failed=any(x["status"] not in ("done", "ok", "success", "completed") for x in r.get("reports", [])))
        r["reasons"] = [k for k, v in reasons.items() if v]
        r["revision"] = fingerprint([host["stream"], r])
        r["supporting"] = {"linked:" + fingerprint([r["revision"], item]): item
                           for kind in ("prior", "reports", "owed", "operations") for item in r.get(kind, [])[:8]}
        (packets if r["reasons"] else ordinary).append(r)
    # Retain only the best k projected rows. No ordinary case is released before the window closes.
    population = position.get("population", 0) + len(ordinary)
    ordinary.extend(position.get("candidates", ()))
    ordinary.sort(key=lambda r: (digest(r["route_id"]), r["route_id"]))
    sample = ordinary[:group["sample"]]
    if more:
        new = dict(high=high, after=[rows[-1]["created_at"], rows[-1]["route_id"]], through=low,
                   population=population, candidates=sample)
        sample = []
    else:
        new = dict(through=high)
    stats = dict(start=start, low=low, high=high, after=after, remaining=more, ordinary=population,
                 selected=len(sample), exceptions=len(packets), method="lowest route SHA256 per frozen window")
    return packets + sample, new, stats, gaps


def scan(c, host, group, position, now):
    if group["source"] == "activity":
        return activity(c, host, group, position, now)
    return memory(host, group, position)


async def inventory(store, host, cfg, now):
    out = {}
    for name, group in cfg["groups"].items():
        pos = {}
        count = size = missing = 0
        while True:
            if group["source"] == "activity":
                packets, pos, stats, gaps = await store.read_feature(
                    lambda c, g=group, p=pos: activity(c, host, g, p, now), slow=True)
            else:
                packets, pos, stats, gaps = await asyncio.to_thread(memory, host, group, pos, dry=True)
            count += len(packets)
            missing += len(gaps)
            size += sum(len(canonical(p).encode()) for p in packets)
            if not stats["remaining"]:
                break
        out[name] = dict(count=count, bytes=size, gaps=missing, batches=math.ceil(count / group["limit"]),
                         estimated_input=[math.ceil(size / 5), math.ceil(size / 2)],
                         assumption="2-5 bytes per token, evidence only", start=group["start"],
                         unexamined="before start", high=stats.get("head", stats.get("high")))
    return out
