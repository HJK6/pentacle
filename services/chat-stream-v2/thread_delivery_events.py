"""Project retained delivery decisions without participating in transport."""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import time

from submission_events import COMMITTED_PENDING_PROOF_STATUSES
import outcome_custody
import store_lifecycle_authority
from store_work_lanes import OPEN_WORK_STATES, _session_conn, qualified_lead_lane_conn
import thread_direct_tell_archive as tell_archive
import thread_peer_ingress as peer
import thread_tags as tags

OUTBOX = "v2_outbound_notices"
TELLS = "v2_tell_deliveries"
SUBJECT = "delivery"
OUTBOX_CURSOR = "delivery_outbox"
OUTBOX_ROLLOUT_AT = datetime(2026, 12, 9, 18, 36, 1, tzinfo=timezone.utc)
OUTBOX_ROLLOUT_STATE = "delivery_outbox_rollout"
ORDINARY_RECEIPT_ROLLOUT_STATE = "delivery_ordinary_receipt_rollout"
OUTBOX_WAIT = "delivery_outbox_pending"
TELL_CURSOR = "delivery_tells"
TELL_WAIT = "delivery_tells_pending"
DIRECT_TELL_BACKFILL = "direct_tell_recipient_backfill"
HOLD_LINK = "delivery_held_receipt"
RECORD_ONLY_CURSOR = "delivery_record_only_events"
PAGE = 200


