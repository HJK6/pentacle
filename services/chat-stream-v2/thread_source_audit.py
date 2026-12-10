"""Source coverage from retained notice settlements and authenticated input receipts."""

from collections import Counter, defaultdict
from datetime import timedelta

from retention import RetentionError
from store_assistant_binding import front_desk_aliases_conn
from store_lifecycle_authority import configured
from store_work_lanes import qualified_lead_lane_conn
import thread_delivery_events as delivery_events
import thread_peer_ingress as peer
from thread_source_events import TELL_TABLE, OUTBOX_TABLE, inline_entry, object_json, outbound_subjects
import thread_tags as tags


class SourceCoverage:
    def __init__(self, conn):
        self.conn = conn
        self.groups = {}
        self.seen = set()

    def measure(self, recipient, cohort, path, subjects, gap, *, occurrence=None,
                sender_kind=None, service_id=None, carrier_path=None):
        key = (recipient, cohort, path, sender_kind, service_id, carrier_path)
        for subject in subjects or (None,):
            identity = (recipient, path, subject or occurrence)
            if identity in self.seen:
                continue
            self.seen.add(identity)
            group = self.groups.setdefault(key, {
                "recipient_stream_id": recipient, "cohort": cohort, "path": path, "sender_kind": sender_kind,
                "service_id": service_id, "carrier_path": carrier_path,
                "total": 0, "filed": 0, "placed": 0, "reasons": Counter(), "placement_bases": Counter(),
            })
            group["total"] += 1
            if subject is None:
                group["reasons"][gap] += 1
                continue
            row = self.conn.execute(f"SELECT pointer_json,source_missing FROM v2_thread_entries "
                                    f"WHERE {tags.SUBJECT_MATCH}", subject).fetchone()
            if row is None or row["source_missing"]:
                group["reasons"]["source_unfiled"] += 1
                continue
            group["filed"] += 1
            placement = object_json(object_json(row["pointer_json"]).get("placement"))
            placed = any(placement.get(kind) for kind in ("work_item", "goal", "lane"))
            if not placed:
                placed = any(kind in {"goal", "lane"} for kind, _ in tags.live_tags(self.conn, subject))
            group["placed"] += placed
            if reason := placement.get("unknown") or (None if placed else "source_unplaced"):
                group["reasons"][reason] += 1
            if basis := placement.get("basis"):
                group["placement_bases"][basis] += 1


def _cohorts(conn):
    desk = front_desk_aliases_conn(conn, configured(conn))
    cache = {}

    def classify(recipient):
        if recipient in desk:
            return "front_desk"
        if recipient not in cache:
            seat = tags.seat_assignment(conn, recipient) if recipient else None
            current = seat["generation"] if seat is not None else None
            cache[recipient] = (
                "bound_lead" if current and qualified_lead_lane_conn(conn, recipient, current) else "other"
            )
        return cache[recipient]

    return classify


def _held_inline_source(row, member, delivery, reply):
    """Resolve a typed source from the receipt that admitted this held member."""
    fact = object_json(delivery.get("front_desk_delivery"))
    origin = object_json(delivery.get("notice_source"))
    generation = object_json(member["metadata"]).get("root_generation")
    tell_id = row["tell_id"]
    if (not isinstance(generation, str) or not generation or fact.get("generation") != generation
            or fact.get("recipient") != member["recipient_stream_id"]
            or delivery.get("to_stream_id") != member["recipient_stream_id"]
            or fact.get("id") != member["notice_id"] or fact.get("timing") != "next_wake"
            or fact.get("event_id") != tell_id or delivery.get("tell_id") != tell_id
            or reply.get("tell_id") != tell_id or reply.get("action_committed") is not True
            or delivery.get("delivery_status") != "persisted" or reply.get("delivery_status") != "persisted"):
        return None
    entry = inline_entry(row)
    return entry if entry is not None and origin.get("detail") == entry.detail else None


