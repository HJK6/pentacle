"""Record one resolver observation per filed event without changing transport."""

import asyncio
from dataclasses import dataclass, replace
import json
import logging

from ledger import child_report_ready_tell_id
from notify import ANSWER_TELL_ID_PREFIX
from store_host_transfer import successor
from store_work_index import effective_membership_ids_conn
from store_work_lanes import _session_conn, qualified_lead_lane_conn, work_lane_lead_qualifies
import thread_brief
import thread_delivery_events as actual
import thread_delivery_resolver as resolver
import thread_peer_ingress as peer
import thread_request as requests
import thread_source_events as sources
import thread_subscription as subscriptions
import thread_tags as tags
import work_item_tracking as tracking

TABLE = "v2_thread_delivery_shadow"
STARTED = "delivery_shadow_started"
PAGE_SIZE = 100
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Witness:
    path: str
    delivery_id: str | None = None
    position: int = 0
    address_rule: str | None = None
    address: tuple | None = None
    reason: str | None = None


def _binding(stream, generation):
    return (stream, generation) if isinstance(stream, str) and stream and isinstance(generation, str) and generation else None


def _tell_row(conn, identity):
    return conn.execute(f"SELECT * FROM {peer.TELL_TABLE} WHERE tell_id=?", (identity,)).fetchone()


def _peer_address(conn, subject, pointer):
    entry = (peer.resolve_operator_tell(conn, subject[2], subject[1])
             if subject[0] == "direct_message" else peer.resolve(conn, subject[2], subject[1]))
    if not entry or entry.subject != subject:
        return None
    proved = entry.pointer
    direct = proved.get("direct_input") is True and pointer.get("direct_input") is True
    if (not direct and not proved.get("sender_generation")) or pointer.get("placement", {}).get("unknown") in {
        "recipient_unverified", "sender_unauthenticated",
    }:
        return None
    if any(pointer.get(key) != proved.get(key) for key in ("recipient_stream_id", "recipient_generation", "sender_generation")):
        return None
    return _binding(proved.get("recipient_stream_id"), proved.get("recipient_generation"))


def _send(conn, subject, pointer, *, operator=False):
    _, stream, identity = subject
    request = pointer.get("request_id")
    position = pointer.get("receipt_rowid", 0)
    rows = actual._physical_send_rows(conn, {"to_stream_id": stream, "request_id": request}) if request else ()
    row = next((item for item in rows if item["receipt_rowid"] == position), None)
    address = None
    logical_id = None
    if row is not None:
        origin = sources.object_json(row["meta_json"]).get("_front_desk_delivery") or {}
        logical_id = origin.get("id") or "send:" + rows[0]["receipt_id"]
        if operator:
            proof = actual._send_origin(rows, row)
            if tags.direct_receipt(row) and proof.get("to_stream_id") == stream:
                address = _binding(stream, proof.get("proof_generation"))
        else:
            address = _peer_address(conn, subject, pointer)
    rule = "operator_send" if operator else "addressed_send"
    return Witness("send", logical_id, position, rule, address, None if address else "address_unproved")


def _tell(conn, subject, pointer):
    identity = pointer.get("tell_id")
    if pointer.get("request_id"):
        return _send(conn, subject, pointer)
    row = peer.retained_tell(conn, identity, pointer.get("receipt_source")) if identity else None
    receipt, _ = actual._tell_payload(row) if row is not None else ({}, {})
    logical_id = receipt.get("front_desk_hold_id") or (f"tell:{identity}" if row is not None else None)
    address = _peer_address(conn, subject, pointer)
    return Witness("tell", logical_id, pointer.get("tell_rowid", 0), "addressed_tell",
                   address, None if address else "address_unproved")