def initialize(conn):
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_record_only_send
        ON session_event_tail(event_id) WHERE identity GLOB 'assistant-ingress:send:*'""")
    started_at = tags.timestamp()
    conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,happened_at)
        VALUES (?,?)""", (ORDINARY_RECEIPT_ROLLOUT_STATE, started_at))
    initialized = conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,happened_at)
        VALUES (?,?)""", (OUTBOX_ROLLOUT_STATE, started_at)).rowcount
    if initialized:
        cursor = _state(conn, OUTBOX_CURSOR)
        position = outbox_rollout_position(conn, cursor["position"] if cursor else 0)
        _put_state(conn, OUTBOX_CURSOR, "", position=position)


def outbox_rollout_position(conn, position):
    """Skip retained history before the first Slice 1 outbox admission."""
    # SQLite rounds fractional seconds. Use its filter as a superset and
    # compare the retained timestamp exactly before selecting the first row.
    rows = conn.execute(f"""SELECT rowid,created_at FROM {OUTBOX}
        WHERE julianday(created_at)>=julianday(?) ORDER BY rowid""", (tags.timestamp(OUTBOX_ROLLOUT_AT),))
    for row in rows:
        if _outbox_rollout_eligible(row):
            return max(position, row["rowid"] - 1)
    (tail,) = conn.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {OUTBOX}").fetchone()
    return max(position, tail)


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _when(value):
    try:
        if isinstance(value, (float, int)):
            return datetime.fromtimestamp(value, timezone.utc)
        return tags.instant(value)
    except (ValueError, TypeError, OverflowError):
        return None


Subject = tuple[str, str, str]


def _subject(identity):
    return (SUBJECT, "", identity)


def _entry_row(conn, subject):
    return conn.execute(f"SELECT * FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject).fetchone()


def _source_tuple(value):
    if isinstance(value, (list, tuple)) and len(value) == 3 and all(isinstance(x, str) for x in value):
        return tuple(value)
    return None


def _no_source(conn, row):
    return ()


@dataclass(frozen=True)
class SourceJoins:
    outbound: Callable[..., tuple[Subject, ...]] = _no_source
    inline: Callable[..., Subject | None] = _no_source


@dataclass(frozen=True)
class Decision:
    identity: str
    happened_at: datetime
    recipient: str
    generation: str | None
    cohort: str
    disposition: str
    outcome: str
    path: str
    sources: tuple[Subject, ...]
    witness: dict
    sender_kind: str | None = None
    service_id: str | None = None
    gap: str | None = None
    settled_at: datetime | None = None

    @property
    def subject(self):
        return _subject(self.identity)

    def entry(self, placement):
        failure = self.outcome == "undeliverable"
        words = f"{self.disposition.replace('_', ' ')} {self.path.replace('_', ' ')}"
        if attempt := self.witness.get("attempted_delivery_failure"):
            reason = attempt["settlement_basis"].replace("_", " ")
            words = f"Delivery proof unavailable ({reason})"
        return tags.Entry(
            self.subject, "failure" if failure else SUBJECT, tags.timestamp(self.happened_at),
            "daemon", words,
            {**self.witness, "recipient_stream_id": self.recipient,
             "recipient_generation": self.generation, "cohort": self.cohort,
             "disposition": self.disposition, "outcome": self.outcome, "path": self.path,
             "sources": self.sources, "placement": placement,
             **({"settled_at": tags.timestamp(self.settled_at)} if self.settled_at else {}),
             **({"sender_kind": self.sender_kind} if self.sender_kind else {}),
             **({"service_id": self.service_id} if self.service_id else {}),
             **({"source_gap": self.gap} if self.gap else {}),
             **({"source_delivery": self.identity} if failure else {})},
            "delivery" if failure else self.disposition,
        )


def _desk_name(conn):
    spec = store_lifecycle_authority.configured(conn)
    return spec["name"] if spec else None


class LeadHistory:
    """Who led which lane when, read once for all expected recipients.

    One instance serves one transaction that writes no lane event. `recipients` names the
    seats it will be asked about; another seat costs one more read."""

    def __init__(self, conn, recipients=tuple):
        self.conn = conn
        self.recipients = recipients
        self.events = {}
        self.changes = {}

    def _read(self, streams):
        self.events.update((stream, []) for stream in streams)
        if len(streams) == 1:
            [sought], match = streams, "?1 IN (lead,prior,source,target)"
        else:
            sought, named = json.dumps(list(streams)), "(SELECT value FROM json_each(?1))"
            match = f"lead IN {named} OR prior IN {named} OR source IN {named} OR target IN {named}"
        rows = self.conn.execute(f"""SELECT lane_id,operation,payload_json,created_at,
                   json_extract(payload_json,'$.lead.stream_id') AS lead,
                   json_extract(payload_json,'$.prior_lead.stream_id') AS prior,
                   json_extract(payload_json,'$.from.stream_id') AS source,
                   json_extract(payload_json,'$.to.stream_id') AS target
            FROM v2_work_lane_events
            WHERE operation IN ('adopt','set_lead','lead_handoff','lead_lost') AND json_valid(payload_json)
              AND ({match})""", (sought,))
        for row in rows:
            for stream in {row["lead"], row["prior"], row["source"], row["target"]} & streams:
                self.events[stream].append(row)

    def _changes(self, stream):
        if stream not in self.changes:
            if stream not in self.events:
                self._read({stream} if self.events else {stream, *self.recipients()})
            changes = self.changes[stream] = []
            for row in self.events[stream]:
                payload = _object(row["payload_json"])
                handoff = row["operation"] == "lead_handoff"
                incoming = _object(payload.get("to" if handoff else "lead"))
                outgoing = _object(payload.get("from" if handoff else "prior_lead"))
                changes.append((row["lane_id"], _when(row["created_at"]), incoming, outgoing))
        return self.changes[stream]

    def bound(self, stream, generation, at):
        """Use an actual binding transition when the current lane moved on."""
        if not generation:
            return False
        candidates = set()
        for lane, changed_at, incoming, outgoing in self._changes(stream):
            binding = incoming if changed_at <= at else outgoing
            if (binding.get("stream_id"), binding.get("generation")) == (stream, generation):
                candidates.add(lane)
        return any(self._led_open(lane, stream, generation, tags.timestamp(at)) for lane in candidates)

    def _led_open(self, lane, stream, generation, stamp):
        before = self.conn.execute("""SELECT operation,payload_json,next_state FROM v2_work_lane_events
            WHERE lane_id=? AND operation IN ('adopt','set_lead','lead_handoff','lead_lost')
              AND julianday(created_at)<=julianday(?) ORDER BY created_at DESC,rowid DESC LIMIT 1""",
                                   (lane, stamp)).fetchone()
        if before is None:
            return False
        payload = _object(before["payload_json"])
        binding = _object(payload.get("to") if before["operation"] == "lead_handoff" else payload.get("lead"))
        if (binding.get("stream_id"), binding.get("generation")) != (stream, generation):
            return False
        state = self.conn.execute("""SELECT next_state FROM v2_work_lane_events WHERE lane_id=?
            AND next_state IS NOT NULL AND julianday(created_at)<=julianday(?)
            ORDER BY created_at DESC,rowid DESC LIMIT 1""", (lane, stamp)).fetchone()
        return bool(state and state[0] in OPEN_WORK_STATES)


def _cohort(conn, stream, generation, at, *, desk=False, lead=False, current_lead=True, leads=None):
    if desk:
        return "front_desk"
    if lead:
        return "bound_lead"
    if not stream:
        return None
    name = _desk_name(conn)
    stamp = tags.timestamp(at)
    if name:
        # Reconstruct the primary binding from the nearest recorded boundary.
        # The next old binding covers the interval before the first transition.
        change = conn.execute(
            """SELECT new_binding_json FROM v2_assistant_rebind_audit
               WHERE binding_name=? AND outcome='ok' AND new_binding_json IS NOT NULL
                 AND julianday(created_at)<=julianday(?)
               ORDER BY audit_id DESC LIMIT 1""", (name, stamp),
        ).fetchone()
        if change is None:
            change = conn.execute(
                """SELECT old_binding_json FROM v2_assistant_rebind_audit
                   WHERE binding_name=? AND outcome='ok' AND julianday(created_at)>julianday(?)
                   ORDER BY audit_id LIMIT 1""", (name, stamp),
            ).fetchone()
        binding = _object(change[0]) if change else {}
        if change is None:
            current = conn.execute(
                "SELECT stream_id,generation FROM v2_assistant_direct_binding WHERE name=?", (name,),
            ).fetchone()
            binding = dict(current) if current else store_lifecycle_authority.configured(conn)["env_binding"]
        if binding.get("stream_id") == stream and (not generation or binding.get("generation") == generation):
            return "front_desk"
    if (leads or LeadHistory(conn)).bound(stream, generation, at):
        return "bound_lead"
    if not current_lead:
        return None
    seat = _session_conn(conn, stream)
    if not generation and seat is not None:
        generation = seat.get("session_generation")
    if qualified_lead_lane_conn(conn, stream, generation):
        return "bound_lead"
    return None


def canonical_dispatch_subject(conn, row):
    """Identify the physical receipt of a retained canonical operator route."""
    stream, request = row["to_stream_id"], row["request_id"]
    route = tags.history_query(conn, f"SELECT * FROM {tags.ROUTE_TABLE} WHERE dispatch_id=? AND route_target=?",
                               (request, stream)).fetchone()
    if route is None or (entry := tags.operator_entry(route)) is None:
        return None
    proof = _send_origin(_physical_send_rows(conn, row), row)
    if proof.get("to_stream_id") != stream or not proof.get("proof_generation"):
        return None
    if route["route_target_generation"] and proof["proof_generation"] != route["route_target_generation"]:
        return None
    from_composite = row["from_stream_id"] == route["stream_id"] == row["actor_stream_id"]
    marked_dispatch = proof.get("front_desk_dispatch_id") == request
    if from_composite or marked_dispatch:
        return entry.subject
    return None


def _tell_payload(row):
    envelope = _object(row["reply"])
    return _object(envelope.get("delivery")), _object(envelope.get("reply"))


def _proof_fields(proof):
    return {key: proof[key] for key in (
        "proof_event_id", "proof_event_at", "proof_generation", "proof_state",
        "submission_confirmed", "submission_attempts", "delivery_ack_at",
    ) if proof.get(key) is not None}


def _outbox_for_tell(conn, identity):
    return conn.execute(f"SELECT * FROM {OUTBOX} WHERE tell_id=?", (identity,)).fetchone()


def _tell_sources(conn, row, fact, target, joins, *, direct_operator=None):
    typed = joins.inline(conn, row)
    if typed:
        return (typed,), None
    if peer.authenticated_peer(fact) and fact["from_stream_id"] == target:
        return (), peer.SELF_TELL_SOURCE_GAP
    if fact.get("sender_kind") == "operator":
        if direct_operator:
            subject = ("direct_message", target, f"tell:{row['tell_id']}")
            owner = tags.resolve(conn, subject[0], subject[2], subject[1])
            if owner and owner.pointer.get("tell_id") == row["tell_id"]:
                return (subject,), None
            return (), "direct_message_identity_collision"
        return (), "operator_tell_source_out_of_scope"
    if fact.get("sender_kind") == "service" and fact.get("sender_verified") is True:
        return (), "untyped_service_tell_source_out_of_scope"
    subject = ("tell", target, "tell:" + row["tell_id"])
    if fact.get("sender_kind") in {"peer", "unknown"} or _entry_row(conn, subject) is not None:
        return (subject,), None
    return (), "tell_source_unavailable"


def tell_decision(conn, row, start, joins, *, notice_key_checked=False, leads=None):
    if row is None:
        return None
    fact, reply = _tell_payload(row)
    identity = row["tell_id"]
    target = fact.get("to_stream_id")
    from thread_direct import reserved_name
    if reserved_name(target) or reserved_name(fact.get("from_stream_id")):
        return None
    state = fact.get("delivery_status")
    if (not target or fact.get("tell_id") != identity or reply.get("tell_id") != identity
            or (not notice_key_checked and _outbox_for_tell(conn, identity) is not None)):
        return None
    origin = _object(fact.get("front_desk_delivery"))
    disposition = origin.get("timing")
    at = _when(row["created_at"])
    settled = at
    if disposition == "next_wake" and fact.get("front_desk_hold_id"):
        outcome, settled = "held", None
    elif (state == "delivered" and reply.get("delivery_status") == "delivered"
          and fact.get("submission_confirmed") is True and reply.get("submission_confirmed") is True):
        settled = (_when(fact.get("proof_event_at")) or _when(fact.get("delivery_ack_at"))
                   or _when(fact.get("delivered_at")) or at)
        disposition, outcome = "immediate", "delivered"
    elif disposition == "dropped" or reply.get("front_desk_disposition") == "drop":
        disposition, outcome = "dropped", "discarded"
    elif state == "persisted" and fact.get("assistant_backend_ingress") == "persisted_suppressed":
        disposition, outcome = "record_only", "persisted"
    elif state in COMMITTED_PENDING_PROOF_STATUSES and fact.get("proof_generation"):
        disposition, outcome, settled = "immediate", "pending", None
    else:
        return None
    if at is None or (outcome != "held" and at < start and (settled is None or settled < start)):
        return None
    generation = fact.get("proof_generation") or origin.get("generation")
    lead_binding = _object(fact.get("lane_lead_binding"))
    cohort = _cohort(conn, target, generation, settled or at,
                     desk=peer.desk_binding_matches(fact, require_revision=False)
                     or bool(origin.get("logical_recipient")),
                     lead=bool(generation and lead_binding.get("generation") == generation
                               and lead_binding.get("lane_id")),
                     current_lead=fact.get("sender_kind") != "peer", leads=leads)
    witness = {"tell_id": row["tell_id"], "proof": _proof_fields(fact)}
    if "filing_rowid" in row.keys():
        witness["tell_rowid"] = row["filing_rowid"]
    if "receipt_source" in row.keys():
        witness["receipt_source"] = row["receipt_source"]
    payload = _object(row["reply"])
    direct_since = (peer.direct_input_start(conn)
                    if fact.get("sender_kind") == "operator" and outcome == "delivered" else None)
    direct_operator = (peer.operator_tell_input(row, payload, fact, reply)
                       if direct_since is not None and at >= direct_since else None)
    if cohort is None:
        if (outcome not in {"delivered", "pending"} or joins.inline(conn, row)
                or not (direct_operator or peer.direct_tell_recipient(row, payload, fact, reply))):
            return None
        cohort = "other"
        witness["recipient_birth"] = fact["proof_session_created_at"]
    sources, gap = _tell_sources(conn, row, fact, target, joins, direct_operator=direct_operator)
    hold = fact.get("front_desk_hold_id")
    # The held outbox row is the admission. The direct receipt proves the
    # original source and only the carrier can settle that admission.
    identity = hold if outcome == "held" else "tell:" + identity
    sender_kind = fact.get("sender_kind") or "unknown"
    service_id = fact.get("sender_service_id")
    return Decision(identity, at, target, generation, cohort, disposition, outcome, "tell", sources,
                    witness, sender_kind, service_id, gap,
                    settled_at=settled)


def _tell_pending(row):
    if row is None or row["tell_id"] is None:
        return False
    fact, reply = _tell_payload(row)
    state = fact.get("delivery_status")
    return state in COMMITTED_PENDING_PROOF_STATUSES or (
        state == "delivered" and (fact.get("submission_confirmed") is not True
                                  or reply.get("submission_confirmed") is not True)
    )


def _landed_send(row):
    return row["state"] == row["delivery"] == "landed" and row["submission_confirmed"] == 1


def _physical_send_rows(conn, row):
    rows = tags.receipt_rows(conn, row["request_id"], row["to_stream_id"])
    return [item for item in rows if not (item["reason"] or "").startswith("coalesced_replay:")]


def _send_origin(rows, terminal):
    proof = {}
    for item in rows:
        if item["receipt_id"] == terminal["receipt_id"]:
            proof.update(_object(_object(item["meta_json"]).get("_input_proof")))
    return proof


def send_decision(conn, row, start, *, replay=False):
    from thread_direct import reserved_name
    if reserved_name(row["to_stream_id"]) or reserved_name(row["from_stream_id"]):
        return None
    if (row["reason"] or "").startswith("coalesced_replay:") or _object(row["meta_json"]).get("assistant_composite"):
        return None
    if (not _landed_send(row) and row["delivery"] not in COMMITTED_PENDING_PROOF_STATUSES
            and row["reason"] != "front_desk_held"):
        return None
    rows = _physical_send_rows(conn, row)
    if not rows:
        return None
    actual = next((item for item in rows if _landed_send(item) or item["reason"] == "front_desk_held"), rows[-1])
    rowid = row["filing_rowid"] if "filing_rowid" in row.keys() else row["receipt_rowid"]
    if actual["receipt_rowid"] != rowid:
        return None
    target, request = actual["to_stream_id"], actual["request_id"]
    meta = _object(actual["meta_json"])
    origin = _object(meta.get("_front_desk_delivery"))
    proof = _send_origin(rows, actual)
    generation = proof.get("proof_generation") or origin.get("generation")
    at = _when(rows[0]["created_at"])
    observed = _when(actual["created_at"])
    if at is None or observed is None or observed < start:
        return None
    lead = _object(proof.get("lane_lead_binding"))
    binding = _object(proof.get("front_desk_binding"))
    cohort = _cohort(conn, target, generation, observed,
                     desk=(bool(generation) and binding.get("stream_id") == target
                           and binding.get("generation") == generation)
                     or bool(origin.get("logical_recipient")),
                     lead=bool(generation and lead.get("generation") == generation and lead.get("lane_id")))
    canonical = canonical_dispatch_subject(conn, actual)
    direct = (peer.direct_send_input(rows, actual)
              if not canonical and (replay or peer.direct_send_started(conn, rows[0])) else None)
    if cohort is None:
        if not direct:
            return None
        cohort = "other"
    sender_kind = proof.get("sender_kind") or (
        "operator" if str(actual["actor_stream_id"] or "").startswith("operator:") and actual["actor_trusted"]
        else "unknown"
    )
    gap = None
    if canonical:
        path, sources = "operator_dispatch", (canonical,)
    elif sender_kind == "operator":
        path, sources = "send", (("direct_message", target, request),)
        if request.startswith("tell:"):
            owner = tags.resolve(conn, "direct_message", request, target)
            if owner and owner.pointer.get("tell_id"):
                sources, gap = (), "direct_message_identity_collision"
    else:
        path, sources = "send", (("tell", target, "send:" + request),)
    hold = actual["reason"] == "front_desk_held"
    disposition = origin.get("timing") if hold else "immediate"
    outcome = {"next_wake": "held", "dropped": "discarded", "record_only": "persisted"}.get(disposition)
    if not hold:
        outcome = "delivered" if _landed_send(actual) else "pending"
    if outcome is None:
        return None
    # A separately admitted exact request key on a different recipient can
    # reuse the same request string. Its original physical claim ID cannot.
    identity = ("dispatch:" + request if canonical else
                origin.get("id") or "send:" + rows[0]["receipt_id"])
    witness = {"request_id": request, "receipt_id": actual["receipt_id"],
               "receipt_stream": target, "proof": _proof_fields(proof)}
    if direct and direct.actor != "operator":
        witness.update(direct_input="self_input", producer=direct.producer, recipient_birth=direct.birth)
    return Decision(identity, at, target, generation, cohort, disposition, outcome, path, sources,
                    witness, sender_kind, gap=gap,
                    settled_at=observed if outcome not in {"held", "pending"} else None)


def _notice(conn, identity):
    return conn.execute(f"SELECT * FROM {OUTBOX} WHERE notice_id=?", (identity,)).fetchone()


def _state(conn, source, identity=""):
    return conn.execute(
        "SELECT * FROM v2_thread_filing_state WHERE source=? AND subject_stream='' AND subject_id=?",
        (source, identity),
    ).fetchone()


def _put_state(conn, source, identity, *, position=0, data=None):
    conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_id,position,reply_state)
        VALUES (?,?,?,?) ON CONFLICT(source,subject_stream,subject_id)
        DO UPDATE SET position=excluded.position,reply_state=excluded.reply_state
        WHERE position IS NOT excluded.position OR reply_state IS NOT excluded.reply_state""",
                 (source, identity, position, data))


