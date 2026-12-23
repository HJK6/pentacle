"""Answer and fact duties share the outbound queue and the last check before input."""

from hashlib import sha256
import json
import logging
import time

from store_assistant_binding import _seat_conn
import thread_leads
import thread_registry
import thread_status as status
import thread_tags as tags
from thread_turn_boundary import INPUT, events as _events, turn as _turn

log = logging.getLogger(__name__)
KIND = "thread_status_reminder"
STALE = "thread_status_reminder_stale"
CURSOR = "thread_status_checked_final"
SOURCE_ERRORS = (TimeoutError, *status.SOURCE_ERRORS)


def _lead(conn, ledger, stream, generation):
    if not status.card_exempt(conn, ledger, stream, generation):
        return None
    seat = _seat_conn(conn, stream)
    if (not seat or seat["pane_status"] != "pane_alive" or seat.get("presumed_dead_at")
            or seat.get("offline_since_ts")):
        return None
    return thread_leads.lead_thread_of(conn, stream), seat


def _tell_event(conn, tell_id, stream, generation):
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
        if (not notice or notice["kind"] != "thread_delivery" or notice["recipient_stream_id"] != stream
                or json.loads(notice["metadata"]).get("root_generation") != generation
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
    from thread_filing import _proven_input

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
    source = _proven_input(conn, receipts, stream, tags.archived_event_table(conn), strict=True)
    return source["event_id"] if source else None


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
    quiet_return = (previous is not None and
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
        return []

    covered = {r[0] for r in conn.execute("""SELECT request_id FROM v2_thread_native_members
        WHERE event_id=? AND stream=?""", (final["event_id"], stream))}

    def available(row):
        subject = tuple(row[field] for field in status.SOURCE_FIELDS)
        if subject[0] == "operator_message" and (subject[1] == "thread:" + identity or conn.execute(
                """SELECT 1 FROM v2_thread_lead_deliveries WHERE thread_id=? AND stream_id=?
                   AND message_id=? AND duty='lead'""", (identity, subject[1], subject[2])).fetchone()):
            return False
        if covered and subject[:2] == ("direct_message", stream):
            # A physical USER was available even if asynchronous filing ran after the final.
            # Only its first default tag may use this exception, never a later retag.
            if subject[2] not in covered:
                return False
            return bool(conn.execute(f"""SELECT 1 FROM v2_thread_tags t
                WHERE {tags.SUBJECT_MATCH} AND t.target_kind='thread' AND t.target_id=?
                AND t.origin='default' AND t.retired_at IS NULL AND t.id=(
                    SELECT min(id) FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH})""",
                (*subject, identity, *subject)).fetchone())
        copy = _copy(conn, identity, subject, stream, generation)
        copied_at = _tell_event(conn, copy[0], stream, generation) if copy else None
        # An older filed source can be reviewed in a genuine active turn.
        # The current native input or copy may finish filing during that turn.
        if copied_at == event_id:
            return _filed_by(conn, identity, row, final_at)
        if not quiet_return and _filed_by(conn, identity, row, input_at):
            return not copy or copied_at is not None and copied_at < event_id
        return _direct_event(conn, row, stream, generation) == event_id and _filed_by(conn, identity, row, final_at)

    subjects = {("direct_message", stream, k) for k in covered} if covered else None
    return status.pending(conn, ledger, identity, stream, history, available=available, unclaimed=True,
                            subjects=subjects)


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
    for row in status._rows(conn, identity, stream, kinds=status.INPUT_KINDS):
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
    for row in status._rows(conn, identity, stream, kinds=status.INPUT_KINDS):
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


# Existing status rows and the outbound notice itself own the claims. A change of
# assignee may change the target of an unsent notice but never its dedupe key.
DUE = "answer_due"
DOWNGRADE = "answering_downgrade"


class NoRecipient(ValueError):
    """A live duty is temporarily without an authorized recipient."""


def due_id(subject):
    return DUE + ":" + sha256(json.dumps(list(subject)).encode()).hexdigest()


def _claimed(conn, identity):
    return conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (identity,)).fetchone()


def _untouched(conn, row, owner=None):
    return (not row["delivered_at"] and not row["terminal_at"] and row["lease_owner"] == owner
            and row["attempts"] == int(owner is not None)
            and not conn.execute("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (row["tell_id"],)).fetchone())


def _project(conn, identity, kind, target, text, meta, *, existing=None):
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn, _outbound_notice_digest

    stream, generation = target
    meta = dict(meta, root_generation=generation)
    body = ensure_notice_marker(identity, text)
    if existing is None:
        _insert_outbound_notice_conn(conn, notice_id=identity, kind=kind, dedupe_key=identity, tell_id=identity,
                                     recipient_stream_id=stream, body=body, metadata=meta)
    else:
        encoded = json.dumps(meta, sort_keys=True, separators=(",", ":"))
        digest = _outbound_notice_digest(kind, existing["dedupe_key"], stream, existing["tell_id"], body,
                                         encoded, existing["source_stream_id"] or "", existing["episode_id"] or "")
        conn.execute("""UPDATE v2_outbound_notices SET recipient_stream_id=?,body=?,metadata=?,payload_digest=?
            WHERE notice_id=? AND payload_digest<>?""", (stream, body, encoded, digest, identity, digest))
    return identity


def _due_target(conn, ledger, meta):
    """Resolve the original member through current authority. Never forward a user body."""
    import store_routing as routing
    import thread_reply_duty as duty
    from store_host_transfer import successor
    from thread_subscription import _desk_recipient

    kind, stream, key = meta["subject"]
    if kind == "operator_message":
        route = conn.execute(f"""SELECT * FROM {tags.ROUTE_TABLE} r WHERE stream_id=? AND input_identity=?
            AND r.dispatch_id=? AND r.delivery_state='landed' AND {routing.pending_input()}""",
            (stream, key, meta["dispatch"])).fetchone()
        if not route or duty.returned(conn, stream, key):
            return False
        held = duty.held(conn, stream, key)
        if not held:
            recipient = successor(conn, route["route_target"], route["route_target_generation"])
            return recipient, routing.pending_replies_command(stream, route["dispatch_id"])
        thread = held["thread_id"]
        if not duty.matches(tags.live_tags(conn, (kind, stream, key)), thread):
            return False
        assignment = thread_leads.current_lead(conn, thread)
        if assignment and thread_leads.lead_may_read(conn, assignment["stream_id"], assignment["generation"], thread):
            return (assignment["stream_id"], assignment["generation"]), (
                f"agent-orch thread-ledger thread pending-replies {thread} --json")
        # The existing delegation-return transaction owns loss escalation.
        return None
    thread = meta["thread_id"]
    if not conn.execute(f"""SELECT 1 FROM v2_thread_filing_state f WHERE source='reply'
            AND subject_stream=? AND subject_id=? AND {routing.DIRECT_PENDING}""", (stream, key)).fetchone():
        return False
    if tags.live_tags(conn, (kind, stream, key)) != [("thread", thread)]:
        return False
    from thread_lifecycle import scheduled_deferral
    if scheduled_deferral(conn, thread):
        return None
    # A disputed native turn has no reopenable send. Only the desk can review it.
    desk = _desk_recipient(conn, ledger.composite, filing_required=False)
    if desk:
        return desk, f"Review unresolved Chat input on thread {thread}. Check the receipt before any action."


def _answer_claim(conn, ledger, meta):
    identity = due_id(meta["subject"])
    existing = _claimed(conn, identity)
    if existing and not _untouched(conn, existing):
        return
    resolution = _due_target(conn, ledger, meta)
    if resolution:
        recipient, instructions = resolution
        return _project(conn, identity, DUE, recipient, "Final answer still pending. " + instructions, meta, existing=existing)


def claim_dispatch(conn, route):
    _answer_claim(conn, None, dict(subject=["operator_message", route["stream_id"], route["input_identity"]],
                                   dispatch=route["dispatch_id"]))


def claim_native(conn, ledger, row, identity):
    return _answer_claim(conn, ledger, dict(subject=["direct_message", row["subject_stream"], row["subject_id"]],
                                            thread_id=identity))


def due_dispatches(conn, stream, now):
    from store_routing import pending_input
    from thread_reply_duty import UNANSWERED_AFTER_SECONDS, landed_at

    # Unacknowledged lead copies already return to the desk on the same tick.
    for route in conn.execute(f"""SELECT r.* FROM {tags.ROUTE_TABLE} r
            WHERE r.stream_id=? AND r.delivery_state='landed' AND r.routing_state='resolved'
            AND r.dispatch_id IS NOT NULL AND json_extract(r.route_json,'$.admission_mode')='direct_primary'
            AND {pending_input()} AND NOT ({pending_input(first=True)})""", (stream,)):
        landed = landed_at(json.loads(route["route_json"]))
        if landed is not None and now - landed >= UNANSWERED_AFTER_SECONDS:
            yield route


def _status_text(identity, items):
    lines = [f"{item['source']['subject_kind']} {item['source']['subject_stream']} "
             f"{item['source']['subject_id']}: {item['missing_action']}" for item in items]
    return (f"Thread {identity}: finish the missing status coverage.\n"
            f"agent-orch thread-ledger thread status {identity} --json\n" + "\n".join(lines))


def _claim(conn, ledger, identity, stream, generation, items, boundary, *, final_at=None):
    if not items:
        return
    def subjects(batch):
        return [tuple(item["source"][field] for field in status.SOURCE_FIELDS) for item in batch]

    frontier = status._frontier(conn)
    if frontier is None:
        return
    freshness = {"frontier": frontier, "save_position": _save_position(conn, identity), "claimed_at": time.time() if final_at is None else final_at}
    keys = subjects(items)
    notice_id = KIND + ":" + sha256(json.dumps([identity, stream, generation, keys, boundary], sort_keys=True).encode()).hexdigest()
    existing = None
    if boundary["input_event"] is not None:
        existing = conn.execute("""SELECT * FROM v2_outbound_notices WHERE kind=? AND recipient_stream_id=?
            AND json_extract(metadata,'$.root_generation')=? AND json_extract(metadata,'$.thread_id')=?
            AND json_extract(metadata,'$.input_event')=? LIMIT 1""",
            (KIND, stream, generation, identity, boundary["input_event"])).fetchone()
    if existing:
        # An explicit final can occur during the same native turn as another
        # final. Combine only while no recipient input can have started.
        if (existing["attempts"] or existing["lease_owner"] or existing["delivered_at"] or existing["terminal_at"]):
            return
        notice_id = existing["notice_id"]
        previous = json.loads(existing["metadata"])
        freshness = {name: previous[name] for name in freshness}
        history, _ = status._history(conn, identity)
        items = status.pending(conn, ledger, identity, stream, history, subjects=set(keys + subjects(previous["items"])))
        keys = subjects(items)
        boundary = {**{name: previous[name] for name in ("input_event", "final_event", "publication_event") if name in previous}, **boundary}
    for subject in keys:
        conn.execute(f"""INSERT INTO {status.TABLE}(thread_id,subject_kind,subject_stream,subject_id,reminder_claim)
            VALUES (?,?,?,?,?) ON CONFLICT(thread_id,subject_kind,subject_stream,subject_id) DO UPDATE
            SET reminder_claim=excluded.reminder_claim WHERE {status.TABLE}.reminder_claim IS NULL""",
            (identity, *subject, notice_id))
    metadata = {"thread_id": identity, "root_generation": generation, "items": items,
                "lead_stream": stream, "lead_generation": generation,
                "activation": status.activation(conn)["saved_at"], **freshness, **boundary}
    return _project(conn, notice_id, KIND, (stream, generation), _status_text(identity, items), metadata,
                    existing=existing)


def _claim_turn(conn, ledger, stream, generation, observed_start, observed_end):
    lead = _lead(conn, ledger, stream, generation)
    if lead is None:
        return
    identity, seat = lead
    turn = _turn(conn, stream, seat["created_at"])
    if turn is None:
        return
    source, final, previous = turn
    request = json.loads(source["event_json"]).get("request_id")
    if request:
        import thread_native
        receipts = tags.receipt_rows(conn, request, stream).fetchall()
        if thread_native.registration(conn, stream, receipts) and not conn.execute(
                "SELECT 1 FROM v2_thread_native_finals WHERE stream=? AND event_id=?",
                (stream, final["event_id"])).fetchone():
            # The filing writer will resolve this turn. Do not consume its cursor here.
            return
    start = status.activation(conn)
    if (not observed_start <= tags.instant(final["event_ts"]).timestamp() <= observed_end
            or tags.instant(source["event_ts"]) <= tags.instant(start["saved_at"])):
        return
    old = conn.execute("""SELECT position FROM v2_thread_filing_state WHERE source=?
        AND subject_stream=? AND subject_id=?""", (CURSOR, stream, generation)).fetchone()
    if old and old[0] >= final["event_id"]:
        return
    conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,position)
        VALUES (?,?,?,?) ON CONFLICT(source,subject_stream,subject_id) DO UPDATE SET position=excluded.position""",
        (CURSOR, stream, generation, final["event_id"]))
    history, _ = status._history(conn, identity)
    items = _available(conn, ledger, identity, stream, generation, source, final, previous, history)
    if not items or not _native_final_current(conn, identity, stream, generation, final):
        return
    return _claim(conn, ledger, identity, stream, generation, items,
                  {"input_event": source["event_id"], "final_event": final["event_id"]},
                  final_at=tags.instant(final["event_ts"]).timestamp())


def registered_final(conn, ledger, assignment, final):
    """Filing can finish after the native turn hook. Reuse its cursor and freshness checks."""
    if not status.enabled(conn):
        return
    conn.execute("SAVEPOINT registered_status")
    try:
        timestamp = tags.instant(final["event_ts"]).timestamp()
        _claim_turn(conn, ledger, assignment["stream_id"], assignment["generation"], timestamp, timestamp)
    except Exception:
        conn.execute("ROLLBACK TO registered_status")
        log.warning("registered final status check unavailable", exc_info=True)
    finally:
        conn.execute("RELEASE registered_status")


async def turn_ended(ledger, stream, generation, observed_start, observed_end):
    if not ledger or not ledger.available:
        return

    def visit(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return _claim_turn(conn, ledger, stream, generation, observed_start, observed_end)
    try:
        if not await ledger.store.read_feature(status.enabled):
            return
        return await ledger.write(visit)
    except Exception:
        log.warning("thread status turn check unavailable stream=%s", stream, exc_info=True)


def explicit_final(conn, ledger, identity, stream, generation, subjects, event_id):
    """A failed coverage read never undoes an otherwise valid final reply."""
    if not status.enabled(conn):
        return
    conn.execute("SAVEPOINT thread_status_final")
    try:
        _explicit_final(conn, ledger, identity, stream, generation, subjects, event_id)
    except Exception:
        conn.execute("ROLLBACK TO thread_status_final")
        log.warning("thread status final check unavailable stream=%s", stream, exc_info=True)
    finally:
        conn.execute("RELEASE thread_status_final")


def _explicit_final(conn, ledger, identity, stream, generation, subjects, event_id):
    lead = _lead(conn, ledger, stream, generation)
    if lead is None or lead[0] != identity:
        return
    history, _ = status._history(conn, identity)
    items = status.pending(conn, ledger, identity, stream, history, subjects=subjects, unclaimed=True)
    inputs = _events(conn, stream, lead[1]["created_at"], INPUT, 1)
    return _claim(conn, ledger, identity, stream, generation, items,
                  {"input_event": inputs[0]["event_id"] if inputs else None, "publication_event": event_id})


def check_input(ledger, owner, conn, tell_id, delivery):
    from sessions import VerbError

    notice = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (tell_id,)).fetchone()
    if (notice is None or notice["lease_owner"] != owner or notice["attempts"] != 1
            or notice["delivered_at"] or notice["terminal_at"]):
        raise VerbError(STALE, STALE, phase="not_started")
    try:
        current = notice_current(conn, ledger, notice, delivery["to_stream_id"], delivery["notification_answer_generation"])
    except status.SOURCE_ERRORS:
        current = False
    if not current:
        raise VerbError(STALE, STALE, phase="not_started")


def notice_current(conn, ledger, notice, stream, generation):
    meta = json.loads(notice["metadata"])
    if notice["kind"] == DUE:
        target = _due_target(conn, ledger, meta)
        if not target or target[0] != (stream, generation):
            return False
        from outbound_notices import ensure_notice_marker
        return notice["body"] == ensure_notice_marker(notice["tell_id"], "Final answer still pending. " + target[1])
    start = status.activation(conn)
    lead = _lead(conn, ledger, stream, generation) if start else None
    if (not lead or lead[0] != meta["thread_id"] or start["saved_at"] != meta["activation"]
            or (stream, generation) != (meta["lead_stream"], meta["lead_generation"])):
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
    if (not isinstance(frontier, dict) or not isinstance(claimed_at, (int, float))
            or not 0 <= now - claimed_at <= NudgeConfig.from_env().engaged_window_s
            or meta.get("save_position") != _save_position(conn, identity)
            or current_frontier is None
            or any(current_frontier[name] < frontier[name] for name in current_frontier)
            or _new_input(conn, identity, stream, frontier, claimed_at)):
        return False
    subjects = {tuple(item["source"][field] for field in status.SOURCE_FIELDS) for item in meta["items"]}
    claims = {tuple(row[field] for field in status.SOURCE_FIELDS) for row in conn.execute(
        f"SELECT * FROM {status.TABLE} WHERE thread_id=? AND reminder_claim=?", (identity, notice["notice_id"]))}
    history, _ = status._history(conn, identity)
    items = status.pending(conn, ledger, identity, stream, history, subjects=subjects)
    return bool(subjects) and subjects.issubset(claims) and items == meta["items"]


def retire_unsent(conn):
    conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?
        WHERE kind=? AND delivered_at IS NULL AND terminal_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=v2_outbound_notices.tell_id)""",
        (tags.timestamp(), "thread_status_reminder_disabled", KIND))


def desk_references(conn, ledger, binding):
    """Only annotate a digest that already has another cause to exist."""
    if not ledger or not ledger.available or not status.enabled(conn):
        return []
    try:
        desk = ledger.composite.owed.binding(conn)
        if (desk.get("stream_id"), desk.get("generation")) != binding:
            return []
        references = []
        for row in conn.execute(thread_registry.CURRENT + " ORDER BY t.thread_id", (ledger.composite_stream,)):
            identity = row["thread_id"]
            if row["state"] != "open" or not status.ordinary_scope(conn, ledger, identity):
                continue
            lead = thread_leads.current_lead(conn, identity)
            if lead and _lead(conn, ledger, lead["stream_id"], lead["generation"]):
                continue
            history, _ = status._history(conn, identity)
            for item in status.pending(conn, ledger, identity, binding[0], history):
                references.append({"thread_id": identity, **item})
                if len(references) == 10:
                    break
            if len(references) == 10:
                break
        return references
    except status.SOURCE_ERRORS:
        return []


def _fact_projection(conn, ledger, row, meta, *, downgrade=False):
    """Reconcile legacy claims by source, retaining the old reader's wire format."""
    identity = meta["thread_id"]
    start = status.activation(conn)
    lead = thread_leads.current_lead(conn, identity)
    if not start or start["saved_at"] != meta["activation"]:
        return
    if not lead:
        raise NoRecipient("thread_notice_no_lead")
    stream, generation = lead["stream_id"], lead["generation"]
    eligible = _lead(conn, ledger, stream, generation)
    if not eligible or eligible[0] != identity:
        raise NoRecipient("thread_notice_ineligible")
    claimed = {tuple(r) for r in conn.execute(f"""SELECT subject_kind,subject_stream,subject_id
        FROM {status.TABLE} WHERE thread_id=? AND reminder_claim=?""", (identity, row["notice_id"]))}
    subjects = {tuple(item["source"][field] for field in status.SOURCE_FIELDS) for item in meta["items"]}
    history, _ = status._history(conn, identity)
    items = status.pending(conn, ledger, identity, stream, history, subjects=subjects & claimed)
    if not items:
        return
    moved = (meta["lead_stream"], meta["lead_generation"]) != (stream, generation)
    # An unrelated later input still invalidates a stale reminder. Only authorized
    # membership changes or a proven transfer can change a pending envelope.
    if not moved and items == meta["items"] and not (downgrade and len(items) > 10):
        return
    if moved:
        inputs = _events(conn, stream, eligible[1]["created_at"], INPUT, 1)
        meta.update(input_event=inputs[0]["event_id"] if inputs else None, lead_stream=stream,
                    lead_generation=generation, frontier=status._frontier(conn), claimed_at=time.time())
        meta.pop("final_event", None)
    meta.update(save_position=_save_position(conn, identity))
    # One old status notice can prove at most ten claims at delivery.
    limit = 10 if downgrade else len(items)
    for pos in range(0, len(items), limit):
        batch = items[pos:pos + limit]
        notice = row["notice_id"]
        if pos:
            notice += f":{pos}"
            for item in batch:
                key = tuple(item["source"][field] for field in status.SOURCE_FIELDS)
                changed = conn.execute(f"""UPDATE {status.TABLE} SET reminder_claim=?
                    WHERE thread_id=? AND {tags.SUBJECT_MATCH} AND reminder_claim=?""",
                    (notice, identity, *key, row["notice_id"]))
                if changed.rowcount != 1:
                    raise ValueError("thread_notice_conflict")
        _project(conn, notice, KIND, (stream, generation), _status_text(identity, batch),
                 dict(meta, items=batch), existing=None if pos else row)


def refresh(conn, ledger, identity, *, owner=None, downgrade=False):
    row = _claimed(conn, identity)
    if not row or not _untouched(conn, row, owner):
        return None
    meta = json.loads(row["metadata"])
    if row["kind"] == KIND:
        _fact_projection(conn, ledger, row, meta, downgrade=downgrade)
    else:
        target = _due_target(conn, ledger, meta)
        if target is None:
            raise NoRecipient("thread_notice_deferred")
        if target:
            recipient, instructions = target
            _project(conn, identity, DUE, recipient, "Final answer still pending. " + instructions, meta, existing=row)
    return dict(_claimed(conn, identity))


def quiesce(conn, ledger, *, downgrade):
    """Only under the operator's writer and queue pause, before either version resumes."""
    rows = conn.execute("""SELECT * FROM v2_outbound_notices WHERE kind IN (?,?) AND delivered_at IS NULL
        AND (terminal_at IS NULL OR terminal_reason=?) ORDER BY notice_id""", (KIND, DUE, DOWNGRADE)).fetchall()
    for row in rows:
        identity = row["notice_id"]
        if row["terminal_reason"] == DOWNGRADE:
            if downgrade:
                continue
            conn.execute("""UPDATE v2_outbound_notices SET terminal_at=NULL,terminal_reason=NULL
                WHERE notice_id=? AND attempts=0 AND lease_owner IS NULL AND NOT EXISTS
                (SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?)""", (identity, row["tell_id"]))
        try:
            current = refresh(conn, ledger, identity, downgrade=downgrade)
        except NoRecipient:
            # Only untouched claims reach projection. Hold them across the
            # old sender and let the new one recheck when a lead appears.
            current = row
            pause = True
        else:
            pause = row["kind"] == DUE
        if not current:
            raise ValueError("thread_notice_uncertain")
        if downgrade and pause:
            # An old daemon cannot recheck the new duty at paste time.
            conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=? WHERE notice_id=?",
                         (tags.timestamp(), DOWNGRADE, identity))