def _operator_dispatch(conn, subject, pointer, desk):
    row = tags.history_query(conn, f"SELECT * FROM {tags.ROUTE_TABLE} WHERE route_id=?",
                             (pointer.get("route_id"),)).fetchone()
    entry = tags.operator_entry(row)
    if entry is None or entry.subject != subject:
        return Witness("operator_dispatch", address_rule="operator_message", reason="address_unproved")
    dispatch, target = row["dispatch_id"], row["route_target"]
    logical_id = f"dispatch:{dispatch}" if dispatch else None
    if not dispatch:
        return Witness("operator_dispatch", address_rule="operator_message", address=desk)
    receipts = actual._physical_send_rows(conn, {"to_stream_id": target, "request_id": dispatch}) if target else ()
    proved = next((receipt for receipt in receipts if actual.canonical_dispatch_subject(conn, receipt) == subject), None)
    if receipts and proved is None:
        return Witness("operator_dispatch", logical_id, address_rule="operator_message", reason="address_unproved")
    generation = row["route_target_generation"]
    if not generation and proved is not None:
        generation = actual._send_origin(receipts, proved).get("proof_generation")
    address = _binding(target, generation)
    return Witness("operator_dispatch", logical_id, 0, "operator_message", address,
                   None if address else "address_unproved")


def _notice_row(conn, identity):
    return conn.execute(f"SELECT * FROM {sources.OUTBOX_TABLE} WHERE notice_id=?", (identity,)).fetchone()


def _notice_id(row):
    meta = sources.object_json(row["metadata"])
    return meta.get("logical_delivery_id") or row["notice_id"]


def _notice(conn, event, pointer):
    identity = pointer.get("notice_id")
    row = _notice_row(conn, identity) if identity else None
    if row is not None and event.subject not in sources.outbound_subjects(conn, row):
        row = None
    logical_id = _notice_id(row) if row is not None else None
    if event.detail in {"wake", "wake_urgent"}:
        target = None
        if row is not None and row["kind"] == event.detail:
            facts = conn.execute("""SELECT DISTINCT owner,owner_generation FROM v2_watch_facts
                WHERE notice_id=? AND kind='wake'""", (row["notice_id"],)).fetchall()
            meta = sources.object_json(row["metadata"])
            registered = _binding(row["recipient_stream_id"], meta.get("owner_generation"))
            if len(facts) == 1 and tuple(facts[0]) == registered:
                target = registered
        return Witness("outbox", logical_id, address_rule="timed_wake", address=target,
                       reason=None if target else "address_unproved")
    if row is None and (identity := pointer.get("tell_id")) and (tell := _tell_row(conn, identity)):
        if sources.inline_subject(conn, tell) == event.subject:
            receipt, _ = actual._tell_payload(tell)
            return Witness("tell", receipt.get("front_desk_hold_id") or "tell:" + identity)
    return Witness("outbox", logical_id)


def _answer(conn, event, pointer):
    notification = pointer.get("notification_id")
    identity = ANSWER_TELL_ID_PREFIX + notification if notification else None
    row = _notice_row(conn, identity) if identity else None
    address = _binding(pointer.get("asker"), pointer.get("asker_generation"))
    if row is not None:
        meta = sources.object_json(row["metadata"])
        admitted = _binding(meta.get("producer_stream_id"), meta.get("producer_session_generation"))
        if (meta.get("schema") != "v2_notification_answer_v1" or meta.get("notification_id") != notification
                or row["kind"] != "notification_answer" or event.subject not in sources.outbound_subjects(conn, row)
                or not address or admitted != successor(conn, *address)):
            return Witness("outbox", address_rule="question_answer", reason="address_unproved")
        address = admitted
        identity = _notice_id(row)
    return Witness("outbox", identity, address_rule="question_answer", address=address,
                   reason=None if address else "address_unproved")


def _parent(conn, event):
    if event.subject[0] != "report":
        return None
    report = sources.report_source(conn, event.subject[2])
    if report is None or report["from_stream_id"] != event.subject[1]:
        return None
    reporter = _session_conn(conn, event.subject[1])
    if reporter and reporter.get("session_generation") == report["session_generation"]:
        parent = reporter.get("parent_stream_id")
    else:
        parent = report["to_stream_id"]
    seat = _session_conn(conn, parent) if parent else None
    return _binding(parent, seat.get("session_generation")) if seat else None