def _admission_sources(conn, row, meta, joins):
    identity = row["notice_id"]
    if link := _state(conn, HOLD_LINK, identity):
        witness = _object(link["reply_state"])
        return tuple(map(tuple, witness.get("sources", ())))
    if row["kind"] == "front_desk_held" and meta.get("logical_delivery_id") not in (None, identity):
        original = _notice(conn, meta["logical_delivery_id"])
        if original and original["kind"] != "front_desk_held":
            return _admission_sources(conn, original, _object(original["metadata"]), joins)
    if subject := _source_tuple(meta.get("thread_subject")):
        return (subject,)
    if row["kind"] in {"front_desk_held", "spec_completion_subscription"} and meta.get("lane_event_id"):
        event = conn.execute("SELECT publication_event_id FROM v2_work_lane_events WHERE event_id=?",
                             (meta["lane_event_id"],)).fetchone()
        if event and event[0] is not None:
            publication = conn.execute(
                f"SELECT stream_id,publication_key FROM {tags.PUBLICATION_TABLE} WHERE event_id=?", (event[0],),
            ).fetchone()
            if publication:
                return (("publication", *publication),)
        return (("spec_completion", "", meta["lane_event_id"]),)
    return tuple(joins.outbound(conn, row))


def managed_failure_source(conn, row, meta):
    """Freeze original source placement using the managed subscription admission."""
    from thread_subscription import NOTICE_KIND, _delivery_id

    subject = _source_tuple(meta.get("thread_subject"))
    lane_event = meta.get("lane_event_id")
    lane_event = lane_event if isinstance(lane_event, str) else None
    tables = conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='table' AND name IN "
                          "('v2_thread_entries','v2_thread_filing_state','v2_thread_tags')").fetchone()[0]
    if tables != 3:
        return {"source": subject, "source_id": subject[2] if subject else lane_event,
                "source_gap": "managed_source_ledger_unavailable"}
    if subject and subject[0] == "spec_completion" and subject[1] == "":
        lane_event = subject[2]
    if subject and subject[0] == "publication" and (publication := _entry_row(conn, subject)):
        lane_event = _object(publication["pointer_json"]).get("lane_event_id")
    source_id = lane_event or (subject[2] if subject else None)
    evidence = {"source_id": subject[2] if subject else source_id}
    if not isinstance(source_id, str) or not source_id:
        return {**evidence, "source": subject, "source_gap": "managed_source_unavailable"}
    namespace = "" if lane_event else json.dumps(list(subject[:2]))
    notice_id = _delivery_id(source_id, namespace)
    admission = conn.execute(
        "SELECT reply_state,happened_at,position FROM v2_thread_filing_state "
        "WHERE source=? AND subject_stream=? AND subject_id=?",
        (NOTICE_KIND, namespace, source_id),
    ).fetchone()
    admitted_at = _when(admission["happened_at"]) if admission else None
    created_at = _when(row["created_at"])
    if (not (row["notice_id"] == row["dedupe_key"] == row["tell_id"]
             == meta.get("logical_delivery_id") == notice_id)
            or admitted_at is None or created_at is None or admitted_at < created_at
            or admission["reply_state"] != "immediate" or admission["position"] <= 0):
        return {**evidence, "source": subject, "source_gap": "managed_admission_unverified"}

    sources = _admission_sources(conn, row, meta, SourceJoins())
    source = sources[0] if sources else subject
    if source is None:
        return {**evidence, "source_gap": "managed_source_unavailable"}
    entry = _entry_row(conn, source)
    if entry is None or (source_at := _when(entry["happened_at"])) is None or source_at > admitted_at:
        return {**evidence, "source": source, "source_gap": "managed_source_placement_unavailable"}
    pointer = _object(entry["pointer_json"])
    if source[0] == "tell" and (position := pointer.get("tell_rowid")) is not None:
        if position != admission["position"]:
            return {**evidence, "source": source, "source_gap": "managed_source_position_changed"}
    placement = _object(pointer.get("placement"))
    retained = [tag for tag in tags.episodes(conn, source)
                if tag["target_kind"] in {"lane", "goal"}
                and (since := _when(tag["set_at"])) is not None and since <= admitted_at
                and ((until := _when(tag["retired_at"])) is None or until > admitted_at)]
    targets = sorted({(tag["target_kind"], tag["target_id"]) for tag in retained})
    lanes = {target for kind, target in targets if kind == "lane"}
    lane = placement.get("lane")
    if lane not in lanes:
        lane = next(iter(lanes)) if len(lanes) == 1 else None
    sender = entry["author"] if source[0] == "tell" and pointer.get("sender_generation") else None
    gap = ("managed_source_lane_unverified" if lane is None else
           "managed_source_sender_unverified" if source[0] == "tell" and not sender else None)
    return {
        **evidence, "source": source, "source_gap": gap, "lane_id": lane,
        "sender_stream_id": sender, "placement_tags": targets,
        "work_item": placement.get("work_item"),
    }


def _batch_sources(conn, row, joins):
    meta = _object(row["metadata"])
    members = meta.get("member_notice_ids")
    if not isinstance(members, list) or not members:
        return _admission_sources(conn, row, meta, joins)
    sources = []
    for identity in members:
        if isinstance(identity, str) and (member := _notice(conn, identity)):
            sourced = _admission_sources(conn, member, _object(member["metadata"]), joins)
            sources.extend(sourced)
    return tuple(dict.fromkeys(sources))


def _notice_outcome(row, meta):
    if row["delivered_at"]:
        return "delivered"
    if not row["terminal_at"]:
        return "pending"
    reason = row["terminal_reason"] or ""
    if (meta.get("delivery_undeliverable") is True
            or meta.get("terminal_transport_code") in {"unknown_session", "unsupported_host", "seat_closed_by_account_control"}
            or (meta.get("event_kind"), meta.get("event_detail")) == ("failure", "delivery")
            or reason.startswith(("retry_budget_exhausted:", "tell_row_missing", "unproved_after_deadline"))
            or reason == "delivery_absent_after_bound"):
        return "undeliverable"
    if meta.get("delivery_disposition") == "dropped":
        return "discarded"
    if meta.get("delivery_disposition") == "record_only":
        return "persisted"
    if reason == "unconfirmed_after_bound":
        return "pending"
    if reason == "persisted_suppressed":
        return None
    if reason == "folded_into_digest" or "supersed" in reason:
        return "superseded"
    return "cancelled"


def _folded_carrier(conn, row, meta):
    carrier_id = meta.get("folded_into_notice_id")
    if not carrier_id or carrier_id == row["notice_id"]:
        return None
    carrier = _notice(conn, carrier_id)
    if carrier and row["notice_id"] in (_object(carrier["metadata"]).get("member_notice_ids") or ()):
        return carrier
    return None


