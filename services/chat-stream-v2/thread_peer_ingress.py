"""First placement of delivered peer messages on the existing thread ledger."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import json
import re

from claude_jsonl_norm import strip_peer_delivery_envelope
from retention import RetentionError
from store_work_index import effective_membership_ids_conn
from submission_events import COMMITTED_PENDING_PROOF_STATUSES
from tell_proof import trigger_wire
import thread_direct_tell_archive as tell_archive
import thread_tags as tags
from thread_placement import seat_placement, tag_targets
from thread_source_events import inline_entry

TELL_TABLE = "v2_tell_deliveries"
ACTIVATION = "peer_ingress_started"
TELL_CURSOR = "peer_tells"
TELL_WAIT = "peer_tell_pending"
TELL_LABEL = re.compile(r"^(START|GATE|BLOCKER|END)\b")
SELF_TELL_SOURCE_GAP = "verified_self_tell_source_out_of_scope"


@dataclass(frozen=True)
class Activation:
    time: str
    receipt_position: int

    @property
    def second(self):
        # Receipt/proof clocks report whole seconds. The custody positions (sends)
        # and full-precision tell creation time fence input within the first second.
        return tags.instant(self.time).replace(microsecond=0)


@dataclass(frozen=True)
class PeerMessage:
    entry: tags.Entry
    sender_generation: str | None
    unknown: str | None


@dataclass(frozen=True)
class DirectInput:
    recipient: str
    generation: str
    birth: str
    actor: str
    actor_generation: str | None = None
    producer: str | None = None


def activation(conn):
    row = conn.execute("""SELECT happened_at,position FROM v2_thread_filing_state
        WHERE source=? AND subject_stream='' AND subject_id=''""", (ACTIVATION,)).fetchone()
    return Activation(*row) if row else None


def direct_input_start(conn):
    row = conn.execute("""SELECT happened_at FROM v2_thread_filing_state
        WHERE source='direct_input_started' AND subject_stream='' AND subject_id=''""").fetchone()
    return _instant(row[0]) if row else None


def direct_send_started(conn, first_receipt):
    row = conn.execute("""SELECT position FROM v2_thread_filing_state
        WHERE source='direct_input_started' AND subject_stream='' AND subject_id=''""").fetchone()
    return row is not None and int(first_receipt["receipt_rowid"]) > row[0]


def activate(conn, when):
    floor = tags.send_receipt_high_water(conn)
    conn.execute("INSERT INTO v2_thread_filing_state(source,happened_at,position) VALUES (?,?,?)",
                 (ACTIVATION, tags.timestamp(when), floor))
    conn.execute(f"""INSERT INTO v2_thread_filing_state(source,position)
        SELECT ?,coalesce(max(rowid),0) FROM {TELL_TABLE}""", (TELL_CURSOR,))


def _object(value):
    if not isinstance(value, dict):
        return {}
    return value


def _decode(value):
    try:
        return _object(json.loads(value))
    except (TypeError, ValueError):
        return {}


def _instant(value):
    try:
        return tags.instant(value)
    except (TypeError, ValueError, OverflowError):
        return None


def authenticated_peer(source):
    return (source.get("sender_kind") == "peer" and source.get("sender_verified") is True
            and isinstance(source.get("from_stream_id"), str) and bool(source["from_stream_id"])
            and isinstance(source.get("sender_generation"), str) and bool(source["sender_generation"]))


def desk_binding_matches(source, *, require_revision=True):
    binding = _object(source.get("front_desk_binding"))
    generation = source.get("proof_generation")
    return (bool(generation) and binding.get("generation") == generation
            and binding.get("stream_id") == source.get("to_stream_id")
            and (not require_revision or type(binding.get("revision")) is int))


def direct_tell_transport(payload, source):
    return (source.get("outbound_notice") is False
            and not (source.get("notification_answer_generation") or source.get("front_desk_hold_id")
                     or payload.get("advisor_rule_intent")))


def _recipient_proof(source, before):
    target = source.get("to_stream_id")
    generation = source.get("proof_generation")
    birth = _instant(source.get("proof_session_created_at"))
    if (isinstance(target, str) and target and isinstance(generation, str) and generation
            and birth is not None and birth.timestamp() <= before):
        return target, generation, source["proof_session_created_at"]
    return None


def _direct_tell_proof(row, payload, source, reply):
    if (not direct_tell_transport(payload, source) or source.get("to_stream_id") != reply.get("to_stream_id")
            or source.get("tell_id") != row["tell_id"] or reply.get("tell_id") != row["tell_id"]):
        return None
    return _recipient_proof(source, row["created_at"])


def direct_tell_recipient(row, payload, source, reply):
    """Verify retained recipient identity without consulting current routing."""
    if authenticated_peer(source) and (recipient := _direct_tell_proof(row, payload, source, reply)):
        return recipient[:2]
    return None


def operator_tell_input(row, payload, source, reply):
    if source.get("sender_kind") == "operator" and source.get("sender_verified") is True:
        if recipient := _direct_tell_proof(row, payload, source, reply):
            return DirectInput(*recipient, actor="operator")
    return None


def direct_send_input(rows, landed):
    """Read the authenticated actor and recipient from the selected physical attempt."""
    if not landed_send(landed) or landed["actor_trusted"] != 1:
        return None
    attempt = [row for row in rows if row["receipt_id"] == landed["receipt_id"]
               and row["receipt_rowid"] <= landed["receipt_rowid"]]
    target, actor = landed["to_stream_id"], landed["actor_stream_id"]
    if not actor or not attempt or any(
            row["to_stream_id"] != target or row["request_id"] != landed["request_id"]
            or row["actor_trusted"] != 1 or row["actor_stream_id"] != actor for row in attempt):
        return None
    meta = _decode(landed["meta_json"])
    proof = _object(meta.get("_input_proof"))
    at = _instant(landed["created_at"])
    if not at or proof.get("to_stream_id") != target or not (recipient := _recipient_proof(proof, at.timestamp())):
        return None
    metadata = [_decode(row["meta_json"]) for row in attempt]
    for item in metadata:
        previous = _object(item.get("_input_proof"))
        if previous and _recipient_proof(previous, at.timestamp()) != recipient:
            return None
    if actor.startswith("operator:") and proof.get("sender_kind") == "operator" and proof.get("sender_verified") is True:
        return DirectInput(*recipient, actor="operator")
    if actor != target or any(row["from_stream_id"] not in {None, "", actor} for row in attempt):
        return None
    origin = _object(meta.get("_direct_input_origin"))
    producer = origin.get("producer")
    generation = origin.get("actor_generation")
    if (producer and origin.get("actor_stream_id") == actor and generation == recipient[1]
            and all(item.get("_direct_input_origin") == origin for item in metadata)):
        return DirectInput(*recipient, actor=actor, actor_generation=generation, producer=producer)
    return DirectInput(*recipient, actor=actor)


def _message(verb, native, target, time, text, detail, source, *, sender, trusted, pointer,
             lead_lane=None, desk_admitted=False, recipient_proved=False):
    generation = source.get("proof_generation")
    sender_generation = source.get("sender_generation")
    if source.get("sender_kind") in {"operator", "service"} or (trusted and sender == target):
        return None
    verified_sender = (trusted and source.get("sender_kind") == "peer"
                       and isinstance(sender, str) and bool(sender)
                       and isinstance(sender_generation, str) and bool(sender_generation))
    unknown = None
    if (not isinstance(generation, str) or not generation
            or not (recipient_proved or desk_binding_matches(source) or lead_lane or desk_admitted)):
        unknown = "recipient_unverified"
    elif not verified_sender:
        unknown = "sender_unauthenticated"
    entry = tags.Entry(
        ("tell", target, f"{verb}:{native}"), "tell", tags.timestamp(time),
        sender if verified_sender else "", text,
        {**pointer, "recipient_stream_id": target, "recipient_generation": generation,
         "sender_generation": sender_generation if verified_sender else None}, detail,
    )
    return PeerMessage(entry, sender_generation if verified_sender else None, unknown)


def _admitted_peer(verb, native, target, body, fact, *, sender, generation, pointer):
    """A durable decision can identify a peer input before it is pane input."""
    timing = fact.get("timing")
    if (timing not in {"next_wake", "record_only", "dropped"} or fact.get("source_kind") != verb
            or fact.get("event_id") != native or fact.get("recipient") != target or not fact.get("id")
            or not sender or sender == target or not generation
            or fact.get("authenticated_sender") != sender or fact.get("sender_generation") != generation):
        return None
    happened_at = _instant(fact.get("event_time"))
    if happened_at is None or not fact.get("generation"):
        return None
    label = TELL_LABEL.match(body) if verb == "tell" else None
    return _message(verb, native, target, happened_at, body, label[1].lower() if label else "none",
                    {"proof_generation": fact["generation"], "sender_generation": generation, "sender_kind": "peer"},
                    sender=sender, trusted=True, desk_admitted=True,
                    pointer={**pointer, "admission_id": fact["id"], "admission_timing": timing})


def _direct_message(kind, native, time, text, binding, pointer):
    pointer = {**pointer, "recipient_stream_id": binding.recipient,
               "recipient_generation": binding.generation, "recipient_birth": binding.birth,
               "sender_generation": binding.actor_generation, "direct_input": True}
    if binding.producer:
        pointer["producer"] = binding.producer
    entry = tags.Entry((kind, binding.recipient, native), kind, tags.timestamp(time),
                       binding.actor, text, pointer)
    unknown = "sender_generation_unavailable" if kind == "tell" and not binding.actor_generation else None
    return PeerMessage(entry, binding.actor_generation, unknown)


def tell_status(row, start, *, direct_since=None):
    """Return a message or a pending indicator. Terminal exclusions return neither."""
    if row is None or row["created_at"] < tags.instant(start.time).timestamp() or inline_entry(row) is not None:
        return None, False
    payload = _decode(row["reply"])
    source = _object(payload.get("delivery"))
    reply = _object(payload.get("reply"))
    native, target, sender = row["tell_id"], source.get("to_stream_id"), source.get("from_stream_id")
    trusted = source.get("sender_verified") is True and source.get("sender_kind") == "peer"
    lead = _object(source.get("lane_lead_binding"))
    lead_lane = lead.get("lane_id") if trusted and lead.get("generation") == source.get("proof_generation") else None
    if (direct_since is not None and row["created_at"] >= direct_since.timestamp()
            and (operator := operator_tell_input(row, payload, source, reply))):
        status = source.get("delivery_status")
        if not (status == reply.get("delivery_status") == "delivered"
                and source.get("submission_confirmed") is reply.get("submission_confirmed") is True):
            return None, status in COMMITTED_PENDING_PROOF_STATUSES | {"delivered"}
        time = (_instant(source.get("proof_event_at")) or _instant(source.get("delivery_ack_at"))
                or _instant(source.get("delivered_at")))
        if time is None or time < start.second:
            return None, False
        return _direct_message("direct_message", f"tell:{native}", time, trigger_wire(source) or "", operator,
                               {"tell_id": native, "tell_rowid": row["filing_rowid"]}), False
    if (not isinstance(target, str) or not target or source.get("tell_id") != native
            or reply.get("tell_id") != native
            or source.get("outbound_notice") or source.get("notification_answer_generation")
            or payload.get("advisor_rule_intent")
            or source.get("sender_kind") in {"operator", "service"} or (trusted and target == sender)):
        return None, False
    if (trusted and reply.get("delivery_status") == source.get("delivery_status") == "persisted"
            and reply.get("action_committed") is True and (decision := _admitted_peer(
            "tell", native, target, strip_peer_delivery_envelope(trigger_wire(source) or ""),
            _object(source.get("front_desk_delivery")), sender=sender, generation=source.get("sender_generation"),
            pointer={"tell_id": native, "tell_rowid": row["filing_rowid"]}))):
        return decision, False
    attested = source.get("logical_front_desk") or source.get("front_desk_binding") or lead_lane
    direct = direct_tell_recipient(row, payload, source, reply) if not attested else None
    if (reply.get("to_stream_id") != target or source.get("front_desk_hold_id")
            or not (attested or direct)):
        return None, False
    status = source.get("delivery_status")
    if status != "delivered" or source.get("submission_confirmed") is not True:
        return None, status in COMMITTED_PENDING_PROOF_STATUSES | {"delivered"}
    if reply.get("delivery_status") != "delivered" or reply.get("submission_confirmed") is not True:
        return None, False
    time = (_instant(source.get("proof_event_at")) or _instant(source.get("delivery_ack_at"))
            or _instant(source.get("delivered_at")))
    if time is None or time < start.second:
        return None, False
    body = strip_peer_delivery_envelope(trigger_wire(source) or "")
    label = TELL_LABEL.match(body)
    return _message("tell", native, target, time, body, label[1].lower() if label else "none",
                    source, sender=sender, trusted=trusted,
                    pointer={"tell_id": native, "tell_rowid": row["filing_rowid"]}
                    | ({"recipient_lane_id": lead_lane} if lead_lane else {})
                    | ({"recipient_birth": source["proof_session_created_at"]} if direct else {})
                    | ({"receipt_source": row["receipt_source"]} if "receipt_source" in row.keys() else {}),
                    lead_lane=lead_lane, recipient_proved=direct is not None), False


def landed_send(row):
    return (row["state"] == row["delivery"] == "landed" and row["submission_confirmed"] == 1
            and not (row["reason"] or "").startswith("coalesced_replay:"))


def _admitted_send(row):
    return row["state"] == "accepted" and row["delivery"] == "persisted" and row["reason"] == "front_desk_held"


def _send_message(conn, rows, start, *, replay=False):
    if not rows or (not replay and rows[0]["receipt_rowid"] <= start.receipt_position):
        return None
    landed = next((row for row in rows if landed_send(row)), None)
    if landed is None:
        held = next((row for row in rows if _admitted_send(row)), None)
        if held is None or held["actor_trusted"] != 1 or held["actor_stream_id"] != held["from_stream_id"]:
            return None
        fact = _object(_decode(held["meta_json"]).get("_front_desk_delivery"))
        return _admitted_peer(
            "send", held["request_id"], held["to_stream_id"], held["display_text"], fact,
            sender=held["actor_stream_id"], generation=fact.get("sender_generation"),
            pointer={"request_id": held["request_id"], "receipt_rowid": held["receipt_rowid"]},
        )
    from thread_delivery_events import canonical_dispatch_subject
    if canonical_dispatch_subject(conn, landed):
        return None
    time = _instant(landed["created_at"])
    if time is None or time < start.second:
        return None
    target, native, attempt = (landed[key] for key in ("to_stream_id", "request_id", "receipt_id"))
    if ((replay or direct_send_started(conn, rows[0]))
            and (direct := direct_send_input(rows, landed)) and direct.actor != "operator"):
        return _direct_message("tell", f"send:{native}", time, landed["display_text"], direct,
                               {"request_id": native, "receipt_rowid": landed["receipt_rowid"], "receipt_id": attempt})
    for row in rows:
        if row["receipt_id"] != attempt or row["receipt_rowid"] > landed["receipt_rowid"]:
            continue
        source = _object(_decode(row["meta_json"]).get("_input_proof"))
        sender = source.get("from_stream_id")
        trusted = (source.get("sender_verified") is True and landed["actor_trusted"] == 1
                   and sender == landed["actor_stream_id"] == landed["from_stream_id"])
        if source.get("to_stream_id") != target:
            source = {**source, "proof_generation": None}
        lead = _object(source.get("lane_lead_binding"))
        lead_lane = lead.get("lane_id") if trusted and lead.get("generation") == source.get("proof_generation") else None
        if source.get("front_desk_binding") or lead_lane:
            pointer = {"request_id": native, "receipt_rowid": landed["receipt_rowid"]}
            if lead_lane:
                pointer["recipient_lane_id"] = lead_lane
            return _message("send", native, target, time, landed["display_text"], "none", source,
                            sender=sender, trusted=trusted, pointer=pointer, lead_lane=lead_lane)
    return None


def send_message(conn, row, start):
    if (row["filing_rowid"] <= start.receipt_position or not (landed_send(row) or _admitted_send(row))
            or (row["actor_stream_id"] or "").startswith("operator:")):
        return None
    rows = tags.receipt_rows(conn, row["request_id"], row["to_stream_id"]).fetchall()
    message = _send_message(conn, rows, start)
    if message and message.entry.pointer["receipt_rowid"] == row["filing_rowid"]:
        return message
    return None


def retained_tell(conn, native, receipt_source=None):
    receipt_source = _object(receipt_source)
    if receipt_source:
        archived = tell_archive.resolve(conn, receipt_source, native)
        if archived is not None:
            return archived
    row = conn.execute(f"SELECT rowid AS filing_rowid,* FROM {TELL_TABLE} WHERE tell_id=?",
                       (native,)).fetchone()
    if row is not None and receipt_source and row["filing_rowid"] != receipt_source.get("rowid"):
        return None
    return row


def filed_operator_tell(row):
    """A filed direct-input pointer proves delivery, but not the original reservation time."""
    pointer = row["pointer"]
    stream = row["subject_stream"]
    native = pointer.get("tell_id")
    if (row["subject_kind"] != "direct_message" or row["author"] != "operator"
            or pointer.get("direct_input") is not True or pointer.get("recipient_stream_id") != stream
            or not isinstance(native, str) or not native or row["subject_id"] != "tell:" + native
            or type(pointer.get("tell_rowid")) is not int or pointer["tell_rowid"] <= 0
            or not pointer.get("recipient_generation") or not pointer.get("recipient_birth")
            or "receipt_rowid" in pointer):
        return None
    return tags.Entry(("direct_message", stream, row["subject_id"]), "direct_message",
                      row["happened_at"], "operator", "", pointer)


def resolve_operator_tell(conn, identity, stream, *, receipt_source=None):
    start = activation(conn)
    verb, _, native = identity.partition(":")
    if start is not None and verb == "tell" and native:
        message, _ = tell_status(retained_tell(conn, native, receipt_source), start, direct_since=direct_input_start(conn))
        if message and message.entry.subject[0] == "direct_message" and stream in (None, message.entry.subject[1]):
            return message.entry
    return None


def resolve(conn, identity, stream):
    start = activation(conn)
    verb, _, native = identity.partition(":")
    if start is None or not native:
        return None
    if verb == "tell":
        if stream is None:
            entries = conn.execute("""SELECT pointer_json FROM v2_thread_entries
                WHERE subject_kind='tell' AND subject_id=? LIMIT 2""", (identity,)).fetchall()
            if len(entries) > 1:
                raise ValueError("thread_subject_ambiguous")
            entry = entries[0] if entries else None
        else:
            entry = conn.execute(f"SELECT pointer_json FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}",
                                 ("tell", stream, identity)).fetchone()
        receipt_source = _decode(entry[0]).get("receipt_source") if entry else None
        message, _ = tell_status(retained_tell(conn, native, receipt_source), start)
        if message and stream in (None, message.entry.subject[1]):
            return message.entry
    if verb == "send":
        groups = defaultdict(list)
        for row in tags.receipt_rows(conn, native, stream):
            groups[row["to_stream_id"]].append(row)
        entries = []
        for target, rows in groups.items():
            old = conn.execute(f"SELECT pointer_json FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}",
                               ("tell", target, identity)).fetchone()
            pointer = _decode(old[0]) if old else {}
            digest = pointer.get("send_replay_sha")
            replay_key = tell_archive.send_key(conn, digest,
                (target, native, pointer.get("receipt_id"), pointer.get("receipt_rowid"))) if digest else None
            if digest and replay_key is None:
                continue
            if message := _send_message(conn, rows, start, replay=replay_key is not None):
                if replay_key and message.entry.pointer.get("receipt_rowid") != replay_key.receipt_rowid:
                    continue
                entries.append(message.entry)
        if len(entries) > 1:
            raise ValueError("thread_subject_ambiguous")
        return entries[0] if entries else None
    return None


def file_messages(conn, messages, *, snapshot=None):
    filed = []
    for message in messages:
        entry = tags.private_entry(message.entry)
        if entry.kind == "direct_message":
            kind, target, identity = entry.subject
            selected = tags.resolve(conn, kind, identity, target)
            if selected is None or selected.pointer.get("tell_id") != entry.pointer.get("tell_id"):
                continue
        existing = conn.execute(f"SELECT pointer_json FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}",
                                entry.subject).fetchone()
        pointer = _decode(existing["pointer_json"]) if existing else {}
        migrating_self = (entry.pointer.get("direct_input") is True and entry.kind == "tell"
                          and pointer.get("receipt_rowid") == entry.pointer.get("receipt_rowid")
                          and pointer.get("placement", {}).get("unknown") == "sender_unauthenticated")
        if "placement" in pointer and not migrating_self:
            receipt_source = entry.pointer.get("receipt_source")
            if (not receipt_source or pointer.get("receipt_source")
                    or pointer.get("tell_rowid") != receipt_source["rowid"]):
                continue
            placement = pointer["placement"]
            entry = replace(entry, pointer={**pointer, "receipt_source": receipt_source})
        else:
            if snapshot is None:
                snapshot = effective_membership_ids_conn(conn)
            placement = seat_placement(conn, entry.author, message.sender_generation, snapshot,
                                       unknown=message.unknown)
            entry = replace(entry, pointer={**entry.pointer, "placement": placement})
        conn.execute(tags.INSERT_ENTRY + """ ON CONFLICT DO UPDATE SET
            pointer_json=excluded.pointer_json, detail=excluded.detail, author=excluded.author,
            source_missing=0, written_at=excluded.written_at""",
                     entry.values(tags.timestamp()))
        if not tags.live_tags(conn, entry.subject):
            tags.add_tags(conn, entry, tag_targets(placement), origin="default")
        filed.append(entry)
    return filed


def audit(conn, since, *, on_send=None):
    start = activation(conn)
    result = {"activation": start.time if start else None, "total": 0, "placed": 0, "by_reason": {},
              "unfiled": 0, "examples": {}, "tell_coverage": "retained_only", "send_coverage": "retained"}
    if start is None:
        return result
    after = max(tags.instant(since), start.second) if since is not None else start.second
    entries = {}
    for row in conn.execute("""SELECT subject_stream,subject_id,pointer_json FROM v2_thread_entries
            WHERE subject_kind='tell' AND happened_at>=?""", (tags.timestamp(after),)):
        pointer = _decode(row["pointer_json"])
        if not (pointer.get("admission_id") or pointer.get("direct_input")) and (placement := pointer.get("placement")):
            entries[("tell", row["subject_stream"], row["subject_id"])] = placement
    missing = set()
    for row in conn.execute(f"""SELECT rowid AS filing_rowid,* FROM {TELL_TABLE}
            WHERE created_at>=?""", (tags.instant(start.time).timestamp(),)):
        message, _ = tell_status(row, start)
        if (message and not message.entry.pointer.get("admission_id")
                and tags.instant(message.entry.happened_at) >= after and message.entry.subject not in entries):
            missing.add(message.entry.subject)
    try:
        rows = tags.history_query(conn, f"""SELECT rowid AS filing_rowid,* FROM {tags.RECEIPT_TABLE}
            WHERE rowid>? AND created_at>=? AND state='landed' AND delivery='landed'
            AND submission_confirmed=1""", (start.receipt_position, tags.timestamp(after)[:19])).fetchall()
        for row in rows:
            message = send_message(conn, row, start)
            if (message and not message.entry.pointer.get("direct_input")
                    and tags.instant(message.entry.happened_at) >= after):
                if on_send is not None:
                    on_send(message)
                if message.entry.subject not in entries:
                    missing.add(message.entry.subject)
    except RetentionError:
        result["send_coverage"] = "unavailable"
    examples = defaultdict(list)
    counts = Counter()
    for subject, placement in entries.items():
        if placement["lane"]:
            result["placed"] += 1
        else:
            reason = placement["unknown"]
            counts[reason] += 1
            if len(examples[reason]) < 3:
                examples[reason].append(list(subject))
    result.update(total=len(entries) + len(missing), by_reason=dict(counts),
                  unfiled=len(missing), examples=dict(examples))
    return result
