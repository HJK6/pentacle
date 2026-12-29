"""Generation-owned subscriptions; all mutations use the Store SQLite worker.

The existing outbox remains the only delivery state machine. Facts associate
subscriptions with immutable notice identities, including legacy report/death
notices whose payloads must never be rewritten by a later subscriber.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone

from message_envelopes import build_message_envelope, build_notice_body
from store_routing import _insert_outbound_notice_conn


WATCH_WAKE_DDL = (
    """CREATE TABLE IF NOT EXISTS v2_watch_wake (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT NOT NULL,
        owner_generation TEXT NOT NULL, child TEXT, child_generation TEXT,
        request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
        data TEXT NOT NULL, UNIQUE(owner, owner_generation, request_id))""",
    """CREATE TABLE IF NOT EXISTS v2_watch_facts (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, owner_generation TEXT NOT NULL,
        child TEXT, child_generation TEXT, kind TEXT NOT NULL, source TEXT NOT NULL,
        notice_id TEXT NOT NULL, trigger_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS v2_watch_active ON v2_watch_wake(state, owner, child)",
    """CREATE TABLE IF NOT EXISTS v2_watch_pairs (
        child TEXT PRIMARY KEY, child_generation TEXT NOT NULL,
        parent TEXT, parent_generation TEXT, epoch INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS v2_watch_cancellations (
        owner TEXT NOT NULL, owner_generation TEXT NOT NULL, request_id TEXT NOT NULL,
        kind TEXT NOT NULL, target TEXT NOT NULL, PRIMARY KEY(owner, owner_generation, request_id))""",
    """CREATE TABLE IF NOT EXISTS v2_fleet_seat_idle (
        stream_id TEXT NOT NULL, generation TEXT NOT NULL, idle_since REAL,
        last_activity REAL, last_working_at REAL, working INTEGER,
        PRIMARY KEY(stream_id, generation))""",
    """CREATE TABLE IF NOT EXISTS v2_fleet_lane_state (
        root TEXT NOT NULL, root_generation TEXT NOT NULL,
        lane TEXT NOT NULL, lane_generation TEXT NOT NULL,
        episode INTEGER NOT NULL, fired INTEGER NOT NULL,
        PRIMARY KEY(root, root_generation, lane, lane_generation))""",
    """CREATE TABLE IF NOT EXISTS v2_fleet_digest_state (
        root TEXT NOT NULL, root_generation TEXT NOT NULL,
        next_due REAL NOT NULL, last_hash TEXT, sequence INTEGER NOT NULL,
        PRIMARY KEY(root, root_generation))""",
    """CREATE TABLE IF NOT EXISTS v2_fleet_switch_state (
        kind TEXT PRIMARY KEY, enabled INTEGER NOT NULL, epoch INTEGER NOT NULL)""",
)
WATCH_LOOKUP_INDEX_DDL = (
    # Start retirement from pending notices and look up all facts for each one.
    "CREATE INDEX IF NOT EXISTS v2_watch_facts_notice ON v2_watch_facts(notice_id)",
    # Coalescing needs the earliest fact for this owner and child generation.
    "CREATE INDEX IF NOT EXISTS v2_watch_facts_by_trigger ON v2_watch_facts "
    "(owner, owner_generation, child, child_generation, kind, trigger_at)",
)
D2_KINDS = ("watch", "wake", "wake_urgent")
log = logging.getLogger("chat_streamd_v2.watch_wake")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _id(*values):
    return "d2:" + hashlib.sha256(_json(values).encode()).hexdigest()


def _stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z")


def _session(conn, sid):
    host, _, name = str(sid or "").partition(":")
    row = conn.execute("""SELECT s.*, g.generation AS session_generation FROM sessions s
        JOIN v2_session_generations g USING(host, session_name)
        WHERE s.host=? AND s.session_name=?""", (host, name)).fetchone()
    return dict(row) if row else None


def _live(conn, sid, generation):
    from store_host_transfer import authority_state
    if authority_state(conn, sid, generation):
        return None
    row = _session(conn, sid)
    return row if row and row["status"] == "open" and row["session_generation"] == generation else None


def _decode(row):
    data = json.loads(row["data"])
    due = []
    if row["state"] == "active":
        if row["kind"] == "wake":
            due.append(data["due_at"])
        else:
            for trigger in data["triggers"]:
                if trigger in data["consumed"]:
                    continue
                if trigger == "idle" and data["idle_since"] is not None:
                    due.append(data["idle_since"] + 900)
                elif trigger.startswith("quiet="):
                    due.append(data["quiet_since"] + int(trigger.split("=")[1]) * 60)
    return {**data, "next_due_at": _stamp(min(due)) if due else None,
            **{k: row[k] for k in ("id", "kind", "state", "owner_generation", "child_generation")}}


def _save(conn, row, data, state=None):
    conn.execute("UPDATE v2_watch_wake SET data=?, state=? WHERE id=?",
                 (_json(data), state or row["state"], row["id"]))


def _consume(conn, row, trigger, notice_id, episode):
    data = json.loads(row["data"])
    data["consumed"][trigger] = {"notice_id": notice_id, "episode": episode}
    data["notice_id"] = notice_id
    finished = all(t in data["consumed"] for t in data["triggers"])
    state = "consumed" if finished and not data["repeat"] else "active"
    if trigger == "end":
        state = "consumed"
        data["retired_reason"] = "terminal_end"
    _save(conn, row, data, state)


def _fact(conn, *, owner, owner_generation, child, child_generation, kind, source, notice_id, now):
    key = _id(owner, owner_generation, child, child_generation, kind, source)
    conn.execute("INSERT OR IGNORE INTO v2_watch_facts VALUES (?,?,?,?,?,?,?,?,?)",
        (key, owner, owner_generation, child, child_generation, kind, str(source), notice_id, now))
    return key


def _fact_notice(conn, owner, owner_generation, child, child_generation, kind, source=None):
    sql = """SELECT n.* FROM v2_watch_facts f JOIN v2_outbound_notices n USING(notice_id)
        WHERE f.owner=? AND f.owner_generation=? AND f.child IS ? AND f.child_generation IS ? AND f.kind=?"""
    args = [owner, owner_generation, child, child_generation, kind]
    if source is not None:
        sql += " AND f.source=?"
        args.append(str(source))
    row = conn.execute(sql + " ORDER BY f.trigger_at LIMIT 1", args).fetchone()
    return {**dict(row), "created": False} if row else None


