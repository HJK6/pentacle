"""Bounded append-position filing, independent of publication and ledger reads."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import time

import store_lifecycle_authority
import thread_delivery_events as delivery
import thread_peer_ingress as peer
import thread_delivery_cutover
import thread_subscription
import thread_source_events as source_events
import thread_status_enforcement
import thread_tags as tags
import thread_direct
import thread_home
import thread_public_append
import thread_composite
import thread_replace
import thread_turn_boundary
import thread_turns
from receipt_proof import find_bound_event
from store_work_index import effective_membership_ids_conn
from thread_placement import ASSIGNMENT

log = logging.getLogger(__name__)
PAGE_SIZE = 200
SPEC_CHANGES = "spec_changes"
NOTICES_ROLLOUT = "notices_rollout"
SOURCES = {
    "publications": tags.PUBLICATION_TABLE,
    "receipts": tags.RECEIPT_TABLE,
    "lane_events": tags.LANE_EVENT_TABLE,
    "routes": tags.ROUTE_TABLE,
    "rulings": tags.RULING_AUDIT_TABLE,
    "questions": tags.QUESTION_TABLE,
    "reports": source_events.REPORT_TABLE,
    "notices": source_events.OUTBOX_TABLE,
    "inline_notices": source_events.TELL_TABLE,
}
POSITION_COLUMNS = {"routes": "event_id", "rulings": "id", "reports": "ledger_row_id"}
REPLY_WINDOW = timedelta(hours=24)
# A waiting send without news is proved again once this many seconds are over and its page comes up.
REPLY_REST = 60


def spec_change_cursor(conn):
    rows = conn.execute(
        "SELECT position,subject_id,happened_at FROM v2_thread_filing_state WHERE source=? AND subject_stream=''",
        (SPEC_CHANGES,),
    ).fetchall()
    if len(rows) > 1:
        raise OSError("multiple memory filing cursors")
    return tuple(rows[0]) if rows else (0, "", None)


def _spec_change_frontier(root, cursor):
    position, saved_sha, _ = cursor
    head = tags.memory_git(root, "rev-parse", "--verify", "refs/heads/main^{commit}").strip()
    count = int(tags.memory_git(root, "rev-list", "--first-parent", "--count", head))
    if position > count or (position and tags.memory_git(
        root, "rev-parse", "--verify", f"{head}~{count - position}",
    ).strip() != saved_sha):
        raise OSError("memory filing cursor diverged from accepted history")
    return head, count


def unread_spec_changes(root, cursor):
    if root is None:
        return None
    try:
        return _spec_change_frontier(root, cursor)[1] - cursor[0]
    except OSError:
        return None


def _spec_change_page(root, cursor, cutoff):
    head, count = _spec_change_frontier(root, cursor)
    position, saved_sha, _ = cursor
    size = min(PAGE_SIZE, count - position)
    if not size:
        return None
    end = f"{head}~{count - position - size}"
    exclude = [f"^{saved_sha}"] if saved_sha else []
    commits = tags.memory_commits(root, "--reverse", f"--max-count={size}", end, *exclude)
    if len(commits) != size:
        raise OSError("incomplete memory filing page")
    entries = []
    for commit in commits:
        if commit[1] >= cutoff and (result := tags.spec_change_entry(root, commit)):
            entries.append(result)
    last_sha, seconds, _, _ = commits[-1]
    reached = tags.timestamp(datetime.fromtimestamp(seconds, timezone.utc))
    return (position + size, last_sha, reached), entries


def page_query(source, *, bounded=False):
    key = POSITION_COLUMNS.get(source, "rowid")
    upper = f" AND {key}<=?" if bounded else ""
    return f"SELECT {key} AS filing_rowid,* FROM {SOURCES[source]} WHERE {key}>?{upper} ORDER BY {key} LIMIT ?"


def read_page(conn, source, position, *, limit=PAGE_SIZE, through=None):
    # Apply eligibility to the materialized page. Putting its predicate in
    # this range would let LIMIT 200 read arbitrarily many raw rows.
    query = page_query(source, bounded=through is not None)
    params = (position, limit) if through is None else (position, through, limit)
    if source == "receipts":
        return tags.history_query(conn, query, params).fetchall()
    return conn.execute(query, params).fetchall()


def message_entry(conn, source, row, stream):
    if stream is not None and row["stream_id"] != stream:
        return None
    return tags.operator_entry(row) if source == "routes" else tags.publication_entry(conn, row)


def source_time(source, row):
    if source in {"rulings", "reports", "inline_notices"}:
        return datetime.fromtimestamp(row["created_at"], timezone.utc)
    return tags.instant(row["created_at"])


def source_cutoff(source, started):
    return max(started, delivery.OUTBOX_ROLLOUT_AT) if source == "notices" else started


def initialize_notice_cursor(conn):
    initialized = conn.execute("INSERT OR IGNORE INTO v2_thread_filing_state(source) VALUES (?)",
                               (NOTICES_ROLLOUT,)).rowcount
    if not initialized:
        return
    saved = conn.execute("SELECT position FROM v2_thread_filing_state WHERE source='notices' AND "
                         "subject_stream='' AND subject_id=''").fetchone()
    position = delivery.outbox_rollout_position(conn, saved[0] if saved else 0)
    conn.execute("""INSERT INTO v2_thread_filing_state(source,position) VALUES ('notices',?)
        ON CONFLICT(source,subject_stream,subject_id) DO UPDATE SET position=excluded.position""", (position,))


def _file_publication(conn, row, stream):
    if row["publish_kind"] != "lane_update":
        if entry := message_entry(conn, "publications", row, stream):
            tags.ensure_entry(conn, entry)
        return
    entry = tags.publication_entry(conn, row)
    if entry is None:
        return None
    payload = json.loads(row["canonical_payload_json"])
    target = payload["lane_update"]["lane_id"]
    if not tags.live_tags(conn, entry.subject):
        targets = [("lane", target)]
        if payload.get("thread_id"):
            targets.append(("thread", payload["thread_id"]))
        tags.add_tags(conn, entry, targets, origin="event")
    return entry, target


def _file_event(conn, entry, spec, seat, snapshot, front_desk, *, thread=None):
    if tags.live_tags(conn, entry.subject):
        return
    direct = thread_direct.membership(conn, seat)
    targets = ([("thread", direct)] if direct else
               tags.spec_targets(conn, spec, snapshot=snapshot) if spec else
               tags.seat_targets(conn, seat or "", front_desk=front_desk, snapshot=snapshot))
    if thread and not direct:
        targets = [target for target in targets if not tags.is_exclusive(target)]
        targets.append(("thread", thread))
    # A temporary merge changes the handler, never the physical history.
    tags.add_tags(conn, entry, targets, origin="event", preserve_source=bool(thread and not direct))


def _file_question(conn, row, snapshot, front_desk, stream):
    entry = tags.question_entry(row)
    # Older question stores have no origin. Only a registered ordinary thread in this ledger qualifies.
    origin = row["origin_thread_id"] if "origin_thread_id" in row.keys() else None
    if origin and (not conn.execute("SELECT 1 FROM v2_threads WHERE stream_id=? AND thread_id=?",
                                   (stream, origin)).fetchone()
                   or thread_home.protected(conn, origin) or thread_direct.audience(conn, origin) is not None):
        origin = None
    _file_event(conn, entry, row["spec_id"], row["producer_stream_id"], snapshot, front_desk, thread=origin)
    conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_id,position)
        VALUES ('question_wait',?,?) ON CONFLICT DO NOTHING""", (row["question_id"], row["filing_rowid"]))