def notice_decision(conn, row, start, joins, *, confirmed_at=None, leads=None):
    from thread_direct import reserved_name
    if row is None or reserved_name(row["recipient_stream_id"]) or reserved_name(row["source_stream_id"]):
        return None
    meta = _object(row["metadata"])
    member = row["kind"] == "front_desk_held"
    batch = bool(meta.get("front_desk_digest") and meta.get("member_notice_ids"))
    carrier = _folded_carrier(conn, row, meta)
    if batch and ((meta.get("front_desk_reserved") and not row["delivered_at"] and not row["terminal_at"])
                  or row["terminal_reason"] == "folded_into_digest"):
        return None
    if meta.get("delivery_disposition") == "next_wake" and row["terminal_reason"] == "persisted_suppressed":
        return None
    outcome = "delivered" if confirmed_at is not None else _notice_outcome(row, meta)
    if outcome is None:
        return None
    settled_row = carrier if carrier is not None else row
    evidence = _object(settled_row["metadata"])
    if member or carrier is not None:
        disposition = "next_wake"
        if carrier is not None:
            outcome = _notice_outcome(carrier, evidence)
        if outcome == "pending":
            outcome = "held"
    else:
        disposition = meta.get("delivery_disposition", "next_wake" if batch else "immediate")

    if outcome is None:
        return None
    at = _when(row["created_at"])
    settled = confirmed_at or _when(settled_row["delivered_at"] or settled_row["terminal_at"])
    if at is None or (at < start and (settled is None or settled < start)):
        return None
    failure = _object(evidence.get("attempted_delivery_failure"))
    if failure and row["terminal_reason"] == "submission_proof_unavailable":
        source = _source_tuple(failure.get("source"))
        return Decision(
            row["notice_id"], at, failure["recipient_stream_id"], failure["recipient_generation"],
            "front_desk" if failure.get("lane_id") else "unknown", "immediate", "undeliverable", "outbox",
            (source,) if source else (),
            {"notice_id": row["notice_id"], "notice_kind": row["kind"], "tell_id": row["tell_id"],
             "terminal_reason": row["terminal_reason"], "attempted_delivery_failure": failure,
             "source_id": failure.get("source_id"), "sender_stream_id": failure.get("sender_stream_id"),
             "lane_id": failure.get("lane_id"), "admitted_at": failure["admitted_at"]},
            "peer" if failure.get("sender_stream_id") else None,
            gap=failure.get("source_gap"), settled_at=_when(row["terminal_at"]),
        )
    receipt = conn.execute(f"SELECT * FROM {TELLS} WHERE tell_id=?", (settled_row["tell_id"],)).fetchone()
    fact, _ = _tell_payload(receipt) if receipt else ({}, {})
    if (carrier and outcome == "delivered" and not row["delivered_at"]
            and not (evidence.get("typed_digest") and fact.get("submission_confirmed") is True)):
        outcome = "pending"
    target = fact.get("to_stream_id") if outcome == "delivered" and fact.get("submission_confirmed") else None
    target = target or settled_row["recipient_stream_id"]
    generation = (fact.get("proof_generation") or evidence.get("root_generation")
                  or evidence.get("recipient_generation"))
    # Thread leads need not hold a work lane, including at settlement.
    cohort = ("thread_lead" if evidence.get("delivery_path") == "thread_lead"
              else _cohort(conn, target, generation, settled or at, leads=leads))
    if cohort is None:
        return None
    link = _state(conn, HOLD_LINK, row["notice_id"])
    origin = _object(link["reply_state"]) if link else {}
    sources = _batch_sources(conn, row, joins)
    path = ("held_member" if member or carrier is not None else
            evidence.get("delivery_path") or ("typed_digest" if batch else "outbox"))
    return Decision(
        meta.get("logical_delivery_id") or row["notice_id"], at, target, generation,
        cohort, disposition, outcome, path, sources,
        {"notice_id": row["notice_id"], "notice_kind": row["kind"], "tell_id": settled_row["tell_id"],
         "attempts": settled_row["attempts"], "terminal_reason": settled_row["terminal_reason"],
         "carrier_notice_id": carrier["notice_id"] if carrier else None,
         "member_notice_ids": meta.get("member_notice_ids") or [],
         "trigger_receipt_id": evidence.get("trigger_receipt_id"),
         "trigger_receipt_kind": evidence.get("trigger_receipt_kind"),
         "trigger_id": evidence.get("trigger_id"),
         "proof": {**_proof_fields(fact), **_proof_fields(evidence)},
         **({"admission_receipt": origin["witness"]} if "witness" in origin else {})},
        origin.get("sender_kind"), origin.get("service_id"), origin.get("gap"),
        settled if outcome not in {"pending", "held"} else None,
    )


def _placement(conn, decision):
    if failure := decision.witness.get("attempted_delivery_failure"):
        targets = [tuple(tag) for tag in failure.get("placement_tags", ())]
        slots = [failure["work_item"]] if failure.get("work_item") else []
        return targets, {"work_items": slots, "unknown": None if targets or slots else decision.gap}
    targets, slots, reasons = set(), set(), set()
    for source in decision.sources:
        row = _entry_row(conn, source)
        if row is None:
            continue
        location = _object(_object(row["pointer_json"]).get("placement"))
        if location.get("work_item"):
            slots.add(location["work_item"])
        if location.get("unknown"):
            reasons.add(location["unknown"])
        targets.update(tag for tag in tags.live_tags(conn, source) if tag[0] in {"lane", "goal"})
    return sorted(targets), {
        "work_items": sorted(slots),
        "unknown": None if targets or slots else decision.gap or (
            sorted(reasons)[0] if reasons else "source_unplaced" if decision.sources else "source_unavailable"
        ),
    }


def _write_decision(conn, decision):
    if decision.witness.get("tell_rowid") and "receipt_source" not in decision.witness:
        old = _entry_row(conn, decision.subject)
        receipt_source = _object(_object(old["pointer_json"]).get("receipt_source")) if old else {}
        if (receipt_source.get("rowid"), receipt_source.get("tell_id")) == (
                decision.witness["tell_rowid"], decision.witness.get("tell_id")):
            decision = replace(decision, witness={**decision.witness, "receipt_source": receipt_source})
    targets, placement = _placement(conn, decision)
    entry = decision.entry(placement)
    conn.execute(tags.INSERT_ENTRY + """ ON CONFLICT DO UPDATE SET
        entry_kind=excluded.entry_kind,detail=excluded.detail,pointer_json=excluded.pointer_json,
        opening_words=CASE WHEN ? THEN excluded.opening_words ELSE opening_words END,
        source_missing=0,written_at=excluded.written_at
        WHERE entry_kind IS NOT excluded.entry_kind OR detail IS NOT excluded.detail
           OR pointer_json IS NOT excluded.pointer_json OR source_missing!=0""",
        (*entry.values(tags.timestamp()), "attempted_delivery_failure" in decision.witness))
    if targets and not tags.episodes(conn, entry.subject):
        tags.add_tags(conn, entry, targets, origin="event")


def _capture_held(conn, decision):
    _put_state(conn, HOLD_LINK, decision.identity, data=json.dumps({
        "sources": decision.sources, "witness": decision.witness, "gap": decision.gap,
        "sender_kind": decision.sender_kind, "service_id": decision.service_id,
    }, sort_keys=True))


def file_tell(conn, row, start, joins, leads):
    decision = tell_decision(conn, row, start, joins, leads=leads)
    if decision is None:
        return
    if decision.outcome == "held":
        _capture_held(conn, decision)
        held = _notice(conn, decision.identity)
        if projected := notice_decision(conn, held, start, joins, leads=leads):
            _write_decision(conn, projected)
    else:
        _write_decision(conn, decision)


def _clear_dispatch_shadow(conn, decision):
    target = decision.recipient
    request = decision.witness["request_id"]
    for kind, identity in (("tell", "send:" + request), ("direct_message", request)):
        subject = (kind, target, identity)
        # User tag episodes are independent records. Retire only the derived
        # entry from this delivery and clear its unfulfilled reply wait.
        conn.execute(f"DELETE FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}", subject)
    conn.execute("""DELETE FROM v2_thread_filing_state
        WHERE source='reply' AND subject_stream=? AND subject_id=?""", (target, request))


def file_send(conn, row, start):
    decision = send_decision(conn, row, start)
    if decision is None:
        return
    if decision.outcome == "held":
        _capture_held(conn, decision)
    else:
        if decision.path == "operator_dispatch":
            _clear_dispatch_shadow(conn, decision)
        _write_decision(conn, decision)


def _new_rows(conn, table, cursor):
    saved = _state(conn, cursor)
    position = saved["position"] if saved else 0
    return conn.execute(f"SELECT rowid AS filing_rowid,* FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?",
                        (position, PAGE)).fetchall()


def _direct_backfill_bounds(conn, activation):
    ceiling = conn.execute("""SELECT COALESCE(MAX(position), 0) FROM v2_thread_filing_state
        WHERE source IN (?, ?) AND subject_stream='' AND subject_id=''""", (peer.TELL_CURSOR, TELL_CURSOR)).fetchone()[0]
    floor = max(tags.instant(activation.time), OUTBOX_ROLLOUT_AT).timestamp()
    first = conn.execute(f"""SELECT rowid FROM {TELLS} WHERE rowid<=? AND created_at>=?
        ORDER BY rowid LIMIT 1""", (ceiling, floor)).fetchone()
    return (first[0] - 1 if first else ceiling), ceiling, floor


