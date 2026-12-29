"""Thread ownership and publication receipts for explicit follow-ups.

The existing owed item is the only source for state, label and next due time.
All changes run inside the same writer transaction as the visible message.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re

import assistant_owed as owed
import owed_links

SWITCH = "PENTACLE_THREAD_PROMISES_ENABLED"
LEGACY_FIELDS = frozenset(owed.FIELDS)
FIELDS = LEGACY_FIELDS | {"updates", "expected_revision", "owes_candidates", "shipment_reports"}
# Recognize removed fields so a mixed-version raw request receives a private refusal.
RETIRED_FIELDS = frozenset({"result_for"})
REQUEST_FIELDS = FIELDS | RETIRED_FIELDS
RECEIPT = ("owed_id", "closed_owed_ids", "next_check_in", "revision")


def enabled():
    return os.environ.get(SWITCH, "").lower() in {"1", "yes", "true", "on"}


def cutover(conn, stream):
    return conn.execute("SELECT * FROM v2_promise_cutovers WHERE stream_id=?", (stream,)).fetchone()


def writer_settings(conn):
    # Both paths share one activation. A direct final may be legal during a pause,
    # but it cannot promise a proactive follow-up that the desk cannot publish.
    import thread_tags as tags
    return all(name in tags.DEFAULTS and tags.setting(conn, name) == "on"
               for name in ("assistant.home.protection", "thread.append.v2.enabled", "thread.legacy.cutoff"))


def ready(conn, stream, store):
    receipt = cutover(conn, stream)
    if (not receipt or not writer_settings(conn) or not store
            or not store._strict_publication_state_conn(conn, stream)["enabled"]):
        return False
    identity = json.loads(receipt["receipt"])["home_thread_id"]
    return bool(identity and home(conn, stream, identity) == identity)


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_promise_ingress(
        tell_id TEXT PRIMARY KEY, recipient TEXT NOT NULL, generation TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_promise_cutovers(
        stream_id TEXT PRIMARY KEY, digest TEXT NOT NULL, mapping TEXT NOT NULL,
        receipt TEXT NOT NULL, actor TEXT NOT NULL, generation TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_promise_threads(
        owed_id TEXT PRIMARY KEY REFERENCES v2_assistant_owed(owed_id),
        thread_id TEXT NOT NULL, home INTEGER NOT NULL, revision INTEGER NOT NULL,
        opening_event INTEGER NOT NULL, original_due TEXT, current_key TEXT NOT NULL,
        candidates TEXT NOT NULL DEFAULT '{}')""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_promise_thread ON v2_promise_threads(thread_id,home)")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_promise_actions(
        stream_id TEXT NOT NULL, publication_key TEXT NOT NULL, thread_id TEXT NOT NULL,
        intent TEXT NOT NULL, receipt TEXT NOT NULL, evidence TEXT NOT NULL,
        actor TEXT NOT NULL, generation TEXT NOT NULL, event_id INTEGER NOT NULL,
        PRIMARY KEY(stream_id,publication_key))""")


def home(conn, stream, physical, reply_ids=()):
    # A route grouping or caller-supplied tag is never proof of a private home.
    try:
        from thread_home import publication_home
    except ImportError:
        return None
    return publication_home(conn, stream, physical, reply_to_ids=reply_ids)


def operator_home(conn, composite, auth):
    try:
        from thread_home import verified_home
    except ImportError:
        return None
    ledger = getattr(composite, "thread_ledger", None)
    return verified_home(conn, ledger, composite.config.stream_id, auth) if ledger else None


@dataclass(frozen=True)
class RegisteredRecord:
    """Registered Chat posts use the thread history without writing to a seat stream."""
    composite: str
    thread: str

    @property
    def stream(self):
        return "thread:" + self.thread

    def birth(self, conn, stream):
        row = conn.execute("""SELECT e.created_at FROM v2_thread_events e
            JOIN v2_threads t USING(thread_id) JOIN v2_thread_chats c USING(thread_id)
            WHERE t.stream_id=? AND e.thread_id=? AND e.operation='opened'""",
            (self.composite, self.thread)).fetchone()
        if not row or stream != self.stream:
            raise ValueError("thread_promise_unavailable")
        return row[0]


def destination(conn, ledger, identity, key):
    from thread_composite import ThreadSource

    registered = conn.execute("SELECT 1 FROM v2_thread_chats WHERE thread_id=?", (identity,)).fetchone()
    if registered:
        return RegisteredRecord(ledger.composite_stream, identity)
    return ThreadSource(ledger, identity, key)