def _file_ruling(conn, audit, snapshot, front_desk):
    row = conn.execute(f"SELECT * FROM {tags.RULING_TABLE} WHERE ruling_request_id=?",
                       (audit["ruling_request_id"],)).fetchone()
    entry = tags.ruling_entry(row, audit)
    if entry is not None:
        _file_event(conn, entry, row["work_item"], row["requester_stream_id"], snapshot, front_desk)


def _file_completion(conn, row, state):
    entry = tags.completion_entry(row)
    if entry is not None and not tags.live_tags(conn, entry.subject):
        goal = tags._goal_for_spec(conn, entry.detail, state)
        targets = [("lane", row["lane_id"])]
        if goal:
            targets.append(("goal", goal))
        tags.add_tags(conn, entry, targets, origin="event")
    return entry


def file_interrupted(conn, chat, old):
    """Preserve A's operator claims as unanswered. This never writes a transport result."""
    from thread_native import winning_claim

    sid, tid = chat["stream_id"], chat["thread_id"]
    floor = conn.execute("""SELECT position FROM v2_thread_filing_state
        WHERE source='plus_started' AND subject_stream=? AND subject_id=?""", (sid, tid)).fetchone()
    rows = tags.history_query(conn, f"""SELECT rowid AS receipt_rowid,* FROM {tags.RECEIPT_TABLE}
        WHERE to_stream_id=? AND rowid>? AND state='accepted' AND delivery='accepted'
          AND actor_trusted=1 AND actor_stream_id GLOB 'operator:?*'
          AND json_valid(meta_json) AND json_extract(meta_json,'$._send_lifecycle[1]')=?
          AND json_extract(meta_json,'$._send_lifecycle[0]')=? ORDER BY rowid""",
        (sid, floor[0] if floor else 0, chat["generation"], old["created_at"]), receipt_stream=sid)
    for row in rows:
        key = row["request_id"]
        subject = ("direct_message", sid, key)
        if (not floor and tags.instant(row["created_at"]) <= tags.instant(chat["created_at"])
                or tags.live_tags(conn, subject) or thread_composite.route(conn, key)
                or tags.resolve(conn, "direct_message", key, sid) is not None
                or conn.execute("""SELECT 1 FROM v2_thread_filing_state
                    WHERE source='reply' AND subject_stream=? AND subject_id=?""", (sid, key)).fetchone()):
            continue
        history = tags.receipt_rows(conn, key, sid).fetchall()
        claim = winning_claim(conn, history, interrupted=True)
        if (not claim or claim["receipt_rowid"] != row["receipt_rowid"]
                or floor and history[0]["receipt_rowid"] <= floor[0]):
            continue
        _file_claim(conn, row, tid)


def claim_entry(claim):
    stream, key = claim["to_stream_id"], claim["request_id"]
    return tags.Entry(("direct_message", stream, key), "direct_message", claim["created_at"], "operator",
                      claim["display_text"], {"request_id": key, "receipt_rowid": claim["receipt_rowid"]}, "unanswered")


def _file_claim(conn, claim, thread):
    """File the operator's claim itself. It has no landed receipt to point to."""
    entry = claim_entry(claim)
    _, stream, key = entry.subject
    if not tags.live_tags(conn, entry.subject):
        tags.add_tags(conn, entry, [("thread", thread)], origin="default")
    conn.execute("""INSERT INTO v2_thread_filing_state
        (source,subject_stream,subject_id,happened_at,reply_state) VALUES ('reply',?,?,?,'waiting')""",
        (stream, key, claim["created_at"]))


def _file_late_proof(conn, stream, request):
    """A registered Chat's send that was proved after its deadline waits for its answer."""
    import thread_native

    rows = tags.receipt_rows(conn, request, stream).fetchall()
    original = thread_native.admission(conn, stream, rows, for_filing=True)
    if original:
        _file_claim(conn, thread_native.winning_claim(conn, rows), original["thread_id"])