def coalesce_notice_conn(conn, notice, report=None, *, enrich_report=True):
    """Insert/find and consume in one caller-owned transaction, even on replay."""
    if report:
        prior = conn.execute("SELECT body FROM v2_outbound_notices WHERE notice_id=?", (notice["notice_id"],)).fetchone()
        if prior is not None:
            # Optional cached facts can advance after ingest. Replay retains the
            # first durable body; ordinary content and all routing identities
            # still pass the existing conflict check below.
            base = lambda body: body.split("\ndisposition_context=", 1)[0].split("\nowes_disposition_on_close=", 1)[0]
            if base(prior[0]) == base(notice["body"]):
                notice = {**notice, "body": prior[0]}
        elif enrich_report:
            notice = {**notice, "body": report_notice_body_conn(conn, report)}
    owner = notice["recipient_stream_id"]
    child = notice.get("source_stream_id")
    bound = conn.execute("SELECT 1 FROM v2_watch_facts WHERE notice_id=?", (notice["notice_id"],)).fetchone()
    if bound:
        return _insert_outbound_notice_conn(conn, **notice)
    parent_row, child_row = _session(conn, owner), _session(conn, child)
    trigger = None
    if report:
        trigger = {"done": "end", "aborted": "end", "error": "blocker"}.get(report.get("status"))
    elif notice["kind"] == "reconciler":
        trigger = "end"
    if not parent_row or not child_row or not trigger:
        return _insert_outbound_notice_conn(conn, **notice)
    owner_gen, child_gen = parent_row["session_generation"], child_row["session_generation"]
    if report and report.get("session_generation") not in (None, "", child_gen):
        # Old-generation replay may find its existing identity, but cannot bind
        # new subscriptions or address a replacement parent.
        prior = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (notice["notice_id"],)).fetchone()
        if prior:
            return {**dict(prior), "created": False}
        result = _insert_outbound_notice_conn(conn, **notice)
        conn.execute("UPDATE v2_outbound_notices SET terminal_at=?, terminal_reason=? WHERE notice_id=?",
                     (_stamp(time.time()), "stale_report_generation", result["notice_id"]))
        return result
    rows = conn.execute("""SELECT * FROM v2_watch_wake WHERE kind='watch'
        AND owner=? AND owner_generation=? AND child=? AND child_generation=?""",
        (owner, owner_gen, child, child_gen)).fetchall()
    prior = _fact_notice(conn, owner, owner_gen, child, child_gen, "end") if trigger == "end" else None
    if prior is not None:
        # A prior terminal event already fired this generation's end
        # subscriptions and owns the generation-level "end" fact. For a report
        # notice, a DISTINCT later terminal report (different report_id; one
        # seat can file terminal reports for more than one commission) still
        # needs its own child_report_ready durably enqueued for the parent, or
        # the parent never learns the later report landed (bug: msg 2026091348
        # / d04e7964 on 2026-09-13). Same-report replay is already idempotent
        # via the notice_id bound check above, so reaching here for a report is
        # a genuinely new notice: enqueue it without re-firing subscriptions or
        # adding a duplicate "end" fact (a fact-less report notice stays valid
        # and deliverable — watch_notice_valid over zero facts is True).
        # Reconciler close/death notices keep the one-per-generation suppression
        # so a close after a terminal report does not double-notify the parent.
        if report:
            return _insert_outbound_notice_conn(conn, **notice)
        return prior
    result = _insert_outbound_notice_conn(conn, **notice)
    source = str((report or {}).get("report_id") or notice.get("episode_id") or notice["notice_id"])
    _fact(conn, owner=owner, owner_generation=owner_gen, child=child, child_generation=child_gen,
          kind=trigger, source=source, notice_id=result["notice_id"], now=(report or {}).get("created_at") or time.time())
    for row in rows:
        data = json.loads(row["data"])
        if row["state"] != "active" or trigger not in data["triggers"] or trigger in data["consumed"]:
            continue
        if report and int(report.get("ledger_row_id") or 0) <= data["watermark"]:
            continue
        _consume(conn, row, trigger, result["notice_id"], source)
    return result


def report_notice_body_conn(conn, report):
    """Enrich before construction, without leaving the caller's transaction."""
    from ledger import child_report_ready_tell_id
    validation = report.get("qa_attestation_validation")
    fields = dict(
        notice_id=child_report_ready_tell_id(report["report_id"]),
        report_id=report["report_id"],
        ledger_row_id=report["ledger_row_id"],
        child_stream_id=report["from_stream_id"],
        msg_id=report["msg_id"],
        status=report["status"],
        summary=report.get("summary"),
        qa_attestation_state=validation.get("state") if isinstance(validation, dict) else None,
        qa_attestation_reasons=validation.get("reasons") if isinstance(validation, dict) else None,
        effective_model=report.get("effective_model"),
        effective_effort=report.get("effective_effort"),
    )
    try:
        from work_owed import owes_on_close_conn
        fields["owes_disposition_on_close"] = owes_on_close_conn(
            conn, str(report.get("from_stream_id") or ""), report.get("session_generation"))
    except Exception:
        # Enrichment must not lose an ingested report or assert a false clear.
        fields["owes_disposition_on_close"] = True
        log.exception("subsystem=report_context action=owed_quality_unknown")
    try:
        from work_unattended import report_disposition_context_conn
        context = report_disposition_context_conn(conn, report)
        return build_message_envelope("child_report_ready", **fields, disposition_context=context)
    except Exception:  # Optional computation/rendering must never roll back the report.
        logging.getLogger(__name__).exception("subsystem=report_context bug_ref=unattended_work action=degrade")
    return build_message_envelope("child_report_ready", **fields)


def report_watch_conn(conn, report):
    """Accepted-report hook; called after D1's append, before the shared commit."""
    owner, child = report.get("to_stream_id"), report["from_stream_id"]
    if report["status"] == "progress":
        if not owner:
            return False
        rows = conn.execute("""SELECT * FROM v2_watch_wake WHERE owner=? AND child=?
            AND child_generation=? AND state='active' AND kind='watch'""",
            (owner, child, report["session_generation"])).fetchall()
        for row in rows:
            data = json.loads(row["data"])
            if data["repeat"] and report["ledger_row_id"] > data.get("progress_watermark", data["watermark"]):
                data["consumed"].pop("blocker", None)
                data["progress_watermark"] = report["ledger_row_id"]
                _save(conn, row, data)
        return False
    if report["status"] not in {"done", "aborted", "error"}:
        return False
    from ledger import child_report_ready_tell_id
    from thread_delivery_cutover import report as route_report

    nid = child_report_ready_tell_id(report["report_id"])
    chosen = route_report(conn, report, nid)
    if chosen["decision"] is None:
        return False
    owner, generation = chosen["decision"]["seat"]
    metadata = {"report_id": report["report_id"], "ledger_row_id": report["ledger_row_id"],
                "msg_id": report["msg_id"], "root_generation": generation,
                "thread_subject": ["report", child, report["report_id"]]}
    body = report_notice_body_conn(conn, report)
    result = coalesce_notice_conn(conn, dict(notice_id=nid, tell_id=nid, kind="thread_delivery",
        dedupe_key=f"report:{report['report_id']}", recipient_stream_id=owner, source_stream_id=child,
        body=body, metadata=metadata), report, enrich_report=False)
    if result.get("created"):
        # Mutable dispatch state stays outside the immutable insertion digest.
        # Never infer non-input for a legacy notice from a missing receipt.
        conn.execute("UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.report_input','unreserved') "
                     "WHERE notice_id=?", (nid,))
    return result.get("created", False)


