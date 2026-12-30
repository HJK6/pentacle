"""One coverage check at a proved final, one durable claim per original source."""

from hashlib import sha256
import json
import logging
import time

from launch import THREAD_OUTCOME_INSTRUCTION
from store_assistant_binding import _seat_conn
import thread_discussion
import thread_leads
import thread_registry
import thread_remaining as remaining
import thread_review as review
import thread_status as status
import thread_status_enforcement as coverage
import thread_tags as tags

log = logging.getLogger(__name__)
KIND = "thread_status_reminder"
LEAD_MESSAGE = (
    "Check the request and decisions. Has every message from the operator been addressed? "
    "Are all questions answered and promises delivered or handed off with dates? "
    f"{THREAD_OUTCOME_INSTRUCTION} Send the desk the closing list privately.\n\n"
    "Otherwise record what remains, who acts next and by when or on what dependency. "
    "Use a question card for any decision the operator owes. Link the full current plan for approval. "
    "Keep builds, QA and releases in the lane."
)
STALE = "thread_status_reminder_stale"
CURSOR = "thread_status_checked_final"
SOURCE_ERRORS = (TimeoutError, *coverage.SOURCE_ERRORS)
INPUT = "json_extract(event_json,'$.kind') IN ('USER','TELL')"
FINAL = """(json_extract(event_json,'$.kind')='ASSIST_TEXT' AND
    ((json_extract(event_json,'$.raw.transport')='claude-jsonl' AND json_extract(event_json,'$.raw.stop_reason')='end_turn')
    OR (json_extract(event_json,'$.raw.transport')='codex-rollout' AND json_extract(event_json,'$.raw.phase')='final_answer')))"""
CONTROL = "json_extract(event_json,'$.raw.subtype') IN ('provider-turn-error','provider-turn-control')"


def _events(conn, stream, birth, predicate, limit):
    tables = ["main.session_event_tail"]
    archived = tags.archived_event_table(conn)
    if archived:
        tables.append(archived)
    rows = {}
    for table in tables:
        for row in conn.execute(f"""SELECT * FROM {table} WHERE stream_id=? AND session_created_at=?
                AND ({predicate}) AND coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0
                ORDER BY event_id DESC LIMIT ?""", (stream, birth, limit)):
            prior = rows.setdefault(row["event_id"], row)
            if any(prior[field] != row[field] for field in ("event_json", "event_key", "identity")):
                raise ValueError("thread_status_event_proof_conflict")
    return sorted(rows.values(), key=lambda row: row["event_id"], reverse=True)[:limit]


def _kind(row):
    return json.loads(row["event_json"])["kind"]


def _is_final(row):
    event = json.loads(row["event_json"])
    raw = event.get("raw") or {}
    return event["kind"] == "ASSIST_TEXT" and (
        (raw.get("transport") == "claude-jsonl" and raw.get("stop_reason") == "end_turn")
        or (raw.get("transport") == "codex-rollout" and raw.get("phase") == "final_answer"))


def _transcript(row):
    return (json.loads(row["event_json"]).get("raw") or {}).get("source_session_identity")


def _control_turn(row, state):
    event = json.loads(row["event_json"])
    raw = event.get("raw") or {}
    if (event["kind"] == "SYSTEM" and raw.get("transport") == "codex-rollout"
            and raw.get("subtype") == "provider-turn-control" and raw.get("native_turn_state") == state
            and isinstance(raw.get("turn_id"), str) and raw["turn_id"]):
        return raw["turn_id"]
    return None


def _turn(conn, stream, birth):
    rows = _events(conn, stream, birth, f"{INPUT} OR {FINAL} OR {CONTROL}", 8)
    # A Codex task_complete with no error is bookkeeping after its final.
    # Require the native start when it is present, and reject any other
    # intervening or subsequent control rather than guessing a turn boundary.
    completed = rows.pop(0) if rows and _control_turn(rows[0], "task_complete") else None
    if not rows or not _is_final(rows[0]):
        return None
    final = rows.pop(0)
    started = rows.pop(0) if rows and _control_turn(rows[0], "task_started") else None
    # A newly spawned lead can finish its opening instructions without a USER event.
    if rows and _kind(rows[0]) not in {"USER", "TELL"}:
        return None
    source = rows.pop(0) if rows else None
    if source is None and not (json.loads(final["event_json"]).get("text") or "").strip():
        return None
    if started is None and rows and _control_turn(rows[0], "task_started"):
        started = rows.pop(0)
    transcript = _transcript(source if source is not None else final)
    if (not isinstance(transcript, str) or not transcript or _transcript(final) != transcript
            or started is not None and _transcript(started) != transcript
            or completed is not None and (started is None or _transcript(completed) != transcript
                or _control_turn(started, "task_started") != _control_turn(completed, "task_complete"))):
        return None
    previous_completion = rows.pop(0) if rows and _control_turn(rows[0], "task_complete") else None
    previous = rows[0] if rows else None
    if (previous is not None and (not _is_final(previous) or _transcript(previous) != transcript)
            or previous_completion is not None and (previous is None or _transcript(previous_completion) != transcript)
            or source is not None and tags.instant(final["event_ts"]) < tags.instant(source["event_ts"])):
        return None
    return source, final, previous