def _file_receipt(conn, row, start, front_desk, snapshot, ledger):
    from store import _send_is_alias, _send_late_proof
    if _send_is_alias(row):
        return
    stream, identity = row["to_stream_id"], row["request_id"]
    # The opening writer projects its receipt atomically with registration.
    if identity.startswith("home-input-") and conn.execute(
            "SELECT 1 FROM v2_home_discussions WHERE send_key=? AND target=?", (identity, stream)).fetchone():
        return
    composite = thread_composite.route(conn, identity)
    if composite and stream == composite["stream_id"]:
        return
    public = conn.execute("SELECT 1 FROM v2_thread_public_appends WHERE request_id=? AND lead_stream_id=?",
                          (identity, stream)).fetchone() is not None
    if conn.execute(
            "SELECT 1 FROM v2_thread_filing_state WHERE source='reply' AND subject_stream=? AND subject_id=?",
            (stream, identity)).fetchone():
        if public:
            conn.execute("DELETE FROM v2_thread_public_filing_wait WHERE request_id=?", (identity,))
        return
    if _send_late_proof(row):
        if not public:
            _file_late_proof(conn, stream, identity)
        return
    if composite and public:
        # Do not construct a direct-message projection from the physical receipt.
        # A later landed receipt, including a retained one, starts answer filing.
        if not tags.direct_receipt(row) or not row["submission_confirmed"]:
            return
        saved = thread_composite.reservation(conn, identity)
        if not thread_public_append._matches_reservation(row, saved):
            return
        if thread_public_append.filing_held(conn, saved["thread_id"]):
            conn.execute("INSERT OR IGNORE INTO v2_thread_public_filing_wait VALUES (?,?)", (identity, stream))
            return
        conn.execute("DELETE FROM v2_thread_public_filing_wait WHERE request_id=?", (identity,))
        conn.execute("""INSERT INTO v2_thread_filing_state
            (source,subject_stream,subject_id,happened_at,reply_state) VALUES ('reply',?,?,?,'waiting')""",
            (stream, identity, row["created_at"]))
        return
    # A later landed row is the same request, including if the original
    # landing preceded the first enable or has already moved to the archive.
    entry = tags.resolve(conn, "direct_message", identity, stream)
    if entry is None or entry.pointer.get("tell_id") or tags.instant(entry.happened_at) < start:
        if public:
            conn.execute("INSERT OR IGNORE INTO v2_thread_public_filing_wait VALUES (?,?)", (identity, stream))
        return
    explicit = thread_public_append.file_receipt(conn, ledger, row, entry)
    if explicit is False:
        conn.execute("INSERT OR IGNORE INTO v2_thread_public_filing_wait VALUES (?,?)", (identity, stream))
        return
    if explicit is True:
        conn.execute("DELETE FROM v2_thread_public_filing_wait WHERE request_id=?", (identity,))
    direct = thread_direct.membership(conn, stream)
    if direct is not None:
        turn = conn.execute("""SELECT t.turn_id FROM v2_thread_direct_turns t JOIN v2_thread_direct_attempts a USING(turn_id)
            WHERE a.stream_id=? AND a.send_key=?""", (stream, identity)).fetchone()
        if turn is None:
            return
        if conn.execute("""SELECT 1 FROM v2_thread_direct_attempts a JOIN v2_thread_filing_state f
            ON f.subject_stream=a.stream_id AND f.subject_id=a.send_key AND f.source='reply' WHERE a.turn_id=?""",
                        (turn[0],)).fetchone():
            return
    if not tags.live_tags(conn, entry.subject):
        # Only the registered Chat generation can supply a native receipt.
        if not direct and row["submission_confirmed"]:
            import thread_native
            rows = tags.receipt_rows(conn, identity, stream).fetchall()
            if thread_native.registration(conn, stream, rows):
                original = thread_native.admission(conn, stream, rows, for_filing=True)
                if not original:
                    return
                direct = original["thread_id"]
        targets = [("thread", direct)] if direct else tags.seat_targets(conn, stream, front_desk=front_desk, snapshot=snapshot)
        tags.add_tags(conn, entry, targets, origin="default")
    conn.execute("""INSERT INTO v2_thread_filing_state
        (source,subject_stream,subject_id,happened_at,reply_state) VALUES ('reply',?,?,?,'waiting')""",
                 (stream, identity, tags.timestamp(tags.instant(entry.happened_at))))


def _proven_input(conn, rows, stream, archived, *, allow_queued=True, strict=True, winner=None):
    """Resolve exactly one physical input. Old private and V1 rows can predate wire proofs.

    `winner` is the receipt of a registered Chat's winning claim. It rules out the attempts before it."""
    if strict:
        from store import physical_send_user_occurrence
        proofs = {}
        for row in rows:
            if not (tags.proven_receipt(row) and row["to_stream_id"] == stream):
                continue
            proof = json.loads(row["meta_json"]).get("_input_proof") or {}
            scope = proof.get("proof_session_created_at"), proof.get("proof_generation")
            wire = proof.get("wire_text")
            if not all(scope) or not isinstance(wire, str) or not wire:
                return None
            proofs[(row["request_id"], row["receipt_id"], *scope, wire)] = proof
        if len(proofs) != 1:
            return None
        request, receipt, birth, generation, wire = next(iter(proofs))
        superseded = {r["receipt_id"] for r in rows} - {receipt} if receipt == winner else ()
        occurrence = physical_send_user_occurrence(conn, stream, (request, receipt), wire, scope=(birth, generation),
                                                  allow_queued=allow_queued, superseded=superseded)
        if not occurrence or tuple(occurrence.member_ids) != (occurrence.anchor,):
            return None
        source = tags.bound_event(conn, occurrence.anchor)
        if source and source["stream_id"] == stream and source["session_created_at"] == birth:
            event = json.loads(source["event_json"])
            if event.get("kind") == "USER" and (event.get("request_id"), event.get("receipt_id")) == (request, receipt):
                return source
        return None
    candidates = {}
    evidence = list(rows)
    for row in evidence:
        proof = json.loads(row["meta_json"]).get("_input_proof") or {}
        anchor = proof.get("proof_event_id")
        birth = proof.get("proof_session_created_at")
        if type(anchor) is int and 0 < anchor < 2**63 and isinstance(birth, str) and birth:
            candidates.setdefault(anchor, set()).add(birth)
    if not candidates and allow_queued and any(r["reason"] == "provider_queued" for r in evidence):
        return _proven_input(conn, evidence, stream, archived)
    for anchor in sorted(candidates, reverse=True):
        event = find_bound_event(conn, anchor)
        if event is None and archived:
            event = find_bound_event(conn, anchor, retained=True)
        if (event is not None and event["stream_id"] == stream and event["event_kind"] == "USER"
                and event["session_created_at"] in candidates[anchor]):
            return event
    return None