def _source_witness(conn, event, pointer, desk):
    if event.kind == "tell":
        return _tell(conn, event.subject, pointer)
    if event.kind == "direct_message":
        if pointer.get("tell_id"):
            return _tell(conn, event.subject, pointer)
        return _send(conn, event.subject, pointer, operator=True)
    if event.kind == "operator_message":
        return _operator_dispatch(conn, event.subject, pointer, desk)
    if event.kind == "answer":
        return _answer(conn, event, pointer)
    if event.kind == "notice":
        return _notice(conn, event, pointer)
    if event.subject[0] == "report":
        identity = child_report_ready_tell_id(event.subject[2])
        row = conn.execute(f"SELECT * FROM {sources.OUTBOX_TABLE} WHERE kind='report' AND dedupe_key=?",
                           ("report:" + event.subject[2],)).fetchone()
        if row is not None and event.subject in sources.outbound_subjects(conn, row):
            identity = _notice_id(row)
        return Witness("outbox", identity)
    if event.kind == "ruling":
        return Witness("outbox", "assistant-lane-ruling-result:" + event.subject[2])
    if event.kind == "lane_update":
        # Publication positions use the hot table that filing reads.
        row = conn.execute(f"""SELECT rowid FROM {tags.PUBLICATION_TABLE}
            WHERE stream_id=? AND publication_key=?""", event.subject[1:]).fetchone()
        return Witness("subscription", position=row[0] if row is not None else 0)
    if identity := pointer.get("lane_event_id"):
        row = conn.execute(f"SELECT rowid FROM {tags.LANE_EVENT_TABLE} WHERE event_id=?", (identity,)).fetchone()
        if row is not None:
            return Witness("subscription", position=row[0])
    return Witness(event.kind, position=event.position)


def _placement(conn, row, subject, pointer):
    placement = pointer.get("placement")
    if isinstance(placement, dict):
        return placement
    place = {}
    for kind in ("lane", "goal"):
        targets = conn.execute("""SELECT DISTINCT target_id FROM v2_thread_tags
            WHERE subject_kind=? AND subject_stream=? AND subject_id=?
            AND origin IN ('event','default','publish') AND target_kind=?""", (*subject, kind)).fetchall()
        if len(targets) == 1:
            place[kind] = targets[0][0]
    if row["entry_kind"] == "spec_completion":
        place["work_item"] = row["detail"]
    elif row["entry_kind"] == "spec_change":
        place["work_item"] = subject[2].rpartition("@")[0]
    return place


def _subscription_id(event, pointer):
    if identity := pointer.get("lane_event_id"):
        return subscriptions._delivery_id(identity)
    kind, stream, identity = event.subject
    return subscriptions._delivery_id(identity, json.dumps([kind, stream]))


def _legacy_lookups(conn, event, composite, owner, desk):
    lane_id, spec = event.place.get("lane"), event.place.get("work_item")
    lane = conn.execute("SELECT * FROM v2_assistant_composite_lanes WHERE lane_id=?", (lane_id,)).fetchone() if lane_id else None
    tracking_notice = event.detail in {"work_item_tracking", "work_item_tracking_desk"}
    if lane is None:
        sites = ["lane_store", "thread_brief", "subscription"]
        if tracking_notice:
            sites.extend(("tracking_reconcile", "tracking_claim"))
        if event.address_rule == "addressed_tell":
            sites.append("tell_proof")
        return {site: {"reason": "lane_unavailable" if lane_id else "unplaced"} for site in sites}
    lane = dict(lane)
    bound = _binding(lane["bound_stream_id"], lane["bound_generation"])
    seat = _session_conn(conn, bound[0]) if bound else None
    qualified = bound if work_lane_lead_qualifies(lane, seat) else None
    old_subscription = subscriptions._lane(conn, composite, lane_id)
    eligible_copy = bool(old_subscription and qualified and qualified != desk)
    comparison = {
        "lane_store": qualified,
        "thread_brief": bound if thread_brief._legacy_lead(conn, lane) else None,
        "subscription": qualified if eligible_copy else None,
    }
    if event.address_rule == "addressed_tell" and event.address:
        old_lane = qualified_lead_lane_conn(conn, *event.address) if event.address != desk else None
        comparison["tell_proof"] = event.address if old_lane or event.address == desk else None
    if spec and tracking_notice:
        snapshot = effective_membership_ids_conn(conn)
        eligible = [dict(item) for item in conn.execute("""SELECT
            lane_id,work_state,parked_at,bound_stream_id,bound_generation
            FROM v2_assistant_composite_lanes""")
            if spec in snapshot["membership"].get(item["lane_id"], ()) and tracking._open_lane(dict(item))]
        reconcile = None
        if len(eligible) == 1:
            slot = eligible[0]
            lead = slot["bound_stream_id"]
            slot["_qualifies"] = bool(lead and work_lane_lead_qualifies(slot, _session_conn(conn, lead)))
            reconcile = tracking._lane_recipient(slot)
        comparison["tracking_reconcile"] = reconcile or desk
        comparison["tracking_claim"] = tracking.item_lead_conn(conn, spec, snapshot) or desk
    result = {site: {"existing": answer, "resolver": owner, "different": answer != owner}
              for site, answer in comparison.items()}
    if tracking_notice and not spec:
        result.update(tracking_reconcile={"reason": "work_item_unavailable"},
                      tracking_claim={"reason": "work_item_unavailable"})
    if event.address_rule == "addressed_tell" and not event.address:
        result["tell_proof"] = {"reason": "address_unproved"}
    return result