def _lead(conn, ledger, stream, generation):
    if not coverage.card_exempt(conn, ledger, stream, generation):
        return None
    seat = _seat_conn(conn, stream)
    if (not seat or seat["pane_status"] != "pane_alive" or seat.get("presumed_dead_at")
            or seat.get("offline_since_ts")):
        return None
    identity = thread_leads.lead_thread_of(conn, stream)
    return identity, seat


def _tell_event(conn, tell_id, stream, generation, *, notice_kind="thread_delivery"):
    from outbound_notices import recipient_generation_key
    from tell_proof import retained_proof

    row = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)).fetchone()
    if row is None:
        return None
    payload = json.loads(row[0])
    delivery, reply = payload.get("delivery") or {}, payload.get("reply") or {}
    if (delivery.get("to_stream_id") != stream or delivery.get("submission_confirmed") is not True
            or reply.get("submission_confirmed") is not True or delivery.get("proof_state") != "proven"
            or reply.get("proof_event_id") != delivery.get("proof_event_id")):
        return None
    if delivery.get("notification_answer_generation") == generation:
        # Lead copies use the generation-fenced answer transport. That receipt
        # carries the recipient generation and watermark, while its birth is
        # fixed by the current, exact generation and the anchored native event.
        notice = conn.execute("SELECT * FROM v2_outbound_notices WHERE tell_id=?", (tell_id,)).fetchone()
        seat = _seat_conn(conn, stream)
        if (not notice or notice["kind"] != notice_kind or notice["recipient_stream_id"] != stream
                or json.loads(notice["metadata"]).get(recipient_generation_key(notice_kind)) != generation
                or delivery.get("outbound_notice_id") != notice["notice_id"] or delivery.get("text") != notice["body"]
                or not seat or seat["session_generation"] != generation):
            return None
        anchor = delivery.get("proof_event_id")
        event = tags.bound_event(conn, anchor) if type(anchor) is int else None
        if event is None or event["stream_id"] != stream or event["session_created_at"] != seat["created_at"]:
            return None
        payload = {**payload, "delivery": {**delivery, "proof_generation": generation,
                                           "proof_session_created_at": seat["created_at"]}}
    elif delivery.get("proof_generation") != generation:
        return None
    proof = retained_proof(conn, payload)
    return proof.get("proof_event_id") if proof else None


def _verified_tell_input(conn, source, stream, generation):
    event = json.loads(source["event_json"])
    raw = event.get("raw") or {}
    tell_id = raw.get("tell_id")
    if event["kind"] != "TELL" or not isinstance(tell_id, str) or not tell_id:
        return False
    receipt = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)).fetchone()
    if receipt:
        delivery = json.loads(receipt[0]).get("delivery") or {}
        if (delivery.get("sender_kind") in {"operator", "peer"} and delivery.get("sender_verified") is True
                and _tell_event(conn, tell_id, stream, generation) == source["event_id"]):
            return True
    from receipt_proof import bound_input_proof, _exact_bound_tell

    # Peer sends retain their own authenticated receipt rather than a tell row.
    for receipt in tags.receipt_rows(conn, tell_id, stream):
        if not receipt["submission_confirmed"] or receipt["actor_trusted"] != 1:
            continue
        binding = bound_input_proof(receipt, source["session_created_at"], generation)
        if (binding and binding.get("sender_kind") == "peer" and binding.get("sender_verified") is True
                and binding["proof_event_id"] == source["event_id"] and _exact_bound_tell([source], receipt, binding)):
            return True
    return False


def _copy(conn, identity, subject, stream, generation):
    kind, source_stream, key = subject
    if kind != "operator_message":
        return None
    return conn.execute("""SELECT notice_id FROM v2_thread_lead_deliveries WHERE thread_id=? AND stream_id=?
        AND message_id=? AND lead_stream_id=? AND lead_generation=? AND duty='assistant' AND notice_id IS NOT NULL""",
        (identity, source_stream, key, stream, generation)).fetchone()