def private_question_input(conn, question, input_id, owner, origin):
    """Verify a delivered private input to the generation that asked the question."""
    producer, generation = question["producer_stream_id"], question["producer_session_generation"]
    attempt = conn.execute("""SELECT a.*,t.input_digest FROM v2_thread_direct_attempts a
        JOIN v2_thread_direct_turns t USING(turn_id)
        WHERE a.send_key=? AND a.stream_id=? AND a.generation=? AND t.thread_id=?""",
                           (input_id, producer, generation, origin)).fetchone()
    if attempt is None:
        return False
    receipt, rows = thread_direct._receipt(conn, attempt, attempt, owner)
    if receipt is None or not receipt["submission_confirmed"] or not tags.direct_receipt(receipt):
        return False
    rows = [row for row in rows if (json.loads(row["meta_json"]).get("_input_proof") or {}).get(
        "proof_generation") == generation]
    source = _proven_input(conn, rows, producer, tags.archived_event_table(conn), strict=False)
    if source is None or not source["event_ts"]:
        return False
    try:
        return tags.instant(source["event_ts"]) <= tags.instant(question["created_at"])
    except (TypeError, ValueError):
        return False


def _first_final(conn, table, source, transcript):
    clause = " AND json_extract(event_json,'$.raw.source_session_identity')=?" if transcript else ""
    args = (source["stream_id"], source["session_created_at"], source["event_id"])
    return conn.execute(f"""SELECT * FROM {table}
        WHERE stream_id=? AND session_created_at=? AND event_id>?
        AND json_extract(event_json,'$.kind')='ASSIST_TEXT'
        AND COALESCE(json_extract(event_json,'$.raw.is_sidechain'),0)=0
        AND ((json_extract(event_json,'$.raw.transport')='claude-jsonl'
              AND json_extract(event_json,'$.raw.stop_reason')='end_turn')
          OR (json_extract(event_json,'$.raw.transport')='codex-rollout'
              AND json_extract(event_json,'$.raw.phase')='final_answer'))
        {clause} ORDER BY event_id LIMIT 1""", (*args, transcript) if transcript else args).fetchone()


def first_native_final(conn, source, archived, windows=None):
    """Earliest final in the source transcript, across live and retained history."""
    transcript = (json.loads(source["event_json"]).get("raw") or {}).get("source_session_identity")
    # Each decision page has its own snapshot. From this input up to (but
    # excluding) its first final, every later input has the same next final.
    # A miss covers the rest of that transcript, even across the archive.
    key = source["stream_id"], source["session_created_at"], transcript
    position = source["event_id"]
    if transcript is not None and not isinstance(transcript, str):
        windows = None
    if windows is not None and key in windows:
        start, final = windows[key]
        if start <= position and (final is None or position < final["event_id"]):
            return final
    hot = _first_final(conn, "main.session_event_tail", source, transcript)
    cold = _first_final(conn, archived, source, transcript) if archived else None
    final = min((r for r in (hot, cold) if r is not None), key=lambda r: r["event_id"], default=None)
    if windows is not None:
        windows[key] = position, final
    return final


def _newest_event(conn, archived):
    tables = ("main.session_event_tail", archived) if archived else ("main.session_event_tail",)
    return max(conn.execute(f"SELECT max(event_id) FROM {table}").fetchone()[0] or 0 for table in tables)


def _finals_after(conn, position, archived):
    """The newest final of every stream after this position. One can be archived before the next pass."""
    finals = {}
    for table in ("main.session_event_tail", archived) if archived else ("main.session_event_tail",):
        # The grouping alone would read the whole index of the streams.
        for stream, event in conn.execute(f"""SELECT stream_id,max(event_id) FROM {table} NOT INDEXED
                WHERE event_id>? AND CASE WHEN json_valid(event_json) THEN
                    json_extract(event_json,'$.kind')='ASSIST_TEXT'
                    AND (json_extract(event_json,'$.raw.stop_reason')='end_turn'
                      OR json_extract(event_json,'$.raw.phase')='final_answer') END
                GROUP BY stream_id""", (position,)):
            finals[stream] = max(event, finals.get(stream, 0))
    return finals


def _ordinary_receipts(conn, row):
    """The receipts of a send that only a final, a receipt or its deadline can settle, else None.

    A thread's own send, a private turn and a registered Chat also depend on other records.
    """
    stream, identity = row["subject_stream"], row["subject_id"]
    if (conn.execute("SELECT 1 FROM v2_thread_public_appends WHERE request_id=? AND lead_stream_id=?",
                     (identity, stream)).fetchone() or thread_direct.membership(conn, stream) is not None):
        return None
    import thread_native
    rows = tags.receipt_rows(conn, identity, stream).fetchall()
    return None if thread_native.registration(conn, stream, rows) else [tuple(receipt) for receipt in rows]


def _reply_decision(conn, row, now, archived, ledger, windows):
    stream, identity = row["subject_stream"], row["subject_id"]
    public = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=? AND lead_stream_id=?",
                          (identity, stream)).fetchone()
    if public is not None:
        if thread_public_append.filing_held(conn, public["thread_id"]):
            return None  # Keep this reply waiting without rolling back the rest of the page.
        record = thread_composite.route(conn,identity)
        subject = ("operator_message",record["stream_id"],identity) if record else ("direct_message",stream,identity)
        if set(tags.live_tags(conn, subject)) != {("thread", public["thread_id"])}:
            return None
        if thread_turn_boundary.failed_input(conn, public):
            return "failed_after_delivery", None
        entry = thread_public_append.find_unambiguous_reply(conn, ledger, row, archived)
        if entry is not None:
            existing = set(tags.live_tags(conn, entry.subject))
            if existing and existing != {("thread", public["thread_id"])}:
                return None
            if public["reply_event_id"] is not None and (public["reply_event_id"], public["reply_stream_id"]) != (
                    int(entry.subject[2]), entry.subject[1]):
                return None
        return ("filed", entry) if entry is not None else None
    direct = thread_direct.membership(conn, stream)
    if direct is not None:
        # Direct duties never expire into the ordinary shared reply route.
        turn = conn.execute("""SELECT t.* FROM v2_thread_direct_turns t JOIN v2_thread_direct_attempts a USING(turn_id)
            WHERE a.stream_id=? AND a.send_key=?""", (stream, identity)).fetchone()
        if turn is None:
            return "private_untracked", None
        if turn["reply_event_id"] is not None:
            return "filed", None
        latest = thread_direct._attempts(conn, turn["turn_id"])[-1]
        answer = thread_direct._answer(conn, turn, latest, thread_direct.audience(conn, direct))
        return ("direct_answer", None) if answer is not None else None
    import thread_native
    rows = tags.receipt_rows(conn, identity, stream).fetchall()
    if thread_native.registration(conn, stream, rows):
        decision = thread_native.decision(conn, row, archived, windows)
        if decision:
            return decision
        return ("no_reply", None) if now >= tags.instant(row["happened_at"]) + REPLY_WINDOW else None
    source = _proven_input(conn, rows, stream, archived, strict=False)
    if source is not None:
        final = first_native_final(conn, source, archived, windows)
        if final and tags.instant(final["event_ts"]) <= tags.instant(row["happened_at"]) + REPLY_WINDOW:
            interval = thread_turn_boundary.input_window(conn, stream, source["session_created_at"], final=final, same_transcript=True)
            if interval and [user["event_id"] for user in interval[0]] == [source["event_id"]]:
                return "filed", tags.direct_reply_entry(final)
    if now >= tags.instant(row["happened_at"]) + REPLY_WINDOW:
        return "no_reply", None
    return None