def _register_conn(conn, kind, owner, generation, payload, now, *, default=False):
    if not _live(conn, owner, generation):
        raise ValueError("stale_generation")
    request = str(payload.get("request_id") or "")
    if not request:
        raise ValueError("request_id_required")
    fingerprint = _json({"kind": kind, **payload})
    if conn.execute("SELECT 1 FROM v2_watch_cancellations WHERE owner=? AND owner_generation=? AND request_id=?",
                    (owner, generation, request)).fetchone():
        raise ValueError("request_conflict")
    prior = conn.execute("SELECT * FROM v2_watch_wake WHERE owner=? AND owner_generation=? AND request_id=?",
                         (owner, generation, request)).fetchone()
    if prior:
        if prior["fingerprint"] != fingerprint:
            raise ValueError("request_conflict")
        return _decode(prior)
    child = payload.get("child_stream_id") if kind == "watch" else None
    child_row = _session(conn, child) if child else None
    if kind == "watch" and (not child_row or child_row["status"] != "open" or child_row["parent_stream_id"] != owner):
        raise ValueError("not_direct_child")
    child_generation = child_row["session_generation"] if child_row else None
    key = _id(kind, owner, generation, request)
    if "delay_seconds" in payload:
        payload = {**payload, "due_at": now + payload["delay_seconds"]}
    if kind == "wake" and payload["due_at"] <= now:
        raise ValueError("time_not_future")
    data = {**payload, "registered_at": now, "default": default, "consumed": {},
            "triggers": payload.get("triggers", ["wake"]), "repeat": payload.get("repeat", False),
            "last_activity": None, "quiet_since": now, "idle_since": None, "working": None,
            "watermark": conn.execute("SELECT COALESCE(MAX(ledger_row_id),0) FROM v2_reports").fetchone()[0]}
    conn.execute("INSERT INTO v2_watch_wake VALUES (?,?,?,?,?,?,?,?,?,?)",
        (key, kind, owner, generation, child, child_generation, request, fingerprint, "active", _json(data)))
    return _decode(conn.execute("SELECT * FROM v2_watch_wake WHERE id=?", (key,)).fetchone())


def install_default_conn(conn, child_sid, now):
    child = _session(conn, child_sid)
    if not child or not _live(conn, child_sid, child["session_generation"]):
        return
    parent = _session(conn, child.get("parent_stream_id"))
    parent_gen = parent["session_generation"] if parent and parent["status"] == "open" else None
    binding = (child["session_generation"], child.get("parent_stream_id"), parent_gen)
    prior = conn.execute("SELECT * FROM v2_watch_pairs WHERE child=?", (child_sid,)).fetchone()
    epoch = prior["epoch"] if prior else 0
    if not prior or tuple(prior[k] for k in ("child_generation", "parent", "parent_generation")) != binding:
        epoch += 1
        conn.execute("INSERT OR REPLACE INTO v2_watch_pairs VALUES (?,?,?,?,?)", (child_sid, *binding, epoch))
    if child.get("no_watch"):
        return
    if not parent or not _live(conn, child["parent_stream_id"], parent["session_generation"]):
        return
    defaults = conn.execute("SELECT data FROM v2_watch_wake WHERE kind='watch' AND state='active' "
                            "AND owner=? AND owner_generation=? AND child=? AND child_generation=?",
                            (child["parent_stream_id"], parent["session_generation"], child_sid, child["session_generation"])).fetchall()
    if any(json.loads(row["data"]).get("default") for row in defaults):
        return
    _register_conn(conn, "watch", child["parent_stream_id"], parent["session_generation"],
        {"request_id": "default:" + _id(child_sid, child["session_generation"], epoch),
         "child_stream_id": child_sid, "triggers": ["end", "blocker", "idle"], "repeat": True}, now, default=True)


def lifecycle_watch_conn(conn, now):
    """Retire replaced owners/targets; close's terminal fact precedes retirement."""
    from work_owed import reconcile_dispositions_conn
    reconcile_dispositions_conn(conn, now)
    rows = conn.execute("SELECT * FROM v2_watch_wake WHERE state='active'").fetchall()
    for row in rows:
        owner = _live(conn, row["owner"], row["owner_generation"])
        child = _session(conn, row["child"]) if row["child"] else None
        target_valid = not row["child"] or bool(child and child["session_generation"] == row["child_generation"]
                                                and child["parent_stream_id"] == row["owner"])
        closed = bool(child and child["status"] == "closed")
        if owner and target_valid and closed and child.get("close_kind") != "account_control":
            data = json.loads(row["data"])
            if "end" in data["triggers"] and "end" not in data["consumed"]:
                nid = _id("end", row["owner_generation"], row["child_generation"])
                coalesce_notice_conn(conn, dict(notice_id=nid, tell_id=nid, kind="reconciler",
                    dedupe_key=nid, recipient_stream_id=row["owner"], source_stream_id=row["child"],
                    episode_id=nid, body=build_message_envelope(
                        "child_session_closed", notice_id=nid, child_stream_id=row["child"],
                    )))
        if not owner or not target_valid or closed:
            conn.execute("UPDATE v2_watch_wake SET state='cancelled' WHERE id=? AND state='active'", (row["id"],))
    # Check consumed work too: a fired wake still belongs to its old generation.
    for fact in conn.execute("""SELECT f.* FROM v2_watch_facts f JOIN v2_outbound_notices n USING(notice_id)
                              WHERE n.delivered_at IS NULL AND n.terminal_at IS NULL""").fetchall():
        if not _notice_valid_conn(conn, fact):
            conn.execute("UPDATE v2_outbound_notices SET terminal_at=?, terminal_reason=? WHERE notice_id=?",
                         (_stamp(now), "watch_lifecycle_retired", fact["notice_id"]))


