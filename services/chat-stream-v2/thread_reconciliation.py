"""Desk-only, receipt-preserving native reconciliation and downgrade journal."""

from collections import defaultdict
from hashlib import sha256
import json
import sqlite3

import store_routing as routing
import thread_chat
import thread_native as native
import thread_registry as registry
import thread_tags as tags
from thread_turn_boundary import _transcript

ACTION = "thread.reconcile-replies"


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_reply_journal (
        id INTEGER PRIMARY KEY, actor TEXT NOT NULL, generation TEXT NOT NULL, at TEXT NOT NULL,
        operation TEXT NOT NULL, before_json TEXT NOT NULL, after_hash TEXT NOT NULL, reversed_at TEXT)""")


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _digest(value):
    return sha256(_encode(value).encode()).hexdigest()


def _state(conn, stream, request):
    row = conn.execute("""SELECT * FROM v2_thread_filing_state WHERE source='reply'
        AND subject_stream=? AND subject_id=?""", (stream, request)).fetchone()
    return dict(row) if row else None


def _footprint(conn, before):
    stream = before["stream"]
    result = []
    for request in sorted(before["states"]):
        result.append(_state(conn, stream, request))
        result.append([tuple(r) for r in conn.execute("""SELECT * FROM v2_thread_tags WHERE
            subject_kind='direct_message' AND subject_stream=? AND subject_id=? ORDER BY id""", (stream, request))])
    if event := before.get("event"):
        subject = ("direct_reply", stream, str(event))
        for query, args in (
            ("SELECT * FROM v2_thread_native_finals WHERE event_id=?", (event,)),
            ("SELECT * FROM v2_thread_native_members WHERE event_id=? ORDER BY request_id", (event,)),
            (f"SELECT * FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH} ORDER BY id", subject),
            (f"SELECT * FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject),
        ):
            result.append([tuple(r) for r in conn.execute(query, args)])
    return _digest(result)


def _save(conn, desk, mode, before):
    return conn.execute("""INSERT INTO v2_thread_reply_journal
        (actor,generation,at,operation,before_json,after_hash) VALUES (?,?,?,?,?,?)""",
        (*desk, tags.timestamp(), mode, _encode(before), _footprint(conn, before))).lastrowid


def _reverse(conn, journal):
    before = json.loads(journal["before_json"])
    if journal["after_hash"] != _footprint(conn, before):
        return False
    stream = before["stream"]
    if event := before.get("event"):
        subject = ("direct_reply", stream, str(event))
        conn.execute("DELETE FROM v2_thread_native_members WHERE event_id=?", (event,))
        conn.execute("DELETE FROM v2_thread_native_finals WHERE event_id=?", (event,))
        if not before.get("preserved"):
            conn.execute(f"DELETE FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}", subject)
            conn.execute(f"DELETE FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject)
    for request, prior in before["states"].items():
        conn.execute("""UPDATE v2_thread_filing_state SET reply_state=? WHERE source='reply'
            AND subject_stream=? AND subject_id=?""", (prior, stream, request))
    conn.execute("UPDATE v2_thread_reply_journal SET reversed_at=? WHERE id=?", (tags.timestamp(), journal["id"]))
    return True


def _reviewed(conn, ledger, manifest):
    """The desk may explicitly bridge a turn or closed generation, never a transcript or audience."""
    stream, thread, generation, birth = (manifest[k] for k in ("stream", "thread", "generation", "birth"))
    prior = manifest.get("prior", [])
    if not isinstance(manifest["members"], list) or not isinstance(prior, list):
        raise ValueError("thread_reply_manifest_invalid")
    members = manifest["members"] + prior
    if (not 1 <= len(members) <= 100
            or len(set(m["request_id"] for m in members)) != len(members)):
        raise ValueError("thread_reply_manifest_invalid")
    chat = conn.execute(f"""SELECT c.* FROM {thread_chat.SERVED} c JOIN v2_threads t USING(thread_id)
        WHERE c.stream_id=? AND c.thread_id=? AND c.generation=? AND t.stream_id=?""",
        (stream, thread, generation, ledger.composite_stream)).fetchone()
    # Every member must still prove the assignment at its own first claim.
    if not chat or registry.canonical_thread_id(conn, thread) != thread:
        raise ValueError("thread_reply_manifest_scope")
    assignment = dict(stream_id=stream, thread_id=thread, generation=generation,
                      registration=chat["spawn_key"], parent=ledger.composite_stream)
    groups = defaultdict(dict)
    actors = set()
    events = {}
    for item in members:
        key, user, final = item["request_id"], item["user"], item["final"]
        receipts, source = native._proof(conn, stream, key)
        target = tags.bound_event(conn, final["id"])
        if (not source or not target or source["event_id"] != user["id"] or user["id"] >= final["id"]
                or final["id"] in manifest.get("excluded", ()) or target["stream_id"] != stream
                or source["session_created_at"] != birth or target["session_created_at"] != birth
                or not _transcript(source) or _transcript(source) != _transcript(target)
                or native.body_hash(source) != user["body_sha256"] or native.body_hash(target) != final["body_sha256"]
                or not tags.direct_reply_entry(target) or not any(r["receipt_rowid"] == item["receipt_row"]
                    and r["receipt_id"] == item["receipt_id"] and (tags.direct_receipt(r) or tags.proven_receipt(r))
                    for r in receipts)):
            raise ValueError("thread_reply_manifest_mismatch")
        revision = native._revision(conn, assignment, key, source, receipts, historical=True)
        if not revision or revision[0] != item["receipt_id"]:
            raise ValueError("thread_reply_manifest_mismatch")
        actors.add(revision[3])
        groups[final["id"]][key] = revision
        events[final["id"]] = target
    if len(actors) != 1:
        raise ValueError("thread_reply_manifest_scope")
    for event, revisions in groups.items():
        preserved = {r["request_id"] for r in prior if r["final"]["id"] == event}
        if preserved:
            if preserved == revisions.keys() and not conn.execute(
                    "SELECT 1 FROM v2_thread_native_finals WHERE event_id=?", (event,)).fetchone():
                proof = native.legacy_singleton(conn, thread, events[event])
                if not proof or proof[3] != revisions:
                    raise ValueError("thread_reply_manifest_invalid")
            _check_projection(conn, assignment, events[event], preserved)
        yield assignment, events[event], "reviewed:" + _digest(manifest), revisions, preserved


def _check_projection(conn, assignment, target, preserved, *, scope=None):
    """Never replace or broaden an existing projection, even on a reviewed repair."""
    stream, thread = assignment["stream_id"], assignment["thread_id"]
    entry = tags.direct_reply_entry(target)
    existing = conn.execute(f"SELECT * FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", entry.subject).fetchone()
    if (not existing or existing["source_missing"] or json.loads(existing["pointer_json"]) != entry.pointer
            or tags.live_tags(conn, entry.subject) != [("thread", thread)] or not conn.execute(
                f"SELECT 1 FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH} AND origin='default' AND retired_at IS NULL",
                entry.subject).fetchone()):
        raise ValueError("thread_reply_projection_conflict")
    for key in preserved:
        if (_state(conn, stream, key) or {}).get("reply_state") != "filed":
            raise ValueError("thread_reply_projection_conflict")
        _, source = native._proof(conn, stream, key, scope=scope)
        final = source and native.filing.first_native_final(conn, source, tags.archived_event_table(conn))
        if not final or final["event_id"] != target["event_id"]:
            raise ValueError("thread_reply_projection_conflict")


def _apply(conn, desk, assignment, target, selector, revisions, prior=()):
    stream = assignment["stream_id"]
    event = target["event_id"]
    previous = {r[0]: tuple(r[1:]) for r in conn.execute("""SELECT request_id,receipt_id,source_event,source_hash
        FROM v2_thread_native_members WHERE event_id=? AND stream=?""", (event, stream))}
    if previous:
        accepted = conn.execute("""SELECT 1 FROM v2_thread_native_finals
            WHERE event_id=? AND stream=? AND thread_id=? AND generation=? AND event_hash=?""",
            (event, stream, assignment["thread_id"], assignment["generation"], native.body_hash(target))).fetchone()
        if (accepted and previous == {key: tuple(r[:3]) for key, r in revisions.items()}
                and all((_state(conn, stream, k) or {}).get("reply_state") == "filed" for k in revisions)):
            return None
        raise ValueError("thread_reply_conflict")
    if not prior and native.has_projection(conn, stream, event):
        raise ValueError("thread_reply_conflict")
    states = {key: (_state(conn, stream, key) or {}).get("reply_state") for key in revisions}
    if not all(value in ({"filed"} if key in prior else {"waiting", "no_reply"}) for key, value in states.items()):
        raise ValueError("thread_reply_conflict")
    native.commit(conn, assignment, target, selector, revisions, prior)
    return _save(conn, desk, "repair", dict(stream=stream, event=event, states=states, preserved=sorted(prior)))


def _pending(conn, composite, cursor, limit):
    return conn.execute(f"""SELECT f.rowid AS cursor,f.* FROM v2_thread_filing_state f
        WHERE f.rowid>? AND source='reply' AND ({routing.DIRECT_PENDING} OR
            (f.reply_state='filed' AND NOT EXISTS (SELECT 1 FROM v2_thread_native_members m
                WHERE m.stream=f.subject_stream AND m.request_id=f.subject_id)))
        AND EXISTS(SELECT 1 FROM {thread_chat.SERVED} c JOIN v2_threads t USING(thread_id)
                   WHERE c.stream_id=f.subject_stream AND t.stream_id=?)
        AND NOT EXISTS(SELECT 1 FROM v2_thread_public_appends p WHERE p.lead_stream_id=f.subject_stream
                       AND p.request_id=f.subject_id) ORDER BY f.rowid LIMIT ?""", (cursor, composite, limit)).fetchall()


def _review_reference(conn, ledger, chat, key):
    """A transcript reference for inspection, never a proposed set of answers."""
    stream = chat["stream_id"]
    receipts, user = native._proof(conn, stream, key)
    final = user and native.filing.first_native_final(conn, user, tags.archived_event_table(conn))
    if not final:
        return None
    receipt = next((r for r in receipts if tags.proven_receipt(r)), None)
    if not receipt:
        return None
    scope = dict(stream=stream, thread=chat["thread_id"], generation=chat["generation"],
                 birth=user["session_created_at"])
    item = dict(request_id=key, receipt_row=receipt["receipt_rowid"], receipt_id=receipt["receipt_id"],
                user=dict(id=user["event_id"], body_sha256=native.body_hash(user)),
                final=dict(id=final["event_id"], body_sha256=native.body_hash(final)))
    # Reuse the same assignment, source, transcript and final checks as explicit review.
    # The desk must still choose the members, prior links and exclusions together.
    try:
        next(_reviewed(conn, ledger, dict(scope, members=[item])))
    except ValueError as exc:
        if str(exc) not in {"thread_reply_manifest_scope", "thread_reply_manifest_mismatch"}:
            raise
        return None
    return dict(scope, **item)


def blocking_native_ids(conn, composite, actor, sources):
    """Bounded diagnostics for an already refused, authorized desk finish."""
    from thread_home import VISIBLE_SUBJECT
    from thread_organization import VISIBLE_SOURCE

    rows = conn.execute(f"""SELECT t.target_id,e.subject_stream,e.subject_id
        FROM v2_thread_tags t JOIN v2_thread_entries e USING(subject_stream,subject_kind,subject_id)
        JOIN v2_thread_filing_state f ON f.source='reply' AND f.subject_stream=e.subject_stream
             AND f.subject_id=e.subject_id
        WHERE t.target_kind='thread' AND t.target_id IN (SELECT value FROM json_each(?))
          AND t.retired_at IS NULL AND t.origin='default' AND e.subject_kind='direct_message'
          AND {routing.DIRECT_PENDING} AND {VISIBLE_SOURCE} AND {VISIBLE_SUBJECT}
          AND NOT EXISTS (SELECT 1 FROM v2_thread_public_appends p WHERE p.lead_stream_id=f.subject_stream
                          AND p.request_id=f.subject_id)
        ORDER BY f.rowid LIMIT 20""", (_encode(sources), actor)).fetchall()
    ids = []
    for thread, stream, key in rows:
        receipts, user = native._proof(conn, stream, key)
        chat = user and native.admission(conn, stream, receipts)
        if (chat and chat["parent"] == composite and chat["thread_id"] == thread
                and native._revision(conn, chat, key, user, receipts, historical=True)
                and len(_encode(ids + [key])) <= 2048):
            ids.append(key)
    return ids


def needs_native_review(conn, ledger, thread, writer, current):
    """Only signal an earlier unresolved turn in the lead's own registered chat."""
    stream = writer["stream_id"]
    rows = conn.execute(f"""SELECT f.subject_id FROM v2_thread_filing_state f
        WHERE f.source='reply' AND f.subject_stream=? AND {routing.DIRECT_PENDING}
        AND f.subject_id NOT IN (SELECT value FROM json_each(?))
        AND NOT EXISTS (SELECT 1 FROM v2_thread_public_appends p WHERE p.lead_stream_id=f.subject_stream
                        AND p.request_id=f.subject_id)
        ORDER BY f.rowid LIMIT 100""", (stream, _encode(current))).fetchall()
    for key, in rows:
        chat = native.registration(conn, stream, tags.receipt_rows(conn, key, stream).fetchall())
        if (chat and chat["thread_id"] == thread and chat["generation"] == writer["generation"]
                and chat["parent"] == ledger.composite_stream and _review_reference(conn, ledger, chat, key)):
            return True
    return False