def _file_reply(conn, row, decision, ledger=None):
    stream, identity = row["subject_stream"], row["subject_id"]
    state, entry = decision
    if state == "native":
        import thread_native
        thread_native.commit(conn, *entry)
        return
    record = thread_composite.route(conn,identity)
    if record and record["route_target"] != stream:
        record = None
    if record and state == "failed_after_delivery":
        thread_composite._finish(conn,record,error=state)
    if state == "direct_answer":
        thread_direct.settle(conn, thread_direct.membership(conn, stream))
        state = "filed"
    if entry is not None:
        public = conn.execute("SELECT thread_id FROM v2_thread_public_appends WHERE request_id=? AND lead_stream_id=?",
                              (identity, stream)).fetchone()
        targets = ([("thread", public["thread_id"])] if public is not None
                   else tags.live_tags(conn, ("direct_message", stream, identity)))
        if tags.live_tags(conn, entry.subject):
            targets = [target for target in targets if target != tags.NONE]
        if public and record:
            thread_composite.publish(conn,ledger,record,entry)
        else:
            tags.add_tags(conn, entry, targets, origin="default")
        if public is not None:
            conn.execute("""UPDATE v2_thread_public_appends SET reply_event_id=?,reply_stream_id=?
                WHERE request_id=? AND lead_stream_id=? AND reply_event_id IS NULL""",
                         (int(entry.subject[2]), entry.subject[1], identity, stream))
    conn.execute("""UPDATE v2_thread_filing_state SET reply_state=?
        WHERE source='reply' AND subject_stream=? AND subject_id=?""", (state, stream, identity))