def _retained_holds(conn, start, members):
    """Use the admission fact and its original receipt, independent of the later paste."""
    witnesses = defaultdict(set)
    if not members:
        return witnesses
    earliest = min(tags.instant(row["created_at"]) for row in members.values()).replace(microsecond=0)

    def record(hold, message):
        if message is None or message.entry.pointer.get("admission_id") != hold:
            return
        member = members[hold]
        if message.entry.author == member["source_stream_id"]:
            witnesses[hold].add((message.entry.subject, "front_desk_held", "peer"))

    tells = conn.execute(f"""SELECT rowid AS filing_rowid,* FROM {TELL_TABLE} WHERE created_at>=?
        AND json_valid(reply) AND json_extract(reply,'$.delivery.front_desk_hold_id') IS NOT NULL""",
        (earliest.timestamp(),))
    for row in tells:
        payload = object_json(row["reply"])
        delivery, reply = object_json(payload.get("delivery")), object_json(payload.get("reply"))
        hold = delivery.get("front_desk_hold_id")
        if isinstance(hold, str) and hold in members and reply.get("front_desk_hold_id") == hold:
            if entry := _held_inline_source(row, members[hold], delivery, reply):
                witnesses[hold].add((entry.subject, entry.detail, None))
            elif start is not None:
                message, _ = peer.tell_status(row, start)
                record(hold, message)

    if start is None:
        return witnesses
    # The receipt's whole-second clock can trail the held notice clock by one second.
    send_floor = tags.timestamp(earliest - timedelta(seconds=1))[:19]
    try:
        sends = tags.history_query(conn, f"""SELECT rowid AS filing_rowid,* FROM {tags.RECEIPT_TABLE}
            WHERE rowid>? AND created_at>=? AND state='accepted' AND delivery='persisted'
            AND reason='front_desk_held'""", (start.receipt_position, send_floor)).fetchall()
        for row in sends:
            hold = object_json(object_json(row["meta_json"]).get("_front_desk_delivery")).get("id")
            if isinstance(hold, str) and hold in members:
                record(hold, peer.send_message(conn, row, start))
    except RetentionError:
        pass  # An unresolved member remains a named source gap.
    return witnesses


def _carrier_lineage(conn, carrier, meta, members):
    """A proved error digest may carry awareness of an earlier digest's exact members."""
    lineage = {carrier["notice_id"]}
    while meta.get("typed_digest") and meta.get("awareness"):
        previous = meta.get("predecessor_notice_id")
        if not isinstance(previous, str) or not previous or previous in lineage:
            break
        row = conn.execute(f"SELECT metadata FROM {OUTBOX_TABLE} WHERE notice_id=? AND kind='error_alert'",
                           (previous,)).fetchone()
        old = object_json(row["metadata"]) if row is not None else {}
        if not old.get("typed_digest") or old.get("member_notice_ids") != members:
            break
        lineage.add(previous)
        meta = old
    return lineage


def _notice_source_rows(conn, since, measure, cohort):
    rows = conn.execute(f"""SELECT * FROM {OUTBOX_TABLE}
        WHERE delivered_at IS NOT NULL AND julianday(delivered_at)>=julianday(?) ORDER BY rowid""", (since,)).fetchall()
    carriers = set()
    matched = set()
    member_rows = []
    for carrier in rows:
        meta = object_json(carrier["metadata"])
        members = meta.get("member_notice_ids")
        if not (meta.get("front_desk_digest") or meta.get("typed_digest")
                or carrier["kind"] == "lane_digest" and members):
            continue
        carrier_id = carrier["notice_id"]
        carriers.add(carrier_id)
        recipient = carrier["recipient_stream_id"]
        if not isinstance(members, list):
            measure(recipient, cohort(recipient), "carrier_reference", (), "carrier_members_unavailable",
                    occurrence=carrier_id)
            continue
        lineage = _carrier_lineage(conn, carrier, meta, members)
        carrier_path = "error_digest" if meta.get("typed_digest") else meta.get("delivery_path")
        if not isinstance(carrier_path, str):
            carrier_path = None
        for identity in members:
            if not isinstance(identity, str) or not identity:
                continue
            row = conn.execute(f"SELECT * FROM {OUTBOX_TABLE} WHERE notice_id=?", (identity,)).fetchone()
            parent = object_json(row["metadata"]).get("folded_into_notice_id") if row is not None else None
            if isinstance(parent, str) and parent in lineage:
                member_rows.append((row, recipient, carrier_path))
                matched.add(identity)
            else:
                measure(recipient, cohort(recipient), "front_desk_held", (), "held_source_unattributed",
                        occurrence=(carrier_id, identity), carrier_path=carrier_path)
    member_rows.extend((row, row["recipient_stream_id"], None)
                       for row in rows if row["notice_id"] not in carriers | matched)
    return member_rows