def guard_close(conn, stream, thread):
    import home_results
    home_results.guard_close(conn, stream, thread)
    if conn.execute("""SELECT 1 FROM v2_promise_threads p JOIN v2_assistant_owed o USING(owed_id)
        WHERE p.thread_id=? AND o.stream_id=? AND o.state='open' LIMIT 1""", (thread, stream)).fetchone():
        raise ValueError("thread_promise_pending")


def to_desk(conn, stream, thread):
    """At a finish the desk keeps the promise: the same item, deadline and proof, now in its own home."""
    from thread_home import _owner

    home_thread = _owner(conn, stream)
    rows = conn.execute("""SELECT p.owed_id FROM v2_promise_threads p JOIN v2_assistant_owed o USING(owed_id)
        WHERE p.thread_id=? AND p.home=0 AND o.stream_id=? AND o.state='open'""", (thread, stream)).fetchall()
    for (owed,) in rows:
        if home_thread:
            conn.execute("UPDATE v2_promise_threads SET thread_id=?,home=1,revision=revision+1 WHERE owed_id=?",
                         (home_thread, owed))
        else:
            conn.execute("DELETE FROM v2_promise_threads WHERE owed_id=?", (owed,))
        # The reminder of the former lead says nothing to the desk.
        conn.execute("UPDATE v2_assistant_owed SET due_notice_at=NULL WHERE owed_id=?", (owed,))
    return [owed for owed, in rows]


def assignment(conn, thread):
    import thread_chat, thread_direct, thread_home, thread_leads, thread_registry
    if (not isinstance(thread, str) or thread_home.protected(conn, thread)
            or thread_registry.canonical_thread_id(conn, thread) != thread
            or thread_direct.audience(conn, thread) is not None):
        return None
    current = thread_leads.current_assignment(conn, thread, settling=True)
    if not current:
        return None
    actor, generation = current["stream_id"], current["generation"]
    row = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (thread,)).fetchone()
    if not row or not thread_chat.visible_seat(conn, row[0], {"stream_id": actor, "generation": generation}):
        return None
    return current


def handler(conn, actor, generation, thread):
    current = assignment(conn, thread)
    return bool(current and (current["stream_id"], current["generation"]) == (actor, generation))


def view(conn, stream, thread, now, *, private=False):
    rows = conn.execute("""SELECT o.owed_id,o.label,o.due_at,p.revision,o.opened_by,p.current_key,
        o.due_at<=? AS overdue FROM v2_promise_threads p JOIN v2_assistant_owed o USING(owed_id)
        WHERE o.stream_id=? AND p.thread_id=? AND p.home=? AND o.state='open'
        ORDER BY o.due_at,o.owed_id""", (now, stream, thread, int(private)))
    return [dict(r, overdue=bool(r["overdue"])) for r in rows]


def binding(conn, oid):
    if not isinstance(oid, str):
        return None
    return conn.execute("SELECT * FROM v2_promise_threads WHERE owed_id=?", (oid,)).fetchone()


def desk_visible(conn, actor, generation):
    from store_assistant_binding import _seat_conn
    from thread_leads import seat_active

    seat = _seat_conn(conn, actor or "")
    return bool(seat and (seat.get("visibility") or "default") in ("default", "visible")
                and seat_active(conn, actor, generation))


def _authorize(conn, stream, thread, private, actor, generation, desk_binding):
    if private:
        seat = desk_binding(conn)
        if (not thread or (seat.get("stream_id"), seat.get("generation")) != (actor, generation)
                or not desk_visible(conn, actor, generation)):
            raise ValueError("thread_promise_unavailable")
    else:
        import thread_registry
        import thread_tags as tags

        thread_registry.require_enabled(conn)
        row = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, thread)).fetchone()
        if (not row or row["state"] != "open" or tags.setting(conn, tags.LEAD_PUBLISH_MODE) != "reply"
                or not handler(conn, actor, generation, thread)):
            raise ValueError("thread_promise_unavailable")


def _check(conn, stream, thread, private, oid, revision):
    row = conn.execute("""SELECT o.*,p.revision,p.opening_event
        FROM v2_promise_threads p JOIN v2_assistant_owed o USING(owed_id)
        WHERE o.stream_id=? AND p.thread_id=? AND p.home=? AND o.owed_id=? AND o.state='open'""",
                       (stream, thread, int(private), oid)).fetchone()
    if not row:
        raise ValueError("thread_promise_unavailable")
    if type(revision) is not int or revision != row["revision"]:
        raise ValueError("thread_promise_revision_conflict")
    return row