def _notice_valid_conn(conn, fact):
    if not _live(conn, fact["owner"], fact["owner_generation"]):
        return False
    # Accepted reports and confirmed death describe a completed child episode.
    # Reopening/reparenting the child cannot retract its notice to the same parent.
    if not fact["child"] or fact["kind"] in {"end", "blocker"}:
        return True
    child = _session(conn, fact["child"])
    if not child or child["session_generation"] != fact["child_generation"]:
        return False
    return child["status"] == "open" and child["parent_stream_id"] == fact["owner"]


# Fired kinds no desk retargets. Their fact authorizes only the custody it names:
# a handoff can move the subscription and leave an attempted notice on the source.
_FACT_ADDRESSED = frozenset({"watch", "wake", "wake_urgent", "wake_missed", "reconciler"})


def _fact_names_recipient(notice, fact):
    if notice is None or notice["kind"] not in _FACT_ADDRESSED:
        return True
    generation = json.loads(notice["metadata"] or "{}").get("owner_generation")
    return fact["owner"] == notice["recipient_stream_id"] and generation in (None, fact["owner_generation"])


class AmbiguousWatchRequest(ValueError):
    code = "ambiguous_watch_request"


def _watch_requests(conn, owner, generation):
    """Registration and cancellation share one replay namespace."""
    rows = conn.execute("""
        SELECT request_id, id, child, child_generation, 'register' AS operation
        FROM v2_watch_wake WHERE owner=? AND owner_generation=?
        UNION ALL
        SELECT c.request_id, w.id, w.child, w.child_generation, 'cancel'
        FROM v2_watch_cancellations c LEFT JOIN v2_watch_wake w
          ON w.id=c.target AND w.owner=c.owner AND w.owner_generation=c.owner_generation AND w.kind=c.kind
        WHERE c.owner=? AND c.owner_generation=?""", (owner, generation) * 2)
    by_key = {}
    for row in rows:
        key = row["request_id"]
        if not key or not row["id"] or key in by_key:
            raise AmbiguousWatchRequest("ambiguous_watch_request")
        by_key[key] = row
    return by_key


class WatchCollision(ValueError):
    code = "watch_request_conflict"


def prepare_inherited_watch_requests(conn, source, generation, target, target_generation,
                                     child=None, *, check_only=False):
    """Preserve stable ids. Only incoming collisions get a fresh replay key."""
    incoming = _watch_requests(conn, source, generation)
    existing = _watch_requests(conn, target, target_generation)
    occupied = incoming.keys() | existing.keys()
    changed = []
    for old, row in incoming.items():
        if old not in existing or (child and (row["child"], row["child_generation"]) != tuple(child)):
            continue
        if check_only:
            raise WatchCollision("watch_request_conflict")
        key = uuid.uuid4().hex
        if key in occupied:
            raise AmbiguousWatchRequest("ambiguous_watch_request")
        occupied.add(key)
        if row["operation"] == "register":
            registration = conn.execute("SELECT fingerprint,data FROM v2_watch_wake WHERE id=?",
                                        (row["id"],)).fetchone()
            fingerprint, data = map(json.loads, registration)
            if fingerprint["request_id"] != old or data["request_id"] != old:
                raise AmbiguousWatchRequest("ambiguous_watch_request")
            fingerprint["request_id"] = data["request_id"] = key
            conn.execute("UPDATE v2_watch_wake SET request_id=?, fingerprint=?, data=? WHERE id=?",
                         (key, _json(fingerprint), _json(data), row["id"]))
        else:
            conn.execute("UPDATE v2_watch_cancellations SET request_id=? "
                         "WHERE owner=? AND owner_generation=? AND request_id=?",
                         (key, source, generation, old))
        changed.append({"id": row["id"], "operation": row["operation"],
                        "old_request_id": old, "request_id": key})
    return changed