def _source_notices(conn, since, measure, cohort, start):
    rows = _notice_source_rows(conn, since, measure, cohort)
    holds = _retained_holds(conn, start, {
        row["notice_id"]: row for row, _, _ in rows if row["kind"] == "front_desk_held"
    })
    for row, recipient, carrier_path in rows:
        identity, path = row["notice_id"], row["kind"]
        subjects = outbound_subjects(conn, row)
        gap = "notice_source_unclassified"
        sender_kind = None
        if path == "front_desk_held" and not subjects:
            possible = holds.get(identity, ())
            if len(possible) == 1:
                (subject, path, sender_kind), = possible
                subjects = (subject,)
            gap = "held_source_unattributed"
            logical_id = object_json(row["metadata"]).get("logical_delivery_id")
            if isinstance(logical_id, str) and logical_id and not subjects:
                original = conn.execute(f"SELECT * FROM {OUTBOX_TABLE} WHERE notice_id=?", (logical_id,)).fetchone()
                if original is not None and original["recipient_stream_id"] == row["recipient_stream_id"]:
                    subjects = outbound_subjects(conn, original)
                    if subjects:
                        path = original["kind"]
        measure(recipient, cohort(recipient), path, subjects, gap, occurrence=identity,
                carrier_path=carrier_path, sender_kind=sender_kind)


def _confirmed_tells(conn, since):
    after = tags.instant(since).timestamp()
    return conn.execute(f"""SELECT rowid AS filing_rowid,* FROM {TELL_TABLE} WHERE json_valid(reply)
        AND json_extract(reply,'$.delivery.delivery_status')='delivered'
        AND json_extract(reply,'$.delivery.submission_confirmed')=1
        AND json_extract(reply,'$.reply.submission_confirmed')=1
        AND (created_at>=? OR julianday(json_extract(reply,'$.delivery.proof_event_at'))>=julianday(?)
                           OR julianday(json_extract(reply,'$.delivery.delivery_ack_at'))>=julianday(?))""",
        (after, since, since))


