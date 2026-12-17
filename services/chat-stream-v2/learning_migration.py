"""Switch the producer under the existing SQLite writer. Leave the legacy cursor, schedule and packets intact."""
import json

import guidance_cursor as legacy
import thread_tags
from guidance_cursor import many, one, stamp
from guidance_selector import canonical
from learning_config import exact, fingerprint, prose, require
from learning_loops import history, issue, scope
from learning_readers import allowed, memory_packet


def last(c):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_transition'").fetchone():
        return None
    return one(c, "SELECT ticket,id,phase FROM learning_transition ORDER BY rowid DESC LIMIT 1")


def producer(c):
    row = last(c)
    return row["id"] if row and row["phase"] == "cutover" else None


def fence(c, epoch=None):
    row = last(c)
    require(not row or row["phase"] == "rollback" and epoch == row["ticket"], "use_learning_or_refresh_epoch")


def snapshot(c, host, p):
    from fleet_checks import Anchors
    anchors = Anchors()
    anchor = anchors.load().get("guidance")
    require(not anchors.error, "anchor")
    reconcile = p["reconciliation"]
    exact(reconcile, "first_week", "receipts", "hold", "desk_generation")
    for k in ("first_week", "receipts", "hold"):
        prose(reconcile[k], 240)
    require(host["desk"](c) == reconcile["desk_generation"], "desk_moved")
    # No raw evidence or publication bodies in the approval message.
    batches = many(c, """SELECT batch_id,from_sha,to_sha,state,attempt,parts,covered_parts,packet_sha,review
                          FROM v2_guidance_batch ORDER BY seq""")
    gaps = many(c, "SELECT * FROM v2_guidance_gap ORDER BY gap_id")
    notices = many(c, """SELECT n.notice_id,n.attempts,n.delivered_at,n.terminal_at,n.lease_owner,n.lease_until,
                    t.created_at AS receipt FROM v2_outbound_notices n LEFT JOIN v2_tell_deliveries t USING(tell_id)
                    WHERE n.kind='guidance_batch' OR (n.kind='learning_due' AND json_extract(n.metadata,'$.id')=?)
                    ORDER BY n.notice_id""", (p["id"],))
    require(not any(n["lease_owner"] or (n["attempts"] or n["receipt"]) and not
                    (n["delivered_at"] or n["terminal_at"]) for n in notices), "uncertain_send")
    attempts = many(c, """SELECT a.attempt,a.receipt,a.state,a.finished FROM learning_attempt a
                      JOIN learning_run USING(run) WHERE id=? ORDER BY a.attempt""", (p["id"],))
    require(all(a["finished"] for a in attempts), "reconcile_attempts")
    decisions = many(c, """SELECT d.* FROM v2_retro_decision d JOIN v2_retro_proposal USING(proposal_id)
                     JOIN v2_retro_report USING(report_id) WHERE conversation_id=? ORDER BY decision_id""", (host["stream"],))
    covered = many(c, "SELECT evidence,reviewed FROM learning_evidence WHERE id=? ORDER BY evidence", (p["id"],))
    return dict(cursor=legacy.cursor(c), settings=thread_tags.check_settings(c, "guidance"), anchor=anchor,
                previous=last(c), batches=len(batches), gaps=len(gaps), decisions=len(decisions),
                pending=[b["batch_id"] for b in batches if b["state"] != "reviewed"],
                proof=fingerprint([batches, gaps, notices, attempts, decisions, covered]))