def request(conn, ledger, args, desk):
    mode, manifest = args.get("mode", "preview"), args.get("manifest")
    cursor, limit = args.get("cursor", 0), args.get("limit", 50)
    if (type(cursor) is not int or not 0 <= cursor < 2**63 or type(limit) is not int or not 1 <= limit <= 100
            or not isinstance(mode, str) or mode not in {"preview", "apply", "hold", "restore", "reverse"}
            or "manifest" in args and (not isinstance(manifest, dict) or mode not in ("preview", "apply"))
            or "journal_id" in args and mode != "reverse"):
        raise ValueError("thread_reconciliation_invalid")
    changed, skipped, evidence, next_cursor = [], [], [], None
    conn.execute("SAVEPOINT reconciliation")
    try:
        if mode in ("reverse", "restore"):
            if mode == "reverse":
                key = args.get("journal_id")
                if type(key) is not int or not 0 < key < 2**63:
                    raise ValueError("thread_journal_required")
                rows = conn.execute("""SELECT * FROM v2_thread_reply_journal WHERE id=?
                    AND operation='repair' AND reversed_at IS NULL""", (key,)).fetchall()
            else:
                rows = conn.execute("""SELECT * FROM v2_thread_reply_journal WHERE id>? AND operation='hold'
                    AND reversed_at IS NULL ORDER BY id LIMIT ?""", (cursor, limit)).fetchall()
            for row in rows:
                stream = json.loads(row["before_json"])["stream"]
                if not conn.execute(f"""SELECT 1 FROM {thread_chat.SERVED} c JOIN v2_threads t USING(thread_id)
                        WHERE c.stream_id=? AND t.stream_id=?""", (stream, ledger.composite_stream)).fetchone():
                    raise ValueError("thread_reply_manifest_scope")
                (changed if _reverse(conn, row) else skipped).append(row["id"])
            if mode == "restore" and len(rows) == limit:
                next_cursor = rows[-1]["id"]
        elif manifest is not None:
            try:
                for plan in _reviewed(conn, ledger, manifest):
                    if key := _apply(conn, desk, *plan):
                        changed.append(dict(journal_id=key, event_id=plan[1]["event_id"], members=sorted(plan[3].keys() - plan[4]), preserved=sorted(plan[4])))
            except (TypeError, KeyError, OverflowError, sqlite3.IntegrityError) as exc:
                raise ValueError("thread_reply_manifest_invalid") from exc
        else:
            rows = _pending(conn, ledger.composite_stream, cursor, limit)
            covered = set()
            for row in rows:
                stream, key = row["subject_stream"], row["subject_id"]
                if (stream, key) in covered:
                    continue
                receipts = tags.receipt_rows(conn, key, stream).fetchall()
                chat = native.registration(conn, stream, receipts)
                if not chat or chat["parent"] != ledger.composite_stream:
                    continue
                if row["reply_state"] == "filed":
                    if mode == "hold":
                        continue
                    _, user = native._proof(conn, stream, key)
                    final = user and native.filing.first_native_final(conn, user, tags.archived_event_table(conn))
                    plan = final and native.legacy_singleton(conn, chat["thread_id"], final)
                    if plan and key in plan[4] and (journal := _apply(conn, desk, *plan)):
                        changed.append(dict(journal_id=journal, event_id=final["event_id"], members=[], preserved=[key]))
                    continue
                if mode == "hold":
                    if row["reply_state"] == "waiting":
                        conn.execute("UPDATE v2_thread_filing_state SET reply_state='no_reply' WHERE rowid=?", (row["cursor"],))
                        changed.append(_save(conn, desk, mode, dict(stream=stream, states={key: "waiting"})))
                    continue
                decision = native.decision(conn, row, tags.archived_event_table(conn))
                if decision and decision[1][2] in ("singleton", native.TURN):
                    members = sorted(decision[1][3])
                    if journal := _apply(conn, desk, *decision[1]):
                        changed.append(dict(journal_id=journal, event_id=decision[1][1]["event_id"], members=members))
                        covered.update((stream, member) for member in members)
                else:
                    skipped.append(dict(stream=stream, request_id=key))
                    if mode == "preview" and (ref := _review_reference(conn, ledger, chat, key)):
                        evidence.append(ref)
            if len(rows) == limit:
                next_cursor = rows[-1]["cursor"]
        if mode == "preview":
            conn.execute("ROLLBACK TO reconciliation")
            for item in changed:
                item.pop("journal_id")
        result = dict(mode=mode, changed=changed, unresolved=skipped, next_cursor=next_cursor)
        if evidence:
            result["review_evidence"] = evidence
        return result
    finally:
        conn.execute("RELEASE reconciliation")