def _direct_event(conn, row, stream, generation):
    if row["subject_kind"] != "direct_message" or row["subject_stream"] != stream:
        return None
    from store import physical_send_user_occurrence

    pointer = row["pointer"]
    if pointer.get("tell_id"):
        return _tell_event(conn, pointer["tell_id"], stream, generation)
    receipts = tags.receipt_rows(conn, row["subject_id"], stream).fetchall()
    selected = next((receipt for receipt in receipts if receipt["receipt_rowid"] == pointer.get("receipt_rowid")
                     and tags.direct_receipt(receipt) and receipt["submission_confirmed"] == 1), None)
    if selected is None:
        return None
    proof = json.loads(selected["meta_json"] or "{}").get("_input_proof") or {}
    wire, birth = proof.get("wire_text"), proof.get("proof_session_created_at")
    if proof.get("proof_generation") != generation or not isinstance(wire, str) or not birth:
        return None
    occurrence = physical_send_user_occurrence(conn, stream, (selected["request_id"], selected["receipt_id"]),
                                               wire, scope=(birth, generation))
    return occurrence.anchor if occurrence else None


def _filed_by(conn, identity, row, cutoff):
    if tags.instant(row["written_at"]) > cutoff or tags.instant(row["happened_at"]) > cutoff:
        return False
    subject = tuple(row[field] for field in status.SOURCE_FIELDS)
    tag = conn.execute(f"""SELECT set_at FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH}
        AND target_kind='thread' AND target_id=? AND retired_at IS NULL""", (*subject, identity)).fetchone()
    return tag is None or tags.instant(tag[0]) <= cutoff


def _available(conn, ledger, identity, stream, generation, source, final, previous, history):
    from sessions import operator_user_epoch
    from ledger import NudgeConfig
    from message_envelopes import match_message_envelope
    from tell_proof import delivery_wire

    event = json.loads(source["event_json"])
    event_id = source["event_id"]
    input_at, final_at = tags.instant(source["event_ts"]), tags.instant(final["event_ts"])
    from thread_review_events import enabled
    rolling = enabled(conn)
    quiet_return = (not rolling and previous is not None and
                    (input_at - tags.instant(previous["event_ts"])).total_seconds() > NudgeConfig.from_env().engaged_window_s)
    marker = match_message_envelope(str(delivery_wire(event) or "").split("\n", 1)[0])
    copy_id = marker.get("id") if marker and marker.get("kind") == "notice_marker" else None
    genuine = (operator_user_epoch(event) is not None and not copy_id)
    if not genuine and copy_id:
        # A typed copy must belong to this exact thread and current recipient.
        copy = conn.execute("""SELECT 1 FROM v2_thread_lead_deliveries WHERE notice_id=? AND thread_id=?
            AND lead_stream_id=? AND lead_generation=? AND duty='assistant'""", (copy_id, identity, stream, generation)).fetchone()
        genuine = bool(copy and _tell_event(conn, copy_id, stream, generation) == event_id)
    if not genuine and not copy_id:
        genuine = _verified_tell_input(conn, source, stream, generation)
    if not genuine:
        # A launch instruction is sufficient for an objective reminder only.
        # Never turn an internal notice into a new request for coverage.
        return None if copy_id or history else []

    def available(row):
        subject = tuple(row[field] for field in status.SOURCE_FIELDS)
        if subject[0] == "operator_message" and (subject[1] == "thread:" + identity or conn.execute(
                """SELECT 1 FROM v2_thread_lead_deliveries WHERE thread_id=? AND stream_id=?
                   AND message_id=? AND duty='lead'""", (identity, subject[1], subject[2])).fetchone()):
            return False
        copy = _copy(conn, identity, subject, stream, generation)
        copied_at = _tell_event(conn, copy[0], stream, generation) if copy else None
        # An older filed source can be reviewed in a genuine active turn.
        # The current native input or copy may finish filing during that turn.
        if copied_at == event_id:
            return _filed_by(conn, identity, row, final_at)
        if not quiet_return and _filed_by(conn, identity, row, input_at):
            return not copy or copied_at is not None and copied_at < event_id
        return _direct_event(conn, row, stream, generation) == event_id and _filed_by(conn, identity, row, final_at)

    items = coverage.pending(conn, ledger, identity, stream, history, available=available, unclaimed=True,
                             limit=None if rolling else 10, strict=rolling)
    return None if quiet_return and not items else items


def _save_position(conn, identity):
    return conn.execute("SELECT coalesce(max(rowid),0) FROM v2_thread_status_batches WHERE thread_id=?",
                        (identity,)).fetchone()[0]


