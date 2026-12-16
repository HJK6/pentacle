"""Closed-sender outbox routing. All changes run on the Store writer."""
from __future__ import annotations

import json
import time
import uuid
from typing import NamedTuple

from message_envelopes import build_notice_body

OUTCOME = "delivery_outcome"
ADVISORY = "delivery_uncertain"
KINDS = frozenset({OUTCOME, ADVISORY})
PROOF_RECHECK_S = 3600


def origin(conn, target):
    from store_assistant_binding import _seat_conn

    seat = _seat_conn(conn, target)
    return {"original_target": target, "original_generation": (seat or {}).get("session_generation")}


def destination(conn, meta):
    """Only a unique generation-proved handoff can take a closed seat's place."""
    from comms import ROUTE_MAX_DEPTH
    from store_assistant_binding import _seat_conn, front_desk_aliases_conn
    from store_host_transfer import authority_state
    from store_lifecycle_authority import configured, front_desk_principal

    desk = configured(conn)
    target, generation = meta["original_target"], meta["original_generation"]
    aliases = front_desk_aliases_conn(conn, desk)
    seen = set()
    for _ in range(ROUTE_MAX_DEPTH):
        if meta.get("desk_only") or not generation or target in seen or target in aliases:
            break
        seen.add(target)
        seat = _seat_conn(conn, target)
        if not seat or seat["session_generation"] != generation:
            break
        if seat["status"] == "open" and not authority_state(conn, target, generation):
            return target, generation
        if seat["status"] != "closed":
            break
        edges = conn.execute(
            """SELECT successor_stream_id, successor_generation
               FROM v2_assistant_direct_handoff_proofs
               WHERE predecessor_stream_id=? AND predecessor_generation=? LIMIT 2""",
            (target, generation)).fetchall()
        if len(edges) != 1:
            break
        prior = target
        target, generation = edges[0]
        if (_seat_conn(conn, target) or {}).get("handoff_from_stream_id") != prior:
            break
    try:
        primary = front_desk_principal(conn, desk)
    except ValueError:
        primary = None
    if primary:
        return primary["stream_id"], primary["session_generation"]
    return None


def _receipt(conn, tell_id):
    row = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)).fetchone()
    return json.loads(row[0]) if row else None


def claim(conn, row, meta):
    """Runs after incrementing attempts. An older claim without a fence is ambiguous."""
    if "original_generation" not in meta:
        meta.update(origin(conn, row["recipient_stream_id"]))
    receipt = _receipt(conn, row["tell_id"])
    if receipt or (row["attempts"] > 1 and "outcome_generation" not in meta):
        delivery = (receipt or {}).get("delivery") or {}
        meta["outcome_attempted"] = True
        if "outcome_generation" not in meta:
            # Old Comms could forward before writing the intent. Keep the outbox
            # address unchanged and read back the actual, payload-bound attempt.
            from comms import payload_digest

            actual = delivery.get("to_stream_id")
            if (actual and delivery.get("outbound_notice_id") == row["notice_id"]
                    and receipt.get("payload_digest") == payload_digest(actual, row["body"])):
                meta["legacy_target"] = actual
                meta["outcome_generation"] = (delivery.get("proof_generation")
                                              or delivery.get("notification_answer_generation"))
            else:
                meta["outcome_generation"] = meta["original_generation"]
    target = row["recipient_stream_id"]
    if not meta.get("outcome_attempted"):
        route = destination(conn, meta)
        if not route:
            return "defer"
        target, meta["outcome_generation"] = route
        if target != meta["original_target"]:
            from store_assistant_binding import _seat_conn

            original = _seat_conn(conn, meta["original_target"])
            # A plain desk rebind with the old seat still live keeps digest timing.
            meta["outcome_recovery"] = (not original or original["status"] != "open"
                                        or original["session_generation"] != meta["original_generation"])
        else:
            meta.pop("outcome_recovery", None)
    # The normal queue owner is constant across overlapping drains. Use the
    # lease owner itself as a single-use token for these two kinds only.
    conn.execute("UPDATE v2_outbound_notices SET lease_owner=?,recipient_stream_id=?,metadata=? WHERE notice_id=?",
                 (uuid.uuid4().hex, target, json.dumps(meta), row["notice_id"]))
    return "claimed"


def _require_claim(conn, notice_id, tell_id, pair, token):
    """For both physical input and transfer to the existing desk digest."""
    from sessions import VerbError

    row = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=? AND tell_id=? "
                       "AND lease_owner=? AND lease_until>? AND terminal_at IS NULL AND delivered_at IS NULL",
                       (notice_id, tell_id, token, time.time())).fetchone()
    meta = json.loads(row["metadata"]) if row else {}
    if (not row or row["kind"] not in KINDS or meta.get("outcome_attempted")
            or pair != (row["recipient_stream_id"], meta["outcome_generation"])
            or pair != destination(conn, meta) or _receipt(conn, tell_id) is not None):
        raise VerbError("outcome_claim_changed", "outcome route or claim changed before input")
    return row


def hold(conn, notice, claim):
    """Transfer custody and create the durable hold in one writer transaction."""
    from store_routing import _routing_iso_now

    tell_id, token = claim
    meta = notice["metadata"]
    pair = notice["recipient_stream_id"], meta["root_generation"]
    row = _require_claim(conn, meta["logical_delivery_id"], tell_id, pair, token)
    conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='persisted_suppressed',"
                 "next_action='held for next front desk wake',lease_owner=NULL,lease_until=NULL,"
                 "metadata=json_set(metadata,'$.delivery_disposition','next_wake','$.hold_id',?) WHERE notice_id=?",
                 (_routing_iso_now(), notice["notice_id"], row["notice_id"]))