def move_watch_custody_conn(conn, source, generation, target, target_generation, *, child=None,
                            defer_notices=False):
    """Move an open owner's exact-generation custody in one transaction.

    `defer_notices` (explicit handoff) moves only the subscription records; the
    handoff custody writer alone decides whether each fired notice follows."""
    prior = _session(conn, source)
    if not prior or prior["status"] != "open" or prior["session_generation"] != generation:
        return 0  # Closed-owner recovery retains its manual restore path.
    if not _live(conn, target, target_generation):
        raise ValueError("stale_generation")
    prepare_inherited_watch_requests(conn, source, generation, target, target_generation,
                                     child, check_only=True)
    from work_owed import move_disposition_custody_conn
    move_disposition_custody_conn(conn, source, generation, target, target_generation, child=child)
    where = "owner=? AND owner_generation=?"
    args = (source, generation)
    child_where = " AND child=? AND child_generation=?" if child else ""
    child_args = tuple(child) if child else ()
    watches = conn.execute("SELECT id FROM v2_watch_wake WHERE " + where + child_where,
                           args + child_args).fetchall()
    facts = conn.execute("SELECT notice_id FROM v2_watch_facts WHERE " + where + child_where,
                         args + child_args).fetchall()
    for table in ("v2_watch_wake", "v2_watch_facts"):
        conn.execute(f"UPDATE {table} SET owner=?,owner_generation=? WHERE " + where + child_where,
                     (target, target_generation) + args + child_args)
    if child:
        conn.execute("UPDATE v2_watch_pairs SET parent=?,parent_generation=? "
                     "WHERE parent=? AND parent_generation=? AND child=? AND child_generation=?",
                     (target, target_generation) + args + child_args)
        for watch in watches:
            conn.execute("UPDATE v2_watch_cancellations SET owner=?,owner_generation=? WHERE "
                         + where + " AND target=?", (target, target_generation) + args + (watch["id"],))
    else:
        conn.execute("UPDATE v2_watch_cancellations SET owner=?,owner_generation=? WHERE " + where,
                     (target, target_generation) + args)
    if defer_notices:
        return len(watches)
    # Fired facts also carry undelivered notices. Keep their immutable ids/body,
    # and project only recipient custody and its generation-bound digest.
    from store_routing import _outbound_notice_digest
    for fact in facts:
        notice = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=? "
                              "AND recipient_stream_id=? AND delivered_at IS NULL AND terminal_at IS NULL",
                              (fact["notice_id"], source)).fetchone()
        if not notice:
            continue
        metadata = json.loads(notice["metadata"] or "{}")
        if metadata.get("owner_generation") not in (None, generation):
            continue
        if metadata.get("owner_generation") == generation:
            metadata["owner_generation"] = target_generation
        if (notice["kind"] == "thread_delivery" and metadata.get("report_id")
                and metadata.get("root_generation") == generation):
            from parent_report_notice import input_pending
            if input_pending(notice, metadata) or conn.execute(
                    "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (notice["tell_id"],)).fetchone():
                continue
            metadata["root_generation"] = target_generation
        encoded = _json(metadata)
        digest = _outbound_notice_digest(notice["kind"], notice["dedupe_key"], target, notice["tell_id"],
            notice["body"], encoded, notice["source_stream_id"] or "", notice["episode_id"] or "")
        conn.execute("UPDATE v2_outbound_notices SET recipient_stream_id=?,metadata=?,payload_digest=? WHERE notice_id=?",
                     (target, encoded, digest, notice["notice_id"]))
    return len(watches)


class _WatchWakeStoreMixin:
    async def prepare_handoff_watches(self, source, generation, target, target_generation, *, record=None):
        # Re-keying and persisting the mapping form one commit. A lost
        # receipt comparison rolls the entire change back.
        def op(conn):
            with conn:
                if not _live(conn, source, generation) or not _live(conn, target, target_generation):
                    raise ValueError("stale_generation")
                changed = prepare_inherited_watch_requests(
                    conn, source, generation, target, target_generation, check_only=record is None)
                if changed:
                    return record(conn, changed)
        return await self.submit(op)

    async def transfer_watch_custody(self, source, generation, target, target_generation, *, defer_notices=False):
        def op(conn):
            with conn:
                return move_watch_custody_conn(conn, source, generation, target, target_generation,
                                               defer_notices=defer_notices)
        return await self.submit(op)

    async def register_watch_wake(self, kind, owner, generation, payload, *, now=None):
        def op(conn):
            with conn:
                return _register_conn(conn, kind, owner, generation, payload, time.time() if now is None else now)
        return await self.submit(op)

    async def list_watch_wake(self, kind, owner, generation):
        def op(conn):
            if not _live(conn, owner, generation):
                raise ValueError("stale_generation")
            cancelled = {}
            for row in conn.execute("SELECT target,request_id FROM v2_watch_cancellations "
                                    "WHERE kind=? AND owner=? AND owner_generation=? ORDER BY rowid",
                                    (kind, owner, generation)):
                cancelled.setdefault(row["target"], []).append(row["request_id"])
            rows = conn.execute("SELECT * FROM v2_watch_wake WHERE kind=? AND owner=? AND owner_generation=? ORDER BY rowid",
                                (kind, owner, generation))
            return [{**_decode(row), **({"cancellation_request_ids": cancelled[row["id"]]}
                                        if row["id"] in cancelled else {})} for row in rows]
        return await self.submit(op)

    async def cancel_watch_wake(self, kind, owner, generation, key, *, request_id=None):
        def op(conn):
            with conn:
                if not _live(conn, owner, generation):
                    raise ValueError("stale_generation")
                if request_id:
                    registered = conn.execute("SELECT 1 FROM v2_watch_wake WHERE owner=? AND owner_generation=? AND request_id=?",
                                              (owner, generation, request_id)).fetchone()
                    prior = conn.execute("SELECT * FROM v2_watch_cancellations WHERE owner=? AND owner_generation=? AND request_id=?",
                                         (owner, generation, request_id)).fetchone()
                    if registered or (prior and (prior["kind"] != kind or prior["target"] != key)):
                        raise ValueError("request_conflict")
                row = conn.execute("SELECT * FROM v2_watch_wake WHERE id=?", (key,)).fetchone()
                if not row or row["kind"] != kind or row["owner"] != owner or row["owner_generation"] != generation:
                    raise ValueError("not_owner")
                if row["state"] == "active":
                    conn.execute("UPDATE v2_watch_wake SET state='cancelled' WHERE id=?", (key,))
                if request_id:
                    conn.execute("INSERT OR IGNORE INTO v2_watch_cancellations VALUES (?,?,?,?,?)",
                                 (owner, generation, request_id, kind, key))
                return {"id": key}
        return await self.submit(op)

    async def watch_notice_valid(self, notice_id):
        def op(conn):
            notice = conn.execute("SELECT kind, recipient_stream_id, metadata FROM v2_outbound_notices "
                                  "WHERE notice_id=?", (notice_id,)).fetchone()
            facts = conn.execute("SELECT * FROM v2_watch_facts WHERE notice_id=?", (notice_id,)).fetchall()
            return all(_notice_valid_conn(conn, f) and _fact_names_recipient(notice, f) for f in facts)
        return await self.submit(op)

    async def wakes_due(self, *, now=None):
        """Whether `evaluate_watch_wake(wakes_only=True)` would fire a wake now."""
        stamp = time.time() if now is None else now
        def due(conn):
            return bool(_due_wakes_conn(conn, stamp))
        return await self.read_feature(due)

    async def evaluate_watch_wake(self, observations, *, now=None, root_binding=None, wakes_only=False):
        """`wakes_only` fires due wakes and leaves watches, fleet notices and retirement to the full pass."""
        stamp = time.time() if now is None else now
        def op(conn):
            with conn:
                if wakes_only:
                    return sum(_evaluate_conn(conn, row, {}, stamp) for row in _due_wakes_conn(conn, stamp))
                lifecycle_watch_conn(conn, stamp)
                for row in conn.execute("SELECT host, session_name FROM sessions WHERE status='open'").fetchall():
                    install_default_conn(conn, f"{row['host']}:{row['session_name']}", stamp)
                count = 0
                for row in conn.execute("SELECT * FROM v2_watch_wake WHERE state='active'").fetchall():
                    count += _evaluate_conn(conn, row, observations.get(row["child"], {}), stamp)
                # Fleet notices are advisory; their failure must not roll back
                # wakes and watches (2026-10-02: a null lane ETA stalled wakes ~19h).
                conn.execute("SAVEPOINT fleet_eval")
                try:
                    count += _evaluate_fleet_conn(conn, observations, root_binding, stamp)
                except Exception:
                    conn.execute("ROLLBACK TO fleet_eval")
                    log.exception("fleet evaluation failed; wakes and watches still committed")
                finally:
                    conn.execute("RELEASE fleet_eval")
                return count
        return await self.submit(op)

    async def missed_wake_alarm(self, *, now=None, grace_s=300):
        """Alert each owner once whose wake is still unfired `grace_s` after due."""
        stamp = time.time() if now is None else now
        def op(conn):
            with conn:
                count = 0
                for row in conn.execute("SELECT * FROM v2_watch_wake WHERE kind='wake' AND state='active'").fetchall():
                    data = json.loads(row["data"])
                    if data["due_at"] > stamp - grace_s or not _live(conn, row["owner"], row["owner_generation"]):
                        continue
                    nid = _id("wake_missed", row["id"])
                    if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (nid,)).fetchone():
                        continue
                    body = build_notice_body(nid, (
                        f"Missed wake: due {_stamp(data['due_at'])} has not fired after "
                        f"{int((stamp - data['due_at']) // 60)} min (daemon scheduler fault; tell the "
                        f"fleet infra owner). Note: {data.get('note') or 'resume your work'}."))
                    _insert_outbound_notice_conn(conn, notice_id=nid, tell_id=nid, kind="wake_missed", dedupe_key=nid,
                        recipient_stream_id=row["owner"], source_stream_id=None, episode_id=row["id"],
                        body=body, created_at=_stamp(time.time()),
                        metadata={"wake_id": row["id"], "due_at": data["due_at"],
                                  "owner_generation": row["owner_generation"]})
                    _fact(conn, owner=row["owner"], owner_generation=row["owner_generation"], child=None,
                          child_generation=None, kind="wake_missed", source=row["id"], notice_id=nid, now=stamp)
                    log.warning("ALERT wake_missed %s", {"wake_id": row["id"], "owner": row["owner"],
                                                         "due_at": data["due_at"], "late_s": int(stamp - data["due_at"])})
                    count += 1
                return count
        return await self.submit(op)

    async def cancel_watch_wake_for_rollback(self, *, now=None):
        def op(conn):
            with conn:
                work = conn.execute("UPDATE v2_watch_wake SET state='cancelled' WHERE state!='cancelled'").rowcount
                notices = conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?, terminal_reason='d2_rollback'
                    WHERE kind IN ('watch','wake','wake_urgent','wake_missed') AND delivered_at IS NULL AND terminal_at IS NULL""",
                    (_stamp(time.time() if now is None else now),)).rowcount
                return {"cancelled_work": work, "terminal_notices": notices}
        return await self.submit(op)


def _due_wakes_conn(conn, now):
    """Active wakes that are due and whose owner generation is still live."""
    rows = conn.execute("SELECT * FROM v2_watch_wake WHERE kind='wake' AND state='active'").fetchall()
    return [row for row in rows if json.loads(row["data"])["due_at"] <= now
            and _live(conn, row["owner"], row["owner_generation"])]


def _evaluate_conn(conn, row, observation, now):
    data = json.loads(row["data"])
    due = []
    if row["kind"] == "wake":
        if data["due_at"] <= now:
            due.append(("wake", data["due_at"], row["id"]))
    else:
        valid_observation = observation.get("session_generation") == row["child_generation"]
        activity = observation.get("genuine_activity_at")
        valid_activity = (valid_observation and observation.get("genuine_activity_generation") == row["child_generation"]
                          and isinstance(activity, (float, int)) and not isinstance(activity, bool) and math.isfinite(activity) and 0 < activity <= now)
        advanced = valid_activity and activity > (data["last_activity"] or data["registered_at"])
        working = observation.get("working") if valid_observation else None
        working_at = observation.get("watch_working_at")
        short_turn = (valid_observation and isinstance(working_at, (float, int)) and math.isfinite(working_at)
                      and (data.get("last_working_at") or data["registered_at"]) < working_at <= now)
        if short_turn:
            data["last_working_at"] = working_at
            data["idle_since"] = None
        working_transition = short_turn or (working is True and data["working"] is not True)
        if advanced:
            data["last_activity"] = activity
            data["quiet_since"] = max(data["registered_at"], activity)
        if working is True:
            data["idle_since"] = None
        elif working is False and (advanced or data["idle_since"] is None):
            data["idle_since"] = max(data["registered_at"], activity) if advanced else now
        if working is not None:
            data["working"] = working
        if data["repeat"]:
            for trigger in list(data["consumed"]):
                if trigger == "end":
                    continue
                if advanced or (trigger == "idle" and working_transition):
                    del data["consumed"][trigger]
        for trigger in data["triggers"]:
            if trigger in data["consumed"]:
                continue
            if trigger == "idle" and data["idle_since"] is not None and working is False:
                baseline, threshold = data["idle_since"], 900
                ready = now > baseline + threshold
            elif trigger.startswith("quiet="):
                baseline, threshold = data["quiet_since"], int(trigger.split("=")[1]) * 60
                ready = now >= baseline + threshold
            else:
                continue
            if ready:
                due.append((trigger, baseline + threshold, _json([float(baseline), float(threshold)])))
        _save(conn, row, data)
    count = 0
    for trigger, trigger_at, episode in due:
        fact_kind = "wake" if trigger == "wake" else "inactivity"
        nid = _id(row["owner"], row["owner_generation"], row["child"], row["child_generation"], fact_kind, episode)
        prior = _fact_notice(conn, row["owner"], row["owner_generation"], row["child"], row["child_generation"], fact_kind, episode)
        if prior is None:
            kind = ("wake_urgent" if data.get("urgent") else "wake") if trigger == "wake" else "watch"
            if trigger == "wake":
                body = build_notice_body(
                    nid, f"Timed wake: {data.get('note') or 'resume your work'}.",
                )
            else:
                body = build_message_envelope(
                    "child_inactivity_threshold",
                    notice_id=nid,
                    child_stream_id=row["child"],
                    trigger_at=_stamp(trigger_at),
                )
            _insert_outbound_notice_conn(conn, notice_id=nid, tell_id=nid, kind=kind, dedupe_key=nid,
                recipient_stream_id=row["owner"], source_stream_id=row["child"], episode_id=episode,
                body=body, created_at=_stamp(time.time()),
                metadata={"trigger_at": trigger_at, "owner_generation": row["owner_generation"],
                          "child_generation": row["child_generation"]})
            _fact(conn, owner=row["owner"], owner_generation=row["owner_generation"], child=row["child"],
                  child_generation=row["child_generation"], kind=fact_kind, source=episode, notice_id=nid, now=trigger_at)
            count += 1
        row = conn.execute("SELECT * FROM v2_watch_wake WHERE id=?", (row["id"],)).fetchone()
        _consume(conn, row, trigger, nid, episode)
    return count


def _fleet_interval(name, default):
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(0, value)


def _fleet_busy(observation):
    """Seat busy for idle/digest purposes: the roster's `busy` (generating,
    provider-reported background work or a busy descendant), else `working`."""
    busy = observation.get("busy")
    return busy if busy in (True, False) else observation.get("working")


def _fleet_seat_idle(conn, sid, generation, observation, now):
    previous = conn.execute(
        "SELECT * FROM v2_fleet_seat_idle WHERE stream_id=? AND generation=?",
        (sid, generation),
    ).fetchone()
    valid = (observation.get("session_generation") == generation
             and observation.get("_fleet_observed", True) is True)
    working = _fleet_busy(observation) if valid else None
    if working not in (True, False):
        working = None
    activity = observation.get("genuine_activity_at")
    if not (valid and observation.get("genuine_activity_generation") == generation
            and isinstance(activity, (int, float)) and not isinstance(activity, bool)
            and math.isfinite(activity) and 0 < activity <= now):
        activity = None
    working_at = observation.get("watch_working_at")
    if not (valid and isinstance(working_at, (int, float)) and not isinstance(working_at, bool)
            and math.isfinite(working_at) and 0 < working_at <= now):
        working_at = None
    old_activity = previous["last_activity"] if previous else None
    old_working_at = previous["last_working_at"] if previous else None
    old_working = previous["working"] if previous else None
    changed = bool(previous and (
        (activity is not None and activity > (old_activity or 0))
        or (working_at is not None and working_at > (old_working_at or 0))
        or (working is not None and int(working) != old_working)
        or (working is None and old_working is not None)
    ))
    idle_since = previous["idle_since"] if previous and not changed else None
    if working is False and idle_since is None:
        idle_since = now
    if working is not False:
        idle_since = None
    conn.execute(
        """INSERT INTO v2_fleet_seat_idle
           (stream_id,generation,idle_since,last_activity,last_working_at,working)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(stream_id,generation) DO UPDATE SET
             idle_since=excluded.idle_since,last_activity=excluded.last_activity,
             last_working_at=excluded.last_working_at,working=excluded.working""",
        (sid, generation, idle_since,
         max(activity or 0, old_activity or 0) or None,
         max(working_at or 0, old_working_at or 0) or None,
         None if working is None else int(working)),
    )
    return idle_since, changed


def _fleet_overrun(card, now):
    try:
        start = datetime.fromisoformat(card["eta_set_at"].replace("Z", "+00:00")).timestamp()
        eta = datetime.fromisoformat(card["eta_at"].replace("Z", "+00:00")).timestamp()
        if eta <= start:
            return None
        return max(0.0, 100.0 * (now - eta) / (eta - start))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        # `status --eta none` stores both fields as null: no ETA, no overrun.
        return None


def _fleet_age(timestamp, now):
    if not isinstance(timestamp, str):
        return None
    try:
        return max(0, int(now - datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()))
    except (ValueError, OverflowError):
        return None


def _fleet_reports(conn, members):
    # Count by open seat and generation so closed seats never enter the result.
    return {
        sid: conn.execute(
            """SELECT count(*) FROM v2_reports
               WHERE from_stream_id=? AND session_generation=? AND status IN ('done','error','aborted')""",
            (sid, member["session_generation"]),
        ).fetchone()[0]
        for sid, member in members.items()
    }


def _fleet_members(children, lane_sid):
    found, stack = [], [lane_sid]
    seen = set()
    while stack:
        sid = stack.pop()
        if sid in seen:
            continue
        seen.add(sid)
        found.append(sid)
        stack.extend(children.get(sid, ()))
    return found


def _evaluate_fleet_conn(conn, observations, root_binding, now):
    idle_s = _fleet_interval("PENTACLE_TREE_IDLE_S", 1200)
    digest_s = _fleet_interval("PENTACLE_LANE_DIGEST_S", 1800)
    epochs = {}
    for kind, enabled in (("tree_idle", idle_s), ("lane_digest", digest_s)):
        previous = conn.execute("SELECT enabled,epoch FROM v2_fleet_switch_state WHERE kind=?", (kind,)).fetchone()
        epoch = (previous["epoch"] if previous else 0) + int(bool(previous and previous["enabled"] and not enabled))
        epochs[kind] = epoch
        conn.execute(
            """INSERT INTO v2_fleet_switch_state VALUES (?,?,?)
               ON CONFLICT(kind) DO UPDATE SET enabled=excluded.enabled,epoch=excluded.epoch""",
            (kind, int(bool(enabled)), epoch),
        )
        if enabled == 0:
            conn.execute(
                """UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='fleet_disabled'
                   WHERE kind=? AND delivered_at IS NULL AND terminal_at IS NULL""",
                (_stamp(now), kind),
            )
            if kind == "tree_idle":
                conn.execute("DELETE FROM v2_fleet_lane_state")
            else:
                conn.execute("DELETE FROM v2_fleet_digest_state")
    if (not isinstance(root_binding, (tuple, list)) or len(root_binding) != 2
            or not all(isinstance(value, str) and value for value in root_binding)):
        conn.execute("DELETE FROM v2_fleet_seat_idle")
        return 0
    root_sid, root_gen = root_binding
    rows = conn.execute(
        """SELECT s.*,g.generation AS session_generation FROM sessions s
           JOIN v2_session_generations g USING(host,session_name) WHERE s.status='open'"""
    ).fetchall()
    members = {f"{r['host']}:{r['session_name']}": dict(r) for r in rows}
    root = members.get(root_sid)
    root_live = observations.get(root_sid, {})
    if (root is None or root["session_generation"] != root_gen
            or root.get("offline_since_ts") or root.get("presumed_dead_at")
            or root.get("pane_status") != "pane_alive"
            or root_live.get("session_generation") != root_gen
            or root_live.get("online") is not True
            or root_live.get("pane_status") != "pane_alive"):
        # An unobserved root interval cannot certify continuous descendant idle.
        conn.execute("DELETE FROM v2_fleet_seat_idle")
        return 0
    from work_owed import disposition_root_conn
    disposition_root_conn(conn, (root_sid, root_gen), now)
    children = {}
    for sid, row in members.items():
        children.setdefault(row.get("parent_stream_id"), []).append(sid)
    lanes = sorted(children.get(root_sid, ()))
    report_counts = _fleet_reports(conn, members)
    seat_states = {}
    for lane_sid in lanes:
        for sid in _fleet_members(children, lane_sid):
            if sid not in seat_states:
                row = members[sid]
                seat_states[sid] = _fleet_seat_idle(
                    conn, sid, row["session_generation"], observations.get(sid, {}), now,
                )
    count = 0
    digest_lanes = []
    render_lanes = []
    for lane_sid in lanes:
        lane = members[lane_sid]
        subtree = _fleet_members(children, lane_sid)
        idle_baselines = [seat_states[sid][0] for sid in subtree]
        report_count = sum(report_counts[sid] for sid in subtree)
        card = json.loads(lane["status_card"]) if lane.get("status_card") else {}
        overrun = _fleet_overrun(card, now)
        observation = observations.get(lane_sid, {})
        working = (_fleet_busy(observation) if
                   observation.get("session_generation") == lane["session_generation"]
                   and observation.get("_fleet_observed", True) is True else None)
        facts = {
            "stream_id": lane_sid, "generation": lane["session_generation"],
            "title": lane.get("title"), "role": lane.get("role"),
            "status_updated_at": card.get("updated_at"),
            "open_descendants": len(subtree) - 1,
            "open_terminal_reports": report_count,
            "eta_at": card.get("eta_at"), "eta_set_at": card.get("eta_set_at"),
            "eta_overrun_50": overrun is not None and overrun >= 50.0,
        }
        digest_lanes.append(facts)
        render_lanes.append({
            **facts,
            "working": working if working in (True, False) else None,
            "status_age_s": _fleet_age(card.get("updated_at"), now),
            "idle_age_s": int(now - seat_states[lane_sid][0]) if seat_states[lane_sid][0] is not None else None,
            "eta_overrun_pct": round(overrun, 1) if overrun is not None else None,
        })
        if idle_s == 0 or lane.get("role") not in ("lead", "nexus"):
            continue
        prior = conn.execute(
            """SELECT episode,fired FROM v2_fleet_lane_state
               WHERE root=? AND root_generation=? AND lane=? AND lane_generation=?""",
            (root_sid, root_gen, lane_sid, lane["session_generation"]),
        ).fetchone()
        episode = (prior["episode"] if prior else 0) + int(bool(prior and any(seat_states[sid][1] for sid in subtree)))
        fired = int(prior["fired"]) if prior and episode == prior["episode"] else 0
        qualified = all(value is not None for value in idle_baselines) and now >= max(idle_baselines) + idle_s
        if qualified and not fired:
            nid = _id("tree_idle", epochs["tree_idle"], root_sid, root_gen,
                      lane_sid, lane["session_generation"], episode)
            body = build_message_envelope(
                "tree_idle", notice_id=nid, lane_stream_id=lane_sid,
                open_seats=len(subtree), oldest_idle_s=int(now - min(idle_baselines)),
                open_terminal_reports=report_count,
            )
            _insert_outbound_notice_conn(
                conn, notice_id=nid, tell_id=nid, kind="tree_idle", dedupe_key=nid,
                recipient_stream_id=root_sid, source_stream_id=lane_sid, episode_id=str(episode),
                body=body, created_at=_stamp(now),
                metadata={"root_generation": root_gen, "lane_generation": lane["session_generation"]},
            )
            fired = 1
            count += 1
        conn.execute(
            """INSERT INTO v2_fleet_lane_state VALUES (?,?,?,?,?,?)
               ON CONFLICT(root,root_generation,lane,lane_generation)
               DO UPDATE SET episode=excluded.episode,fired=excluded.fired""",
            (root_sid, root_gen, lane_sid, lane["session_generation"], episode, fired),
        )
    if digest_s == 0:
        return count
    state = conn.execute(
        "SELECT * FROM v2_fleet_digest_state WHERE root=? AND root_generation=?",
        (root_sid, root_gen),
    ).fetchone()
    if state is None:
        conn.execute("INSERT INTO v2_fleet_digest_state VALUES (?,?,?,?,?)",
                     (root_sid, root_gen, now + digest_s, None, 0))
        return count
    if now < state["next_due"]:
        return count
    from work_unattended import unattended_work_conn, unattended_signature
    from work_owed import owed_dispositions_conn
    from work_item_tracking import active
    sections = {}
    facts = {"lanes": digest_lanes}
    from lane_execution import lane_alerts
    alerts = lane_alerts(conn, observations)
    if alerts:
        sections["lane_alerts"] = facts["lane_alerts"] = alerts
    owes = False
    unattended = unattended_work_conn(conn, now=now)
    if active(conn):
        # Analysis custody is separate from in-progress hourly notices.
        for field in ("analysis_orphans", "analysis_stale"):
            if field in unattended:
                sections[field] = facts[field] = unattended[field]
    else:
        owed = owed_dispositions_conn(conn, now=now, root_binding=(root_sid, root_gen))
        # A shipped item under a valid expected wait wakes nobody; agent-orch work owed still lists it.
        owed = {**owed, "shipped_pending_closure": [item for item in owed["shipped_pending_closure"]
                                                    if not item.get("closure_held")]}
        facts.update(unattended_work=unattended_signature(unattended), owed_dispositions=owed)
        sections["unattended_work"] = {**{k: v for k, v in unattended.items() if k != "omitted"},
                                       "items": unattended["items"][:8]}
        sections["owed_dispositions"] = {**owed, "items": owed["items"][:8]}
        owes = bool(owed["total"] or owed["shipped_pending_closure"])
    facts = _json(facts)
    digest = hashlib.sha256(facts.encode()).hexdigest()
    sequence = state["sequence"]
    # Equality refers to the last durable enqueue, not provider delivery. A
    # pending row retains its retries; only a delivered row certifies silence.
    previous_id = _id("lane_digest", epochs["lane_digest"], root_sid, root_gen, sequence)
    previous = conn.execute(
        "SELECT delivered_at,terminal_at FROM v2_outbound_notices WHERE notice_id=?",
        (previous_id,),
    ).fetchone() if digest == state["last_hash"] else None
    recover = digest == state["last_hash"] and (
        previous is None or (previous["terminal_at"] and not previous["delivered_at"]))
    pending = conn.execute("SELECT 1 FROM v2_outbound_notices WHERE kind='lane_digest' "
        "AND recipient_stream_id=? AND delivered_at IS NULL AND terminal_at IS NULL "
        "AND json_extract(metadata,'$.root_generation')=? LIMIT 1", (root_sid, root_gen)).fetchone()
    if owes and pending:
        conn.execute("UPDATE v2_fleet_digest_state SET next_due=? WHERE root=? AND root_generation=?",
                     (now + digest_s, root_sid, root_gen))
        return count
    if digest != state["last_hash"] or recover or owes:
        sequence += 1
        nid = _id("lane_digest", epochs["lane_digest"], root_sid, root_gen, sequence)
        body = build_message_envelope(
            "lane_digest", notice_id=nid, lanes=render_lanes,
            **sections,
            evaluated_at=_stamp(now),
        )
        _insert_outbound_notice_conn(
            conn, notice_id=nid, tell_id=nid, kind="lane_digest", dedupe_key=nid,
            recipient_stream_id=root_sid, source_stream_id=None, episode_id=str(sequence),
            body=body, created_at=_stamp(now), metadata={"root_generation": root_gen},
        )
        count += 1
        logging.getLogger(__name__).info(
            "subsystem=fleet_digest bug_ref=fd_notice_trim action=enqueue recovery=%s notice_id=%s",
            bool(recover), nid,
        )
    conn.execute(
        "UPDATE v2_fleet_digest_state SET next_due=?,last_hash=?,sequence=? WHERE root=? AND root_generation=?",
        (now + digest_s, digest if digest != state["last_hash"] else state["last_hash"],
         sequence, root_sid, root_gen),
    )
    return count