def _tell_sources(conn, since, notice_coverage, direct_coverage, start):
    origins = Counter()
    unattributed = 0
    direct_since = peer.direct_input_start(conn)
    for row in _confirmed_tells(conn, since):
        payload = object_json(row["reply"])
        delivery, reply = object_json(payload.get("delivery")), object_json(payload.get("reply"))
        native, recipient = row["tell_id"], delivery.get("to_stream_id")
        if not isinstance(recipient, str) or not recipient or reply.get("to_stream_id") != recipient:
            unattributed += 1
            continue
        if delivery.get("tell_id") != native or reply.get("tell_id") != native:
            unattributed += 1
            continue
        message, _ = (peer.tell_status(row, start, direct_since=direct_since)
                      if start is not None else (None, False))
        proof = message.entry.pointer if message else {}
        generation = proof.get("recipient_generation", delivery.get("proof_generation"))
        if peer.desk_binding_matches(delivery):
            area = "front_desk"
        elif generation and proof.get("recipient_lane_id"):
            area = "bound_lead"
        elif message and message.unknown is None and (proof.get("direct_input")
                or peer.direct_tell_recipient(row, payload, delivery, reply)):
            area = "other"
        else:
            area = "unattributed"
        sender_kind = delivery.get("sender_kind")
        if not isinstance(sender_kind, str):
            sender_kind = None
        verified = delivery.get("sender_verified") is True
        service = delivery.get("sender_service_id") if sender_kind == "service" and verified else None
        if not isinstance(service, str):
            service = None
        if entry := inline_entry(row):
            typed_service = entry.pointer["source"].get("service_actor")
            if service is None and isinstance(typed_service, str):
                service = typed_service
            notice_coverage.measure(recipient, area, entry.detail, (entry.subject,), "notice_source_unclassified",
                                    occurrence=native, sender_kind=sender_kind, service_id=service)
            path = "typed_inline"
        elif delivery.get("outbound_notice") or delivery.get("notification_answer_generation"):
            # The outbox census owns these source subjects. Its linkage is not
            # inferred from a tell ID which could belong to another attempt.
            path = "outbox_wrapper"
        elif payload.get("advisor_rule_intent"):
            path = "ruling_wrapper"
        else:
            path = "tell"
            gap = ({"operator": "operator_tell_source_out_of_scope",
                    "service": "untyped_service_tell_source_out_of_scope"}.get(sender_kind)
                   if verified else None)
            if peer.authenticated_peer(delivery) and delivery["from_stream_id"] == recipient:
                gap = peer.SELF_TELL_SOURCE_GAP
            if gap is None:
                gap = "tell_recipient_unproved" if area == "unattributed" else "tell_source_unclassified"
            subjects = (message.entry.subject,) if area != "unattributed" and message and not message.unknown else ()
            if subjects and message.entry.kind == "direct_message":
                path = "operator_tell"
                kind, stream, identity = message.entry.subject
                owner = tags.resolve(conn, kind, identity, stream)
                if owner is None or owner.pointer.get("tell_id") != native:
                    subjects, gap = (), "direct_message_identity_collision"
            direct_coverage.measure(recipient, area, path, subjects, gap, occurrence=native,
                                    sender_kind=sender_kind, service_id=service)
        origins[recipient, area, path, sender_kind, service] += 1
    groups = [{"recipient_stream_id": recipient, "cohort": area, "path": path, "sender_kind": sender_kind,
               "service_id": service, "total": count}
              for (recipient, area, path, sender_kind, service), count in origins.items()]
    return groups, unattributed


def _direct_send_sources(conn, since, coverage):
    counts, seen = Counter(), set()
    rows = tags.history_query(conn, f"""SELECT rowid AS receipt_rowid,* FROM {tags.RECEIPT_TABLE}
        WHERE created_at>=? AND state='landed' AND delivery='landed' AND submission_confirmed=1
          AND actor_trusted=1 AND (actor_stream_id LIKE 'operator:%' OR actor_stream_id=to_stream_id)
          AND COALESCE(reason,'') NOT LIKE 'coalesced_replay:%' ORDER BY rowid""", (since[:19],))
    for row in rows:
        if (tags.instant(row["created_at"]) < tags.instant(since)
                or delivery_events.canonical_dispatch_subject(conn, row)):
            continue
        target, request = row["to_stream_id"], row["request_id"]
        identity = target, request
        if identity in seen:
            continue
        seen.add(identity)
        attempts = tags.receipt_rows(conn, request, target).fetchall()
        first = next((candidate for candidate in attempts if peer.landed_send(candidate)), None)
        if first is None or first["receipt_rowid"] != row["receipt_rowid"]:
            continue
        binding = peer.direct_send_input(attempts, row)
        operator = row["actor_stream_id"].startswith("operator:")
        kind = "operator_send" if operator else "authenticated_self_input"
        subject = ("direct_message", target, request) if operator else ("tell", target, "send:" + request)
        proof = object_json(object_json(row["meta_json"]).get("_input_proof"))
        at = tags.instant(row["created_at"])
        desk = object_json(proof.get("front_desk_binding"))
        lead = object_json(proof.get("lane_lead_binding"))
        generation = proof.get("proof_generation")
        area = delivery_events._cohort(conn, target, generation, at,
                                       desk=bool(generation and desk.get("generation") == generation
                                                 and desk.get("stream_id") == target),
                                       lead=bool(generation and lead.get("generation") == generation
                                                 and lead.get("lane_id"))) or "other"
        named = ("operator" if operator else "self")
        if binding is None:
            coverage.measure(target, area, kind, (), "direct_send_authority_unproved",
                             occurrence=row["receipt_id"], sender_kind=named)
            continue
        if not operator:
            counts["compact_producer_proved" if binding.producer == "compact" else "compact_producer_unproved"] += 1
        if operator and request.startswith("tell:"):
            owner = tags.resolve(conn, "direct_message", request, target)
            if owner and owner.pointer.get("tell_id"):
                coverage.measure(target, area, kind, (), "direct_message_identity_collision",
                                 occurrence=row["receipt_id"], sender_kind=named)
                continue
        if not operator:
            stored = conn.execute(f"SELECT author FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}",
                                           subject).fetchone()
            if stored is not None and stored["author"] != binding.actor:
                coverage.measure(target, area, kind, (), "self_input_source_author_unproved",
                                 occurrence=row["receipt_id"], sender_kind=named)
                continue
        coverage.measure(target, area, kind, (subject,), "direct_send_source_unclassified",
                         occurrence=row["receipt_id"], sender_kind=named)
    return dict(counts)