def _observe(conn, row, rules, composite, desk):
    subject = tuple(row[key] for key in ("subject_kind", "subject_stream", "subject_id"))
    pointer = sources.object_json(row["pointer_json"])
    event = resolver.Event(subject, row["entry_kind"], row["detail"], _placement(conn, row, subject, pointer),
                           row["author"], row["entry_position"], recipient_lane_id=pointer.get("recipient_lane_id"))
    if event.detail in {"work_item_tracking", "work_item_tracking_desk"}:
        from thread_delivery_cutover import recorded

        if saved := recorded(conn, "tracking", subject):
            selected = saved["decision"]
            result = {"role": selected["role"], "recipient": selected["seat"], "timing": selected["timing"],
                      "rule": selected["rule"], "default": selected["is_default"],
                      "delivery_id": subject[2], "path": "outbox"}
            return {"decisions": [result], "legacy": saved["legacy"], "kind": event.kind,
                    "detail": event.detail, "lookup": {}, "mode": "active", "reason": None}
    if event.kind == "request" and (stored := requests.stored_decisions(conn, subject)) is not None:
        # The request path already decided by the resolver; record that decision, not a later one.
        decisions = [{"role": item["role"], "recipient": item["recipient"], "timing": item["timing"],
                      "rule": item["rule"], "default": item["default"], "delivery_id": item["delivery_id"],
                      "path": "outbox"} for item in stored["deliveries"] if item["delivery_id"]]
        return {"decisions": decisions, "reason": stored["reason"], "kind": event.kind,
                "detail": event.detail, "lookup": {}}
    witness = _source_witness(conn, event, pointer, desk)
    event = replace(event, position=witness.position, address_rule=witness.address_rule, address=witness.address)
    owner, led = resolver.lane_owner(conn, event.place.get("lane"), desk)
    deliveries = resolver.resolve(event, rules, desk=desk, owner=owner, led=led, parent=_parent(conn, event))
    decisions = []
    for decision in deliveries:
        subscribed = decision.role == "desk" and not decision.is_default
        new_floor = decision.role == "lane_owner" and (event.kind, event.detail) in {
            ("failure", "report"), ("lane_update", "lane_blocked"),
        }
        identity = witness.delivery_id
        path = witness.path
        if subscribed:
            identity, path = _subscription_id(event, pointer), "subscription"
        if new_floor:
            identity, path = requests.delivery_id(event.subject, decision.role), "outbox"
        decisions.append({"role": decision.role, "recipient": decision.seat, "timing": decision.timing,
                          "rule": decision.rule, "default": decision.is_default,
                          "delivery_id": identity, "path": path})
    reason = witness.reason
    if not decisions and reason is None:
        if event.subject[0] == "report" and event.detail in {"done", "report"}:
            reason = "parent_unavailable"
        elif event.detail == "work_item_tracking" and owner is None:
            reason = "lane_owner_unavailable"
    return {"decisions": decisions, "reason": reason, "kind": event.kind, "detail": event.detail,
            "lookup": _legacy_lookups(conn, event, composite, owner, desk)}