def prepare(conn, tell_id, delivery, token):
    """The caller inserts the pre-input receipt in this same BEGIN IMMEDIATE."""
    pair = delivery["to_stream_id"], delivery["notification_answer_generation"]
    row = _require_claim(conn, delivery["outbound_notice_id"], tell_id, pair, token)
    conn.execute("UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.outcome_attempted',1,"
                 "'$.outcome_attempted_at',?) WHERE notice_id=?", (time.time(), row["notice_id"]))


def _proven(row, meta, receipt):
    from comms import payload_digest

    delivery = (receipt or {}).get("delivery") or {}
    target = meta.get("legacy_target", row["recipient_stream_id"])
    return (bool(meta["outcome_generation"])
            and delivery.get("outbound_notice_id") == row["notice_id"]
            and delivery.get("to_stream_id") == target
            and (delivery.get("notification_answer_generation") or delivery.get("proof_generation"))
            == meta["outcome_generation"]
            and receipt.get("payload_digest") == payload_digest(target, row["body"])
            and delivery.get("delivery_status") == "delivered"
            and receipt["reply"].get("delivery_status") == "delivered")


class Settlement(NamedTuple):
    error: str
    retry_at: float
    budget: int
    settle_s: float


def finish(conn, notice_id, owner, settlement: Settlement):
    """Re-read under the writer lock. Claim loss is a no-op, never a release."""
    from store_routing import _insert_outbound_notice_conn, _routing_iso_now

    error, retry_at, budget, settle_s = settlement
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=? AND lease_owner=? "
                           "AND delivered_at IS NULL AND terminal_at IS NULL",
                           (notice_id, owner)).fetchone()
        if not row:
            return "retry"
        meta = json.loads(row["metadata"])
        receipt = _receipt(conn, row["tell_id"])
        if _proven(row, meta, receipt):
            now = _routing_iso_now()
            conn.execute("UPDATE v2_outbound_notices SET delivered_at=?,lease_owner=NULL,lease_until=NULL,"
                         "last_error=NULL,next_action=NULL WHERE notice_id=?", (now, row["notice_id"]))
            if advisory := meta.get("advisory_id"):
                # Racing pre-input either wins first or sees this cancellation.
                conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='original_proven',"
                             "lease_owner=NULL,lease_until=NULL WHERE notice_id=? AND kind=? AND delivered_at IS NULL "
                             "AND terminal_at IS NULL AND json_extract(metadata,'$.outcome_attempted') IS NULL",
                             (now, advisory, ADVISORY))
            return "delivered"

        action = "recheck the current outcome destination before input"
        if meta.get("outcome_attempted") or receipt is not None:
            pair = meta.get("legacy_target", row["recipient_stream_id"]), meta["outcome_generation"]
            lost = destination(conn, meta) != pair
            # Only the pre-input write starts this clock. Neither time waiting
            # for a route nor a later claim changes the deadline.
            now = time.time()
            started = meta.get("outcome_attempted_at")
            deadline = started + settle_s if started is not None else None
            due = deadline is not None and now >= deadline
            if (lost or due) and row["kind"] == OUTCOME and not meta.get("advisory_id"):
                key = "uncertain:" + row["notice_id"]
                body = (f"[delivery uncertain] Earlier attempt {row['tell_id']} to {pair[0]} "
                        "has no confirmed submission. Inspect that attempt only. Never resend or execute work.")
                advisory_meta = {k: meta[k] for k in ("original_target", "original_generation")}
                recipient = pair[0]
                if due:
                    advisory_meta["desk_only"] = True
                    desk = destination(conn, advisory_meta)
                    if desk:
                        recipient = desk[0]
                _insert_outbound_notice_conn(
                    conn, notice_id=key, dedupe_key=key, tell_id=key, kind=ADVISORY,
                    recipient_stream_id=recipient, body=build_notice_body(key, body), metadata=advisory_meta)
                meta["advisory_id"] = key
            error = "outcome_uncertain"
            if due:
                # The linked advisory and the non-delivery disposition commit
                # together. An advisory never generates a second advisory.
                meta["delivery_disposition"] = "uncertain"
                conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?,last_error=?,"
                             "metadata=?,next_action=?,lease_owner=NULL,lease_until=NULL WHERE notice_id=?",
                             (_routing_iso_now(), error, error, json.dumps(meta),
                              "reconcile the attempted tell at the desk, never resubmit", row["notice_id"]))
                return "terminal"
            action = "read original proof only, never resubmit"
            if lost or not receipt or row["attempts"] >= budget:
                retry_at = now + PROOF_RECHECK_S
            if deadline is not None:
                retry_at = min(retry_at, deadline)
        else:
            # No intent or receipt under the current token. Earlier tokens
            # cannot admit input either. Keep backoff separate from attempts
            # so a refused claim cannot hold transfer between retries.
            meta["pre_input_refusals"] = min(6, meta.get("pre_input_refusals", 0) + 1)
            conn.execute("UPDATE v2_outbound_notices SET attempts=0 WHERE notice_id=?", (notice_id,))
        conn.execute("UPDATE v2_outbound_notices SET metadata=?,last_error=?,next_action=?,next_attempt_at=?,"
                     "lease_owner=NULL,lease_until=NULL WHERE notice_id=?",
                     (json.dumps(meta), error, action, retry_at, row["notice_id"]))
        return "retry"