def _native_witnesses(conn, since):
    after = tags.instant(since).timestamp()
    startup = not_requested = unavailable = 0
    for row in conn.execute("""SELECT reason,delivery_evidence,delivery_receipt FROM v2_spawn_outcomes
            WHERE state='delivered' AND updated_at>=?""", (after,)):
        receipt = object_json(row["delivery_receipt"])
        if row["delivery_evidence"] == "not_requested" or (row["reason"] == receipt.get("state") == "not_requested"):
            not_requested += 1
        elif receipt.get("transport") in ("native_argv", "direct", "staged"):
            startup += 1
        else:
            unavailable += 1
    beats = conn.execute("""SELECT count(*) FROM v2_heartbeat_runs WHERE outcome IN ('confirmed','uncertain')
        AND happened_at>=?""", (after,)).fetchone()[0]
    first_beat = conn.execute("SELECT min(happened_at) FROM v2_heartbeat_runs").fetchone()[0]
    return {"startup_prompt": startup, "heartbeat_paste": beats}, {
        "startup_prompt": {"status": "partial" if unavailable else "retained", "unavailable": unavailable,
                           "not_requested": not_requested},
        "heartbeat_paste": {"status": "unavailable" if first_beat is None else "retained_only",
                            "oldest_witness_at": first_beat},
    }


def audit(conn, since):
    after = tags.timestamp(tags.instant(since)) if since is not None else "1970-01-01T00:00:00Z"
    start = peer.activation(conn)
    cohort = _cohorts(conn)
    notices, inputs = SourceCoverage(conn), SourceCoverage(conn)
    _source_notices(conn, after, notices.measure, cohort, start)
    origins, unattributed = _tell_sources(conn, after, notices, inputs, start)

    def measure_send(message):
        entry = message.entry
        recipient = entry.subject[1]
        if message.unknown == "recipient_unverified":
            area = "unattributed"
        else:
            area = "bound_lead" if entry.pointer.get("recipient_lane_id") else "front_desk"
        if message.unknown is None and message.sender_generation:
            inputs.measure(recipient, area, "send", (entry.subject,), "send_source_unclassified", sender_kind="peer")
        else:
            inputs.measure(recipient, area, "send", (), "legacy_send_source_unproved",
                           sender_kind="legacy", occurrence=entry.subject)

    ingress = peer.audit(conn, since, on_send=measure_send)
    try:
        ingress["direct_send_provenance"] = _direct_send_sources(conn, after, inputs)
    except RetentionError:
        ingress["direct_send_provenance"] = {"status": "unavailable"}
    native, witnesses = _native_witnesses(conn, after)
    return ingress, {"groups": list(notices.groups.values()), "tell_origins": origins,
                     "tell_receipt_unattributed": unattributed,
                     "native_gaps": native, "native_witnesses": witnesses}, list(inputs.groups.values())