def _file_direct_backfill_row(conn, row, activation, joins, floor):
    if row["created_at"] < floor:
        return None
    payload = _object(row["reply"])
    fact, reply = _object(payload.get("delivery")), _object(payload.get("reply"))
    if not peer.direct_tell_recipient(row, payload, fact, reply):
        return None
    archived = "receipt_source" in row.keys()
    previous = _entry_row(conn, _subject("tell:" + row["tell_id"]))
    pointer = _object(previous["pointer_json"]) if previous else {}
    if archived:
        hot = conn.execute(f"SELECT rowid FROM {TELLS} WHERE tell_id=?", (row["tell_id"],)).fetchone()
        if (hot is not None and hot[0] != row["filing_rowid"]
                or pointer.get("tell_rowid", row["filing_rowid"]) != row["filing_rowid"]):
            return "key_conflict"
        if pointer.get("receipt_source"):
            return None
    elif pointer.get("outcome") == "delivered":
        source = _entry_row(conn, ("tell", fact["to_stream_id"], "tell:" + row["tell_id"]))
        if source is not None and not source["source_missing"]:
            return None
    message, pending = peer.tell_status(row, activation)
    decision = tell_decision(conn, row, _when(activation.time), joins)
    if decision and decision.cohort == "other" and decision.outcome == "delivered" and message:
        peer.file_messages(conn, [message])
        _write_decision(conn, decision)
        return "linked" if archived and pointer.get("outcome") == "delivered" else "filed"
    if pending and (decision is None or decision.cohort == "other"):
        if not archived or hot is not None:
            _put_state(conn, peer.TELL_WAIT, row["tell_id"])
            _put_state(conn, TELL_WAIT, row["tell_id"])
        return None if archived else "pending"
    return None


def _direct_backfill_page(conn, activation, joins, position, state):
    ceiling, floor = state["ceiling"], state["floor"]
    rows = conn.execute(f"""SELECT rowid AS filing_rowid,* FROM {TELLS}
        WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT ?""", (position, ceiling, PAGE)).fetchall()
    counts = Counter(state.get("counts", {}))
    for row in rows:
        if result := _file_direct_backfill_row(conn, row, activation, joins, floor):
            counts[result] += 1
    progress = rows[-1]["filing_rowid"] if len(rows) == PAGE else ceiling
    _put_state(conn, DIRECT_TELL_BACKFILL, "", position=progress,
               data=json.dumps({**state, "counts": counts}, sort_keys=True))


def _file_archived_send(conn, activation, digest, key):
    rows = tags.receipt_rows(conn, key.request_id, key.recipient).fetchall()
    row = next((row for row in rows if row["receipt_rowid"] == key.receipt_rowid
                and row["receipt_id"] == key.receipt_id), None)
    if row is None:
        return "exact_send_receipt_unavailable"
    direct = peer.direct_send_input(rows, row)
    if direct is None or (direct.actor == "operator") != (key.category == "operator_send"):
        return "send_replay_actor_unproved"
    decision = send_decision(conn, row, activation.second, replay=True)
    if decision is None or decision.identity != key.delivery_id or decision.outcome != "delivered":
        return "send_replay_delivery_identity_mismatch"
    if len(decision.sources) != 1:
        return decision.gap or "send_replay_source_unavailable"
    if key.category == "operator_send":
        source = tags.resolve(conn, "direct_message", key.request_id, key.recipient)
        if source is None or source.pointer.get("receipt_rowid") != key.receipt_rowid:
            return "send_replay_source_identity_mismatch"
        tags.ensure_entry(conn, source)
    else:
        message = peer._send_message(conn, rows, activation, replay=True)
        if message is None or message.entry.pointer.get("receipt_rowid") != key.receipt_rowid:
            return "send_replay_source_identity_mismatch"
        source = replace(message.entry, pointer={**message.entry.pointer, "send_replay_sha": digest})
        peer.file_messages(conn, (replace(message, entry=source),))
    witness = {**decision.witness, "send_replay_sha": digest, "receipt_rowid": key.receipt_rowid}
    _write_decision(conn, replace(decision, witness=witness))
    return "filed"


def _archive_backfill_page(conn, activation, joins, page):
    saved = _state(conn, page.cursor, page.digest)
    state = _object(saved["reply_state"]) if saved else {}
    counts = Counter(state.get("counts", {}))
    floor = max(tags.instant(activation.time), OUTBOX_ROLLOUT_AT).timestamp()
    if page.cursor == tell_archive.SEND_CURSOR:
        for key in page.rows:
            counts[_file_archived_send(conn, activation, page.digest, key)] += 1
        state.setdefault("opened_at", tags.timestamp())
    else:
        for row in page.rows:
            if result := _file_direct_backfill_row(conn, row, activation, joins, floor):
                counts[result] += 1
    _put_state(conn, page.cursor, page.digest, position=page.position,
               data=json.dumps({**state, "complete": page.complete, "counts": counts}, sort_keys=True))


def _waiting_rows(conn, table, key, source, after):
    return conn.execute(
        f"""SELECT w.subject_id AS waiting_id,n.* FROM v2_thread_filing_state w
            LEFT JOIN {table} n ON n.{key}=w.subject_id
            WHERE w.source=? AND w.subject_stream='' AND w.subject_id>?
            ORDER BY w.subject_id LIMIT ?""", (source, after, PAGE),
    ).fetchall()


def _forget_wait(conn, source, identity):
    conn.execute("DELETE FROM v2_thread_filing_state WHERE source=? AND subject_stream='' AND subject_id=?",
                 (source, identity))


def _next_waiting(page):
    return page[-1]["waiting_id"] if len(page) == PAGE else ""


def _recipients(tells, notices, events):
    named = [_tell_payload(row)[0].get("to_stream_id") for row in tells]
    named += [row["recipient_stream_id"] for row in notices] + [row["stream_id"] for row in events]
    return {stream for stream in named if isinstance(stream, str)}


def _record_only_send(conn, row, start, leads=None):
    event = _object(row["event_json"])
    raw = _object(event.get("raw"))
    at = _when(row["event_ts"]) or _when(row["recorded_at"])
    stream = row["stream_id"]
    if (at is None or at < start or event.get("kind") != "SYSTEM" or event.get("provider") != "composite"
            or raw.get("assistant_composite_routine_ingress") is not True or raw.get("verb") != "send"):
        return None
    seat = _session_conn(conn, stream)
    generation = seat["session_generation"] if (
        seat and seat["created_at"] == row["session_created_at"]
    ) else None
    cohort = _cohort(conn, stream, generation, at, leads=leads)
    if cohort is None:
        return None
    scope = (stream, row["session_created_at"], row["identity"])
    identity = "record:" + hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    return Decision(identity, at, stream, generation, cohort, "record_only", "persisted", "send",
                    (), {"event_id": row["event_id"], "event_identity": row["identity"]},
                    gap="record_only_send_source_unavailable", settled_at=at)


def _record_only_page(conn, position):
    return conn.execute("""SELECT * FROM session_event_tail
        WHERE event_id>? AND identity GLOB 'assistant-ingress:send:*'
        ORDER BY event_id LIMIT ?""", (position, PAGE)).fetchall()


def _settled_notice(conn, row):
    if row["notice_id"] is None or row["delivered_at"]:
        return True
    if row["terminal_reason"] == "unconfirmed_after_bound":
        return False
    if row["terminal_reason"] == "folded_into_digest":
        carrier = _folded_carrier(conn, row, _object(row["metadata"]))
        return carrier is None or bool(carrier["delivered_at"] or carrier["terminal_at"])
    return bool(row["terminal_at"])


def _outbox_rollout_eligible(row):
    return (created := _when(row["created_at"])) is not None and created >= OUTBOX_ROLLOUT_AT


def _changed(conn, decision):
    if decision is None:
        return False
    old = _entry_row(conn, decision.subject)
    _, placement = _placement(conn, decision)
    expected = decision.entry(placement)
    return old is None or _object(old["pointer_json"]) != _object(json.dumps(expected.pointer))