def _new_input(conn, identity, stream, frontier, claimed_at):
    from thread_peer_ingress import TELL_TABLE, TELL_CURSOR

    if tags.history_query(conn, f"""SELECT 1 FROM {tags.ROUTE_TABLE}
            WHERE stream_id=? AND event_id>? LIMIT 1""",
            ("thread:" + identity, frontier["routes"])).fetchone():
        return True
    if tags.history_query(conn, f"""SELECT 1 FROM {tags.RECEIPT_TABLE}
            WHERE to_stream_id=? AND rowid>? AND actor_trusted=1 AND actor_stream_id LIKE 'operator:%'
            AND coalesce(reason,'') NOT LIKE 'coalesced_replay:%' LIMIT 1""",
            (stream, frontier["receipts"]), receipt_stream=stream).fetchone():
        return True
    if conn.execute(f"""SELECT 1 FROM {TELL_TABLE}
            WHERE (rowid>? OR created_at>?) AND json_extract(reply,'$.delivery.to_stream_id')=?
            AND json_extract(reply,'$.delivery.sender_kind')='operator' LIMIT 1""",
            (frontier[TELL_CURSOR], claimed_at, stream)).fetchone():
        return True
    for row in status._rows(conn, identity, stream, kinds=coverage.INPUT_KINDS):
        if row["author"] != "operator":
            continue
        position = status._input_position(conn, row)
        if position is None or position[1] > frontier[position[0]]:
            return True
    return False


def _native_final_current(conn, identity, stream, generation, final):
    """Prove no relevant admission or save took place since the native final."""
    from ledger import NudgeConfig
    from thread_peer_ingress import TELL_TABLE

    cutoff = tags.instant(final["event_ts"])
    epoch = cutoff.timestamp()
    if not 0 <= time.time() - epoch <= NudgeConfig.from_env().engaged_window_s:
        return False
    for row in conn.execute("SELECT saved_at FROM v2_thread_status_batches WHERE thread_id=?", (identity,)):
        if tags.instant(row["saved_at"]) >= cutoff:
            return False
    for row in tags.history_query(conn, f"""SELECT created_at,event_id FROM {tags.ROUTE_TABLE}
            WHERE stream_id=?""", ("thread:" + identity,)):
        if row["event_id"] is None or row["event_id"] > final["event_id"] or tags.instant(row["created_at"]) >= cutoff:
            return False
    if conn.execute(f"""SELECT 1 FROM {TELL_TABLE} WHERE created_at>=?
            AND json_extract(reply,'$.delivery.to_stream_id')=?
            AND json_extract(reply,'$.delivery.sender_kind')='operator' LIMIT 1""",
            (epoch, stream)).fetchone():
        return False

    direct = {}
    for row in status._rows(conn, identity, stream, kinds=coverage.INPUT_KINDS):
        if row["author"] != "operator":
            continue
        position = status._input_position(conn, row)
        if position is None or tags.instant(row["happened_at"]) >= cutoff:
            return False
        if position[0] == "routes" and position[1] > final["event_id"]:
            return False
        if position[0] == "receipts" and row["subject_stream"] == stream:
            direct[row["subject_id"]] = row

    # Send receipts can have whole-second timestamps. For an ambiguous
    # same-second admission, require its exact physical input before the final.
    seen = set()
    for row in tags.history_query(conn, f"""SELECT request_id,created_at FROM {tags.RECEIPT_TABLE}
            WHERE to_stream_id=? AND actor_trusted=1 AND actor_stream_id LIKE 'operator:%'
            AND coalesce(reason,'') NOT LIKE 'coalesced_replay:%' ORDER BY rowid""",
            (stream,), receipt_stream=stream):
        key = row["request_id"]
        if key in seen:
            continue
        seen.add(key)
        stamp = tags.instant(row["created_at"])
        if stamp >= cutoff:
            return False
        if stamp.replace(microsecond=0) == cutoff.replace(microsecond=0):
            anchor = _direct_event(conn, direct[key], stream, generation) if key in direct else None
            event = tags.bound_event(conn, anchor) if anchor is not None else None
            if not event or anchor >= final["event_id"] or tags.instant(event["event_ts"]) >= cutoff:
                return False
    return True


def _following_up(conn, ledger, identity, stream, generation):
    """A reminder would itself be a competing input to this lead's next turn."""
    import home_results
    import thread_home_route as routes

    if not routes._installed(conn):
        return False
    # A new Chat can be registered before the next drain copies its binding.
    rows = conn.execute("""SELECT p.value FROM v2_home_route_marks m,
        json_each(m.handover_json,'$.parts') p LEFT JOIN v2_home_discussions d
        ON json_extract(p.value,'$.new')=1 AND d.stream_id=m.stream_id AND d.input_id=m.message_id
            AND d.send_key=json_extract(p.value,'$.request_id')
        WHERE m.stream_id=? AND m.state IN ('forwarding','result_open')
        AND coalesce(json_extract(p.value,'$.thread_id'),d.thread_id)=?
        AND coalesce(json_extract(p.value,'$.binding.stream_id'),d.target)=?
        AND coalesce(json_extract(p.value,'$.binding.generation'),d.target_generation)=?""",
        (ledger.composite_stream, identity, stream, generation))
    for row in rows:
        part = json.loads(row[0])
        if (part.get("service_result") and part.get("ongoing")
                and (part["state"] in ("queued", "sending", "landed") or home_results.pending(part))):
            return True
    return False


