"""Evidence-only settlement of leased lane digests and attempted desk copies.

This module cannot send input or change native tell evidence.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
import math
from pathlib import Path

from receipt_proof import ARCHIVE_SECONDS, ARCHIVE_USER_LIMIT, HOT_ROW_LIMIT
from submission_events import (COMMITTED_PENDING_PROOF_STATUSES, PROOF_TERMINAL_BOUND_S,
                               submission_text_matches, system_submission_matches)
from v2_runtime import iso_now


def unknown(reason):
    return {'state': 'unknown', 'reason': reason}


def _file_identity(path):
    if path is None:
        return None
    try:
        s = path.stat()
        main = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
    except FileNotFoundError:
        return None
    try:
        w = Path(str(path) + '-wal').stat()
        return main, (w.st_dev, w.st_ino, w.st_size, w.st_mtime_ns)
    except FileNotFoundError:
        return main, None


def _read_rows(conn, target, birth, anchor, tip, cap, deadline):
    rows = []
    for r in conn.execute('SELECT event_id,event_json FROM session_event_tail WHERE stream_id=? '
                          'AND session_created_at=? AND event_id>=? AND event_id<=? '
                          'ORDER BY event_id LIMIT ?', (target, birth, anchor, tip, cap + 1)):
        if len(rows) >= cap or time.monotonic() >= deadline:
            raise ValueError('readback_bound')
        rows.append((int(r[0]), str(r[1])))
    return rows


def _archive_binding(conn, path):
    if path is None:
        return None
    from retention import _sequence
    pair = _sequence(conn)
    if (pair is None or not pair['archive_ready'] or not pair['pair_id']
            or Path(pair['archive_path']) != path):
        raise ValueError('archive_unpaired')
    return pair['pair_id'], getattr(conn, 'history_attachment_identity', None)


def _valid_event(event, target):
    if (not isinstance(event, dict) or event.get('stream_id', target) != target
            or not isinstance(event.get('kind'), str)):
        return False
    if event['kind'] in {'USER', 'SYSTEM', 'TELL'}:
        if 'provider_text_digest' in event and (not isinstance(event['provider_text_digest'], str)
                or re.fullmatch(r'[0-9a-f]{64}', event['provider_text_digest']) is None):
            return False
        if event['kind'] in {'USER', 'SYSTEM'} and not isinstance(event.get('text'), str):
            return False
        if event['kind'] == 'TELL':
            raw = event.get('raw', {})
            if not isinstance(raw, dict) or ('peer_wire_text' in raw
                    and not isinstance(raw['peer_wire_text'], str)):
                return False
            if 'text' in event and not isinstance(event['text'], str):
                return False
    return True


def _archive_rows(path, target, birth, anchor, tip, deadline, binding):
    if path is None:
        return [], None
    if not path.is_file():
        raise ValueError('archive_unavailable')
    identity = _file_identity(path)
    if binding is None:
        raise ValueError('archive_unpaired')
    if binding[1] is not None and identity[0][:2] != binding[1]:
        raise ValueError('archive_attachment_changed')
    remaining = max(0.001, deadline - time.monotonic())
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True,
                                 timeout=remaining)) as conn:
        conn.execute('PRAGMA query_only=ON')
        marker_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='v2_receipt_route_archive'").fetchone()
        marker = conn.execute('SELECT version,pair_id FROM v2_receipt_route_archive '
                              'WHERE singleton=1').fetchone() if marker_table else None
        if marker is None or tuple(marker) != (1, binding[0]):
            raise ValueError('archive_pair_mismatch')
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        rows = _read_rows(conn, target, birth, anchor, tip, ARCHIVE_USER_LIMIT, deadline)
    if _file_identity(path) != identity:
        raise ValueError('archive_changed')
    return rows, identity


def _current(conn, nid, owner, max_attempts):
    row = conn.execute('SELECT * FROM v2_outbound_notices WHERE notice_id=?', (nid,)).fetchone()
    if (row is None or row['kind'] != 'lane_digest' or row['lease_owner'] != owner
            or row['delivered_at'] or row['terminal_at'] or (row['lease_until'] or 0) <= time.time()):
        raise ValueError('notice_lease_changed')
    if row['attempts'] < max_attempts:
        raise ValueError('retry_bound_not_reached')
    created = datetime.fromisoformat(row['created_at'].replace('Z', '+00:00')).timestamp()
    if time.time() - created < PROOF_TERMINAL_BOUND_S:
        raise ValueError('age_bound_not_reached')
    meta = json.loads(row['metadata'])
    if not isinstance(meta, dict):
        raise ValueError('metadata_malformed')
    target = row['recipient_stream_id']
    host, sep, name = target.partition(':')
    session = conn.execute('SELECT s.created_at,s.status,g.generation FROM sessions s '
        'JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name '
        'WHERE s.host=? AND s.session_name=?', (host, name)).fetchone() if sep else None
    if (session is None or session['status'] != 'open'
            or not meta.get('root_generation') or session['generation'] != meta['root_generation']):
        raise ValueError('recipient_generation_changed')
    tell = conn.execute('SELECT reply,created_at FROM v2_tell_deliveries WHERE tell_id=?', (row['tell_id'],)).fetchone()
    if tell is None:
        raise ValueError('tell_missing')
    payload = json.loads(tell['reply'])
    if not isinstance(payload, dict):
        raise ValueError('tell_malformed')
    delivery, reply = payload.get('delivery', {}), payload.get('reply', {})
    if not isinstance(delivery, dict) or not isinstance(reply, dict):
        raise ValueError('tell_malformed')
    if time.time() - float(tell['created_at']) < PROOF_TERMINAL_BOUND_S:
        raise ValueError('original_attempt_age_bound_not_reached')
    digest = hashlib.sha256((target + '\0' + row['body']).encode()).hexdigest()
    anchor = delivery.get('proof_watermark')
    if (payload.get('payload_digest') != digest or delivery.get('text') != row['body']
            or delivery.get('to_stream_id') != target or reply.get('to_stream_id') != target
            or delivery.get('delivery_status') not in COMMITTED_PENDING_PROOF_STATUSES
            or reply.get('delivery_status') not in COMMITTED_PENDING_PROOF_STATUSES):
        raise ValueError('tell_identity_changed')
    if (type(anchor) is not int or anchor <= 0
            or delivery.get('proof_watermark_state') != 'reachable'):
        raise ValueError('watermark_unknown')
    birth = session['created_at']
    tip = conn.execute('SELECT MAX(event_id) FROM session_event_tail WHERE stream_id=? '
                       'AND session_created_at=?', (target, birth)).fetchone()[0]
    if tip is None or tip < anchor:
        raise ValueError('anchor_missing')
    return dict(row), meta, target, birth, anchor, tip, digest, tell['reply']


def _managed_receipt(conn, tell_id):
    row = conn.execute(
        "SELECT rowid,created_at,reply FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,),
    ).fetchone()
    return tuple(row) if row is not None else None


def _active_managed_claim(conn, claim, owner, now):
    row = conn.execute(
        "SELECT * FROM v2_outbound_notices WHERE notice_id=?", (claim["notice_id"],),
    ).fetchone()
    if (row is None or dict(row) != claim or row["lease_owner"] != owner
            or (row["lease_until"] or 0) <= now or row["delivered_at"] or row["terminal_at"]):
        return None
    return row


def managed_claim_receipt(conn, claim, owner):
    row = _active_managed_claim(conn, claim, owner, time.time())
    return (True, _managed_receipt(conn, row["tell_id"])) if row is not None else (False, None)


def _epoch(value):
    try:
        if type(value) in (float, int):
            return float(value) if math.isfinite(value) else None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (AttributeError, OverflowError, TypeError, ValueError):
        return None


def managed_envelope(row, meta, receipt):
    """Match the original marked request and native attempt before using evidence."""
    from tell_proof import trigger_wire

    if receipt is None:
        return None, "native_receipt_missing"
    rowid, _, encoded = receipt
    try:
        payload = json.loads(encoded)
    except (TypeError, ValueError):
        return None, "native_receipt_malformed"
    if not isinstance(payload, dict):
        return None, "native_receipt_malformed"
    delivery, reply = payload.get("delivery"), payload.get("reply")
    if not isinstance(delivery, dict) or not isinstance(reply, dict):
        return None, "native_receipt_incomplete"

    target, generation = row["recipient_stream_id"], meta.get("root_generation")
    notice_id, tell_id = row["notice_id"], row["tell_id"]
    digest = hashlib.sha256((target + "\0" + row["body"]).encode()).hexdigest()
    if (not generation
            or (delivery.get("outbound_notice_id"), delivery.get("subscription_notice_id")) != (notice_id, notice_id)
            or (delivery.get("proof_generation"), delivery.get("notification_answer_generation")) != (generation, generation)
            or not isinstance(delivery.get("proof_session_created_at"), str)
            or _epoch(delivery["proof_session_created_at"]) is None
            or payload.get("payload_digest") != digest or delivery.get("request_payload_hash") != digest
            or trigger_wire(delivery) != row["body"]
            or any(type(part.get("ledger_row_id")) is not int
                   or (part.get("tell_id"), part.get("to_stream_id"), part["ledger_row_id"])
                   != (tell_id, target, rowid) for part in (delivery, reply))):
        return None, "native_receipt_binding_unverified"

    # A bound native confirmation survives gaps in preparation-only fields.
    if all(part.get("delivery_status") == "delivered" and part.get("submission_confirmed") is True
           for part in (delivery, reply)):
        return payload, "delivered"

    watermark = delivery.get("proof_watermark")
    if (type(watermark) is not int or watermark < 0 or watermark >= 2**63
            or any(part.get("proof_watermark_state") != "reachable"
                   or type(part.get("proof_watermark")) is not int
                   or part["proof_watermark"] != watermark for part in (delivery, reply))):
        return payload, "native_watermark_unverified"
    if all(part.get("delivery_status") == "proof_unavailable"
           and part.get("submission_confirmed") is False
           and type(part.get("submission_attempts")) is int and part["submission_attempts"] == 0
           and part.get("proof_event_id") is None for part in (delivery, reply)):
        return payload, "prepared"
    return payload, "native_confirmation_unverified"


def _original_closed(conn, row, delivery, now):
    host, sep, name = row["recipient_stream_id"].partition(":")
    if not sep:
        return False
    session = conn.execute(
        "SELECT s.created_at,s.status,s.closed_at,g.generation FROM sessions s "
        "JOIN v2_session_generations g USING(host,session_name) "
        "WHERE s.host=? AND s.session_name=?", (host, name),
    ).fetchone()
    if (session is None or session["status"] != "closed"
            or (session["created_at"], session["generation"])
            != (delivery["proof_session_created_at"], delivery["proof_generation"])):
        return False
    closed = _epoch(session["closed_at"])
    return closed is not None and _epoch(session["created_at"]) <= closed <= now


def _settle_managed(conn, claim, owner, receipt, max_attempts, retry_at, positive_only):
    from outbound_notices import PROOF_SETTLE_S
    from store_routing import enqueue_delivery_outcome_conn
    from tell_proof import retained_proof
    from thread_delivery_events import managed_failure_source

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        row = _active_managed_claim(conn, claim, owner, now)
        if row is None or _managed_receipt(conn, row["tell_id"]) != receipt:
            return unknown("notice_lease_or_receipt_changed")
        meta = json.loads(row["metadata"])
        if not (row["kind"] == "spec_completion_subscription"
                or row["kind"] == "thread_delivery" and meta.get("managed_desk_copy") is True):
            return unknown("notice_kind_changed")

        payload, state = managed_envelope(row, meta, receipt)
        if state == "delivered":
            conn.execute(
                "UPDATE v2_outbound_notices SET delivered_at=?,last_error=NULL,next_action=NULL,"
                "lease_owner=NULL,lease_until=NULL WHERE notice_id=?", (iso_now(), row["notice_id"]),
            )
            return {"state": "delivered"}
        if positive_only:
            return unknown("positive_proof_fence_changed")

        prepared = state == "prepared"
        if prepared and retained_proof(conn, payload) is not None:
            return {"state": "proven"}
        # Missing or unverifiable native timestamps start one durable age floor.
        notice_at = _epoch(row["created_at"])
        attempt_at = _epoch(receipt[1]) if prepared else None
        if attempt_at is None or notice_at is None or not notice_at <= attempt_at <= now:
            attempt_at = _epoch(meta.get("submission_uncertainty_observed_at"))
            if attempt_at is None:
                attempt_at = now
                meta["submission_uncertainty_observed_at"] = now
        floor = max(notice_at, attempt_at) + PROOF_TERMINAL_BOUND_S if notice_at is not None else None
        count_reached = row["attempts"] >= max_attempts
        bounded = count_reached and floor is not None and now >= floor
        closed = prepared and _original_closed(conn, row, payload["delivery"], now)
        expired = notice_at is not None and now >= notice_at + PROOF_SETTLE_S
        if not (closed or bounded or expired):
            if count_reached and floor is not None:
                retry_at = min(retry_at, floor)
            conn.execute(
                "UPDATE v2_outbound_notices SET last_error='submission_proof_pending',next_action=?,"
                "next_attempt_at=?,metadata=?,lease_owner=NULL,lease_until=NULL WHERE notice_id=?",
                ("retry evidence-only recipient readback", retry_at,
                 json.dumps(meta, sort_keys=True), row["notice_id"]),
            )
            return {"state": "retry"}

        evidence = {
            "tell_id": row["tell_id"], "recipient_stream_id": row["recipient_stream_id"],
            "recipient_generation": meta.get("root_generation"), "admitted_at": row["created_at"],
            "settlement_basis": ("original_binding_closed" if closed else "retry_bound_exhausted"
                                 if bounded else "settle_deadline_passed"),
            "proof_gap": "eligible_original_proof_unavailable" if prepared else state,
            **managed_failure_source(conn, row, meta),
        }
        if receipt is not None:
            evidence["tell_rowid"] = receipt[0]
        if payload is not None:
            delivery = payload["delivery"]
            evidence.update(
                recipient_birth=delivery["proof_session_created_at"],
                request_sha256=payload["payload_digest"],
                wire_sha256=hashlib.sha256(delivery["text"].encode()).hexdigest(),
                native_confirmation={
                    part: payload[part]["submission_confirmed"] for part in ("delivery", "reply")
                    if type(payload[part].get("submission_confirmed")) is bool
                },
            )
        if prepared:
            evidence.update(watermark=delivery["proof_watermark"], submission_attempts=0)
        meta.update(delivery_undeliverable=True, attempted_delivery_failure=evidence)
        reason = "submission_proof_unavailable" if closed or bounded else "unproved_after_deadline"
        next_action = "inspect the original recipient evidence; retain the original notice and tell"
        conn.execute(
            "UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?,"
            "last_error=?,next_action=?,metadata=?,"
            "lease_owner=NULL,lease_until=NULL WHERE notice_id=?",
            (iso_now(), reason, reason, next_action, json.dumps(meta, sort_keys=True), row["notice_id"]),
        )
        if reason == "unproved_after_deadline":
            from store import settle_linked_tell_conn
            settle_linked_tell_conn(conn, row["tell_id"])
        enqueue_delivery_outcome_conn(conn, {**row, "next_action": next_action}, reason)
        return {"state": "terminal"}


async def reconcile(store, notice_id, owner, *, max_attempts, managed_claim=None,
                    receipt=None, retry_at=None, positive_only=False):
    """Return proven/terminal/typed unknown, using the existing notice lease."""
    deadline = time.monotonic() + ARCHIVE_SECONDS

    def snapshot(conn):
        if managed_claim is not None:
            return _settle_managed(conn, managed_claim, owner, receipt, max_attempts, retry_at, positive_only)
        values = _current(conn, notice_id, owner, max_attempts)
        row, meta, target, birth, anchor, tip, digest, tell = values
        rows = _read_rows(conn, target, birth, anchor, tip, HOT_ROW_LIMIT, deadline)
        archive_path = getattr(conn, 'history_archive_path', None)
        path = Path(archive_path) if archive_path else None
        return values, rows, path, _archive_binding(conn, path)

    try:
        result = await store.submit(snapshot)
        if managed_claim is not None:
            return result
        values, hot, archive_path, binding = result
        row, meta, target, birth, anchor, tip, digest, tell = values
        archived, archive_identity = await asyncio.to_thread(
            _archive_rows, archive_path, target, birth, anchor, tip, deadline, binding)
        merged = {}
        for eid, body in hot + archived:
            if eid in merged and merged[eid] != body:
                return unknown('conflicting_event_copies')
            merged[eid] = body
        if anchor not in merged:
            return unknown('archive_unavailable' if archive_identity is None else 'anchor_missing')
        events = []
        for eid, body in sorted(merged.items()):
            if time.monotonic() >= deadline:
                return unknown('readback_bound')
            event = json.loads(body)
            if not _valid_event(event, target):
                return unknown('malformed_event')
            if eid > anchor:
                events.append((eid, event))
        system = [(eid, event) for eid, event in events if system_submission_matches(event, row['body'])]
        if len(system) > 1:
            return unknown('ambiguous_system_proof')
        positive = system or [(eid, event) for eid, event in events
            if (event.get('kind') == 'USER' or (event.get('kind') == 'TELL'
                and isinstance((event.get('raw') or {}).get('peer_wire_text'), str)))
            and submission_text_matches(event, row['body'])]

        def finish(conn):
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                current = _current(conn, notice_id, owner, max_attempts)
                current_archive = getattr(conn, 'history_archive_path', None)
                if (current != values or _archive_binding(conn, archive_path) != binding
                        or _file_identity(archive_path) != archive_identity
                        or (Path(current_archive) if current_archive else None) != archive_path):
                    return unknown('evidence_changed')
                if (_read_rows(conn, target, birth, anchor, tip, HOT_ROW_LIMIT, deadline) != hot
                        or time.monotonic() >= deadline):
                    return unknown('evidence_changed')
                if positive:
                    eid, event = positive[0]
                    return {'state': 'proven', 'digest': digest, 'tell_id': row['tell_id'],
                            'proof': {'proof_state': 'proven', 'proof_watermark': anchor,
                                      'proof_event_id': eid, 'proof_event_at': event.get('timestamp')}}
                evidence = {'outcome': 'absent', 'watermark': anchor, 'through_daemon_seq': tip,
                            'generation': meta['root_generation'], 'checked_at': iso_now(),
                            'hot_rows': len(hot), 'archive_rows': len(archived)}
                metadata = {**meta, 'digest_absence_readback': evidence}
                if meta.get('front_desk_digest'):
                    metadata.update(event_kind='failure', event_detail='delivery')
                conn.execute('UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?, '
                    'last_error=?,next_action=?,metadata=?,lease_owner=NULL,lease_until=NULL '
                    'WHERE notice_id=? AND lease_owner=?',
                    (iso_now(), 'delivery_absent_after_bound', 'delivery_absent_after_bound',
                     'retain original tell; current owed digest uses the next ordinary deadline',
                     json.dumps(metadata, sort_keys=True), notice_id, owner))
                return {'state': 'terminal'}
        return await store.submit(finish)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and type(exc) is ValueError else type(exc).__name__
        return unknown(reason[:80])
