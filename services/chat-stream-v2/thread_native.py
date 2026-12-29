"""Registered Chat evidence. The filing row remains the only pending state."""

from datetime import datetime, timedelta, timezone
import hashlib
import json

import desk_stamp
import store_routing as routing
import thread_answer
import thread_chat
import thread_direct
import thread_duties
import thread_filing as filing
import thread_registry as registry
import thread_tags as tags
import thread_turn_boundary as boundary

TURN = "turn"


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_native_declarations (
        stream TEXT NOT NULL, birth TEXT NOT NULL, previous INTEGER NOT NULL,
        selector TEXT NOT NULL UNIQUE, anchor TEXT NOT NULL, members TEXT NOT NULL,
        PRIMARY KEY(stream,birth,previous))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_native_finals (
        event_id INTEGER PRIMARY KEY, stream TEXT NOT NULL, thread_id TEXT NOT NULL,
        generation TEXT NOT NULL, selector TEXT NOT NULL, event_hash TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_native_members (
        stream TEXT NOT NULL, request_id TEXT NOT NULL, receipt_id TEXT NOT NULL,
        source_event INTEGER NOT NULL UNIQUE, source_hash TEXT NOT NULL,
        event_id INTEGER NOT NULL REFERENCES v2_thread_native_finals(event_id),
        PRIMARY KEY(stream,request_id))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_native_answer ON v2_thread_native_members(event_id)")


def body_hash(row):
    return hashlib.sha256(row["event_json"].encode()).hexdigest()


def _home_opening(conn, stream, claim):
    """The one hidden Home opening precedes its atomic registration. Match only that exact claim."""
    meta = json.loads(claim["meta_json"])
    request = meta.get("_home_opening")
    if not request or request != claim["request_id"] or meta.get("_registered_chat"):
        return None
    return conn.execute("""SELECT * FROM v2_home_discussions WHERE send_key=? AND target=? AND receipt_id=?
        AND thread_id IS NOT NULL""", (request, stream, claim["receipt_id"])).fetchone()


def registration(conn, stream, rows):
    """Registration is bounded by the first admission, including failed attempts."""
    from store import _send_attempt_lifecycle, _send_is_alias

    if not rows or _send_is_alias(rows[0]):
        return None
    first = rows[0]
    scope = _send_attempt_lifecycle(conn, [r for r in rows if r["receipt_id"] == first["receipt_id"]])
    if not scope:
        return None
    chat = conn.execute(f"""SELECT c.*,t.stream_id AS parent FROM {thread_chat.SERVED} c JOIN v2_threads t USING(thread_id)
        WHERE c.stream_id=? AND c.generation=? AND c.floor<? AND (c.ceiling IS NULL OR c.ceiling>=?)""",
        (stream, scope[1], first["receipt_rowid"], first["receipt_rowid"])).fetchone()
    home = None if chat else _home_opening(conn, stream, first)
    if home and home["target_generation"] == scope[1]:
        # Exposure registered this Chat in the same transaction that recorded the opening receipt.
        chat = conn.execute(f"""SELECT c.*,t.stream_id AS parent FROM {thread_chat.SERVED} c JOIN v2_threads t USING(thread_id)
            WHERE c.stream_id=? AND c.generation=? AND c.thread_id=? AND c.spawn_key=?""",
            (stream, scope[1], home["thread_id"], thread_chat.DESK_CHAT + home["thread_id"])).fetchone()
    return chat


def _unsubmitted(rows):
    from store import _attachment_failure_identity

    last = rows[-1]
    return (last["state"] == last["delivery"] == "not_landed"
            and all(not r["submission_confirmed"] and r["attempts"] in (None, 0)
                    and r["delivery"] in ("accepted", "not_landed") for r in rows)
            and (json.loads(last["meta_json"]).get("pool_input_not_started") is True
                 or _attachment_failure_identity(rows) is not None))


def _never_arrived(rows):
    """An attempt that ended as not landed, with no input of the receiver bound to it."""
    last = rows[-1]
    return (last["state"] == last["delivery"] == "not_landed" and not any(
        r["submission_confirmed"] or (json.loads(r["meta_json"]).get("_input_proof") or {}).get(
            "proof_event_id") is not None for r in rows))


def _unproven(rows):
    """A send past its deadline without proof owes no answer. Late proof makes it wait for one."""
    from outbound_notices import PROOF_SETTLE_S
    from store import SEND_UNPROVED_DELIVERY, _send_late_proof

    if rows[-1]["delivery"] == SEND_UNPROVED_DELIVERY:
        return not any(_send_late_proof(r) for r in rows)
    # An attempt that ended earlier, as with the death of its seat, is never settled. It keeps the same deadline.
    return (_never_arrived(rows) and
            tags.instant(rows[0]["created_at"]) + timedelta(seconds=PROOF_SETTLE_S) <= datetime.now(timezone.utc))


def winning_claim(conn, rows, *, interrupted=False):
    """Use only a unique winning physical claim after attempts that never arrived."""
    from store import _send_is_alias, _send_logical_identity, _send_attempt_lifecycle

    attempts = {}
    for row in rows:
        if _send_is_alias(row):
            return None
        attempts.setdefault(row["receipt_id"], []).append(row)
    if not attempts:
        return None
    *prior, winner = attempts.values()
    # At replacement only a possible input creates work. Once recorded,
    # its immutable interruption pointer survives a later transport result.
    if interrupted and _unsubmitted(winner):
        return None
    claim = winner[0]
    if claim["state"] != "accepted" or claim["delivery"] != "accepted":
        return None
    scope = _send_attempt_lifecycle(conn, winner)
    for earlier in prior:
        first = earlier[0]
        if (not (_unsubmitted(earlier) or _never_arrived(earlier)) or earlier[-1]["receipt_rowid"] >= claim["receipt_rowid"]
                or first["state"] != "accepted" or _send_attempt_lifecycle(conn, earlier) != scope
                or _send_logical_identity(first) != _send_logical_identity(claim)
                or first["wire_digest"] != claim["wire_digest"]
                or json.loads(first["meta_json"]).get("_registered_chat") !=
                   json.loads(claim["meta_json"]).get("_registered_chat")):
            return None
    return claim


def _at_admission(conn, chat, claim):
    """Old claims can predate assignment stamps. Reject gaps and coarse-time ties."""
    from thread_leads import BINDING_DECISION
    from thread_lifecycle import STATE_EVENTS

    original = json.loads(claim["meta_json"]).get("_registered_chat")
    home = None if original else _home_opening(conn, chat["stream_id"], claim)
    if home:
        # The recorded exposure assignment, never a timestamp inference.
        if ((home["thread_id"], home["target_generation"]) != (chat["thread_id"], chat["generation"])
                or not conn.execute("""SELECT 1 FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
                    WHERE e.thread_id=? AND e.sequence=? AND e.operation='lead_set'
                    AND l.lead_stream_id=? AND l.lead_generation=?""",
                    (chat["thread_id"], home["assignment_sequence"], chat["stream_id"], chat["generation"])).fetchone()):
            return None
        return dict(stream_id=chat["stream_id"], generation=chat["generation"], thread_id=chat["thread_id"],
                    registration=chat["spawn_key"], parent=chat["parent"], assignment_sequence=home["assignment_sequence"])
    if original:
        if (original.get("stream_id"), original.get("generation"), original.get("thread_id"),
                original.get("registration"), original.get("parent")) != (
                chat["stream_id"], chat["generation"], chat["thread_id"], chat["spawn_key"], chat["parent"]):
            return None
        sequence = original["assignment_sequence"]
        match = conn.execute("""SELECT 1 FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
            WHERE e.thread_id=? AND e.sequence=? AND e.operation='lead_set'
            AND l.lead_stream_id=? AND l.lead_generation=?""",
            (chat["thread_id"], sequence, chat["stream_id"], chat["generation"])).fetchone()
        return original if match else None
    admitted = tags.instant(claim["created_at"])
    # A scheduled park can keep staffing. Admission still requires an
    # open thread at that instant, independent of the last binding decision.
    decisions = conn.execute(f"""SELECT b.sequence,b.created_at,b.operation,l.lead_stream_id,l.lead_generation,
            ({BINDING_DECISION}) AS binding, b.operation IN ({STATE_EVENTS}) AS transition
        FROM v2_thread_events b LEFT JOIN v2_thread_lead_events l USING(sequence)
        LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
        WHERE b.thread_id=? AND (binding OR transition) ORDER BY b.sequence""", (chat["thread_id"],))
    active = None
    opened = False
    for decision in decisions:
        stamp = tags.instant(decision["created_at"])
        # The opening assignment is witnessed by the registration floor.
        # Subsequent changes in the same low-resolution second are ambiguous.
        if active is not None and stamp.replace(microsecond=0) == admitted.replace(microsecond=0):
            if "." not in claim["created_at"] or stamp == admitted:
                return None
        if stamp > admitted and (active is not None or stamp.replace(microsecond=0) > admitted):
            break
        if decision["transition"]:
            opened = decision["operation"] in ("opened", "reopened", "merge_undo_open")
        if decision["binding"]:
            active = decision
    if (not opened or not active or active["operation"] != "lead_set" or active["lead_stream_id"] != chat["stream_id"]
            or active["lead_generation"] != chat["generation"]):
        return None
    return dict(stream_id=chat["stream_id"], generation=chat["generation"], thread_id=chat["thread_id"],
                registration=chat["spawn_key"], parent=chat["parent"], assignment_sequence=active["sequence"])


def admission(conn, stream, rows, *, claim=None, read_only=False, for_filing=False):
    chat = registration(conn, stream, rows)
    if not chat:
        return None
    original = _at_admission(conn, chat, rows[0])
    winner = claim or winning_claim(conn, rows)
    if not original or not winner or (winner is not rows[0] and _at_admission(conn, chat, winner) != original):
        return None
    if not read_only and not chat["spawn_key"].startswith(thread_chat.DESK_CHAT):
        if not winner["actor_trusted"]:
            return None
        eligible = thread_chat.plus_operator(conn, chat["thread_id"], winner["actor_stream_id"])
        if eligible is None and for_filing:
            # Roll back the page with its receipt cursor. The next tick retries it.
            raise ValueError("thread_chat_authority_unavailable")
        if not eligible:
            return None
    return original


def _live_only(conn):
    # The ordinary feature reader has no archive binding. It can inspect
    # live claims while filing catches up. Writers and history snapshots
    # must prove the full receipt chain, even after a generation is retired.
    return not getattr(conn, "history_reader", False) and conn.execute("PRAGMA query_only").fetchone()[0]


def _history(conn, request, stream):
    if _live_only(conn):
        return conn.execute(f"""SELECT rowid AS receipt_rowid,* FROM {tags.RECEIPT_TABLE}
            WHERE request_id=? AND to_stream_id=? ORDER BY rowid""", (request, stream)).fetchall()
    return tags.receipt_rows(conn, request, stream).fetchall()


def _received(conn, stream, rows):
    """The receiver's transcript holds an input stamped by one of these attempts, whatever kept it from being proof.

    No index carries the stamp. This reads the events of one lifecycle after the claim, for an expired send only."""
    from store import _send_attempt_lifecycle

    first = [r for r in rows if r["receipt_id"] == rows[0]["receipt_id"]]
    scope = _send_attempt_lifecycle(conn, first)
    marks = [mark for r in first if type(mark := (json.loads(r["meta_json"]).get("_input_proof") or {}).get(
        "proof_watermark")) is int]
    archived = None if _live_only(conn) else tags.archived_event_table(conn)
    return any(conn.execute(f"""SELECT 1 FROM {table} WHERE stream_id=? AND session_created_at=? AND event_id>?
            AND instr(event_json,?) AND CASE WHEN json_valid(event_json) THEN json_extract(event_json,'$.kind')='USER'
                AND json_extract(event_json,'$.request_id')=? AND json_extract(event_json,'$.receipt_id')=? END LIMIT 1""",
            (stream, scope and scope[0], min(marks, default=0), receipt, rows[0]["request_id"], receipt)).fetchone()
        for table in ("main.session_event_tail", archived) if table for receipt in {r["receipt_id"] for r in rows})


def interrupted_unproven(conn, stream, request):
    """A claim filed when its lead was replaced still follows its own receipt."""
    rows = _history(conn, request, stream)
    return (bool(rows) and _unproven([r for r in rows if r["receipt_id"] == rows[-1]["receipt_id"]])
            and not _received(conn, stream, rows))


def unfiled(conn):
    """Close the gap between receipt commit and filing, without another pending bit."""
    return (thread for thread, *_ in unfiled_sends(conn))


def unfiled_sends(conn):
    # Use only claims in this generation above its registration watermark.
    # An uncertain attempt remains work until its outcome is known or its deadline has passed
    # with no input of it at the receiver.
    if not conn.execute("SELECT 1 FROM v2_thread_chats LIMIT 1").fetchone():
        return
    # CROSS JOIN keeps the few served Chats in front, so each finds its receipts by index. SQLite 3.45 drops it
    # for the live receipts; the plus signs leave it no index on the Chats to start from the receipts.
    sql = f"""SELECT c.thread_id, r.to_stream_id, r.request_id
        FROM {thread_chat.SERVED} c
        CROSS JOIN {tags.RECEIPT_TABLE} r ON r.to_stream_id=+c.stream_id AND r.rowid>c.floor
            AND (c.ceiling IS NULL OR r.rowid<=c.ceiling)
        WHERE r.actor_trusted=1 AND r.actor_stream_id LIKE 'operator:%'
        AND COALESCE(r.reason,'') NOT LIKE 'coalesced_replay:%'
        AND json_valid(r.meta_json)
        AND COALESCE(json_extract(r.meta_json,'$._send_lifecycle[1]'),
                     json_extract(r.meta_json,'$._input_proof.proof_generation'))=+c.generation
        AND NOT EXISTS (SELECT 1 FROM v2_thread_filing_state p WHERE p.source='reply'
            AND p.subject_stream=c.stream_id AND p.subject_id=r.request_id)
        AND NOT EXISTS (SELECT 1 FROM v2_thread_public_appends a
            WHERE a.lead_stream_id=c.stream_id AND a.request_id=r.request_id)"""
    rows = conn.execute(sql) if _live_only(conn) else tags.history_query(conn, sql)
    # DISTINCT in the query would copy the live and archived receipts to a temporary index.
    for thread, stream, request in dict.fromkeys(rows):
        history = _history(conn, request, stream)
        chat = registration(conn, stream, history)
        if not chat or chat["thread_id"] != thread or not _at_admission(conn, chat, history[0]):
            continue
        # An old desk relay never created a human reply duty. Unknown authority,
        # ambiguous attempts and stamped admissions still block close.
        if (not chat["spawn_key"].startswith(thread_chat.DESK_CHAT)
                and history[0]["actor_trusted"] and "_registered_chat" not in json.loads(history[0]["meta_json"])
                and desk_stamp.principal_label(history[0]["actor_stream_id"] or "")[0]
                and winning_claim(conn, history)):
            continue
        attempts = {}
        for row in history:
            attempts.setdefault(row["receipt_id"], []).append(row)
        possible = [attempt for attempt in attempts.values() if not _unsubmitted(attempt)]
        if possible and (not all(map(_unproven, possible)) or _received(conn, stream, history)):
            yield thread, stream, request, history


def chat_input(conn, sources):
    """What the operator sent to the agents of these threads and no thread holds, whatever became of it: stream, ID and place.

    An agent that took a thread over has no served Chat there. All it was sent while it led counts, filed or not, also
    after the next change. What came in the same second as a change counts too. `unfiled_sends` cannot see any of that,
    so the fourth value is when one was sent that is not filed yet."""
    from thread_leads import terms

    return [tuple(row) for row in conn.execute(f"""WITH served AS (
            SELECT stream_id,floor,ceiling FROM {thread_chat.SERVED} WHERE thread_id IN (SELECT value FROM json_each(:sources))),
        chats AS (SELECT *,NULL AS since,NULL AS until FROM served UNION ALL
            SELECT json_extract(value,'$[0]'),0,NULL,json_extract(value,'$[1]'),json_extract(value,'$[2]') FROM json_each(:terms))
        SELECT stream,request,min(place),CASE WHEN since IS NOT NULL AND NOT filed THEN min(sent) END FROM (
            SELECT r.to_stream_id AS stream,r.request_id AS request,r.rowid AS place,r.created_at AS sent,c.since,EXISTS (
                SELECT 1 FROM v2_thread_filing_state p WHERE p.source='reply' AND p.subject_stream=r.to_stream_id
                AND p.subject_id=r.request_id) AS filed
            FROM chats c CROSS JOIN {tags.RECEIPT_TABLE} r ON r.to_stream_id=+c.stream_id AND r.rowid>c.floor
                AND (c.ceiling IS NULL OR r.rowid<=c.ceiling)
            WHERE r.rowid>(SELECT coalesce(max(entries),0) FROM v2_thread_finish_decisions WHERE request_id=:mark)
            AND CASE WHEN c.since IS NULL THEN NOT filed ELSE {tags.second('r.created_at')}>={tags.second('c.since')}
                AND ({tags.second('r.created_at')}<={tags.second('c.until')} OR c.until IS NULL)
                AND NOT EXISTS (SELECT 1 FROM served s WHERE s.stream_id=r.to_stream_id AND r.rowid>s.floor
                    AND (s.ceiling IS NULL OR r.rowid<=s.ceiling)) END
            AND r.actor_trusted=1 AND r.actor_stream_id LIKE 'operator:%'
            AND coalesce(r.reason,'') NOT LIKE 'coalesced_replay:%')
        WHERE NOT EXISTS (SELECT 1 FROM v2_thread_public_appends a WHERE a.lead_stream_id=stream AND a.request_id=request)
        AND NOT EXISTS (SELECT 1 FROM {tags.ROUTE_TABLE} o WHERE o.input_request_id=request)
        GROUP BY 1,2""", dict(sources=json.dumps(sources), terms=json.dumps(terms(conn, sources)), mark=registry.lifecycle.LATER))]


def _binding(conn, stream, generation=None):
    try:
        return thread_chat.send_binding(conn, stream, generation)
    except ValueError:
        return None


def _revision(conn, assignment, request, source, receipts, *, historical=False, read_only=False):
    stream, thread = assignment["stream_id"], assignment["thread_id"]
    event = json.loads(source["event_json"])
    receipt = next((r for r in receipts if tags.proven_receipt(r)), None)
    claim = winning_claim(conn, receipts)
    original = admission(conn, stream, receipts, claim=claim, read_only=read_only)
    if not claim or not original or not receipt or receipt["receipt_id"] != claim["receipt_id"]:
        return None
    home = _home_opening(conn, stream, claim)
    if home and (home["birth"] != source["session_created_at"] or claim is not receipts[0]):
        return None
    meta = json.loads(receipt["meta_json"])
    proof = meta.get("_input_proof") or {}
    if (any(original.get(k) != v for k, v in assignment.items())
            or not historical and original != assignment
            or json.loads(claim["meta_json"]).get("_registered_chat") != meta.get("_registered_chat")
            or proof.get("proof_generation") != assignment["generation"]
            or event.get("receipt_id") != receipt["receipt_id"] or event.get("request_id") != request
            or receipt["actor_stream_id"] != claim["actor_stream_id"]):
        return None
    subject = ("direct_message", stream, request)
    if tags.live_tags(conn, subject) != [("thread", thread)]:
        return None
    tag = conn.execute(f"""SELECT id FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}
        AND retired_at IS NULL AND origin='default'""", subject).fetchone()
    if not tag:
        return None
    return [receipt["receipt_id"], source["event_id"], body_hash(source), receipt["actor_stream_id"], tag[0]]


def _proof(conn, stream, request, *, scope=None):
    """With a scope, a history read ignores receipt copies that name another birth or generation."""
    rows = tags.receipt_rows(conn, request, stream).fetchall()
    if scope:
        rows = [r for r in rows if not (proof := json.loads(r["meta_json"]).get("_input_proof"))
                or (proof.get("proof_session_created_at"), proof.get("proof_generation")) == scope]
    # A Retry carries the same text as the attempt before it.
    claim = winning_claim(conn, rows)
    source = filing._proven_input(conn, rows, stream, tags.archived_event_table(conn), strict=True,
                                  winner=claim and claim["receipt_id"])
    return rows, source


def late_claim_entry(conn, rows, thread_id=None):
    """Resolve a filed claim only with the registered Chat's actual late USER proof."""
    from store import _send_late_proof

    if not any(_send_late_proof(row) and tags.proven_receipt(row) for row in rows):
        return None
    stream, key = rows[0]["to_stream_id"], rows[0]["request_id"]
    claim = winning_claim(conn, rows)
    original = claim and admission(conn, stream, rows, claim=claim, for_filing=True)
    if not original or (thread_id is not None and original["thread_id"] != thread_id):
        return None
    source = filing._proven_input(conn, rows, stream, tags.archived_event_table(conn), winner=claim["receipt_id"])
    if source and _revision(conn, original, key, source, rows):
        return filing.claim_entry(claim)


def _complete(conn, assignment, birth, previous, final, revisions):
    """A landed queue row without its USER can still change the apparent interval."""
    stream = assignment["stream_id"]
    # A Chat that led this thread twice has two floors. The first one sees every row that may count.
    start = conn.execute(f"SELECT min(floor) FROM {thread_chat.SERVED} WHERE stream_id=? AND thread_id=? AND generation=?",
                         (stream, assignment["thread_id"], assignment["generation"])).fetchone()
    if start[0] is None:
        return False
    # Do not re-prove earlier settled turns or unregistered queue entries.
    # Refuse an overfull unresolved window instead of inferring a singleton.
    queued = tags.history_query(conn, f"""SELECT r.request_id FROM {tags.RECEIPT_TABLE} r
        WHERE r.to_stream_id=? AND r.rowid>? AND r.actor_trusted=1 AND r.actor_stream_id LIKE 'operator:%'
          AND r.state='landed' AND r.submission_confirmed=1 AND r.reason='provider_queued'
          AND json_extract(r.meta_json,'$._input_proof.proof_generation')=?
          AND json_extract(r.meta_json,'$._input_proof.proof_session_created_at')=?
          AND (typeof(json_extract(r.meta_json,'$._input_proof.proof_watermark'))<>'integer'
               OR json_extract(r.meta_json,'$._input_proof.proof_watermark')<?)
          AND NOT EXISTS (SELECT 1 FROM v2_thread_native_members m WHERE m.stream=r.to_stream_id
                            AND m.request_id=r.request_id AND m.receipt_id=r.receipt_id)
          AND NOT EXISTS (SELECT 1 FROM {tags.RECEIPT_TABLE} old WHERE old.to_stream_id=r.to_stream_id
                            AND old.request_id=r.request_id AND old.rowid<=?)
        ORDER BY r.rowid DESC LIMIT 101""",
        (stream, start[0], assignment["generation"], birth, final["event_id"] if final else 2**63 - 1, start[0]),
        receipt_stream=stream).fetchall()
    if len(queued) > 100:
        return False
    for row in queued:
        if row["request_id"] in revisions:
            continue
        _, user = _proof(conn, stream, row["request_id"])
        if not user or not previous or user["event_id"] > previous["event_id"]:
            return False
    return True


def _machine_input(conn, event, event_id):
    """Only its own verified delivery makes an input a machine's. An unknown one may be the operator's."""
    from tell_proof import delivery_wire, input_origin, matching_tells, retained_proof

    origin = input_origin(conn, event, event_id, indexed_tells=True)
    if origin["kind"] != "unknown":
        return origin["verified"] and origin["kind"] in ("peer", "service")
    stream, text = event.get("stream_id"), delivery_wire(event)
    if (not stream or not isinstance(text, str) or event.get("request_id") is not None
            or event.get("receipt_id") is not None):
        return False

    # Count matching tells before filtering by kind. Even an unmarked second tell
    # makes ownership unclear, and other notices can carry the operator's words.
    rows = matching_tells(conn, stream, text, limit=2).fetchall()
    if len(rows) != 1 or not conn.execute("""SELECT 1 FROM v2_outbound_notices
            WHERE tell_id=? AND recipient_stream_id=? AND body=?
            AND kind IN ('thread_plus_title','thread_lane','title_nudge','thread_status_reminder','thread_review_notice')""",
            (rows[0]["tell_id"], stream, text)).fetchone():
        return False
    payload = json.loads(rows[0]["reply"])
    delivery = payload["delivery"]
    generation = delivery.get("notification_answer_generation")
    seat = thread_chat._seat_conn(conn, stream)
    if (not seat or not generation or generation != seat["session_generation"] or "proof_generation" in delivery
            or delivery.get("tell_id") != rows[0]["tell_id"] or delivery.get("submission_confirmed") is not True
            or delivery.get("proof_state") != "proven" or type(delivery.get("proof_event_id")) is not int
            or delivery["proof_event_id"] != event_id):
        return False
    delivery.update(proof_generation=generation, proof_session_created_at=seat["created_at"])
    proof = retained_proof(conn, payload)
    return proof is not None and proof.get("proof_event_id") == event_id


def window(conn, assignment, *, final=None, legacy=False, interval=None, read_only=False):
    stream = assignment["stream_id"]
    if final:
        birth = final["session_created_at"]
    else:
        seat = thread_chat._seat_conn(conn, stream)
        if not seat:
            return None
        birth = seat["created_at"]
    interval = interval or boundary.input_window(conn, stream, birth, final=final)
    if interval is None:
        return None
    inputs, previous = interval
    if legacy and len(inputs) != 1:
        return None
    state = "f.reply_state='filed'" if legacy else routing.DIRECT_PENDING
    revisions = {}
    for user in inputs:
        event = json.loads(user["event_json"])
        request = event.get("request_id")
        if event["kind"] != "USER" or not request or not conn.execute(
                f"""SELECT 1 FROM v2_thread_filing_state f WHERE source='reply'
                AND subject_stream=? AND subject_id=? AND {state}""", (stream, request)).fetchone():
            if _machine_input(conn, event, user["event_id"]):
                continue
            return None
        if request in revisions:
            return None
        rows, source = _proof(conn, stream, request, scope=(birth, assignment["generation"]) if read_only else None)
        if source is None or source["event_id"] != user["event_id"]:
            return None
        revision = _revision(conn, assignment, request, user, rows, read_only=read_only)
        if not revision:
            return None
        revisions[request] = revision
    if (len({v[3] for v in revisions.values()}) != 1 or
            not _complete(conn, assignment, birth, previous, final, revisions)):
        return None
    return (stream, birth, previous["event_id"] if previous else 0), revisions


def pending(conn, thread, writer):
    assignment = _binding(conn, writer["stream_id"], writer["generation"])
    if assignment and assignment["thread_id"] == thread and (turn := window(conn, assignment)):
        key, revisions = turn
        return thread_answer.freeze(conn, "native", thread, assignment, writer["stream_id"], revisions,
                                    [json.dumps(key)])


def declare(conn, ledger, fields, writer):
    if not {"message_id", "reply_set", "next_final"} <= fields.keys() <= {
            "message_id", "reply_set", "next_final", "reply_subset"}:
        raise ValueError("thread_reply_invalid")
    anchor = fields["message_id"]
    members, frozen = thread_answer.select(conn, fields, "native", anchor)
    assignment = _binding(conn, writer["stream_id"], writer["generation"])
    if not assignment or assignment != frozen["assignment"] or assignment["parent"] != ledger.composite_stream:
        raise ValueError("thread_lead_unverified")
    digest = fields["reply_set"]
    saved = conn.execute("SELECT * FROM v2_thread_native_declarations WHERE selector=?", (digest,)).fetchone()
    if saved:
        if saved["anchor"] != anchor or json.loads(saved["members"]) != members:
            raise ValueError("thread_reply_conflict")
    else:
        turn = window(conn, assignment)
        if not turn or frozen["revisions"] != turn[1] or frozen["labels"] != [json.dumps(turn[0])]:
            raise ValueError("thread_reply_set_stale")
        if not conn.execute("INSERT OR IGNORE INTO v2_thread_native_declarations VALUES (?,?,?,?,?,?)",
                            (*turn[0], digest, anchor, json.dumps(members))).rowcount:
            raise ValueError("thread_reply_conflict")
    return dict(reply_set=digest, members=members, duplicate=bool(saved))


def _still_its_answer(conn, assignment, admitted, final):
    """An agent answers for a thread as long as it leads it. What it says after that may be about anything."""
    from thread_lifecycle import STATE_EVENTS

    stream, thread = assignment["stream_id"], assignment["thread_id"]
    if registry.canonical_thread_id(conn, thread) != thread or thread_direct.membership(conn, stream):
        return False
    # A time in full seconds leaves the order within its second open, which is a doubt.
    start, said = tags.instant(admitted).replace(microsecond=0), tags.instant(final["event_ts"])
    ends = (tags.instant(at) for at, in conn.execute(f"""SELECT e.created_at FROM v2_thread_events e
        LEFT JOIN v2_thread_lead_events l USING(sequence) WHERE e.thread_id=? AND e.sequence>?
        AND (e.operation IN ('lead_cleared',{STATE_EVENTS})
          OR e.operation='lead_set' AND (l.lead_stream_id<>? OR l.lead_generation<>?))""",
        (thread, assignment["assignment_sequence"], stream, assignment["generation"])))
    return all(end < start or said < (end if said.microsecond else end.replace(microsecond=0)) for end in ends)


def decision(conn, row, archived, windows=None):
    """The turn that answers this message, for the lead that received it, also when it no longer leads."""
    stream, request = row["subject_stream"], row["subject_id"]
    rows, source = _proof(conn, stream, request)
    assignment = source and admission(conn, stream, rows)
    if not assignment:
        return None
    final = filing.first_native_final(conn, source, archived, windows)
    if (not final or tags.instant(final["event_ts"]) > tags.instant(row["happened_at"]) + filing.REPLY_WINDOW
            or not _still_its_answer(conn, assignment, rows[0]["created_at"], final)):
        return None
    if windows is None:
        # Credit can commit an answer between decisions.
        turn = window(conn, assignment, final=final)
    else:
        # A doubtful window is shared too. Keep the full assignment and final so
        # different admissions or conflicting retained copies cannot share proof.
        scope = json.dumps(assignment, sort_keys=True), tuple(final)
        if scope not in windows:
            windows[scope] = window(conn, assignment, final=final)
        turn = windows[scope]
    if not turn or request not in turn[1]:
        return None
    key, revisions = turn
    # Only an answer that names it settles a message the desk has. The end of that turn says nothing about it.
    if any(thread_duties.handed_over(conn, stream, member) for member in revisions):
        return None
    declaration = conn.execute("""SELECT * FROM v2_thread_native_declarations
        WHERE stream=? AND birth=? AND previous=?""", key).fetchone()
    if declaration:
        args = dict(reply_set=declaration["selector"], reply_subset=json.loads(declaration["members"]))
        members, frozen = thread_answer.select(conn, args, "native", declaration["anchor"])
        if frozen["assignment"] != assignment or frozen["revisions"] != revisions or request not in members:
            return None
        selector = declaration["selector"]
    else:
        # One final answers every message of its turn, unless the lead named a set.
        members, selector = list(revisions), "singleton" if len(revisions) == 1 else TURN
    if has_projection(conn, stream, final["event_id"]):
        return None
    return "native", (assignment, final, selector, {k: revisions[k] for k in members})


def legacy_singleton(conn, thread, final, *, read_only=False):
    """Authorize a pre-link read and a silent backfill from the same singleton proof.

    A history read also covers a Chat the desk registered and every operator device."""
    stream = final["stream_id"]
    chat = thread_chat.history_chat(conn, thread, stream) if read_only else thread_chat._plus(conn, thread)
    if not chat or conn.execute(
            "SELECT 1 FROM v2_thread_native_finals WHERE event_id=?", (final["event_id"],)).fetchone():
        return None
    interval = boundary.input_window(conn, stream, final["session_created_at"], final=final)
    if not interval or len(interval[0]) != 1:
        return None
    key = json.loads(interval[0][0]["event_json"]).get("request_id")
    if not key:
        return None
    scope = (final["session_created_at"], chat["generation"]) if read_only else None
    rows, source = _proof(conn, stream, key, scope=scope)
    original = admission(conn, stream, rows, read_only=read_only)
    if not source or not original or original["thread_id"] != thread:
        return None
    turn = window(conn, original, final=final, legacy=True, interval=interval, read_only=read_only)
    if not turn or conn.execute("""SELECT 1 FROM v2_thread_native_declarations
            WHERE stream=? AND birth=? AND previous=?""", turn[0]).fetchone():
        return None
    from thread_reconciliation import _check_projection
    try:
        _check_projection(conn, original, final, {key}, scope=scope)
    except ValueError:
        return None
    return original, final, "legacy-singleton", turn[1], {key}


def has_projection(conn, stream, event):
    # Only an explicit reviewed union may reuse a pre-link projection.
    subject = ("direct_reply", stream, str(event))
    return bool(conn.execute("SELECT 1 FROM v2_thread_native_finals WHERE event_id=?", (event,)).fetchone()
        or conn.execute(f"SELECT 1 FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject).fetchone()
        or conn.execute(f"SELECT 1 FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}", subject).fetchone())


def commit(conn, assignment, final, selector, revisions, prior=()):
    stream, thread = assignment["stream_id"], assignment["thread_id"]
    event_id = final["event_id"]
    conn.execute("INSERT INTO v2_thread_native_finals VALUES (?,?,?,?,?,?)",
                 (event_id, stream, thread, assignment["generation"], selector, body_hash(final)))
    entry = tags.direct_reply_entry(final)
    if not prior:
        if not entry or tags.live_tags(conn, entry.subject):
            raise ValueError("thread_reply_conflict")
        tags.add_tags(conn, entry, [("thread", thread)], origin="default")
    routing.record_member_receipts(conn, stream, event_id, revisions, prior=prior)


def _open_inputs(conn, thread_id):
    """Every direct message of this thread that still waits for an answer, with its filing row if it has one."""
    sources = json.dumps(registry.thread_source_ids(conn, thread_id))
    result = {("direct_message", stream, request): None for thread, stream, request, _ in unfiled_sends(conn)
              if thread in json.loads(sources)}
    for row in conn.execute(f"""SELECT f.* FROM v2_thread_filing_state f
            JOIN v2_thread_tags t ON t.subject_kind='direct_message' AND t.subject_stream=f.subject_stream
                AND t.subject_id=f.subject_id AND t.target_kind='thread' AND t.retired_at IS NULL
            WHERE f.source='reply' AND {routing.DIRECT_PENDING} AND t.target_id IN (SELECT value FROM json_each(?))
            AND NOT EXISTS (SELECT 1 FROM v2_thread_public_appends p WHERE p.lead_stream_id=f.subject_stream
                            AND p.request_id=f.subject_id) ORDER BY f.rowid""", (sources,)):
        result["direct_message", row["subject_stream"], row["subject_id"]] = row
    return result


def answered(conn, stream, request):
    """Whether a stored answer names this direct message."""
    return (conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_thread_native_members'").fetchone() is not None
            and conn.execute("SELECT 1 FROM v2_thread_native_members WHERE stream=? AND request_id=?",
                             (stream, request)).fetchone() is not None)


def provable(conn, subject, row):
    """(assignment, user event, revision) of a message that an answer can settle by its name, or None."""
    _, stream, request = subject
    rows, source = _proof(conn, stream, request) if row else ((), None)
    assignment = source and admission(conn, stream, rows)
    revision = assignment and _revision(conn, assignment, request, source, rows)
    return (assignment, source, revision) if revision else None


def _named(conn, thread_id, final, members):
    """A lead closes its thread in the middle of its turn. It names the messages its stored last answer covers."""
    event = tags.bound_event(conn, final)
    raw = json.loads(event["event_json"]).get("raw") or {} if event else {}
    writer = raw.get("published_by") or {}
    if (raw.get("publish_kind") != "prose" or (raw.get("thread") or {}).get("id") != thread_id
            or not writer.get("stream_id") or not writer.get("generation")):
        raise ValueError("thread_reply_final_invalid")
    credited = {("direct_message", *row) for row in conn.execute(
        "SELECT stream,request_id FROM v2_thread_native_members WHERE event_id=?", (final,))}
    for subject, row in members.items():
        _, stream, request = subject
        proof = provable(conn, subject, row)
        if not proof or proof[1]["event_id"] >= final:
            continue
        if not credited:
            conn.execute("INSERT INTO v2_thread_native_finals VALUES (?,?,?,?,?,?)",
                         (final, event["stream_id"], thread_id, writer["generation"], "named", body_hash(event)))
        routing.record_member_receipts(conn, stream, final, {request: proof[2]})
        credited.add(subject)
    return credited


def credit(conn, thread_id, *, final=None, members=None):
    """Settle the direct messages of a thread that their lead's own final provably answers.

    Returns (credited, unanswered), which together hold every message that was open. `members` limits what
    may be credited. `final` is the stored last answer of a lead that closes the thread, and credits only the
    `members` it names. A doubt leaves the message unanswered. The caller owns the transaction."""
    waiting = _open_inputs(conn, thread_id)
    wanted = set(waiting if members is None else members)
    if final is not None:
        credited = _named(conn, thread_id, final, {} if members is None else
                          {subject: row for subject, row in waiting.items() if subject in wanted})
        return credited, set(waiting) - credited
    archived = tags.archived_event_table(conn)
    credited = set()
    for subject, row in waiting.items():
        if row is None or subject in credited or subject not in wanted:
            continue
        entry = decision(conn, row, archived)
        if not entry:
            continue
        answered = {("direct_message", subject[1], request) for request in entry[1][-1]}
        if answered <= wanted:
            commit(conn, *entry[1])
            credited |= answered
    return credited, set(waiting) - credited