def transition(c, host, p, ticket, now):
    from learning_scheduler import store_run
    ident = p["id"]
    require(c.in_transaction and canonical(snapshot(c, host, p)) == canonical(p["legacy"]), "snapshot_changed")
    config = p["config"]
    changes = [(k, g) for k, g in config["groups"].items() if g["source"] == "changes"]
    require(len(changes) == 1, "migration_group")
    name, group = changes[0]
    if p["action"] == "rollback":
        require(producer(c) == ident, "not_producer")
        saved = json.loads(one(c, "SELECT snapshot FROM learning_transition ORDER BY rowid DESC LIMIT 1")["snapshot"])
        require(all(saved[k] == p["legacy"][k] for k in ("cursor", "settings", "anchor")), "legacy_moved")
        require(not one(c, """SELECT 1 FROM learning_loop l JOIN learning_revision r USING(id,revision)
            WHERE l.id!=? AND state='enabled' AND EXISTS (SELECT 1 FROM json_each(r.config,'$.groups')
            WHERE json_extract(value,'$.source')='changes')""", (ident,)), "other_producer")
        # Never replay a partially consumed part as new legacy work.
        for bid in saved["pending"]:
            parts = legacy.load_packet(c, bid)["parts"]
            covered = []
            for i, part in enumerate(parts, 1):
                ids = {r["rev_id"] for case in part for r in case["revisions"]}
                seen = {e for e in ids if reviewed(c, e)}
                require(not seen or seen == ids, "partial_part")
                if seen:
                    covered.append(i)
            if covered:
                legacy.record_review(c, bid, status="reviewed", covered_parts=covered, now=now, _reconcile=True)
            else:
                c.execute("UPDATE v2_guidance_batch SET state='failed' WHERE batch_id=?", (bid,))
        c.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='rollback'
            WHERE kind='learning_due' AND json_extract(metadata,'$.id')=? AND delivered_at IS NULL AND terminal_at IS NULL""",
                  (stamp(now), ident))
        hold = "rollback reconciliation"
    else:
        require(not producer(c), "already_migrated")
        legacy.withdraw_queued(c, "learning_cutover", now)
        batches = many(c, "SELECT * FROM v2_guidance_batch ORDER BY seq")
        counts = {}
        for batch in batches:
            bid = batch["batch_id"]
            packet = legacy.load_packet(c, bid)
            require(packet["batch_id"] == bid and len(packet["parts"]) == batch["parts"], "packet")
            covered = json.loads(batch["covered_parts"])
            counts[bid] = []
            for index, part in enumerate(packet["parts"], 1):
                packets, gaps = [], []
                for case in part:
                    for rev in case["revisions"]:
                        if not allowed(case["path"], group["filters"]):
                            gaps.append([bid, index, rev["rev_id"], "excluded"])
                            continue
                        item = memory_packet(case["path"], case["section"], rev, case["adjacent"], group["filters"], ())
                        item.update(legacy_batch=bid, part=index, case=case["case_id"])
                        packets.append(item)
                counts[bid].append(len(part))
                meta = dict(scope=scope(group), batch=bid, part=index, covered=index in covered, ranges=packet["ranges"])
                store_run(c, ident, p["revision"], p["generation"] + 1, now,
                          {name: (group, packets, meta, gaps, now + 86400)}, covered=index in covered)
        for gap in many(c, "SELECT * FROM v2_guidance_gap WHERE state!='closed'"):
            issue(c, ident, None, now, "legacy gap " + gap["gap_id"], "Recover and explicitly review the original revisions")
        history(c, ident, now, ticket, "import", dict(parts=counts, obligations=p["reconciliation"]))
        # Keep the group's declared lower bound for newly admitted paths. Overlap deduplicates by revision.
        hold = "migration reconciliation"
    c.execute("INSERT INTO learning_transition VALUES(?,?,?,?,?)", (ticket, ident, p["action"], canonical(p["legacy"]), now))
    return hold


def reviewed(c, revision):
    return one(c, """SELECT 1 FROM learning_evidence e JOIN learning_transition m USING(id)
                     WHERE e.source='changes' AND e.evidence=? AND e.reviewed IS NOT NULL""", ("changes:" + revision,))


def remaining(c, cases):
    if not last(c):
        return cases
    out = []
    for case in cases:
        revs = [r for r in case["revisions"] if not reviewed(c, r["rev_id"])]
        if revs:
            out.append(dict(case, revisions=revs, before=revs[0]["before"], after=revs[-1]["after"]))
    return out