def _activation(conn):
    row = conn.execute("SELECT happened_at FROM v2_thread_filing_state WHERE source=?", (STARTED,)).fetchone()
    return row[0] if row is not None else None


def activation_second(start):
    # Tell proof and first-enable filing admit the entire opening UTC second.
    return tags.timestamp(tags.instant(start).replace(microsecond=0))


def _page(conn, *, limit):
    start = _activation(conn)
    if (start is None or tags.setting(conn, tags.FILING) != "on"
            or tags.setting(conn, tags.DELIVERY_SHADOW) != "on"):
        return []
    return conn.execute(f"""SELECT e.rowid AS entry_position,e.* FROM v2_thread_entries e
        WHERE e.written_at>=? AND e.happened_at>=? AND NOT EXISTS (
            SELECT 1 FROM {TABLE} s WHERE s.subject_kind=e.subject_kind
            AND s.subject_stream=e.subject_stream AND s.subject_id=e.subject_id)
        ORDER BY e.written_at,e.rowid LIMIT ?""", (start, activation_second(start), limit)).fetchall()


class DeliveryShadow:
    def __init__(self):
        self.task = None
        self.available = False

    def seed_defaults(self, conn):
        subscriptions.add_defaults(conn, resolver.defaults(), upgrade_desk_immediate=resolver.UPGRADED_DESK_IMMEDIATE)

    async def start(self, ledger):
        def initialize(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                self.initialize(conn)

        try:
            await ledger.write(initialize)
        except Exception:
            log.exception("subsystem=thread_delivery_shadow action=initialize_failed")
        else:
            self.available = True

    def wake(self, ledger):
        if self.available and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self._capture(ledger), name="thread-delivery-shadow")

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def _capture(self, ledger):
        try:
            await self.tick(ledger)
        except Exception:
            log.exception("subsystem=thread_delivery_shadow action=page_failed")

    def initialize(self, conn):
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
            subject_kind TEXT NOT NULL, subject_stream TEXT NOT NULL, subject_id TEXT NOT NULL,
            happened_at TEXT NOT NULL, observed_at TEXT NOT NULL, observation TEXT NOT NULL,
            PRIMARY KEY(subject_kind,subject_stream,subject_id))""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_entries_written_at ON v2_thread_entries(written_at)""")
        conn.execute(f"""CREATE INDEX IF NOT EXISTS idx_thread_shadow_happened_at ON {TABLE}(happened_at)""")
        conn.execute("""INSERT INTO v2_thread_filing_state(source,happened_at) VALUES (?,?)
            ON CONFLICT DO NOTHING""", (STARTED, tags.timestamp()))

    async def tick(self, ledger):
        if not await ledger.store.read_feature(lambda conn: bool(_page(conn, limit=1))):
            return

        def observe(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                page = _page(conn, limit=PAGE_SIZE)
                if not page:
                    return
                rules = subscriptions.rows(conn, all_roles=True) + subscriptions.rows(conn, defaults=True)
                composite = ledger.composite
                desk = resolver.desk_binding(conn, composite)
                stamp = tags.timestamp()
                for row in page:
                    try:
                        result = _observe(conn, row, rules, composite, desk)
                    except Exception as exc:
                        log.warning("subsystem=thread_delivery_shadow action=source_unavailable error=%s",
                                    type(exc).__name__)
                        result = {"decisions": [], "reason": "source_unavailable",
                                  "kind": row["entry_kind"], "detail": row["detail"], "lookup": {}}
                    conn.execute(f"""INSERT INTO {TABLE}
                        (subject_kind,subject_stream,subject_id,happened_at,observed_at,observation)
                        VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                        (row["subject_kind"], row["subject_stream"], row["subject_id"], row["happened_at"],
                         stamp, json.dumps(result, sort_keys=True)))

        await ledger.write(observe)