class DeliveryFiling:
    def __init__(self, ledger):
        self.ledger = ledger
        self.after_notice = ""
        self.after_tell = ""

    async def tick(self, joins):
        def process(conn, write=False, *, initial_backfill=None, archive_page=None):
            current = self.after_notice, self.after_tell
            if not (started := _state(conn, "started")):
                return False, current, None, None

            start = tags.instant(started["happened_at"])
            activation = peer.activation(conn)
            replay = _state(conn, DIRECT_TELL_BACKFILL)
            replay_state = _object(replay["reply_state"]) if replay else {}
            replay_pending = bool(replay and replay["position"] < replay_state.get("ceiling", 0))
            if not write and activation:
                archive_page = tell_archive.next_page(conn, PAGE)
                if replay is None:
                    initial_backfill = _direct_backfill_bounds(conn, activation)
            if write and activation:
                if replay is None and initial_backfill is not None:
                    position, ceiling, floor = initial_backfill
                    replay_state = {"ceiling": ceiling, "floor": floor}
                    if position < ceiling:
                        _direct_backfill_page(conn, activation, joins, position, replay_state)
                    else:
                        _put_state(conn, DIRECT_TELL_BACKFILL, "", position=position,
                                   data=json.dumps(replay_state, sort_keys=True))
                elif replay_pending:
                    _direct_backfill_page(conn, activation, joins, replay["position"], replay_state)
            # Peer filing uses a separate activation high-water mark. Delivery
            # custody includes inputs received before the first filing tick.
            tells = _new_rows(conn, TELLS, TELL_CURSOR)
            notices = _new_rows(conn, OUTBOX, OUTBOX_CURSOR)
            saved_events = _state(conn, RECORD_ONLY_CURSOR)
            events = _record_only_page(conn, saved_events["position"] if saved_events else 0)
            waiting_tells = _waiting_rows(conn, TELLS, "tell_id", TELL_WAIT, self.after_tell)
            waiting_notices = _waiting_rows(conn, OUTBOX, "notice_id", OUTBOX_WAIT, self.after_notice)
            after = _next_waiting(waiting_notices), _next_waiting(waiting_tells)
            leads = LeadHistory(conn, lambda: _recipients(
                (*tells, *waiting_tells) if write else (), (*notices, *waiting_notices), events))
            if not write:
                changed = bool(archive_page or replay_pending or initial_backfill is not None
                               or tells or notices or events or any(
                    not _tell_pending(row) for row in waiting_tells
                ) or any(
                    not _outbox_rollout_eligible(row) or _settled_notice(conn, row)
                    or _changed(conn, notice_decision(conn, row, start, joins, leads=leads))
                    for row in waiting_notices
                ))
                return changed, after, initial_backfill, archive_page

            for row in (*tells, *waiting_tells):
                if row["tell_id"] is not None:
                    file_tell(conn, row, start, joins, leads)
                if _tell_pending(row):
                    _put_state(conn, TELL_WAIT, row["tell_id"])
                elif "waiting_id" in row.keys():
                    _forget_wait(conn, TELL_WAIT, row["waiting_id"])
            for row in (*notices, *waiting_notices):
                # An outcome notice reports on a filed delivery; it is not filed itself.
                if row["kind"] not in outcome_custody.KINDS and _outbox_rollout_eligible(row):
                    if decision := notice_decision(conn, row, start, joins, leads=leads):
                        _write_decision(conn, decision)
                    if not _settled_notice(conn, row):
                        _put_state(conn, OUTBOX_WAIT, row["notice_id"])
                        continue
                if "waiting_id" in row.keys():
                    _forget_wait(conn, OUTBOX_WAIT, row["waiting_id"])
            for row in events:
                if decision := _record_only_send(conn, row, start, leads):
                    _write_decision(conn, decision)

            for cursor, page, key in ((TELL_CURSOR, tells, "filing_rowid"),
                                      (OUTBOX_CURSOR, notices, "filing_rowid"),
                                      (RECORD_ONLY_CURSOR, events, "event_id")):
                if page:
                    _put_state(conn, cursor, "", position=page[-1][key])
            if activation and archive_page:
                _archive_backfill_page(conn, activation, joins, archive_page)
            return True, after, None, None

        def write(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return process(conn, write=True, initial_backfill=initial_backfill, archive_page=archive_page)

        changed, after, initial_backfill, archive_page = await self.ledger.store.read_feature(process)
        if changed:
            _, after, _, _ = await self.ledger.write(write)
        self.after_notice, self.after_tell = after


def dispatch_shadow(conn, kind, identity, stream):
    if kind == "tell" and identity.startswith("send:"):
        identity = identity[5:]
    elif kind != "direct_message":
        return False
    elif identity.startswith("tell:"):
        entry = _entry_row(conn, (kind, stream, identity))
        if entry is not None and _object(entry["pointer_json"]).get("tell_id"):
            return False
    return any(canonical_dispatch_subject(conn, row) for row in tags.receipt_rows(conn, identity, stream)
               if _landed_send(row))


def resolve(conn, identity):
    old = _entry_row(conn, _subject(identity))
    if old is None:
        return None
    pointer = _object(old["pointer_json"])
    start = _when(old["happened_at"])
    if pointer.get("notice_id"):
        row = _notice(conn, pointer["notice_id"])
        decision = notice_decision(conn, row, start, SourceJoins())
    elif pointer.get("request_id"):
        stream, request = pointer.get("receipt_stream"), pointer["request_id"]
        rows = tags.receipt_rows(conn, request, stream)
        replay = pointer.get("send_replay_sha")
        if replay:
            key = tell_archive.send_key(conn, replay, (stream, request, pointer.get("receipt_id"),
                                                       pointer.get("receipt_rowid")))
            if key is None or key.delivery_id != identity:
                return None
            row = next((row for row in rows if row["receipt_rowid"] == key.receipt_rowid
                        and row["receipt_id"] == key.receipt_id), None)
            decision = send_decision(conn, row, start, replay=True) if row is not None else None
            if decision:
                decision = replace(decision, witness={**decision.witness, "send_replay_sha": replay,
                                                       "receipt_rowid": key.receipt_rowid})
        else:
            decision = next((decision for row in rows if (decision := send_decision(conn, row, start))), None)
    elif pointer.get("event_id"):
        row = tags.bound_event(conn, pointer["event_id"])
        decision = (_record_only_send(conn, row, start)
                    if row and row["identity"] == pointer.get("event_identity") else None)
    elif pointer.get("tell_id"):
        row = peer.retained_tell(conn, pointer["tell_id"], pointer.get("receipt_source"))
        decision = tell_decision(conn, row, start, SourceJoins())
    else:
        return None
    if decision is None or decision.identity != identity:
        return None
    # Re-read transport proof, but keep the source identity resolved when the
    # delivery filed. In particular, rebuilding has no producer callbacks to
    # distinguish a typed inline notice from an unattributed peer receipt.
    if "sources" in pointer:
        decision = replace(decision, sources=tuple(map(tuple, pointer["sources"])),
                           gap=pointer.get("source_gap"))
    placement = pointer.get("placement") or _placement(conn, decision)[1]
    return decision.entry(placement)


def _retained_tells(conn, start):
    # Some tells get authoritative proof after their original insertion time.
    return conn.execute(f"""SELECT t.* FROM {TELLS} t
        WHERE json_valid(t.reply) AND (created_at>=? OR julianday(json_extract(reply,'$.delivery.proof_event_at'))>=julianday(?)
               OR julianday(json_extract(reply,'$.delivery.delivery_ack_at'))>=julianday(?))""",
                        (start.timestamp(), tags.timestamp(start), tags.timestamp(start)))


def _notice_receipt_matches(notice, fact):
    """Require a retained routing key or immutable notice proof."""
    if notice is None or fact.get("tell_id") != notice["tell_id"]:
        return False
    meta = _object(notice["metadata"])
    if meta.get("terminal_transport_code") == "tell_id_conflict":
        return False
    if notice_id := fact.get("outbound_notice_id"):
        return notice_id == notice["notice_id"]
    if fact.get("subscription_notice_id") == notice["notice_id"]:
        return True
    origin = _object(fact.get("front_desk_delivery"))
    key = origin.get("id")
    if origin.get("source_kind") == "notice" and key and key in (notice["notice_id"], meta.get("logical_delivery_id")):
        return True
    proof = _object(notice["proof_binding"])
    return (proof.get("notice_id") == notice["notice_id"] and bool(fact.get("proof_generation"))
            and fact["proof_generation"] == proof.get("session_generation")
            and fact.get("proof_state") == "proven"
            and type(fact.get("proof_event_id")) is int and fact["proof_event_id"] > 0
            and fact["proof_event_id"] == proof.get("proof_event_id")
            and fact.get("proof_watermark") == proof.get("pre_input_watermark"))


def _has_held_alias(conn, notice_id):
    return conn.execute(f"""SELECT 1 FROM {OUTBOX} WHERE kind='front_desk_held' AND notice_id!=?
        AND CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.logical_delivery_id') END=?
        LIMIT 1""", (notice_id, notice_id)).fetchone() is not None


def _unmatched_receipt_path(row, fact, notice, fenced_fixed_at, ordinary_fixed_at):
    if row is None or fact.get("outbound_notice_id"):
        return "unattributed"
    created = _when(row["created_at"])
    if created is None or created < OUTBOX_ROLLOUT_AT:
        return "unattributed"
    if fact.get("notification_answer_generation"):
        if fenced_fixed_at is not None and created < fenced_fixed_at:
            return "pre_fix_unstamped"
    elif (fact.get("outbound_notice") is True and notice is not None
          and fact.get("tell_id") == notice["tell_id"]
          and ordinary_fixed_at is not None and created < ordinary_fixed_at):
        # The older receipt marks queue transport without proving which
        # notice owned it. Count the gap without crediting the wrapper.
        return "pre_fix_ordinary_unstamped"
    return "unattributed"


def _measure_direct_tell(conn, row, payload, fact, reply, notice_owned, joins, counts):
    """Count physical receipt facts independently of the filing decision."""
    if notice_owned or not peer.direct_tell_transport(payload, fact):
        counts["excluded"]["notice_or_non_direct"] += 1
        return
    if joins.inline(conn, row):
        counts["excluded"]["typed_inline"] += 1
        return
    kind = fact.get("sender_kind")
    if kind != "peer":
        counts["excluded"][kind if kind in {"operator", "service"} else "sender_kind_unproved"] += 1
        return
    counts["examined"] += 1
    if not (fact.get("submission_confirmed") is True and reply.get("submission_confirmed") is True
            and fact.get("delivery_status") == reply.get("delivery_status") == "delivered"):
        status = fact.get("delivery_status")
        counts["excluded"]["pending" if status in COMMITTED_PENDING_PROOF_STATUSES
                           or status == "delivered" else "not_confirmed"] += 1
        return
    target = fact.get("to_stream_id")
    native = row["tell_id"]
    if (not isinstance(target, str) or not target or target != reply.get("to_stream_id")
            or fact.get("tell_id") != native or reply.get("tell_id") != native):
        counts["excluded"]["receipt_identity_mismatch"] += 1
        return
    verified = peer.authenticated_peer(fact)
    if verified and fact["from_stream_id"] == target:
        counts["excluded"][peer.SELF_TELL_SOURCE_GAP] += 1
        return
    counts["confirmed"] += 1
    anchor, watermark = fact.get("proof_event_id"), fact.get("proof_watermark")
    anchored = (fact.get("proof_state") == "proven" and fact.get("proof_watermark_state") == "reachable"
                and type(anchor) is int and type(watermark) is int and 0 <= watermark < anchor)
    counts["anchored" if anchored else "receipt_only"] += 1
    evidence = peer.direct_tell_recipient(row, payload, fact, reply)
    if evidence is None:
        counts["missing"] += 1
        counts["reasons"]["recipient_unverified" if verified else "sender_unauthenticated"] += 1
        return
    _, generation = evidence
    identity = "tell:" + native
    source = _entry_row(conn, ("tell", target, identity))
    entry = _entry_row(conn, _subject(identity))
    source_pointer = _object(source["pointer_json"]) if source else {}
    pointer = _object(entry["pointer_json"]) if entry else {}
    source_filed = bool(source and not source["source_missing"] and source["author"] == fact["from_stream_id"]
                        and source_pointer.get("recipient_generation") == generation)
    delivery_filed = bool(entry and not entry["source_missing"] and pointer.get("outcome") == "delivered"
                          and pointer.get("recipient_stream_id") == target
                          and pointer.get("recipient_generation") == generation)
    counts["source_filed"] += source_filed
    counts["delivery_filed"] += delivery_filed
    counts["both_filed"] += source_filed and delivery_filed
    counts["missing"] += not (source_filed and delivery_filed)
    if not source_filed:
        counts["reasons"]["source_unfiled"] += 1
    if not delivery_filed:
        counts["reasons"]["delivery_unfiled"] += 1


def _direct_receipt_counts():
    return {**dict.fromkeys(("examined", "confirmed", "anchored", "receipt_only", "source_filed",
                             "delivery_filed", "both_filed", "missing"), 0),
            "reasons": Counter(), "excluded": Counter({peer.SELF_TELL_SOURCE_GAP: 0})}


def _seen_deliveries(conn, start, joins, direct):
    stamp = tags.timestamp(start)
    rollout = _state(conn, OUTBOX_ROLLOUT_STATE)
    fenced_fixed_at = _when(rollout["happened_at"]) if rollout else None
    ordinary_rollout = _state(conn, ORDINARY_RECEIPT_ROLLOUT_STATE)
    ordinary_fixed_at = _when(ordinary_rollout["happened_at"]) if ordinary_rollout else None
    witnessed_notices = set()
    for row in _retained_tells(conn, start):
        payload = _object(row["reply"])
        fact, reply = _object(payload.get("delivery")), _object(payload.get("reply"))
        at = (_when(fact.get("proof_event_at")) or _when(fact.get("delivery_ack_at"))
              or _when(fact.get("delivered_at")) or _when(row["created_at"]))
        if at is None or at < start:
            continue
        owner = _outbox_for_tell(conn, row["tell_id"])
        notice_owned = _notice_receipt_matches(owner, fact)
        _measure_direct_tell(conn, row, payload, fact, reply, notice_owned, joins, direct)
        if not (fact.get("submission_confirmed") is True and reply.get("submission_confirmed") is True
                and fact.get("delivery_status") == reply.get("delivery_status") == "delivered"):
            continue
        target = fact.get("to_stream_id") or reply.get("to_stream_id")
        notice_kind = None
        if notice_owned:
            decision = notice_decision(conn, owner, start, joins, confirmed_at=at)
            path = decision.path if decision else "outbox"
            notice_kind = owner["kind"]
            witnessed_notices.add(owner["notice_id"])
        elif (fact.get("outbound_notice") is False and (owner is None or not owner["delivered_at"])) or (
            owner is None and target and _entry_row(conn, ("tell", target, "tell:" + row["tell_id"])) is not None
        ):
            decision = tell_decision(conn, row, start, joins, notice_key_checked=True)
            path = "tell"
        else:
            decision, path = None, _unmatched_receipt_path(row, fact, owner, fenced_fixed_at, ordinary_fixed_at)
            notice_kind = owner["kind"] if owner is not None else None
            if owner is not None and owner["delivered_at"]:
                # An overlapping settled wrapper cannot prove a second paste.
                witnessed_notices.add(owner["notice_id"])
        cohort = decision.cohort if decision else _cohort(conn, target, fact.get("proof_generation"), at)
        if cohort:
            yield (cohort, path, "physical", target, decision, fact.get("sender_kind"),
                   fact.get("sender_service_id"), True, notice_kind)

    sends = tags.history_query(conn, f"""SELECT rowid AS receipt_rowid,* FROM {tags.RECEIPT_TABLE}
        WHERE created_at>=? AND state='landed' AND delivery='landed' AND submission_confirmed=1
          AND COALESCE(reason,'') NOT LIKE 'coalesced_replay:%' ORDER BY rowid""", (stamp[:19],))
    seen = set()
    for row in sends:
        if _object(row["meta_json"]).get("assistant_composite") or _when(row["created_at"]) < start:
            continue
        target = row["to_stream_id"]
        key = (target, row["request_id"])
        if key in seen:
            continue
        seen.add(key)
        decision = send_decision(conn, row, start)
        proof = _object(_object(row["meta_json"]).get("_input_proof"))
        cohort = decision.cohort if decision else _cohort(
            conn, target, proof.get("proof_generation"), _when(row["created_at"]))
        if cohort:
            yield (cohort, decision.path if decision else "send", "physical", target, decision,
                   decision.sender_kind if decision else None, None, False, None)

    for row in conn.execute(f"""SELECT n.* FROM {OUTBOX} n
            LEFT JOIN {OUTBOX} carrier ON carrier.notice_id=
                CASE WHEN json_valid(n.metadata) THEN json_extract(n.metadata,'$.folded_into_notice_id') END
            WHERE julianday(n.delivered_at)>=julianday(?)
               OR (n.terminal_reason='folded_into_digest' AND julianday(carrier.delivered_at)>=julianday(?))
               OR (COALESCE(n.terminal_reason,'')!='folded_into_digest'
                   AND julianday(n.terminal_at)>=julianday(?))""", (stamp, stamp, stamp)):
        if row["notice_id"] in witnessed_notices:
            continue
        meta = _object(row["metadata"])
        suppressed = row["terminal_reason"] == "persisted_suppressed"
        if suppressed and (meta.get("delivery_disposition") == "next_wake"
                           or _has_held_alias(conn, row["notice_id"])):
            # The exact staging link retains the original delivery identity.
            continue
        legacy_gap = suppressed and not meta.get("delivery_disposition")
        carrier = _folded_carrier(conn, row, meta)
        carrier_proved = carrier and carrier["delivered_at"] and _object(carrier["metadata"]).get("typed_digest")
        if row["terminal_reason"] == "folded_into_digest" and not (row["delivered_at"] or carrier_proved):
            continue
        effective = carrier if carrier else row
        target = effective["recipient_stream_id"]
        decision = notice_decision(conn, row, start, joins)
        at = _when(effective["delivered_at"] or row["terminal_at"])
        cohort = decision.cohort if decision else _cohort(conn, target, meta.get("root_generation"), at)
        if cohort:
            path = "legacy_suppression" if legacy_gap else decision.path if decision else "outbox"
            logical = carrier is not None or meta.get("delivery_path") == "genuine_wake"
            unit = ("logical" if logical else "physical" if row["delivered_at"] else "decision")
            receipt = conn.execute(f"SELECT * FROM {TELLS} WHERE tell_id=?",
                                   (row["tell_id"],)).fetchone() if unit == "physical" else None
            fact, _ = _tell_payload(receipt) if receipt else ({}, {})
            matched = receipt is not None and _notice_receipt_matches(row, fact)
            if unit == "physical" and not matched:
                path = _unmatched_receipt_path(receipt, fact, row, fenced_fixed_at, ordinary_fixed_at)
                decision = None
            sender_kind = fact.get("sender_kind") if matched else None
            service = fact.get("sender_service_id") if matched else None
            yield cohort, path, unit, target, decision, sender_kind, service, matched, row["kind"]


def _startup_cohort(conn, recipient, generation, at):
    direct = _cohort(conn, recipient, generation, at)
    if direct:
        return direct
    if not generation or not (name := _desk_name(conn)):
        return None
    # A successor's initial input can land before the binding swap. Use the
    # exact generation recorded by the successful swap as the continuity proof.
    successor = conn.execute("""SELECT 1 FROM v2_assistant_rebind_audit
        WHERE binding_name=? AND outcome='ok' AND json_valid(new_binding_json)
          AND json_extract(new_binding_json,'$.stream_id')=?
          AND json_extract(new_binding_json,'$.generation')=?
          AND julianday(created_at)>=julianday(?) LIMIT 1""",
                             (name, recipient, generation, tags.timestamp(at))).fetchone()
    return "front_desk" if successor else None


def _native_gaps(conn, start):
    startup = Counter()
    for row in conn.execute("""SELECT host,session_name,delivery_receipt,updated_at
        FROM v2_spawn_outcomes WHERE state='delivered' AND updated_at>=?
          AND json_valid(delivery_receipt)
          AND json_extract(delivery_receipt,'$.transport') IN ('native_argv','direct','staged')""",
                            (start.timestamp(),)):
        receipt = _object(row["delivery_receipt"])
        at = _when(receipt.get("delivery_ack_at")) or _when(row["updated_at"])
        if at is None or at < start:
            continue
        recipient = row["host"] + ":" + row["session_name"]
        generation = receipt.get("proof_generation") or receipt.get("resume_generation")
        if generation is None:
            seat = _session_conn(conn, recipient)
            born = _when(seat["created_at"]) if seat else None
            if born is not None and born <= at:
                generation = seat["session_generation"]
        if _startup_cohort(conn, recipient, generation, at):
            startup[receipt["transport"]] += 1
    beats = dict(conn.execute("""SELECT outcome,count(*) FROM v2_heartbeat_runs
        WHERE outcome IN ('confirmed','uncertain') AND happened_at>=? GROUP BY outcome""", (start.timestamp(),)))
    return {
        "native_startup_prompt": {"retained": startup["native_argv"], "witness": "native_spawn_receipt",
                                  "staged_paste": startup["staged"], "direct_paste": startup["direct"]},
        "heartbeat_timer_paste": {"confirmed": beats.get("confirmed", 0), "uncertain": beats.get("uncertain", 0)},
    }


OUTBOX_AUDIT_LIMIT = 200


def outbox_audit(conn, since=None, *, now=None):
    """Terminal rows, overdue notices and early warnings for unconfirmed parent reports."""
    from outbound_notices import PROOF_SETTLE_S, _iso_from_epoch
    from parent_report_notice import uncertain

    now = time.time() if now is None else now
    cutoff = _iso_from_epoch(now - PROOF_SETTLE_S)
    columns = "notice_id,kind,recipient_stream_id,attempts,created_at,terminal_at,terminal_reason,last_error"
    terminal = conn.execute(
        f"SELECT {columns} FROM {OUTBOX} WHERE terminal_at IS NOT NULL AND terminal_at>=? "
        "ORDER BY terminal_at DESC LIMIT ?", (since or "", OUTBOX_AUDIT_LIMIT)).fetchall()
    overdue = conn.execute(
        f"SELECT {columns} FROM {OUTBOX} WHERE delivered_at IS NULL AND terminal_at IS NULL "
        "AND created_at<? ORDER BY created_at LIMIT ?", (cutoff, OUTBOX_AUDIT_LIMIT)).fetchall()

    by_id = {row["notice_id"]: row for row in overdue}
    for row in uncertain(conn, now):
        by_id[row["notice_id"]] = row
        if len(by_id) >= OUTBOX_AUDIT_LIMIT:
            break
    overdue = list(by_id.values())[:OUTBOX_AUDIT_LIMIT]

    def item(row, state):
        return {"notice_id": row["notice_id"], "kind": row["kind"], "recipient": row["recipient_stream_id"],
                "attempts": row["attempts"], "state": state, "created_at": row["created_at"],
                "terminal_at": row["terminal_at"],
                "reason": row["terminal_reason"] if state == "terminal" else row["last_error"]}
    return {"since": since, "deadline_cutoff": cutoff, "limit": OUTBOX_AUDIT_LIMIT,
            "terminal": [item(row, "terminal") for row in terminal],
            "overdue": [item(row, "overdue") for row in overdue]}


def outbox_audit_lines(listing):
    lines = [f"outbox terminal {len(listing['terminal'])}, overdue pending {len(listing['overdue'])}"
             + (f" since {listing['since']}" if listing.get("since") else "")]
    for row in (*listing["terminal"], *listing["overdue"]):
        lines.append(f"{row['state']} {row['notice_id']} {row['kind']} to {row['recipient']} "
                     f"attempts {row['attempts']}: {row['reason'] or '-'}")
    return lines


def audit(conn, since=None, *, outbound_subjects=_no_source, inline_subject=_no_source):
    """Compare retained physical inputs to ledger rows, with logical members separate."""
    started = _state(conn, "started")
    start = _when(since) if since is not None else _when(started["happened_at"]) if started else None
    direct = _direct_receipt_counts()
    if start is None:
        return {"groups": [], "native_gaps": {}, "decision_outcomes": {}, "unattributed_by_notice_kind": {},
                "direct_peer_receipts": direct, "direct_tell_backfill": {},
                "pre_fix_unstamped_by_notice_kind": {}, "pre_fix_ordinary_unstamped_by_notice_kind": {}}
    joins = SourceJoins(outbound_subjects, inline_subject)
    groups = {}
    unattributed = Counter()
    pre_fix_unstamped = Counter()
    pre_fix_ordinary_unstamped = Counter()
    for cohort, path, unit, target, decision, sender, service, tell_receipt, notice_kind in _seen_deliveries(
        conn, start, joins, direct
    ):
        if decision:
            target = decision.recipient
        group = groups.setdefault((cohort, path, unit, target, sender, service, tell_receipt, notice_kind), {
            "cohort": cohort, "path": path, "unit": unit, "recipient_stream_id": target,
            "sender_kind": sender, "service_id": service, "tell_receipt": tell_receipt, "notice_kind": notice_kind,
            "total": 0,
            "source_filed": 0, "delivery_filed": 0, "both_filed": 0, "placed": 0,
            "reasons": Counter(), "placement_bases": Counter(),
            "dispositions": Counter(), "outcomes": Counter(),
        })
        group["total"] += 1
        if decision is None:
            if path == "unattributed":
                unattributed[notice_kind or "unknown"] += 1
            elif path == "pre_fix_unstamped":
                pre_fix_unstamped[notice_kind or "unknown"] += 1
            elif path == "pre_fix_ordinary_unstamped":
                pre_fix_ordinary_unstamped[notice_kind or "unknown"] += 1
            reason = {"legacy_suppression": "legacy_suppression_evidence_unavailable",
                      "pre_fix_unstamped": "queue_receipt_stamp_missing_before_fix",
                      "pre_fix_ordinary_unstamped": "ordinary_queue_receipt_stamp_missing_before_fix",
                      "unattributed": "receipt_ownership_unattributed"}.get(path, "delivery_identity_unavailable")
            group["reasons"][reason] += 1
            group["outcomes"]["unverified"] += 1
            continue
        group["dispositions"][decision.disposition] += 1
        group["outcomes"][decision.outcome] += 1
        entry = _entry_row(conn, decision.subject)
        entry_available = entry is not None and not entry["source_missing"]
        delivery_filed = (entry_available
                          and _object(entry["pointer_json"]).get("outcome") == decision.outcome)
        reasons = set()
        if delivery_filed:
            group["delivery_filed"] += 1
        elif entry_available:
            reasons.add("delivery_outcome_mismatch")
        else:
            reasons.add("delivery_unfiled")
        source_rows = [_entry_row(conn, source) for source in decision.sources]
        source_filed = bool(source_rows) and all(row is not None and not row["source_missing"] for row in source_rows)
        if source_filed:
            group["source_filed"] += 1
        else:
            reasons.add(decision.gap or ("source_unfiled" if source_rows else "source_unavailable"))
        if source_filed and delivery_filed:
            group["both_filed"] += 1
        bases = set()
        for source in source_rows:
            if source:
                placement = _object(_object(source["pointer_json"]).get("placement"))
                if placement.get("basis"):
                    bases.add(placement["basis"])
        group["placement_bases"].update(bases)
        _, placement = _placement(conn, decision)
        actual_tags = tags.live_tags(conn, decision.subject) if entry else []
        explicitly_none = tags.NONE in actual_tags
        placed = (any(kind in {"lane", "goal"} for kind, _ in actual_tags)
                  or (not actual_tags and placement["unknown"] is None))
        if delivery_filed and placed and not explicitly_none:
            group["placed"] += 1
        elif explicitly_none:
            reasons.add("delivery_placement_marked_none")
        elif placement["unknown"]:
            reasons.add(placement["unknown"])
        group["reasons"].update(reasons)

    decision_outcomes = defaultdict(Counter)
    for row in conn.execute("""SELECT detail,pointer_json FROM v2_thread_entries
            WHERE subject_kind='delivery'
              AND julianday(COALESCE(json_extract(pointer_json,'$.settled_at'),happened_at))>=julianday(?)""",
                            (tags.timestamp(start),)):
        pointer = _object(row["pointer_json"])
        decision_outcomes[pointer.get("disposition", row["detail"])][pointer.get("outcome", "unknown")] += 1
    replay = _state(conn, DIRECT_TELL_BACKFILL)
    replay_report = {**_object(replay["reply_state"]), "position": replay["position"]} if replay else {}
    archive_counts = Counter()
    for row in conn.execute("SELECT reply_state FROM v2_thread_filing_state WHERE source=?", (tell_archive.CURSOR,)):
        archive_counts.update(_object(row["reply_state"]).get("counts", {}))
    if archive_counts:
        replay_report["archive_counts"] = archive_counts
    send_replay = {row["subject_id"]: {**_object(row["reply_state"]), "position": row["position"]}
                   for row in conn.execute("""SELECT subject_id,position,reply_state
                       FROM v2_thread_filing_state WHERE source=?""", (tell_archive.SEND_CURSOR,))}
    manifest_known, manifest_gaps = tell_archive.send_manifest_status(conn, send_replay)
    if peer.direct_input_start(conn) is not None and not manifest_known:
        manifest_gaps["manifest"] = "send_replay_manifest_unavailable"
    return {"since": tags.timestamp(start), "groups": list(groups.values()),
            "direct_peer_receipts": direct, "direct_tell_backfill": replay_report,
            "direct_send_replay": send_replay, "direct_send_replay_gaps": manifest_gaps,
            "native_gaps": _native_gaps(conn, start), "decision_outcomes": dict(decision_outcomes),
            "unattributed_by_notice_kind": dict(unattributed),
            "pre_fix_unstamped_by_notice_kind": dict(pre_fix_unstamped),
            "pre_fix_ordinary_unstamped_by_notice_kind": dict(pre_fix_ordinary_unstamped)}