def checkin(value, now):
    """Only an explicit offset or a positive duration resolves a promise."""
    if not isinstance(value, str) or value.endswith("-00:00") or not re.fullmatch(
            r"\+[0-9]{1,10}[mhd]|[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
            r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value):
        raise ValueError("assistant_owed_due_invalid")
    try:
        return owed.due(value, now)
    except OverflowError as exc:
        raise ValueError("assistant_owed_due_invalid") from exc


def fields(args):
    return {name: args[name] for name in REQUEST_FIELDS if name in args}


def requested(args):
    return bool(flags := fields(args)) and flags != {"owes": "none"}


def reject_combined(flags, payload, *, private, key):
    if (RETIRED_FIELDS.intersection(flags) or str(key or "").startswith(("household-due:", "loop-review:"))
            or payload.get("dispatch_id")
            or payload.get("reply_to_message_id") or payload.get("reply_to_message_ids")
            or payload.get("reply_to_question_id") or payload.get("response_state") == "acknowledged"
            or payload.get("publish_kind") != "prose"
            or private and payload.get("note_type") != "result"):
        raise ValueError("thread_promise_direct_required")


def prepare(conn, stream, key, payload, event, flags, actor, generation, *, store, desk_binding=None):
    """Resolve the direct action inside the same transaction as its publication."""
    if not requested(flags or {}):
        return payload, event, None
    private = desk_binding is not None
    if not enabled():
        if cutover(conn, stream):
            raise ValueError("thread_promises_paused")
        if not private or flags.keys() - LEGACY_FIELDS:
            raise ValueError("thread_promises_disabled")
        return payload, event, None
    if private and (not store or not store._strict_publication_state_conn(conn, stream)["enabled"]):
        raise ValueError("thread_promise_cutover_required")
    reject_combined(flags, payload, private=private, key=key)
    thread = payload.get("thread_id")
    if private:
        thread = home(conn, stream, thread)
    _authorize(conn, stream, thread, private, actor, generation, desk_binding)
    if not ready(conn, stream, store):
        raise ValueError("thread_promise_cutover_required")

    opening = flags.get("owes") not in (None, "none")
    update = flags.get("updates")
    closes = flags.get("closes", [])
    for field in ("owes_candidates", "shipment_reports"):
        if field not in flags:
            continue
        pairs = flags[field]
        if (not isinstance(pairs, dict) or not pairs or any(
                not isinstance(k, str) or not isinstance(v, str) or not v.strip()
                or v.strip() != v or len(v) > 512 for k, v in pairs.items())):
            raise ValueError("assistant_owed_publication_invalid")
    if (not isinstance(closes, list) or len(closes) > 1 or any(not isinstance(i, str) or not i for i in closes)
            or "updates" in flags and (not isinstance(update, str) or not update)
            or sum((opening, bool(update), bool(closes))) != 1
            or not opening and any(k in flags for k in ("owes_lane", "owes_spec", "owes_kind", "owes_shipped", "owes_candidates"))
            or "shipment_reports" in flags and not closes
            or opening and "expected_revision" in flags or closes and "owes_due" in flags
            or not payload.get("message", "").strip()):
        raise ValueError("assistant_owed_publication_invalid")
    oid = update or (closes[0] if closes else None)
    if private and oid and payload.get("ref") != "owed:" + oid:
        raise ValueError("thread_promise_unavailable")
    digest = hashlib.sha256(json.dumps(flags, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    prior = conn.execute("SELECT * FROM v2_promise_actions WHERE stream_id=? AND publication_key=?",
                         (stream, key)).fetchone()
    receipt = None
    if prior:
        if (digest, thread, actor, generation) != (prior["intent"], prior["thread_id"], prior["actor"], prior["generation"]):
            raise ValueError("assistant_publish_conflict")
        receipt = json.loads(prior["receipt"])
        when = receipt.get("next_check_in")
    else:
        when = checkin(flags.get("owes_due"), owed.stamp()) if opening or update else None
        if oid:
            _check(conn, stream, thread, private, oid, flags.get("expected_revision"))
    if when:
        text = payload["message"] + "\n\nNext update by " + when
        payload = dict(payload, message=text)
        event = dict(event, text=text)
    if oid:
        text = payload["message"] + "\n\n" + ("Update for " if update else "Delivered ") + oid
        payload = dict(payload, message=text)
        event = dict(event, text=text)
    return payload, event, (thread, private, digest, when, receipt)


def commit(conn, stored, action, flags, actor, generation, *, owner=None):
    """Apply the receipt and obligation once, in the publication transaction."""
    thread, private, digest, when, prior = action
    if stored["duplicate"]:
        if prior is None:
            raise ValueError("assistant_publish_conflict")
        stored.update(prior)
        return
    if prior is not None:
        raise ValueError("assistant_publish_conflict")
    stream, key, now = owner or stored["stream_id"], stored["publication_key"], stored["created_at"]
    event = stored["event_id"]
    update = flags.get("updates")
    closes = flags.get("closes", [])
    receipt = {"closed_owed_ids": closes}
    proof = {}
    if not private:
        proof["admission"] = dict(stream=stored["stream_id"], digest=stored["payload_digest"],
                                  audience="ordinary")
    if when:
        owed.due(when, now)
        if update:
            from thread_promise_notices import retire_unclaimed
            oid = update
            retire_unclaimed(conn, stream, oid, flags["expected_revision"], now)
            conn.execute("UPDATE v2_assistant_owed SET due_at=?,due_notice_at=NULL WHERE owed_id=?", (when, oid))
            conn.execute("UPDATE v2_promise_threads SET revision=revision+1, current_key=? WHERE owed_id=?", (key, oid))
        else:
            spec, shipped = flags.get("owes_spec"), flags.get("owes_shipped")
            classification = flags.get("owes_kind")
            if (spec or shipped or classification) and not owed_links.enabled():
                raise ValueError("assistant_owed_work_unmet")
            if classification == "work" and not (spec or shipped):
                raise ValueError("assistant_owed_work_unmet")
            if owed_links.enabled() and not (spec or shipped or classification):
                classification = "message"
            args = {"label": flags["owes"], "due": when, "spec_id": spec,
                    "lane_id": flags.get("owes_lane"), "shipped_spec_id": shipped,
                    "commitment": classification, "publication_key": key}
            item = owed.open_item(conn, stream, args, actor, generation, now, opened_by=key,
                                  threaded=True, source_stream=stored["stream_id"])
            oid = item["owed_id"]
            candidates = flags.get("owes_candidates", {})
            shipped = {r["spec_id"] for r in owed_links.links(conn, oid) if r["requirement"] == "shipped"}
            if candidates.keys() != shipped or flags.get("owes_shipped") and not shipped:
                raise ValueError("assistant_owed_work_unmet")
            conn.execute("""INSERT INTO v2_promise_threads
                (owed_id,thread_id,home,revision,opening_event,original_due,current_key,candidates)
                VALUES(?,?,?,1,?,?,?,?)""", (oid, thread, int(private), event, when, key, json.dumps(candidates)))
        receipt.update(owed_id=oid, next_check_in=when, revision=binding(conn, oid)["revision"])
    if closes:
        oid = closes[0]
        row = binding(conn, oid)
        if event <= row["opening_event"]:
            raise ValueError("assistant_owed_evidence_invalid")
        proof["delivery"] = delivery_proof(conn, oid, owed.instant(now), flags.get("shipment_reports", {}))
        owed.close_item(conn, stream, oid, "delivered", key, None, now, direct_result=True,
                        evidence_stream=stored["stream_id"])
    conn.execute("INSERT INTO v2_promise_actions VALUES(?,?,?,?,?,?,?,?,?)",
                 (stream, key, thread, digest, json.dumps(receipt), json.dumps(proof), actor, generation, event))
    stored.update(receipt)


def _shipment(conn, link, cutoff, report, candidate):
    import release_accountability as releases

    spec = link["spec_id"]
    if not report or not candidate:
        raise ValueError("assistant_owed_work_unmet")
    row = conn.execute("""SELECT * FROM v2_release_outcomes
        WHERE report_id=? AND spec_id=? AND outcome='deployed' AND accepted_at>? AND accepted_at<=?""",
        (report, spec, owed.instant(link["created_at"]).timestamp(), cutoff.timestamp())).fetchone()
    if not row or releases._withdrawn(conn, report, spec):
        raise ValueError("assistant_owed_work_unmet")
    try:
        entry = releases._entry(json.loads(row["entry_json"]))
    except (releases.ReportStatusRefusal, ValueError, TypeError) as exc:
        raise ValueError("assistant_owed_work_unmet") from exc
    if (entry["spec_id"], entry["outcome"], entry["candidate"]) != (spec, "deployed", candidate):
        raise ValueError("assistant_owed_work_unmet")
    return dict(row)


def delivery_proof(conn, oid, cutoff, reports):
    links = owed_links.links(conn, oid)
    work = owed_links.work_row(conn, oid)
    if work and work["commitment"] == "work" and not links:
        raise ValueError("assistant_owed_work_unmet")
    candidates = json.loads(binding(conn, oid)["candidates"])
    shipped = {r["spec_id"] for r in links if r["requirement"] == "shipped"}
    if reports.keys() != shipped or candidates.keys() != shipped:
        raise ValueError("assistant_owed_work_unmet")
    if not links:
        return []
    observed, members = owed_links.observations(conn, [r["spec_id"] for r in links])
    revision = conn.execute("SELECT count(*) FROM v2_assistant_owed_link_events WHERE owed_id=?", (oid,)).fetchone()[0]
    proof = []
    for link in links:
        spec = link["spec_id"]
        member = members.get(spec, {})
        observation = member.get("observation") or {}
        at = observation.get("observed_at")
        if (not at or owed.instant(at) > cutoff or owed.instant(link["created_at"]) > cutoff
                or owed_links.outcome(link, member, observed, spec in shipped) != "met"):
            raise ValueError("assistant_owed_work_unmet")
        entry = {"link": link, "link_revision": revision, "observation": observation, "status": member.get("status")}
        if spec in shipped:
            entry["deployment"] = _shipment(conn, link, cutoff, reports[spec], candidates[spec])
        proof.append(entry)
    return proof


def record_receipts(conn, stream, thread):
    """Supplement a verified native Chat with its own thread-only promise receipts."""
    import thread_direct
    import thread_home

    if thread_home.protected(conn, thread) or thread_direct.audience(conn, thread) is not None:
        return []
    physical = "thread:" + thread
    rows = conn.execute("""SELECT a.publication_key,a.actor,a.generation,a.evidence,
                                  p.created_at,p.canonical_payload_json,p.payload_digest
        FROM v2_promise_actions a JOIN v2_assistant_composite_publications p
        ON p.publication_key=a.publication_key AND p.event_id=a.event_id AND p.stream_id=?
        JOIN v2_thread_tags t ON t.subject_kind='publication' AND t.subject_stream=p.stream_id
          AND t.subject_id=p.publication_key AND t.target_kind='thread'
          AND t.target_id=a.thread_id AND t.retired_at IS NULL
        WHERE a.stream_id=? AND a.thread_id=? AND p.merged_into_event_id IS NULL
          AND p.dispatch_id='' AND p.publish_kind='prose' ORDER BY a.event_id""", (physical, stream, thread))
    receipts = []
    for row in rows:
        raw = row["canonical_payload_json"]
        digest = hashlib.sha256(raw.encode()).hexdigest()
        payload = json.loads(raw)
        admission = json.loads(row["evidence"]).get("admission")
        if (row["publication_key"].startswith("thread-post:" + thread + ":")
                and digest == row["payload_digest"]
                and admission == dict(stream=physical, digest=digest, audience="ordinary")
                and payload.get("thread_id") == thread and payload.get("composite_stream_id") == physical
                and payload.get("published_by") == dict(stream_id=row["actor"], generation=row["generation"])):
            receipts.append(dict(thread_id=thread, publication_key=row["publication_key"],
                                 author=row["actor"], timestamp=row["created_at"], text=payload["message"]))
    return receipts


def checkins(conn, composite, auth, args):
    """Read only marker state for one operator history. Never expose home IDs to Threads."""
    import thread_direct
    thread_direct.operator(auth)
    stream = composite.config.stream_id
    owner = operator_home(conn, composite, auth)
    thread = args.get("thread_id")
    if not owner or bool(thread) == bool(args.get("home_stream_id")):
        raise ValueError("thread_promise_unavailable")
    if thread:
        import thread_registry
        thread_registry.require_enabled(conn)
        if (not isinstance(thread, str) or thread == owner or thread_direct.audience(conn, thread)
                or not conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, thread)).fetchone()):
            raise ValueError("thread_promise_unavailable")
    elif args["home_stream_id"] != stream:
        raise ValueError("thread_promise_unavailable")
    now = composite.owed.stamp()
    rows = view(conn, stream, thread or owner, now, private=not thread)
    return {"as_of": now, "checkins": [
        {"publication_key": p["current_key"], "due_at": p["due_at"], "overdue": p["overdue"]}
        for p in rows]}