class ThreadLedgerFiling:
    def __init__(self, ledger, *, delivery_sources=None, clock=time.monotonic):
        self.ledger = ledger
        ledger.filing = self
        self.clock = clock
        self.delivery_sources = delivery_sources or delivery.SourceJoins()
        self.delivery_filing = delivery.DeliveryFiling(ledger)
        self.lock = asyncio.Lock()
        self.reply_start = None
        self.reply_end = None
        self.deferred_reply_page = None
        self.reply_rest = {}  # (stream, request): newest event, receipts and time of the last full proof
        self.question_start = 0
        self.question_end = None
        self.tell_wait_after = self.tell_wait_end = None
        self.public_wait_after = ""
        self.late_proofs_checked = False
        self.chat_after, self.chat_through = 0, None

    async def _ask_chat_changes(self):
        """A desk transfer may precede closure, including before this daemon started."""
        import thread_chat

        parent, after = self.ledger.composite_stream, self.chat_after

        def check(conn):
            # Freeze the end of each sweep so new assignments cannot postpone a second look.
            through = self.chat_through
            if through is None:
                through = conn.execute("SELECT coalesce(max(sequence),0) FROM v2_thread_lead_events").fetchone()[0]
            cursor, ready = thread_chat.reconcile(conn, parent, after, through, PAGE_SIZE, probe=True)
            return cursor, through, ready

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                thread_chat.reconcile(conn, parent, after, through, PAGE_SIZE, probe=False)

        cursor, through, ready = await self.ledger.store.read_filing(check)
        self.chat_after, self.chat_through = (cursor, through) if 0 < cursor < through else (0, None)
        if ready:
            await self.ledger.write(write)

    async def _ask_late_proofs(self):
        """Once per start: an earlier version moved the receipts cursor past late proofs without filing them."""
        from store import _send_late_proof
        import thread_native

        def missed(conn):
            return [(stream, request) for _, stream, request, history in thread_native.unfiled_sends(conn)
                    if any(_send_late_proof(row) for row in history)]

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                found = missed(conn)
                for stream, request in found or ():
                    _file_late_proof(conn, stream, request)
                return found

        if self.late_proofs_checked:
            return
        try:
            found = await self.ledger.store.read_filing(missed)
        except Exception:
            # An unknown coverage or a timed-out read is decided again on the writer.
            found = True
        if found:
            found = await self.ledger.write(write)
        self.late_proofs_checked = found is not None

    async def _ask_public_receipts(self):
        after = self.public_wait_after
        waiting = await self.ledger.store.read_filing(lambda conn: conn.execute(
            "SELECT 1 FROM v2_thread_public_filing_wait WHERE request_id>? LIMIT 1", (after,)).fetchone() is not None)
        if not waiting:
            self.public_wait_after = ""
            return 0

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                start = conn.execute("SELECT happened_at FROM v2_thread_filing_state WHERE source='started'").fetchone()
                if start is None:
                    return 0, ""
                cutoff = source_cutoff("receipts", tags.instant(start[0]).replace(microsecond=0))
                pending = conn.execute("""SELECT request_id,stream_id FROM v2_thread_public_filing_wait
                    WHERE request_id>? ORDER BY request_id LIMIT ?""", (after, PAGE_SIZE)).fetchall()
                for item in pending:
                    for receipt in tags.receipt_rows(conn, item["request_id"], item["stream_id"]).fetchall():
                        _file_receipt(conn, receipt, cutoff, None, None, self.ledger)
                        if not conn.execute("SELECT 1 FROM v2_thread_public_filing_wait WHERE request_id=?",
                                            (item["request_id"],)).fetchone():
                            break
                return len(pending), pending[-1]["request_id"] if len(pending) == PAGE_SIZE else ""

        count, self.public_wait_after = await self.ledger.write(write)
        return count

    def _source_decision(self, conn, source, *, probe=False):
        start = conn.execute(
            "SELECT happened_at FROM v2_thread_filing_state WHERE source='started'").fetchone()
        if start is None:
            return None, None, []
        saved = conn.execute("SELECT position,happened_at FROM v2_thread_filing_state WHERE source=?",
                             (source,)).fetchone()
        position, reached = tuple(saved) if saved is not None else (0, None)
        cutoff = source_cutoff(source, tags.instant(start[0]).replace(microsecond=0))
        if source == "rulings":
            # The audit is append-only. The sequence probe leaves the entire
            # raw audit-row allowance to the transaction that advances it.
            high = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?",
                                (tags.RULING_AUDIT_TABLE,)).fetchone()
            if high is None or position >= high[0]:
                return None
            if probe:
                return cutoff, reached, []
        limit = 1 if probe else PAGE_SIZE
        if source == "questions":
            if self.ledger.questions_path is None:
                return None
            with tags.open_questions(self.ledger.questions_path) as db:
                rows = read_page(db, source, position, limit=limit)
        else:
            rows = read_page(conn, source, position, limit=limit)
        return (cutoff, reached, rows) if rows else None

    def _page(self, conn, source):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            decision = self._source_decision(conn, source)
            if decision is None:
                return 0
            started, reached, rows = decision
            if started is None:
                tags.ensure_filing_started(conn)
                return 0

            ready = []
            for row in rows:
                created_at = row["created_at"]
                if created_at is None:
                    continue
                happened = source_time(source, row)
                normalized = tags.timestamp(happened)
                reached = max(reached or normalized, normalized)
                if happened >= started:
                    ready.append(row)
            stream = self.ledger.composite_stream if source in {"routes", "publications"} else None
            snapshot = None
            peer_messages = []
            if source == "receipts":
                if start := peer.activation(conn):
                    peer_messages = [message for row in rows if (message := peer.send_message(conn, row, start))]
                ready = [row for row in ready if tags.direct_receipt(row) or tags.proven_receipt(row)]
            elif source == "rulings":
                ready = [row for row in ready if row["event"] == "ruling"]
            if ready and source in {"receipts", "questions", "rulings"}:
                snapshot = effective_membership_ids_conn(conn)
                composite = self.ledger.composite
                front_desk = composite.owed.binding(conn).get("stream_id") if composite else None
            elif source == "inline_notices":
                ready = [row for row in ready if source_events.inline_entry(row) is not None]
            if source in {"reports", "notices", "inline_notices"} and ready:
                snapshot = effective_membership_ids_conn(conn)
            elif source == "lane_events" and ready:
                state = tags._state_conn(conn)
            selected = thread_subscription.rows(conn) if ready and source in {"publications", "lane_events"} else ()
            for row in ready:
                if source == "publications":
                    publication = _file_publication(conn, row, stream)
                    if publication:
                        entry, lane = publication
                        if identity := entry.pointer.get("lane_event_id"):
                            thread_delivery_cutover.subscription(conn, self.ledger.composite, entry, selected,
                                lane_id=lane, position=row["filing_rowid"], event_id=identity)
                            thread_delivery_cutover.lane_update(conn, self.ledger.composite, entry,
                                                               lane, row["filing_rowid"])
                elif source == "receipts":
                    _file_receipt(conn, row, started, front_desk, snapshot, self.ledger)
                elif source == "lane_events":
                    if entry := _file_completion(conn, row, state):
                        thread_delivery_cutover.subscription(conn, self.ledger.composite, entry, selected,
                            lane_id=row["lane_id"], position=row["filing_rowid"], event_id=row["event_id"])
                elif source == "routes":
                    if entry := message_entry(conn, source, row, stream):
                        tags.ensure_entry(conn, entry)
                elif source == "questions":
                    _file_question(conn, row, snapshot, front_desk, self.ledger.composite_stream)
                elif source == "rulings":
                    _file_ruling(conn, row, snapshot, front_desk)
                elif source == "reports":
                    source_events.file_report(conn, row, snapshot)
                elif source == "notices":
                    source_events.file_notice(conn, row, snapshot)
                elif source == "inline_notices":
                    source_events.file_inline(conn, row, snapshot)
            if peer_messages:
                peer.file_messages(conn, peer_messages, snapshot=snapshot)
            if source == "receipts":
                for row in rows:
                    delivery.file_send(conn, row, started)
            conn.execute("""INSERT INTO v2_thread_filing_state(source,position,happened_at) VALUES (?,?,?)
                ON CONFLICT(source,subject_stream,subject_id) DO UPDATE
                SET position=excluded.position,happened_at=excluded.happened_at""",
                         (source, rows[-1]["filing_rowid"], reached))
            return len(rows)

    @staticmethod
    def _waiting_page(conn, start, end):
        if end is None:
            last = conn.execute("""SELECT subject_stream,subject_id FROM v2_thread_filing_state
                WHERE reply_state='waiting' ORDER BY subject_stream DESC,subject_id DESC LIMIT 1""").fetchone()
            if last is None:
                return [], None
            end = tuple(last)
        rows = conn.execute("""SELECT * FROM v2_thread_filing_state WHERE reply_state='waiting'
            AND (subject_stream,subject_id)>(?,?) AND (subject_stream,subject_id)<=(?,?)
            ORDER BY subject_stream,subject_id LIMIT ?""", (*(start or ("", "")), *end, PAGE_SIZE)).fetchall()
        return rows, end

    def _replies_decision(self, conn, start, end, now, *, probe=False, rest=None):
        """Decide a page of waiting sends. `rest` holds the undecided ones; those without news are passed over."""
        rows, end = self._waiting_page(conn, start, end)
        changes = []
        if rows:
            archived = tags.archived_event_table(conn)
            covered = set()
            # The probe and the writer each own a separate, read-consistent page.
            windows = {}
            asked = self.clock()
            newest = _newest_event(conn, archived) if rest is not None else 0
            finals = _finals_after(conn, min(seen[0] for seen in rest.values()), archived) if rest else {}
            for row in rows:
                key = row["subject_stream"], row["subject_id"]
                if key in covered:
                    continue
                receipts = _ordinary_receipts(conn, row) if rest is not None else None
                if receipts is not None and key in rest:
                    position, known, proved = rest[key]
                    if (known == receipts and finals.get(key[0], 0) <= position
                            and asked - proved < REPLY_REST
                            and now < tags.instant(row["happened_at"]) + REPLY_WINDOW):
                        continue
                decision = _reply_decision(conn, row, now, archived, self.ledger, windows)
                if decision is not None:
                    changes.append((row, decision))
                    if decision[0] == "native":
                        covered.update((row["subject_stream"], member) for member in decision[1][-1])
                    if probe:
                        break
                elif receipts is not None:
                    rest[key] = newest, receipts, asked
        return rows, changes, end

    def _replies(self, conn, start, end, now):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            rows, changes, end = self._replies_decision(conn, start, end, now)
            for row, decision in changes:
                _file_reply(conn, row, decision, self.ledger)
            return self._page_result(rows, end)

    @staticmethod
    def _page_result(rows, end):
        if not rows or len(rows) < PAGE_SIZE:
            return len(rows), None, None
        last = (rows[-1]["subject_stream"], rows[-1]["subject_id"])
        return (len(rows), last, end) if last < end else (len(rows), None, None)

    async def _ask_source(self, source):
        def question(conn):
            return self._source_decision(conn, source, probe=True) is not None

        def write(conn):
            return self._page(conn, source)

        try:
            change = await self.ledger.store.read_filing(question)
        except Exception:
            # Unknown coverage or a timed-out probe is decided again on the writer.
            change = True
        return await self.ledger.write(write) if change else 0

    @staticmethod
    def _spec_change_decision(conn):
        start = conn.execute(
            "SELECT happened_at FROM v2_thread_filing_state WHERE source='started'",
        ).fetchone()
        if start is None:
            return None
        return spec_change_cursor(conn), int(tags.instant(start[0]).replace(microsecond=0).timestamp())

    async def _ask_spec_changes(self):
        decision = await self.ledger.store.read_filing(self._spec_change_decision)
        if decision is None:
            return 0
        page = await asyncio.to_thread(_spec_change_page, self.ledger.memory_root, *decision)
        if page is None:
            return 0
        (position, sha, reached), entries = page

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._spec_change_decision(conn) != decision:
                    return 0
                for entry, target in entries:
                    if tags.live_tags(conn, entry.subject):
                        tags.ensure_entry(conn, entry)
                    else:
                        tags.add_tags(conn, entry, [target], origin="event")
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=? AND subject_stream=''",
                             (SPEC_CHANGES,))
                conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_id,position,happened_at)
                    VALUES (?,?,?,?)""", (SPEC_CHANGES, sha, position, reached))
                return position - decision[0][0]

        return await self.ledger.write(write)

    async def _ask_replies(self, now):
        start, end = self.reply_start, self.reply_end
        # The question works on a copy: a read that timed out may still be running.
        rest = {key: seen for key, seen in self.reply_rest.items() if self.clock() - seen[2] < REPLY_REST}

        def question(conn):
            page, changes, last = self._replies_decision(conn, start, end, now, probe=True, rest=rest)
            return bool(changes), self._page_result(page, last), last

        try:
            change, result, end = await self.ledger.store.read_filing(question)
            self.reply_rest = rest
        except Exception as exc:
            # A probe still working at its deadline is not repeated on the writer at once:
            # ask the same page again next tick, and let the writer decide a second stall.
            if getattr(exc, "running", False) and self.deferred_reply_page != (start, end):
                self.deferred_reply_page = start, end
                return 0
            change = True
        if change:
            def write(conn):
                return self._replies(conn, start, end, now)
            result = await self.ledger.write(write)
        self.deferred_reply_page = None
        count, self.reply_start, self.reply_end = result
        return count

    def _answers_decision(self, conn, start, end, *, probe=False):
        if self.ledger.questions_path is None:
            return [], (0, 0, None)
        if end is None:
            end = conn.execute("SELECT max(position) FROM v2_thread_filing_state WHERE source='question_wait'").fetchone()[0]
        if end is None:
            return [], (0, 0, None)
        rows = conn.execute("""SELECT subject_id,position FROM v2_thread_filing_state
            WHERE source='question_wait' AND position>? AND position<=? ORDER BY position LIMIT ?""",
                            (start, end, PAGE_SIZE)).fetchall()
        changes = []
        if rows:
            with tags.open_questions(self.ledger.questions_path) as db:
                for identity, _ in rows:
                    row = tags.question_row(db, identity)
                    if row is None or row["state"] != "open":
                        changes.append((identity, tags.answer_entry(row)))
                        if probe:
                            break
        if len(rows) == PAGE_SIZE and rows[-1][1] < end:
            return changes, (len(rows), rows[-1][1], end)
        return changes, (len(rows), 0, None)

    async def _ask_answers(self):
        start, end = self.question_start, self.question_end

        def question(conn):
            changes, result = self._answers_decision(conn, start, end, probe=True)
            return bool(changes), result

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                changes, result = self._answers_decision(conn, start, end)
                for identity, entry in changes:
                    if entry is not None and not tags.live_tags(conn, entry.subject):
                        targets = tags.live_tags(conn, ("question", "", identity))
                        tags.add_tags(conn, entry, targets, origin="event", preserve_source=True)
                    conn.execute("DELETE FROM v2_thread_filing_state WHERE source='question_wait' AND subject_id=?",
                                 (identity,))
                return result

        try:
            change, result = await self.ledger.store.read_filing(question)
        except Exception:
            change = True
        if change:
            result = await self.ledger.write(write)
        count, self.question_start, self.question_end = result
        return count

    def _peer_ingress_page(self, conn, now, after, end, *, probe=False):
        if not store_lifecycle_authority.configured(conn):
            return False, after, end
        start = peer.activation(conn)
        if start is None:
            if not probe:
                peer.activate(conn, now)
                thread_status_enforcement.start_default(conn)
            return True, None, None

        cursor = conn.execute("SELECT position FROM v2_thread_filing_state WHERE source=?",
                              (peer.TELL_CURSOR,)).fetchone()[0]
        if probe and conn.execute(f"SELECT 1 FROM {peer.TELL_TABLE} WHERE rowid>? LIMIT 1",
                                  (cursor,)).fetchone():
            return True, after, end
        if end is None:
            end = conn.execute("SELECT max(subject_id) FROM v2_thread_filing_state WHERE source=?",
                               (peer.TELL_WAIT,)).fetchone()[0]
        waiting = conn.execute(f"""SELECT p.subject_id AS waiting_id,t.rowid AS filing_rowid,t.*
            FROM v2_thread_filing_state p LEFT JOIN {peer.TELL_TABLE} t ON t.tell_id=p.subject_id
            WHERE p.source=? AND p.subject_stream='' AND p.subject_id>? AND p.subject_id<=?
            ORDER BY p.subject_id LIMIT ?""", (peer.TELL_WAIT, after or "", end, PAGE_SIZE)).fetchall()
        messages, finished = [], []
        direct_since = peer.direct_input_start(conn)
        for row in waiting:
            message, pending = peer.tell_status(row if row["filing_rowid"] is not None else None, start,
                                                direct_since=direct_since)
            if message:
                messages.append(message)
            if not pending:
                finished.append((peer.TELL_WAIT, row["waiting_id"]))
        after = waiting[-1]["waiting_id"] if len(waiting) == PAGE_SIZE and waiting[-1]["waiting_id"] < end else None
        end = end if after else None
        if probe:
            return bool(finished), after, end

        rows = conn.execute(f"""SELECT rowid AS filing_rowid,* FROM {peer.TELL_TABLE}
            WHERE rowid>? ORDER BY rowid LIMIT ?""", (cursor, PAGE_SIZE)).fetchall()
        for row in rows:
            message, pending = peer.tell_status(row, start, direct_since=direct_since)
            if message:
                messages.append(message)
            if pending:
                conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,subject_id)
                    VALUES (?,?)""", (peer.TELL_WAIT, row["tell_id"]))
        filed = peer.file_messages(conn, messages)
        selected = thread_subscription.rows(conn) if filed else ()
        for entry in filed:
            lane = entry.pointer["placement"]["lane"]
            if (entry.pointer["placement"]["basis"] == ASSIGNMENT and lane
                    and lane == entry.pointer.get("recipient_lane_id")):
                thread_delivery_cutover.subscription(conn, self.ledger.composite, entry, selected,
                    lane_id=lane, position=entry.pointer["tell_rowid"])
        conn.executemany("DELETE FROM v2_thread_filing_state WHERE source=? AND subject_stream='' AND subject_id=?",
                         finished)
        if rows:
            conn.execute("UPDATE v2_thread_filing_state SET position=?,happened_at=? WHERE source=?",
                         (rows[-1]["filing_rowid"], tags.timestamp(datetime.fromtimestamp(
                             rows[-1]["created_at"], timezone.utc)), peer.TELL_CURSOR))
        return bool(rows or finished), after, end

    async def _ask_peer_ingress(self, now):
        after, end = self.tell_wait_after, self.tell_wait_end

        def question(conn):
            return self._peer_ingress_page(conn, now, after, end, probe=True)

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return self._peer_ingress_page(conn, now, after, end)

        try:
            result = await self.ledger.store.read_filing(question)
        except Exception:
            result = True, after, end
        if result[0]:
            result = await self.ledger.write(write)
        _, self.tell_wait_after, self.tell_wait_end = result

    async def _drain_review(self, now):
        try:
            import thread_review_events
            await thread_review_events.drain(self.ledger, now)
        except Exception:
            log.exception("subsystem=thread_review action=resume_failed")

    async def tick(self, *, now=None):
        if not self.ledger.available:
            return {}

        async with self.lock:
            now = now or datetime.now(timezone.utc)
            checked = {}
            # Answers may only use questions filed on an earlier pass.
            try:
                checked["answers"] = await self._ask_answers()
            except Exception:
                log.exception("subsystem=thread_filing source=answers action=page_failed")
            try:
                await self._ask_peer_ingress(now)
            except Exception:
                log.exception("subsystem=thread_filing source=peer_ingress action=page_failed")
            for source in SOURCES:
                try:
                    checked[source] = await self._ask_source(source)
                except Exception:
                    log.exception("subsystem=thread_filing source=%s action=page_failed", source)
            try:
                await thread_turns.tick(self.ledger)
            except Exception:
                log.exception("subsystem=thread_filing source=turns action=page_failed")
            try:
                await thread_replace.tick(self.ledger)
            except Exception:
                log.exception("subsystem=thread_filing source=replacements action=page_failed")
            try:
                await self._ask_chat_changes()
            except Exception:
                log.exception("subsystem=thread_filing source=chat_changes action=page_failed")
            try:
                await self._ask_late_proofs()
            except Exception:
                log.exception("subsystem=thread_filing source=late_proofs action=page_failed")
            try:
                checked["public_receipts"] = await self._ask_public_receipts()
            except Exception:
                log.exception("subsystem=thread_filing source=public_receipts action=page_failed")
            try:
                await self.delivery_filing.tick(self.delivery_sources)
            except Exception:
                log.exception("subsystem=thread_filing source=delivery action=page_failed")
            if self.ledger.shadow is not None:
                self.ledger.shadow.wake(self.ledger)
            if self.ledger.memory_root is not None:
                try:
                    checked[SPEC_CHANGES] = await self._ask_spec_changes()
                except Exception:
                    log.exception("subsystem=thread_filing source=%s action=page_failed", SPEC_CHANGES)
            try:
                checked["replies"] = await self._ask_replies(now)
            except Exception:
                log.exception("subsystem=thread_filing source=replies action=page_failed")
            try:
                import home_handover
                if await self.ledger.store.read_feature(lambda conn: home_handover.answer_filed(conn, self.ledger.composite_stream)):
                    self.ledger.wake_duties()
            except Exception:
                log.exception("subsystem=thread_filing source=home_answers action=page_failed")
            try:
                await thread_composite.dispatch(self.ledger)
            except Exception:
                log.exception("subsystem=thread_filing source=thread_dispatch action=sweep_failed")
            await self._drain_review(now)
            return checked