def _claim(conn, ledger, identity, stream, generation, items, boundary, *, history, final_at=None):
    from thread_review_events import enabled
    if _following_up(conn, ledger, identity, stream, generation):
        return
    rolling = enabled(conn)
    fresh = {}
    claimed = remaining.claims(conn, identity)

    def untouched(key):
        if key not in claimed:
            return None
        row = conn.execute("""SELECT n.* FROM v2_outbound_notices n
            WHERE n.notice_id=? AND n.recipient_stream_id=? AND n.attempts=0
            AND n.delivered_at IS NULL AND n.lease_owner IS NULL AND n.terminal_at IS NULL
            AND NOT EXISTS(SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=n.tell_id)""",
            (claimed[key], stream)).fetchone()
        if row and json.loads(row["metadata"])["root_generation"] == generation:
            return row

    missing = not boundary.get("quiet") and not any(fact["kind"] == "objective" for fact in history)
    extend = untouched("objective") if missing else None
    objective = missing and ("objective" not in claimed or extend is not None)
    if rolling:
        if remaining.paused(conn, ledger, identity, placement=objective) or remaining.working(ledger, stream):
            return
        history = status._history(conn, identity)[0]
        gaps = remaining.gaps(conn, ledger, identity, stream, history)
        if not boundary.get("quiet") and not gaps:
            gaps = thread_discussion.uncovered(conn, ledger, identity, stream, history)
        # A later turn can renew proofs only until the first delivery attempt.
        for group in gaps.keys() & claimed.keys():
            if group.startswith("exchange:") and not extend:
                extend = untouched(group)
        fresh = {key: source for key, source in gaps.items() if key not in claimed}
    if not items and not fresh and not objective and extend is None:
        return
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn, _outbound_notice_digest

    def subjects(batch):
        return [tuple(item["source"][field] for field in status.SOURCE_FIELDS) for item in batch]

    frontier = status._frontier(conn)
    if frontier is None:
        return
    freshness = {"frontier": frontier, "save_position": _save_position(conn, identity), "claimed_at": time.time() if final_at is None else final_at}
    keys = subjects(items)
    cause = [identity, keys, sorted(fresh)] if rolling else [identity, stream, generation, keys, boundary]
    notice_id = KIND + ":" + sha256(json.dumps(cause, sort_keys=True).encode()).hexdigest()
    existing = None
    if boundary["input_event"] is not None and not boundary.get("quiet"):
        existing = conn.execute("""SELECT * FROM v2_outbound_notices WHERE kind=? AND recipient_stream_id=?
            AND json_extract(metadata,'$.root_generation')=? AND json_extract(metadata,'$.thread_id')=?
            AND json_extract(metadata,'$.input_event')=? LIMIT 1""",
            (KIND, stream, generation, identity, boundary["input_event"])).fetchone()
    if extend and not existing:
        existing = extend
    if existing:
        # An explicit final can occur during the same native turn as another
        # final. Combine only while no recipient input can have started.
        if (existing["attempts"] or existing["lease_owner"] or existing["delivered_at"] or existing["terminal_at"]
                or conn.execute("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (existing["tell_id"],)).fetchone()):
            return
        notice_id = existing["notice_id"]
        previous = json.loads(existing["metadata"])
        if existing is not extend:
            freshness = {name: previous[name] for name in freshness}
        history, _ = status._history(conn, identity)
        if rolling:
            fresh.update({key: gaps[key] for key in previous.get("remaining", {}) if key in gaps})
        items = coverage.pending(conn, ledger, identity, stream, history,
                                 subjects=set(keys + subjects(previous["items"])), limit=None if enabled(conn) else 10)
        keys = subjects(items)
        boundary = {**{name: previous[name] for name in ("input_event", "final_event", "publication_event") if name in previous}, **boundary}
    for subject in keys:
        conn.execute(f"""INSERT INTO {coverage.TABLE}(thread_id,subject_kind,subject_stream,subject_id,reminder_claim)
            VALUES (?,?,?,?,?) ON CONFLICT(thread_id,subject_kind,subject_stream,subject_id) DO UPDATE
            SET reminder_claim=excluded.reminder_claim WHERE {coverage.TABLE}.reminder_claim IS NULL""",
            (identity, *subject, notice_id))
    metadata = {"thread_id": identity, "root_generation": generation, "items": items,
                "lead_stream": stream, "lead_generation": generation,
                "activation": coverage.activation(conn)["saved_at"], **freshness, **boundary}
    if rolling:
        metadata["remaining"] = fresh
        conn.executemany("""INSERT OR IGNORE INTO v2_thread_remaining_claims
            (thread_id,change_key,notice_id) VALUES (?,?,?)""",
            [(identity, key, notice_id) for key in fresh])
        message = LEAD_MESSAGE
    else:
        lines = [f"{item['source']['subject_kind']} {item['source']['subject_stream']} "
                 f"{item['source']['subject_id']}: {item['missing_action']}" for item in items]
        message = (f"Thread {identity}: finish the missing status coverage.\n"
                   f"agent-orch thread-ledger thread status {identity} --json\n" + "\n".join(lines))
    if objective and "objective" not in claimed:
        conn.execute("INSERT INTO v2_thread_remaining_claims(thread_id,change_key,notice_id) VALUES (?,?,?)",
                     (identity, "objective", notice_id))
    if objective and claimed.get("objective", notice_id) == notice_id:
        metadata["objective"] = True
        message += ("\nThis thread has no saved objective yet. Save it and any open checks with\n"
                    f"agent-orch thread-ledger thread update {identity} --key initial --json < changes.json")
    body = ensure_notice_marker(notice_id, message)
    if existing:
        encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
        digest = _outbound_notice_digest(KIND, notice_id, stream, notice_id, body, encoded, "", "")
        conn.execute("UPDATE v2_outbound_notices SET body=?,metadata=?,payload_digest=? WHERE notice_id=?",
                     (body, encoded, digest, notice_id))
    else:
        _insert_outbound_notice_conn(conn, notice_id=notice_id, kind=KIND, dedupe_key=notice_id, tell_id=notice_id,
            recipient_stream_id=stream, body=body, metadata=metadata)
    return notice_id


def _mark_missed(conn, ledger, identity, stream, generation, birth, source, history):
    """Flag an item once if it is still pending after this lead got its reminder and finished a turn that began later."""
    flagged = set()
    for row in conn.execute(f"""SELECT c.*,t.reply,n.metadata,p.event_id FROM {coverage.TABLE} c
            JOIN v2_outbound_notices n ON n.notice_id=c.reminder_claim AND n.delivered_at IS NOT NULL
            LEFT JOIN v2_tell_deliveries t ON t.tell_id=n.tell_id
            LEFT JOIN v2_thread_reminder_proofs p ON p.notice_id=n.notice_id AND p.tell_id=n.tell_id
                AND p.recipient=n.recipient_stream_id AND p.generation=?
            WHERE c.thread_id=? AND c.missed_at IS NULL AND n.recipient_stream_id=? AND n.terminal_at IS NULL""",
            (generation, identity, stream)):
        if json.loads(row["metadata"]).get("lead_generation") != generation:
            continue
        proof = row["event_id"]
        if row["reply"] is not None:
            delivery = json.loads(row["reply"]).get("delivery") or {}
            if delivery.get("to_stream_id") != stream or delivery.get("proof_state") != "proven":
                continue
            proof = delivery.get("proof_event_id")
        if type(proof) is not int or source["event_id"] <= proof:
            continue
        event = tags.bound_event(conn, proof)
        if event and (event["stream_id"], event["session_created_at"]) == (stream, birth):
            flagged.add(tuple(row[field] for field in status.SOURCE_FIELDS))
    if not flagged:
        return
    for item in coverage.pending(conn, ledger, identity, stream, history, subjects=flagged, limit=None):
        conn.execute(f"UPDATE {coverage.TABLE} SET missed_at=? WHERE thread_id=? AND {tags.SUBJECT_MATCH}",
                     (tags.timestamp(), identity, *(item["source"][field] for field in status.SOURCE_FIELDS)))


async def turn_ended(ledger, stream, generation, observed_start, observed_end, *, resume=False):
    if not ledger or not ledger.available:
        return

    from thread_review_events import enabled, changed

    def remember(conn):
        with conn:
            if enabled(conn) and thread_leads.lead_thread_of(conn, stream):
                conn.execute("INSERT OR IGNORE INTO v2_thread_review_turns(stream,generation,started,ended) VALUES (?,?,?,?)",
                             (stream, generation, observed_start, observed_end))

    def visit(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            rolling = enabled(conn)
            if rolling:
                conn.execute("DELETE FROM v2_thread_review_turns WHERE stream=? AND generation=? AND ended=?",
                             (stream, generation, observed_end))
            lead = _lead(conn, ledger, stream, generation)
            if lead is None:
                return
            identity, seat = lead
            if rolling:
                # Resume only the deferred quiet check. An idle transition
                # alone still cannot claim a completed reply.
                conn.execute("""UPDATE v2_thread_review_jobs SET dirty=1,waiting_for_idle=0
                    WHERE thread_id=? AND waiting_for_idle=1""", (identity,))
            turn = _turn(conn, stream, seat["created_at"])
            if turn is None:
                return
            source, final, previous = turn
            start = coverage.activation(conn)
            if (not observed_start <= tags.instant(final["event_ts"]).timestamp() <= observed_end
                    or tags.instant((source or final)["event_ts"]) <= tags.instant(start["saved_at"])):
                return
            old = conn.execute("""SELECT position FROM v2_thread_filing_state WHERE source=?
                AND subject_stream=? AND subject_id=?""", (CURSOR, stream, generation)).fetchone()
            if old and old[0] >= final["event_id"]:
                return
            conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,position)
                VALUES (?,?,?,?) ON CONFLICT(source,subject_stream,subject_id) DO UPDATE SET position=excluded.position""",
                (CURSOR, stream, generation, final["event_id"]))
            history, _ = status._history(conn, identity)
            if source is not None:
                raw = json.loads(source["event_json"]).get("raw") or {}
                if conn.execute("""SELECT 1 FROM v2_outbound_notices n LEFT JOIN v2_tell_deliveries t USING(tell_id)
                        WHERE n.recipient_stream_id=? AND n.kind IN
                            ('thread_status_reminder','thread_review_notice','message_summary_reminder')
                        AND (n.tell_id=? OR CASE WHEN json_valid(t.reply) THEN
                            json_extract(t.reply,'$.delivery.proof_event_id') END=?)""",
                        (stream, raw.get("tell_id"), source["event_id"])).fetchone():
                    return
                _mark_missed(conn, ledger, identity, stream, generation, seat["created_at"], source, history)
                items = _available(conn, ledger, identity, stream, generation, source, final, previous, history)
            else:
                items = []
            if not _native_final_current(conn, identity, stream, generation, final):
                return
            if rolling and (items or not old and review.reader_missing(conn, ledger, identity, stream, history)):
                changed(conn, identity, "final" if items else "unplaced")
            if items is None:
                return
            return _claim(conn, ledger, identity, stream, generation, items,
                          {"input_event": source and source["event_id"], "final_event": final["event_id"]},
                          history=history, final_at=tags.instant(final["event_ts"]).timestamp())
    try:
        if not await ledger.store.read_feature(coverage.enabled):
            return
        if not resume and await ledger.store.read_feature(enabled):
            await ledger.write(remember, settle_on_cancel=True)
        return await ledger.write(visit)
    except Exception:
        log.warning("thread status turn check unavailable stream=%s", stream, exc_info=True)
        if resume:
            def backoff(conn):
                with conn:
                    conn.execute("""UPDATE v2_thread_review_turns SET retry_at=? WHERE stream=? AND generation=? AND ended=?""",
                                 (time.time() + 60, stream, generation, observed_end))
            await ledger.write(backoff)


def explicit_final(conn, ledger, identity, stream, generation, subject, event_id):
    """A failed coverage read never undoes an otherwise valid final reply."""
    if not coverage.enabled(conn):
        return
    conn.execute("SAVEPOINT thread_status_final")
    try:
        _explicit_final(conn, ledger, identity, stream, generation, subject, event_id)
    except Exception:
        conn.execute("ROLLBACK TO thread_status_final")
        from thread_review_events import changed, enabled
        if enabled(conn):
            conn.execute("""INSERT OR IGNORE INTO v2_thread_review_finals
                (thread_id,stream,generation,subject,event_id) VALUES (?,?,?,?,?)""",
                (identity, stream, generation, status._json(subject), event_id))
            changed(conn, identity, "final_unavailable")
        log.warning("thread status final check unavailable stream=%s", stream, exc_info=True)
    finally:
        conn.execute("RELEASE thread_status_final")


def _explicit_final(conn, ledger, identity, stream, generation, subject, event_id):
    lead = _lead(conn, ledger, stream, generation)
    if lead is None or lead[0] != identity:
        return
    history, _ = status._history(conn, identity)
    from thread_review_events import enabled
    items = coverage.pending(conn, ledger, identity, stream, history, subjects={subject}, unclaimed=True,
                             strict=enabled(conn))
    inputs = _events(conn, stream, lead[1]["created_at"], INPUT, 1)
    return _claim(conn, ledger, identity, stream, generation, items,
                  {"input_event": inputs[0]["event_id"] if inputs else None, "publication_event": event_id},
                  history=history)


def check_input(ledger, owner, conn, tell_id, delivery):
    from sessions import VerbError

    notice = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (tell_id,)).fetchone()
    if (notice is None or notice["lease_owner"] != owner or notice["attempts"] != 1
            or notice["delivered_at"] or notice["terminal_at"]):
        raise VerbError(STALE, STALE, phase="not_started")
    try:
        current = notice_current(conn, ledger, notice, delivery["to_stream_id"], delivery["notification_answer_generation"])
    except coverage.SOURCE_ERRORS:
        current = False
    if not current:
        raise VerbError(STALE, STALE, phase="not_started")


def notice_current(conn, ledger, notice, stream, generation):
    meta = json.loads(notice["metadata"])
    start = coverage.activation(conn)
    lead = _lead(conn, ledger, stream, generation) if start else None
    if (not lead or lead[0] != meta["thread_id"] or start["saved_at"] != meta["activation"]
            or (stream, generation) != (meta["lead_stream"], meta["lead_generation"])
            or _following_up(conn, ledger, lead[0], stream, generation)):
        return False
    events = _events(conn, stream, lead[1]["created_at"], INPUT, 1)
    if (events[0]["event_id"] if events else None) != meta["input_event"]:
        return False
    if "final_event" in meta:
        turn = _turn(conn, stream, lead[1]["created_at"])
        if not turn or turn[1]["event_id"] != meta["final_event"]:
            return False
    identity = lead[0]
    from ledger import NudgeConfig

    frontier = meta.get("frontier")
    claimed_at = meta.get("claimed_at")
    now = time.time()
    current_frontier = status._frontier(conn)
    from thread_review_events import enabled
    rolling = enabled(conn)
    if (not isinstance(frontier, dict) or not isinstance(claimed_at, (int, float))
            or (not rolling and not 0 <= now - claimed_at <= NudgeConfig.from_env().engaged_window_s)
            or meta.get("save_position") != _save_position(conn, identity)
            or current_frontier is None
            or any(current_frontier[name] < frontier[name] for name in current_frontier)
            or _new_input(conn, identity, stream, frontier, claimed_at)):
        return False
    subjects = {tuple(item["source"][field] for field in status.SOURCE_FIELDS) for item in meta["items"]}
    claims = {tuple(row[field] for field in status.SOURCE_FIELDS) for row in conn.execute(
        f"SELECT * FROM {coverage.TABLE} WHERE thread_id=? AND reminder_claim=?", (identity, notice["notice_id"]))}
    history, _ = status._history(conn, identity)
    items = coverage.pending(conn, ledger, identity, stream, history, subjects=subjects,
                             limit=None if rolling else 10, strict=rolling)
    if ("remaining" in meta) != rolling:
        return False
    if rolling:
        if remaining.paused(conn, ledger, identity, placement=meta.get("objective")) or remaining.working(ledger, stream):
            return False
        current = remaining.gaps(conn, ledger, identity, stream, history)
        if any(k.startswith("exchange:") for k in meta["remaining"]):
            from thread_lifecycle import input_in_flight
            if input_in_flight(conn, identity, strict=True):
                return False
            current.update(thread_discussion.uncovered(conn, ledger, identity, stream, history))
        assigned = remaining.claims(conn, identity)
        if any(current.get(key) != source or assigned.get(key) != notice["notice_id"]
               for key, source in meta["remaining"].items()):
            return False
    if meta.get("objective") and (any(fact["kind"] == "objective" for fact in history)
            or remaining.claims(conn, identity).get("objective") != notice["notice_id"]):
        return False
    return (bool(subjects or meta.get("remaining") or meta.get("objective"))
            and subjects.issubset(claims) and items == meta["items"])


def retire_unsent(conn):
    conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?
        WHERE kind=? AND delivered_at IS NULL AND terminal_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=v2_outbound_notices.tell_id)""",
        (tags.timestamp(), "thread_status_reminder_disabled", KIND))


def desk_pointer(conn, ledger):
    """The digest names the read. Due threads and missed items are never copied into it."""
    if ledger and ledger.available and coverage.enabled(conn):
        return "agent-orch thread-ledger thread due"


def desk_references(conn, ledger, binding):
    """Only annotate a digest that already has another cause to exist."""
    if not ledger or not ledger.available or not coverage.enabled(conn):
        return []
    from thread_review_events import enabled
    if enabled(conn):
        # The durable per-thread queue is the desk's only omission source.
        return []
    try:
        desk = ledger.composite.owed.binding(conn)
        if (desk.get("stream_id"), desk.get("generation")) != binding:
            return []
        references = []
        for row in conn.execute(thread_registry.CURRENT + " ORDER BY t.thread_id", (ledger.composite_stream,)):
            identity = row["thread_id"]
            if row["state"] != "open" or not coverage.ordinary_scope(conn, ledger, identity):
                continue
            lead = thread_leads.current_lead(conn, identity)
            if lead and _lead(conn, ledger, lead["stream_id"], lead["generation"]):
                continue
            history, _ = status._history(conn, identity)
            for item in coverage.pending(conn, ledger, identity, binding[0], history):
                references.append({"thread_id": identity, **item})
                if len(references) == 10:
                    break
            if len(references) == 10:
                break
        return references
    except coverage.SOURCE_ERRORS:
        return []
