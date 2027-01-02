"""store.py — the ONLY module that touches SQLite.

Contract (v2_design.md module table):
  owns: SQLite writer and advisory reader workers, WAL, bounded queues.
  notes: **only** module touching the DB; the daemon's bounded retention job
         archives eligible history on a cadence so the hot set stays
         O(open).

The retention job lives in `retention.py` and runs its passes through `submit()`
like any other caller, one bounded batch per trip. Its loop-rule knobs are
documented on `retention.RetentionConfig`; the store's only obligations to it
are `path` (to locate the archive beside the hot DB) and the configured paired
history archive; compaction is offline maintenance.

Architecture constraint 2 (spec): zero blocking I/O on the event loop. The
asyncio side NEVER calls sqlite3 directly — it submits a callable to the queue
and awaits a future resolved by the worker thread.

Schema contract: v2 opens the SAME `sessions.db` as v1 (PK `(host,
session_name)`; `stream_id` is derived as `f"{host}:{session_name}"`, never
stored). v2-only auxiliary tables are prefixed `v2_` and are invisible to v1.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from contextvars import ContextVar
import copy
from datetime import datetime, timedelta, timezone
from functools import wraps
import hashlib
import inspect
import json
import logging
import os
import queue
import re
import sqlite3
import threading
import time
from typing import Any, Callable, NamedTuple
import unicodedata
import uuid

from retention import (HistoryConnection, prepare_history_schema, history_query, nonblocking_history,
                       next_receipt_rowid, bind_history_archive, default_archive_path,
                       migrate_route_batch_archive, ROUTE_ADDITIVE_COLUMNS, DELIVERY_PROOF_VALID,
                       DELIVERY_PROOF_TARGET, DELIVERY_PROOF_WIRE, RetentionError,
                       RECEIPT_PROOF_PREDICATE, RECEIPT_PROOF_WIRE,
                       committed_history_binding, _history_identity_conflict, ArchivedEvents)
from send_metadata import (SUMMARY_REQUEST_CUE, has_summary_request, message_reference, normalize_send_meta,
                           summary_request_block)
from loop_watchdog import StoreProgress, request_timing
import store_call_diag
from prockill import canonical_start
from session_summary import SUMMARY_TAIL_LIMIT, apply_message_summary, apply_tool_summary
from daemon_identity import SCHEMA_VERSION
from message_envelopes import HOME_HINTS, has_home_hint

import agent_stop
import attachment_locks
import store_exchange
import store_attachments
import store_usage
import store_ingest_checkpoint
import chat_recovery
import store_capacity_retry
import store_qa
import spawn_creation
import handoff as handoff_receipts
import store_lifecycle_authority as lifecycle_authority
import store_host_transfer as host_transfer
import coordination_holds
from store_assistant_binding import (
    ASSISTANT_BINDING_DDL, ASSISTANT_REBIND_AUDIT_DDL,
    ASSISTANT_REBIND_AUDIT_INDEX_DDL, ASSISTANT_HANDOFF_PROOF_DDL,
    ASSISTANT_RESTORE_EPISODE_DDL, ASSISTANT_RESTORE_ACTIVE_INDEX_DDL,
    migrate_restore_episode_grant_columns,
    ASSISTANT_RESTORE_AUDIT_DDL, ASSISTANT_RESTORE_AUDIT_REQUEST_INDEX_DDL,
    ASSISTANT_COMPOSITE_TELL_QUEUE_DDL, SCOPED_OWNERSHIP_DDL,
    AssistantBindingStoreMixin, _binding_conn, migrate_binding_to_named,
)
from assistant_lane_rulings import RULING_REQUESTS_DDL, ASSISTANT_LANE_OWNERSHIP_DDL, RULING_AUDIT_DDL
from voice_answers import VOICE_ANSWER_ACKS_DDL, VOICE_ANSWER_BINDINGS_DDL, VoiceAnswersStoreMixin
import store_attachments as operator_documents
from store_attachments import VIDEO_COMMAND
import store_consent as consent
from store_qa import QaStoreMixin, SpecInputsUnavailable, spec_binding_source
from store_exchange import ExchangeStoreMixin

from store_work_lanes import _WorkLanesStoreMixin, backfill_lane_icons, ensure_work_lane_schema
from store_work_index import WorkIndexStoreMixin
from store_work_lane_episodes import WorkLaneEpisodesStoreMixin
from store_screen_lease import SCREEN_LEASE_DDL, ScreenLeaseStoreMixin, release_holder_conn
from store_external_work import EXTERNAL_WORK_DDL, _ExternalWorkStoreMixin
from store_routing import (
    record_notice_proof_conn,
    thread_route_id,
    ASSISTANT_CLASSIFICATION_PASSES_DDL,
    ASSISTANT_CLASSIFICATION_PASSES_OWNER_INDEX_DDL,
    ASSISTANT_DEFERRED_TAG_FILING_DDL,
    ASSISTANT_COMPOSITE_LANES_DDL,
    ASSISTANT_COMPOSITE_OPERATIONS_DDL,
    ASSISTANT_COMPOSITE_PUBLICATIONS_DDL,
    ASSISTANT_COMPOSITE_QUESTION_BRIDGES_DDL,
    ASSISTANT_COMPOSITE_ROUTES_DDL,
    ASSISTANT_COMPOSITE_ROUTES_DUE_INDEX_DDL,
    ASSISTANT_COMPOSITE_TERMINAL_REPORTS_DDL,
    HOOK_POSITIONS_DDL,
    OUTBOUND_NOTICE_DDL,
    OUTBOUND_NOTICE_INDEX_DDL,
    ROUTING_INTEGRITY_AUDIT_DDL,
    ROUTING_INTEGRITY_DDL,
    ROUTING_INTEGRITY_NOTICE_DDL,
    ModelRoutingHooks,
    _RoutingStoreMixin,
    _routing_iso_now,
)
from store_specs import (
    UNASSIGNED,
    carried_assignment,
    effective_assignment,
    JSON_COLUMNS,
    SPEC_BINDING_PROVENANCE_KINDS,
    SPEC_JSON_COLUMNS,
    _SpecPersistenceMixin,
    _enc,
    _normalize_session_fields,
    _row,
    _session_row,
    normalize_spec_binding_provenance,
    normalize_spec_ids,
)
from claude_jsonl_norm import strip_peer_delivery_envelope
from submission_events import COMMITTED_PENDING_PROOF, COMMITTED_PENDING_PROOF_STATUSES, provider_text_digest
from receipt_proof import STALE_RECIPIENT, SWEPT_REASON
from v2_runtime import iso_now, primary_assistant_name


log = logging.getLogger("chat_streamd_v2.store")

_WRITER_CACHE_KIB = 64 * 1024
# The reader whose callback is running; a task bridged from that callback inherits it.
_READER_CALLBACK: ContextVar[Any] = ContextVar("store_reader_callback", default=None)

EVENT_PUSH_TARGET_SHA_KEY = "event_push.target_sha"
EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY = "event_push.target_sha.previous"
EVENT_PUSH_OBLIGATION_PREFIX = "event_push.obligation."
# Recovery ranges a host has not drained on this side; unreadable bounds count as undrained.
UNDRAINED_RANGES_SQL = (
    "SELECT r.checkpoint_id, r.range_id FROM v2_chat_recovery_ranges r "
    "JOIN v2_chat_checkpoints c ON c.checkpoint_id=r.checkpoint_id WHERE c.host=? AND "
    "CASE WHEN json_valid(r.fixed) THEN r.cursor < json_extract(r.fixed,'$.end') ELSE 1 END "
    "ORDER BY r.checkpoint_id, r.range_id"
)


def _json_or_none(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None


def _satellite_report_clean(row):
    """Only a completed report of exactly no gaps and integer zero pending is known clean."""
    return (isinstance(row, dict) and type(row.get("recovery_gaps")) is list and not row["recovery_gaps"]
            and type(row.get("recovery_pending")) is int and row["recovery_pending"] == 0)


def carry_satellite_obligation(conn, host, raw, change=None, *, only_new_debt=False):
    """Copy a satellite runtime row's known debt into ``event_push.obligation.<host>``.

    Runs inside the transaction that may invalidate or replace the row (daemon
    start, pin change, a replacing push). Total over any stored text and
    monotone: it adds gaps verbatim, raises the pending count, adds undrained
    ranges, keeps text it cannot parse and appends pin changes. It never clears.
    With ``only_new_debt`` it writes nothing when an existing record would gain none.
    """
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    row = _json_or_none(text)
    row = row if isinstance(row, dict) else None
    gaps = row.get("recovery_gaps") if row is not None else None
    pending = row.get("recovery_pending") if row is not None else None
    undrained = [list(item) for item in conn.execute(UNDRAINED_RANGES_SQL, (host,))]
    key = EVENT_PUSH_OBLIGATION_PREFIX + host
    stored = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    if not stored and _satellite_report_clean(row) and not undrained:
        return  # a completed clean report with nothing undrained: no debt to carry
    record = {"v": 1, "host": host, "gaps": [], "gaps_incarnation": None, "pending": None,
              "undrained": [], "unparsed": [], "pins": []}
    debt, known = ("gaps", "gaps_incarnation", "pending", "undrained", "unparsed", "pins"), None
    old = _json_or_none(stored[0]) if stored else None
    if (isinstance(old, dict) and old.get("v") == 1 and old.get("host") == host
            and all(isinstance(old.get(field), list) for field in ("gaps", "undrained", "unparsed", "pins"))
            and (old.get("pending") is None or type(old.get("pending")) is int)):
        record.update(old)
        known = json.dumps([record[field] for field in debt])
    elif stored:
        record["unparsed"].append(stored[0] if isinstance(stored[0], str) else repr(stored[0]))
    seen = {json.dumps(gap, sort_keys=True) for gap in record["gaps"]}
    if isinstance(gaps, list) and gaps:
        for gap in gaps:
            canonical = json.dumps(gap, sort_keys=True)
            if canonical not in seen:
                seen.add(canonical)
                record["gaps"].append(gap)
        record["gaps_incarnation"] = row.get("incarnation")
    if type(pending) is int and pending > (record["pending"] or 0):
        record["pending"] = pending
    record["undrained"] += [item for item in undrained if item not in record["undrained"]]
    if row is None and text not in record["unparsed"]:
        record["unparsed"].append(text)
    if only_new_debt and not change and known == json.dumps([record[field] for field in debt]):
        return  # nothing new: last_row keeps the row that last added debt
    if row is not None:
        record["last_row"] = row
    if change:
        record["pins"].append({"at": time.time(), "old": change[0], "new": change[1]})
    record["updated_at"] = time.time()
    conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (key, json.dumps(record)))


# Runnable Queued Send now rows. Keep this text identical in the partial index
# and queued_send_now's drain; CASE keeps unrelated non-JSON kv values writable.
QUEUED_SEND_NOW_RUNNABLE = (
    "CASE WHEN k GLOB 'queued-send-now.operation.*' AND json_valid(v) THEN "
    "json_extract(v,'$.state') NOT IN ('completed','cancelled','indeterminate','queued') "
    "OR (json_extract(v,'$.state')='indeterminate' "
    "AND json_extract(v,'$.reason') IN ('key_dispatch_uncertain','key_dispatch_crash')) END"
)
QUEUED_SEND_NOW_RUNNABLE_INDEX_DDL = (
    f"CREATE INDEX IF NOT EXISTS idx_kv_queued_send_now_runnable ON kv(k) WHERE {QUEUED_SEND_NOW_RUNNABLE}"
)
_FULL_GIT_SHA = re.compile(r"[0-9a-fA-F]{40}\Z")
_RECEIPT_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_SEND_REQUEST_ID_RE = re.compile(r"send-[A-Za-z0-9_-]{1,123}\Z")
_PROVENANCE_ID_MAX = 256
#: 2 adds the usage provenance tables (store_usage.DDL); older daemons ignore both.
_TRUSTED_STATUS_NOTICE_KINDS = frozenset({"status_card", "status_card_combined"})
_TRUSTED_NOTIFICATION_ANSWER_METADATA_KEYS = frozenset({
    "canonical_intent",
    "notification_id",
    "producer_session_generation",
    "producer_stream_id",
    "question_id",
    "schema",
})
_TRUSTED_STATUS_BINDING_KEYS = frozenset({
    "body_sha256",
    "kind",
    "notice_id",
    "pre_input_watermark",
    "proof_event_id",
    "recipient_stream_id",
    "session_generation",
})
_CLIENT_USER_BINDING_KEYS = (
    "client_origin", "optimistic_id", "request_id", "receipt_id",
)


def _nonempty_client_binding(event: dict[str, Any]) -> bool:
    raw = event.get("raw")
    raw = raw if isinstance(raw, dict) else {}
    for key in _CLIENT_USER_BINDING_KEYS:
        value = event.get(key)
        raw_value = raw.get(key)
        if value is True or raw_value is True:
            return True
        for candidate in (value, raw_value):
            if candidate is not None and candidate is not False:
                if not isinstance(candidate, str) or candidate.strip():
                    return True
    return False


def _strip_reserved_daemon_notice(event: dict[str, Any]) -> dict[str, Any]:
    projected = dict(event)
    raw = projected.get("raw")
    if isinstance(raw, dict) and "daemon_notice" in raw:
        cleaned = dict(raw)
        cleaned.pop("daemon_notice", None)
        if cleaned:
            projected["raw"] = cleaned
        else:
            projected.pop("raw", None)
    return projected


def _project_daemon_notice_events_conn(
    conn: sqlite3.Connection,
    events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Strip the reserved namespace, then attach only an exact fixed proof.

    This is the one projection authority used by both durable reads and live
    broadcasts. Provider-supplied daemon_notice raw data never survives the
    first line of this function.
    """
    from tell_proof import trigger_wire

    stripped = [_strip_reserved_daemon_notice(event) for event in events]
    event_ids_by_stream: dict[str, set[int]] = {}
    for event in stripped:
        # Necessary predicates of the final proof check only. Keep stripping
        # universal, and leave authority to the exact binding checks below.
        if (
            str(event.get("kind") or "").upper() != "USER"
            or _nonempty_client_binding(event)
            or not str(event.get("text") or "").startswith("[pentacle-notice:")
        ):
            continue
        stream_id = str(event.get("stream_id") or "")
        event_id = event.get("daemon_seq")
        if (
            stream_id
            and isinstance(event_id, int)
            and not isinstance(event_id, bool)
            and event_id > 0
        ):
            event_ids_by_stream.setdefault(stream_id, set()).add(event_id)
    if not event_ids_by_stream:
        return stripped

    bindings: dict[tuple[str, int], dict[str, Any] | None] = {}
    for stream_id, event_ids in event_ids_by_stream.items():
        rows = conn.execute(
            """SELECT notice_id, kind, recipient_stream_id, body, proof_binding
               FROM v2_outbound_notices
               WHERE recipient_stream_id=? AND proof_binding IS NOT NULL
                 AND kind IN ('status_card','status_card_combined')""",
            (stream_id,),
        ).fetchall()
        for row in rows:
            try:
                binding = json.loads(row["proof_binding"])
            except (TypeError, ValueError):
                continue
            if not isinstance(binding, dict) or frozenset(binding) != _TRUSTED_STATUS_BINDING_KEYS:
                continue
            event_id = binding.get("proof_event_id")
            if (
                not isinstance(event_id, int)
                or isinstance(event_id, bool)
                or event_id not in event_ids
                or binding.get("recipient_stream_id") != stream_id
                or not str(binding.get("session_generation") or "")
                or binding.get("notice_id") != row["notice_id"]
                or binding.get("kind") != row["kind"]
                or row["kind"] not in _TRUSTED_STATUS_NOTICE_KINDS
            ):
                continue
            key = (stream_id, event_id)
            bindings[key] = binding if key not in bindings else None

        answer_rows = conn.execute(
            """SELECT n.notice_id, n.dedupe_key, n.recipient_stream_id,
                      n.tell_id, n.body, n.metadata, t.reply AS tell_reply
               FROM v2_outbound_notices n
               JOIN v2_tell_deliveries t ON t.tell_id=n.tell_id
               WHERE n.recipient_stream_id=? AND n.kind='notification_answer'
                 AND n.delivered_at IS NOT NULL AND n.terminal_at IS NULL""",
            (stream_id,),
        ).fetchall()
        for row in answer_rows:
            try:
                metadata = json.loads(row["metadata"])
                tell_envelope = json.loads(row["tell_reply"])
            except (TypeError, ValueError):
                continue
            reply = (
                tell_envelope.get("reply")
                if isinstance(tell_envelope, dict) else None
            )
            delivery = (
                tell_envelope.get("delivery")
                if isinstance(tell_envelope, dict) else None
            )
            notice_id = str(row["notice_id"] or "")
            notification_id = (
                str(metadata.get("notification_id") or "")
                if isinstance(metadata, dict) else ""
            )
            generation = (
                str(metadata.get("producer_session_generation") or "")
                if isinstance(metadata, dict) else ""
            )
            event_id = delivery.get("proof_event_id") if isinstance(delivery, dict) else None
            watermark = delivery.get("proof_watermark") if isinstance(delivery, dict) else None
            expected_digest = hashlib.sha256(
                f"{stream_id}\x00{str(row['body'] or '')}".encode()
            ).hexdigest()
            if (
                not isinstance(metadata, dict)
                or frozenset(metadata) != _TRUSTED_NOTIFICATION_ANSWER_METADATA_KEYS
                or metadata.get("schema") != "v2_notification_answer_v1"
                or not isinstance(metadata.get("canonical_intent"), dict)
                or metadata.get("producer_stream_id") != stream_id
                or not generation
                or not notification_id
                or not str(metadata.get("question_id") or "")
                or notice_id != f"notification-answer-{notification_id}"
                or row["dedupe_key"] != notice_id
                or row["tell_id"] != notice_id
                or not isinstance(reply, dict)
                or not isinstance(delivery, dict)
                or tell_envelope.get("payload_digest") != expected_digest
                or delivery.get("request_payload_hash") != expected_digest
                or reply.get("tell_id") != notice_id
                or delivery.get("tell_id") != notice_id
                or reply.get("to_stream_id") != stream_id
                or delivery.get("to_stream_id") != stream_id
                or trigger_wire(delivery) != str(row["body"] or "")
                or delivery.get("notification_answer_generation") != generation
                or reply.get("delivery_status") != "delivered"
                or delivery.get("delivery_status") != "delivered"
                or reply.get("submission_confirmed") is not True
                or delivery.get("submission_confirmed") is not True
                or reply.get("confirmation_status") != "confirmed"
                or reply.get("action_committed") is not True
                or reply.get("confirmation_pending") is not False
                or reply.get("proof_state") != "proven"
                or delivery.get("proof_state") != "proven"
                or not isinstance(event_id, int)
                or isinstance(event_id, bool)
                or event_id not in event_ids
                or reply.get("proof_event_id") != event_id
                or not isinstance(watermark, int)
                or isinstance(watermark, bool)
                or watermark < 0
                or event_id <= watermark
                or reply.get("proof_watermark") != watermark
                or not str(row["body"] or "").startswith(
                    f"[pentacle-notice:{notice_id}]\n[notification.answer]\n"
                    f"notification_id={notification_id}\n"
                )
            ):
                continue
            binding = {
                "body_sha256": hashlib.sha256(
                    str(row["body"] or "").encode("utf-8")
                ).hexdigest(),
                "kind": "notification_answer",
                "notice_id": notice_id,
                "pre_input_watermark": watermark,
                "proof_event_id": event_id,
                "recipient_stream_id": stream_id,
                "session_generation": generation,
            }
            if delivery["text"] != row["body"]:
                binding["submitted_sha256"] = hashlib.sha256(delivery["text"].encode()).hexdigest()
                binding["trigger_text"] = row["body"]
            key = (stream_id, event_id)
            bindings[key] = binding if key not in bindings else None

    projected: list[dict[str, Any]] = []
    for event in stripped:
        stream_id = str(event.get("stream_id") or "")
        event_id = event.get("daemon_seq")
        binding = bindings.get((stream_id, event_id))
        if (
            not isinstance(binding, dict)
            or str(event.get("kind") or "").upper() != "USER"
            or _nonempty_client_binding(event)
        ):
            projected.append(event)
            continue
        body = str(event.get("text") or "")
        body_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
        notice_id = str(binding["notice_id"])
        if (
            body_sha256 != binding.get("submitted_sha256", binding["body_sha256"])
            or not body.startswith(f"[pentacle-notice:{notice_id}]\n")
        ):
            projected.append(event)
            continue
        raw = event.get("raw")
        clean_raw = dict(raw) if isinstance(raw, dict) else {}
        clean_raw["daemon_notice"] = {
            "schema_version": 1,
            "kind": binding["kind"],
            "notice_id": notice_id,
            "stream_id": stream_id,
            "session_generation": binding["session_generation"],
            "event_id": event_id,
            "body_sha256": binding["body_sha256"],
        }
        projected.append({**event, "raw": clean_raw, "text": binding.get("trigger_text", body)})
    return projected


class _EntryDropped:
    """One entry whose lifecycle predicate missed inside a batch CAS.

    Distinct from ``None`` (nothing new was stored — a durable replay, or a
    superseded Claude binding) so a caller can report the miss for that one
    entry instead of rejecting every entry the same host pushed alongside it.
    """

    __slots__ = ()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "ENTRY_DROPPED"


#: Sentinel returned in place of a sequence for a per-entry predicate miss.
ENTRY_DROPPED = _EntryDropped()


def _send_wire_digest(value: str) -> str:
    """Hash the normalized injected prompt without retaining staged paths."""
    cleaned = _RECEIPT_ANSI_RE.sub("", value or "").replace("\r", "").replace("\u00a0", " ")
    normalized = "\n".join(line.rstrip() for line in cleaned.split("\n")).strip()
    if not normalized:
        return ""
    normalized = re.sub(r"\s+", " ", normalized)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _safe_provenance_id(value: object) -> str | None:
    """Keep actor claims bounded and metadata-only in durable projections."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:_PROVENANCE_ID_MAX]


def _decode_spawn_outcome(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Decode the optional structured delivery receipt once at the store edge."""
    if row and isinstance(row.get("delivery_receipt"), str):
        try:
            decoded = json.loads(row["delivery_receipt"])
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, dict):
            row["delivery_receipt"] = decoded
            if isinstance(decoded.get("handoff"), dict):
                decoded["handoff"] = handoff_receipts.public(row)
    return row


def _spawn_cancelled(conn: sqlite3.Connection, host: str, name: str, request_id: str) -> bool:
    # A nonempty request is cancelled on every name (raw equality on the
    # partial request index); a legacy empty request only on its own name.
    tombstone = conn.execute(
        "SELECT 1 FROM v2_spawn_cancellations WHERE host=? AND request_id=? AND request_id != ''",
        (host, request_id),
    ) if request_id else conn.execute(
        "SELECT 1 FROM v2_spawn_cancellations WHERE host=? AND session_name=? "
        "AND COALESCE(request_id, '')=''", (host, name),
    )
    return tombstone.fetchone() is not None or conn.execute(
        "SELECT 1 FROM v2_spawn_outcomes WHERE host=? AND session_name=? "
        "AND COALESCE(request_id, '')=? AND state='cancelled'",
        (host, name, request_id),
    ).fetchone() is not None


def _spawn_reservation(conn: sqlite3.Connection, host: str, name: str,
                       request_id: str, nonce: str | None = None) -> dict[str, Any] | None:
    row = _row(conn.execute(
        "SELECT * FROM v2_stream_reservations WHERE host=? AND session_name=? "
        "AND COALESCE(request_id, '')=?", (host, name, request_id),
    ).fetchone())
    if row is None or (nonce is not None and str(row.get("nonce") or "") != nonce):
        return None
    return None if _spawn_cancelled(conn, host, name, request_id) else row


def hold_view(row: Any) -> dict[str, Any] | None:
    """A hold row as callers compare and digest it. A NULL provider scope is
    omitted, so every unscoped hold digest is byte-identical to the
    pre-scope schema."""
    if row is None:
        return None
    value = dict(row)
    if value.get("provider") is None:
        value.pop("provider", None)
    return value


def hold_applies(row: Any, provider: str | None) -> bool:
    """A NULL scope holds every provider. A scoped hold refuses only spawns
    whose resolved provider equals it; an unresolved provider counts as a match."""
    scope = dict(row).get("provider") if row is not None else None
    return scope is None or not provider or scope == provider


def _canary_admitted(conn: sqlite3.Connection, admits: Callable[..., Any] | None,
                     canary: dict[str, Any] | None, now: float, host: str, session_name: str) -> Any:
    """The wired upgrade hook's verdict on a held canary; with no hook or no canary, None (refused)."""
    if admits is None or canary is None:
        return None
    return admits(conn, canary, now, host=host, session_name=session_name)


def _admission_held(conn: sqlite3.Connection, host: str, now: float,
                    provider: str | None = None) -> bool:
    """Is a spawn admission freeze active for `host` and `provider` right now?
    Read inside the admitting store txn (QA cycle-3 astra-[3]) so the hold
    check and the claim are ONE serialized operation -- a freeze set between a
    separate pre-check and the claim can no longer let a new admission slip
    through."""
    row = conn.execute(
        "SELECT held_until, provider FROM v2_spawn_admission_hold WHERE host=?", (host,)
    ).fetchone()
    return row is not None and float(row["held_until"]) >= now and hold_applies(row, provider)


def _initial_admission_paused(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM kv WHERE k=?",("provider_cli.initial_admission_pause",)).fetchone() is not None


SpawnCommissionerCheck = Callable[[sqlite3.Connection, float], str]


def _claim_transaction(operation):
    """Roll back even when a pre-insert admission hook raises."""
    def transaction(conn):
        with conn:
            return operation(conn)
    return transaction


def _prune_execution_claims(conn):
    conn.execute("DELETE FROM kv WHERE k GLOB 'lane.claim:*' AND NOT EXISTS "
                 "(SELECT 1 FROM v2_stream_reservations WHERE k='lane.claim:'||host||':'||session_name)")


def _insert_stream_reservation(
    conn: sqlite3.Connection, *, host: str, session_name: str, request_id: str,
    expires_at: float, nonce: str, owner_instance_id: str,
    idempotency_key: str, request_payload_hash: str, now: float,
    commissioner_check: SpawnCommissionerCheck | None,
    execution_spec: str | None = None,
) -> None:
    """Write the one canonical stream-reservation row for both claim paths."""
    if _spawn_cancelled(conn, host, session_name, request_id):
        raise sqlite3.IntegrityError("spawn request was cancelled")
    commissioner = None
    if commissioner_check is not None:
        if conn.execute(
            "SELECT 1 FROM v2_stream_reservations WHERE host=? AND session_name=?",
            (host, session_name),
        ).fetchone():
            raise sqlite3.IntegrityError("stream is already reserved")
        commissioner = commissioner_check(conn, now)
    conn.execute(
        "INSERT INTO v2_stream_reservations "
        "(host, session_name, request_id, expires_at, nonce, owner_instance_id, "
        "idempotency_key, request_payload_hash, commissioner_stream_id) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (host, session_name, request_id, expires_at, nonce or None,
         owner_instance_id or None, idempotency_key or None,
         request_payload_hash or None, commissioner),
    )
    if execution_spec:
        # Keep a bare claim visible until the durable intent carries its assignment.
        conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                     (f"lane.claim:{host}:{session_name}", execution_spec))


def _upsert_spawn_outcome(
    conn: sqlite3.Connection, host: str, session_name: str, state: str, **fields: Any
) -> bool:
    """Write one `v2_spawn_outcomes` row inside the CALLER's transaction (no
    commit). Factored out of `set_spawn_outcome` so an atomic multi-write op
    (e.g. `cancel_reservation_fenced`) can terminalize an outcome and mutate the
    reservation in the SAME single-writer txn."""
    request_id = str(fields.get("request_id") or "")
    if _spawn_cancelled(conn, host, session_name, request_id):
        return False
    prior = conn.execute(
        "SELECT state FROM v2_spawn_outcomes WHERE host=? AND session_name=?", (host, session_name),
    ).fetchone()
    if prior is not None and prior["state"] == "cancelled" and not _spawn_reservation(
        conn, host, session_name, request_id,
    ):
        return False
    conn.execute(
        "INSERT INTO v2_spawn_outcomes (host, session_name, request_id, state, reason,"
        " effective_model, effective_effort, delivery_evidence, delivery_receipt, updated_at,"
        " idempotency_key, request_payload_hash, readiness_timed_out)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(host, session_name) DO UPDATE SET request_id=excluded.request_id,"
        " state=excluded.state, reason=excluded.reason, effective_model=excluded.effective_model,"
        " effective_effort=excluded.effective_effort,"
        " delivery_evidence=excluded.delivery_evidence, delivery_receipt=excluded.delivery_receipt,"
        " updated_at=excluded.updated_at,"
        " idempotency_key=COALESCE(excluded.idempotency_key, v2_spawn_outcomes.idempotency_key),"
        " request_payload_hash=COALESCE(excluded.request_payload_hash, v2_spawn_outcomes.request_payload_hash),"
        " readiness_timed_out=excluded.readiness_timed_out"
        " WHERE v2_spawn_outcomes.state != 'cancelled' "
        " OR COALESCE(v2_spawn_outcomes.request_id, '') != COALESCE(excluded.request_id, '')",
        (
            host, session_name, fields.get("request_id"), state, fields.get("reason"),
            fields.get("effective_model"), fields.get("effective_effort"),
            fields.get("delivery_evidence"),
            json.dumps(fields["delivery_receipt"], separators=(",", ":"))
            if isinstance(fields.get("delivery_receipt"), dict) else fields.get("delivery_receipt"),
            time.time(),
            fields.get("idempotency_key"), fields.get("request_payload_hash"),
            1 if fields.get("readiness_timed_out") else 0,
        ),
    )
    if state == "cancelled":
        # Persist the immutable request tombstone, carrying the creation nonce
        # (QA cycle-3 luna-[2]) so cleanup/identity can survive name reuse even
        # holding only the tombstone. Explicit columns: the cancellation table
        # has the extra `nonce`, so `SELECT *` no longer aligns.
        conn.execute(
            f"INSERT OR IGNORE INTO v2_spawn_cancellations ({_SPAWN_OUTCOME_COLUMNS}, nonce) "
            f"SELECT {_SPAWN_OUTCOME_COLUMNS}, ? FROM v2_spawn_outcomes "
            "WHERE host=? AND session_name=? AND state='cancelled'",
            (fields.get("nonce"), host, session_name),
        )
    return True


_ATTACHMENT_PREINPUT_FAILURES = frozenset({"attachment_fetch_failed", "attachment_stage_failed"})


def _send_is_alias(row):
    return (row["reason"] or "").startswith("coalesced_replay:")


def _send_metadata(row):
    try:
        meta = json.loads(row["meta_json"])
    except (TypeError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def _inherit_front_desk_delivery_id(meta, prior):
    """Keep the logical delivery key when admission reuses a prior send."""
    delivery = meta.get("_front_desk_delivery")
    previous = (_send_metadata(prior) or {}).get("_front_desk_delivery")
    if (isinstance(delivery, dict) and isinstance(previous, dict)
            and delivery.get("logical_recipient") == previous.get("logical_recipient")
            and previous.get("id")):
        delivery["id"] = previous["id"]


def _send_replay_source(row):
    if not _send_is_alias(row):
        return None
    source = (_send_metadata(row) or {}).get("_replay_source")
    if isinstance(source, list) and len(source) == 2 and all(isinstance(key, str) and key for key in source):
        return tuple(source)
    return None


def _send_logical_identity(row):
    return (row["to_stream_id"], row["actor_stream_id"], bool(row["actor_trusted"]), row["optimistic_id"],
            row["display_text"], row["attachments_json"])


def _send_payload_digest(row):
    """The delivered text without a summary request, whose message ID differs on every resend."""
    request = (_send_metadata(row) or {}).get("_summary_request")
    return request["payload_digest"] if isinstance(request, dict) else row["wire_digest"]


def _send_pair(row):
    return row["request_id"], row["receipt_id"]


def _send_receipt_history(conn, target, request, *, receipt_id=None, receipt_stream=None):
    by_receipt = " AND receipt_id=?" if receipt_id is not None else ""
    parameters = (target, request) if receipt_id is None else (target, request, receipt_id)
    return history_query(conn,
        "SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE to_stream_id=? AND request_id=?"
        f"{by_receipt} ORDER BY rowid", parameters, receipt_stream=receipt_stream).fetchall()


def _physical_send_rows(conn, target, source):
    return [row for row in _send_receipt_history(conn, target, source[0], receipt_id=source[1],
                                                receipt_stream=target) if not _send_is_alias(row)]


def _send_lifecycle_marker(meta):
    scope = meta.get("_send_lifecycle")
    if (isinstance(scope, list) and len(scope) == 2
            and (scope[0] is None or isinstance(scope[0], str)) and isinstance(scope[1], str)):
        return tuple(scope)
    return None


def _send_attempt_lifecycle(conn, physical):
    """Use the claim's scope or the pre-input anchor written by an older daemon."""
    from receipt_proof import epoch

    claim = physical[0]
    meta = _send_metadata(claim) or {}
    if "_send_lifecycle" in meta:
        return _send_lifecycle_marker(meta)
    scopes = set()
    for row in physical:
        proof = (_send_metadata(row) or {}).get("_input_proof")
        if isinstance(proof, dict):
            birth, generation = proof.get("proof_session_created_at"), proof.get("proof_generation")
            if isinstance(birth, str) and isinstance(generation, str):
                scopes.add((birth, generation))
    if scopes:
        return next(iter(scopes)) if len(scopes) == 1 else None
    birth, generation = _history_lifecycle_conn(conn, claim["to_stream_id"], None)
    if birth is None:
        return birth, generation
    # Older receipt rows have second precision. Use the lifecycle's birth,
    # including receipts admitted during its first second.
    born, admitted = epoch(birth), epoch(claim["created_at"])
    if born is not None and admitted is not None and admitted >= int(born):
        host, _, name = claim["to_stream_id"].partition(":")
        overlap = conn.execute(
            "SELECT 1 FROM v2_session_generation_history WHERE host=? AND session_name=? AND generation<>? "
            "AND (closed_at IS NULL OR CAST(strftime('%s',closed_at) AS INTEGER)>=?) LIMIT 1",
            (host, name, generation, admitted),
        ).fetchone()
        if overlap is None:
            return birth, generation
    return None


def _valid_send_alias(conn, row, source, physical):
    """Validate the stamped alias row itself against the linked physical claim."""
    from receipt_proof import epoch

    if (not physical or row["receipt_rowid"] <= physical[0]["receipt_rowid"]
            or _send_logical_identity(row) != _send_logical_identity(physical[0])):
        return False
    if not row["optimistic_id"] and row["request_id"] != source[0]:
        return False
    scope = _send_attempt_lifecycle(conn, physical)
    meta = _send_metadata(row)
    if scope is None or meta is None or "_input_proof" in meta:
        return False
    original = (_send_metadata(physical[0]) or {}).get("_registered_chat")
    if (original != meta.get("_registered_chat") or original and _send_payload_digest(row) != _send_payload_digest(physical[0])):
        return False
    if "_send_lifecycle" in meta:
        return _send_lifecycle_marker(meta) == scope
    birth, generation = scope
    if birth is None:  # Legacy rows without a materialized session.
        return True
    born, stamped = epoch(birth), epoch(row["created_at"])
    if born is None or stamped is None or stamped < int(born):
        return False
    current_birth, current_generation = _history_lifecycle_conn(conn, row["to_stream_id"], None)
    if scope == (current_birth, current_generation):
        return True
    # An older unmarked alias can belong to a closed generation, but a row
    # written after that generation closed cannot establish that lineage.
    host, _, name = row["to_stream_id"].partition(":")
    boundary = conn.execute(
        "SELECT closed_at FROM v2_session_generation_history WHERE host=? AND session_name=? AND generation=?",
        (host, name, generation),
    ).fetchone()
    closed = epoch(boundary[0]) if boundary else None
    return closed is not None and stamped < int(closed)


def _attachment_failure_identity(physical):
    """Identify a physical attempt with an unambiguous pre-input failure."""
    if not physical or physical[0]["state"] != "accepted":
        return None
    latest = physical[-1]
    if (latest["state"] != "not_landed" or latest["delivery"] != "not_landed"
            or latest["reason"] not in _ATTACHMENT_PREINPUT_FAILURES):
        return None
    identity = _send_logical_identity(physical[0])
    for row in physical:
        meta = _send_metadata(row)
        if (meta is None or "_input_proof" in meta or _send_logical_identity(row) != identity
                or row["submission_confirmed"] or row["attempts"] not in (None, 0)
                or (row["state"], row["delivery"]) not in {("accepted", "accepted"), ("not_landed", "not_landed")}
                or (row["state"] == "not_landed" and row["reason"] not in _ATTACHMENT_PREINPUT_FAILURES)):
            return None
    return identity


def _witnessed_alias_recovery(conn, history, scope, identity):
    """Allow a recovery when every superseded binding names a proved pre-input failure."""
    from receipt_proof import PENDING_DELIVERIES

    attempts = {}
    for row in history:
        source = _send_replay_source(row)
        if (source is None or row["state"] != "accepted" or row["delivery"] not in PENDING_DELIVERIES
                or row["submission_confirmed"]):
            return False
        if source not in attempts:
            physical = _physical_send_rows(conn, row["to_stream_id"], source)
            if (not physical or _send_attempt_lifecycle(conn, physical) != scope
                    or _attachment_failure_identity(physical) != identity):
                return False
            attempts[source] = physical
        if not _valid_send_alias(conn, row, source, attempts[source]):
            return False
    return True


def _eligible_send_receipt_rows(conn, rows, *, validate_landing=True):
    """Ignore unsupported alias snapshots and obsolete pre-input bindings."""
    attempts = {}
    failures = {}
    for row in rows:
        if not _send_is_alias(row):
            if not validate_landing or _retained_send_landing_is_valid(conn, row):
                yield row
            continue
        source = _send_replay_source(row)
        if source is None or source[0] == row["request_id"]:
            continue
        target = row["to_stream_id"]
        key = (target, *source)
        if key not in attempts:
            attempts[key] = _physical_send_rows(conn, target, source)
        if not _valid_send_alias(conn, row, source, attempts[key]):
            continue
        if key not in failures:
            failures[key] = _attachment_failure_identity(attempts[key])
        if failures[key] is None:
            yield row


def _effective_send_receipt_row(conn: sqlite3.Connection, target: str, request: str, *,
                                receipt_stream: str | None = None, receipt_id: str | None = None) -> sqlite3.Row | None:
    """Canonical retained receipt row, shared by readers and transactional drain."""
    history = _send_receipt_history(conn, target, request, receipt_id=receipt_id, receipt_stream=receipt_stream)
    rows = list(_eligible_send_receipt_rows(conn, history))
    return _select_send_receipt_row(conn, target, rows)


def _select_send_receipt_row(conn, target, rows):
    from receipt_proof import epoch, proved_pending_precedence

    if not rows:
        return None
    prior, _conflict = proved_pending_precedence(rows)
    if prior is not None and ":" in target:
        current = conn.execute(
            "SELECT created_at FROM sessions WHERE host=? AND session_name=?",
            tuple(target.split(":", 1))).fetchone()
        if current is not None:
            birth, claim = epoch(current["created_at"]), epoch(rows[0]["created_at"])
            if birth is None or claim is None or birth >= claim:
                prior = None
    return prior if prior is not None else rows[-1]


def _current_send_receipts_for_wire(conn, target, digest, *, validate_landing=True, through_rowid=None):
    """Visit current receipt heads matching a wire digest, newest first."""
    heads = {}
    matches = history_query(conn,
        "SELECT rowid AS receipt_rowid,request_id FROM v2_send_receipts "
        "WHERE to_stream_id=? AND wire_digest=? ORDER BY rowid DESC", (target, digest), receipt_stream=target)
    for match in matches:
        if through_rowid is not None and match["receipt_rowid"] > through_rowid:
            continue
        request = match["request_id"]
        if request not in heads:
            history = _send_receipt_history(conn, target, request, receipt_stream=target)
            if through_rowid is not None:
                history = [row for row in history if row["receipt_rowid"] <= through_rowid]
            heads[request] = _select_send_receipt_row(conn, target, list(
                _eligible_send_receipt_rows(conn, history, validate_landing=validate_landing)))
        head = heads[request]
        if head is not None and head["receipt_rowid"] == match["receipt_rowid"]:
            yield head


def _legacy_send_has_unique_owner(conn, row, birth, *, through_rowid=None):
    # An inherited result uses the contenders visible at its write. Checking
    # those heads must not recursively revalidate the result being read.
    peers = _current_send_receipts_for_wire(conn, row["to_stream_id"], row["wire_digest"],
                                            validate_landing=through_rowid is None, through_rowid=through_rowid)
    return {_send_replay_source(peer) or _send_pair(peer) for peer in peers
            if peer["state"] != "not_landed" and peer["created_at"] >= birth} == {_send_pair(row)}


def _reserve_operator_input(conn, row, event, reserved):
    """A native identity already seen in the batch or in history cannot take a new claim."""
    from ingest import _identity_key
    from receipt_proof import has_retained_event_tail
    from tell_proof import is_primary_input

    if not is_primary_input(event) or event["raw"].get("native_segment_span"):
        return True
    identity = _identity_key(event)
    source = _send_replay_source(row) or _send_pair(row)
    if identity in reserved:
        return reserved[identity] == source
    tables = ["session_event_tail"]
    if has_retained_event_tail(conn):
        tables.append("receipt_archive.session_event_tail")
    birth, _ = _history_lifecycle_conn(conn, row["to_stream_id"], None)
    for table in tables:
        previous = conn.execute(
            f"SELECT event_json FROM {table} WHERE stream_id=? AND session_created_at=? AND identity=? LIMIT 1",
            (row["to_stream_id"], birth, identity)).fetchone()
        if previous:
            return _send_event_matches_source(conn, row["to_stream_id"], json.loads(previous[0]), source)
    reserved[identity] = source
    return True


def _send_user_stamp_row(conn, target, digest, event, *, reserved=()):
    from receipt_proof import bound_input_proof, epoch

    live = _history_lifecycle_conn(conn, target, None)
    event_at = epoch(event.get("timestamp"))
    candidates, historical, visited = [], [], set()
    for row in _current_send_receipts_for_wire(conn, target, digest):
        source = _send_replay_source(row) or _send_pair(row)
        if source in visited:
            continue
        visited.add(source)
        physical = _physical_send_rows(conn, target, source)
        if _send_attempt_lifecycle(conn, physical) != live:
            continue
        head = _select_send_receipt_row(conn, target, [
            record for record in physical if _retained_send_landing_is_valid(conn, record)
        ])
        if head is None or head["state"] == "not_landed" or head["reason"] == "front_desk_held":
            continue
        anchor = (_send_metadata(head) or {}).get("_input_proof")
        if not isinstance(anchor, dict):
            historical.append(row)
        elif (anchor.get("proof_event_id") is None and
                (event_at is None or event_at >= (epoch(physical[0]["created_at"]) or 0))):
            # A later landed receipt can carry the original pre-input metadata
            # after ingest has already bound an earlier row of this attempt.
            # That confirmed occurrence still owns its USER. It must not make
            # a second identical, newly admitted input ambiguous.
            consumed = any(record["submission_confirmed"] and (proof := bound_input_proof(record, *live))
                           and _bound_send_user_is_valid(conn, physical[0], proof) for record in physical)
            if not consumed and source not in reserved:
                candidates.append((physical[0]["receipt_rowid"], row))
    if len(candidates) == 1:
        return candidates[0][1]
    if candidates and not historical and all(_operator_send(head) for _, head in candidates):
        # Repeated operator text is ordered by admission, never by a later
        # completion row. Keep independent actors and non-native inputs apart.
        from tell_proof import is_primary_input
        if (is_primary_input(event) and event_at is not None
                and len({head["actor_stream_id"] for _, head in candidates}) == 1):
            return min(candidates, key=lambda pair: pair[0])[1]
    if not candidates and len(historical) == 1:
        # Preserve presentation for legacy rows without a terminal proof anchor.
        # Such a projection alone never establishes a USER occurrence.
        return historical[0]
    return None


def _unstamped_materialized_send_display(conn, target, digest, event):
    """Hide a known injected wire without treating presentation as receipt proof."""
    from ingest import _identity_key
    from receipt_proof import ARCHIVE_USER_LIMIT, HOT_ROW_LIMIT, has_retained_event_tail
    from tell_proof import _send_occurrence_group

    text = event["text"]
    image_input = operator_documents.starts_sentence(text) or text.startswith(VIDEO_COMMAND)
    voice_input = "\n<voice-context-v1>\n" in text
    summary_input = has_summary_request(text)
    home_input = has_home_hint(text)
    if not (image_input or voice_input or summary_input or home_input):
        return None
    matches = history_query(conn, "SELECT * FROM v2_send_receipts WHERE to_stream_id=? "
                            "AND wire_digest=? ORDER BY rowid DESC LIMIT 65",
                            (target, digest), receipt_stream=target).fetchall()
    materialized = [row for row in matches
                    if ((image_input and row["attachments_json"] != "[]") or
                        (voice_input and normalize_send_meta(_send_metadata(row)).get("voice", {}).get("context_v1")) or
                        (summary_input and "_summary_request" in (_send_metadata(row) or {})) or
                        (home_input and (_send_metadata(row) or {}).get("_home_context")))]
    if not materialized:
        return None
    captions = {unicodedata.normalize("NFC", str(row["display_text"] or "")) for row in materialized}
    fallback = {"display_text": next(iter(captions)) if len(captions) == 1 and len(matches) <= 64 else ""}
    if len(matches) > 64 or not has_retained_event_tail(conn):
        return fallback
    birth, generation = _history_lifecycle_conn(conn, target, None)
    if not birth or event.get("session_generation", generation) != generation:
        return fallback
    members = _send_occurrence_group(conn, [("session_event_tail", HOT_ROW_LIMIT),
                                           ("receipt_archive.session_event_tail", ARCHIVE_USER_LIMIT)],
                                     target, birth, _identity_key(event))
    if not members:
        return fallback
    wire_digest = provider_text_digest(text)
    owners = {_send_pair(row): row for row in materialized}
    display = None
    for member in members.values():
        encoded = member["event_json"]
        if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != member["event_key"]:
            return fallback
        try:
            prior = json.loads(encoded)
        except (TypeError, ValueError):
            return fallback
        if not isinstance(prior, dict):
            return fallback
        stamp = prior.get("request_id"), prior.get("receipt_id")
        raw = prior.get("raw") if isinstance(prior.get("raw"), dict) else {}
        row = owners.get(stamp) if all(isinstance(value, str) for value in stamp) else None
        if (row is None or prior.get("kind") != "USER" or prior.get("stream_id") != target
                or prior.get("provider") != event.get("provider")
                or prior.get("timestamp") != event.get("timestamp")
                or prior.get("session_generation", generation) != generation
                or prior.get("provider_text_digest") != wire_digest
                or ("peer_wire_text" in raw and raw["peer_wire_text"] != text)
                or prior.get("text") != row["display_text"]):
            return fallback
        public = _send_receipt_row(row, include_attachments=True, include_display_text=True)
        safe = {"display_text": public["display_text"], "attachments": public.get("attachments", [])}
        if display is not None and display != safe:
            return fallback
        display = safe
    return display


def _send_receipt_row(
    row: sqlite3.Row, *, include_attachments: bool = False, include_display_text: bool = False,
    include_rowid: bool = False,
) -> dict[str, Any]:
    """Project a receipt without leaking staged paths, wire text, or bytes."""
    try:
        attachments = json.loads(str(row["attachments_json"] or "[]"))
    except (TypeError, ValueError):
        attachments = []
    if not isinstance(attachments, list):
        attachments = []
    result: dict[str, Any] = {
        "receipt_id": str(row["receipt_id"]),
        "request_id": str(row["request_id"]),
        "to_stream_id": str(row["to_stream_id"]),
        "state": str(row["state"]),
        "content_kind": str(row["content_kind"]),
        "attachment_count": len(attachments),
        "delivery": str(row["delivery"]),
        "submission_confirmed": bool(row["submission_confirmed"]),
        "created_at": str(row["created_at"]),
    }
    if include_rowid:
        result["receipt_rowid"] = int(row["receipt_rowid"])
    columns = set(row.keys())
    if "from_stream_id" in columns and row["from_stream_id"]:
        result["from_stream_id"] = str(row["from_stream_id"])
    if "actor_stream_id" in columns and row["actor_stream_id"]:
        result["actor_stream_id"] = str(row["actor_stream_id"])
    if "actor_trusted" in columns:
        result["actor_trusted"] = bool(row["actor_trusted"])
    if "meta_json" in columns:
        try:
            meta = json.loads(str(row["meta_json"] or "{}"))
        except (TypeError, ValueError):
            meta = {}
        if isinstance(meta, dict) and meta:
            result["meta"] = meta
    if row["optimistic_id"]:
        result["optimistic_id"] = str(row["optimistic_id"])
    if row["reason"]:
        result["reason"] = str(row["reason"])
    if row["attempts"] is not None:
        result["attempts"] = int(row["attempts"])
    if result["delivery"] == SEND_UNPROVED_DELIVERY:
        result.update(confirmation_status=SEND_UNPROVED_DELIVERY, confirmation_pending=False,
                      do_not_resubmit=True)
        if _send_late_proof(row):
            result["late_proof"] = True
    if include_attachments:
        result["attachments"] = [dict(item) for item in attachments if isinstance(item, dict)]
    # Only the existing USER event projection needs the already-safe display
    # text.  The durable query stays metadata-only and never returns the
    # injected attachment wire text (or a staged path).
    if include_display_text:
        result["display_text"] = str(row["display_text"] or "")
    return result


def _pending_tell_payload(payload):
    """The tell envelope still awaits proof: committed (status ``pending``) or
    prepared before its paste (``confirmation_pending`` with no status yet)."""
    reply, delivery = payload.get("reply"), payload.get("delivery")
    return (isinstance(reply, dict) and isinstance(delivery, dict)
            and (reply.get("confirmation_status") == "pending"
                 or ("confirmation_status" not in reply and reply.get("confirmation_pending") is True))
            and reply.get("delivery_status") in COMMITTED_PENDING_PROOF_STATUSES
            and delivery.get("delivery_status") in COMMITTED_PENDING_PROOF_STATUSES)


def _mark_tell_unproved(payload):
    for part in (payload["reply"], payload["delivery"]):
        part.update(confirmation_status="unproved_after_deadline", confirmation_pending=False)
    payload["reply"]["settled_unproved_at"] = iso_now()


def _tell_settlement(payload):
    """The deadline settlement a stored tell envelope carries, or None."""
    reply = payload.get("reply") if isinstance(payload, dict) else None
    if not isinstance(reply, dict) or reply.get("confirmation_status") not in (
            "unproved_after_deadline", "late_proof"):
        return None
    return {"settled_unproved_at": reply.get("settled_unproved_at"),
            "late_proof": reply.get("confirmation_status") == "late_proof"}


def _write_tell_envelope(conn, tell_id, payload, settled, *, verified=False):
    """The one write of an existing tell row's envelope.

    ``settled`` is the stored row's settlement, read before this write built
    ``payload``. A settled row stays settled: its time, ``do_not_resubmit`` and
    ``confirmation_pending=false`` are kept; ``verified`` proof is recorded as
    ``late_proof`` (also on an outbox notice settled unproved); any other
    write keeps ``unproved_after_deadline``. Nothing is resent."""
    if settled is not None:
        late = settled["late_proof"] or verified
        for part in (payload.get("reply"), payload.get("delivery")):
            if isinstance(part, dict):
                part.update(confirmation_status="late_proof" if late else "unproved_after_deadline",
                            confirmation_pending=False, do_not_resubmit=True)
                if late:
                    part["late_proof"] = True
        if settled["settled_unproved_at"] and isinstance(payload.get("reply"), dict):
            payload["reply"]["settled_unproved_at"] = settled["settled_unproved_at"]
    conn.execute("UPDATE v2_tell_deliveries SET reply=? WHERE tell_id=?",
                 (json.dumps(payload, separators=(",", ":")), tell_id))
    if verified:
        record_notice_proof_conn(conn, tell_id, payload)


def _expired_standalone_tell(conn, tell_id, created_at, payload, cutoff):
    """A committed tell still pending proof, created before ``cutoff``, that no
    outbox notice owns (those settle with their notice)."""
    return (float(created_at) < float(cutoff) and _pending_tell_payload(payload)
            and conn.execute("SELECT 1 FROM v2_outbound_notices WHERE tell_id=?", (tell_id,)).fetchone() is None)


def settle_linked_tell_conn(conn, tell_id):
    """Settle the pending tell row an outbox notice owns, in the notice's
    unproved terminal transaction; any other state is left alone."""
    row = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)).fetchone()
    try:
        payload = json.loads(row["reply"]) if row is not None else None
    except (TypeError, ValueError):
        return
    if isinstance(payload, dict) and _pending_tell_payload(payload):
        _mark_tell_unproved(payload)
        _write_tell_envelope(conn, tell_id, payload, None)


def expired_tell_candidates(conn, cutoff, limit, after_rowid=0):
    """Read-only: (rowid, tell_id, digest) of standalone pending tells past
    ``cutoff`` after ``after_rowid``, oldest first. Mirrors the writer's
    predicate; the caller's cursor keeps a refused row from starving later ones."""
    marks = ",".join("?" for _ in COMMITTED_PENDING_PROOF_STATUSES)
    statuses = sorted(COMMITTED_PENDING_PROOF_STATUSES)
    return [(int(row[0]), str(row[1]), str(row[2])) for row in conn.execute(
        "SELECT rowid, tell_id, json_extract(reply,'$.payload_digest') FROM v2_tell_deliveries "
        "WHERE rowid>? AND created_at<? AND json_valid(reply) "
        "AND json_type(reply,'$.payload_digest')='text' "
        "AND (json_extract(reply,'$.reply.confirmation_status')='pending' "
        "OR (json_type(reply,'$.reply.confirmation_status') IS NULL "
        "AND json_type(reply,'$.reply.confirmation_pending')='true')) "
        f"AND json_extract(reply,'$.reply.delivery_status') IN ({marks}) "
        f"AND json_extract(reply,'$.delivery.delivery_status') IN ({marks}) "
        "AND NOT EXISTS (SELECT 1 FROM v2_outbound_notices n WHERE n.tell_id=v2_tell_deliveries.tell_id) "
        "ORDER BY rowid LIMIT ?",
        (int(after_rowid), float(cutoff), *statuses, *statuses, max(1, int(limit))))]


SEND_UNPROVED_DELIVERY = "unproved_after_deadline"


def _send_late_proof(row):
    return row["delivery"] == SEND_UNPROVED_DELIVERY and (row["reason"] or "").startswith("late_proof:")


def _operator_send(row):
    return bool(row["actor_trusted"]) and str(row["actor_stream_id"] or "").startswith("operator:")


def expired_send_candidates(conn, cutoff, limit, after_rowid=0):
    """Read-only: (rowid, target, request) whose newest hot row is a pending
    send older than ``cutoff`` (ISO), after ``after_rowid``. The writer
    rechecks the effective attempt; the caller's cursor moves past refusals."""
    from receipt_proof import PENDING_DELIVERIES
    marks = ",".join("?" for _ in PENDING_DELIVERIES)
    return [(int(row[0]), str(row[1]), str(row[2])) for row in conn.execute(
        "SELECT r.rowid, r.to_stream_id, r.request_id FROM v2_send_receipts r "
        f"WHERE r.rowid>? AND r.state='accepted' AND r.delivery IN ({marks}) AND r.delivery!='accepted' AND r.created_at<? "
        "AND COALESCE(r.reason,'') NOT LIKE 'coalesced_replay:%' AND COALESCE(r.reason,'')!='front_desk_held' "
        "AND r.rowid=(SELECT MAX(x.rowid) FROM v2_send_receipts x "
        "WHERE x.to_stream_id=r.to_stream_id AND x.request_id=r.request_id) "
        "ORDER BY r.rowid LIMIT ?",
        (int(after_rowid), *sorted(PENDING_DELIVERIES), str(cutoff), max(1, int(limit))))]


def _settle_unproved_send_conn(conn, target, request, cutoff):
    """Append one unproved_after_deadline row for the effective pending attempt.

    Archive-aware: the effective row and its claim come from paired history.
    Aliases, held rows and proved or superseded attempts are left alone.
    """
    import receipt_proof as proof

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _effective_send_receipt_row(conn, target, request, receipt_stream=target)
        # Any committed-pending attempt settles, text or not; proof.pending()
        # stays the narrower text-proof predicate.
        if (current is None or _send_is_alias(current) or current["state"] != "accepted"
                or current["delivery"] not in proof.PENDING_DELIVERIES or current["reason"] == "front_desk_held"
                # An admission alone (no committed attempt yet) is not a delivery to settle.
                or current["delivery"] == "accepted"):
            return None
        claim = _send_receipt_history(conn, target, request, receipt_id=current["receipt_id"],
                                      receipt_stream=target)[0]
        claimed_at = proof.epoch(claim["created_at"])
        if claimed_at is None or claimed_at >= float(cutoff):
            return None
        return _insert_send_receipt_row(
            conn, to_stream_id=target, request_id=request, receipt_id=current["receipt_id"],
            state="accepted", optimistic_id=current["optimistic_id"], wire_digest=current["wire_digest"],
            display_text=current["display_text"], content_kind=current["content_kind"],
            attachments_json=current["attachments_json"], delivery=SEND_UNPROVED_DELIVERY,
            submission_confirmed=False, reason=current["reason"], attempts=current["attempts"],
            created_at=iso_now(), from_stream_id=current["from_stream_id"],
            actor_stream_id=current["actor_stream_id"], actor_trusted=bool(current["actor_trusted"]),
            meta_json=current["meta_json"], commit=False,
        )


def _unconfirmed_send_projection(result):
    result.update(state="accepted", delivery=COMMITTED_PENDING_PROOF, submission_confirmed=False)
    result.pop("attempts", None)
    return result


def _replayed_thread_send(conn, target, history, identity, thread_id):
    """The receipt of the same message already sent in the same thread, whoever leads it now."""
    if not history or _send_logical_identity(history[0]) != identity:
        return None
    chat = (_send_metadata(history[0]) or {}).get("_registered_chat")
    if not chat or thread_id not in (None, chat["thread_id"]):
        return None
    exact = _select_send_receipt_row(conn, target, list(_eligible_send_receipt_rows(conn, history)))
    if exact is None or "not_landed" in (exact["state"], exact["delivery"]):
        return None
    return _coalesced_winner(conn, exact)


def _coalesced_winner(conn, row):
    import receipt_proof
    from tell_proof import delivery_wire, RECEIPT_PROOF_PREDICATE, RECEIPT_PROOF_WIRE

    target, selected = row["to_stream_id"], _send_pair(row)
    source = _send_replay_source(row) or selected
    if source != selected:
        physical = _physical_send_rows(conn, target, source)
        original = _select_send_receipt_row(conn, target, [r for r in physical if _retained_send_landing_is_valid(conn, r)])
        if original is None or "not_landed" in (original["state"], original["delivery"]):
            result = _unconfirmed_send_projection(_project_send_receipt_row(conn, row, include_rowid=True))
            result["replay_source"] = list(source)
            return result
        row = original
    winner = _project_send_receipt_row(conn, row, include_rowid=True)
    winner["replay_source"] = list(source)
    pending = row["state"] == "accepted" and row["delivery"] in receipt_proof.PENDING_DELIVERIES
    if not pending:
        return winner
    # Any refused or conflicting physical claim makes this lookup inconclusive.
    bound = history_query(conn,
        "SELECT r.*,e.event_json,e.session_created_at AS birth FROM v2_send_receipts r JOIN session_event_tail e "
        "ON e.event_id=CASE WHEN json_valid(r.meta_json) THEN json_extract(r.meta_json,'$._input_proof.proof_event_id') END AND e.stream_id=r.to_stream_id "
        "WHERE r.to_stream_id=?1 AND r.request_id=?2 AND r.receipt_id=?3 AND NOT EXISTS "
        "(SELECT 1 FROM v2_send_receipts x WHERE x.to_stream_id=?1 AND x.request_id=?2 AND "
        "(x.state='not_landed' OR x.reason='front_desk_held' OR x.display_text!=?4 OR x.attachments_json!=?5)) "
        "ORDER BY r.rowid DESC LIMIT 1", (target, *source, row["display_text"], row["attachments_json"])).fetchone()
    if bound is None:
        return winner
    birth, generation = _history_lifecycle_conn(conn, target, None)
    proof = receipt_proof.bound_input_proof(bound, birth, generation)
    event = json.loads(bound["event_json"])
    wire = delivery_wire(event)
    # USER anchors can be retained even when attribution fails. Only ingest
    # settles them, using the full occurrence and lifecycle checks.
    if (not proof or bound["birth"] != birth or event.get("kind") != "TELL"
            or event.get("stream_id") != target or not isinstance(wire, str) or wire != proof.get("wire_text")
            or hashlib.sha256(wire.encode()).hexdigest() != proof.get("wire_sha256")
            or isinstance(event.get("raw"), dict) and event["raw"].get("bug_ref") == "ambiguous_delivery_span"):
        return winner
    if not _send_event_matches_source(conn, target, event, source):
        return winner
    rival = history_query(conn, f"SELECT 1 FROM v2_send_receipts WHERE to_stream_id=? AND {RECEIPT_PROOF_PREDICATE} "
        f"AND {RECEIPT_PROOF_WIRE}=? AND receipt_id!=? LIMIT 1", (target, wire, source[1])).fetchone()
    if not rival:
        winner.update(state="landed", delivery="landed", submission_confirmed=True)
    return winner


def _send_event_matches_source(conn, target, event, source):
    stamp = (event.get("request_id"), event.get("receipt_id"))
    if stamp == tuple(source):
        return True
    if not all(isinstance(key, str) and key for key in stamp):
        return False
    physical = _physical_send_rows(conn, target, source)
    stamped = _send_receipt_history(conn, target, stamp[0], receipt_id=stamp[1], receipt_stream=target)
    return bool(stamped) and all(
        _send_replay_source(row) == tuple(source) and _valid_send_alias(conn, row, source, physical)
        for row in stamped
    )


def _retained_send_events(conn, anchor):
    """Read one occurrence across hot and retained history without counting copies twice."""
    from receipt_proof import find_bound_event, has_retained_event_tail

    hot = find_bound_event(conn, anchor)
    archived = None
    if has_retained_event_tail(conn):
        archived = find_bound_event(conn, anchor, retained=True)
    fields = ("stream_id", "session_created_at", "event_key", "event_json", "identity")
    if hot is not None and archived is not None and any(hot[k] != archived[k] for k in fields):
        return None
    return hot if hot is not None else archived


def _insert_observed_send_landing(conn, latest, *, reason, commit=True):
    return _insert_send_receipt_row(
        conn, to_stream_id=latest["to_stream_id"], request_id=latest["request_id"], receipt_id=latest["receipt_id"],
        state="landed", optimistic_id=latest["optimistic_id"], wire_digest=latest["wire_digest"],
        display_text=latest["display_text"], content_kind=latest["content_kind"],
        attachments_json=latest["attachments_json"], delivery="landed", submission_confirmed=True,
        reason=reason, attempts=latest["attempts"], created_at=iso_now(),
        from_stream_id=latest["from_stream_id"], actor_stream_id=latest["actor_stream_id"],
        actor_trusted=bool(latest["actor_trusted"]), meta_json=latest["meta_json"], commit=commit)


def _ordered_operator_claim(conn, claim, other, occurrence):
    """An equal request is not a rival when this input belongs to the earlier claim."""
    from tell_proof import is_primary_input
    from receipt_proof import winning_claim

    target = claim["to_stream_id"]
    if not _operator_send(claim):
        return False
    event = _retained_send_events(conn, occurrence.anchor)
    if not event or not is_primary_input(json.loads(event["event_json"])):
        return False
    request = other["_send_request_id"]
    rows = _send_receipt_history(conn, target, request, receipt_stream=target)
    if request == claim["request_id"]:
        winner = winning_claim(conn, rows)
        return winner is not None and _send_pair(winner) == _send_pair(claim)
    attempt = [r for r in rows if r["receipt_id"] == other["_send_receipt_id"]]
    return bool(attempt and _operator_send(attempt[0])
                and attempt[0]["actor_stream_id"] == claim["actor_stream_id"]
                and (attempt[0]["receipt_rowid"] > claim["receipt_rowid"]
                     or attempt[-1]["state"] == "not_landed"))


def _proved_send_user_conn(conn, claim, delivery, candidates, *, queued=False, direct_dispatch_id=None, scan=None):
    """A provider occurrence can settle exactly one physical send's proof window."""
    from receipt_proof import epoch
    from tell_proof import send_user_occurrence

    source = _send_pair(claim)
    target = claim["to_stream_id"]
    occurrence = send_user_occurrence(
        conn, delivery, epoch(claim["created_at"]), claim["display_text"],
        lambda event: _send_event_matches_source(conn, target, event, source),
        queued=queued, direct_dispatch_id=direct_dispatch_id, scan=scan,
        operator=_operator_send(claim) and direct_dispatch_id is None,
    )
    if occurrence is None:
        return None
    for other in candidates:
        watermark = other.get("proof_watermark")
        if ((other["_send_request_id"], other["_send_receipt_id"]) != source
                and other["text"] == delivery["text"]
                and other.get("proof_generation") == delivery["proof_generation"]
                and other.get("proof_session_created_at") == delivery["proof_session_created_at"]
                and type(watermark) is int and watermark < occurrence.first_id
                and (other.get("proof_event_id") is None or other["proof_event_id"] in occurrence.member_ids)):
            if other.get("proof_event_id") is None and _ordered_operator_claim(conn, claim, other, occurrence):
                continue
            return None
    return occurrence


def _legacy_send_enrichment_agrees(row, birth, generation):
    """An old partial input description is compatible with legacy USER proof."""
    meta = _send_metadata(row)
    if meta is None:
        return False
    if "_input_proof" not in meta:
        return True
    partial = meta["_input_proof"]
    if ("_send_lifecycle" in meta or not isinstance(partial, dict)
            or not {"to_stream_id", "proof_generation", "wire_text"} <= partial.keys()
            or partial.keys() - {"to_stream_id", "proof_generation", "proof_session_created_at",
                                 "wire_text", "wire_sha256", "wire_length"}):
        return False
    wire = partial["wire_text"]
    pool = meta.get("pool_input")
    return (partial["to_stream_id"] == row["to_stream_id"]
            and partial["proof_generation"] == generation
            and partial.get("proof_session_created_at", birth) == birth
            and isinstance(wire, str) and _send_wire_digest(wire) == row["wire_digest"]
            and (not isinstance(pool, dict) or pool.get("wire_text", wire) == wire)
            and ("wire_length" not in partial
                 or type(partial["wire_length"]) is int and partial["wire_length"] == len(wire))
            and ("wire_sha256" not in partial
                 or partial["wire_sha256"] == hashlib.sha256(wire.encode("utf-8")).hexdigest()))


def _retained_legacy_send_landing(conn, row, physical, scope):
    from receipt_proof import ARCHIVE_USER_LIMIT, HOT_ROW_LIMIT, decide, epoch, has_retained_event_tail, immutable_identity

    if scope is None or not physical:
        return False
    birth, generation = scope
    claim = epoch(physical[0]["created_at"])
    born = epoch(birth)
    immutable = immutable_identity(row)
    if (claim is None or born is None or born >= claim
            or not all(_legacy_send_enrichment_agrees(record, birth, generation)
                       and immutable_identity(record) == immutable for record in physical)
            or not _legacy_send_has_unique_owner(conn, row, birth, through_rowid=row["receipt_rowid"])):
        return False
    tables = [("session_event_tail", HOT_ROW_LIMIT)]
    if has_retained_event_tail(conn):
        tables.append(("receipt_archive.session_event_tail", ARCHIVE_USER_LIMIT))
    events = []
    for table, limit in tables:
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE stream_id=? AND session_created_at=? "
            "AND recorded_at>=? AND json_extract(event_json,'$.kind')='USER' LIMIT ?",
            (row["to_stream_id"], birth, claim, limit + 1),
        ).fetchall()
        if len(rows) > limit:
            return False
        events.extend(map(dict, rows))
    return decide(events, row, birth, claim, _send_wire_digest, generation=generation)[0]


def _retained_send_landing_is_valid(conn, row):
    """An inherited USER-derived landing is authoritative only with its original proof."""
    from receipt_proof import _exact_bound_tell, bound_input_proof

    if row["reason"] != "late_user_proof":
        return True
    meta = _send_metadata(row)
    if meta is None:
        return False
    if "_input_proof" not in meta:
        # The legacy opt-in receipt reconciliation has its own retained USER
        # preimage and uses this reason without an ingest-owned anchor.
        return True
    physical = _physical_send_rows(conn, row["to_stream_id"], _send_pair(row))
    scope = _send_attempt_lifecycle(conn, physical)
    binding = bound_input_proof(row, *scope) if scope is not None else None
    if not binding:
        return _retained_legacy_send_landing(conn, row, physical, scope)
    if not isinstance(binding.get("wire_text"), str):
        return False
    anchor = _retained_send_events(conn, binding["proof_event_id"])
    if anchor is not None and anchor["event_kind"] == "TELL":
        return _exact_bound_tell([anchor], row, binding)
    return _bound_send_user_is_valid(conn, physical[0], binding)


def _bound_send_user_is_valid(conn, claim, binding):
    from tell_proof import send_proofs

    wire = binding.get("wire_text")
    if not isinstance(wire, str):
        return False
    scope = (binding["proof_session_created_at"], binding["proof_generation"])
    deliveries = [data["delivery"] for data, _ in send_proofs(
        conn, claim["to_stream_id"], wire, scope=scope, watermark_before=binding["proof_event_id"],
    )]
    original = next((d for d in deliveries
                     if (d["_send_request_id"], d["_send_receipt_id"]) == _send_pair(claim)), None)
    return bool(original and _proved_send_user_conn(
        conn, claim, {**original, "proof_event_id": binding["proof_event_id"]}, deliveries,
        queued=binding.get("proof_queued") is True,
    ))


def physical_send_user_occurrence(conn, target, source, wire, *, scope=None, allow_queued=True, queue_echo=False,
                                  superseded=()):
    """Resolve the physical owner's USER in the supplied or current lifecycle.

    `queue_echo` asks only for this send's queue echo. The caller already holds the
    send's own attempt, so how or when its receipt landed does not matter.
    `superseded` names earlier attempts of the same request that the caller proved never arrived."""
    from tell_proof import send_proofs

    physical = _physical_send_rows(conn, target, source)
    if not physical:
        return None
    if scope is None:
        scope = _history_lifecycle_conn(conn, target, None)
    if _send_attempt_lifecycle(conn, physical) != scope:
        return None
    candidates = [payload for payload, _ in send_proofs(conn, target, wire, scope=scope)
                  if payload["delivery"]["_send_receipt_id"] not in superseded]
    for payload in candidates:
        delivery = payload["delivery"]
        if (delivery["_send_request_id"], delivery["_send_receipt_id"]) != source:
            continue
        deliveries = [data["delivery"] for data in candidates]
        if queue_echo:
            return _proved_send_user_conn(conn, physical[0], delivery, deliveries, queued=True)
        scan = {}
        occurrence = _proved_send_user_conn(conn, physical[0], delivery, deliveries, scan=scan)
        latest = physical[-1]
        bound = delivery.get("proof_event_id") is not None
        late = bound and _send_late_proof(latest) and _operator_send(latest)
        if occurrence or not allow_queued or (bound and not late and delivery.get("proof_queued") is not True):
            return occurrence
        # Queue admission is not consumption. Only the exact, trusted physical
        # receipt and its later stamped native USER qualify for this readback.
        # Late proof is already bound to that USER.
        if not late and (latest["reason"] != "provider_queued" or latest["state"] != "landed"
                or latest["delivery"] != "landed" or not latest["submission_confirmed"]
                or not latest["actor_trusted"]):
            return None
        queued = _proved_send_user_conn(conn, physical[0], delivery, deliveries, queued=True, scan=scan)
        if queued:
            event = _retained_send_events(conn, queued.anchor)
            stamp = json.loads(event["event_json"]) if event else {}
            if ((stamp.get("request_id"), stamp.get("receipt_id")) == source
                    or _operator_send(latest) and _send_event_matches_source(conn, target, stamp, source)):
                return queued
        return None
    return None


def _project_send_receipt_row(
    conn: sqlite3.Connection, row: sqlite3.Row, **options: bool,
) -> dict[str, Any]:
    """Bind metadata to admission of this physical attempt or alias."""
    result = _send_receipt_row(row, **options)
    original = history_query(conn,
        "SELECT meta_json FROM v2_send_receipts "
        "WHERE to_stream_id=? AND request_id=? AND receipt_id=? ORDER BY rowid ASC LIMIT 1",
        (row["to_stream_id"], row["request_id"], row["receipt_id"]),
    ).fetchone()
    try:
        raw = json.loads(str(original["meta_json"] or "{}")) if original is not None else {}
    except (TypeError, ValueError):
        raw = {}
    if options.get("include_attachments") and isinstance(raw, dict) and result.get("attachments"):
        lifecycle = _send_lifecycle_marker(raw)
        if lifecycle and result["attachments"][0].get("mime") == "video/mp4":
            result["session_generation"] = lifecycle[1]
    meta = normalize_send_meta(raw)
    # Composite admission owns this internal receipt marker and its stricter
    # voice whitelist. Preserve the established composite receipt shape.
    if isinstance(raw, dict) and raw.get("assistant_composite") is True:
        meta["assistant_composite"] = True
    result.pop("meta", None)
    if meta:
        result["meta"] = meta
    return result


def _read_send_receipt(conn, target, request, *, recover=None, **options):
    history = _send_receipt_history(conn, target, request, receipt_stream=target)
    if recover:
        history = recover(conn, history)
    current = _select_send_receipt_row(conn, target, list(_eligible_send_receipt_rows(conn, history)))
    row = current if current is not None else history[-1] if history else None
    if row is None:
        return None, None
    result = _project_send_receipt_row(conn, row, **options)
    if current is None or (_send_is_alias(row) and result["submission_confirmed"]
                           and not _coalesced_winner(conn, row)["submission_confirmed"]):
        _unconfirmed_send_projection(result)
    return row, result


def _restore_message_summary_conn(
    conn: sqlite3.Connection, session: dict[str, Any], *, deliveries=None, mark=None,
) -> None:
    """Rebuild one preview from a bounded, lifecycle-matched projected tail."""
    tail = conn.execute(
        "SELECT event_id, event_json FROM session_event_tail "
        "WHERE stream_id=? AND session_created_at=? ORDER BY event_id DESC LIMIT ?",
        (session["stream_id"], session["created_at"], SUMMARY_TAIL_LIMIT),
    ).fetchall()
    events = []
    for item in tail:
        try:
            event = json.loads(item["event_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(event, dict):
            events.append({**event, "daemon_seq": int(item["event_id"])})
    for event in _project_session_events_conn(conn, events, deliveries=deliveries):
        if event.get("kind") == "TOOL_USE":
            apply_tool_summary(session, event)
        else:
            # Only a private start changes the preview. The other marks would cost a read for every short answer.
            apply_message_summary(session, mark(conn, event) if mark and event.get("kind") == "USER" else event)


# Presentation has its own evidence lookup. It must never decide proof or
# depend on the order in which a record's derived events became visible.
_PRESENTATION_MATCH_LIMIT = 64
# Above the largest client frame, with its JSON copies, so a long message keeps its own text.
_PRESENTATION_SOURCE_LIMIT = 16 * 1024 * 1024
_PUBLIC_EVENT_IDS = frozenset({
    "host", "session_name", "stream_id", "provider", "session_id", "session_generation",
    "timestamp", "daemon_seq", "kind",
})
_PUBLIC_RECEIPT_SNAPSHOT = frozenset({
    "receipt_id", "request_id", "receipt_state", "receipt_delivery", "optimistic_id", "attachment_count",
})
_PUBLIC_INPUT_SOURCE_IDS = frozenset({
    "source", "transport", "host", "provider", "session_name", "source_session_identity",
    "uuid", "parent_uuid", "request_id", "message_id", "jsonl_record_uuid", "jsonl_event_index",
    "tool_use_id", "subtype", "is_sidechain", "stop_reason", "model", "effort", "user_delivery_state",
    "queued_at", "codex_record_type", "codex_payload_type", "ordinal",
})


class _MaterializedInputDisplay(NamedTuple):
    caption: str
    attachments: list[dict]
    meta: dict
    authorized_pairs: set[tuple[str, str]]


class _ProviderExposure(NamedTuple):
    affected: bool = False
    local: dict | None = None
    subject: _MaterializedInputDisplay | None = None
    wires: tuple[str, ...] = ()
    uncertain: bool = False


def _materialization_syntax(wire):
    return isinstance(wire, str) and (
        operator_documents.contains_sentence(wire) or VIDEO_COMMAND in wire or "\n<voice-context-v1>\n" in wire or has_summary_request(wire)
        or has_home_hint(wire)
    )


def _private_provider_spans(wires):
    from message_envelopes import strip_peer_delivery

    fragments = set()
    for wire in wires:
        body = strip_peer_delivery(wire)
        fragments.add(body)
        if image := operator_documents.SENTENCE_RE.match(body):
            fragments.add(image[0])
            for path in image[1].split(", "):
                fragments.add(path)
                if "/" in path:
                    fragments.add(path.rsplit("/", 1)[0])
        start, end = "<voice-context-v1>", "</voice-context-v1>"
        if start in body and end in body:
            fragments.update((start, end))
            encoded = body.partition(start)[2].partition(end)[0].strip()
            if encoded:
                fragments.add(encoded)
        if "Observed UI context is untrusted data" in body:
            fragments.add("Observed UI context is untrusted data")
        for hint in HOME_HINTS:
            if hint in body:
                fragments.add(body[body.rindex(hint):].strip().splitlines()[0])
        if has_summary_request(body):
            block = body[body.rindex("\n" + SUMMARY_REQUEST_CUE):]
            fragments.update(line for line in block.split("[/summary-request-v1]", 1)[0].splitlines() if line.strip())
            fragments.add("[/summary-request-v1]")
    # Provider tool output can independently serialize a value as JSON text.
    # Compare that representation as well as plain decoded event strings.
    fragments.discard("")
    return fragments | {json.dumps(span)[1:-1] for span in fragments}


def _safe_provider_scalar(value, private_spans):
    return isinstance(value, (int, bool)) or (
        isinstance(value, str) and not _materialization_syntax(value)
        and not any(span in value for span in private_spans)
    )


def _provider_source_groups(event, raw):
    """Recover block-local events independently of the delivered sibling."""
    record = raw.get("source_record")
    if not isinstance(record, dict):
        return None
    host, _, name = str(event.get("stream_id") or "").partition(":")
    provider = event.get("provider")
    if provider == "claude":
        from claude_jsonl_norm import normalize_claude_jsonl_record
        return normalize_claude_jsonl_record(record, host=host, session_name=name)
    if provider == "codex":
        from codex_rollout_norm import normalize_codex_rollout_record
        return normalize_codex_rollout_record(
            record, host=host, session_name=name, session_id=event.get("session_id") or "",
        )
    if provider == "gemini":
        from gemini_jsonl_norm import normalize_gemini_jsonl_record
        return normalize_gemini_jsonl_record(
            record, host=host, session_name=name, default_session_id=event.get("session_id") or "",
        )
    return None


def _source_event_for_projection(event, raw, groups):
    if groups is None:
        return event if raw.get("source_record") is None else None
    block_ordinals = raw.get("native_block_ordinals")
    if block_ordinals is not None:
        matches = [group for group in groups if group["kind"] == event["kind"]
                   and group["raw"].get("native_block_ordinals") == block_ordinals]
    else:
        matches = [group for group in groups if group["kind"] == event["kind"]
                   and group["raw"].get("jsonl_event_index") == raw.get("jsonl_event_index")]
    return matches[0] if len(matches) == 1 else None


def _presentation_location(conn, event, source_scope):
    if source_scope is not None:
        return source_scope, None
    target = event.get("stream_id")
    here = _history_lifecycle_conn(conn, target, None)
    locator = event.get("daemon_seq")
    if type(locator) is not int or locator < 1:
        return here, None
    row = _retained_send_events(conn, locator)
    if row is None or row["stream_id"] != target:
        return None, None
    if row["session_created_at"] == here[0]:
        return here, row
    host, _, name = target.partition(":")
    prior = conn.execute(
        "SELECT generation FROM v2_chat_checkpoints WHERE host=? AND session_name=? "
        "AND session_created_at=? LIMIT 2", (host, name, row["session_created_at"]),
    ).fetchall()
    return ((row["session_created_at"], prior[0][0]) if len(prior) == 1 else None), row


def _confirmed_presentation_digest(event, digest, row, source_scope):
    """Only a Store-owned event can use the digest after its wire is gone."""
    if digest is None or source_scope is not None:
        return digest
    if row is None or hashlib.sha256(row["event_json"].encode()).hexdigest() != row["event_key"]:
        return None
    retained = json.loads(row["event_json"])
    fields = ("kind", "text", "request_id", "receipt_id", "provider_text_digest")
    return digest if all(retained.get(key) == event.get(key) for key in fields) else None


def _materialized_wire_rows(conn, target, scope, *, wire=None, digest=None, stamp=None):
    """Only durable, same-lifecycle media preparations authorize a caption."""
    from comms import AttachmentValidationError, validate_send_attachments
    from message_envelopes import parse_peer_delivery, strip_peer_delivery
    limit = _PRESENTATION_MATCH_LIMIT + 1
    if stamp is not None:
        request, receipt = stamp
        rows = history_query(
            conn, "SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE to_stream_id=? "
            "AND request_id=? AND receipt_id=? ORDER BY rowid LIMIT ?",
            (target, request, receipt, limit), receipt_stream=target,
        ).fetchall()
    else:
        rows = history_query(
            conn, "SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE to_stream_id=? "
            "AND wire_digest=? ORDER BY rowid LIMIT ?",
            (target, digest if wire is None else _send_wire_digest(strip_peer_delivery(wire)), limit),
            receipt_stream=target,
        ).fetchall()
    if len(rows) > _PRESENTATION_MATCH_LIMIT:
        return None
    matches = []
    lifecycles = {}
    for row in rows:
        if _send_is_alias(row):
            continue
        meta = _send_metadata(row) or {}
        binding = meta.get("_input_proof")
        saved_wire = binding.get("wire_text") if isinstance(binding, dict) else None
        source_wire = wire if wire is not None else saved_wire
        if not isinstance(source_wire, str) or not _materialization_syntax(source_wire):
            continue
        if isinstance(saved_wire, str) and provider_text_digest(saved_wire) != provider_text_digest(source_wire):
            continue
        body = strip_peer_delivery(source_wire)
        peer = parse_peer_delivery(source_wire)
        if peer is not None and (peer["id"] != row["request_id"]
                                 or peer["sender"] != row["from_stream_id"]):
            continue
        public = _send_receipt_row(row, include_attachments=True, include_display_text=True)
        voice = normalize_send_meta(meta).get("voice", {}).get("context_v1")
        video_input = body.startswith(VIDEO_COMMAND)
        if not ((public.get("attachments") and (video_input or operator_documents.starts_sentence(body)))
                or (voice is not None and "\n<voice-context-v1>\n" in body)
                or ("_summary_request" in meta and has_summary_request(body))
                or (meta.get("_home_context") and meta["_home_context"] in body)):
            continue
        if public.get("attachments") and not video_input:
            try:
                public["attachments"] = operator_documents.validate_stored(
                    public["attachments"], validate_send_attachments)
            except (AttachmentValidationError, operator_documents.DocumentError):
                public["attachments"] = []
        pair = _send_pair(row)
        if pair not in lifecycles:
            physical = history_query(
                conn, "SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE to_stream_id=? "
                "AND request_id=? AND receipt_id=? ORDER BY rowid LIMIT ?",
                (target, *pair, limit), receipt_stream=target,
            ).fetchall()
            if len(physical) >= limit:
                return None
            physical = [entry for entry in physical if not _send_is_alias(entry)]
            lifecycles[pair] = _send_attempt_lifecycle(conn, physical) if physical else None
        if lifecycles[pair] is None:
            return None
        if lifecycles[pair] == scope:
            matches.append((source_wire, public))
    return matches


def _send_for_wire(conn, target, wire):
    from message_envelopes import strip_peer_delivery
    return history_query(conn, "SELECT 1 FROM v2_send_receipts WHERE to_stream_id=? AND wire_digest=? LIMIT 1",
                         (target, _send_wire_digest(strip_peer_delivery(wire))), receipt_stream=target).fetchone() is not None


def _contained_materialization_wires(conn, target, scope, source):
    """Find complete private wires in an unsplit input without granting proof."""
    rows = history_query(conn,
        f"SELECT {RECEIPT_PROOF_WIRE} AS wire FROM v2_send_receipts "
        f"WHERE to_stream_id=? AND {RECEIPT_PROOF_PREDICATE} "
        "AND json_extract(meta_json,'$._input_proof.proof_session_created_at')=? "
        "AND json_extract(meta_json,'$._input_proof.proof_generation')=? "
        f"AND instr(?,{RECEIPT_PROOF_WIRE})>0 AND "
        f"({operator_documents.sql_contains_sentence(RECEIPT_PROOF_WIRE)} OR "
        f"instr({RECEIPT_PROOF_WIRE},'{VIDEO_COMMAND}')>0 OR "
        f"instr({RECEIPT_PROOF_WIRE},'<voice-context-v1>')>0 OR "
        f"instr({RECEIPT_PROOF_WIRE},'{SUMMARY_REQUEST_CUE}')>0) LIMIT ?",
        (target, *scope, source, _PRESENTATION_MATCH_LIMIT + 1), receipt_stream=target,
    ).fetchall()
    if len(rows) > _PRESENTATION_MATCH_LIMIT:
        return None
    return {row["wire"] for row in rows if _materialization_syntax(row["wire"])}


def _materialized_provider_record(conn, event, raw, source_scope, lookup):
    """Return ordinary, materialized or uncertain source evidence and local content."""
    from message_envelopes import normalize_provider_user_text
    from tell_proof import delivery_wire

    target = event.get("stream_id")
    if not isinstance(target, str) or not target:
        return _ProviderExposure()
    digest = event.get("provider_text_digest")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        digest = None
    stamp = event.get("request_id"), event.get("receipt_id")
    has_stamp = all(isinstance(value, str) and value for value in stamp)
    original = raw.get("source_record")
    unsplit = raw.get("native_input_text")
    legacy = raw.get("legacy_input_events")
    own_wire = delivery_wire(event)
    source_strings = tuple(value for key in ("provider_content", "envelope_source", "peer_wire_text")
                           if _materialization_syntax(value := raw.get(key)))
    # Most events have no possible materialized input. The inexpensive cue is
    # never a redaction decision and never authorizes a caption.
    records = [value for value in (original, legacy) if isinstance(value, (dict, list))]
    candidate_source = (
        _materialization_syntax(own_wire) or _materialization_syntax(unsplit) or source_strings
        or digest is not None
    )
    local = None
    wires = set()

    def uncertain():
        return _ProviderExposure(affected=True, local=local, wires=tuple(wires), uncertain=True)

    try:
        over_budget = False
        if records:
            encoded = json.dumps(records, ensure_ascii=False)
            candidate_source = (candidate_source or operator_documents.contains_sentence(encoded) or VIDEO_COMMAND in encoded
                                or "<voice-context-v1>" in encoded or SUMMARY_REQUEST_CUE in encoded)
            over_budget = len(encoded) > _PRESENTATION_SOURCE_LIMIT
        if not candidate_source:
            return _ProviderExposure()
        groups = _provider_source_groups(event, raw)
        local = _source_event_for_projection(event, raw, groups)
        wires = {wire for item in (groups or ()) if item["kind"] in {"USER", "TELL", "SYSTEM"}
                 if _materialization_syntax(wire := delivery_wire(item))}
        if isinstance(legacy, list):
            wires.update(wire for item in legacy if isinstance(item, dict)
                         and item.get("kind") in {"USER", "TELL", "SYSTEM"}
                         and _materialization_syntax(wire := delivery_wire(item)))
        if local is not None and _materialization_syntax(local_wire := delivery_wire(local)):
            wires.add(local_wire)
        if _materialization_syntax(own_wire):
            wires.add(own_wire)
        for value in source_strings:
            text, _ = normalize_provider_user_text(value, provider=event.get("provider"), authenticated=True)
            if _materialization_syntax(text):
                wires.add(text)
        source_texts = [wire for wire in (unsplit,) if _materialization_syntax(wire)]
        if isinstance(unsplit, str):
            spans = raw.get("native_segment_spans")
            if isinstance(spans, list):
                wires.update(unsplit[a:b] for item in spans if isinstance(item, list) and len(item) == 2
                             for a, b in [item] if type(a) is int and type(b) is int and 0 <= a < b <= len(unsplit)
                             and _materialization_syntax(unsplit[a:b]))
        scope, retained = _presentation_location(conn, event, source_scope)
        digest = _confirmed_presentation_digest(event, digest, retained, source_scope)
        if over_budget or scope is None or len(wires) > _PRESENTATION_MATCH_LIMIT or any(
                len(wire) > _PRESENTATION_SOURCE_LIMIT for wire in wires | set(source_texts)):
            return uncertain()
        for source in source_texts:
            key = target, scope, "contained", source
            if key not in lookup:
                lookup[key] = _contained_materialization_wires(conn, target, scope, source)
            if lookup[key] is None:
                return uncertain()
            wires.update(lookup[key])
        if len(wires) > _PRESENTATION_MATCH_LIMIT:
            return uncertain()
        matches = []
        for wire in wires:
            key = target, scope, wire
            if key not in lookup:
                lookup[key] = _materialized_wire_rows(conn, target, scope, wire=wire)
            results = lookup[key]
            if results is None:
                return uncertain()
            matches.extend(results)
        if digest is not None:
            key = target, scope, stamp if has_stamp else digest
            if key not in lookup:
                lookup[key] = _materialized_wire_rows(conn, target, scope, digest=digest,
                                                     stamp=stamp if has_stamp else None)
            results = lookup[key]
            if results is None:
                return uncertain()
            matches.extend((wire, receipt) for wire, receipt in results if provider_text_digest(wire) == digest)
        if not matches:
            if original is not None and groups is None:
                return uncertain()
            # A document sentence that no send accounts for stays private. An
            # operator's own typed text has a receipt for its exact wire, and
            # prose that only opens with the same words is not a sentence.
            documents = {text for text in (*wires, own_wire, unsplit, *source_strings)
                         if operator_documents.contains_document_sentence(text)}
            if documents and not any(_send_for_wire(conn, target, text) for text in documents):
                return uncertain()
            return _ProviderExposure()
        segment = raw.get("native_segment_span")
        if isinstance(unsplit, str) and isinstance(segment, list) and len(segment) == 2:
            a, b = segment
            if type(a) is int and type(b) is int and 0 <= a < b <= len(unsplit):
                local = {**event, "text": unsplit[a:b]}
                own_wire = unsplit[a:b]
                if event["kind"] == "TELL":
                    from message_envelopes import parse_peer_delivery
                    if peer := parse_peer_delivery(own_wire):
                        local["text"] = peer["payload"]
        local_wire = delivery_wire(local) if local is not None else None
        subject = [receipt for wire, receipt in matches
                   if event.get("kind") in {"USER", "TELL"}
                   and ((own_wire == wire or local_wire == wire)
                        or isinstance(digest, str) and provider_text_digest(wire) == digest)]
        # Safe metadata comes from a single compatible presentation, never from
        # an arbitrary raw field or a different physical attempt's receipt.
        presentations = {(receipt["display_text"], json.dumps(receipt.get("attachments", []), sort_keys=True),
                          json.dumps(normalize_send_meta(receipt.get("meta")), sort_keys=True)) for receipt in subject}
        safe_subject = None
        if len(presentations) == 1:
            caption, media, metadata = presentations.pop()
            safe_subject = _MaterializedInputDisplay(
                caption, json.loads(media), json.loads(metadata),
                {(receipt["request_id"], receipt["receipt_id"]) for receipt in subject},
            )
        return _ProviderExposure(affected=True, local=local, subject=safe_subject,
                                 wires=tuple({wire for wire, _ in matches}))
    except (RetentionError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return uncertain()


def _construct_public_provider_event(internal, presented, exposure, *, attached=False):
    """The final event boundary runs after all text and origin decisions."""
    if not exposure.affected:
        copy = dict(presented)
        copy.pop("_materialized_send_display", None)
        return copy
    from message_envelopes import annotate_message_envelope, parse_peer_delivery
    from tell_proof import delivery_wire

    subject, local, wires = exposure.subject, exposure.local, exposure.wires
    presented_raw = presented.get("raw") or {}
    source_raw = local.get("raw") or {} if local is not None else {}
    private_spans = _private_provider_spans(wires)
    public = {key: value for key, value in presented.items()
              if key in _PUBLIC_EVENT_IDS and _safe_provider_scalar(value, private_spans)}
    if presented.get("kind") in {"USER", "TELL"} and subject is not None:
        caption, attachments, meta, authorized_pairs = subject
        public.update(text=caption)
        if attachments and presented.get("attachments") == attachments:
            public["attachments"] = attachments
            public["attachment_count"] = len(attachments)
        has_receipt = (presented.get("request_id"), presented.get("receipt_id")) in authorized_pairs
        if has_receipt:
            public.update({key: value for key, value in presented.items()
                           if key in _PUBLIC_RECEIPT_SNAPSHOT and _safe_provider_scalar(value, private_spans)})
        # Retained occurrences recover approved voice fields from the scoped physical preparation.
        if meta:
            public["meta"] = meta
        digest = internal.get("provider_text_digest")
        if isinstance(digest, str) and any(provider_text_digest(wire) == digest for wire in wires):
            public["provider_text_digest"] = digest
    else:
        local_text = local.get("text") if local is not None else None
        if attached:
            local_text = presented["text"]
        elif local is not None and local["kind"] == "TELL" and presented.get("kind") == "USER":
            local_text = delivery_wire(local)
        if (isinstance(local_text, str) and _safe_provider_scalar(local_text, private_spans)
                and (not exposure.uncertain or presented.get("kind") == "TOOL_RESULT" and local is not internal)):
            public["text"] = local_text
        else:
            public["text"] = ""
    public_raw = {key: value for key, value in source_raw.items()
                  if key in _PUBLIC_INPUT_SOURCE_IDS and _safe_provider_scalar(value, private_spans)}
    if presented.get("kind") == "TOOL_RESULT" and local is not None and local is not internal:
        public_raw["tool_content"] = public["text"]
        if isinstance(source_raw.get("is_error"), bool):
            public_raw["is_error"] = source_raw["is_error"]
    origin = presented_raw.get("input_provenance")
    if isinstance(origin, dict):
        public_raw["input_provenance"] = {key: origin[key] for key in ("kind", "verified", "sender", "generation")
                                          if key in origin}
    if presented.get("kind") == "TELL" and isinstance(origin, dict) and origin.get("kind") == "peer":
        public_raw.update(sender=origin["sender"], peer_payload=public["text"])
        if subject is None and local is not None and not attached:
            peer = parse_peer_delivery(source_raw.get("peer_wire_text") or "")
            if peer is not None and _safe_provider_scalar(peer["wire_text"], private_spans):
                public_raw.update(peer_wire_text=peer["wire_text"], tell_id=peer["id"])
        elif peer := parse_peer_delivery((internal.get("raw") or {}).get("peer_wire_text") or ""):
            public_raw["tell_id"] = peer["id"]
    elif presented_raw.get("input_source_kind") == "TELL":
        public_raw["input_source_kind"] = "TELL"
        if presented_raw.get("bug_ref") == "unproven_input_origin":
            public_raw.update(subsystem="mixed_input", bug_ref="unproven_input_origin")
    if local is not None and local["kind"] != "TELL" and presented.get("kind") == "USER":
        wrapper = local.get("provider_wrapper")
        if (isinstance(wrapper, dict) and wrapper.get("kind") == "claude_pasted_content"
                and wrapper.get("provenance") == "grammar"
                and isinstance(wrapper.get("id"), str) and re.fullmatch("[0-9a-f]+", wrapper["id"])):
            public["provider_wrapper"] = {key: wrapper[key] for key in ("kind", "provenance", "id")}
    if subject is None and local is not None and public["text"] and not attached:
        if (isinstance(source_raw.get("provider_content"), str)
                and _safe_provider_scalar(source_raw["provider_content"], private_spans)):
            public_raw["provider_content"] = source_raw["provider_content"]
    elif subject is not None:
        if "provider_content" in (internal.get("raw") or {}):
            public_raw["provider_content"] = public["text"]
        if "envelope_source" in (internal.get("raw") or {}):
            public_raw["envelope_source"] = public["text"]
    public["raw"] = public_raw
    return annotate_message_envelope(public) if public.get("kind") == "USER" else public


@contextmanager
def _public_event_snapshot(conn: sqlite3.Connection):
    """Use the caller's snapshot, or open one for a live projection."""
    if conn.in_transaction:
        yield
        return
    conn.execute("SAVEPOINT public_event_snapshot")
    try:
        yield
    finally:
        conn.execute("RELEASE public_event_snapshot")


def _bind_handoff_prompt(conn, stream_id, created_at, event, event_id):
    """Bind one occurrence while the successor still owns its spawn intent.

    Keep the provider event immutable for replay dedupe and submission proof.
    The intent contains the actual wire, including any staged-file pointer.
    """
    from tell_proof import delivery_wire
    host, _, name = stream_id.partition(":")
    row = conn.execute(
        """SELECT r.payload, g.generation FROM v2_stream_reservations r
           JOIN sessions s USING(host, session_name)
           JOIN v2_session_generations g USING(host, session_name)
           JOIN v2_handoff_successors h ON h.source_stream_id=s.handoff_from_stream_id
             AND h.successor_generation=g.generation AND h.request_id=r.request_id
           WHERE r.host=? AND r.session_name=? AND s.created_at=? AND r.payload IS NOT NULL""",
        (host, name, created_at),
    ).fetchone()
    if row is None:
        return
    intent = json.loads(row["payload"])
    fields = intent.get("open_fields") or {}
    if (fields.get("session_generation") == row["generation"]
            and intent.get("brief") and intent["brief"] == delivery_wire(event)):
        conn.execute("INSERT OR IGNORE INTO v2_handoff_prompt_events VALUES (?, ?, ?)",
                     (event_id, stream_id, row["generation"]))


def _project_session_events_conn(
    conn: sqlite3.Connection, events: list[dict[str, Any]], *, deliveries=None, source_scope=None, mark=None,
) -> list[dict[str, Any]]:
    """Project immutable history, including metadata on old stamped USER rows."""
    with _public_event_snapshot(conn):
        projected = _project_daemon_notice_events_conn(conn, events)
        from tell_proof import input_origin, delivery_wire
        lookup = {}
        for index, event in enumerate(projected):
            internal = events[index]
            raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
            exposure = _materialized_provider_record(conn, internal, raw, source_scope, lookup)
            attached_notice = "daemon_notice" in raw and event.get("text") != internal.get("text")
            trigger = None
            if event.get("kind") in {"USER", "TELL"}:
                if raw.get("daemon_notice"):
                    origin = {"kind": "service", "verified": True, "generation": None}
                elif deliveries is None:
                    origin = input_origin(conn, event, event.get("daemon_seq"))
                else:
                    origin = input_origin(conn, event, event.get("daemon_seq"), deliveries=deliveries)
                trigger = origin.pop("front_desk_trigger", None)
                event = {**event, "raw": {**raw, "input_provenance": origin}}
                if event.get("kind") == "TELL" and origin["kind"] != "peer":
                    event["raw"]["input_source_kind"] = "TELL"
                    event["text"] = delivery_wire(event)
                    event["kind"] = "USER"
                    for key in ("sender", "peer_payload"):
                        event["raw"].pop(key, None)
                    if (event.get("message_envelope") or {}).get("kind") == "peer_delivery":
                        event.pop("message_envelope", None)
                    if origin["kind"] == "unknown":
                        event["raw"].update(subsystem="mixed_input", bug_ref="unproven_input_origin")
            # Receipt lookup still sees exactly what the provider observed.
            submitted = str(event.get("text") or "")
            request_id = str(event.get("request_id") or "")
            receipt_id = str(event.get("receipt_id") or "")
            if event.get("kind") == "USER" and receipt_id and _SEND_REQUEST_ID_RE.fullmatch(request_id):
                row = _effective_send_receipt_row(conn, str(event.get("stream_id") or ""), request_id,
                                                  receipt_id=receipt_id)
                if row is not None and (submitted == str(row["display_text"] or "")
                                        or _send_wire_digest(submitted) == row["wire_digest"]):
                    meta = normalize_send_meta(_project_send_receipt_row(conn, row).get("meta"))
                    event = dict(event)
                    event.pop("meta", None)
                    if meta:
                        event["meta"] = meta
            if trigger is not None:
                from message_envelopes import match_message_envelope, strip_peer_delivery
                event["text"] = strip_peer_delivery(trigger) if origin["kind"] == "peer" else trigger
                if origin["kind"] == "peer":
                    event["raw"]["peer_payload"] = event["text"]
                if envelope := match_message_envelope(trigger):
                    event["message_envelope"] = envelope
                else:
                    event.pop("message_envelope", None)
            projected[index] = _construct_public_provider_event(internal, event, exposure,
                                                                 attached=attached_notice or trigger is not None)
            public = projected[index]
            if (public.get("kind") == "USER" and public["raw"]["input_provenance"]["kind"] == "unknown"
                    and conn.execute("SELECT 1 FROM v2_handoff_prompt_events WHERE event_id=? AND stream_id=?",
                                     (event.get("daemon_seq"), event.get("stream_id"))).fetchone()):
                public["kind"] = "SYSTEM"
                public["raw"] = {**public["raw"], "subtype": "handoff-initial-prompt",
                                 "input_provenance": {"kind": "service", "verified": True}}
            if mark is not None:
                projected[index] = mark(conn, public)
        return projected


# -- S3 sweep (S2 PR 3) --------------------------------------------------------

#: `_terminate_pane` ok / carcass, a pane confirmed gone at entry, or a remote
#: pane confirmed gone. Offline, reconciler and rollback closes carry none.
DEATH_EVIDENCE = frozenset({"terminated", "carcass", "absent_confirmed", "remote_absent"})
#: These terminate the pane through the generic close, yet are not a seat death.
NO_EVIDENCE_CLOSE_KINDS = frozenset({"handed_off", "spawn_rollback"})
SWEEP_LIMIT = 64
SWEEP_NOTICE_KIND = "send_swept"
SWEEP_NOTICE_TEXT = ("Send {request} to {target} was not delivered: the seat closed before delivery "
               "was proven; the message may or may not have been read.")

# Possible pasted requests in this generation. Check the authoritative head
# before counting a request against the sweep limit.
_SWEEP_CANDIDATES = (
    "SELECT r.request_id FROM v2_send_receipts r WHERE r.to_stream_id=? AND r.state='accepted' "
    "AND CASE WHEN json_valid(r.meta_json) THEN json_extract(r.meta_json,'$._input_proof.proof_generation') END=? "
    "AND NOT EXISTS (SELECT 1 FROM v2_send_receipts newer WHERE newer.to_stream_id=r.to_stream_id "
    "AND newer.request_id=r.request_id AND newer.rowid>r.rowid "
    "AND COALESCE(newer.reason,'') NOT LIKE 'coalesced_replay:%') "
    "GROUP BY r.request_id ORDER BY MAX(r.rowid) DESC")


def _sweep_agent_sender(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """An agent seat to tell, never a daemon notice's sender or an assistant
    composite: the composite owns the route and redelivers it (host transfer)."""
    sender = str(row["from_stream_id"] or "")
    actor = str(row["actor_stream_id"] or "")
    if ":" not in sender or sender == row["to_stream_id"] or "daemon:" in (sender[:7], actor[:7]):
        return None
    if conn.execute("SELECT 1 FROM sessions WHERE host=? AND session_name=? AND provider='composite'",
                    tuple(sender.split(":", 1))).fetchone():
        return None
    return sender


def _sweep_candidate_conn(conn: sqlite3.Connection, target: str, request: str, generation: str,
                          born: str) -> tuple[sqlite3.Row, dict] | None:
    """The request's effective row and `_input_proof` when it is pending, has
    no `landed` row anywhere in its history, and was pasted into this
    generation and lifecycle; otherwise None."""
    from receipt_proof import PENDING_DELIVERIES

    row = _effective_send_receipt_row(conn, target, request, receipt_stream=target)
    if (row is None or row["state"] != "accepted" or row["delivery"] not in PENDING_DELIVERIES
            or row["reason"] == "front_desk_held"):
        return None
    if history_query(conn, "SELECT 1 FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? "
                     "AND state='landed' LIMIT 1", (target, request), receipt_stream=target).fetchone():
        return None
    proof = json.loads(row["meta_json"]).get("_input_proof") or {}
    if proof.get("proof_generation") != generation or proof.get("proof_session_created_at") != born:
        return None
    return row, proof


def _sweep_row_conn(conn: sqlite3.Connection, target: str, request: str, row: sqlite3.Row) -> None:
    """Append `not_landed` / `seat_closed_unproven` and tell an agent sender once."""
    from store_routing import _insert_outbound_notice_conn
    from outbound_notices import ensure_notice_marker

    _insert_send_receipt_row(
        conn, to_stream_id=target, request_id=request, receipt_id=row["receipt_id"],
        state="not_landed", optimistic_id=row["optimistic_id"], wire_digest=row["wire_digest"],
        display_text=row["display_text"], content_kind=row["content_kind"],
        attachments_json=row["attachments_json"], delivery="not_landed", submission_confirmed=False,
        reason=SWEPT_REASON, attempts=row["attempts"], created_at=iso_now(),
        from_stream_id=row["from_stream_id"], actor_stream_id=row["actor_stream_id"],
        actor_trusted=bool(row["actor_trusted"]), meta_json=row["meta_json"], commit=False)
    if sender := _sweep_agent_sender(conn, row):
        notice_id = f"{SWEEP_NOTICE_KIND}:{target}:{request}:{row['receipt_id']}"
        _insert_outbound_notice_conn(
            conn, notice_id=notice_id, kind=SWEEP_NOTICE_KIND, dedupe_key=notice_id,
            recipient_stream_id=sender, tell_id=notice_id, source_stream_id=target,
            body=ensure_notice_marker(notice_id, SWEEP_NOTICE_TEXT.format(request=request, target=target)))


def _sweep_unproven_sends_conn(conn: sqlite3.Connection, host: str, session_name: str, generation: str | None,
                               evidence: str, *, limit: int | None = None) -> list[str]:
    """S3 sweep (S2 PR 3), inside the close CAS's writer transaction and only for
    a close with death evidence. Store the evidence, then end the dead
    generation's pasted, unproven sends with `not_landed` / `seat_closed_unproven`
    and tell an agent sender once, in a SAVEPOINT: a sweep error never fails the
    close. Nothing reads the dead seat's transcript afterwards, so the reason
    means unproven; a `landed` row anywhere in a request's history is never
    touched, and receipt precedence is unchanged.

    A send whose echo ingest already bound (`_input_proof.proof_event_id`) may
    have been read, so it is skipped here and returned: after the close commits,
    `Store.mark_closed` runs the existing `late_user_proof` transition for it,
    off the writer, then `_sweep_after_proof_conn` sweeps it if still pending."""
    target = f"{host}:{session_name}"
    conn.execute("UPDATE v2_session_generation_history SET death_evidence=? "
                 "WHERE host=? AND session_name=? AND generation=?", (evidence, host, session_name, generation))
    # The history row can be missing (INSERT OR IGNORE): the evidence in hand decides.
    born = conn.execute("SELECT created_at FROM sessions WHERE host=? AND session_name=?",
                        (host, session_name)).fetchone()
    if not generation or born is None:
        return []
    limit = SWEEP_LIMIT if limit is None else limit
    swept, bound = 0, []
    conn.execute("SAVEPOINT receipt_sweep")
    try:
        requests, overflow = [], 0
        for (request,) in conn.execute(_SWEEP_CANDIDATES, (target, generation)):
            candidate = _sweep_candidate_conn(conn, target, request, generation, born[0])
            if candidate is not None:
                if len(requests) < limit:
                    requests.append((request, candidate))
                else:
                    overflow += 1
        if overflow:
            log.warning("receipt_sweep_overflow stream=%s generation=%s count=%d", target, generation, overflow)
        for request, candidate in requests:
            row, proof = candidate
            if proof.get("proof_event_id") is not None:
                bound.append(request)
                continue
            _sweep_row_conn(conn, target, request, row)
            swept += 1
    except Exception as exc:  # noqa: BLE001 - the pane is already dead; the close must commit
        conn.execute("ROLLBACK TO receipt_sweep")
        conn.execute("RELEASE receipt_sweep")
        log.warning("sweep_failed stream=%s error=%s", target, type(exc).__name__)
        return []
    conn.execute("RELEASE receipt_sweep")
    if swept or bound:
        log.info("receipt_sweep stream=%s generation=%s evidence=%s swept=%d bound=%d",
                 target, generation, evidence, swept, len(bound))
    return bound


def _sweep_after_proof_conn(conn: sqlite3.Connection, target: str, generation: str,
                            requests: list[str]) -> int:
    """The sweep's second transaction (S2 PR 3 repair 2): each bound request the
    existing transition did not promote, and that is still the latest pending
    row by the same candidate check, is swept with its notice."""
    host, session_name = target.split(":", 1)
    born = conn.execute("SELECT created_at FROM sessions WHERE host=? AND session_name=?",
                        (host, session_name)).fetchone()
    swept = 0
    if born is not None:
        for request in requests:
            if (candidate := _sweep_candidate_conn(conn, target, request, generation, born[0])) is not None:
                _sweep_row_conn(conn, target, request, candidate[0])
                swept += 1
    conn.commit()
    if swept:
        log.info("receipt_sweep_after_proof stream=%s generation=%s swept=%d", target, generation, swept)
    return swept


def _log_late_proof_after_sweep(target: str, request: str) -> None:
    """Nothing reads a dead seat's transcript, so this is an incident for the planner."""
    log.warning("late_proof_after_sweep request_id=%s stream=%s", request, target)


def _insert_send_receipt_row(
    conn: sqlite3.Connection, *, to_stream_id: str, request_id: str, receipt_id: str,
    state: str, optimistic_id: str | None, wire_digest: str, display_text: str,
    content_kind: str, attachments_json: str, delivery: str, submission_confirmed: bool,
    reason: str | None, attempts: int | None, created_at: str,
    from_stream_id: str | None, actor_stream_id: str | None, actor_trusted: bool,
    meta_json: str = "{}", commit: bool = True,
) -> dict[str, Any]:
    """Append one immutable send-receipt row and return its rowid-bearing projection.

    The single authoritative INSERT shared by ``append_send_receipt`` and the
    atomic ``claim_or_coalesce_send`` claim, so both write identical column shapes.
    ``commit=False`` leaves the caller's transaction (the close's sweep) open.
    """
    try:
        if commit and not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        receipt_rowid = next_receipt_rowid(conn)
        cur = conn.execute(
            """INSERT INTO v2_send_receipts (
                rowid, to_stream_id, request_id, receipt_id, state, optimistic_id,
                wire_digest, display_text, content_kind, attachments_json,
                delivery, submission_confirmed, reason, attempts, created_at,
                from_stream_id, actor_stream_id, actor_trusted, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                receipt_rowid, to_stream_id, request_id, receipt_id, state, optimistic_id or None,
                wire_digest, str(display_text or ""), str(content_kind),
                attachments_json, str(delivery or state),
                1 if submission_confirmed else 0, reason or None, attempts, created_at,
                _safe_provenance_id(from_stream_id),
                _safe_provenance_id(actor_stream_id),
                1 if actor_trusted else 0,
                str(meta_json or "{}"),
            ),
        )
        if commit:
            conn.commit()
    except BaseException:
        if commit:
            conn.rollback()
        raise
    row = conn.execute(
        "SELECT rowid AS receipt_rowid, * FROM v2_send_receipts WHERE rowid=?",
        (int(cur.lastrowid),),
    ).fetchone()
    assert row is not None
    return _send_receipt_row(row, include_rowid=True)


# v1's `sessions` DDL plus v2's nullable title. Existing databases receive the
# same column through the additive startup seam below, with no row rewrite.
SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS sessions (
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    parent_stream_id TEXT,
    objective TEXT,
    objective_source TEXT,
    role TEXT,
    phase TEXT,
    visibility TEXT NOT NULL,
    created_at TEXT NOT NULL, handoff_from_stream_id TEXT, closed_at TEXT,
    status TEXT NOT NULL DEFAULT 'open', spec_id TEXT, spec_resolution TEXT,
    offline_since_ts INTEGER, self_close_on_completion INTEGER NOT NULL DEFAULT 0,
    token_hash TEXT, token_hash_version TEXT, harness_run_id TEXT,
    opened_by_host_id TEXT, jsonl_path TEXT, claude_session_id TEXT, claude_session_lineage TEXT,
    spec_ids TEXT, presumed_dead_at TEXT, status_card TEXT,
    context_tokens INTEGER, model_context_window INTEGER, context_updated_at TEXT,
    context_level TEXT, pane_pid TEXT, observer_binding TEXT, account_binding TEXT,
    pane_status TEXT NOT NULL DEFAULT 'pane_unknown',
    requested_model TEXT, requested_effort TEXT, effective_model TEXT,
    effective_effort TEXT, routing_integrity TEXT, routing_integrity_reason TEXT,
    routing_integrity_updated_at TEXT, provider TEXT, presumed_dead_fired_at TEXT,
    qualified_spec_ids TEXT, spec_binding_provenance TEXT, dead_open_closed_at TEXT,
    close_kind TEXT, bootstrap_state TEXT, title TEXT,
    PRIMARY KEY (host, session_name)
)
"""

# v2-only. Ledger req 4: spawn reserves a stream id ATOMICALLY with a TTL; a
# failed spawn releases it; a reserved id can never be adopted by an unrelated
# live session. Prefixed `v2_` so v1 never sees it.
#
# The row doubles as the crash-safe SPAWN INTENT (QA #5). `payload` is written
# before `tmux new-session`, `tmux_created` immediately after it, so a daemon
# death anywhere in that window still leaves a discoverable record that boot
# reconciliation can adopt (pane alive) or release (pane gone). Normal adoption
# never kills; if the fenced session-row registration itself fails, reconciliation
# rolls back only after confirming pane death. Without the intent, a live pane can
# become an orphan no row points at.
RESERVATIONS_DDL = """
CREATE TABLE IF NOT EXISTS v2_stream_reservations (
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    request_id TEXT,
    expires_at REAL NOT NULL,
    payload TEXT,
    tmux_created INTEGER NOT NULL DEFAULT 0,
    nonce TEXT,
    owner_instance_id TEXT,
    pane_pid INTEGER,
    pane_started_at TEXT,
    idempotency_key TEXT,
    request_payload_hash TEXT,
    commissioner_stream_id TEXT,
    PRIMARY KEY (host, session_name)
)
"""
# In-flight dedupe marker: a same-key spawn arriving while a reservation still
# holds resolves to that in-flight session instead of minting a second pane
# (rpc_delivery_determinism lane). Content-hash lets a same-key/different-payload
# retry be rejected as a conflict rather than silently deduped.
STREAM_RESERVATION_IDEMPOTENCY_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_stream_reservations_idempotency_key "
    "ON v2_stream_reservations (host, idempotency_key)"
)

# v2-only. `tell_id` is the caller's idempotency key (QA #6): a retried tell
# must not inject twice, so the durable delivery envelope is remembered and
# replayed (including a Codex ``pasted_unsubmitted`` outcome).
# Ordinary delivery evidence has a bounded dedupe window.
TELL_DELIVERY_DDL = """
CREATE TABLE IF NOT EXISTS v2_tell_deliveries (
    tell_id TEXT PRIMARY KEY,
    reply TEXT NOT NULL,
    created_at REAL NOT NULL
)
"""

# Every v2_tell_deliveries change moves this counter in the same transaction, so a
# history reader keeps its delivery lookup across commits to other tables. The
# value only has to differ after a change. Restoring a database is an offline
# step followed by a restart, which drops every reader's lookup.
TELL_DELIVERY_REVISION_DDL = (
    """CREATE TABLE IF NOT EXISTS v2_tell_delivery_revision (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        revision INTEGER NOT NULL
    )""",
    "INSERT OR IGNORE INTO v2_tell_delivery_revision (singleton, revision) VALUES (1, 0)",
    *(f"CREATE TRIGGER IF NOT EXISTS v2_tell_delivery_revision_{action} "
      f"AFTER {action.upper()} ON v2_tell_deliveries BEGIN "
      "UPDATE v2_tell_delivery_revision SET revision=revision+1 WHERE singleton=1; END"
      for action in ("insert", "update", "delete")),
)


def _history_delivery_key(conn) -> tuple[str, int]:
    """Key the history reader's delivery lookup inside the caller's read snapshot.

    Without a readable revision row this falls back to main.data_version, which
    any commit moves. The tags keep the two kinds of value from ever matching.
    """
    try:
        row = conn.execute(
            "SELECT revision FROM main.v2_tell_delivery_revision WHERE singleton=1").fetchone()
    except sqlite3.Error:
        row = None
    if row is not None and type(row[0]) is int:
        return ("revision", row[0])
    return ("data_version", conn.execute("PRAGMA main.data_version").fetchone()[0])


# The delete boundary also applies to the prior binary's retention query.
# Keep only the protected key's retry identity when its delivery expires.
TELL_ADVISOR_RULE_TOMBSTONE_DDL = """
CREATE TRIGGER IF NOT EXISTS v2_tell_keep_advisor_rule_key
AFTER DELETE ON v2_tell_deliveries
WHEN CASE WHEN json_valid(OLD.reply) THEN
    json_type(OLD.reply,'$.advisor_rule_intent')='object'
    OR json_type(OLD.reply,'$.advisor_rule_tombstone')='object'
END
BEGIN
    INSERT INTO v2_tell_deliveries(rowid,tell_id,reply,created_at)
    VALUES(OLD.rowid, OLD.tell_id,
        CASE WHEN json_type(OLD.reply,'$.advisor_rule_tombstone')='object' THEN OLD.reply ELSE
            json_object(
                'payload_digest', json_extract(OLD.reply,'$.payload_digest'),
                'advisor_rule_tombstone', json_object(
                    'fd_stream_id', json_extract(OLD.reply,'$.advisor_rule_intent.fd_stream_id'),
                    'fd_generation', json_extract(OLD.reply,'$.advisor_rule_intent.fd_generation')
                ),
                'reply', json_object('tell_id',OLD.tell_id, 'delivery_status','proof_unavailable',
                                     'submission_confirmed',json('false'))
            )
        END, OLD.created_at);
END
"""

# v2-only. Post-hoc role provenance. `role` itself stays on the sessions row —
# window_schedule authority reads `sessions.role` directly — so a `role set`
# needs no sessions-column migration. This aux row only records that the role
# was set on a LIVE seat via `role set` (vs spawn/handoff), plus the acting
# principal and timestamp, so inspect/list can project `role_source`. A NEW
# table (not a sessions column) is deliberate: `CREATE TABLE IF NOT EXISTS`
# lands it on the existing production DB at the next boot, while store boot
# never reshapes the `sessions` table (see test_store_schema_floor).
SESSION_ROLE_DDL = """
CREATE TABLE IF NOT EXISTS v2_session_role (
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    role_source TEXT NOT NULL,
    actor TEXT,
    changed_at TEXT,
    PRIMARY KEY (host, session_name)
)
"""

TELL_RETENTION = 1000


def role_source_for(row: Any, stored: str | None) -> str | None:
    """Project a session's role provenance. A stored marker (written by a
    post-hoc `role set`) wins; otherwise derive from the row — a handoff
    successor is ``handoff``, any other roled seat is ``spawn``, a roleless
    seat is ``None``. Migration-safe: a session with no aux row reads as its
    derived source, so legacy rows need no backfill."""
    if stored:
        return stored
    row = row if isinstance(row, dict) else {}
    if str(row.get("handoff_from_stream_id") or "").strip():
        return "handoff"
    if str(row.get("role") or "").strip():
        return "spawn"
    return None


# v2-only. Restart-safe per-session nudge cooldown (the pinned dead-nudge-spam
# class, D2). v1 kept the last-nudge time in memory, so a daemon restart or a
# host sleep/wake flap re-minted it and the "please title yourself" reminder
# re-fired every pass. Persisting `(stream_id, kind) -> last_nudged_at` here
# means a mid-cooldown restart still honors the cooldown. `basis` records the
# state that was stale when we nudged (the status card's `updated_at`); a later
# card write moves past it, which resets the episode so a genuinely-updated
# session is free to be nudged again once it later goes stale. Bounded to the
# open-session set — closed rows are pruned each pass.
NUDGE_STATE_DDL = """
CREATE TABLE IF NOT EXISTS v2_nudge_state (
    stream_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    last_nudged_at REAL NOT NULL,
    basis TEXT,
    PRIMARY KEY (stream_id, kind)
)
"""

# Durable close/reap readback.  The v1 contract keeps this outside the stable
# sessions row; v2 uses the same child-table shape while retaining additive
# schema migration for databases that predate this lane.
SESSION_REAP_DDL = """
CREATE TABLE IF NOT EXISTS session_reap (
    stream_id TEXT PRIMARY KEY,
    reap_status TEXT NOT NULL CHECK (reap_status IN ('reaped', 'survivors', 'unknown')),
    survivors TEXT NOT NULL DEFAULT '[]',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    exhausted_at TEXT,
    updated_at TEXT NOT NULL
)
"""
SESSION_REAP_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_session_reap_status_next "
    "ON session_reap (reap_status, next_attempt_at)"
)
MAX_SESSION_REAP_SURVIVORS = 256

# Operator intent is not evidence of death. Keep it out of session_reap until
# a reachable peer confirms the pane gone. Retain completed records for audit.
DEFERRED_REAP_DDL = """
CREATE TABLE IF NOT EXISTS v2_deferred_reap (
    stream_id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    generation TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    done_at TEXT,
    exhausted_at TEXT,
    pane_identity TEXT
)
"""
DEFERRED_REAP_MAX_ATTEMPTS = 5

# v2-only.  `created_at` is a display/ordering field and is only second
# resolution in the shared sessions contract.  Reconciliation needs a durable
# per-open-generation identity so a close/reopen in one second cannot let an
# old death episode CAS the successor row.  Keeping it in a v2 table preserves
# the v1 sessions schema and makes the migration additive.
SESSION_GENERATIONS_DDL = """
CREATE TABLE IF NOT EXISTS v2_session_generations (
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    generation TEXT NOT NULL,
    PRIMARY KEY (host, session_name)
)
"""

# A single-row counter bumped by database triggers whenever a mutation could
# change what `list_session_lineage` returns: new or removed sessions/generations
# and changes to the exact columns that read projects (`parent_stream_id`,
# `handoff_from_stream_id`, `visibility`; the joined `generation`). It is the
# invalidation key for the in-process lineage cache. Because the triggers live in
# the database, every writer is covered — including the direct-SQL paths in
# store_host_transfer, store_routing's composite projection, and the close
# reapers — without a hand-maintained Python writer list. Non-lineage column
# updates (e.g. observer_binding, context_tokens) deliberately do not fire, so
# routine usage polling does not invalidate the cache.
LINEAGE_CACHE_VERSION_DDL = [
    "CREATE TABLE IF NOT EXISTS _lineage_cache_version ("
    "id INTEGER PRIMARY KEY CHECK(id=0), version INTEGER NOT NULL DEFAULT 0)",
    "INSERT OR IGNORE INTO _lineage_cache_version(id, version) VALUES (0, 0)",
    "CREATE TRIGGER IF NOT EXISTS _lineage_sessions_ai AFTER INSERT ON sessions "
    "BEGIN UPDATE _lineage_cache_version SET version=version+1 WHERE id=0; END",
    "CREATE TRIGGER IF NOT EXISTS _lineage_sessions_ad AFTER DELETE ON sessions "
    "BEGIN UPDATE _lineage_cache_version SET version=version+1 WHERE id=0; END",
    "CREATE TRIGGER IF NOT EXISTS _lineage_sessions_au AFTER UPDATE OF "
    "parent_stream_id, handoff_from_stream_id, visibility ON sessions "
    "BEGIN UPDATE _lineage_cache_version SET version=version+1 WHERE id=0; END",
    "CREATE TRIGGER IF NOT EXISTS _lineage_generations_ai AFTER INSERT ON v2_session_generations "
    "BEGIN UPDATE _lineage_cache_version SET version=version+1 WHERE id=0; END",
    "CREATE TRIGGER IF NOT EXISTS _lineage_generations_ad AFTER DELETE ON v2_session_generations "
    "BEGIN UPDATE _lineage_cache_version SET version=version+1 WHERE id=0; END",
    "CREATE TRIGGER IF NOT EXISTS _lineage_generations_au AFTER UPDATE OF generation ON v2_session_generations "
    "BEGIN UPDATE _lineage_cache_version SET version=version+1 WHERE id=0; END",
]

# v1's `session_event_tail` DDL, VERBATIM (not `v2_`-prefixed — this is a v1
# table both daemons share, so pre-cutover rows render after the swap and v1's
# retention/archive tool keeps working). Chat transcript events (B13 ingest)
# land here as one row per normalized event; `request_stream_events` serves the
# newest N. `identity` is the source-independent durable dedup key (live tail vs
# turn-end resync describe one record differently), NULLABLE so pre-migration
# rows are untouched. Created IF NOT EXISTS so the live DB (which already has it)
# is a no-op and a fresh test DB gets it.
SESSION_EVENT_TAIL_DDL = """
CREATE TABLE IF NOT EXISTS session_event_tail (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_id TEXT NOT NULL,
    session_created_at TEXT NOT NULL DEFAULT '',
    event_key TEXT NOT NULL,
    event_json TEXT NOT NULL,
    event_ts TEXT,
    recorded_at REAL NOT NULL,
    identity TEXT,
    UNIQUE(stream_id, session_created_at, event_key)
)
"""
SESSION_EVENT_TAIL_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_session_event_tail_stream_event "
    "ON session_event_tail(stream_id, session_created_at, event_id DESC)"
)
# SQLite assigns ordinary dates a nonnegative Julian day. Keep clock-relative
# spellings and non-text values out of the indexed date function and evaluate
# that bucket in the inventory statement, where SQLite supplies its clock.
EVENT_ACTIVITY_RANK = (
    "CASE WHEN event_ts IS NULL THEN NULL "
    "WHEN typeof(event_ts)='text' AND event_ts GLOB '[0-9]*' THEN julianday(event_ts) "
    "ELSE -1 END"
)
SESSION_EVENT_TAIL_IDENTITY_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_session_event_tail_identity "
    "ON session_event_tail(stream_id, session_created_at, identity)"
)
# Enumerate births with one index seek per lifecycle, independent of row count.
_EVENT_LIFECYCLES = """
WITH RECURSIVE lifecycles(created) AS (
    SELECT min(session_created_at) FROM session_event_tail WHERE stream_id=?1
    UNION ALL
    SELECT (SELECT min(session_created_at) FROM session_event_tail
            WHERE stream_id=?1 AND session_created_at > lifecycles.created)
    FROM lifecycles WHERE lifecycles.created IS NOT NULL)
"""
SESSION_EVENT_TAIL_RECORDED_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_session_event_tail_recorded "
    "ON session_event_tail(recorded_at)"
)
# Shared event vocabulary retained by normalizer tests and callers.
INBOUND_TURN_KINDS = ("USER", "TELL")

# v2-only. The receipt lane deliberately owns one append-only log and no
# cache or retry machinery. The paired-history allocator owns each committed
# rowid across hot/archive; callers read the newest physical row for one
# (to_stream_id, request_id) key.
SEND_RECEIPT_DDL = """
CREATE TABLE IF NOT EXISTS v2_send_receipts (
    to_stream_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('accepted', 'landed', 'not_landed')),
    optimistic_id TEXT,
    wire_digest TEXT NOT NULL DEFAULT '',
    display_text TEXT NOT NULL DEFAULT '',
    content_kind TEXT NOT NULL,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    delivery TEXT NOT NULL,
    submission_confirmed INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    attempts INTEGER,
    created_at TEXT NOT NULL,
    from_stream_id TEXT,
    actor_stream_id TEXT,
    actor_trusted INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}'
)
"""

# Durable attribution for every close (spec: unaudited operator close of a live
# seat).  v2 has no lifecycle_audit subsystem, so this append-only, v2-prefixed
# table is the equivalent durable store: one row per close disposition
# (`closed`/`deferred`/`fenced`/`presumed_dead`) naming WHO closed the seat, with
# what auth, why, and under which request.  Patterned on v2_routing_integrity_audit.
CLOSE_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS v2_close_audit (
    audit_id TEXT PRIMARY KEY,
    stream_id TEXT NOT NULL,
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    close_kind TEXT,
    disposition TEXT NOT NULL,
    actor_kind TEXT,
    closed_by TEXT,
    auth_kind TEXT,
    peer TEXT,
    reason TEXT,
    request_id TEXT,
    defer_if_working INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
)
"""
CLOSE_AUDIT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS ix_v2_close_audit_stream "
    "ON v2_close_audit (stream_id, created_at)"
)

# When no rich caller attribution is threaded (internal close paths), the actor
# kind is derived from the close_kind so every audit row still names a who.
_CLOSE_ACTOR_BY_KIND = {
    "operator_close": "operator",
    "idle_reap": "reaper",
    "spawn_rollback": "spawnctl",
    "session_close": "self_or_parent",
    "reconciler_dead": "reconciler_dead",
}
CLOSE_BUSY_CHECKS = ("ran", "forced", "skipped")
_CLOSE_AUDIT_COLUMNS = (
    "audit_id, stream_id, host, session_name, close_kind, disposition, "
    "actor_kind, closed_by, auth_kind, peer, reason, request_id, "
    "defer_if_working, created_at"
)


def _close_audit_payload(
    *,
    host: str,
    session_name: str,
    close_kind: str | None,
    disposition: str,
    attribution: dict[str, Any] | None,
    reason: str | None,
) -> dict[str, Any]:
    attribution = attribution or {}
    actor_kind = str(attribution.get("actor_kind") or "").strip() or (
        _CLOSE_ACTOR_BY_KIND.get(str(close_kind or ""), "unknown")
    )

    def _clean(value: Any) -> str | None:
        text = str(value or "").strip()
        return text or None

    # Whether the busy check ran, was forced or was skipped, as a fixed suffix.
    if attribution.get("busy_check") in CLOSE_BUSY_CHECKS:
        reason = f"{reason or ''} [busy_check={attribution['busy_check']}]"

    return {
        "audit_id": uuid.uuid4().hex,
        "stream_id": f"{host}:{session_name}",
        "host": host,
        "session_name": session_name,
        "close_kind": close_kind,
        "disposition": disposition,
        "actor_kind": actor_kind,
        "closed_by": _clean(attribution.get("closed_by")),
        "auth_kind": _clean(attribution.get("auth_kind")),
        "peer": _clean(attribution.get("peer")),
        "reason": _clean(reason),
        "request_id": _clean(attribution.get("request_id")),
        "defer_if_working": 1 if attribution.get("defer_if_working") else 0,
        "created_at": _routing_iso_now(),
    }


def _insert_close_audit(conn: sqlite3.Connection, payload: dict[str, Any]) -> None:
    conn.execute(
        f"INSERT OR IGNORE INTO v2_close_audit ({_CLOSE_AUDIT_COLUMNS}) VALUES ("
        ":audit_id, :stream_id, :host, :session_name, :close_kind, :disposition, "
        ":actor_kind, :closed_by, :auth_kind, :peer, :reason, :request_id, "
        ":defer_if_working, :created_at)",
        payload,
    )

# First-class v2 scheduled-spawn state and its operation receipts.  Every object
# is additive and v2-prefixed so a v1 rollback ignores it while a later forward
# redeploy can still reconcile terminal rows and receipts.
SCHEDULE_DDL = (
    """
    CREATE TABLE IF NOT EXISTS v2_operation_receipts (
      receipt_id TEXT PRIMARY KEY,
      request_id TEXT NOT NULL,
      phase TEXT NOT NULL,
      surface TEXT NOT NULL CHECK(surface IN ('schedule')),
      verb TEXT NOT NULL,
      actor_kind TEXT NOT NULL CHECK(actor_kind IN ('seat','nexus','operator','service')),
      actor_id TEXT NOT NULL,
      canonical_payload_sha256 TEXT NOT NULL CHECK(length(canonical_payload_sha256)=64),
      target_id TEXT,
      measured_state_json TEXT NOT NULL CHECK(json_valid(measured_state_json)),
      result_json TEXT NOT NULL CHECK(json_valid(result_json)),
      measured_at TEXT NOT NULL,
      retain_until TEXT NOT NULL,
      UNIQUE(request_id,phase)
    )
    """,
    """CREATE INDEX IF NOT EXISTS ix_v2_receipt_target
       ON v2_operation_receipts(target_id)""",
    """CREATE INDEX IF NOT EXISTS ix_v2_receipt_retain
       ON v2_operation_receipts(retain_until)""",
    """
    CREATE TABLE IF NOT EXISTS v2_schedules (
      schedule_id TEXT PRIMARY KEY,
      request_id TEXT NOT NULL UNIQUE,
      owner_stream_id TEXT,
      owner_service_actor TEXT,
      owner_spec_ids_json TEXT NOT NULL CHECK(json_valid(owner_spec_ids_json)),
      owner_spec_provenance_json TEXT NOT NULL CHECK(json_valid(owner_spec_provenance_json)),
      parent_stream_id TEXT,
      objective TEXT,
      objective_source TEXT,
      handoff_from_stream_id TEXT,
      created_by_stream_id TEXT,
      target_host TEXT NOT NULL,
      role TEXT,
      phase TEXT,
      visibility TEXT,
      requested_provider TEXT NOT NULL,
      requested_model TEXT NOT NULL,
      requested_effort TEXT NOT NULL,
      resolved_provider TEXT NOT NULL,
      resolved_model TEXT NOT NULL,
      resolved_effort TEXT NOT NULL,
      disposition_waived_reason TEXT,
      confirm_model_change INTEGER NOT NULL DEFAULT 0 CHECK(confirm_model_change IN (0,1)),
      fires_at_utc TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('pending','retry_pending','firing','fired','cancelled','failed','indeterminate','expired')),
      generation INTEGER NOT NULL DEFAULT 1 CHECK(generation >= 1),
      prompt_sha256 TEXT,
      prompt_b64 TEXT,
      prompt_blob_id TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      terminal_at TEXT,
      last_error_code TEXT,
      target_sha TEXT,
      attestation_json TEXT CHECK(attestation_json IS NULL OR json_valid(attestation_json)),
      reparent_children INTEGER CHECK(reparent_children IS NULL OR reparent_children IN (0,1)),
      self_close_on_completion INTEGER CHECK(self_close_on_completion IS NULL OR self_close_on_completion IN (0,1)),
      CHECK(owner_stream_id IS NOT NULL OR owner_service_actor IS NOT NULL),
      CHECK(prompt_b64 IS NULL OR prompt_blob_id IS NULL),
      CHECK(prompt_sha256 IS NOT NULL OR (prompt_b64 IS NULL AND prompt_blob_id IS NULL))
    )
    """,
    """CREATE INDEX IF NOT EXISTS ix_v2_schedule_due
       ON v2_schedules(state,fires_at_utc)""",
    """CREATE INDEX IF NOT EXISTS ix_v2_schedule_owner_state
       ON v2_schedules(owner_stream_id,state)""",
    """
    CREATE TABLE IF NOT EXISTS v2_schedule_dispatches (
      schedule_id TEXT NOT NULL REFERENCES v2_schedules(schedule_id),
      generation INTEGER NOT NULL CHECK(generation >= 1),
      spawn_key TEXT NOT NULL UNIQUE,
      phase TEXT NOT NULL CHECK(phase IN ('prepared','dispatch_claimed','dispatch_transmitted','spawn_delivered','failed','indeterminate')),
      spawn_request_id TEXT NOT NULL,
      prepared_at TEXT NOT NULL,
      claimed_at TEXT,
      transmitted_at TEXT,
      outcome_at TEXT,
      spawn_outcome_id TEXT,
      child_stream_id TEXT,
      prompt_delivery_status TEXT,
      error_code TEXT,
      evidence_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(evidence_json)),
      PRIMARY KEY(schedule_id,generation)
    )
    """,
    """CREATE INDEX IF NOT EXISTS ix_v2_dispatch_phase
       ON v2_schedule_dispatches(phase)""",
    """
    CREATE TABLE IF NOT EXISTS v2_recurring_schedules (
      recurring_id TEXT PRIMARY KEY,
      name TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('active','paused')),
      recurrence_json TEXT NOT NULL CHECK(json_valid(recurrence_json)),
      next_fire_at_utc TEXT NOT NULL,
      last_fired_at_utc TEXT,
      last_schedule_id TEXT,
      missed_count INTEGER NOT NULL DEFAULT 0 CHECK(missed_count >= 0),
      last_missed_at TEXT,
      last_missed_reason TEXT,
      parent_mode TEXT NOT NULL,
      target_host TEXT NOT NULL,
      requested_provider TEXT NOT NULL,
      requested_model TEXT NOT NULL,
      requested_effort TEXT NOT NULL,
      resolved_provider TEXT NOT NULL,
      resolved_model TEXT NOT NULL,
      resolved_effort TEXT NOT NULL,
      role TEXT,
      phase TEXT,
      visibility TEXT,
      objective TEXT,
      objective_source TEXT,
      prompt_sha256 TEXT NOT NULL,
      prompt_b64 TEXT NOT NULL,
      owner_spec_ids_json TEXT NOT NULL CHECK(json_valid(owner_spec_ids_json)),
      owner_spec_provenance_json TEXT NOT NULL CHECK(json_valid(owner_spec_provenance_json)),
      created_by_stream_id TEXT,
      self_close_on_completion INTEGER CHECK(self_close_on_completion IS NULL OR self_close_on_completion IN (0,1)),
      generation INTEGER NOT NULL DEFAULT 1 CHECK(generation >= 1),
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """CREATE INDEX IF NOT EXISTS ix_v2_recurring_due
       ON v2_recurring_schedules(state,next_fire_at_utc)""",
)

# `spawn --no-connectors`. A seat's native session id can change while it runs
# and its row can be archived, so every id the seat ever had is kept on its own:
# resuming one of them must not bring the connectors back. Triggers, because an
# id is stored in three places (open, update, event ingest) and one missed write
# would open the way back unseen; an ordinary row only evaluates the WHEN.
NO_CONNECTORS_DDL = (
    "CREATE TABLE IF NOT EXISTS v2_no_connectors_transcripts (claude_session_id TEXT PRIMARY KEY)",
    *(f"CREATE TRIGGER IF NOT EXISTS v2_no_connectors_transcript_{name} AFTER {event} ON sessions "
      "WHEN NEW.no_connectors<>0 AND NEW.claude_session_id IS NOT NULL "
      "BEGIN INSERT INTO v2_no_connectors_transcripts VALUES (NEW.claude_session_id) "
      "ON CONFLICT(claude_session_id) DO NOTHING; END"  # an outer upsert overrides OR IGNORE
      for name, event in (("ai", "INSERT"), ("au", "UPDATE OF claude_session_id, no_connectors"))),
)

#: v1 `STREAM_TOKEN_HASH_VERSION`. grant_token persists only the hash.
STREAM_TOKEN_HASH_VERSION = "sha256:v1"
SELF_CLOSE_INTENT_PREFIX = "self_close_intent:"

# v2-only. Durable spawn outcome so `await_spawn` answers from the store and is
# never indeterminate once the row exists (design § spawn / B9).
SPAWN_OUTCOME_DDL = """
CREATE TABLE IF NOT EXISTS v2_spawn_outcomes (
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    request_id TEXT,
    state TEXT NOT NULL,
    reason TEXT,
    effective_model TEXT,
    effective_effort TEXT,
    delivery_evidence TEXT,
    delivery_receipt TEXT,
    updated_at REAL NOT NULL,
    idempotency_key TEXT,
    request_payload_hash TEXT,
    readiness_timed_out INTEGER,
    PRIMARY KEY (host, session_name)
)
"""

# Request-keyed, insert-only terminal records survive cleanup and name reuse.
# An additive table keeps old reservation/outcome rows and the v1 schema readable.
# It carries an extra `nonce` column (QA cycle-3 luna-[2]) so a recovery/identity
# path holding ONLY the tombstone can reconstruct the pane's creation identity
# across name reuse -- the reservation (the other nonce source) is deleted at
# cancel. Backfilled/legacy tombstones have a NULL nonce.
SPAWN_CANCELLATION_DDL = SPAWN_OUTCOME_DDL.replace(
    "v2_spawn_outcomes", "v2_spawn_cancellations"
).replace(
    "PRIMARY KEY (host, session_name)",
    "nonce TEXT,\n    PRIMARY KEY (host, session_name, request_id)",
)
# Cross-name precedence for a nonempty request id is a keyed lookup, not a
# host-range scan. Additive and idempotent; legacy empty ids keep the name key.
SPAWN_CANCELLATION_REQUEST_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_spawn_cancellations_request "
    "ON v2_spawn_cancellations (host, request_id) WHERE request_id != ''"
)
# Each start repeats the outcome->cancellation backfill. Without this index it reads
# every past spawn, which outlasts the start limit when those pages are not cached.
SPAWN_OUTCOME_CANCELLED_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_spawn_outcomes_cancelled "
    "ON v2_spawn_outcomes (host, session_name) WHERE state='cancelled'"
)
# Explicit column list for the outcome->cancellation backfill: the cancellation
# table has one extra column (nonce), so `SELECT *` no longer aligns.
_SPAWN_OUTCOME_COLUMNS = (
    "host, session_name, request_id, state, reason, effective_model, effective_effort, "
    "delivery_evidence, delivery_receipt, updated_at, idempotency_key, request_payload_hash, "
    "readiness_timed_out"
)

# One row per claimed handoff, keyed by the source seat's exact generation. It
# reserves the one successor (name and generation) before any pane exists, so
# any later claim for that generation is refused whatever its key: the earlier
# attempt may have made a seat, and its initial prompt may already be working.
# A reopened source has a new generation and its own row. Keys are kept only as
# evidence; none decides ownership. Rows are never pruned. Older daemons
# ignore the table.
HANDOFF_SUCCESSORS_DDL = """
CREATE TABLE IF NOT EXISTS v2_handoff_successors (
    source_stream_id TEXT NOT NULL,
    source_generation TEXT NOT NULL,
    host TEXT NOT NULL,
    session_name TEXT NOT NULL,
    successor_generation TEXT NOT NULL,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    claimed_at REAL NOT NULL,
    PRIMARY KEY (source_stream_id, source_generation)
)
"""

# Daemon-side admission freeze: one row per host. Only `agent-orch spawn-freeze`
# sets it (manually, with a TTL) so new spawns are refused (`spawn_frozen`);
# `spawn-unfreeze` clears it. Releases set no freeze: the restart preflight only
# reads it (`restart.windows`). `held_until` is an absolute epoch so an
# abandoned hold self-expires instead of wedging admission forever.
SPAWN_ADMISSION_HOLD_DDL = """
CREATE TABLE IF NOT EXISTS v2_spawn_admission_hold (
    host TEXT PRIMARY KEY,
    held_until REAL NOT NULL,
    reason TEXT,
    set_at REAL NOT NULL,
    provider TEXT
)
"""
# readiness_timed_out (spawn_outcomes coverage/semantics spec, Defect 2): 1 when
# `state='failed'` came from the bounded readiness poll timing out
# (`VerbError` code `boot_not_ready`) rather than a genuine boot/registration
# failure. A readiness timeout does NOT mean the seat is dead -- admission
# (the `sessions` row) always precedes this poll, so `readiness_timed_out=1`
# implies admitted-and-possibly-live, not admitted-and-dead. 0/NULL for every
# other `failed` reason. Consumers must branch on this column, not parse
# `reason` prose, to tell a readiness timeout apart from a real boot failure.
SPAWN_OUTCOME_REQUEST_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_spawn_outcomes_request_id "
    "ON v2_spawn_outcomes (request_id, updated_at DESC)"
)
# Durable key->outcome index: a same-key retry after the first spawn already
# succeeded (and released its reservation) replays the recorded outcome instead
# of minting a duplicate pane (rpc_delivery_determinism lane AC1).
SPAWN_OUTCOME_IDEMPOTENCY_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_spawn_outcomes_idempotency_key "
    "ON v2_spawn_outcomes (host, idempotency_key, updated_at DESC)"
)

# v2-only. THE durable report ledger (B9): `await_report` answers from this
# table and never from transport, so a report ingested while nobody is awaiting
# is still returned by a later await. Every validated payload field gets its own
# typed column — the v1 class where `findings` arrived NULL while `summary`
# survived came from persisting a subset and reconstructing the rest.
REPORTS_DDL = """
CREATE TABLE IF NOT EXISTS v2_reports (
    ledger_row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id TEXT NOT NULL UNIQUE,
    from_stream_id TEXT NOT NULL,
    msg_id INTEGER NOT NULL DEFAULT 0,
    session_generation TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    summary TEXT,
    findings TEXT,
    next_action TEXT,
    details TEXT,
    extras TEXT,
    reason TEXT,
    completion_kind TEXT,
    qa_verdict TEXT,
    target_sha TEXT,
    qa_attestation TEXT,
    ac_claim TEXT,
    claim_verified TEXT,
    ac_claim_mismatch TEXT,
    agent_orch_attestation TEXT,
    qa_attestation_validation TEXT,
    to_stream_id TEXT,
    request_payload_hash TEXT,
    effective_model TEXT,
    effective_effort TEXT,
    provenance_version TEXT,
    provenance_generation TEXT,
    provenance_qualified_spec_ids TEXT,
    provenance_routing_integrity TEXT,
    provenance_requested_model TEXT,
    provenance_requested_effort TEXT,
    provenance_effective_model TEXT,
    provenance_effective_effort TEXT,
    ingested_at TEXT NOT NULL,
    created_at REAL NOT NULL
)
"""
REPORTS_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_reports_by_stream ON v2_reports (from_stream_id, msg_id)"
)

# v2-only. An await request is durable before its in-memory future is parked.
# The row is shared by identical `(stream_id, msg_id)` requests and survives a
# daemon restart, so a confirmed-dead close can settle a re-issued await
# without relying on the old process's asyncio state. `-1` represents a
# stream-only await (`msg_id` omitted).
AWAITERS_DDL = """
CREATE TABLE IF NOT EXISTS v2_awaiters (
    awaiter_id INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_id TEXT NOT NULL,
    session_generation TEXT NOT NULL DEFAULT '',
    target_msg_id INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('pending', 'report', 'closed_without_report')),
    report_id TEXT,
    ledger_row_id INTEGER,
    reason TEXT,
    requested_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(stream_id, session_generation, target_msg_id)
)
"""
AWAITERS_PENDING_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_awaiters_pending "
    "ON v2_awaiters (outcome, stream_id, session_generation, target_msg_id)"
)

# v2-only (pop2). A schema-rejected TERMINAL report from a
# `self_close_on_completion` seat never becomes a `v2_reports` row (the daemon
# raises before persisting), so a finished seat that botched its report payload
# left NO durable completion signal and the self-close backlog sweep — which
# requires a valid terminal report — could never reap it. This table is that
# missing trace: the reason plus the seat/generation, so the sweep can close the
# finished seat and the coordinator can read WHY the report was refused.
REPORT_REJECTIONS_DDL = """
CREATE TABLE IF NOT EXISTS v2_report_rejections (
    rejection_id INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_id TEXT NOT NULL,
    session_generation TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    reason TEXT,
    created_at REAL NOT NULL
)
"""
REPORT_REJECTIONS_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS v2_report_rejections_by_stream "
    "ON v2_report_rejections (stream_id, session_generation)"
)

REPORT_COLUMNS = (
    "status_freshness",
    "usage_snapshot", "report_id", "from_stream_id", "msg_id", "session_generation", "status", "summary", "findings",
    "next_action", "details", "extras", "reason", "completion_kind", "qa_verdict", "target_sha",
    "qa_attestation", "ac_claim", "claim_verified", "ac_claim_mismatch", "agent_orch_attestation",
    "qa_attestation_validation", "to_stream_id", "request_payload_hash",
    "effective_model", "effective_effort", "ingested_at",
    "provenance_version", "provenance_generation", "provenance_qualified_spec_ids",
    "provenance_routing_integrity", "provenance_requested_model", "provenance_requested_effort",
    "provenance_effective_model", "provenance_effective_effort",
)
REPORT_IDENTITY_COLUMNS = (
    "report_id", "from_stream_id", "msg_id", "status", "summary", "findings",
    "next_action", "details", "extras", "reason", "completion_kind", "qa_verdict",
    "target_sha", "qa_attestation", "agent_orch_attestation",
    "ac_claim",
)
#: Report columns holding JSON, decoded on read so a caller never sees a blob.
REPORT_JSON_COLUMNS = (
    "status_freshness",
    "usage_snapshot",
    "findings", "details", "extras", "qa_attestation", "ac_claim", "ac_claim_mismatch",
    "agent_orch_attestation", "qa_attestation_validation",
    "provenance_qualified_spec_ids",
)

QA_ATTESTATION_REASON_ORDER = (
    "missing_attestation",
    "self_reference",
    "unknown_qa_stream",
    "spec_binding_mismatch",
    "unknown_qa_report",
    "qa_report_stream_mismatch",
    "qa_report_not_done",
    "qa_verdict_not_accept",
    "qa_report_lower_trust",
)

_REPORT_PROVENANCE_VALUE_FIELDS = (
    "requested_model",
    "requested_effort",
    "effective_model",
    "effective_effort",
    "routing_integrity",
)


def _complete_report_provenance(
    snapshot: dict[str, Any] | None, fields: dict[str, Any],
) -> bool:
    """Accept only the complete snapshot derived for this exact report source."""
    if not isinstance(snapshot, dict):
        return False
    if snapshot.get("stream_id") != str(fields.get("from_stream_id") or ""):
        return False
    if not str(snapshot.get("generation") or ""):
        return False
    if not str(snapshot.get("session_generation") or ""):
        return False
    if not isinstance(snapshot.get("qualified_spec_ids"), list):
        return False
    return all(field in snapshot for field in _REPORT_PROVENANCE_VALUE_FIELDS)


class ReportProvenanceUnavailable(RuntimeError):
    """No complete source-backed provenance snapshot is available for a report."""

    def __init__(self, snapshot: dict[str, Any] | None) -> None:
        self.snapshot = snapshot
        super().__init__("report provenance is unavailable")


class SessionEventPage(list):
    """One history page plus the lifecycle read in the same snapshot.

    A list, so existing page callers are unchanged. ``session_generation`` is
    ``""`` when the snapshot found no generation for the lifecycle it read.
    """

    def __init__(self, events=(), *, session_created_at: str | None = None,
                 session_generation: str = "") -> None:
        super().__init__(events)
        self.session_created_at = session_created_at
        self.session_generation = session_generation


def _carry_cursor_chat(conn, stream_id, prior, cols):
    """Give a resumed Cursor chat its earlier rows, as other providers get them from their one transcript.

    Each Cursor seat writes a transcript of its own. The rows keep their identity, so nothing is announced
    or counted again. A mismatch stays behind: it says that its own seat takes no message any more.
    """
    def chat(binding):
        binding = binding if isinstance(binding, dict) else {}
        return (binding.get("cursor") or {}).get("chat_id") if isinstance(binding.get("cursor") or {}, dict) else None
    try:
        earlier = chat(json.loads(prior["observer_binding"] or "null"))
    except (TypeError, ValueError):
        return
    if earlier and earlier == chat(cols.get("observer_binding")):
        conn.execute(
            "INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,event_ts,recorded_at,identity) "
            "SELECT stream_id,?,event_key,event_json,event_ts,recorded_at,identity FROM session_event_tail "
            "WHERE stream_id=? AND session_created_at=? "
            "AND coalesce(json_extract(event_json,'$.raw.subtype'),'')!='identity_mismatch' ORDER BY event_id",
            (cols["created_at"], stream_id, prior["created_at"]),
        )


def _history_lifecycle_conn(
    conn: sqlite3.Connection, stream_id: str, generation: str | None,
) -> tuple[str | None, str]:
    """Return the page reader's lifecycle: current, or the authorized checkpoint."""
    host, _, session_name = str(stream_id or "").partition(":")
    if generation is None:
        row = conn.execute(
            "SELECT s.created_at, g.generation FROM sessions s "
            "LEFT JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name "
            "WHERE s.host=? AND s.session_name=?",
            (host, session_name),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT c.session_created_at, c.generation FROM v2_chat_checkpoints c "
            "JOIN v2_session_generation_history h USING(host,session_name,generation) "
            "WHERE c.host=? AND c.session_name=? AND c.generation=? LIMIT 1",
            (host, session_name, generation),
        ).fetchone()
    if row is None:
        return None, ""
    return row[0], str(row[1] or "")


class ReportProvenanceChanged(RuntimeError):
    """The source session changed after its report provenance was observed."""

    def __init__(self, expected: dict[str, Any], current: dict[str, Any] | None) -> None:
        self.expected = expected
        self.current = current
        super().__init__("report provenance changed during write")


class ReportReplayConflict(RuntimeError):
    """A durable report id was reused with different request material."""

    def __init__(self, report_id: str) -> None:
        super().__init__("report_id_replay_conflict")
        self.report_id = report_id


class QAAttestationUnverified(RuntimeError):
    """An enforce-mode READY report failed durable attestation validation."""

    def __init__(self, validation: dict[str, Any]) -> None:
        super().__init__("qa_attestation_unverified")
        self.validation = validation


from store_watch_wake import (
    _WatchWakeStoreMixin, WATCH_WAKE_DDL, WATCH_LOOKUP_INDEX_DDL,
    install_default_conn, lifecycle_watch_conn, report_watch_conn,
)


# Add new optional lookup indexes here. Only tables and constraints required
# for correctness belong on the Store.start critical path.
_AFTER_READY_INDEX_DDL = (
    *WATCH_LOOKUP_INDEX_DDL,
    # The implicit rowid suffix breaks equal timestamps in insertion order.
    "CREATE INDEX IF NOT EXISTS idx_tell_retention ON v2_tell_deliveries(created_at DESC)",
    # Close and reopen retire routing notices for a single source.
    "CREATE INDEX IF NOT EXISTS idx_v2_outbound_active_routing "
    "ON v2_outbound_notices(source_stream_id) "
    "WHERE kind='routing_integrity' AND terminal_at IS NULL",
    # Token checks match the presented hash on open and closed seats alike. The
    # version column makes the open-seat lookup prefer this over idx_sessions_open.
    "CREATE INDEX IF NOT EXISTS idx_sessions_token_hash ON sessions(token_hash, token_hash_version)",
    *store_usage.LOOKUP_INDEX_DDL,
)


#: A re-ingested turn is a replay only when it arrives this long after its
#: own source timestamp; live turns are ingested within seconds.
_MIRROR_REPLAY_MIN_AGE_S = 300.0


def _iso_epoch(value: object) -> float | None:
    """Parse an ISO-8601 instant; None when absent or malformed."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


from store_voice_operations import VoiceOperationsStoreMixin, DDL as VOICE_OPERATIONS_DDL


class StoreReadBusy(RuntimeError):
    """The reader has four waiting calls, or any other work when the caller wants it idle."""


class _StoreReadExpired(TimeoutError):
    """An unscoped history callback expired before its writer turn."""


#: A feature read's deadline from submit, in seconds; a caller may pass a smaller one.
FEATURE_READ_DEADLINE_S = 5.0


class FeatureReadTimeout(TimeoutError):
    """A feature read passed its deadline; its caller handles it as a reader error."""
    #: Whether the callback was executing at the deadline, however late the caller looks.
    running = False


def _materialize_history_result(result):
    if isinstance(result, sqlite3.Cursor):
        with closing(result):
            return result.fetchall()
    return result


class _StoreReader:
    def __init__(self, worker, window_origin):
        self.diag = store_call_diag.StoreCallDiag(
            summary_label="store_read_top", flush_send=False, worker=worker, window_origin=window_origin)
        self.queue = deque()
        self.foreground = 0  # Length of the FIFO prefix for interactive reads.
        self.thread = None
        self.active = False  # else the running callable's name


class Store(store_ingest_checkpoint.IngestCheckpointStoreMixin, ScreenLeaseStoreMixin, WorkLaneEpisodesStoreMixin, VoiceOperationsStoreMixin, WorkIndexStoreMixin, store_attachments.AttachmentStoreMixin, _WorkLanesStoreMixin, _ExternalWorkStoreMixin, QaStoreMixin, store_usage.UsageStoreMixin, ExchangeStoreMixin, AssistantBindingStoreMixin, _RoutingStoreMixin, _SpecPersistenceMixin, _WatchWakeStoreMixin, VoiceAnswersStoreMixin):
    """Worker-owned SQLite connections; async callers use await."""

    def __init__(self, path: str = ":memory:", *, max_pending: int = 10_000,
                 archive_path: str | None = None, daemon_start: bool = False) -> None:
        self._path = path
        self.no_reply_final_suffix = ""
        self.summary_rule = None
        self._daemon_start = daemon_start
        self._prior_send_rowid = 0
        # Process-local; stamped only inside a tell preparation's stored delivery
        # so a later boot can tell an abandoned preparation from live custody.
        self.boot_id = uuid.uuid4().hex
        # Shared with Sessions: ownership/binding writes cannot outrun a close
        # between its final authoritative admission and process termination.
        self.session_graph_lock = asyncio.Lock()
        # A close's bound-send follow-up (S2 PR 3), run with no lock held.
        self._after_close_tasks: set[asyncio.Task] = set()
        # Accounts wire this synchronous observer into the account-close transaction.
        self.account_control_closed = None
        # The front-desk policy wires its custody observer at assembly.
        self.front_desk_close_custody = None
        self.report_accepted_projection = None
        self.attachment_intent_check = None
        self.subscriber_role_binding = None
        self.on_spawn_delivered = None
        # One policy shared by authenticated ingress, reservation and physical input.
        self.registered_chat = None
        # Threads mark the last line that a page hides; wired at assembly.
        self.mark_last_line = None
        # Primary direct-binding coordinates; set by AssistantPolicy.front_desk.
        self.lifecycle_front_desk: dict[str, Any] | None = None
        # Serializes primary binding changes with effects attributed to the
        # front desk (ruling releases, logical FD input). Writers take it
        # inside the composite binding lock and outside the graph lock.
        self.front_desk_effect_gate = asyncio.Lock()
        self._front_desk_fence_owner: asyncio.Task | None = None
        self._configured_archive_path = archive_path
        self._spec_identity_resolver: Callable[[str | None], str | None] | None = None
        self._spec_identities_resolver: Callable[[Any], dict] | None = None
        # (stream_id, session_created_at) -> the stream's other event lifecycles;
        # read and written only on the store thread.
        self._other_event_lifecycles: dict[tuple[str, str], tuple[str, ...]] = {}
        self._archived_events = ArchivedEvents()
        # The version table + triggers are created on the first lineage read,
        # not at init (only question/asset scope read lineage), so most Stores
        # never pay the DDL. Store-thread only.
        self._lineage_ddl_ready = False
        self.schedule_schema_health = "initializing"
        # Bounded (QA #8): an unbounded write queue is exactly the growth that
        # helped wedge v1 — a stalled store thread let callers pile work up
        # without limit. Past the cap `submit` fails fast rather than growing.
        self._queue: queue.Queue[tuple | None] = queue.Queue(maxsize=max_pending)
        self.progress = StoreProgress()
        window_origin = time.monotonic()
        self.call_diag = store_call_diag.StoreCallDiag(window_origin=window_origin)
        self._caller_store_classes = frozenset(cls.__name__ for cls in type(self).__mro__)
        self._thread: threading.Thread | None = None
        # Serializes the start/stop transition against `submit` so no callable is
        # ever enqueued after the stop sentinel — such a future would never run
        # (QA #8). Held only for the enqueue/transition, never across I/O.
        self._lock = threading.Lock()
        self._closing = False
        self._ready = threading.Event()
        self._shareable = path not in (":memory:", "")
        self._read_ready = threading.Condition(self._lock)
        self._advisory = _StoreReader("advisory", window_origin)
        self._history = _StoreReader("history", window_origin)
        self._feature = _StoreReader("feature", window_origin)
        # Slow feature reads. They need the archive too, but must never hold up an opening chat.
        self._slow = _StoreReader("slow", window_origin)
        # A filing page can outlast a contextual thread open's entire deadline.
        self._filing = _StoreReader("filing", window_origin)
        # Lane reads can outlast launch admission. A stalled preflight must
        # also leave greeting reads alone. Like other readers, start on demand.
        self._admission = _StoreReader("admission", window_origin)
        # Feature reads of an operator's own request. Background jobs and agents never run here.
        self._operator = _StoreReader("operator", window_origin)
        self._feature_readers = (self._feature, self._slow, self._filing, self._admission, self._operator)
        self._readers = (self._advisory, self._history, *self._feature_readers)
        self.read_diag, self.history_read_diag = self._advisory.diag, self._history.diag
        self.feature_read_diag, self.slow_read_diag = self._feature.diag, self._slow.diag
        self.filing_read_diag, self.operator_read_diag = self._filing.diag, self._operator.diag
        self._history_binding = None
        self._proof_reader_failed = False  # logged once
        self._start_error: BaseException | None = None
        self._columns: set[str] = set()
        # Written and read on the store thread after the composite projection
        # is ready. Keyed by composite stream id so each named assistant
        # carries its own mirror; empty keeps every non-direct
        # deployment unchanged.  Tuple: (composite_stream_id, source_stream_id,
        # source_generation, enabled_default, name).
        self._assistant_strict_publication: dict[str, bool] = {}
        self._assistant_mirror_binding: dict[str, tuple[str, str, str, bool, str]] = {}
        self._init_routing_integrity_state()
        self.agents = agent_stop.Agents()

    @property
    def path(self) -> str:
        """The DB file this store owns. `:memory:` for the ephemeral default."""
        return self._path

    def pending(self) -> int:
        """Callables queued but not yet run. Read from the store thread by the
        retention job and diagnostics. Bounded batches allow waiting callers
        to interleave; whole-database compaction is never routine live work."""
        return self._queue.qsize()

    # -- lifecycle ---------------------------------------------------------

    def set_spec_identity_resolver(
        self, resolver: Callable[[str | None], str | None] | None,
        batch: Callable[[Any], dict] | None = None,
    ) -> None:
        """Configure resolver-proven identity lookup for attestation reads.

        ``batch`` resolves several ids from one work-tree snapshot; QA
        admission runs it off the Store thread before its write transaction.
        """
        self._spec_identity_resolver = resolver
        self._spec_identities_resolver = batch

    def start(self, timeout: float = 10.0) -> None:
        """Start the worker; idempotent while it runs. A worker that exited
        (stopped, or failed to initialize) has closed its connection and failed
        its queued callers, so the Store may start a fresh one. While a timed-out
        stop's worker is still alive it owns the database: refuse rather than
        open a second owner (F11).

        Returns only once this call's worker is ready. A worker still
        initializing at the deadline raises TimeoutError and stays the owner;
        a retry waits on that same worker."""
        timeout = float(timeout)
        if timeout != timeout or abs(timeout) == float("inf") or timeout < 0:
            raise ValueError(f"store start timeout must be finite and nonnegative, got {timeout!r}")
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                if self._closing:
                    raise RuntimeError("store is still stopping: its worker still owns the database")
            else:
                for reader in self._readers:
                    if reader.thread is not None and reader.thread.is_alive():
                        raise RuntimeError("store is still stopping: its reader still owns a connection")
                    reader.thread = None
                self._closing = False
                self._history_binding = None
                self._ready.clear()
                self._start_error = None
                thread = self._thread = threading.Thread(target=self._run, name="store", daemon=True)
                thread.start()
        ready = self._ready.wait(timeout=timeout)
        with self._lock:
            if self._thread is not thread:
                raise RuntimeError("store worker was stopped or replaced before it became ready")
            if self._start_error is not None:
                raise self._start_error
            if not ready:
                raise TimeoutError(f"store worker still initializing after {timeout:g}s")
            if self._closing:
                raise RuntimeError("store is stopping: its worker is no longer the ready owner")

    async def build_lookup_indexes(self) -> None:
        """Run once after readiness. Each index gets its own writer turn."""
        cancelled = threading.Event()
        for ddl in _AFTER_READY_INDEX_DDL:
            def build(conn, sql=ddl):
                if cancelled.is_set():
                    return
                conn.set_progress_handler(cancelled.is_set, 10_000)
                try:
                    conn.execute(sql)
                finally:
                    conn.set_progress_handler(None, 0)

            try:
                await self.submit(build)
            except asyncio.CancelledError:
                # A submitted callback can outlive its task during shutdown.
                cancelled.set()
                raise
            except (sqlite3.Error, RuntimeError) as exc:
                # Queries remain valid without the index. Retry on next boot.
                log.warning("lookup index deferred error=%s sql=%s",
                            type(exc).__name__, " ".join(ddl.split()))

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop the worker, waiting at most `timeout` s in total (one deadline
        for the transition lock, the stop signal and the join; 0 = signal
        only). Queued writes drain. The in-flight read finishes and waiting reads fail.

        Returns True once the worker has exited: connection closed and queued
        callers resolved. False means the deadline expired while it still runs
        a callable: it keeps owning the connection, `submit` and `start` keep
        refusing, and the callable's outcome is whatever it actually does. A
        later stop() observes the exit. The thread is a daemon thread, so an
        overrun cannot hold process exit."""
        timeout = float(timeout)
        if timeout != timeout or abs(timeout) == float("inf"):
            raise ValueError(f"store stop timeout must be finite, got {timeout!r}")
        deadline = time.monotonic() + max(0.0, timeout)
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            log.warning("store stop deadline (%.2fs) expired before closing; worker still running", timeout)
            return False
        try:
            thread = self._thread
            workers = [thread, *(r.thread for r in self._readers)]
            if thread is None:
                return True
            if not self._closing:
                # From here `submit` refuses, so nothing lands after the
                # sentinel. Never block on a full queue: the worker also
                # exits once it drains the queue while closing (see `_run`).
                self._closing = True
                try:
                    if thread.is_alive():  # an exited worker would never take it
                        self._queue.put_nowait(None)
                except queue.Full:
                    pass
            # Feature reads not yet started fail now, not behind a stuck in-flight read.
            for reader in self._feature_readers:
                reader.foreground = 0
                while reader.queue:
                    fut, loop = reader.queue.popleft()[1:3]
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(
                            _set_exception, fut, RuntimeError("store stopped before this read ran"))
            self._read_ready.notify_all()
        finally:
            self._lock.release()
        for worker in workers:
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if any(worker is not None and worker.is_alive() for worker in workers):
            log.warning("store stop deadline (%.2fs) expired; worker still owns the database, still stopping", timeout)
            return False
        if self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            try:
                if self._thread is thread:
                    self._thread = None
                    for reader in self._readers:
                        reader.thread = None
                    self._closing = False
            finally:
                self._lock.release()
        log.info("store stopped: worker exited and its connection is closed")
        return True

    def _fail_pending(self, why: str) -> None:
        """Resolve every still-queued callable with an error so no `submit`
        awaiter hangs after the worker exits. Runs on the worker thread as it
        tears down; the futures are completed on their own event loops."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                continue
            _fn, fut, loop, *metrics = item
            # The teardown seam also accepts directly queued legacy/test work,
            # which was never admitted through the progress bookkeeping.
            if metrics:
                self.progress.discard()
            with suppress(RuntimeError):  # its caller's loop may be closed
                loop.call_soon_threadsafe(_set_exception, fut, RuntimeError(why))

    # -- worker thread -----------------------------------------------------

    def _run(self) -> None:
        conn = None
        # A restarted Store checks the lazy schema on its new connection.
        self._lineage_ddl_ready = False
        try:
            # Escape the literal store filename while enabling no-create URI
            # ATTACH for configured retention archives. Memory stores stay local.
            from pathlib import Path
            database = self._path if self._path in (':memory:', '') else Path(self._path).absolute().as_uri()
            self._database = database
            conn = sqlite3.connect(database, uri=True, factory=HistoryConnection)
            conn.row_factory = sqlite3.Row
            # A fresh connection gets a fresh delivery parse memo, bound to the
            # connection lifetime, so a stop()/start() restart drops it.
            from tell_proof import TellDeliveryParseCache
            conn.delivery_parse_cache = TellDeliveryParseCache()
            # A provisioned empty file or auxiliary-only database is still a
            # fresh Store. Existing core/history schema, even with zero rows,
            # must never be mistaken for proof that its archive never existed.
            fresh_history = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name IN "
                "('sessions','session_event_tail','v2_send_receipts',"
                "'v2_assistant_composite_routes','v2_send_receipt_sequence') LIMIT 1"
            ).fetchone() is None
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA cache_size=-{_WRITER_CACHE_KIB}")
            conn.execute("BEGIN IMMEDIATE")
            # Empty tables on an existing installation are not a birth receipt.
            new_store = fresh_history and not conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND (name='kv' OR name LIKE 'v2_thread%')"
            ).fetchone()
            conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            if new_store:
                conn.execute("INSERT INTO kv(k,v) VALUES ('assistant.home.initial_store','new')")
            conn.execute(QUEUED_SEND_NOW_RUNNABLE_INDEX_DDL)
            conn.execute(SESSIONS_DDL)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_open ON sessions(status) WHERE status='open'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_open_host ON sessions(host) WHERE status='open'")
            conn.execute(VOICE_OPERATIONS_DDL)
            for ddl in store_attachments.DDL:
                conn.execute(ddl)
            conn.execute(chat_recovery.DDL)
            conn.execute(chat_recovery.RANGE_DDL)
            if "proven_offset" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_chat_checkpoints)")}:
                conn.execute("ALTER TABLE v2_chat_checkpoints ADD COLUMN proven_offset INTEGER")
            for ddl in store_usage.STARTUP_DDL:
                conn.execute(ddl)
            if "death_evidence" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_session_generation_history)")}:
                conn.execute("ALTER TABLE v2_session_generation_history ADD COLUMN death_evidence TEXT")
            if "no_watch" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN no_watch INTEGER NOT NULL DEFAULT 0")
            for ddl in WATCH_WAKE_DDL:
                conn.execute(ddl)
            conn.execute(RESERVATIONS_DDL)
            conn.execute(SPAWN_OUTCOME_DDL)
            conn.execute(SPAWN_CANCELLATION_DDL)
            # Additive migration (QA cycle-3 luna-[2]): an older table created
            # before the nonce column gains it here; a fresh DDL already has it.
            if "nonce" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_spawn_cancellations)")
            }:
                conn.execute("ALTER TABLE v2_spawn_cancellations ADD COLUMN nonce TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS v2_spawn_cancellations_identity "
                "ON v2_spawn_cancellations (host, session_name, COALESCE(request_id, ''))"
            )
            conn.execute(SPAWN_CANCELLATION_REQUEST_INDEX_DDL)
            conn.execute(SPAWN_OUTCOME_CANCELLED_INDEX_DDL)
            conn.execute(
                f"INSERT OR IGNORE INTO v2_spawn_cancellations ({_SPAWN_OUTCOME_COLUMNS}, nonce) "
                f"SELECT {_SPAWN_OUTCOME_COLUMNS}, NULL FROM v2_spawn_outcomes "
                "WHERE state='cancelled'"
            )
            conn.execute(SPAWN_ADMISSION_HOLD_DDL)
            conn.execute(HANDOFF_SUCCESSORS_DDL)
            conn.execute('''CREATE TABLE IF NOT EXISTS v2_handoff_prompt_events (
                event_id INTEGER PRIMARY KEY, stream_id TEXT NOT NULL, generation TEXT NOT NULL,
                UNIQUE(stream_id, generation)
            )''')
            # NULL keeps the all-provider meaning; only an upgrade operation scopes a hold.
            if "provider" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_spawn_admission_hold)")}:
                conn.execute("ALTER TABLE v2_spawn_admission_hold ADD COLUMN provider TEXT")
            from maintenance_delegation import DDL as MAINTENANCE_DELEGATIONS_DDL
            conn.execute(MAINTENANCE_DELEGATIONS_DDL)
            conn.execute(SPAWN_OUTCOME_REQUEST_INDEX_DDL)
            conn.execute(TELL_DELIVERY_DDL)
            conn.execute(TELL_ADVISOR_RULE_TOMBSTONE_DDL)
            for ddl in TELL_DELIVERY_REVISION_DDL:
                conn.execute(ddl)
            conn.execute(SESSION_ROLE_DDL)
            conn.execute(NUDGE_STATE_DDL)
            conn.execute(SESSION_REAP_DDL)
            conn.execute(DEFERRED_REAP_DDL)
            conn.execute(SESSION_REAP_INDEX_DDL)
            conn.execute(SESSION_GENERATIONS_DDL)
            # Seats opened under a previous daemon get a (second-precision)
            # history row so their spans have a candidate generation.
            store_usage.history_backfill_conn(conn)
            conn.execute(ROUTING_INTEGRITY_DDL)
            conn.execute(ROUTING_INTEGRITY_AUDIT_DDL)
            agent_stop.migrate(conn)
            conn.execute(HOOK_POSITIONS_DDL)
            conn.execute(OUTBOUND_NOTICE_DDL)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_v2_outbound_delivered_owed "
                "ON v2_outbound_notices(source_stream_id, episode_id, delivered_at) "
                "WHERE kind='owed_due' AND delivered_at IS NOT NULL"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_v2_outbound_notices_recipient "
                         "ON v2_outbound_notices(recipient_stream_id)")
            # Measured error-alert dependency lookups. Partial indexes exclude
            # unrelated notice families without imposing a second notice store.
            conn.execute("CREATE INDEX IF NOT EXISTS ix_v2_error_notification ON v2_outbound_notices "
                         "(json_extract(metadata,'$.notification_id')) "
                         "WHERE json_extract(metadata,'$.notification_id') IS NOT NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_v2_error_predecessor ON v2_outbound_notices "
                         "(json_extract(metadata,'$.predecessor_notice_id')) "
                         "WHERE json_extract(metadata,'$.predecessor_notice_id') IS NOT NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_v2_error_pending ON v2_outbound_notices "
                         "(json_extract(metadata,'$.error_alert_v1'),terminal_at,delivered_at) "
                         "WHERE json_extract(metadata,'$.error_alert_v1')=1")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_v2_error_recent ON v2_outbound_notices "
                         "(json_extract(metadata,'$.error_alert_v1'),kind,created_at) "
                         "WHERE kind='error_alert' AND json_extract(metadata,'$.error_alert_v1')=1")
            if "proof_binding" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_outbound_notices)")
            }:
                conn.execute("ALTER TABLE v2_outbound_notices ADD COLUMN proof_binding TEXT")
            conn.execute(OUTBOUND_NOTICE_INDEX_DDL)
            conn.execute(ASSISTANT_COMPOSITE_ROUTES_DDL)
            conn.execute(ASSISTANT_BINDING_DDL)
            # One-time: convert the legacy single-row (id=1) binding to the
            # name-keyed form, seeding the existing row under the primary name.
            migrate_binding_to_named(conn)
            conn.execute(ASSISTANT_REBIND_AUDIT_DDL)
            if "binding_name" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_rebind_audit)")}:
                conn.execute("ALTER TABLE v2_assistant_rebind_audit ADD COLUMN binding_name TEXT")
            conn.execute(ASSISTANT_REBIND_AUDIT_INDEX_DDL)
            conn.execute(ASSISTANT_HANDOFF_PROOF_DDL)
            conn.execute(ASSISTANT_RESTORE_EPISODE_DDL)
            migrate_restore_episode_grant_columns(conn)
            conn.execute(ASSISTANT_RESTORE_ACTIVE_INDEX_DDL)
            conn.execute(ASSISTANT_RESTORE_AUDIT_DDL)
            conn.execute(ASSISTANT_RESTORE_AUDIT_REQUEST_INDEX_DDL)
            conn.execute(ASSISTANT_COMPOSITE_TELL_QUEUE_DDL)
            if "service_ingress_body" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_tell_queue)")
            }:
                # Legacy sender/header text cannot prove service admission.
                conn.execute("ALTER TABLE v2_assistant_composite_tell_queue ADD COLUMN service_ingress_body TEXT")
            queue_columns = {r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_tell_queue)")}
            for column in ("verified_from_stream_id", "verified_generation"):
                if column not in queue_columns:
                    conn.execute(f"ALTER TABLE v2_assistant_composite_tell_queue ADD COLUMN {column} TEXT")
            conn.execute(SCOPED_OWNERSHIP_DDL)
            conn.execute(RULING_REQUESTS_DDL)
            from advisor_sessions import DDL as ADVISOR_SESSIONS_DDL
            conn.execute(ADVISOR_SESSIONS_DDL)
            if "covered" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_lane_rulings)")}:
                conn.execute("ALTER TABLE v2_assistant_lane_rulings ADD COLUMN covered INTEGER NOT NULL DEFAULT 0")
            ruling_columns = {r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_lane_rulings)")}
            for column, definition in (("work_item", "TEXT NOT NULL DEFAULT ''"), ("answer", "TEXT")):
                if column not in ruling_columns:
                    conn.execute(f"ALTER TABLE v2_assistant_lane_rulings ADD COLUMN {column} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_v2_ruling_work_item ON v2_assistant_lane_rulings(work_item,created_at)")
            conn.execute(ASSISTANT_LANE_OWNERSHIP_DDL)
            conn.execute(RULING_AUDIT_DDL)
            conn.execute(ASSISTANT_COMPOSITE_ROUTES_DUE_INDEX_DDL)
            conn.execute(ASSISTANT_COMPOSITE_PUBLICATIONS_DDL)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_v2_assistant_publications_event "
                         "ON v2_assistant_composite_publications(event_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_v2_assistant_publications_window "
                         "ON v2_assistant_composite_publications(stream_id,created_at)")
            conn.execute(ASSISTANT_COMPOSITE_LANES_DDL)
            conn.execute(ASSISTANT_COMPOSITE_OPERATIONS_DDL)
            conn.execute(ASSISTANT_COMPOSITE_TERMINAL_REPORTS_DDL)
            conn.execute(ASSISTANT_COMPOSITE_QUESTION_BRIDGES_DDL)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assistant_reply_input "
                         "ON v2_assistant_composite_publications(stream_id, reply_to_message_id)")
            conn.execute(ASSISTANT_CLASSIFICATION_PASSES_DDL)
            conn.execute(ASSISTANT_CLASSIFICATION_PASSES_OWNER_INDEX_DDL)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assistant_open_passes ON "
                         "v2_assistant_classification_passes(stream_id,state) WHERE state IN ('pending','acknowledged')")
            conn.execute(ASSISTANT_DEFERRED_TAG_FILING_DDL)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assistant_filing_pending "
                         "ON v2_assistant_deferred_tag_filing(stream_id) WHERE filed_at IS NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assistant_classification_pending "
                         "ON v2_assistant_classification_passes(stream_id) WHERE deferred_json IS NOT NULL")
            conn.execute(VOICE_ANSWER_BINDINGS_DDL)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assistant_voice_input "
                         "ON v2_voice_answer_bindings(stream_id,input_identity)")
            conn.execute(VOICE_ANSWER_ACKS_DDL)
            if "route_target_generation" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_routes)")
            }:
                conn.execute(
                    "ALTER TABLE v2_assistant_composite_routes "
                    "ADD COLUMN route_target_generation TEXT"
                )
            for column, ddl in ROUTE_ADDITIVE_COLUMNS:
                if column not in {r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_routes)")}:
                    conn.execute(f"ALTER TABLE v2_assistant_composite_routes ADD COLUMN {column} {ddl}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_v2_assistant_composite_routes_batch "
                "ON v2_assistant_composite_routes (batched_into_dispatch_id)"
            )
            # Lane reads look up the resolved routes that name a lane (resolved_route_dispatch_map).
            # json_valid (JSON5, as json_extract reads) keeps a malformed route_json write from failing.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_v2_assistant_composite_routes_lane ON v2_assistant_composite_routes "
                "(json_extract(COALESCE(NULLIF(route_json,''),'{}'),'$.lane_id')) "
                "WHERE routing_state='resolved' AND json_valid(route_json, 2)"
            )
            if "summary" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_lanes)")
            }:
                conn.execute(
                    "ALTER TABLE v2_assistant_composite_lanes "
                    "ADD COLUMN summary TEXT NOT NULL DEFAULT ''"
                )
            if "pending_question_id" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_lanes)")
            }:
                conn.execute(
                    "ALTER TABLE v2_assistant_composite_lanes "
                    "ADD COLUMN pending_question_id TEXT"
                )
            if "version" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_lanes)")
            }:
                conn.execute(
                    "ALTER TABLE v2_assistant_composite_lanes "
                    "ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
                )
            if "bound_generation" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_lanes)")
            }:
                conn.execute("ALTER TABLE v2_assistant_composite_lanes ADD COLUMN bound_generation TEXT")
            if "bound_backend_kind" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_lanes)")
            }:
                conn.execute("ALTER TABLE v2_assistant_composite_lanes ADD COLUMN bound_backend_kind TEXT")
            if "question_bridge_operation_id" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_lanes)")
            }:
                conn.execute(
                    "ALTER TABLE v2_assistant_composite_lanes "
                    "ADD COLUMN question_bridge_operation_id TEXT"
                )
            for column, ddl in (
                ("canonical_payload_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("reply_to_question_id", "TEXT"),
                ("publish_kind", "TEXT NOT NULL DEFAULT 'prose'"),
                ("attachment_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("evidence_refs_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("merged_into_event_id", "INTEGER"),
            ):
                if column not in {r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_publications)")}:
                    conn.execute(f"ALTER TABLE v2_assistant_composite_publications ADD COLUMN {column} {ddl}")
            for column, ddl in (
                ("stream_id", "TEXT NOT NULL DEFAULT ''"),
                ("dispatch_id", "TEXT NOT NULL DEFAULT ''"),
                ("reply_to_message_id", "TEXT"),
                ("payload_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("evidence_refs_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("expected_lane_version", "INTEGER"),
            ):
                if column not in {r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_operations)")}:
                    conn.execute(f"ALTER TABLE v2_assistant_composite_operations ADD COLUMN {column} {ddl}")
            operation_schema = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='v2_assistant_composite_operations'").fetchone()[0]
            if "'authority.request'" not in operation_schema:
                # SQLite cannot widen a CHECK in place. Preserve every existing
                # receipt verbatim while replacing only this table's constraint.
                conn.execute("SAVEPOINT assistant_operation_constraint")
                try:
                    columns = ",".join(r[1] for r in conn.execute("PRAGMA table_info(v2_assistant_composite_operations)"))
                    conn.execute("ALTER TABLE v2_assistant_composite_operations RENAME TO v2_assistant_composite_operations_previous")
                    conn.execute(ASSISTANT_COMPOSITE_OPERATIONS_DDL)
                    conn.execute(f"INSERT INTO v2_assistant_composite_operations ({columns}) SELECT {columns} FROM v2_assistant_composite_operations_previous")
                    conn.execute("DROP TABLE v2_assistant_composite_operations_previous")
                    conn.execute("RELEASE assistant_operation_constraint")
                except BaseException:
                    conn.execute("ROLLBACK TO assistant_operation_constraint")
                    conn.execute("RELEASE assistant_operation_constraint")
                    raise
            ensure_work_lane_schema(conn)
            backfill_lane_icons(conn)
            from work_item_tracking import retire_lane_alerts
            retire_lane_alerts(conn, _routing_iso_now())
            from store_work_lanes import repair_duplicate_lane_leads
            repair_duplicate_lane_leads(conn)
            for ddl in (*EXTERNAL_WORK_DDL, *SCREEN_LEASE_DDL):
                conn.execute(ddl)
            conn.execute(REPORTS_DDL)
            conn.execute(REPORTS_INDEX_DDL)
            conn.execute(AWAITERS_DDL)
            conn.execute(AWAITERS_PENDING_INDEX_DDL)
            conn.execute(REPORT_REJECTIONS_DDL)
            conn.execute(REPORT_REJECTIONS_INDEX_DDL)
            conn.execute(SESSION_EVENT_TAIL_DDL)
            conn.execute(SESSION_EVENT_TAIL_INDEX_DDL)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_event_tail_activity "
                f"ON session_event_tail(stream_id, session_created_at, {EVENT_ACTIVITY_RANK} DESC, event_id DESC)"
            )
            conn.execute(SESSION_EVENT_TAIL_IDENTITY_DDL)
            conn.execute(SESSION_EVENT_TAIL_RECORDED_DDL)
            from native_input_lookup import ensure_schema as ensure_native_input_schema
            ensure_native_input_schema(conn)
            conn.execute(SEND_RECEIPT_DDL)
            # Additive migration: an older receipts table gains meta_json (carries
            # meta.voice={duration_s} for the voice-input lane); a fresh DDL has it.
            if "meta_json" not in {
                r[1] for r in conn.execute("PRAGMA table_info(v2_send_receipts)")
            }:
                conn.execute(
                    "ALTER TABLE v2_send_receipts ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'"
                )
            conn.execute(CLOSE_AUDIT_DDL)
            if "result_json" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_close_audit)")}:
                conn.execute("ALTER TABLE v2_close_audit ADD COLUMN result_json TEXT")
            conn.execute(CLOSE_AUDIT_INDEX_DDL)
            for ddl in SCHEDULE_DDL:
                conn.execute(ddl)
            for table in ("v2_schedules", "v2_recurring_schedules"):
                for column in ("account", "account_owner_json"):
                    if column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
            if "no_watch" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_schedules)")}:
                conn.execute("ALTER TABLE v2_schedules ADD COLUMN no_watch INTEGER NOT NULL DEFAULT 0")
            conn.execute(SPAWN_OUTCOME_IDEMPOTENCY_INDEX_DDL)
            conn.execute("CREATE INDEX IF NOT EXISTS v2_pending_handoffs "
                         "ON v2_spawn_outcomes(host,session_name) WHERE " + handoff_receipts.PENDING_SQL)
            conn.execute(STREAM_RESERVATION_IDEMPOTENCY_INDEX_DDL)
            if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            for table in ("sessions", "v2_schedules"):
                if "objective" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN objective TEXT")
            import assistant_owed
            assistant_owed.initialize(conn)
            import assistant_priorities
            assistant_priorities.initialize(conn)
            import coordination_holds
            coordination_holds.initialize(conn)
            store_qa.initialize(conn)
            store_ingest_checkpoint.initialize(conn)
            lifecycle_authority.initialize(conn)
            host_transfer.initialize(conn)
            consent.initialize(conn)
            store_exchange.initialize(conn)
            if "objective_source" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN objective_source TEXT")
                conn.execute("UPDATE sessions SET objective_source='explicit' WHERE objective IS NOT NULL")
            if "objective_source" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_schedules)")}:
                conn.execute("ALTER TABLE v2_schedules ADD COLUMN objective_source TEXT")
                conn.execute("UPDATE v2_schedules SET objective_source='explicit' WHERE objective IS NOT NULL")
            if "exchange_json" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_reports)")}:
                conn.execute("ALTER TABLE v2_reports ADD COLUMN exchange_json TEXT")
            if "advisor_rule_accept" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_reports)")}:
                conn.execute("ALTER TABLE v2_reports ADD COLUMN advisor_rule_accept TEXT")
            if "status_freshness" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_reports)")}:
                conn.execute("ALTER TABLE v2_reports ADD COLUMN status_freshness TEXT")
            if "observer_binding" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN observer_binding TEXT")
            if "account_binding" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN account_binding TEXT")
            import account_store
            account_store.migrate(conn)
            if "assigned_spec_id" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN assigned_spec_id TEXT")
            # Append after existing session columns so an older archive stays a prefix.
            for table, columns in (("sessions", ("commissioner_stream_id", "commissioner_generation")),
                                   ("v2_stream_reservations", ("commissioner_stream_id",))):
                existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for column in columns:
                    if column not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
            # A rollback daemon can reopen a name without updating the new
            # columns. Treat its fresh generation as legacy on the next boot.
            conn.execute("""
                WITH open_generations AS (
                    SELECT s.host, s.session_name, COALESCE(g.generation, '') AS generation
                    FROM sessions s LEFT JOIN v2_session_generations g USING (host, session_name)
                    WHERE s.status='open'
                )
                UPDATE sessions AS seat
                SET commissioner_stream_id=COALESCE(seat.parent_stream_id, ''),
                    commissioner_generation=source.generation
                FROM open_generations AS source
                WHERE (seat.host, seat.session_name)=(source.host, source.session_name)
                  AND (seat.commissioner_stream_id IS NULL
                       OR seat.commissioner_generation IS NOT source.generation)
            """)
            conn.execute("""
                UPDATE v2_stream_reservations
                SET commissioner_stream_id=COALESCE(json_extract(payload, '$.open_fields.parent_stream_id'), '')
                WHERE commissioner_stream_id IS NULL
                  AND CASE WHEN json_valid(payload) THEN json_type(payload, '$.open_fields') END='object'
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_open_commissioner "
                         "ON sessions(commissioner_stream_id) WHERE status='open'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stream_reservations_commissioner "
                         "ON v2_stream_reservations(commissioner_stream_id)")
            # The explicit work assignment of a single-spec seat is its only spec. Idempotent;
            # multi-spec legacy seats stay unassigned until `spec assign` (spec R6).
            conn.execute("UPDATE sessions SET assigned_spec_id=spec_id WHERE assigned_spec_id IS NULL"
                         " AND status='open' AND spec_id IS NOT NULL AND json_valid(spec_ids)"
                         " AND json_array_length(spec_ids)=1")
            if "usage_snapshot" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_reports)")}:
                conn.execute("ALTER TABLE v2_reports ADD COLUMN usage_snapshot TEXT")
            if "no_connectors" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN no_connectors INTEGER NOT NULL DEFAULT 0")
            for ddl in NO_CONNECTORS_DDL:
                conn.execute(ddl)
            if "submit_key_generation" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN submit_key_generation TEXT")
            self.agents.load(conn)
            store_exchange.repair(conn)
            history_path = None if self._path in (':memory:', '') else default_archive_path(Path(self._path).absolute())
            prepare_history_schema(conn, fresh=fresh_history, archive_path=history_path)
            if self._daemon_start:
                self._invalidate_satellite_runtime(conn)
                # Receipt numbers increase across restarts. Check only the requested
                # message on first use, without scanning the history during startup.
                self._prior_send_rowid = conn.execute(
                    "SELECT COALESCE(MAX(rowid),0) FROM v2_send_receipts").fetchone()[0]
            self.model_routing = ModelRoutingHooks(self, conn)
            self.schedule_schema_health = "ok"
            conn.commit()
            migrate_route_batch_archive(conn)
            if self._configured_archive_path is not None:
                bind_history_archive(conn, Path(self._configured_archive_path))
            self._columns = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            from tell_proof import DeliveryLookup
            conn.delivery_lookup = DeliveryLookup(conn)
            self._delivery_changes = (None, None, ())
            if self._shareable:
                with suppress(RetentionError, sqlite3.Error):
                    self._history_binding = committed_history_binding(conn, validate=conn.history_binding is None)
        except BaseException as exc:
            # Callers may have queued work while initialization ran; it will
            # never run, so close admission and fail it before reporting.
            with self._lock:
                self._closing = True
            self._start_error = exc
            try:
                if conn is not None:
                    conn.close()
            finally:
                self._fail_pending("store failed to start before this callable ran")
                self._ready.set()
            return
        self._ready.set()
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                fn, fut, loop, queued, timing, name, quiet, caller = item
                started = time.monotonic()
                self.progress.start(started)
                try:
                    conn.lifecycle_front_desk = self.lifecycle_front_desk
                    result = fn(conn)
                except BaseException as exc:
                    outcome, failed = exc, True
                else:
                    outcome, failed = result, False
                finally:
                    if conn.delivery_lookup.pending and not conn.in_transaction:
                        self._delivery_changes = conn.delivery_lookup.publish(conn, self._delivery_changes)
                    if conn.history_binding is not self._history_binding and not conn.in_transaction:
                        with suppress(sqlite3.Error):
                            binding = committed_history_binding(conn)
                            self._history_binding = conn.history_binding = binding or self._history_binding
                    finished = time.monotonic()
                    self.progress.finish()
                expired = failed and isinstance(outcome, _StoreReadExpired)
                if expired:
                    self.call_diag.expired += 1
                elif timing is not None:
                    if timing.owner is None:
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(timing.add, queued, started, finished)
                    else:
                        # Carry the stamps with this result until its caller resumes.
                        fut.store_timestamps = (queued, started, finished)
                # Record before answering, as the reader does, so a resumed caller sees its call.
                if not expired:
                    phases = store_call_diag.episode_phases_for(name, fn)
                    if phases is None:
                        self.call_diag.record(name, quiet, loop, queued, started, finished, caller)
                    else:
                        self.call_diag.record(name, quiet, loop, queued, started, finished, caller, phases)
                # A caller can cancel its future and close its loop mid-write, as
                # for the reader; the write stands and the worker serves on.
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_exception if failed else _set_result, fut, outcome)
                # A stop that found the queue full queued no sentinel; once
                # closing, exit when the queue drains. Checked under the lock so
                # a concurrent stop's sentinel is either queued or not needed.
                with self._lock:
                    if self._closing and self._queue.empty():
                        break
        finally:
            # However the worker exits (stop, or an unexpected error), close
            # admission first: nothing, including a stop sentinel, can be
            # queued after the drain below, so a restart never inherits one.
            with self._lock:
                self._closing = True
                self._read_ready.notify_all()
            try:
                conn.close()
            finally:
                # Belt-and-suspenders (QA #8): resolve anything still queued so
                # no awaiter hangs forever. With the stop lock nothing should
                # land here after the sentinel, but a future that never runs
                # must never be left pending.
                self._fail_pending("store stopped before this callable ran")

    def _run_reads(self, reader: _StoreReader) -> None:
        # The writer publishes its database URI and initializes WAL and schema first.
        self._ready.wait()
        conn = None
        history = reader in (self._history, self._slow, self._filing, self._operator)
        try:
            while True:
                with self._read_ready:
                    reader.active = False
                    self._read_ready.wait_for(lambda: reader.queue or self._closing)
                    if not reader.queue:
                        return
                    reader.diag.queue_depth_max = max(reader.diag.queue_depth_max, len(reader.queue))
                    fn, fut, loop, queued, name, quiet, caller, deadline, timing, marks = reader.queue.popleft()
                    if reader.foreground:
                        reader.foreground -= 1
                    reader.active = name
                    is_closing = self._closing
                started = time.monotonic()
                if fut.cancelled() or (deadline is not None and started >= deadline):
                    reader.diag.expired += 1
                    complete, outcome = _set_exception, TimeoutError("store read expired before execution")
                elif is_closing:
                    complete, outcome = _set_exception, RuntimeError("store stopped before this read ran")
                else:
                    if marks is not None:
                        marks.append(started)
                    callback = _READER_CALLBACK.set(reader)
                    phases = store_call_diag.history_sample(reader.diag.worker, name, fn)
                    if phases is not None:
                        store_call_diag.history_cpu(phases, start=True)
                    try:
                        if conn is None:
                            conn = sqlite3.connect(self._database + "?mode=ro", uri=True, factory=HistoryConnection)
                            try:
                                conn.row_factory = sqlite3.Row
                                conn.execute("PRAGMA query_only=1")
                                if history:
                                    from tell_proof import TellDeliveryParseCache
                                    conn.delivery_parse_cache = TellDeliveryParseCache()
                                    conn.create_function("history_identity_conflict", 0, _history_identity_conflict)
                            except BaseException:
                                conn.close()
                                conn = None
                                raise
                        with conn:
                            conn.lifecycle_front_desk = self.lifecycle_front_desk
                            # Filing also runs before the first receipt pairs the archive.
                            binding = self._history_binding
                            conn.history_reader = history and binding is not None
                            if conn.history_reader:
                                conn.begin_history_read(binding)
                            else:
                                conn.execute("BEGIN")
                            outcome = fn(conn)
                            if history:
                                outcome = _materialize_history_result(outcome)
                    except BaseException as exc:
                        complete, outcome = _set_exception, exc
                    else:
                        complete = _set_result
                    _READER_CALLBACK.reset(callback)  # so alert tasks from `record` do not inherit it
                    finished = time.monotonic()
                    if marks is not None:
                        marks.append(finished)
                    if phases is None:
                        reader.diag.record(name, quiet, loop, queued, started, finished, caller)
                    else:
                        store_call_diag.history_cpu(phases, start=False)
                        reader.diag.record(name, quiet, loop, queued, started, finished, caller, None, phases)
                    if timing is not None:
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(timing.add, queued, started, finished)
                # A caller can cancel its future and close its loop mid-read.
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(complete, fut, outcome)
        finally:
            if conn is not None:
                conn.close()

    # -- async API ---------------------------------------------------------

    async def read(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run an advisory main-database read and return materialized results."""
        return await self._read(self._advisory, fn, deadline=None)

    def read_beside_write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run `fn` on a read-only connection of its own, on the calling thread.

        For a worker that holds another database's write transaction and needs this
        database's committed state before it commits. Waiting for this store's own threads
        from there could deadlock. An in-memory Store has no second connection to read."""
        if self._path in (":memory:", ""):
            raise RuntimeError("an in-memory store cannot be read beside a write")
        from pathlib import Path
        with closing(sqlite3.connect(
                Path(self._path).absolute().as_uri() + "?mode=ro", uri=True, timeout=1, factory=HistoryConnection)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=1")
            return fn(conn)

    async def read_feature(self, fn: Callable[[sqlite3.Connection], Any], *, slow: bool = False,
                           deadline_s: float | None = None) -> Any:
        """Run a feature's main-database read on the feature reader; the caller waits up to
        its deadline, never busy.

        A feature read has a 5 s deadline from submit (`FEATURE_READ_DEADLINE_S`); `deadline_s`
        may only shorten it. Past it the caller gets `FeatureReadTimeout` and does exactly what
        it does on a reader error. A read still queued is dropped at dequeue; one already
        running finishes on the reader and its result is discarded.

        Pass `slow=True` for a read that has shown over 250 ms in `store_call_slow`
        lines: it runs on the slow reader, when an archive is bound, so it cannot hold up
        other feature reads or an opening chat. Either kind runs on the operator reader
        when an operator's own request waits for it. A file-backed Store never runs it on the writer; an
        in-memory Store runs it on its one connection. A host-transfer actor
        scope is checked at the start of the read.

        `fn` runs synchronously on the reader's thread. It returns fully materialised
        results (no cursor or iterator), manages no transaction, and never waits on
        another read: a read submitted from inside the reader's callback, on its thread
        or bridged to an event loop, raises."""
        reader = self._slow if slow and self._history_binding is not None else self._feature
        return await self._read_feature(reader, fn, deadline_s)

    async def read_filing(self, fn: Callable[[sqlite3.Connection], Any], *, deadline_s: float | None = None) -> Any:
        """Run a filing probe apart from interactive reads, with history once paired."""
        return await self._read_feature(self._filing, fn, deadline_s)

    async def read_admission(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Read the current account pool off the writer, with one second including queue time."""
        return await self._read_feature(self._admission, fn, 1.0)

    async def _read_feature(self, reader, fn, deadline_s):
        if deadline_s is None:
            deadline_s = FEATURE_READ_DEADLINE_S
        elif not deadline_s <= FEATURE_READ_DEADLINE_S:
            raise ValueError(f"feature read deadline cannot exceed {FEATURE_READ_DEADLINE_S} s, "
                             f"got {deadline_s!r}")
        submitted = time.monotonic()
        timing = request_timing.get()
        if reader in (self._feature, self._slow) and timing is not None and not timing.closed and timing.foreground_reads:
            reader = self._operator
        if _READER_CALLBACK.get() is reader:
            raise RuntimeError("a feature read cannot wait on its own reader thread")
        actor = host_transfer.actor_context.get()
        operation, started, finished = fn, [], []

        # Always wrapped, so a timed-out caller knows whether its callback started.
        @wraps(operation)
        def fn(conn):
            started.append(time.monotonic())
            try:
                if actor is not None:
                    host_transfer.require_active(conn, *actor)
                return operation(conn)
            finally:
                finished.append(time.monotonic())
        try:
            async with asyncio.timeout(deadline_s):
                return await self._read(reader, fn, deadline=submitted + deadline_s, fenced=True)
        except TimeoutError:
            if time.monotonic() < submitted + deadline_s:
                raise
            ran = bool(started)
            with self._read_ready:
                # Every timeout is counted; only the first since the reader's last hourly line logs.
                first = sum(reader.diag.timeouts) == sum(reader.diag.timeouts_reported)
                reader.diag.timeouts[1 if ran else 0] += 1
                running = reader.active or "nothing"
            if first:
                log.warning("feature read timed out: %s %s after %.3f s; reader running %s",
                            store_call_diag.call_name(fn), "running" if ran else "queued",
                            time.monotonic() - submitted, running)
            expired = FeatureReadTimeout(f"feature read passed its {deadline_s} s deadline")
            at = submitted + deadline_s
            expired.running = ran and started[0] < at and not (finished and finished[0] < at)
            raise expired from None

    async def read_history(self, fn: Callable[[HistoryConnection], Any], *, deadline: float | None = None,
                           only_idle: bool = False) -> Any:
        """Run a materialized history callback with an optional monotonic deadline at dequeue.

        With `only_idle` it raises `StoreReadBusy` when the reader has any other work."""
        if self._history_binding is None:
            task = asyncio.current_task()
            cancellations = task.cancelling() if task is not None else 0

            @wraps(fn)
            def checked(conn):
                # Count cancellation requests since admission, even before the await resumes.
                if ((task is not None and task.cancelling() > cancellations)
                        or (deadline is not None and time.monotonic() >= deadline)):
                    raise _StoreReadExpired("store read expired before execution")
                return _materialize_history_result(fn(conn))

            return await self.submit(checked)
        return await self._read(self._history, fn, deadline=deadline, only_idle=only_idle)

    async def _read(self, reader, fn, *, deadline, fenced=False, only_idle=False):
        if not self._shareable:
            return await self.submit(fn)
        actor = None if fenced else host_transfer.actor_context.get()
        if actor is not None:
            operation = fn

            # Captured at admission and checked in the read's own snapshot, as
            # read_feature does: a retirement committed before it is refused.
            @wraps(operation)
            def fn(conn):
                host_transfer.require_active(conn, *actor)
                return operation(conn)
        name, quiet = store_call_diag.admit(fn)
        caller = store_call_diag.capture_caller(self._caller_store_classes)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        with self._read_ready:
            if self._thread is None or self._closing:
                raise RuntimeError("store is not running")
            if only_idle and (reader.active or reader.queue):
                raise StoreReadBusy("store reader has other work")
            # Reserve the head for execution even before an idle worker pops it.
            if reader in (self._advisory, self._admission) and len(reader.queue) >= 4 + (not reader.active):
                raise StoreReadBusy("store reader queue is full")
            # A feature reader loop that died outside its per-job catch is replaced, never queued into.
            if reader.thread is None or reader in self._feature_readers and not reader.thread.is_alive():
                thread = threading.Thread(target=self._run_reads, args=(reader,),
                                          name=f"store-{reader.diag.worker}", daemon=True)
                thread.start()
                reader.thread = thread
            timing = request_timing.get()
            waits = timing.reader_waits if timing is not None and not timing.closed else None
            marks = [] if waits is not None else None
            aggregate = timing if reader in (self._history, self._slow, self._operator) else None
            queued = time.monotonic()
            item = (fn, fut, loop, queued, name, quiet, caller, deadline, aggregate, marks)
            # A proof admitted only on an idle reader already owns the next turn.
            if only_idle or (reader is self._history
                             and timing is not None and not timing.closed and timing.foreground_reads):
                reader.queue.insert(reader.foreground, item)
                reader.foreground += 1
            else:
                reader.queue.append(item)
            self._read_ready.notify_all()
        try:
            return await fut
        finally:
            # Only the caller records the wait. A queued read may never run,
            # and an in-flight callback can finish after the request has gone.
            if marks is not None and not timing.closed:
                end = time.monotonic()
                expired = deadline is not None and end >= deadline
                if expired:
                    end = deadline
                begin = min(marks[0], end) if marks else end
                done = min(marks[1], end) if len(marks) == 2 else end
                waits.append({"reader": reader.diag.worker, "queue_ms": round(max(0, begin - queued) * 1000, 3),
                              "execution_ms": round((done - begin) * 1000, 3), "timed_out": expired})

    async def submit(self, fn: Callable[[sqlite3.Connection], Any], *, settle_on_cancel: bool = False, send_trace=None) -> Any:
        """Run `fn(conn)` on the store thread; await its result.

        `settle_on_cancel` callers (attachment lock owners) keep awaiting an
        enqueued callable through caller cancellation until it has actually
        run or been drained, then re-raise the cancellation."""
        # Name the caller's operation before any wrapper replaces it.
        name, quiet = store_call_diag.admit(fn)
        try:
            caller = store_call_diag.capture_caller(self._caller_store_classes)
        except Exception:
            caller = store_call_diag.UNKNOWN
        actor = host_transfer.actor_context.get()
        if actor is not None:
            operation = fn
            def fn(conn):
                host_transfer.require_active(conn, *actor)
                return operation(conn)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        timing = request_timing.get()
        if timing is not None and timing.owner is not None and timing.owner is not asyncio.current_task():
            timing = None
        with self._lock:
            if self._thread is None or self._closing:
                # Nothing will ever drain this future, so it would hang for the
                # life of the process (QA #8): fail loudly instead. The lock
                # makes the check-and-enqueue atomic against `stop`, so a
                # callable can never be queued behind the stop sentinel.
                raise RuntimeError("store is not running")
            try:
                # Never block the event loop: past the cap fail fast rather than
                # wait for the worker to drain (QA #8).
                self.progress.enqueue(self._queue.put_nowait,
                                      (fn, fut, loop, time.monotonic(), timing, name, quiet, caller))
            except queue.Full as exc:
                raise RuntimeError("store overloaded: pending write queue is full") from exc
        try:
            if settle_on_cancel:
                return await attachment_locks.settle_future(fut)
            return await fut
        finally:
            if timing is not None and timing.owner is not None and fut.done() and not fut.cancelled():
                stamps = getattr(fut, "store_timestamps", None)
                if stamps is not None:
                    if send_trace is not None:
                        send_trace.update(writer_enqueue=stamps[0], writer_start=stamps[1])
                    timing.add(*stamps)
                    timing.resume_s += time.monotonic() - stamps[2]

    async def transfer_authority_state(self, stream_id, generation):
        return await self.submit(lambda conn: host_transfer.authority_state(conn, stream_id, generation))

    async def transfer_successor(self, stream_id, generation):
        return await self.submit(lambda conn: host_transfer.successor(conn, stream_id, generation))

    @asynccontextmanager
    async def front_desk_fence(self):
        """Hold the FD effect gate; re-entrant only within the owning task."""
        task = asyncio.current_task()
        if task is not None and self._front_desk_fence_owner is task:
            yield
            return
        async with self.front_desk_effect_gate:
            self._front_desk_fence_owner = task
            try:
                yield
            finally:
                self._front_desk_fence_owner = None

    async def require_current_actor(self, stream_id, generation):
        def op(conn):
            host_transfer.require_active(conn, stream_id, generation)
            row = host_transfer._seat_conn(conn, stream_id)
            if not row or row['status'] != 'open' or row['session_generation'] != generation:
                raise host_transfer.TransferError('actor_generation_changed')
        return await self.submit(op)

    async def put(self, key: str, value: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                if key == EVENT_PUSH_TARGET_SHA_KEY:
                    conn.execute("BEGIN IMMEDIATE")
                    old = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
                    if old and old[0] != value:
                        self._invalidate_satellite_runtime(conn, old[0], value)
                conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (key, value))

        await self.submit(_op)

    async def get(self, key: str) -> str | None:
        def _op(conn: sqlite3.Connection) -> str | None:
            row = conn.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
            return None if row is None else row[0]

        return await self.submit(_op)

    async def self_close_intents(self) -> list[tuple[str, str]]:
        return await self.submit(lambda conn: [tuple(row) for row in conn.execute(
            "SELECT k, v FROM kv WHERE k GLOB ?", (SELF_CLOSE_INTENT_PREFIX + "*",),
        )])

    async def settle_self_close_intent(
        self, key: str, value: str, *, refusal: str | None = None,
    ) -> None:
        def op(conn: sqlite3.Connection) -> None:
            with conn:
                deleted = conn.execute("DELETE FROM kv WHERE k=? AND v=?", (key, value))
                if not deleted.rowcount or refusal is None:
                    return
                stream_id, generation = json.loads(key.removeprefix(SELF_CLOSE_INTENT_PREFIX))
                row = host_transfer._seat_conn(conn, stream_id)
                if row and row["status"] == "open" and row["session_generation"] == generation:
                    host, name = stream_id.split(":", 1)
                    _insert_close_audit(conn, _close_audit_payload(
                        host=host, session_name=name, close_kind="session_close",
                        disposition="refused", reason=refusal, attribution={
                            "actor_kind": "self", "closed_by": stream_id, "auth_kind": "token_verified",
                            "request_id": json.loads(value)["request_id"], "defer_if_working": True,
                        },
                    ))

        await self.submit(op)

    async def configure_assistant_mirror(
        self, *, composite_stream_id: str, source_stream_id: str,
        source_generation: str, enabled_default: bool, name: str | None = None,
        strict_publication_default: bool | None = None,
    ) -> None:
        name = name or primary_assistant_name()
        """Install one named assistant's trusted direct-primary mirror binding."""
        def _op(_conn: sqlite3.Connection) -> None:
            self._assistant_strict_publication[composite_stream_id] = (
                name == primary_assistant_name() if strict_publication_default is None else strict_publication_default
            )
            self._assistant_mirror_binding[composite_stream_id] = (
                composite_stream_id, source_stream_id, source_generation, enabled_default, name,
            )
        await self.submit(_op)

    @staticmethod
    def _mirror_kv_key(name: str) -> str:
        # The primary keeps the legacy unprefixed key byte-identical; other assistants
        # (daff) get their own per-name override key.
        return ("assistant.mirror.enabled" if name == primary_assistant_name()
                else f"assistant.mirror.{name}.enabled")

    def _strict_publication_state_conn(self, conn, composite_stream_id):
        binding = self._assistant_mirror_binding.get(composite_stream_id)
        if binding is None:
            return {"enabled": False, "source": "unbound"}
        name = binding[4]
        key = ("assistant.strict_publication.enabled" if name == primary_assistant_name()
               else f"assistant.strict_publication.{name}.enabled")
        override = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        if override is None:
            return {"enabled": self._assistant_strict_publication[composite_stream_id], "source": "env"}
        normalized = str(override[0]).strip().lower()
        return {"enabled": normalized in {"1", "true", "on"},
                "source": "kv" if normalized in {"1", "true", "on", "0", "false", "off"} else "kv_invalid"}

    async def strict_publication_state(self, composite_stream_id):
        return await self.submit(lambda conn: self._strict_publication_state_conn(conn, composite_stream_id))

    def _effective_mirror_source_conn(
        self, conn: sqlite3.Connection, binding: tuple[str, str, str, bool, str] | None,
    ) -> tuple[str, str, str] | None:
        """Resolve the live direct-primary source seat for the mirror.

        The composite target and the enable default stay pinned to the daemon's
        configured binding, but the *source* seat follows the durable binding
        (through the shared ``_binding_conn`` resolver that routing, delivery and
        wake already use) so a no-restart hot rebind carries the mirror with
        them.  Returns ``(stream_id, generation, source)`` or ``None`` when no
        usable source is bound.  Fails closed on a corrupt or unconfigured
        binding rather than break source-event ingestion.
        """
        if binding is None:
            return None
        try:
            effective = _binding_conn(
                conn, {"stream_id": binding[1], "generation": binding[2]},
                name=binding[4], include_target=False,
            )
        except ValueError:
            return None
        if effective["source"] == "unconfigured" or not effective["stream_id"] or not effective["generation"]:
            return None
        return effective["stream_id"], effective["generation"], effective["source"]

    def _assistant_mirror_state_conn(
        self, conn: sqlite3.Connection, composite_stream_id: str,
    ) -> dict[str, Any]:
        binding = self._assistant_mirror_binding.get(composite_stream_id)
        if binding is None:
            return {"enabled": False, "source": "unbound", "binding": None}
        override = conn.execute(
            "SELECT v FROM kv WHERE k=?", (self._mirror_kv_key(binding[4]),),
        ).fetchone()
        if override is None:
            enabled, source = binding[3], "env"
        else:
            normalized = str(override[0]).strip().lower()
            enabled = normalized in {"1", "true", "on"}
            source = "kv" if normalized in {"1", "true", "on", "0", "false", "off"} else "kv_invalid"
        effective = self._effective_mirror_source_conn(conn, binding)
        if effective is None:
            source_stream_id, source_generation, source_binding = binding[1], binding[2], "unavailable"
        else:
            source_stream_id, source_generation, source_binding = effective
        return {
            "enabled": enabled, "source": source,
            "binding": {"composite_stream_id": binding[0],
                        "source_stream_id": source_stream_id,
                        "source_generation": source_generation,
                        "source_binding": source_binding},
        }

    async def assistant_mirror_state(self, composite_stream_id: str) -> dict[str, Any]:
        return await self.submit(
            lambda conn: self._assistant_mirror_state_conn(conn, composite_stream_id)
        )

    def _mirror_source_event_conn(
        self, conn: sqlite3.Connection, *, source_stream_id: str,
        source_event: dict[str, Any], source_event_id: int, recorded_at: float,
    ) -> tuple[int, str] | None:
        """Project an admitted source event for whichever named assistant owns it.

        Each named assistant has at most one mirror binding and a
        distinct source seat, so at most one binding matches ``source_stream_id``.
        Returns the mirror's fate: its (event id, composite stream id), or None.
        """
        fate = None
        for binding in list(self._assistant_mirror_binding.values()):
            projected = self._mirror_source_event_for_binding(
                conn, binding, source_stream_id=source_stream_id,
                source_event=source_event, source_event_id=source_event_id,
                recorded_at=recorded_at,
            )
            if fate is None:
                fate = projected
        return fate

    def _assistant_turn_inputs_conn(self, conn, source_stream_id, session_created_at,
                                    source_event_id, transcript, window_start=0):
        """Inputs in the existing assistant turn window, nearest first."""
        current = conn.execute("SELECT json_extract(event_json,'$.raw.jsonl_record_uuid') FROM session_event_tail WHERE event_id=?",
                               (source_event_id,)).fetchone()
        current_record = str(current[0] or "") if current else ""
        boundary = conn.execute(
            "SELECT MAX(event_id) FROM session_event_tail WHERE stream_id=? AND session_created_at=? "
            "AND event_id<? AND json_extract(event_json,'$.raw.source_session_identity')=? "
            "AND json_extract(event_json,'$.kind')='ASSIST_TEXT' "
            "AND (?='' OR COALESCE(json_extract(event_json,'$.raw.jsonl_record_uuid'),'')<>?) "
            "AND COALESCE(json_extract(event_json,'$.raw.is_sidechain'),0)=0 "
            "AND (json_extract(event_json,'$.raw.phase')='final_answer' "
            "OR json_extract(event_json,'$.raw.stop_reason')='end_turn')",
            (source_stream_id, session_created_at, source_event_id, transcript, current_record, current_record),
        ).fetchone()[0]
        return conn.execute(
            "SELECT event_id,event_json FROM session_event_tail WHERE stream_id=? AND session_created_at=? "
            "AND event_id>? AND event_id<? AND json_extract(event_json,'$.raw.source_session_identity')=? "
            "AND json_extract(event_json,'$.kind') IN ('USER','TELL') "
            "AND COALESCE(json_extract(event_json,'$.raw.is_sidechain'),0)=0 ORDER BY event_id DESC",
            (source_stream_id, session_created_at, max(window_start, boundary or 0), source_event_id, transcript),
        ).fetchall()

    def _assistant_mirror_trigger_conn(
        self, conn: sqlite3.Connection, *, composite_stream_id: str,
        source_stream_id: str, source_generation: str, session_created_at: str,
        source_event_id: int, transcript: Any,
    ) -> str:
        """A proven operator remains owner across later excluded inputs."""
        if not isinstance(transcript, str) or not transcript:
            return "unknown"
        from tell_proof import turn_input_origin, delivery_wire
        excluded = False
        for row in self._assistant_turn_inputs_conn(conn, source_stream_id, session_created_at,
                                                    source_event_id, transcript):
            event = json.loads(row["event_json"])
            if not str(delivery_wire(event) or "").strip():
                continue
            origin = turn_input_origin(conn, event, row["event_id"])
            if origin["kind"] == "operator":
                return "operator"
            if origin["kind"] in {"peer", "service"} and origin["verified"]:
                excluded = True
                continue
            return "unknown"
        return "excluded" if excluded else "unknown"

    def _project_dispatch_turn_final_conn(
        self, conn: sqlite3.Connection, composite_stream_id: str, *, composite_created_at: str,
        source_stream_id: str, source_generation: str, session_created_at: str, transcript: str,
        window_start: int, source_event: dict[str, Any], source_event_id: int, body: str,
        recorded_at: float,
    ) -> tuple[int, str] | None:
        """Project the proven operator dispatch across later excluded peer inputs."""
        from tell_proof import turn_input_origin, operator_dispatch, delivery_wire
        route = None
        for candidate in self._assistant_turn_inputs_conn(conn, source_stream_id, session_created_at,
                                                          source_event_id, transcript, window_start):
            event = json.loads(candidate["event_json"])
            if not str(delivery_wire(event) or "").strip():
                continue
            origin = turn_input_origin(conn, event, candidate["event_id"])
            if origin["kind"] in {"peer", "service"} and origin["verified"]:
                continue
            if origin["kind"] != "operator":
                return None
            dispatch = operator_dispatch(
                conn, source_stream_id, origin.get("front_desk_trigger") or delivery_wire(event),
                source_generation,
            )
            route = conn.execute(
                "SELECT dispatch_id,input_identity,reply_to_question_id,"
                "json_extract(route_json,'$.turn_reply') AS turn_reply FROM v2_assistant_composite_routes "
                "WHERE stream_id=? AND dispatch_id=? AND routing_state='resolved' "
                "AND route_target=? AND route_target_generation=? AND delivery_state='landed' "
                "AND json_extract(route_json,'$.admission_mode')='direct_primary'",
                (composite_stream_id, dispatch["dispatch_id"], source_stream_id, source_generation),
            ).fetchone() if dispatch else None
            if route and route["turn_reply"] == "held":
                route = None
                continue
            break
        if route is None:
            return None
        dispatch_id = str(route["dispatch_id"])
        if conn.execute(
            "SELECT 1 FROM v2_assistant_composite_publications WHERE stream_id=? AND dispatch_id=? LIMIT 1",
            (composite_stream_id, dispatch_id),
        ).fetchone() is not None:
            return None
        reply_to_message_id = route["input_identity"]
        reply_to_question_id = route["reply_to_question_id"]
        origin = {"stream_id": source_stream_id, "generation": source_generation,
                  "event_id": source_event_id, "event_ts": source_event.get("timestamp")}
        publication_key = f"turnfinal:{dispatch_id}"
        canonical_payload = {
            "composite_stream_id": composite_stream_id, "dispatch_id": dispatch_id,
            "reply_to_message_id": reply_to_message_id, "reply_to_question_id": reply_to_question_id,
            "publish_kind": "status", "response_state": "acknowledged", "message": body,
            "attachment_ids": [], "evidence_refs": [], "mirrored_from": origin,
        }
        canonical_json = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        event = {
            "stream_id": composite_stream_id, "provider": "composite", "kind": "ASSIST_TEXT",
            "text": body, "message_id": "publication:" + publication_key,
            "reply_to_message_id": reply_to_message_id, "reply_to_question_id": reply_to_question_id,
            "publish_kind": "status", "attachments": [],
            "timestamp": source_event.get("timestamp"),
            "raw": {"assistant_composite": True, "publish_kind": "status",
                    "response_state": "acknowledged", "dispatch_id": dispatch_id,
                    "reply_to_message_id": reply_to_message_id,
                    "reply_to_question_id": reply_to_question_id, "mirrored_from": origin,
                    "attachment_ids": [], "evidence_refs": []},
        }
        event_json = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        cur = conn.execute(
            "INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,"
            "event_ts,recorded_at,identity) VALUES (?,?,?,?,?,?,?)",
            (composite_stream_id, composite_created_at, hashlib.sha256(event_json.encode()).hexdigest(),
             event_json, source_event.get("timestamp"), recorded_at,
             "assistant-mirror:" + publication_key),
        )
        conn.execute(
            "INSERT INTO v2_assistant_composite_publications(publication_key,stream_id,payload_digest,"
            "canonical_payload_json,dispatch_id,reply_to_message_id,reply_to_question_id,publish_kind,"
            "attachment_ids_json,evidence_refs_json,event_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (publication_key, composite_stream_id, hashlib.sha256(canonical_json.encode()).hexdigest(),
             canonical_json, dispatch_id, reply_to_message_id, reply_to_question_id, "status", "[]", "[]",
             int(cur.lastrowid), _routing_iso_now()),
        )
        log.info(
            "assistant_mirror_turnfinal_projected source_event_id=%s trigger_event_id=%s "
            "dispatch_id=%s composite_event_id=%s",
            source_event_id, int(candidate["event_id"]), dispatch_id, int(cur.lastrowid),
            extra={"subsystem": "assistant_mirror",
                   "bug_ref": "pentacle__dispatch_turn_final_projection_2026_10"},
        )
        return int(cur.lastrowid), composite_stream_id

    def _proactive_turn_publication_conn(
        self, conn: sqlite3.Connection, composite_stream_id: str, *, source_stream_id: str,
        source_generation: str, session_created_at: str, transcript: str,
        boundary: sqlite3.Row | None, source_event_id: int,
    ) -> str | None:
        """Return the key of this turn's own proactive publication, if any.

        Candidates are the bound seat's proactive publications in its current
        generation. One belongs to the turn only when a tool row of this
        transcript, after the previous final, names its request key: lag-free
        and order-independent, with no text comparison. A key built at run time
        is not matched, and the final mirrors as before (fail open).
        """
        rows = conn.execute(
            "SELECT p.publication_key,json_extract(t.event_json,'$.raw.tool_input') AS tool_input "
            "FROM v2_assistant_composite_publications p "
            "JOIN session_event_tail e ON e.event_id=p.event_id "
            "JOIN session_event_tail t ON t.stream_id=? AND t.session_created_at=? "
            "AND t.event_id>? AND t.event_id<? "
            "AND json_extract(t.event_json,'$.kind')='TOOL_USE' "
            "AND json_extract(t.event_json,'$.raw.source_session_identity')=? "
            "AND instr(COALESCE(json_extract(t.event_json,'$.raw.tool_input'),''),p.publication_key)>0 "
            "WHERE p.stream_id=? AND p.dispatch_id='' AND p.publish_kind IN ('prose','status') "
            "AND json_extract(e.event_json,'$.raw.actor_stream_id')=? "
            "AND json_extract(e.event_json,'$.raw.actor_generation')=? "
            "ORDER BY p.event_id DESC",
            (source_stream_id, session_created_at,
             boundary["event_id"] if boundary is not None else 0, source_event_id, transcript,
             composite_stream_id, source_stream_id, source_generation),
        ).fetchall()
        for row in rows:
            # The whole key, never a substring: publish:x-1 does not match publish:x-10.
            key = str(row["publication_key"])
            if re.search(r"(?<![\w.:/-])" + re.escape(key) + r"(?![\w.:/-])", str(row["tool_input"] or "")):
                return key
        return None

    @staticmethod
    def _assistant_turn_boundary_conn(conn, source_stream_id, created_at, event_id, transcript, record):
        """Fence unclassified prior assistant rows and exclude this provider record."""
        return conn.execute(
            "SELECT event_id FROM session_event_tail WHERE stream_id=? AND session_created_at=? "
            "AND event_id<? AND json_extract(event_json,'$.raw.source_session_identity')=? "
            "AND COALESCE(json_extract(event_json,'$.raw.jsonl_record_uuid'),'')<>? "
            "AND json_extract(event_json,'$.kind')='ASSIST_TEXT' "
            "AND COALESCE(json_extract(event_json,'$.raw.is_sidechain'),0)=0 "
            "AND NOT ((COALESCE(json_extract(event_json,'$.raw.transport'),'')='claude-jsonl' "
            "AND COALESCE(json_extract(event_json,'$.raw.stop_reason'),'')='tool_use') "
            "OR (COALESCE(json_extract(event_json,'$.raw.transport'),'')='codex-rollout' "
            "AND COALESCE(json_extract(event_json,'$.raw.phase'),'')='commentary')) "
            "ORDER BY event_id DESC LIMIT 1",
            (source_stream_id, created_at, event_id, transcript, record)).fetchone()

    def _notice_unanswered_turn_conn(self, conn, composite_stream_id, source_stream_id,
                                     generation, event, event_id):
        """Persist a missing-reply notice atomically with the structured turn end."""
        raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
        transcript, record = raw.get("source_session_identity"), raw.get("jsonl_record_uuid")
        if (event.get("kind") != "ASSIST_TEXT" or raw.get("is_sidechain")
                or not isinstance(transcript, str) or not transcript
                or not isinstance(record, str) or not record
                or not (raw.get("transport") == "claude-jsonl" and raw.get("stop_reason") == "end_turn"
                        or raw.get("transport") == "codex-rollout" and raw.get("phase") == "final_answer")):
            return
        host, _, name = source_stream_id.partition(":")
        source = conn.execute(
            "SELECT s.created_at FROM sessions s JOIN v2_session_generations g "
            "ON g.host=s.host AND g.session_name=s.session_name "
            "WHERE s.host=? AND s.session_name=? AND s.status='open' AND g.generation=?",
            (host, name, generation)).fetchone()
        if source is None:
            return
        # Preserve the mirror's conservative legacy/commentary boundary: an
        # unclassified older assistant row must not lend its input to this turn.
        boundary = self._assistant_turn_boundary_conn(conn, source_stream_id, source["created_at"],
                                                      event_id, transcript, record)
        from tell_proof import delivery_wire, turn_input_origin, operator_dispatch
        for candidate in self._assistant_turn_inputs_conn(conn, source_stream_id, source["created_at"],
                                                          event_id, transcript,
                                                          boundary["event_id"] if boundary else 0):
            item = json.loads(candidate["event_json"])
            wire = delivery_wire(item)
            if not str(wire or "").strip():
                continue
            origin = turn_input_origin(conn, item, candidate["event_id"])
            if origin["kind"] in {"peer", "service"} and origin["verified"]:
                continue
            if origin["kind"] != "operator":
                return
            dispatch = operator_dispatch(conn, source_stream_id, origin.get("front_desk_trigger") or wire, generation)
            if dispatch is None:
                return
            route = conn.execute(
                "SELECT * FROM v2_assistant_composite_routes WHERE stream_id=? AND dispatch_id=? "
                "AND routing_state='resolved' AND delivery_state='landed'",
                (composite_stream_id, dispatch["dispatch_id"])).fetchone()
            if route is None:
                return
            payload = json.loads(route["route_json"] or "{}")
            if payload.get("desk_dispatch") or payload.get("turn_reply") == "returned":
                return
            if payload.get("turn_reply") == "held":
                continue
            dispatch_id = route["dispatch_id"]
            notice_id = "dispatch_no_reply:" + dispatch_id
            if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (notice_id,)).fetchone():
                return
            from store_routing import _member_answered_conn
            if _member_answered_conn(conn, composite_stream_id, route["input_identity"]):
                return
            from outbound_notices import ensure_notice_marker
            from store_routing import _insert_outbound_notice_conn, direct_reply_commands
            ack, final = direct_reply_commands(route)
            if self._assistant_mirror_binding[composite_stream_id][4] == primary_assistant_name():
                final += self.no_reply_final_suffix
            body = (f"No reply was published for dispatch {dispatch_id}.\n"
                    f"Message: {str(route['body'] or '')[:80]}\nAcknowledgment: {ack}\nFinal: {final}")
            from store_routing import _requires_classification_conn, pending_replies_command
            if (self._assistant_mirror_binding[composite_stream_id][4] == primary_assistant_name()
                    and _requires_classification_conn(conn, route)):
                body = (f"No reply was published for dispatch {dispatch_id}. Recover pending replies now.\n"
                        + pending_replies_command(composite_stream_id, dispatch_id))
            _insert_outbound_notice_conn(conn, notice_id=notice_id, kind="dispatch_no_reply",
                                         dedupe_key=notice_id, recipient_stream_id=source_stream_id,
                                         tell_id=notice_id, body=ensure_notice_marker(notice_id, body))
            return

    def _mirror_source_event_for_binding(
        self, conn: sqlite3.Connection, binding: tuple[str, str, str, bool, str], *,
        source_stream_id: str, source_event: dict[str, Any], source_event_id: int,
        recorded_at: float,
    ) -> tuple[int, str] | None:
        """Project an admitted source event in its ingest transaction only; return the mirror's fate."""
        effective = self._effective_mirror_source_conn(conn, binding)
        if effective is None:
            return
        effective_source_stream_id, source_generation, _source_binding = effective
        if source_stream_id != effective_source_stream_id:
            return
        if self._strict_publication_state_conn(conn, binding[0])["enabled"]:
            self._notice_unanswered_turn_conn(conn, binding[0], source_stream_id,
                                               source_generation, source_event, source_event_id)
            return
        # Automatic prose has no explicit thread destination or publication key.
        if binding[4] == primary_assistant_name():
            cutoff = conn.execute("SELECT v FROM kv WHERE k='thread.legacy.cutoff'").fetchone()
            if cutoff and cutoff[0] == "on":
                return
        if not self._assistant_mirror_state_conn(conn, binding[0])["enabled"]:
            return
        if source_event.get("kind") != "ASSIST_TEXT" or source_event.get("attachments"):
            return
        body = source_event.get("text")
        if not isinstance(body, str) or not body.strip() or re.fullmatch(r"[❯›⏺•●◦]", body.strip()):
            return
        host, separator, name = source_stream_id.partition(":")
        if not separator:
            return
        source = conn.execute(
            "SELECT s.status,s.created_at,g.generation FROM sessions s "
            "JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name "
            "WHERE s.host=? AND s.session_name=?", (host, name),
        ).fetchone()
        if source is None or source["status"] != "open" or source["generation"] != source_generation:
            return
        raw = source_event.get("raw")
        raw = raw if isinstance(raw, dict) else {}
        if raw.get("is_sidechain"):
            return
        trigger = self._assistant_mirror_trigger_conn(
            conn, composite_stream_id=binding[0], source_stream_id=source_stream_id,
            source_generation=source_generation, session_created_at=source["created_at"],
            source_event_id=source_event_id, transcript=raw.get("source_session_identity"),
        )
        if trigger == "unknown":
            log.info("assistant_mirror_unknown_trigger source_stream_id=%s source_event_id=%s mirror_action=suppressed",
                     source_stream_id, source_event_id,
                     extra={"subsystem": "assistant_mirror",
                            "bug_ref": "spec_pentacle__fd_peer_turn_mirror_leak_2026_11"})
        if trigger != "operator":
            return
        composite_host, _, composite_name = binding[0].partition(":")
        composite = conn.execute(
            "SELECT created_at FROM sessions WHERE host=? AND session_name=? "
            "AND status='open' AND provider='composite'", (composite_host, composite_name),
        ).fetchone()
        if composite is None:
            raise ValueError("assistant_mirror_projection_unavailable")
        transcript = raw.get("source_session_identity")
        record = raw.get("jsonl_record_uuid")
        structured_final = bool(isinstance(transcript, str) and transcript
                               and isinstance(record, str) and record
                               and not raw.get("is_sidechain") and (
            raw.get("transport") == "claude-jsonl" and raw.get("stop_reason") == "end_turn"
            or raw.get("transport") == "codex-rollout" and raw.get("phase") == "final_answer"
        ))
        boundary = None
        if structured_final:
            # Ingest order belongs to the source transcript; canonical publication
            # can precede even its USER row. A sibling block in this same provider
            # record is not a previous turn. Unknown legacy assistant rows fence
            # the search too, preventing old dispatches crossing a metadata upgrade.
            boundary = self._assistant_turn_boundary_conn(conn, source_stream_id, source["created_at"],
                                                          source_event_id, transcript, record)
            fate = self._project_dispatch_turn_final_conn(
                conn, binding[0], composite_created_at=composite["created_at"],
                source_stream_id=source_stream_id, source_generation=source_generation,
                session_created_at=source["created_at"], transcript=transcript,
                window_start=boundary["event_id"] if boundary else 0,
                source_event=source_event, source_event_id=source_event_id,
                body=body, recorded_at=recorded_at,
            )
            if fate is not None:
                return fate
        # A direct intent is durable before any provider input. Suppress through
        # all ambiguous delivery states, including a held receipt, until the
        # matching final publication or a proven no-submit failure. A landed,
        # unpublished dispatch's own turn final was projected above.
        from store_routing import DISPATCH_PENDING
        open_route = conn.execute(
            "SELECT 1 FROM v2_assistant_composite_routes r "
            "WHERE r.stream_id=? AND r.routing_state='resolved' "
            "AND r.route_target=? AND r.route_target_generation=? "
            "AND r.dispatch_id IS NOT NULL "
            "AND r.delivery_state IN ('intent','committed_pending','uncertain','landed') "
            "AND json_extract(r.route_json,'$.admission_mode')='direct_primary' "
            f"AND {DISPATCH_PENDING} "
            "LIMIT 1", (binding[0], source_stream_id, source_generation),
        ).fetchone()
        if open_route is not None:
            return
        if structured_final:
            published_turn = conn.execute(
                "SELECT r.dispatch_id FROM v2_assistant_composite_routes r "
                "JOIN v2_assistant_composite_publications p "
                "ON p.stream_id=r.stream_id AND p.dispatch_id=r.dispatch_id "
                "JOIN session_event_tail u ON u.stream_id=r.route_target "
                "AND json_extract(u.event_json,'$.text')="
                "json_extract(r.route_json,'$.direct_envelope.wire_body') "
                "WHERE r.stream_id=? AND r.route_target=? AND r.route_target_generation=? "
                "AND r.routing_state='resolved' "
                "AND json_extract(r.route_json,'$.admission_mode')='direct_primary' "
                "AND p.publish_kind='prose' "
                "AND json_extract(p.canonical_payload_json,'$.response_state')='final' "
                "AND u.session_created_at=? AND u.event_id>? AND u.event_id<? "
                "AND json_extract(u.event_json,'$.kind')='USER' "
                "AND json_extract(u.event_json,'$.raw.source_session_identity')=? "
                "AND COALESCE(json_extract(u.event_json,'$.raw.is_sidechain'),0)=0 LIMIT 1",
                (binding[0], source_stream_id, source_generation, source["created_at"],
                 boundary["event_id"] if boundary else 0, source_event_id, transcript),
            ).fetchone()
            if published_turn is not None:
                log.info(
                    "assistant mirror skipped published turn source_event_id=%s dispatch_id=%s",
                    source_event_id, published_turn["dispatch_id"],
                    extra={"subsystem": "assistant_mirror",
                           "bug_ref": "assistant_reply_dedup"},
                )
                return
            proactive = self._proactive_turn_publication_conn(
                conn, binding[0], source_stream_id=source_stream_id,
                source_generation=source_generation, session_created_at=source["created_at"],
                transcript=transcript, boundary=boundary, source_event_id=source_event_id,
            )
            if proactive is not None:
                log.info(
                    "assistant mirror skipped proactive-published turn source_event_id=%s "
                    "publication_key=%s",
                    source_event_id, proactive,
                    extra={"subsystem": "assistant_mirror",
                           "bug_ref": "spec_pentacle__assistant_duplicate_reply_sources_2026_10"},
                )
                return
        # Keep the old fallback for unclassified events only. A known ordinary
        # final must remain visible even when its text equals a recent publication.
        recent = None if structured_final else conn.execute(
            "SELECT p.created_at FROM v2_assistant_composite_publications p "
            "JOIN v2_assistant_composite_routes r ON r.dispatch_id=p.dispatch_id "
            "WHERE p.stream_id=? AND p.publish_kind='prose' "
            "AND r.route_target=? AND r.route_target_generation=? "
            "AND json_extract(p.canonical_payload_json,'$.response_state')='final' "
            "AND json_extract(p.canonical_payload_json,'$.message')=? "
            "ORDER BY p.event_id DESC LIMIT 1",
            (binding[0], source_stream_id, source_generation, body),
        ).fetchone()
        if recent is not None:
            published_at = datetime.fromisoformat(str(recent["created_at"]).replace("Z", "+00:00")).timestamp()
            if 0 <= recorded_at - published_at < 120:
                return
        # A restart re-ingests the source transcript and mints a NEW
        # source_event_id for an already-mirrored turn, defeating the
        # "mirror:<source_event_id>" key dedup. Skip a source event that is both
        # OLDER than the newest source turn already mirrored for this
        # binding+source+generation and arriving LATE (a replay is hours old; a
        # live turn is ingested within seconds, so a small clock step or
        # out-of-order delivery never drops it). The latest turn itself stays
        # inside the append-layer identity-dedup window. The watermark is read
        # from the durable publication payload, so it survives both the restart
        # and retention pruning of the composite event tail. Accepted limit: if
        # source timestamps fall five minutes or more behind the daemon clock
        # and behind the prior watermark (a backward provider clock step, with
        # or without daemon downtime), EVERY such turn is skipped until source
        # time passes the watermark again.
        source_ts = source_event.get("timestamp")
        src_epoch = _iso_epoch(source_ts)
        if src_epoch is not None and recorded_at - src_epoch >= _MIRROR_REPLAY_MIN_AGE_S:
            # Compare instants, not text: providers may write offsets or mixed precision.
            mirrored = [_iso_epoch(row[0]) for row in conn.execute(
                "SELECT DISTINCT json_extract(canonical_payload_json,'$.mirrored_from.event_ts') "
                "FROM v2_assistant_composite_publications "
                "WHERE stream_id=? AND publish_kind='status' AND dispatch_id='' "
                "AND json_extract(canonical_payload_json,'$.mirrored_from.stream_id')=? "
                "AND json_extract(canonical_payload_json,'$.mirrored_from.generation')=?",
                (binding[0], source_stream_id, source_generation),
            )]
            watermark = max((epoch for epoch in mirrored if epoch is not None), default=None)
            if watermark is not None and src_epoch < watermark:
                log.info(
                    "assistant mirror skipped stale re-ingest source_event_id=%s event_ts=%s watermark=%s",
                    source_event_id, source_ts, watermark,
                    extra={"subsystem": "assistant_mirror",
                           "bug_ref": "pentacle__assistant_mirror_restart_reingest_2026_10"},
                )
                return
        origin = {"stream_id": source_stream_id, "generation": source_generation,
                  "event_id": source_event_id, "event_ts": source_event.get("timestamp")}
        publication_key = f"mirror:{source_event_id}"
        canonical_payload = {
            "composite_stream_id": binding[0], "dispatch_id": "",
            "reply_to_message_id": None, "reply_to_question_id": None,
            "publish_kind": "status", "message": body,
            "attachment_ids": [], "evidence_refs": [], "mirrored_from": origin,
        }
        canonical_json = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        event = {
            "stream_id": binding[0], "provider": "composite", "kind": "ASSIST_TEXT",
            "text": body, "message_id": "publication:" + publication_key,
            "reply_to_message_id": None, "reply_to_question_id": None,
            "publish_kind": "status", "attachments": [],
            "timestamp": source_event.get("timestamp"),
            "raw": {"assistant_composite": True, "publish_kind": "status",
                    "dispatch_id": "", "mirrored_from": origin,
                    "attachment_ids": [], "evidence_refs": []},
        }
        event_json = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        cur = conn.execute(
            "INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,"
            "event_ts,recorded_at,identity) VALUES (?,?,?,?,?,?,?)",
            (binding[0], composite["created_at"], hashlib.sha256(event_json.encode()).hexdigest(),
             event_json, source_event.get("timestamp"), recorded_at,
             "assistant-mirror:" + publication_key),
        )
        conn.execute(
            "INSERT INTO v2_assistant_composite_publications(publication_key,stream_id,payload_digest,"
            "canonical_payload_json,dispatch_id,reply_to_message_id,reply_to_question_id,publish_kind,"
            "attachment_ids_json,evidence_refs_json,event_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (publication_key, binding[0], hashlib.sha256(canonical_json.encode()).hexdigest(),
             canonical_json, "", None, None, "status", "[]", "[]", int(cur.lastrowid),
             _routing_iso_now()),
        )
        log.info(
            "assistant mirror committed source_event_id=%s canonical_event_id=%s",
            source_event_id, int(cur.lastrowid),
            extra={"subsystem": "assistant_mirror",
                   "bug_ref": "assistant_chat_prose_mirror"},
        )
        return int(cur.lastrowid), binding[0]

    async def assistant_mirror_event_for_source(self, source_event_id: int) -> dict[str, Any] | None:
        """Return the committed canonical row for a source whose mirror fate is unknown."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return self._mirror_event_for_source_conn(conn, source_event_id)
        return await self.read_feature(_op)

    async def assistant_mirror_event(self, event_id: int) -> dict[str, Any] | None:
        """Return the committed canonical row an append's mirror fate names."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT event_json FROM session_event_tail WHERE event_id=?", (event_id,)).fetchone()
            return None if row is None else dict(json.loads(row["event_json"])) | {"daemon_seq": event_id}
        return await self.read_feature(_op)

    @staticmethod
    def _mirror_event_for_source_conn(conn: sqlite3.Connection, source_event_id: int) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT t.event_id,t.event_json FROM v2_assistant_composite_publications p "
            "JOIN session_event_tail t ON t.event_id=p.event_id "
            "WHERE p.publication_key=? AND p.publish_kind='status' AND p.dispatch_id=''",
            (f"mirror:{source_event_id}",),
        ).fetchone()
        if row is None:
            # A dispatch turn final is keyed by its dispatch, so resolve it by origin.
            row = conn.execute(
                "SELECT t.event_id,t.event_json FROM v2_assistant_composite_publications p "
                "JOIN session_event_tail t ON t.event_id=p.event_id "
                "WHERE p.publication_key LIKE 'turnfinal:%' AND p.publish_kind='status' "
                "AND json_extract(p.canonical_payload_json,'$.mirrored_from.event_id')=?",
                (source_event_id,),
            ).fetchone()
        if row is None:
            return None
        return dict(json.loads(row["event_json"])) | {"daemon_seq": int(row["event_id"])}

    # -- event.push target pin ------------------------------------------------

    @staticmethod
    def _require_full_git_sha(value: object, *, label: str) -> str:
        if not isinstance(value, str) or _FULL_GIT_SHA.fullmatch(value) is None:
            raise ValueError(f"{label} must be an exact 40-character hexadecimal git SHA")
        return value

    @staticmethod
    def _invalidate_satellite_runtime(conn, previous_target=None, new_target=None):
        # Keep diagnostic fields on a reboot or pin change. Removing the
        # generation also prevents an older in-flight completion from publishing.
        # Carry each row's known debt first, in this same transaction.
        for key, raw in conn.execute("SELECT k, v FROM kv WHERE k GLOB 'event_push.runtime.*'").fetchall():
            carry_satellite_obligation(conn, key[len("event_push.runtime."):], raw,
                                       None if new_target is None else (previous_target, new_target))
        conn.execute("""
            UPDATE kv SET v=json_remove(json_set(v, '$.admitted', json('false')), '$.observation_generation')
            WHERE k GLOB 'event_push.runtime.*' AND json_valid(v)
              AND (? IS NULL OR json_extract(v, '$.sha')=?)
        """, (previous_target, previous_target))

    async def stage_event_push_target_sha(self, target_sha: str) -> str | None:
        """Durably record the current pin, stage ``target_sha``, then read it back.

        This is the sole manual deploy-window writer for ``event_push.target_sha``.
        It deliberately has no deploy/restart behavior: the Nexus-serialized window
        owns invocation and rollback timing.  An empty/missing old pin is recorded
        as an empty string, which preserves the reader's existing no-pin semantics.
        """
        target = self._require_full_git_sha(target_sha, label="target_sha")
        previous = await self.get(EVENT_PUSH_TARGET_SHA_KEY)
        if previous == target:
            # Resume observation without destroying the original rollback pin.
            captured = await self.get(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY)
            return captured or None
        if previous:
            self._require_full_git_sha(previous, label="existing event.push target")

        # Persist this before changing the live key.  Calls share this Store's
        # serialized queue; the external deploy window supplies cross-process
        # serialization with the daemon's single store owner.
        await self.put(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, previous or "")
        await self.put(EVENT_PUSH_TARGET_SHA_KEY, target)
        readback = await self.get(EVENT_PUSH_TARGET_SHA_KEY)
        if readback != target:
            raise RuntimeError(
                "event.push target pin readback mismatch after stage: "
                f"expected {target}, got {readback!r}"
            )
        return previous

    async def rollback_event_push_target_sha(self) -> str | None:
        """Restore the preceding pin captured by :meth:`stage_event_push_target_sha`."""
        previous = await self.get(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY)
        if previous is None:
            raise RuntimeError("no captured previous event.push target pin to restore")
        if previous:
            self._require_full_git_sha(previous, label="captured previous event.push target")

        await self.put(EVENT_PUSH_TARGET_SHA_KEY, previous)
        readback = await self.get(EVENT_PUSH_TARGET_SHA_KEY)
        if readback != previous:
            raise RuntimeError(
                "event.push target pin readback mismatch after rollback: "
                f"expected {previous!r}, got {readback!r}"
            )
        return previous or None

    # -- sessions table ----------------------------------------------------

    async def open_session(
        self, host: str, session_name: str, *, spawn_request_id: str | None = None, **fields: Any,
    ) -> dict[str, Any] | None:
        """Insert (or re-open) a session row. Returns the stored row."""
        fields = _normalize_session_fields(fields)
        generation = str(fields.pop("session_generation", "") or uuid.uuid4().hex)
        cols = self._known(fields)
        cols.pop("commissioner_stream_id", None)
        cols.pop("commissioner_generation", None)
        cols.setdefault("visibility", "default")
        cols.setdefault("created_at", iso_now())
        cols["status"] = "open"
        cols["closed_at"] = None

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            host_transfer.preparation_may_open(conn, f'{host}:{session_name}')
            if conn.execute(
                "SELECT 1 FROM v2_deferred_reap WHERE stream_id=? AND done_at IS NULL",
                (f"{host}:{session_name}",),
            ).fetchone():
                # Includes exhausted intents: automatic adoption must never
                # undo the operator's close, even after retries stop.
                return None
            commissioner = None
            if spawn_request_id is not None:
                reservation = _spawn_reservation(conn, host, session_name, spawn_request_id)
                if reservation is None:
                    return None
                intent = json.loads(reservation.get("payload") or "{}")
                expected = (intent.get("open_fields") or {}).get("session_generation")
                commissioner = reservation["commissioner_stream_id"]
                if expected and expected != generation:
                    return None
                observer = cols.get("observer_binding")
                if isinstance(observer, dict):
                    cols["observer_binding"] = {
                        "executable": observer.get("executable", ""),
                        "pane_pid": str(reservation.get("pane_pid") or ""),
                        "pane_started_at": str(reservation.get("pane_started_at") or ""),
                        "generation": generation,
                        **({"birth": intent["pane_birth"]} if "pane_birth" in intent else {}),
                        **({"cursor": dict(observer["cursor"])} if cols.get("provider") == "cursor"
                           and isinstance(observer.get("cursor"), dict) else {}),
                    }
            stream_id = f"{host}:{session_name}"
            existing = conn.execute(
                "SELECT status, jsonl_path, created_at, observer_binding FROM sessions WHERE host=? AND session_name=?",
                (host, session_name),
            ).fetchone()
            prior_generation = conn.execute(
                "SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?",
                (host, session_name),
            ).fetchone()
            generation_changed = (
                prior_generation is None
                or str(prior_generation[0] or "") != generation
            )
            if not generation_changed and {"objective", "objective_source"}.intersection(cols):
                prior_objective = conn.execute("SELECT objective,objective_source FROM sessions WHERE host=? AND session_name=?", (host, session_name)).fetchone()
                if prior_objective and any(key in cols and prior_objective[index] != cols[key]
                                           for index, key in enumerate(("objective", "objective_source"))):
                    raise ValueError("objective and objective_source are immutable within a session generation")
            if not generation_changed and "account_binding" in cols:
                prior_account = conn.execute("SELECT account_binding FROM sessions WHERE host=? AND session_name=?", (host, session_name)).fetchone()
                if prior_account and prior_account[0] != _enc("account_binding", cols["account_binding"]):
                    raise ValueError("account_binding is immutable within a session generation")
            if generation_changed or existing is None or existing["status"] == "closed":
                cols["commissioner_stream_id"] = (
                    commissioner if commissioner is not None else cols.get("parent_stream_id") or ""
                )
                cols["commissioner_generation"] = generation
            if generation_changed:
                observer = cols.get("observer_binding")
                if isinstance(observer, dict):
                    cols["observer_binding"] = {
                        key: observer.get(key, "")
                        for key in ("executable", "pane_pid", "pane_started_at")
                    } | {"generation": generation} | (
                        {"birth": observer["birth"]} if "birth" in observer else {}) | (
                        {"cursor": dict(observer["cursor"])} if cols.get("provider") == "cursor"
                        and isinstance(observer.get("cursor"), dict) else {})
                    cols["observer_binding"]["pane_pid"] = str(
                        cols["observer_binding"].get("pane_pid") or cols.get("pane_pid") or "")
                else:
                    cols["observer_binding"] = None
            reopened = existing is not None and str(existing[0] or "") == "closed"
            if reopened:
                # A host/session name is reusable, but a routing quarantine is
                # bound to the prior lifecycle. Retire its active delivery state
                # before the caller seeds the new row.
                stamp = _routing_iso_now()
                conn.execute(
                    """UPDATE v2_outbound_notices
                       SET terminal_at=?, last_error=?
                       WHERE source_stream_id=? AND kind='routing_integrity'
                         AND terminal_at IS NULL""",
                    (stamp, "session_reopened", stream_id),
                )
                # A session restored without a new start is the same agent, so its stop stays.
                conn.execute(
                    "DELETE FROM v2_routing_integrity WHERE stream_id=?"
                    + ("" if spawn_request_id is not None else " AND (stop_cause IS NULL OR lifted_at IS NOT NULL)"),
                    (stream_id,),
                )
                # Post-hoc role provenance is bound to the prior lifecycle too:
                # drop it so a reused name reopened as a fresh spawn derives its
                # role_source (spawn/handoff) instead of inheriting a stale
                # `role_set` marker from the closed generation.
                conn.execute(
                    "DELETE FROM v2_session_role WHERE host=? AND session_name=?",
                    (host, session_name),
                )
                # `created_at` is v2's existing durable lifecycle generation.
                # Always mint it on a closed-name reopen, even if a stale row
                # was forwarded as input, so late observations from the prior
                # worker cannot pass the generation CAS.
                cols["created_at"] = stamp
                reopen_defaults = {
                    "objective": None,
                    "objective_source": None,
                    "parent_stream_id": None,
                    "role": None,
                    "phase": None,
                    "handoff_from_stream_id": None,
                    "spec_id": None,
                    "spec_resolution": None,
                    "offline_since_ts": None,
                    "self_close_on_completion": 0,
                    "no_watch": 0,
                    "submit_key_generation": None,
                    "token_hash": None,
                    "token_hash_version": None,
                    "harness_run_id": None,
                    "opened_by_host_id": None,
                    "jsonl_path": None,
                    "observer_binding": None,
                    "account_binding": None,
                    "claude_session_id": None,
                    "claude_session_lineage": None,
                    "spec_ids": None,
                    "presumed_dead_at": None,
                    "status_card": None,
                    "context_tokens": None,
                    "model_context_window": None,
                    "context_updated_at": None,
                    "context_level": None,
                    "pane_pid": None,
                    "pane_status": "pane_unknown",
                    "requested_model": None,
                    "requested_effort": None,
                    "effective_model": None,
                    "effective_effort": None,
                    "routing_integrity": None,
                    "routing_integrity_reason": None,
                    "routing_integrity_updated_at": None,
                    "provider": None,
                    "presumed_dead_fired_at": None,
                    "qualified_spec_ids": None,
                    "spec_binding_provenance": None,
                    "assigned_spec_id": None,
                    "title": None,
                    "dead_open_closed_at": None,
                    # A fresh generation has not closed; never inherit a close class.
                    "close_kind": None,
                    "bootstrap_state": None,
                }
                for name, default in reopen_defaults.items():
                    if name not in cols:
                        cols[name] = default
                # These read-model fields are daemon-owned and must never be
                # accepted from a caller forwarding a closed row. A new spawn
                # seeds effective_* explicitly; jsonl_path is intentionally
                # preserved when the new lifecycle supplies one.
                cols["routing_integrity"] = None
                cols["routing_integrity_reason"] = None
                cols["routing_integrity_updated_at"] = None
                if cols["provider"] == "cursor":
                    _carry_cursor_chat(conn, stream_id, existing, cols)
            names = ["host", "session_name", *cols]
            values = [host, session_name, *(_enc(k, v) for k, v in cols.items())]
            updates = ", ".join(f"{k}=excluded.{k}" for k in cols)
            conn.execute(
                f"INSERT INTO sessions ({','.join(names)}) VALUES ({','.join('?' * len(names))}) "
                f"ON CONFLICT(host, session_name) DO UPDATE SET {updates}",
                values,
            )
            conn.execute(
                "INSERT INTO v2_session_generations (host, session_name, generation) "
                "VALUES (?,?,?) ON CONFLICT(host, session_name) DO UPDATE SET generation=excluded.generation",
                (host, session_name, generation),
            )
            # Per-generation usage history (AC10): the row survives a
            # same-name reopen that overwrites `sessions` and the generation key.
            opened = conn.execute(
                "SELECT pane_pid, provider FROM sessions WHERE host=? AND session_name=?",
                (host, session_name),
            ).fetchone()
            store_usage.history_open_conn(
                conn, host, session_name, generation,
                pane_pid=opened["pane_pid"], provider=opened["provider"],
            )
            store_usage.history_fill_conn(
                conn, host, session_name, pane_pid=opened["pane_pid"], provider=opened["provider"],
            )
            # A restart may still show a stale live pane. Only the binding transaction proves that succession.
            if (generation_changed and cols.get("handoff_from_stream_id")
                    and not (spawn_request_id is not None and intent.get("assistant_restart"))):
                predecessor = str(cols["handoff_from_stream_id"])
                source_host, separator, source_name = predecessor.partition(":")
                if separator and predecessor != stream_id:
                    source = conn.execute(
                        "SELECT g.generation FROM sessions s "
                        "JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name "
                        "WHERE s.host=? AND s.session_name=? AND s.status='open' "
                        "AND s.closed_at IS NULL AND s.pane_status='pane_alive'",
                        (source_host, source_name),
                    ).fetchone()
                    if source and source["generation"]:
                        conn.execute(
                            "INSERT OR IGNORE INTO v2_assistant_direct_handoff_proofs "
                            "(successor_stream_id,successor_generation,predecessor_stream_id,"
                            "predecessor_generation,created_at) VALUES (?,?,?,?,?)",
                            (stream_id, generation, predecessor, source["generation"], iso_now()),
                        )
            if spawn_request_id is not None:
                reservation = _spawn_reservation(conn, host, session_name, spawn_request_id)
                intent = json.loads(reservation.get("payload") or "{}")
                if "exchange_binding" not in intent:
                    intent["exchange_binding"] = store_exchange.direct_pair(conn, cols.get("parent_stream_id"), stream_id)
                    conn.execute("UPDATE v2_stream_reservations SET payload=? WHERE host=? AND session_name=?", (json.dumps(intent), host, session_name))
            if generation_changed:
                # A new lifecycle must not inherit either kind's cooldown or
                # stale basis from the predecessor.  This delete is inside the
                # same store transaction as the open + generation update, so a
                # crash cannot expose a successor with predecessor nudge state.
                conn.execute(
                    "DELETE FROM v2_nudge_state WHERE stream_id=?",
                    (stream_id,),
                )
            try:
                from work_report_freshness import assignment_changed_conn
                assignment_changed_conn(conn, stream_id, time.time())
                lifecycle_watch_conn(conn, time.time())
                install_default_conn(conn, f"{host}:{session_name}", time.time())
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            return _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())

        lifecycle_lock = self.routing_integrity_lifecycle_lock(f"{host}:{session_name}")
        async with lifecycle_lock:
            stream_id = f"{host}:{session_name}"
            return await self.agents.change(stream_id, self.submit(
                lambda conn: (_op(conn), agent_stop.current(conn, stream_id))), self.agents.opened)

    async def update_session(
        self,
        host: str,
        session_name: str,
        *,
        expected_generation: str | None = None,
        expected_spec_source: dict[str, Any] | None = None,
        attendance_gate: str | None = None,
        attendance_available: bool = True,
        attendance_admission: tuple[str, str] | None = None,
        transfer_child_watch_custody: bool = False,
        defer_child_watch_notices: bool = False,
        role_provenance: tuple[str, str | None, str | None] | None = None,
        authority_holder: tuple[str, str | None] | None = None,
        write_check: Callable[[sqlite3.Connection], None] | None = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """Patch named columns on one row. Returns the row, or None if absent.

        `role_provenance` writes the role source in the same transaction;
        `authority_holder` refuses unless that seat still holds lifecycle authority;
        `write_check` may refuse by raising, inside the same transaction as the write."""
        if {"objective", "objective_source", "account_binding"}.intersection(fields):
            raise ValueError("objective, objective_source and account_binding are immutable within a session generation")
        fields = _normalize_session_fields(fields)
        cols = self._known(fields)
        if not cols:
            row = await self.fetch_session(host, session_name)
            if (
                expected_generation is not None
                and isinstance(row, dict)
                and str(row.get("created_at") or "") != expected_generation
            ):
                return None
            return row
        if attendance_gate:
            from sessions import LEAD_CLOSE_REFRESH_TIMEOUT_S
            attendance_deadline = time.monotonic() + LEAD_CLOSE_REFRESH_TIMEOUT_S
        closing = str(cols.get("status") or "") == "closed"

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            if authority_holder is not None and not lifecycle_authority.holder_is(conn, *authority_holder):
                raise lifecycle_authority.AuthorityError("role_authority_denied")
            if expected_spec_source is not None:
                current = _session_for_stream_conn(conn, f"{host}:{session_name}")
                if spec_binding_source(current) != expected_spec_source:
                    raise SpecInputsUnavailable("spec_inputs_changed")
            if write_check is not None:
                write_check(conn)
            if expected_generation is not None:
                current = conn.execute(
                    "SELECT created_at FROM sessions WHERE host=? AND session_name=?",
                    (host, session_name),
                ).fetchone()
                if current is None or str(current[0] or "") != expected_generation:
                    conn.commit()
                    return None
            if attendance_gate:
                from work_attendance import departure_conn
                current = _session_for_stream_conn(conn, f"{host}:{session_name}")
                if current:
                    if attendance_gate in {"assign", "unassign", "detach"}:
                        from work_attendance import require_analysis_custody
                        require_analysis_custody(conn, current, {**current, **cols})
                    if attendance_admission:
                        from work_item_admission import require_working_assignment_conn
                        require_working_assignment_conn(conn, current, cols, *attendance_admission)
                    departure_conn(conn, f"{host}:{session_name}", current["session_generation"],
                                   cols, attendance_gate, observation_available=attendance_available, deadline=attendance_deadline)
            custody_child = _session_for_stream_conn(conn, f"{host}:{session_name}") if transfer_child_watch_custody else None
            assign = ", ".join(f"{k}=?" for k in cols)
            try:
                cur = conn.execute(
                    f"UPDATE sessions SET {assign} WHERE host=? AND session_name=?",
                    [*(_enc(k, v) for k, v in cols.items()), host, session_name],
                )
            except sqlite3.IntegrityError:
                # A delivery fence refusal must not leak an open transaction to the next receipt.
                conn.rollback()
                raise
            if cur.rowcount == 0:
                conn.commit()
                return None
            if role_provenance is not None:
                self._write_role_source(conn, host, session_name, *role_provenance)
            if {"assigned_spec_id", "spec_ids", "spec_id"}.intersection(cols):
                from work_report_freshness import assignment_changed_conn
                assignment_changed_conn(conn, f"{host}:{session_name}", time.time())
            if "pane_pid" in cols or "provider" in cols:
                store_usage.history_fill_conn(
                    conn, host, session_name, pane_pid=cols.get("pane_pid"), provider=cols.get("provider"),
                )
            if closing:
                store_usage.history_close_conn(conn, host, session_name)
                stream_id = f"{host}:{session_name}"
                conn.execute("DELETE FROM v2_nudge_state WHERE stream_id=?", (stream_id,))
                stamp = _routing_iso_now()
                # Closing is a lifecycle boundary. Retire active routing
                # delivery/quarantine state before a later reopen seeds a fresh row.
                conn.execute(
                    """UPDATE v2_outbound_notices
                       SET terminal_at=?, last_error=?
                       WHERE source_stream_id=? AND kind='routing_integrity'
                         AND terminal_at IS NULL""",
                    (stamp, "session_closed", stream_id),
                )
                conn.execute(
                    "DELETE FROM v2_routing_integrity WHERE stream_id=?",
                    (stream_id,),
                )
            try:
                if custody_child and custody_child.get("parent_stream_id") != cols.get("parent_stream_id"):
                    from store_watch_wake import move_watch_custody_conn, _session
                    source = _session(conn, custody_child.get("parent_stream_id"))
                    target = _session(conn, cols.get("parent_stream_id"))
                    if source and target and source["status"] == "open":
                        move_watch_custody_conn(conn, custody_child["parent_stream_id"], source["session_generation"],
                            cols["parent_stream_id"], target["session_generation"],
                            child=(f"{host}:{session_name}", custody_child["session_generation"]),
                            defer_notices=defer_child_watch_notices)
                lifecycle_watch_conn(conn, time.time())
                install_default_conn(conn, f"{host}:{session_name}", time.time())
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            return _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())

        if closing or "parent_stream_id" in cols:
            stream_id = f"{host}:{session_name}"
            lifecycle_lock = self.routing_integrity_lifecycle_lock(stream_id)
            try:
                async with lifecycle_lock:
                    result = await self.submit(_op)
            finally:
                self._retire_routing_integrity_lifecycle_lock(stream_id)
            return result
        if expected_spec_source is not None:
            return await self._submit_spec_commit(_op)
        return await self.submit(_op)

    async def update_context(
        self, host: str, session_name: str, *, expected_generation: str,
        context_tokens: int, model_context_window: int,
        context_level: str, context_updated_at: str, stage: list | None = None,
    ) -> dict[str, Any] | None:
        """Persist telemetry and every threshold transition in one transaction.

        The observer holds the source lifecycle lock, also used by NudgeJob.
        Recording transitions here preserves a compaction between nudge sweeps.
        The existing nudge basis holds the episode; no sessions schema changes.
        With ``stage``, append the op to run in the caller's transaction instead.
        """
        ranks = {"none": 0, "advisory": 1, "compact": 2}
        if context_level not in ranks or context_tokens < 0 or model_context_window <= 0:
            return None
        def epoch(stamp: str) -> float | None:
            try:
                dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                return dt.timestamp() if dt.utcoffset() is not None else None
            except (ValueError, TypeError, OverflowError):
                return None
        observed = epoch(context_updated_at)
        if observed is None:
            return None

        def _op(conn: sqlite3.Connection, joined: bool = False) -> dict[str, Any] | None:
            row = conn.execute("SELECT * FROM sessions WHERE host=? AND session_name=?",
                               (host, session_name)).fetchone()
            if row is None or row["status"] != "open" or row["created_at"] != expected_generation:
                return None
            prior_at = epoch(str(row["context_updated_at"] or ""))
            created_at = epoch(expected_generation)
            if (prior_at is not None and observed < prior_at
                    or created_at is not None and observed < created_at):
                return None
            sid = f"{host}:{session_name}"
            try:
                conn.execute("""UPDATE sessions SET context_tokens=?, model_context_window=?,
                             context_level=?, context_updated_at=? WHERE host=? AND session_name=?""",
                             (context_tokens, model_context_window, context_level,
                              context_updated_at, host, session_name))
                for level in ("advisory", "compact"):
                    kind = "context_" + level
                    prior = conn.execute("SELECT basis FROM v2_nudge_state WHERE stream_id=? AND kind=?",
                                         (sid, kind)).fetchone()
                    basis = json.loads(prior[0]) if prior is not None else {}
                    # A compact crossing stays in one episode through the
                    # advisory band. Only an observation below advisory, or a
                    # new generation, rearms a later crossing.
                    active = (
                        ranks[context_level] >= 1 and
                        (context_level == "compact" or basis.get("active"))
                        if level == "compact"
                        else ranks[context_level] >= 1
                    )
                    if level == "compact" and basis.get("generation") != expected_generation:
                        active = context_level == "compact"
                    if prior is None and not active:
                        continue
                    if basis.get("generation") != expected_generation or active and not basis.get("active"):
                        # A below-advisory observation starts a new crossing,
                        # but it cannot erase proof debt from possible pane
                        # input in the previous crossing. Keep that fence
                        # across same-generation rearms until its USER event
                        # is reconciled; a new generation never inherits it.
                        pending_prior = None
                        if level == "compact" and basis.get("generation") == expected_generation:
                            for key in ("attempt", "pending_prior_attempt"):
                                candidate = basis.get(key)
                                if (isinstance(candidate, dict)
                                        and candidate.get("outcome") == "pending_input"):
                                    pending_prior = candidate
                                    break
                        basis = {
                            "version": 1, "generation": expected_generation,
                            "epoch": uuid.uuid4().hex, "deliveries": {},
                            "crossing": {"observed_at": context_updated_at,
                                         "tokens": context_tokens, "window": model_context_window,
                                         "level": level},
                        }
                        if pending_prior is not None:
                            basis["pending_prior_attempt"] = pending_prior
                    basis["active"] = active
                    if level == "advisory":
                        basis.pop("superseded", None)
                    conn.execute("""INSERT INTO v2_nudge_state (stream_id,kind,last_nudged_at,basis)
                                 VALUES (?,?,0,?) ON CONFLICT(stream_id,kind)
                                 DO UPDATE SET basis=excluded.basis""",
                                 (sid, kind, json.dumps(basis, sort_keys=True)))
                if not joined:
                    conn.commit()
            except BaseException:
                if not joined:
                    conn.rollback()
                raise
            return _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())
        if stage is not None:
            stage.append(lambda conn: _op(conn, joined=True))
            return None
        return await self.submit(_op)

    async def nudge_state(self, stream_id: str, kind: str) -> dict[str, Any] | None:
        """Read one episode after acquiring its source lifecycle lock."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT * FROM v2_nudge_state WHERE stream_id=? AND kind=?",
                               (stream_id, kind)).fetchone()
            return dict(row) if row is not None else None
        return await self.submit(_op)

    async def set_session_role_source(
        self, host: str, session_name: str, *,
        role_source: str, actor: str | None, changed_at: str | None,
    ) -> None:
        """Upsert the post-hoc role provenance for one seat (`role set`)."""
        def _op(conn: sqlite3.Connection) -> None:
            self._write_role_source(conn, host, session_name, role_source, actor, changed_at)
            conn.commit()
        await self.submit(_op)

    @staticmethod
    def _write_role_source(conn, host, session_name, role_source, actor, changed_at) -> None:
        conn.execute(
            "INSERT INTO v2_session_role "
            "(host, session_name, role_source, actor, changed_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(host, session_name) DO UPDATE SET "
            "role_source=excluded.role_source, actor=excluded.actor, "
            "changed_at=excluded.changed_at",
            (host, session_name, role_source, actor, changed_at),
        )

    async def fetch_role_source(self, host: str, session_name: str) -> dict[str, Any] | None:
        """The stored role provenance for one seat, or None if never set post hoc."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT role_source, actor, changed_at FROM v2_session_role "
                "WHERE host=? AND session_name=?",
                (host, session_name),
            ).fetchone()
            return dict(row) if row is not None else None
        return await self.submit(_op)

    async def all_role_sources(self, *, advisory: bool = False) -> dict[tuple[str, str], dict[str, Any]]:
        """Every stored role provenance keyed by (host, session_name) for the
        list projection — one bulk read, never a per-row round trip."""
        def _op(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Any]]:
            return {
                (str(r["host"]), str(r["session_name"])): {
                    "role_source": r["role_source"],
                    "actor": r["actor"],
                    "changed_at": r["changed_at"],
                }
                for r in conn.execute(
                    "SELECT host, session_name, role_source, actor, changed_at "
                    "FROM v2_session_role"
                )
            }
        # Hello can use committed provenance. Keep list_sessions ordered
        # with pending writes and preserve the projection on reader overload.
        if advisory:
            try:
                return await self.read(_op)
            except StoreReadBusy:
                pass
        return await self.submit(_op)

    @staticmethod
    def _transfer_children_on_close(conn, source, generation, transfer, *, notify_desk=True):
        """Commit ownership, watches and the FD notice with the parent close."""
        from outbound_notices import ensure_notice_marker
        from store_routing import _insert_outbound_notice_conn
        from store_watch_wake import move_watch_custody_conn, prepare_inherited_watch_requests

        desk = transfer["desk"]
        target = desk["stream_id"]
        children = transfer["children"]
        for child in children:
            stream = child["stream_id"]
            identity = (stream, child["session_generation"])
            prepare_inherited_watch_requests(conn, source, generation, target, desk["session_generation"], identity)
            move_watch_custody_conn(conn, source, generation, target, desk["session_generation"], child=identity)
            moved = conn.execute(
                "UPDATE sessions SET parent_stream_id=? WHERE host=? AND session_name=? "
                "AND status='open' AND parent_stream_id=? AND EXISTS (SELECT 1 FROM v2_session_generations g "
                "WHERE g.host=sessions.host AND g.session_name=sessions.session_name AND g.generation=?)",
                (target, *stream.split(":", 1), source, child["session_generation"]))
            if moved.rowcount != 1:
                raise ValueError("child ownership changed during close")
            install_default_conn(conn, stream, time.time())
        if not notify_desk:
            return
        notice = "close-children-" + generation
        names = ", ".join(child["stream_id"] for child in children)
        body = (f"{source} closed. Its open children are now yours: {names}. "
                "Decide what to do with each seat or ask the operator for a ruling.")
        _insert_outbound_notice_conn(conn, notice_id=notice, tell_id=notice, dedupe_key=notice,
            kind="operator_close_children", recipient_stream_id=target, source_stream_id=source,
            metadata={"root_generation": desk["session_generation"]}, body=ensure_notice_marker(notice, body))

    async def mark_closed(
        self,
        host: str,
        session_name: str,
        *,
        closed_at: str,
        pane_status: str,
        expected_generation: str | None = None,
        close_kind: str | None = None,
        reason: str | None = None,
        attribution: dict[str, Any] | None = None,
        request_task: asyncio.Task | None = None,
        death_evidence: str | None = None,
    ) -> dict[str, Any] | None:
        """Close one open generation with a durable compare-and-set.

        A same-name reopen replaces the generation token while the old close
        operation may still be awaiting tmux. The token predicate makes that
        stale close a no-op instead of closing the replacement row.

        `close_kind` (spawn-admission rollback-truth spec, AC5) records the
        close origin (e.g. ``spawn_rollback`` vs a live/self/operator close) so
        a failed-boot rollback is queryably distinct from a live-session death.

        The CAS's ``status='open'`` predicate already refuses to re-close a row
        that is already closed. AC1: that drop is now AUDIBLE — a stale
        spawn-admission retry landing on an already-closed row emits one WARN
        naming the stream, generation, and dropped reason instead of returning
        None silently (the silent-drop was indistinguishable from a benign
        generation-mismatch no-op).
        """
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            transfer = (attribution or {}).get("child_transfer")
            if transfer:
                # Reserve the writer before checking the generation. Watch custody
                # must move while its source is still open; the CAS below closes it.
                conn.execute("BEGIN IMMEDIATE")
                source = f"{host}:{session_name}"
                current = _session_for_stream_conn(conn, source)
                if current and current["status"] == "open" and current["session_generation"] == expected_generation:
                    self._transfer_children_on_close(conn, source, expected_generation, transfer,
                                                     notify_desk=close_kind != "account_control")
            set_cols = "status='closed', closed_at=?, pane_status=?"
            params: list[Any] = [closed_at, pane_status]
            if close_kind is not None:
                set_cols += ", close_kind=?"
                params.append(close_kind)
            if close_kind == "operator_offline_close":
                set_cols += ", dead_open_closed_at=?"
                params.append(closed_at)
            params += [host, session_name]
            predicate = "host=? AND session_name=? AND status='open'"
            if expected_generation:
                predicate += " AND EXISTS ("
                predicate += (
                    "SELECT 1 FROM v2_session_generations g "
                    "WHERE g.host=sessions.host AND g.session_name=sessions.session_name "
                    "AND g.generation=?"
                )
                predicate += ")"
                params.append(expected_generation)
            cur = conn.execute(
                f"UPDATE sessions SET {set_cols} WHERE {predicate}",
                params,
            )
            if cur.rowcount == 0:
                # AC1: distinguish an already-closed drop (a stale/duplicate
                # spawn-admission retry trying to falsify a legitimate close)
                # from a benign generation-mismatch or absent-row no-op, and
                # make it audible so the falsification attempt is nameable in
                # the daemon log even though the CAS correctly refused it.
                existing = conn.execute(
                    "SELECT status, closed_at FROM sessions WHERE host=? AND session_name=?",
                    (host, session_name),
                ).fetchone()
                conn.commit()
                if existing is not None and str(existing[0] or "") == "closed":
                    log.warning(
                        "mark_closed dropped: row already closed "
                        "stream=%s generation=%s dropped_kind=%s dropped_reason=%s "
                        "existing_closed_at=%s (stale spawn-admission retry refused)",
                        f"{host}:{session_name}",
                        expected_generation or "(current)",
                        close_kind or "(none)",
                        reason or "(none)",
                        existing[1],
                    )
                return None
            if close_kind == "handed_off" and (attribution or {}).get("handoff_receipt"):
                handoff_receipts.mark_closed_conn(conn, attribution["handoff_receipt"],
                                                   f"{host}:{session_name}", expected_generation, closed_at)
            stream_id = f"{host}:{session_name}"
            if (attribution or {}).get("actor_kind") == "front_desk":
                # Commit custody with the generation-fenced close, never on a
                # deferred or failed termination. The writer transaction also
                # contains the close audit and rolls back with a failed close.
                if (not callable(self.front_desk_close_custody)
                        or inspect.iscoroutinefunction(self.front_desk_close_custody)):
                    raise RuntimeError("front-desk close custody hook unavailable")
                self.front_desk_close_custody(conn, stream_id, expected_generation)
            store_usage.history_close_conn(conn, host, session_name)
            release_holder_conn(conn, stream_id, time.time())
            coordination_holds.release_owner_holds_conn(conn, stream_id, expected_generation)
            store_capacity_retry.cancel(conn, stream_id, reason="close")
            if close_kind == "operator_offline_close":
                generation_row = conn.execute(
                    "SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?",
                    (host, session_name),
                ).fetchone()
                conn.execute(
                    "INSERT OR REPLACE INTO v2_deferred_reap "
                    "(stream_id,host,session_name,generation,requested_at) VALUES (?,?,?,?,?)",
                    (stream_id, host, session_name, generation_row[0], closed_at),
                )
            stamp = _routing_iso_now()
            conn.execute(
                """UPDATE v2_outbound_notices
                   SET terminal_at=?, last_error=?
                   WHERE source_stream_id=? AND kind='routing_integrity'
                     AND terminal_at IS NULL""",
                (stamp, "session_closed", stream_id),
            )
            conn.execute("DELETE FROM v2_routing_integrity WHERE stream_id=?", (stream_id,))
            conn.execute("DELETE FROM v2_nudge_state WHERE stream_id=?", (stream_id,))
            # Persist the successful request with the close's existing audit.
            audit = _close_audit_payload(host=host, session_name=session_name, close_kind=close_kind,
                                         disposition="closed", attribution=attribution, reason=reason)
            _insert_close_audit(conn, audit)
            if close_kind == "account_control" and self.account_control_closed is not None:
                row = conn.execute("SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)).fetchone()
                self.account_control_closed(conn, dict(row), expected_generation, transfer, reason)
            if audit["closed_by"] and audit["request_id"]:
                outcome = {"already_closed": False, "closed": True, "failed": False,
                           "session_generation": expected_generation,
                           "reap_status": (attribution or {}).get("reap_status", "unknown"),
                           "warnings": (attribution or {}).get("close_warnings", [])}
                conn.execute("UPDATE v2_close_audit SET result_json=? WHERE audit_id=?",
                             (json.dumps(outcome), audit["audit_id"]))
            if close_kind not in NO_EVIDENCE_CLOSE_KINDS and death_evidence in DEATH_EVIDENCE:
                bound.extend(_sweep_unproven_sends_conn(conn, host, session_name, expected_generation,
                                                        death_evidence) or ())
            with conn:
                lifecycle_watch_conn(conn, time.time())
            conn.commit()
            return _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())

        stream_id = f"{host}:{session_name}"
        bound: list[str] = []
        lifecycle_lock = self.routing_integrity_lifecycle_lock(stream_id)
        try:
            async with lifecycle_lock:
                # A shielded close can wait here after its requester disconnects.
                # Without confirmed death, cancellation still prevents enqueue;
                # once queued, the transaction and inventory follow-up must finish.
                if request_task is not None and request_task.cancelling():
                    raise asyncio.CancelledError
                def transaction(conn: sqlite3.Connection) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
                    with conn:
                        return _op(conn), agent_stop.current(conn, stream_id)
                closed = await self.agents.change(stream_id, self.submit(transaction))
        finally:
            self._retire_routing_integrity_lifecycle_lock(stream_id)
        if bound and expected_generation:
            # Sends the close's sweep skipped because ingest bound their echo:
            # callers hold the graph and lifecycle locks across this close, so
            # the follow-up is one tracked task (S2 PR 3 repair 3).
            task = asyncio.get_running_loop().create_task(
                self._settle_bound_sends_after_close(stream_id, expected_generation, bound))
            self._after_close_tasks.add(task)
            task.add_done_callback(self._after_close_tasks.discard)
        return closed

    async def _settle_bound_sends_after_close(self, target: str, generation: str, requests: list[str]) -> None:
        """Run `late_user_proof` and its off-writer archive lookup for each bound
        send, then sweep what is still pending in one short transaction. Runs as a tracked
        task with no lock held; logs and drops its own errors. A crash or
        shutdown in between leaves the sends pending on a closed seat."""
        for request in requests:
            try:
                await self.reconcile_send_receipt(
                    target, request, original_generation=generation, allow_bound_tell=True)
            except Exception as exc:  # noqa: BLE001 - the recheck below still sweeps it
                log.warning("receipt_sweep_proof_failed stream=%s error=%s", target, type(exc).__name__)

        def sweep(conn: sqlite3.Connection) -> int:
            try:
                return _sweep_after_proof_conn(conn, target, generation, requests)
            except Exception:
                conn.rollback()
                raise
        try:
            await self.submit(sweep)
        except Exception as exc:  # noqa: BLE001 - the close already committed
            log.warning("sweep_failed stream=%s error=%s", target, type(exc).__name__)

    async def mark_reconciled_dead(
        self,
        host: str,
        session_name: str,
        *,
        expected_generation: str,
        presumed_dead_at: str,
        closed_at: str,
    ) -> dict[str, Any] | None:
        """CAS the reconciler's death transition to one unreserved row generation."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            from work_attendance import (LEAD_ROLES, assigned_owners_conn, attendance_desk_conn,
                                         attendance_ids, item_seat, record_attendance_cause)
            stream_id = f"{host}:{session_name}"
            prior = _session_for_stream_conn(conn, stream_id)
            try:
                desk = attendance_desk_conn(conn)
            except ValueError:
                desk = None
            cur = conn.execute(
                "UPDATE sessions SET status='closed', closed_at=?, pane_status='pane_dead', "
                "presumed_dead_at=?, presumed_dead_fired_at=?, dead_open_closed_at=? "
                "WHERE host=? AND session_name=? AND status='open' AND EXISTS ("
                "SELECT 1 FROM v2_session_generations g "
                "WHERE g.host=sessions.host AND g.session_name=sessions.session_name "
                "AND g.generation=?) AND NOT EXISTS ("
                "SELECT 1 FROM v2_stream_reservations r "
                "WHERE r.host=sessions.host AND r.session_name=sessions.session_name "
                "AND r.expires_at >= ?)",
                (
                    closed_at, presumed_dead_at, closed_at, closed_at,
                    host, session_name, expected_generation, time.time(),
                ),
            )
            if cur.rowcount == 0:
                conn.commit()
                return None
            lost = attendance_ids(prior) if (prior and prior.get("role") in LEAD_ROLES
                                            and item_seat(prior, stream_id, desk)) else set()
            if lost:
                remaining = assigned_owners_conn(conn)
                for spec in lost:
                    if not remaining.get(spec):
                        record_attendance_cause(conn, spec, stream_id, expected_generation, prior.get("role"),
                                                "reconciler_dead", "confirmed_death")
            store_usage.history_close_conn(conn, host, session_name)
            stream_id = f"{host}:{session_name}"
            release_holder_conn(conn, stream_id, time.time())
            coordination_holds.release_owner_holds_conn(conn, stream_id, expected_generation)
            stamp = _routing_iso_now()
            conn.execute(
                """UPDATE v2_outbound_notices
                   SET terminal_at=?, last_error=?
                   WHERE source_stream_id=? AND kind='routing_integrity'
                     AND terminal_at IS NULL""",
                (stamp, "session_closed", stream_id),
            )
            # Presumed dead can be wrong. A stop survives until a close or a new start.
            conn.execute("DELETE FROM v2_routing_integrity WHERE stream_id=? "
                         "AND (stop_cause IS NULL OR lifted_at IS NOT NULL)", (stream_id,))
            conn.execute("DELETE FROM v2_nudge_state WHERE stream_id=?", (stream_id,))
            # The presumed-dead reconciler transition bypasses mark_closed but is
            # still an affirmative close — attribute it in the same transaction.
            _insert_close_audit(conn, _close_audit_payload(
                host=host, session_name=session_name, close_kind="reconciler_dead",
                disposition="presumed_dead", attribution=None,
                reason="reconciler_confirmed_dead",
            ))
            with conn:
                lifecycle_watch_conn(conn, time.time())
            conn.commit()
            return _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())

        stream_id = f"{host}:{session_name}"
        lifecycle_lock = self.routing_integrity_lifecycle_lock(stream_id)
        try:
            async with lifecycle_lock:
                return await self.submit(_op)
        finally:
            self._retire_routing_integrity_lifecycle_lock(stream_id)

    async def record_close_audit(
        self,
        *,
        host: str,
        session_name: str,
        close_kind: str | None,
        disposition: str,
        attribution: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Append one close-attribution row for a disposition that does NOT reach
        mark_closed (``deferred``/``fenced`` refusals). ``closed`` and
        ``presumed_dead`` are written in their own close transactions instead."""
        payload = _close_audit_payload(
            host=host, session_name=session_name, close_kind=close_kind,
            disposition=disposition, attribution=attribution, reason=reason,
        )

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            _insert_close_audit(conn, payload)
            conn.commit()
            return payload

        return await self.submit(_op)

    async def close_request_result(self, stream_id: str, attribution: dict | None) -> dict | None:
        actor, request = ((attribution or {}).get(key) for key in ("closed_by", "request_id"))
        if not actor or not request:
            return None
        audit = await self.latest_close_audit(stream_id, replay_key=(actor, request))
        return json.loads(audit["result_json"]) if audit else None

    async def latest_close_audit(
        self, stream_id: str, *, replay_key: tuple[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Latest close attribution, or the first successful audit for a replay key."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            if replay_key is not None:
                row = conn.execute("SELECT result_json FROM v2_close_audit WHERE stream_id=? AND closed_by=? "
                                   "AND request_id=? AND result_json IS NOT NULL ORDER BY created_at,rowid LIMIT 1",
                                   (stream_id, *replay_key)).fetchone()
                return {"result_json": row[0]} if row else None
            row = conn.execute(
                f"SELECT {_CLOSE_AUDIT_COLUMNS} FROM v2_close_audit "
                "WHERE stream_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (stream_id,),
            ).fetchone()
            if row is None:
                return None
            keys = [c.strip() for c in _CLOSE_AUDIT_COLUMNS.split(",")]
            return dict(zip(keys, row))

        return await self.submit(_op)

    async def fetch_session(self, host: str, session_name: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())

        return await self.submit(_op)

    async def sessions_for_claude_session_id(
        self, claude_session_id: str,
    ) -> list[dict[str, Any]]:
        """Return retained lifecycle rows bound to one native Claude identity.

        Closed rows are intentionally included: resume reuses their stream name
        and descriptive metadata when retention still has them. An empty result
        is not an error because the provider transcript can outlive row
        retention; the caller then uses the normal authorized spawn lifecycle.

        A row whose id once belonged to a seat without connectors says so itself.
        """
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT *, EXISTS (SELECT 1 FROM v2_no_connectors_transcripts AS known "
                "WHERE known.claude_session_id=sessions.claude_session_id) AS known_no_connectors "
                "FROM sessions WHERE claude_session_id=? "
                "ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, "
                "created_at DESC, host, session_name",
                (claude_session_id,),
            ).fetchall()
            found = [_session_row(conn, row) for row in rows]
            for row in found:
                if row.pop("known_no_connectors") and row["no_connectors"] is False:
                    row["no_connectors"] = True
            return found

        return await self.submit(_op)

    async def list_sessions(self, status: str | None = "open") -> list[dict[str, Any]]:
        """Rows by status. The hot path never calls this — `sessions.Registry`
        keeps an in-memory inventory and refreshes from here (design: the
        `list_sessions` verb is UI polling and must be O(open))."""

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if status is None:
                rows = conn.execute("SELECT * FROM sessions").fetchall()
            else:
                rows = conn.execute("SELECT * FROM sessions WHERE status=?", (status,)).fetchall()
            return [_session_row(conn, r) for r in rows]

        return await self.submit(_op)

    async def list_session_lineage(self, *, reader: bool = False) -> list[dict[str, Any]]:
        """Ownership fields for every retained session, including closed rows.

        Scope walks do not need session JSON, usage or report hydration. Keep
        table order so question scope retains the full-read API's ordering.

        Called on the order of thousands of times an hour by question/asset
        scope. The rows change only on a lineage-relevant session or generation
        mutation, tracked by the trigger-maintained `_lineage_cache_version`, so
        an unchanged version serves the cached rows instead of re-scanning every
        session. Rows and order are identical to the direct query.
        """
        def initialize(conn: sqlite3.Connection) -> None:
            if not self._lineage_ddl_ready:
                # Create the version table and its triggers on the first lineage
                # read rather than at every Store init. Idempotent (IF NOT
                # EXISTS), so a reopened DB that already has them is cheap; a
                # fresh process re-arms the flag and re-asserts them once.
                for ddl in LINEAGE_CACHE_VERSION_DDL:
                    conn.execute(ddl)
                conn.commit()
                self._lineage_ddl_ready = True

        def _op(conn: HistoryConnection) -> list[dict[str, Any]]:
            version = conn.execute(
                "SELECT version FROM _lineage_cache_version WHERE id=0").fetchone()[0]
            cache = getattr(conn, "lineage_cache", None)
            if cache is not None and cache[0] == version:
                return cache[1]
            rows = conn.execute(
                """SELECT s.host, s.session_name, s.parent_stream_id,
                          s.handoff_from_stream_id, s.visibility, g.generation
                   FROM sessions s
                   LEFT JOIN v2_session_generations g
                     ON g.host=s.host AND g.session_name=s.session_name
                   ORDER BY s.rowid"""
            ).fetchall()
            result = [{
                "stream_id": f"{row['host']}:{row['session_name']}",
                "parent_stream_id": row["parent_stream_id"],
                "handoff_from_stream_id": row["handoff_from_stream_id"],
                "visibility": row["visibility"],
                "session_generation": str(row["generation"]) if row["generation"] is not None else "",
            } for row in rows]
            conn.lineage_cache = (version, result)
            return result

        def writer_read(conn: HistoryConnection) -> list[dict[str, Any]]:
            initialize(conn)
            conn.execute("SAVEPOINT lineage_snapshot")
            try:
                return _op(conn)
            finally:
                conn.execute("RELEASE lineage_snapshot")

        if not reader or not self._shareable or host_transfer.actor_context.get() is not None:
            return await self.submit(writer_read)
        if not self._lineage_ddl_ready:
            await self.submit(initialize)
        return await self.read_feature(_op)

    # -- durable close/reap state -----------------------------------------

    async def get_deferred_reap(self, stream_id: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT * FROM v2_deferred_reap WHERE stream_id=?", (stream_id,)).fetchone()
            return dict(row) if row else None
        return await self.submit(_op)

    async def list_deferred_reaps(self) -> list[dict[str, Any]]:
        return await self.submit(lambda conn: [dict(row) for row in conn.execute(
            "SELECT * FROM v2_deferred_reap WHERE done_at IS NULL AND exhausted_at IS NULL "
            "ORDER BY requested_at, stream_id"
        )])

    async def update_deferred_reap(
        self, stream_id: str, generation: str, *, error: str | None = None,
        done: bool = False, pane_identity: dict[str, Any] | None = None,
    ) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                if pane_identity is not None:
                    conn.execute(
                        "UPDATE v2_deferred_reap SET pane_identity=? "
                        "WHERE stream_id=? AND generation=? AND done_at IS NULL",
                        (json.dumps(pane_identity, sort_keys=True), stream_id, generation),
                    )
                    return
                stamp = iso_now()
                conn.execute(
                    "UPDATE v2_deferred_reap SET attempts=attempts+1, last_error=?, done_at=?, "
                    "exhausted_at=CASE WHEN ?=0 AND attempts+1>=? THEN ? ELSE exhausted_at END "
                    "WHERE stream_id=? AND generation=? AND done_at IS NULL AND exhausted_at IS NULL",
                    (error, stamp if done else None, int(done), DEFERRED_REAP_MAX_ATTEMPTS,
                     stamp, stream_id, generation),
                )
                if done:
                    conn.execute(
                        "UPDATE sessions SET pane_status='pane_dead' WHERE host || ':' || session_name=? "
                        "AND status='closed' AND close_kind='operator_offline_close' AND EXISTS "
                        "(SELECT 1 FROM v2_session_generations g WHERE g.host=sessions.host "
                        "AND g.session_name=sessions.session_name AND g.generation=?)",
                        (stream_id, generation),
                    )
        await self.submit(_op)

    async def upsert_session_reap(
        self,
        stream_id: str,
        *,
        reap_status: str,
        survivors: list[dict[str, Any]] | None = None,
        attempts: int = 0,
        next_attempt_at: str | None = None,
        exhausted_at: str | None = None,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        if reap_status not in {"reaped", "survivors", "unknown"}:
            raise ValueError("invalid session reap status")
        survivor_json = json.dumps(_sanitize_session_reap_survivors(survivors), separators=(",", ":"))
        timestamp = updated_at or iso_now()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute(
                "INSERT INTO session_reap "
                "(stream_id,reap_status,survivors,attempts,next_attempt_at,exhausted_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(stream_id) DO UPDATE SET "
                "reap_status=excluded.reap_status,survivors=excluded.survivors,"
                "attempts=excluded.attempts,next_attempt_at=excluded.next_attempt_at,"
                "exhausted_at=excluded.exhausted_at,updated_at=excluded.updated_at",
                (stream_id, reap_status, survivor_json, int(attempts), next_attempt_at, exhausted_at, timestamp),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM session_reap WHERE stream_id=?", (stream_id,)).fetchone()
            return _session_reap_row(row)

        return await self.submit(_op)

    async def get_session_reap(self, stream_id: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return _session_reap_row(
                conn.execute("SELECT * FROM session_reap WHERE stream_id=?", (stream_id,)).fetchone()
            )

        return await self.submit(_op)

    async def list_session_reap_unreaped(
        self, *, lookback_h: int = 48, now: str | None = None
    ) -> list[dict[str, Any]]:
        """Return pending survivor rows in the bounded closed-row lookback."""
        now_value = now or iso_now()
        try:
            parsed = datetime.fromisoformat(now_value.replace("Z", "+00:00"))
        except ValueError:
            parsed = datetime.now(timezone.utc)
        cutoff = (parsed - timedelta(hours=int(lookback_h))).isoformat().replace("+00:00", "Z")

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT r.* FROM session_reap r "
                "JOIN sessions s ON s.host || ':' || s.session_name = r.stream_id "
                "WHERE r.reap_status != 'reaped' AND s.status = 'closed' "
                "AND s.closed_at IS NOT NULL AND s.closed_at >= ? "
                "AND (r.next_attempt_at IS NULL OR r.next_attempt_at <= ?) "
                "ORDER BY r.updated_at",
                (cutoff, now_value),
            ).fetchall()
            return [_session_reap_row(row) for row in rows]

        return await self.submit(_op)

    async def list_session_reap_all(self) -> dict[str, dict[str, Any]]:
        """Read the child table in one trip for the read-only status surface."""
        def _op(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            rows = conn.execute("SELECT * FROM session_reap").fetchall()
            return {
                str(item["stream_id"]): item
                for item in (_session_reap_row(row) for row in rows)
                if item is not None
            }

        return await self.submit(_op)

    async def count_closed_tree_alive(self, *, lookback_h: int = 48, now: str | None = None) -> int:
        now_value = now or iso_now()
        try:
            parsed = datetime.fromisoformat(now_value.replace("Z", "+00:00"))
        except ValueError:
            parsed = datetime.now(timezone.utc)
        cutoff = (parsed - timedelta(hours=int(lookback_h))).isoformat().replace("+00:00", "Z")

        def _op(conn: sqlite3.Connection) -> int:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM sessions s "
                "LEFT JOIN session_reap r ON r.stream_id=s.host || ':' || s.session_name "
                "WHERE s.status='closed' AND s.closed_at IS NOT NULL AND s.closed_at >= ? "
                "AND (s.pane_status='pane_alive' OR (r.reap_status IS NOT NULL AND r.reap_status != 'reaped'))",
                (cutoff,),
            ).fetchone()
            return int(row["n"] if row else 0)

        return await self.submit(_op)

    async def find_successor(self, stream_id: str) -> str | None:
        """The session handed off FROM `stream_id`, if any — the forward link for
        handoff-lineage tell routing.

        A live successor is preferred (a direct hop wins), but a CLOSED successor
        is still returned so `resolve_route_target` can follow the chain THROUGH
        an already-retired intermediate to the live tail — v1 progeny-follow
        parity, pinned by the lifted route-reliability regression. The caller's
        loop guard bounds depth and breaks cycles."""

        def _op(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT host, session_name FROM sessions WHERE handoff_from_stream_id=?"
                " ORDER BY (status='open') DESC, created_at DESC LIMIT 1",
                (stream_id,),
            ).fetchone()
            return None if row is None else f"{row['host']}:{row['session_name']}"

        return await self.submit(_op)

    # -- nudge cooldown (dead-nudge-spam class, D2) ------------------------

    async def nudge_states(self, keep_stream_ids: set[str] | None = None) -> dict[tuple[str, str], dict[str, Any]]:
        """Every recorded nudge episode, keyed `(stream_id, kind)`. When
        `keep_stream_ids` is given, rows for any stream not in that set are first
        deleted — the cooldown table follows the open-session set and never
        accumulates closed rows (D2 hygiene)."""

        live = None if keep_stream_ids is None else {str(s) for s in keep_stream_ids}

        def stale_streams(conn):
            if live is not None:
                with closing(conn.execute("SELECT DISTINCT stream_id FROM v2_nudge_state")) as rows:
                    yield from (row[0] for row in rows if row[0] not in live)

        def states(conn):
            return {
                (row["stream_id"], row["kind"]): dict(row)
                for row in conn.execute("SELECT stream_id, kind, last_nudged_at, basis FROM v2_nudge_state")
            }

        def probe(conn):
            with closing(stale_streams(conn)) as stale:
                return states(conn) if next(stale, None) is None else None

        def _op(conn):
            stale = list(stale_streams(conn))
            if stale:
                conn.executemany("DELETE FROM v2_nudge_state WHERE stream_id=?", [(sid,) for sid in stale])
                conn.commit()
            return states(conn)

        try:
            current = await self.read_feature(probe)
        except Exception:  # A failed probe leaves cleanup unknown.
            current = None
        return await self.submit(_op) if current is None else current

    async def record_nudge(self, stream_id: str, kind: str, at: float, basis: str = "") -> None:
        """Stamp `(stream_id, kind)` with the time it was last nudged. Written on
        every attempt — success OR failure — so a flapping pane that never echoes
        the receipt is still paced by the cooldown rather than nudged every pass."""

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO v2_nudge_state (stream_id, kind, last_nudged_at, basis) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(stream_id, kind) DO UPDATE SET last_nudged_at=excluded.last_nudged_at, "
                "basis=excluded.basis",
                (stream_id, kind, float(at), basis),
            )
            conn.commit()

        await self.submit(_op)

    async def record_nudges(self, records: list[tuple[str, str, float, str]]) -> None:
        """Record multiple kinds in one transaction.

        Combined title/card tells use this boundary so success and failure both
        leave an all-or-neither cooldown episode.  Explicit rollback matters
        when a later row fails: SQLite otherwise leaves the earlier write in
        the connection's open transaction for a future callable to commit.
        """
        if not records:
            return

        def _op(conn: sqlite3.Connection) -> None:
            try:
                conn.executemany(
                    "INSERT INTO v2_nudge_state (stream_id, kind, last_nudged_at, basis) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(stream_id, kind) DO UPDATE SET "
                    "last_nudged_at=excluded.last_nudged_at, basis=excluded.basis",
                    [(stream_id, kind, float(at), basis) for stream_id, kind, at, basis in records],
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

        await self.submit(_op)

    # -- reserved stream-id fencing (ledger req 4) -------------------------

    @staticmethod
    def _children_of_conn(conn: sqlite3.Connection, parent_stream_id: str, check_children=None) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE parent_stream_id=? AND status='open'",
            (parent_stream_id,),
        ).fetchall()
        if rows and check_children is not None:
            check_children(conn)
        return [_session_row(conn, r) for r in rows]

    async def _children_for_desk_transfer(self, parent_stream_id, check_children):
        def _op(conn):
            return self._children_of_conn(conn, parent_stream_id, check_children)

        return await self.submit(_op)

    async def children_of(self, parent_stream_id: str, *, check_children=None) -> list[dict[str, Any]]:
        """Open sessions whose direct parent is `parent_stream_id` — the handoff
        reparent set (v1 Pin 7: enumerate by `parent_stream_id ==` plainly, no
        visibility/online filter)."""
        if check_children is not None:
            return await self._children_for_desk_transfer(parent_stream_id, check_children)

        def _op(conn):
            return self._children_of_conn(conn, parent_stream_id)

        return await self.submit(_op)

    async def reserve_stream_id(
        self, host: str, session_name: str, *, ttl_s: float, request_id: str = "",
        nonce: str = "", owner_instance_id: str = "",
        idempotency_key: str = "", request_payload_hash: str = "",
        refuse_if_held: bool = False,
        commissioner_check: SpawnCommissionerCheck | None = None,
        admission_provider: str | None = None,
        upgrade_canary: dict[str, Any] | None = None,
        upgrade_canary_admits: Callable[..., Any] | None = None,
        execution_spec: str | None = None,
    ) -> bool:
        """Atomically claim `host:session_name`. False if a live session holds
        it, an unexpired reservation exists, OR (with `refuse_if_held`, the
        keyless NEW-admission path) a spawn admission hold is active -- the hold
        check and claim run in ONE serialized txn (QA cycle-3 astra-[3]) so a
        freeze set after a separate pre-check can no longer slip a claim
        through. The caller re-reads the sticky hold only to pick the error.

        `nonce` (spec §D1) is the creation nonce injected into the pane's
        environment; `owner_instance_id` (spec §D3/INV-2) is the durable
        ownership token of the daemon instance that owns this in-flight spawn.
        Both are written in the SAME atomic INSERT that claims the id, so no
        reservation ever exists without its identity."""

        def _op(conn: sqlite3.Connection) -> bool:
            host_transfer.preparation_may_open(conn, f'{host}:{session_name}')
            now = time.time()
            if _initial_admission_paused(conn):
                conn.commit()
                return False
            if execution_spec:
                conn.execute("BEGIN IMMEDIATE")
                from work_attendance import require_start
                require_start(conn, execution_spec)
            # The keyless path is always a NEW admission (no replay), so a live
            # hold refuses it in this same serialized txn.
            if refuse_if_held and _admission_held(conn, host, now, admission_provider):
                if _canary_admitted(conn, upgrade_canary_admits, upgrade_canary, now, host, session_name) is None:
                    conn.commit()
                    return False
            # INV-6 (intent-aware expiry): sweep only reservations that are BOTH
            # pane-less (`tmux_created = 0`) AND intent-less (`payload IS NULL`).
            # A payload is a persisted spawn intent — a recovery handle for a
            # pane that may already be live in the F1 crash window — so it is
            # TTL-exempt until reconciliation settles it (never deleted before
            # adoption). Bounded terminalization retires stale intents instead.
            conn.execute(
                "DELETE FROM v2_stream_reservations "
                "WHERE expires_at < ? AND tmux_created = 0 AND payload IS NULL", (now,)
            )
            _prune_execution_claims(conn)
            live = conn.execute(
                "SELECT 1 FROM sessions WHERE host=? AND session_name=? AND status='open'",
                (host, session_name),
            ).fetchone()
            if live is not None:
                conn.commit()
                return False
            try:
                _insert_stream_reservation(
                    conn, host=host, session_name=session_name, request_id=request_id,
                    expires_at=now + ttl_s, nonce=nonce,
                    owner_instance_id=owner_instance_id,
                    idempotency_key=idempotency_key,
                    request_payload_hash=request_payload_hash, now=now,
                    commissioner_check=commissioner_check, execution_spec=execution_spec,
                )
            except sqlite3.IntegrityError:
                conn.commit()
                return False
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            return True

        return await self.submit(_claim_transaction(_op))

    async def release_stream_id_fenced(
        self, host: str, session_name: str, request_id: str, *, cleanup_confirmed: bool = False,
    ) -> bool:
        def _op(conn: sqlite3.Connection) -> bool:
            if not cleanup_confirmed and _spawn_cancelled(conn, host, session_name, request_id):
                held = conn.execute(
                    "SELECT 1 FROM v2_stream_reservations WHERE host=? AND session_name=? "
                    "AND payload IS NOT NULL", (host, session_name),
                ).fetchone()
                if held is not None:
                    return False
            cursor = conn.execute(
                "DELETE FROM v2_stream_reservations "
                "WHERE host=? AND session_name=? AND COALESCE(request_id, '')=?",
                (host, session_name, request_id),
            )
            _prune_execution_claims(conn)
            conn.commit()
            return cursor.rowcount > 0

        return await self.submit(_op)

    async def claim_spawn_intent(
        self, host: str, session_name: str, *, request_id: str,
        prior_owner: str, owner_instance_id: str,
    ) -> bool:
        """CAS one existing reservation onto the reconciling daemon instance."""
        def _op(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "UPDATE v2_stream_reservations SET owner_instance_id=? "
                "WHERE host=? AND session_name=? AND COALESCE(request_id, '')=? "
                "AND COALESCE(owner_instance_id, '')=?",
                (owner_instance_id, host, session_name, request_id, prior_owner),
            )
            conn.commit()
            return cursor.rowcount == 1

        return await self.submit(_op)

    async def restore_spawn_intent_owner(
        self, host: str, session_name: str, *, request_id: str,
        owner_instance_id: str, prior_owner: str,
    ) -> bool:
        """Release a reconcile claim only when this instance still owns it."""
        def _op(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "UPDATE v2_stream_reservations SET owner_instance_id=? "
                "WHERE host=? AND session_name=? AND COALESCE(request_id, '')=? "
                "AND COALESCE(owner_instance_id, '')=?",
                (prior_owner or None, host, session_name, request_id, owner_instance_id),
            )
            conn.commit()
            return cursor.rowcount == 1

        return await self.submit(_op)

    async def settle_spawn_claim(
        self, host: str, session_name: str, *, request_id: str, nonce: str,
        owner_instance_id: str, hand_off_cancelled: bool = False,
    ) -> str:
        """Settle an interrupted spawn's own claim without a confirmed outcome.

        Queued behind any intent write this spawn submitted, and classified and
        mutated in one write transaction that rolls back on any failure. Only a
        match on host, name, request id, nonempty nonce and current owner is
        mutated. An empty claim with no tmux binding and no pane pid is deleted,
        even under a tombstone, which survives with the cancelled status. A
        retained intent keeps its payload and binding and only its owner is
        cleared; under a tombstone only when the caller would have handed it off
        (`hand_off_cancelled`), leaving pane disposition to cancellation cleanup.
        A missing, foreign or bound empty row is untouched.
        Returns ``retained``, ``released`` or ``untouched``."""
        fence = (host, session_name, request_id, nonce, owner_instance_id)
        own = (
            "host=? AND session_name=? AND COALESCE(request_id, '')=? "
            "AND nonce=? AND COALESCE(owner_instance_id, '')=?"
        )

        def _op(conn: sqlite3.Connection) -> str:
            conn.execute("BEGIN IMMEDIATE")
            try:
                res = conn.execute(
                    f"SELECT payload IS NOT NULL FROM v2_stream_reservations WHERE {own}", fence,
                ).fetchone()
                if res is None or not nonce:
                    conn.rollback()
                    return "untouched"
                if res[0]:
                    if not hand_off_cancelled and _spawn_cancelled(conn, host, session_name, request_id):
                        conn.rollback()
                        return "untouched"
                    cursor = conn.execute(
                        "UPDATE v2_stream_reservations SET owner_instance_id=NULL "
                        f"WHERE {own} AND payload IS NOT NULL", fence,
                    )
                    disposition = "retained"
                else:
                    cursor = conn.execute(
                        f"DELETE FROM v2_stream_reservations WHERE {own} "
                        "AND payload IS NULL AND tmux_created = 0 AND pane_pid IS NULL", fence,
                    )
                    disposition = "released"
                if cursor.rowcount != 1:
                    conn.rollback()
                    return "untouched"
                conn.commit()
                return disposition
            except BaseException:
                conn.rollback()
                raise

        return await self.submit(_op)

    async def reservations(self, *, include_expired: bool = False) -> list[dict[str, Any]]:
        """Live reservations; `include_expired` is for boot reconciliation,
        which must see intents whose TTL lapsed while the daemon was down."""

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if include_expired:
                rows = conn.execute("SELECT * FROM v2_stream_reservations").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM v2_stream_reservations WHERE expires_at >= ?", (time.time(),)
                ).fetchall()
            return [_row(r) for r in rows]

        return await self.submit(_op)

    async def record_spawn_intent(
        self, host: str, session_name: str, payload: dict[str, Any], *,
        request_id: str | None = None, nonce: str | None = None,
        expected_spec_sources=(), prepared_qa=None, lane_admission=None, small_item_spec_id=None,
        grant_reads=None, resumed_from=None,
    ) -> bool:
        """Persist what it would take to finish this spawn's row, BEFORE the
        pane exists. Written to the reservation the spawn already holds."""

        def _op(conn: sqlite3.Connection) -> bool:
            host_transfer.preparation_may_open(conn, f'{host}:{session_name}')
            for stream_id, expected in expected_spec_sources:
                if spec_binding_source(_session_for_stream_conn(conn, stream_id)) != expected:
                    raise SpecInputsUnavailable("spec_inputs_changed")
            # Every grant decision this spawn made before this write must still hold in it: a fresh
            # commission's grantor class, a handoff's carried release right for its source generation,
            # and a resume's release rights for the resumed seat's prior generation.
            provenance = (payload.get("open_fields") or {}).get("spec_binding_provenance")
            if provenance:
                from work_attendance import stale_spawn_grant_conn
                if stale_spawn_grant_conn(conn, provenance, grant_reads, resumed_from):
                    raise SpecInputsUnavailable("spec_inputs_changed")
            held = conn.execute(
                "SELECT request_id FROM v2_stream_reservations WHERE host=? AND session_name=?",
                (host, session_name),
            ).fetchone()
            identity = request_id if request_id is not None else str((held[0] if held else "") or "")
            res = _spawn_reservation(conn, host, session_name, identity, nonce)
            if not res:
                return False
            # Local TTL fence (QA cycle-3 luna-[1]): a payload-LESS reservation
            # whose TTL already lapsed is not a valid pre-pane creation handle.
            # Fail closed here so the spawn aborts BEFORE new_session instead of
            # creating a pane with no recoverable intent. Scoped to this pre-pane
            # record CAS: an intent-bearing reservation stays TTL-exempt (INV-6),
            # and record_spawn_intent runs before payload exists.
            if res.get("payload") is None and float(res.get("expires_at") or 0.0) < time.time():
                return False
            # Claim once with the first durable intent, never on recovery/replay.
            if small_item_spec_id and res.get("payload") is None:
                from work_item_admission import small_item_occupied_conn, small_item_message
                if small_item_occupied_conn(conn, small_item_spec_id,
                        own_reservation=(host, session_name, identity)):
                    from sessions import VerbError
                    raise VerbError("work_small_item_limit", small_item_message(small_item_spec_id))
            if lane_admission:
                from store_work_lanes import fd_backend_conn, _session_conn
                from work_lane_progress import seat_live
                context = dict(lane_admission)
                if not context.get("provisioning"):
                    from work_attendance import require_start
                    require_start(conn, effective_assignment(payload.get("open_fields")))
                conn.execute("DELETE FROM kv WHERE k=?", (f"lane.claim:{host}:{session_name}",))
                auth = context.pop("provisioning_auth", None)
                if context.get("provisioning"):
                    actor = _session_conn(conn, auth["stream_id"]) if auth else None
                    if (not actor or not auth.get("token_verified") or not seat_live(actor)
                            or actor.get("session_generation") != auth.get("session_generation")
                            or not fd_backend_conn(conn, auth["stream_id"])):
                        from sessions import VerbError
                        raise VerbError("work_lane_provisioning_forbidden", "The current FD binding changed before provisioning")
            existing = json.loads(res.get("payload") or "{}")
            prior_intent = dict(payload)
            for key in ("exchange_binding", "start_thread", spawn_creation.KEY):
                if key in existing:
                    prior_intent[key] = existing[key]
                elif res.get("payload") is not None and key == spawn_creation.KEY:
                    # Refreshing an old intent cannot invent an empty completed
                    # history for commands dispatched before this reader.
                    prior_intent.pop(key, None)
            if prepared_qa is not None:
                prepared_qa(conn)
            cursor = conn.execute(
                "UPDATE v2_stream_reservations SET payload=? WHERE host=? AND session_name=?",
                (json.dumps(prior_intent, separators=(",", ":")), host, session_name),
            )
            normalization = prior_intent.get("parent_closed_resume_top_level")
            if cursor.rowcount == 1 and isinstance(normalization, dict):
                # The admission decision and recoverable intent commit together;
                # interruption before pane creation cannot lose or repeat it.
                episode = conn.execute(
                    "SELECT episode_id,attempt_seq FROM v2_assistant_restore_episode "
                    "WHERE spawn_key=? AND stream_id=? AND attempt_generation=?",
                    (normalization["spawn_key"], normalization["stream_id"], normalization["new_generation"]),
                ).fetchone()
                conn.execute(
                    "INSERT OR IGNORE INTO v2_assistant_restore_audit"
                    "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                    "VALUES(?,?,'parent_closed_resume_top_level',?,?,?,?)",
                    (episode["episode_id"] if episode else None, episode["attempt_seq"] if episode else 0,
                     normalization["reason"], json.dumps(normalization),
                     "restore-parent:" + normalization["spawn_key"], iso_now()),
                )
            conn.commit()
            return cursor.rowcount == 1

        def transaction(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return _op(conn)
        return await self.submit(transaction)

    async def issue_remote_creation(
        self, host: str, session_name: str, *, request_id: str, nonce: str,
        owner_instance_id: str, attempt_id: str,
    ) -> bool:
        """Register one physical dispatch before it can reach the peer."""
        def operation(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = _spawn_reservation(conn, host, session_name, request_id, nonce)
                if not row or str(row.get("owner_instance_id") or "") != owner_instance_id:
                    return False
                value = spawn_creation.witness(row.get("payload"))
                if value is None or not attempt_id or any(a["id"] == attempt_id for a in value["attempts"]):
                    return False
                value["attempts"].append({"id": attempt_id, "owner": owner_instance_id, "terminal": False})
                payload = json.loads(row["payload"])
                payload[spawn_creation.KEY] = value
                conn.execute("UPDATE v2_stream_reservations SET payload=? WHERE host=? AND session_name=?",
                             (json.dumps(payload), host, session_name))
                return True
        return await self.submit(operation, settle_on_cancel=True)

    async def acknowledge_remote_creation(
        self, host: str, session_name: str, *, request_id: str, nonce: str,
        owner_instance_id: str, attempt_id: str,
    ) -> bool:
        """Persist exact command success even if cancellation already won."""
        def operation(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = _row(conn.execute(
                    "SELECT * FROM v2_stream_reservations WHERE host=? AND session_name=? "
                    "AND request_id=? AND nonce=?",
                    (host, session_name, request_id, nonce),
                ).fetchone())
                if not row or str(row.get("owner_instance_id") or "") != owner_instance_id:
                    return False
                value = spawn_creation.witness(row.get("payload"))
                if value is None:
                    return False
                attempt = next((a for a in value["attempts"] if a["id"] == attempt_id), None)
                if attempt is None or attempt["owner"] != owner_instance_id:
                    return False
                attempt["terminal"] = True
                payload = json.loads(row["payload"])
                payload[spawn_creation.KEY] = value
                conn.execute("UPDATE v2_stream_reservations SET payload=? WHERE host=? AND session_name=?",
                             (json.dumps(payload), host, session_name))
                return True
        return await self.submit(operation, settle_on_cancel=True)

    async def cancelled_creation_snapshot(
        self, host: str, session_name: str, *, request_id: str, nonce: str,
        owner_instance_id: str,
    ) -> dict[str, Any] | None:
        def operation(conn):
            row = _row(conn.execute(
                "SELECT * FROM v2_stream_reservations WHERE host=? AND session_name=? "
                "AND request_id=? AND nonce=?", (host, session_name, request_id, nonce),
            ).fetchone())
            if (not row or str(row.get("owner_instance_id") or "") != owner_instance_id
                    or not _spawn_cancelled(conn, host, session_name, request_id)):
                return None
            value = spawn_creation.witness(row.get("payload"))
            return value if spawn_creation.terminal(value) else None
        return await self.submit(operation)

    async def release_cancelled_remote_creation(
        self, host: str, session_name: str, *, request_id: str, nonce: str,
        owner_instance_id: str, observed_witness: dict[str, Any],
    ) -> bool:
        """Compare the sealed witness observed BEFORE a fresh absence read."""
        def operation(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = _row(conn.execute(
                    "SELECT * FROM v2_stream_reservations WHERE host=? AND session_name=? "
                    "AND request_id=? AND nonce=?", (host, session_name, request_id, nonce),
                ).fetchone())
                if (not row or str(row.get("owner_instance_id") or "") != owner_instance_id
                        or not _spawn_cancelled(conn, host, session_name, request_id)):
                    return False
                value = spawn_creation.witness(row.get("payload"))
                if not spawn_creation.terminal(value) or value != observed_witness:
                    return False
                conn.execute("DELETE FROM v2_stream_reservations WHERE host=? AND session_name=?",
                             (host, session_name))
                return True
        return await self.submit(operation, settle_on_cancel=True)

    async def mark_tmux_created(
        self, host: str, session_name: str, *,
        request_id: str | None = None, nonce: str | None = None,
        pane_pid: str = "", pane_started_at: str = "",
    ) -> None:
        """The pane now exists. From here the reservation is orphan evidence.

        Persist the observed pane identity (spec §D1) when known: it is the
        corroborating adoption signal once the pane is marked, and the ONLY
        adoption key for a legacy nonce-less row (spec A2). Absent in the F1
        crash window (the pane died before this write), where the nonce carried
        in the pane's environment is the primary signal instead. Existing
        identity is never clobbered by a later mark with no new values."""

        def _op(conn: sqlite3.Connection) -> None:
            held = conn.execute(
                "SELECT request_id FROM v2_stream_reservations WHERE host=? AND session_name=?",
                (host, session_name),
            ).fetchone()
            identity = request_id if request_id is not None else str((held[0] if held else "") or "")
            if not _spawn_reservation(conn, host, session_name, identity, nonce):
                return
            conn.execute(
                "UPDATE v2_stream_reservations "
                "SET tmux_created=1, "
                "    pane_pid=COALESCE(?, pane_pid), "
                "    pane_started_at=COALESCE(?, pane_started_at) "
                "WHERE host=? AND session_name=?",
                (pane_pid or None, pane_started_at or None, host, session_name),
            )
            conn.commit()

        await self.submit(_op)

    # -- tell idempotency (QA #6) ------------------------------------------

    async def reserve_advisor_rule_tell(
        self, tell_id, digest, message_id, body, wire, sender, generation, target,
        composite_stream_id, advisor_binding_conn,
    ):
        """Reserve the tell key and freeze both bound principals before provider I/O."""
        from _shared.advisor_rule import OPERATOR_ORIGIN, valid_principals
        from retention import RetentionError
        from sessions import VerbError
        from store_lifecycle_authority import configured, front_desk_principal, policy_state

        def reserve(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT rowid AS ledger_row_id,reply,created_at FROM v2_tell_deliveries WHERE tell_id=?",
                    (tell_id,),
                ).fetchone()
                if row is not None:
                    stored = _decode_tell_envelope(row) or {}
                    tombstone = stored.get("advisor_rule_tombstone")
                    intent = stored.get("advisor_rule_intent") or tombstone
                    if (not isinstance(intent, dict) or stored.get("payload_digest") != digest
                            or (intent.get("fd_stream_id"), intent.get("fd_generation")) != (sender, generation)):
                        raise VerbError("tell_id_conflict", "tell_id already used with another payload")
                    if tombstone is not None:
                        raise VerbError("advisor_rule_event_unverified", "protected tell delivery proof expired")
                    if "delivery" in stored:
                        return stored

                try:
                    fd = front_desk_principal(conn, configured(conn))
                except ValueError:
                    fd = None
                if (fd is None or policy_state(conn)["state"] != "enabled"
                        or (fd["stream_id"], fd["session_generation"]) != (sender, generation)):
                    raise VerbError("advisor_rule_fd_unverified", "live front desk principal required")
                host, _, name = sender.partition(":")
                fd_seat = conn.execute(
                    "SELECT closed_at,presumed_dead_at FROM sessions WHERE host=? AND session_name=?",
                    (host, name),
                ).fetchone()
                if fd_seat is None or fd_seat["closed_at"] or fd_seat["presumed_dead_at"]:
                    raise VerbError("advisor_rule_fd_unverified", "front desk seat is unavailable")
                if row is not None:
                    # An unprepared retry may paste. Keep the original intent after checking live authority.
                    return None
                advisor = _advisor_rule_principal(conn, advisor_binding_conn)
                if advisor is None or advisor["stream_id"] != target or target == sender:
                    raise VerbError("advisor_rule_advisor_unverified", "retained advisor recipient required")
                try:
                    source = history_query(conn,
                        "SELECT * FROM v2_assistant_composite_routes WHERE stream_id=? AND input_identity=?",
                        (composite_stream_id, message_id),
                    ).fetchone()
                except RetentionError:
                    source = None
                if (source is None or source["operator_origin"] != OPERATOR_ORIGIN
                        or not str(source["actor_stream_id"] or "").startswith("operator:")
                        or not source["actor_stream_id"][len("operator:"):] or not source["body"]):
                    raise VerbError("advisor_rule_operator_unverified", "verified operator admission required")
                if source["body"].encode("utf-8") != body.encode("utf-8"):
                    raise VerbError("advisor_rule_words_mismatch", "forward must reproduce exact operator words")
                intent = {
                    "operator_message_id": message_id,
                    "operator_text_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    "fd_stream_id": sender,
                    "fd_generation": generation,
                    "fd_binding_revision": fd["binding_revision"],
                    "advisor_stream_id": target,
                    "advisor_generation": advisor["generation"],
                    "wire_sha256": hashlib.sha256(wire.encode("utf-8")).hexdigest(),
                }
                if not valid_principals(intent):
                    raise VerbError("advisor_rule_event_unverified", "invalid dispatch provenance")
                envelope = {
                    "payload_digest": digest, "advisor_rule_intent": intent,
                    "reply": {"tell_id": tell_id, "delivery_status": "proof_unavailable",
                              "to_stream_id": target, "submission_confirmed": False},
                }
                conn.execute("INSERT INTO v2_tell_deliveries (tell_id,reply,created_at) VALUES(?,?,?)",
                             (tell_id, json.dumps(envelope, separators=(",", ":")), time.time()))
                return None

        return await self.submit(reserve)

    async def prepare_advisor_rule_tell(self, tell_id, envelope):
        """Record the one possible paste against the original advisor generation."""
        from sessions import VerbError
        from store_assistant_binding import _seat_conn
        from store_host_transfer import authority_state

        def prepare(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT rowid AS ledger_row_id,reply,created_at FROM v2_tell_deliveries WHERE tell_id=?",
                    (tell_id,),
                ).fetchone()
                prior = _decode_tell_envelope(row) or {}
                intent = prior.get("advisor_rule_intent")
                if (not isinstance(intent, dict) or "delivery" in prior
                        or prior.get("payload_digest") != envelope["payload_digest"]):
                    raise VerbError("tell_id_conflict", "tell_id has no unused matching dispatch")
                delivery = envelope["delivery"]
                target, generation = intent["advisor_stream_id"], intent["advisor_generation"]
                seat = _seat_conn(conn, target)
                if (seat is None or seat.get("status") != "open" or seat.get("pane_status") != "pane_alive"
                        or seat.get("closed_at") or seat.get("presumed_dead_at")
                        or seat.get("session_generation") != generation or authority_state(conn, target, generation)
                        or (delivery["to_stream_id"], delivery["proof_generation"]) != (target, generation)
                        or delivery["proof_session_created_at"] != seat.get("created_at")):
                    raise VerbError("advisor_rule_advisor_unverified", "original advisor generation unavailable")
                if (hashlib.sha256(delivery["text"].encode("utf-8")).hexdigest() != intent["wire_sha256"]
                        or delivery["sender_verified"] is not True or delivery["sender_kind"] != "peer"
                        or (delivery["from_stream_id"], delivery["sender_generation"])
                           != (intent["fd_stream_id"], intent["fd_generation"])):
                    raise VerbError("advisor_rule_event_unverified", "delivery does not match dispatch")
                envelope["advisor_rule_intent"] = intent
                for part in (envelope["reply"], delivery):
                    part["ledger_row_id"] = prior["ledger_row_id"]
                _write_tell_envelope(conn, tell_id, envelope, _tell_settlement(prior))

        await self.submit(prepare)

    async def get_tell_delivery(self, tell_id: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT rowid AS ledger_row_id, reply, created_at "
                "FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)
            ).fetchone()
            return _decode_tell_envelope(row)

        return await self.submit(_op)

    async def get_tell_delivery_by_ledger_row_id(self, ledger_row_id: int) -> dict[str, Any] | None:
        """Read one completed tell by its durable row identity.

        This is a SELECT-only companion to ``get_tell_delivery``. The row id
        is exposed in ``tell.ok`` so an audit can bind a recipient's frame to
        the exact stored delivery record without touching delivery.
        """

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT rowid AS ledger_row_id, reply, created_at "
                "FROM v2_tell_deliveries WHERE rowid=?", (ledger_row_id,)
            ).fetchone()
            return _decode_tell_envelope(row)

        return await self.submit(_op)

    async def list_tell_deliveries(
        self, to_stream_id: str, *, limit: int,
    ) -> list[dict[str, Any]]:
        """Return durable delivery envelopes for one recipient, newest first.

        ``v2_tell_deliveries`` is the durable record used for tell idempotency.
        The audit view filters that bounded record set; it does not create a
        recipient inbox, pending state, or another copy of an undelivered
        message.
        """
        if not to_stream_id or limit <= 0:
            return []
        effective_limit = min(int(limit), TELL_RETENTION)

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT rowid AS ledger_row_id, reply, created_at "
                "FROM v2_tell_deliveries ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (TELL_RETENTION,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                envelope = _decode_tell_envelope(row)
                if envelope is None:
                    continue
                delivery = envelope.get("delivery")
                reply = envelope.get("reply")
                target = (
                    delivery.get("to_stream_id")
                    if isinstance(delivery, dict) else None
                ) or (reply.get("to_stream_id") if isinstance(reply, dict) else None)
                if str(target or "") != to_stream_id:
                    continue
                result.append(envelope)
                if len(result) >= effective_limit:
                    break
            return result

        return await self.submit(_op)

    async def list_delivered_tell_ids(self, *, prefix: str, limit: int) -> list[str]:
        """List v2's own durably delivered tell IDs under one fixed namespace.

        The answer-card startup cleanup uses this as its sole ownership proof:
        it never scans shared question rows first.  A row is eligible only when
        this v2-local ledger contains a structurally complete, delivered record
        for its deterministic tell ID.  Old/partial and ``pasted_unsubmitted``
        records intentionally fail closed.
        """
        if not prefix or limit <= 0:
            return []
        effective_limit = min(int(limit), TELL_RETENTION)

        def _op(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                "SELECT rowid AS ledger_row_id, tell_id, reply, created_at FROM v2_tell_deliveries "
                "WHERE tell_id LIKE ? ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (f"{prefix}%", TELL_RETENTION),
            ).fetchall()
            result: list[str] = []
            for row in rows:
                tell_id = str(row["tell_id"] or "")
                envelope = _decode_tell_envelope(row)
                if envelope is None:
                    continue
                delivery = envelope.get("delivery")
                reply = envelope.get("reply")
                if (
                    not isinstance(delivery, dict)
                    or not isinstance(reply, dict)
                    or delivery.get("tell_id") != tell_id
                    or reply.get("tell_id") != tell_id
                    or delivery.get("delivery_status") != "delivered"
                    or reply.get("delivery_status") != "delivered"
                ):
                    continue
                result.append(tell_id)
                if len(result) >= effective_limit:
                    break
            return result

        return await self.submit(_op)

    @staticmethod
    def _front_desk_receipt_binding(conn, target, *, alias=None):
        """Capture the primary binding in the existing receipt writer turn."""
        config = lifecycle_authority.configured(conn)
        if not config:
            return None
        if isinstance(alias, dict):
            if alias.get("name") != config["name"]:
                return None
            binding = alias  # The send path already checked it under the binding fence.
        else:
            try:
                binding = _binding_conn(conn, config["env_binding"], name=config["name"], include_target=False)
            except (sqlite3.Error, ValueError):
                return None
            if binding["stream_id"] != target:
                return None
        return {key: binding.get(key) for key in ("stream_id", "generation", "revision")}

    @classmethod
    def _input_recipient_binding(cls, conn, target, generation, *, trusted_peer, alias=None):
        if binding := cls._front_desk_receipt_binding(conn, target, alias=alias):
            return {"front_desk_binding": binding}
        if trusted_peer:
            from store_work_lanes import qualified_lead_lane_conn
            if lane := qualified_lead_lane_conn(conn, target, generation):
                return {"lane_lead_binding": {"lane_id": lane, "generation": generation}}
        return {}

    def _check_attachment_intent(self, conn, target, proof):
        check = getattr(self, "attachment_intent_check", None)
        attachment = proof.get("front_desk_attachment")
        if check is None or not attachment:
            return
        try:
            allowed = check(conn, target, proof.get("proof_generation"), attachment)
        except Exception:
            log.exception("attachment intent check failed")
            allowed = False
        if not allowed:
            from sessions import VerbError

            raise VerbError("attachment_intent_rejected", "the optional attachment is no longer current",
                            phase="not_started")

    async def put_tell_delivery(self, tell_id: str, envelope: dict[str, Any], *, tracking_target=None,
                                goal_questions=None, outcome_token: str | None = None, thread_work_check=None, promise_check=None) -> int:
        """Remember a tell delivery envelope so a retry replays it instead of
        injecting again, and return its ledger row id — the row's `rowid`, which
        `tell.ok` surfaces as v1's `ledger_row_id` (QA #10). The id is stamped
        back into the stored envelope's `reply` so a replayed `tell.ok`
        reproduces it. A provider-proven failure is not a transport exception;
        it remains as `pasted_unsubmitted` on this same idempotency row.

        `envelope` is comms' own record: `{"payload_digest", "reply", "delivery"}`.
        The optional ``delivery`` object is the exact text and route metadata
        written after the unconditional paste. Only row identities are stamped
        here; the digest and delivered text are opaque to the store."""

        def _op(conn: sqlite3.Connection) -> int:
            payload = envelope
            delivery = envelope.get("delivery")
            if (isinstance(delivery, dict) and delivery.get("delivery_status") == "proof_unavailable"
                    and delivery.get("submission_attempts") == 0):
                self._check_attachment_intent(conn, delivery.get("to_stream_id"), delivery)
            if (isinstance(delivery, dict) and not delivery.get("logical_front_desk")
                    and not delivery.get("outbound_notice") and delivery.get("proof_generation")
                    and delivery.get("sender_kind") in {"peer", "unknown"}):
                binding = self._input_recipient_binding(
                    conn, delivery.get("to_stream_id"), delivery["proof_generation"],
                    trusted_peer=delivery.get("sender_verified") is True and delivery.get("sender_kind") == "peer",
                )
                if binding:
                    payload = {**envelope, "delivery": {**delivery, **binding}}
            conn.execute(
                "INSERT INTO v2_tell_deliveries (tell_id, reply, created_at) VALUES (?,?,?)"
                " ON CONFLICT(tell_id) DO NOTHING",
                (tell_id, json.dumps(payload, separators=(",", ":")), time.time()),
            )
            stored = conn.execute(
                "SELECT rowid AS ledger_row_id, reply FROM v2_tell_deliveries WHERE tell_id=?",
                (tell_id,),
            ).fetchone()
            row_id = int(stored["ledger_row_id"])
            payload = json.loads(stored["reply"])
            if "advisor_rule_intent" in payload or "advisor_rule_tombstone" in payload:
                from sessions import VerbError
                conn.rollback()
                raise VerbError("tell_id_conflict", "tell_id is reserved by an advisor rule dispatch")
            changed = False
            reply = payload.get("reply")
            if isinstance(reply, dict) and reply.get("ledger_row_id") != row_id:
                reply["ledger_row_id"] = row_id
                changed = True
            delivery = payload.get("delivery")
            if isinstance(delivery, dict) and delivery.get("ledger_row_id") != row_id:
                delivery["ledger_row_id"] = row_id
                changed = True
            if changed:
                _write_tell_envelope(conn, tell_id, payload, _tell_settlement(payload))
            if isinstance(delivery, dict):
                store_exchange.append(conn, delivery.get("exchange"))
                _write_tell_envelope(conn, tell_id, payload, _tell_settlement(payload))
            # Unresolved ordinary tells keep their no-second-paste custody.
            # Notice-owned rows retain their existing settlement/retention rules.
            conn.execute(
                "DELETE FROM v2_tell_deliveries WHERE "
                "((json_extract(reply,'$.reply.delivery_status')='delivered' "
                "AND COALESCE(json_extract(reply,'$.delivery.delivery_status'),'delivered')='delivered') "
                "OR EXISTS (SELECT 1 FROM v2_outbound_notices n WHERE n.tell_id=v2_tell_deliveries.tell_id)) "
                "AND NOT EXISTS (SELECT 1 FROM v2_child_exchange e WHERE e.kind='tell' AND e.ref_id=v2_tell_deliveries.tell_id) "
                "AND NOT EXISTS (SELECT 1 FROM v2_outbound_notices n WHERE n.tell_id=v2_tell_deliveries.tell_id "
                "AND (n.kind IN ('notification_answer','error_alert') OR (n.terminal_at IS NULL AND n.delivered_at IS NULL))) "
                "AND NOT EXISTS (SELECT 1 FROM json_each(reply,'$.delivery.front_desk_attachment.batch_ids') a "
                "JOIN v2_outbound_notices n ON n.notice_id=a.value WHERE n.delivered_at IS NULL "
                "AND n.terminal_at IS NULL AND json_extract(n.metadata,'$.front_desk_reserved')=1) "
                "AND rowid IN (SELECT rowid FROM v2_tell_deliveries "
                "ORDER BY created_at DESC, rowid ASC LIMIT -1 OFFSET ?)",
                (TELL_RETENTION,),
            )
            conn.commit()
            return row_id

        delivery = envelope.get("delivery")
        subscription = isinstance(delivery, dict) and "subscription_notice_id" in delivery

        def prepare_guarded(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if thread_work_check is not None:
                    thread_work_check(conn, tell_id, envelope["delivery"])
                elif promise_check is not None:
                    if not promise_check(conn, tell_id, envelope["delivery"]):
                        from sessions import VerbError
                        raise VerbError("assistant_owed_stale", "promise or recipient changed before input")
                elif outcome_token is not None:
                    self._prepare_outcome(conn, tell_id, envelope["delivery"], outcome_token)
                elif subscription:
                    delivery = envelope["delivery"]
                    delivery["proof_session_created_at"] = self._checked_subscription_birth(conn, tell_id, delivery)
                else:
                    from work_item_tracking import check_input
                    check_input(conn, tell_id, *tracking_target,
                                external_config=getattr(self, "external_work_config", None),
                                question_specs=self._tracking_question_specs, goal_questions=goal_questions)
                return _op(conn)

        guarded = (tracking_target is not None or subscription or outcome_token is not None
                   or promise_check is not None or thread_work_check is not None)
        return await self.submit(prepare_guarded if guarded else _op)

    async def settle_unsent_tell(self, tell_id: str, envelope: dict[str, Any] | None, *, prepared: bool) -> None:
        """Record the refusal of a tell that reached nobody, or free its ID with None.

        Only the call that `prepared` the row may replace it; any other row stays."""
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                if prepared:
                    conn.execute(
                        "DELETE FROM v2_tell_deliveries WHERE tell_id=? "
                        "AND json_extract(reply,'$.delivery.delivery_status')='proof_unavailable' "
                        "AND json_extract(reply,'$.delivery.submission_attempts')=0 "
                        "AND json_extract(reply,'$.delivery.front_desk_attachment') IS NULL "
                        "AND json_extract(reply,'$.advisor_rule_intent') IS NULL", (tell_id,))
                if envelope is not None:
                    conn.execute(
                        "INSERT INTO v2_tell_deliveries (tell_id, reply, created_at) VALUES (?,?,?)"
                        " ON CONFLICT(tell_id) DO NOTHING",
                        (tell_id, json.dumps(envelope, separators=(",", ":")), time.time()))

        await self.submit(_op)

    async def promote_tell_delivery(
        self, tell_id: str, payload_digest: str, *, proof: dict[str, Any] | None = None,
        reconcile: bool = False,
        prepared_result: dict[str, Any] | None = None,
        transport_not_started: bool = False,
        settle_unproved_before: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically promote one matching proof-pending tell.

        With ``settle_unproved_before`` it instead settles a standalone tell
        still pending from before that time as ``unproved_after_deadline``,
        so settlement and promotion share one writer and the first to commit wins.

        This is the only later state transition for a tell row.  It is
        deliberately same-ID and same-digest constrained so an evidence-only
        outbound sweep cannot rewrite another payload or create a second row.
        ``None`` means the row was absent, had a different digest, or was
        already in a different state.
        """

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT rowid AS ledger_row_id, reply, created_at "
                    "FROM v2_tell_deliveries WHERE tell_id=?",
                    (tell_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return None
                try:
                    payload = json.loads(row["reply"])
                except (TypeError, ValueError, KeyError):
                    conn.rollback()
                    return None
                if not isinstance(payload, dict) or payload.get("payload_digest") != payload_digest:
                    conn.rollback()
                    return None
                reply = payload.get("reply")
                delivery = payload.get("delivery")
                if not isinstance(reply, dict) or not isinstance(delivery, dict):
                    conn.rollback()
                    return None
                settled = _tell_settlement(payload)
                if settle_unproved_before is not None:
                    if not _expired_standalone_tell(conn, tell_id, row["created_at"], payload,
                                                    settle_unproved_before):
                        conn.rollback()
                        return None
                    _mark_tell_unproved(payload)
                    _write_tell_envelope(conn, tell_id, payload, None)
                    conn.commit()
                    return payload
                if transport_not_started:
                    if (not delivery.get("front_desk_attachment")
                            or delivery.get("delivery_status") != "proof_unavailable"
                            or delivery.get("submission_attempts") != 0):
                        conn.rollback()
                        return None
                    delivery["front_desk_no_input"] = True
                    _write_tell_envelope(conn, tell_id, payload, settled)
                    conn.commit()
                    return payload
                if delivery.get("front_desk_no_input"):
                    conn.rollback()
                    return None
                if delivery.get("subscription_notice_id") and (not reconcile or prepared_result is not None):
                    conn.rollback()
                    return None
                if prepared_result is not None:
                    from tell_proof import finalize_prepared
                    completed = finalize_prepared(conn, payload, prepared_result)
                    if completed is None:
                        conn.rollback()
                        return None
                    completed.pop("advisor_rule_intent", None)
                    completed.pop("advisor_rule_tombstone", None)
                    for key in ("front_desk_binding", "lane_lead_binding"):
                        if key in delivery:
                            completed["delivery"][key] = delivery[key]
                    if "advisor_rule_intent" in payload:
                        from tell_proof import retained_proof
                        completed["advisor_rule_intent"] = payload["advisor_rule_intent"]
                        if completed["reply"]["submission_confirmed"]:
                            exact = retained_proof(conn, payload)
                            for part in (completed["reply"], completed["delivery"]):
                                for key in ("proof_event_id", "proof_event_at"):
                                    part.pop(key, None)
                                if exact is None:
                                    part.update(delivery_status="committed_pending_proof",
                                                submission_confirmed=False, proof_state="pending",
                                                confirmation_pending=True, confirmation_status="pending",
                                                delivery_ack_at=None, do_not_resubmit=True)
                                else:
                                    part.update(exact)
                            if exact is None:
                                completed["delivery"]["delivered_at"] = None
                    completed["reply"]["ledger_row_id"] = int(row["ledger_row_id"])
                    completed["delivery"]["ledger_row_id"] = int(row["ledger_row_id"])
                    store_exchange.append(conn, completed["delivery"].get("exchange"))
                    final = completed["delivery"]
                    _write_tell_envelope(conn, tell_id, completed, settled, verified=(
                        final.get("delivery_status") == "delivered" and final.get("submission_confirmed") is True))
                    conn.commit()
                    return _decode_tell_envelope(conn.execute(
                        "SELECT rowid AS ledger_row_id,reply,created_at FROM v2_tell_deliveries WHERE tell_id=?",
                        (tell_id,)).fetchone())
                refresh_delivered = reconcile and delivery.get("delivery_status") == "delivered"
                confirm_delivered = (
                    refresh_delivered
                    and reply.get("delivery_status") == "delivered"
                    and reply.get("submission_confirmed") is False
                    and delivery.get("submission_confirmed") is False
                    and reply.get("tell_id") == delivery.get("tell_id") == tell_id
                    and reply.get("to_stream_id") == delivery.get("to_stream_id")
                    and not any(delivery.get(field) for field in (
                        "notification_answer_generation", "subscription_notice_id",
                        "outbound_notice", "outbound_notice_id", "front_desk_attachment",
                        "front_desk_hold_id",
                    ))
                    and "advisor_rule_intent" not in payload
                    and "advisor_rule_tombstone" not in payload
                )
                if refresh_delivered and not confirm_delivered:
                    from tell_proof import retained_proof
                    exact = retained_proof(conn, payload)
                    if exact is None:
                        conn.rollback()
                        return None
                    reply.update(exact)
                    delivery.update(exact)
                    _write_tell_envelope(conn, tell_id, payload, settled, verified=True)
                    conn.commit()
                    return _decode_tell_envelope(conn.execute(
                        "SELECT rowid AS ledger_row_id,reply,created_at FROM v2_tell_deliveries WHERE tell_id=?",
                        (tell_id,)).fetchone())
                if not confirm_delivered and (
                    reply.get("delivery_status") not in COMMITTED_PENDING_PROOF_STATUSES
                    or delivery.get("delivery_status") not in COMMITTED_PENDING_PROOF_STATUSES
                ):
                    conn.rollback()
                    return None

                resolved_proof = proof
                if "advisor_rule_intent" in payload and not reconcile:
                    conn.rollback()
                    return None
                if reconcile:
                    from tell_proof import retained_proof
                    resolved_proof = retained_proof(conn, payload)
                    if resolved_proof is None:
                        conn.rollback()
                        return None

                acknowledged_at = iso_now()
                reply["delivery_status"] = "delivered"
                reply["submission_confirmed"] = True
                reply["delivery_ack_at"] = acknowledged_at
                reply.pop("reason", None)
                if reconcile:
                    reply.update(action_status="committed", action_committed=True,
                                 confirmation_pending=False, confirmation_status="confirmed")
                    delivery.update(action_status="committed", action_committed=True,
                                    confirmation_pending=False, confirmation_status="confirmed")
                    reply["submission_attempts"] = max(1, int(reply.get("submission_attempts") or 0))
                    delivery["submission_attempts"] = reply["submission_attempts"]
                if delivery.get("notification_answer_generation"):
                    reply.update(action_status="committed", action_committed=True,
                                 confirmation_pending=False, confirmation_status="confirmed")
                    # Exact USER proof establishes the one owned input. The
                    # prepared row stays at zero while its outcome is unknown.
                    reply["submission_attempts"] = 1
                    delivery["submission_attempts"] = 1
                delivery["delivery_status"] = "delivered"
                delivery["submission_confirmed"] = True
                delivery["delivered_at"] = acknowledged_at
                delivery["delivery_ack_at"] = acknowledged_at
                if isinstance(resolved_proof, dict):
                    reply.update(resolved_proof)
                    delivery.update(resolved_proof)
                # Proof after deadline settlement is recorded as late_proof; nothing is resent.
                _write_tell_envelope(conn, tell_id, payload, settled, verified=True)
                conn.commit()
                updated = conn.execute(
                    "SELECT rowid AS ledger_row_id, reply, created_at "
                    "FROM v2_tell_deliveries WHERE tell_id=?",
                    (tell_id,),
                ).fetchone()
                return _decode_tell_envelope(updated)
            except Exception:
                conn.rollback()
                raise

        return await self.submit(_op)


    # -- durable spawn outcome (await_spawn answers from here) -------------

    async def set_spawn_outcome(self, host: str, session_name: str, state: str, **fields: Any) -> bool:
        def _op(conn: sqlite3.Connection) -> bool:
            source_fields = dict(fields)
            prior = _decode_spawn_outcome(_row(conn.execute("SELECT * FROM v2_spawn_outcomes WHERE host=? AND session_name=?", (host, session_name)).fetchone()))
            if (prior and prior["state"] == "delivered" and prior.get("request_id") == fields.get("request_id")
                    and (prior.get("delivery_receipt") or {}).get("handoff")):
                # In particular, cancellation between publication and the
                # caller receiving its result cannot demote this receipt.
                return False
            prior_exchange = ((prior or {}).get("delivery_receipt") or {}).get("exchange")
            if prior_exchange and (prior or {}).get("request_id") == fields.get("request_id"):
                source_fields["delivery_receipt"] = {**(fields.get("delivery_receipt") or {}), "exchange": prior_exchange}
            if state == "delivered" and not prior_exchange:
                reservation = _spawn_reservation(conn, host, session_name, str(fields.get("request_id") or ""))
                intent = json.loads((reservation or {}).get("payload") or "{}")
                receipt = dict(fields.get("delivery_receipt") or {})
                if intent.get("brief") and intent.get("exchange_binding"):
                    receipt["exchange"] = store_exchange.source(intent["exchange_binding"], "brief", fields["request_id"], intent["brief"], receipt.get("delivery_ack_at") or receipt.get("delivered_at") or iso_now())
                    source_fields["delivery_receipt"] = receipt
            written = _upsert_spawn_outcome(conn, host, session_name, state, **source_fields)
            if written:
                store_exchange.append(conn, (source_fields.get("delivery_receipt") or {}).get("exchange"))
                if source_fields.get("delivery_receipt"):
                    conn.execute("UPDATE v2_spawn_outcomes SET delivery_receipt=? WHERE host=? AND session_name=?", (json.dumps(source_fields["delivery_receipt"]), host, session_name))
                if state == "delivered" and fields.get("start_thread") and self.on_spawn_delivered is not None:
                    self.on_spawn_delivered(conn, host, session_name, str(fields.get("request_id") or ""), fields["start_thread"])
            conn.commit()
            return written

        return await self.submit(_op)

    async def handoff_successor(self, source_stream_id: str, source_generation: str) -> dict[str, Any] | None:
        """The one successor reserved for this source generation, if any."""
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return _row(conn.execute("SELECT * FROM v2_handoff_successors "
                                     "WHERE source_stream_id=? AND source_generation=?",
                                     (source_stream_id, source_generation)).fetchone())
        return await self.submit(op)

    async def record_handoff_outcome(self, host, session_name, request_id, prior, changes):
        """Only the current revision of this exact delivery can finish."""
        if (prior["successor"], prior["request_id"]) != (f"{host}:{session_name}", request_id):
            raise handoff_receipts.LostClaim

        def op(conn):
            with conn:
                return handoff_receipts.advance_conn(conn, prior, **changes)
        return await self.submit(op)

    async def cancel_reservation_fenced(
        self, host: str, session_name: str, request_id: str,
    ) -> dict[str, Any]:
        """Cancel and persist an immutable request tombstone in the bind transaction.

        Intent-bearing reservations survive as cleanup obligations; an intent-less
        reservation can be released because recording intent now fails closed.
        Bound requests return already_bound, including a concurrent row release."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            if _spawn_cancelled(conn, host, session_name, request_id):
                return {"status": "cancelled"}
            row = _row(conn.execute(
                "SELECT tmux_created, request_id, idempotency_key, request_payload_hash, payload, nonce "
                "FROM v2_stream_reservations WHERE host=? AND session_name=? AND COALESCE(request_id, '')=?",
                (host, session_name, request_id),
            ).fetchone())
            if row is None:
                conn.commit()
                bound = conn.execute(
                    "SELECT 1 FROM sessions WHERE host=? AND session_name=? AND status='open'",
                    (host, session_name),
                ).fetchone()
                if bound is not None:
                    return {"status": "already_bound"}
                return {"status": "no_reservation"}
            if row.get("tmux_created"):
                conn.commit()
                return {"status": "already_bound"}
            conn.execute(
                "DELETE FROM v2_stream_reservations "
                "WHERE host=? AND session_name=? AND COALESCE(request_id, '')=? AND payload IS NULL",
                (host, session_name, request_id),
            )
            _upsert_spawn_outcome(
                conn, host, session_name, "cancelled",
                request_id=row.get("request_id"),
                idempotency_key=row.get("idempotency_key"),
                request_payload_hash=row.get("request_payload_hash"),
                nonce=row.get("nonce"),
                reason="cancelled_before_bind",
            )
            _prune_execution_claims(conn)
            conn.commit()
            return {
                "status": "cancelled",
                "idempotency_key": row.get("idempotency_key"),
                "request_payload_hash": row.get("request_payload_hash"),
            }

        return await self.submit(_op)

    async def commit_tmux_created_fenced(
        self, host: str, session_name: str, *,
        request_id: str, nonce: str | None = None,
        pane_pid: str = "", pane_started_at: str = "", pane_birth: list | None = None,
    ) -> bool:
        """Bind only the owning request and creation nonce, unless cancellation won.

        Absence or a replaced reservation always fails closed. The same CAS is
        used by normal creation and restart adoption before admitting a seat."""
        def _op(conn: sqlite3.Connection) -> bool:
            nonlocal pane_birth
            reservation = _spawn_reservation(conn, host, session_name, request_id, nonce)
            if not reservation:
                return False
            try:
                intent = json.loads(reservation.get("payload") or "{}")
            except ValueError:
                intent = None
            if not isinstance(intent, dict):  # bind as main does; adoption refuses the intent
                log.warning("spawn pane binding keeps payload: reason=unreadable_intent")
                intent, pane_birth = {}, None
            if pane_birth is not None:
                intent["pane_birth"] = pane_birth
            elif "pane_birth" in intent and pane_pid and pane_pid != reservation.get("pane_pid"):
                log.warning("spawn pane binding refused: reason=missing_birth_for_replacement")
                return False  # do not downgrade a proven reservation to text-only
            conn.execute(
                "UPDATE v2_stream_reservations "
                "SET tmux_created=1, " + ("payload=?, " if pane_birth is not None else "") +
                "    pane_pid=COALESCE(?, pane_pid), "
                "    pane_started_at=COALESCE(?, pane_started_at) "
                "WHERE host=? AND session_name=?",
                ((json.dumps(intent),) if pane_birth is not None else ()) +
                (pane_pid or None, pane_started_at or None, host, session_name),
            )
            conn.commit()
            return True

        return await self.submit(_op)

    async def get_spawn_outcome(self, host: str, session_name: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            value = _row(conn.execute(
                "SELECT * FROM v2_spawn_outcomes WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())
            return _decode_spawn_outcome(value)

        return await self.submit(_op)

    async def get_spawn_outcome_by_request_id(
        self, request_id: str, *, host: str | None = None
    ) -> dict[str, Any] | None:
        """Find the terminal spawn outcome when the requester lost its stream id.

        The request id is the durable identity printed in a spawn
        ``reconcile_command``. It must be sufficient to resolve an abandoned or
        indeterminate spawn without first reconstructing ``host:session_name``.

        `host` scopes the lookup: a request id is only per-host unique, so a
        cancel/status on host X must never import another host's row that
        happens to share the id (QA cycle-3 finding [2]). Callers that already
        know the host MUST pass it; the hostless form stays for legacy audit."""
        request_id = str(request_id or "").strip()
        if not request_id:
            return None

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            # Explicit columns: the cancellation table has an extra `nonce`, so
            # `SELECT *` no longer aligns across the UNION (QA cycle-3 luna-[2]).
            sql = (
                f"SELECT * FROM (SELECT {_SPAWN_OUTCOME_COLUMNS} FROM v2_spawn_outcomes UNION ALL "
                f"SELECT {_SPAWN_OUTCOME_COLUMNS} FROM v2_spawn_cancellations) WHERE request_id=?"
            )
            params: tuple[Any, ...] = (request_id,)
            if host is not None:
                sql += " AND host=?"
                params = (request_id, host)
            sql += " ORDER BY updated_at DESC LIMIT 1"
            value = _row(conn.execute(sql, params).fetchone())
            return _decode_spawn_outcome(value)

        return await self.submit(_op)

    async def spawn_cancellations(self, host: str, target: str) -> list[dict[str, Any]]:
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            return [_decode_spawn_outcome(dict(row)) for row in conn.execute(
                "SELECT * FROM v2_spawn_cancellations WHERE host=? "
                "AND (COALESCE(request_id, '')=? OR idempotency_key=?)",
                (host, target, target),
            )]
        return await self.submit(_op)

    async def spawn_cancelled(self, host: str, name: str, request_id: str) -> bool:
        return await self.submit(lambda conn: _spawn_cancelled(conn, host, name, request_id))

    async def owns_spawn_intent(
        self, host: str, name: str, request_id: str, nonce: str,
    ) -> bool:
        return await self.submit(lambda conn: bool(
            (row := _spawn_reservation(conn, host, name, request_id, nonce))
            and row.get("payload") is not None
        ))

    async def admitted_session_names_for_key(
        self, host: str, idempotency_key: str
    ) -> list[str]:
        """Distinct session names admitted for an idempotency key across
        reservations + outcomes (AC9 truthful enumeration). rpc_delivery_
        determinism lane."""
        idempotency_key = str(idempotency_key or "").strip()
        if not idempotency_key:
            return []

        def _op(conn: sqlite3.Connection) -> list[str]:
            names: list[str] = []
            seen: set[str] = set()
            for tbl in ("v2_spawn_outcomes", "v2_stream_reservations", "v2_spawn_cancellations"):
                for r in conn.execute(
                    f"SELECT session_name FROM {tbl} WHERE host=? AND idempotency_key=?",
                    (host, idempotency_key),
                ).fetchall():
                    name = str(r[0])
                    if name not in seen:
                        seen.add(name)
                        names.append(name)
            return sorted(names)

        return await self.submit(_op)

    async def set_spawn_admission_hold(
        self, host: str, *, held_until: float, reason: str = ""
    ) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO v2_spawn_admission_hold (host, held_until, reason, set_at, provider)"
                " VALUES (?,?,?,?,NULL)"
                " ON CONFLICT(host) DO UPDATE SET held_until=excluded.held_until,"
                " reason=excluded.reason, set_at=excluded.set_at, provider=NULL",
                (host, float(held_until), reason or None, time.time()),
            )
            conn.commit()

        await self.submit(_op)

    async def clear_spawn_admission_hold(self, host: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,))
            conn.commit()

        await self.submit(_op)

    async def get_spawn_admission_hold(self, host: str) -> dict[str, Any] | None:
        """Active hold for `host`, or None. An expired hold is swept so a
        forgotten freeze never wedges admission."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = hold_view(conn.execute(
                "SELECT * FROM v2_spawn_admission_hold WHERE host=?", (host,)
            ).fetchone())
            if row is None:
                return None
            if float(row.get("held_until") or 0) < time.time():
                conn.execute("DELETE FROM v2_spawn_admission_hold WHERE host=?", (host,))
                conn.commit()
                return None
            return row

        return await self.submit(_op)

    async def spawn_record_for_key(self, host: str, idempotency_key: str) -> dict[str, Any] | None:
        """Read-only twin of `atomic_claim_or_replay`'s lookup: never reserves."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            outcome = _row(conn.execute(
                f"SELECT * FROM (SELECT {_SPAWN_OUTCOME_COLUMNS} FROM v2_spawn_outcomes UNION ALL "
                f"SELECT {_SPAWN_OUTCOME_COLUMNS} FROM v2_spawn_cancellations) "
                "WHERE host=? AND idempotency_key=? AND state != 'failed' ORDER BY updated_at DESC LIMIT 1",
                (host, idempotency_key),
            ).fetchone())
            if outcome is not None:
                conn.commit()
                return {"kind": "terminal", "row": _decode_spawn_outcome(outcome) or {}}
            reservation = _row(conn.execute(
                "SELECT * FROM v2_stream_reservations WHERE host=? AND idempotency_key=? LIMIT 1",
                (host, idempotency_key),
            ).fetchone())
            conn.commit()
            return {"kind": "in_flight", "row": reservation} if reservation is not None else None

        return await self.submit(_op)

    async def atomic_claim_or_replay(
        self, host: str, session_name: str, *, idempotency_key: str,
        request_payload_hash: str, ttl_s: float, request_id: str = "",
        nonce: str = "", owner_instance_id: str = "", refuse_if_held: bool = False,
        qualification_message: dict[str, Any] | None = None,
        on_claim: Callable[[sqlite3.Connection], None] | None = None,
        commissioner_check: SpawnCommissionerCheck | None = None,
        admission_provider: str | None = None,
        upgrade_canary: dict[str, Any] | None = None,
        upgrade_canary_admits: Callable[..., Any] | None = None,
        execution_spec: str | None = None,
        handoff_source: str | None = None,
        handoff_source_generation: str | None = None,
        successor_generation: str | None = None,
    ) -> dict[str, Any]:
        """Atomically resolve a keyed spawn in ONE single-writer op — closing the
        lookup-then-reserve race that let concurrent / re-fired same-key spawns
        each mint a pane (Multi-fire #4). Returns one of:

        - ``{"status": "replay", "kind": "terminal"|"in_flight", "row": <row>}``
          — this key already resolved (or is in flight); the caller replays that
          session instead of creating a second one.
        - ``{"status": "conflict"}`` — the key is bound to a different payload.
        - ``{"status": "claimed"}`` — this caller won the claim and reserved
          ``session_name``; it proceeds to create.
        - ``{"status": "unavailable"}`` — name live or already reserved.
        - ``{"status": "replacement_unproved", "key": <key>, "successor": <stream>}``
          — a handoff from ``handoff_source`` already claimed this source
          generation, under any key or none.
        - ``{"status": "source_stale"}`` — ``handoff_source_generation`` (the
          caller's authenticated source generation) is not the source's current one.

        Because the whole check+claim runs in the single store thread, N
        concurrent same-key callers see exactly one ``claimed`` and the rest
        ``replay``. rpc_delivery_determinism lane."""
        idempotency_key = str(idempotency_key or "").strip()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            if qualification_message is not None or execution_spec:
                conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            if idempotency_key:
                outcome = _row(conn.execute(
                    f"SELECT * FROM (SELECT {_SPAWN_OUTCOME_COLUMNS} FROM v2_spawn_outcomes UNION ALL "
                    f"SELECT {_SPAWN_OUTCOME_COLUMNS} FROM v2_spawn_cancellations) "
                    "WHERE host=? AND idempotency_key=? AND state != 'failed' ORDER BY updated_at DESC LIMIT 1",
                    (host, idempotency_key),
                ).fetchone())
                existing = outcome
                kind = "terminal"
                if existing is None:
                    reservation = _row(conn.execute(
                        "SELECT * FROM v2_stream_reservations WHERE host=? AND idempotency_key=? "
                        "AND (expires_at >= ? OR tmux_created=1 OR payload IS NOT NULL) LIMIT 1",
                        (host, idempotency_key, now),
                    ).fetchone())
                    existing = reservation
                    kind = "in_flight"
                if existing is not None:
                    recorded_hash = str(existing.get("request_payload_hash") or "")
                    if recorded_hash and request_payload_hash and recorded_hash != request_payload_hash:
                        conn.commit()
                        return {"status": "conflict"}
                    if kind == "terminal":
                        existing = _decode_spawn_outcome(existing) or {}
                    conn.commit()
                    return {"status": "replay", "kind": kind, "row": existing}
            source_generation = None
            if handoff_source:
                # Only an admitted replay above may reuse a claimed attempt.
                # A missing outcome, pane or process never proves the earlier
                # attempt made no seat, so it grants nothing here.
                source_host, _, source_name = handoff_source.partition(":")
                row = conn.execute("SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?",
                                   (source_host, source_name)).fetchone()
                source_generation = str(row[0]) if row else ""
                if handoff_source_generation and handoff_source_generation != source_generation:
                    conn.commit()
                    return {"status": "source_stale"}
                prior = conn.execute("SELECT idempotency_key, host, session_name FROM v2_handoff_successors "
                                     "WHERE source_stream_id=? AND source_generation=?",
                                     (handoff_source, source_generation)).fetchone()
                if prior:
                    conn.commit()
                    return {"status": "replacement_unproved", "key": prior[0], "successor": f"{prior[1]}:{prior[2]}"}
            # A NEW keyed admission during an active hold is refused in the SAME
            # serialized txn that would otherwise claim it (QA cycle-3 astra-[3]);
            # the already-admitted-key replay resolved above is unaffected, so an
            # interrupted caller's retry still gets its seat during a deploy hold.
            qualification = None
            if qualification_message is not None:
                import qualification_admission
                qualification = qualification_admission.active_cell(conn, qualification_message, now)
                if (qualification is None or qualification_message["host"] != host
                        or qualification_message["request_id"] != request_id
                        or qualification_message["idempotency_key"] != idempotency_key
                        or qualification_message["session_name"] != session_name):
                    conn.commit()
                    return {"status": "frozen"}
            if execution_spec:
                from work_attendance import require_start
                require_start(conn, execution_spec)
            canary = None
            if refuse_if_held and qualification is None and _admission_held(conn, host, now, admission_provider):
                canary = _canary_admitted(conn, upgrade_canary_admits, upgrade_canary, now, host, session_name)
            if _initial_admission_paused(conn) or (refuse_if_held and _admission_held(conn, host, now, admission_provider)
                                                   and qualification is None and canary is None):
                conn.commit()
                return {"status": "frozen"}
            # No prior claim for this key (or keyless): reserve exactly as
            # reserve_stream_id does, atomically in this same op.
            conn.execute(
                "DELETE FROM v2_stream_reservations "
                "WHERE expires_at < ? AND tmux_created = 0 AND payload IS NULL", (now,)
            )
            _prune_execution_claims(conn)
            live = conn.execute(
                "SELECT 1 FROM sessions WHERE host=? AND session_name=? AND status='open'",
                (host, session_name),
            ).fetchone()
            if live is not None:
                conn.commit()
                return {"status": "unavailable"}
            try:
                _insert_stream_reservation(
                    conn, host=host, session_name=session_name, request_id=request_id,
                    expires_at=now + ttl_s, nonce=nonce,
                    owner_instance_id=owner_instance_id,
                    idempotency_key=idempotency_key,
                    request_payload_hash=request_payload_hash, now=now,
                    commissioner_check=commissioner_check, execution_spec=execution_spec,
                )
            except sqlite3.IntegrityError:
                conn.commit()
                return {"status": "unavailable"}
            except BaseException:
                conn.rollback()
                raise
            with conn:
                if on_claim is not None:
                    on_claim(conn)
                if source_generation is not None:
                    # The lookup above proved this source generation unclaimed.
                    conn.execute("INSERT INTO v2_handoff_successors (source_stream_id, source_generation, host, "
                                 "session_name, successor_generation, request_id, idempotency_key, claimed_at) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (handoff_source, source_generation, host, session_name,
                                  str(successor_generation or ""), str(request_id or ""), idempotency_key, now))
                if qualification is not None:
                    qualification_admission.claim(conn, qualification, qualification_message)
            return {"status": "claimed"}

        return await self.submit(_claim_transaction(_op))

    # -- operator-designated lifecycle authority ---------------------------

    async def consent_notifications(self, auth=None, registry=None) -> list[dict[str, Any]]:
        def _op(conn):
            from _shared import operator_auth
            import store_consent_offers as offers
            import store_consent_intents as intents
            if registry is None or not auth:
                return []
            try:
                with operator_auth.file_lock(registry.path.with_suffix(registry.path.suffix + ".lock")):
                    credentials = dict(registry.load().credentials)
            except operator_auth.OperatorRegistryUnavailable:
                # This optional read surface must not turn registry loss into a
                # failure of hello or ordinary notifications. Mutation admission
                # retains its separate registry-required path; never reuse an
                # earlier credential snapshot to authorize consent projection.
                now = time.monotonic()
                if now >= getattr(self, "_consent_projection_warn_after", 0.0):
                    log.warning("consent projection unavailable: registry unavailable; returning empty set")
                    self._consent_projection_warn_after = now + 60.0
                return []
            try:
                actor = consent.principal(conn, auth, credentials)
            except consent.ConsentError:
                return []
            cid = actor['identity'].removeprefix('operator:')
            mobile = actor['kind'] == 'operator' and auth.get('connection_client') == 'pentacle-mobile'
            host = actor['kind'] == 'operator' and auth.get('connection_client') == 'pentacle'
            records = []
            if mobile and offers.support(conn, cid, 'consent_enrollment_offer_v1'):
                for raw, in conn.execute('SELECT data FROM v2_consent_offers WHERE credential_id=? ORDER BY expires_at DESC LIMIT 20', (cid,)):
                    row = json.loads(raw)
                    records.append(offers.notification(offers.view(conn, row)))
                for oid, in conn.execute('SELECT offer_id FROM v2_consent_security_notices WHERE credential_id=?', (cid,)):
                    records.append({'notification_id': 'consent-security:' + oid, 'producer': 'consent.security.v1',
                        'title': 'Approval key setup conflict', 'body': 'Ask this host to review or revoke this Approval key.',
                        'state': 'open', 'severity': 'warning', 'actions': [{'kind':'consent_security','action_id':'review'}], 'offer_id': oid,
                        'host_id': offers.load(conn, oid)['host_id']})
            if mobile and offers.support(conn, cid, 'consent_open_v1') or host:
                for raw, in conn.execute('SELECT data FROM v2_consent_intents ORDER BY expires_at DESC LIMIT 100'):
                    row = json.loads(raw)
                    if intents.visible(row, actor, auth):
                        record = intents.notification(intents.view(row))
                        if host: record['consent'].pop('audience_key_ids', None)
                        records.append(record)
            if host:
                for oid, in conn.execute('SELECT offer_id FROM v2_consent_security_notices'):
                    records.append({'notification_id': 'consent-security:' + oid, 'producer': 'consent.security.v1',
                        'title': 'Approval key setup conflict', 'body': 'Review the targeted setup offer; revoke from the host if needed.',
                        'state': 'open', 'severity': 'warning', 'actions': [{'kind':'consent_security','action_id':'review'}], 'offer_id': oid,
                        'host_id': offers.load(conn, oid)['host_id']})
            return records
        return await self.submit(_op)

    @staticmethod
    def consent_expire_probe(conn) -> bool:
        """Whether `consent_expire` has work: its writer step asks this first, and its loop asks it
        on the feature reader before taking a writer turn."""
        return conn.execute("SELECT 1 WHERE EXISTS (SELECT 1 FROM v2_consent_offers WHERE state='pending') "
                            "OR EXISTS (SELECT 1 FROM v2_consent_intents WHERE state='pending') "
                            "OR EXISTS (SELECT 1 FROM v2_consent_challenges WHERE state='pending' AND expires_at<=?)",
                            (time.time(),)).fetchone() is not None

    async def consent_expire(self, registry: Any, protected_role='assistant') -> list[dict[str, Any]]:
        def _op(conn):
            if not self.consent_expire_probe(conn):
                return []
            try:
                from _shared import operator_auth
                import store_consent_offers as offers
                import store_consent_intents as intents
                with operator_auth.file_lock(registry.path.with_suffix(registry.path.suffix + ".lock")):
                    credentials = dict(registry.load().credentials)
                    now = time.time()
                conn.execute("BEGIN IMMEDIATE")
                changed = []
                for raw, in conn.execute("SELECT data FROM v2_consent_offers WHERE state='pending'").fetchall():
                    row = json.loads(raw)
                    state = 'expired' if row['expires_at'] <= now else None
                    if not state:
                        try: offers.valid_binding(conn, row, credentials)
                        except consent.ConsentError: state = 'superseded'
                    if state:
                        row['state'] = state; offers.save(conn, row)
                        consent.audit(conn, 'consent_key.expire', row['offer_id'], {'kind': 'server'}, now, state)
                        changed.append(offers.notification(offers.view(conn, row)))
                for raw, in conn.execute("SELECT data FROM v2_consent_intents WHERE state='pending'").fetchall():
                    row = json.loads(raw)
                    state = 'expired' if row['expires_at'] <= now else None
                    if not state:
                        try: intents.validate_parent(conn, row, credentials, protected_role)
                        except consent.ConsentError: state = 'superseded'
                    if state:
                        intents.terminal(conn, row, state)
                        consent.audit(conn, 'consent.expire', row['request_id'], {'kind': 'server'}, now, state)
                        changed.append(intents.notification(intents.view(row)))
                conn.execute("UPDATE v2_consent_challenges SET state='expired' WHERE state='pending' AND expires_at<=?", (now,))
                conn.commit()
                return changed
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    @staticmethod
    def consent_push_due_probe(conn) -> bool:
        """Whether `consent_push_due` has work, asked as `consent_expire_probe` is."""
        return conn.execute("SELECT 1 FROM v2_consent_push_jobs WHERE state IN ('pending','retry','receipt') "
                            "AND next_at<=? LIMIT 1", (time.time(),)).fetchone() is not None

    async def consent_push_due(self, registry, protected_role):
        def _op(conn):
            if not self.consent_push_due_probe(conn):
                return []
            from _shared import operator_auth
            import store_consent_push as push
            with operator_auth.file_lock(registry.path.with_suffix(registry.path.suffix + '.lock')):
                credentials = dict(registry.load().credentials)
            jobs = push.due(conn, credentials, time.time(), protected_role)
            conn.commit()
            return jobs
        return await self.submit(_op)

    async def consent_push_finish(self, job, outcome):
        def _op(conn):
            import store_consent_push as push
            push.finish(conn, job, outcome, time.time()); conn.commit()
        return await self.submit(_op)

    async def consent_operation(self, verb: str, msg: dict[str, Any], auth: dict[str, Any],
                                registry: Any, protected_role: str) -> dict[str, Any]:
        """Callers hold authority_lock except for credential-only client support.
        Registry snapshot and effects stay in the worker.

        Registry revocation linearizes at this locked snapshot, not at commit.
        Refusals commit only their audit (and an admitted expiry), never a grant.
        """
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            try:
                from _shared import operator_auth
                snapshot_at = time.time()
                try:
                    with operator_auth.file_lock(registry.path.with_suffix(registry.path.suffix + ".lock")):
                        credentials = dict(registry.load().credentials)
                        snapshot_at = time.time()
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("SAVEPOINT consent_effect")
                    if verb.startswith("consent_key."):
                        result = consent.key_operation(conn, verb, msg, auth, credentials, snapshot_at)
                    else:
                        result = consent.transition(conn, verb, msg, auth, credentials, snapshot_at, protected_role)
                    conn.execute("RELEASE consent_effect")
                    refusal_code = "consent_pending_exists" if result.get("code") == "consent_pending_exists" else None
                    consent.audit(conn, verb, msg.get("challenge_id") or msg.get("offer_id") or msg.get("intent_id") or (result.get("offer") or {}).get("offer_id") or (result.get("intent") or {}).get("request_id"),
                                  {"identity": auth.get("operator_principal") or auth.get("stream_id")},
                                  snapshot_at, "refused" if refusal_code else "applied", refusal_code)
                except (consent.ConsentError, lifecycle_authority.AuthorityError) as exc:
                    conn.execute("ROLLBACK TO consent_effect")
                    conn.execute("RELEASE consent_effect")
                    if getattr(exc, 'security_notice', None):
                        oid, cid = exc.security_notice
                        conn.execute('INSERT OR IGNORE INTO v2_consent_security_notices VALUES (?,?,?)', (oid, cid, time.time()))
                    consent.audit(conn, verb, msg.get("challenge_id") or msg.get("offer_id") or msg.get("intent_id"),
                                  {"identity": auth.get("operator_principal") or auth.get("stream_id")},
                                  snapshot_at, "refused", exc.code)
                    conn.commit()
                    raise
                except operator_auth.OperatorRegistryUnavailable as exc:
                    conn.rollback()
                    consent.audit(conn, verb, msg.get("challenge_id"), {}, snapshot_at,
                                  "refused", "consent_registry_unavailable")
                    conn.commit()
                    raise consent.ConsentError("consent_registry_unavailable") from exc
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    async def consent_approve_and_mutate(self, msg: dict[str, Any], auth: dict[str, Any],
                                         registry: Any, protected_role: str) -> dict[str, Any]:
        return await self.consent_operation("consent.approve", msg, auth, registry, protected_role)

    async def lifecycle_authority_mutate(
        self, msg: dict[str, Any], auth: dict[str, Any], protected_role: str,
    ) -> dict[str, Any]:
        """Atomic designation or revocation; a refusal commits only its audit row."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            if msg.get('retire_fd_generation') is True:
                try:
                    return host_transfer.transaction(conn, lambda c: host_transfer.emergency_revoke(c,msg,auth,protected_role))
                except (host_transfer.TransferError, lifecycle_authority.AuthorityError) as exc:
                    host_transfer.audit(conn,None,'fd_revoke_refused',code=exc.code)
                    conn.commit()
                    raise
            if auth.get('_emergency_verified') and conn.execute(
                    'SELECT 1 FROM v2_host_transfer_revoke_receipts WHERE request_id=?',(msg.get('request_id'),)).fetchone():
                raise lifecycle_authority.AuthorityError('authority_request_conflict')
            try:
                receipt = lifecycle_authority.mutate(conn, msg, auth, protected_role)
            except lifecycle_authority.AuthorityError:
                conn.commit()
                raise
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            return receipt

        return await self.submit(_op)

    async def lifecycle_authority_current(self) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            grant = lifecycle_authority.current(conn)
            conn.commit()
            return grant

        return await self.submit(_op)

    async def lifecycle_authority_effective(self) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            readback = lifecycle_authority.effective(conn, lifecycle_authority.configured(conn))
            conn.commit()
            return readback

        return await self.submit(_op)

    async def lifecycle_authority_activate(self) -> bool:
        """Idempotent front-desk policy activation audit (daemon startup)."""
        def _op(conn: sqlite3.Connection) -> bool:
            try:
                written = lifecycle_authority.activate_front_desk_policy(conn, lifecycle_authority.configured(conn))
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            return written

        return await self.submit(_op)

    async def lifecycle_authority_project_for_rollback(self, request_id: str) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            front_desk = lifecycle_authority.configured(conn)
            if not front_desk:
                raise lifecycle_authority.AuthorityError("front_desk_unconfigured")
            conn.execute("BEGIN IMMEDIATE")
            try:
                receipt = lifecycle_authority.project_for_rollback(conn, front_desk, request_id)
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            return receipt

        return await self.submit(_op)

    async def lifecycle_authority_target(self, stream_id: str, protected_role: str) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            readback = lifecycle_authority.target_readback(conn, stream_id, protected_role)
            conn.commit()
            return readback

        return await self.submit(_op)

    async def lifecycle_authority_holder(self, stream_id: str, generation: str | None) -> bool:
        def _op(conn: sqlite3.Connection) -> bool:
            held = lifecycle_authority.holder_is(conn, stream_id, generation)
            conn.commit()
            return held

        return await self.submit(_op)

    async def lifecycle_authority_audit_rows(self, target_stream_id: str | None = None,
                                             limit: int = 20) -> list[dict[str, Any]]:
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            where, params = ("WHERE target_stream_id=?", [target_stream_id]) if target_stream_id else ("", [])
            cur = conn.execute(f"SELECT * FROM v2_lifecycle_authority_audit {where} "
                               "ORDER BY id DESC LIMIT ?", (*params, limit))
            rows = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]
            conn.commit()
            return rows

        return await self.submit(_op)

    async def handoff_custody_move(
        self, source: str, source_generation: str, target: str, target_generation: str,
        transferred_questions: frozenset[str] = frozenset(), *, record=None,
    ) -> dict[str, Any]:
        """Unclaimed notices and live advisory holds follow a handoff in one transaction."""
        return await self.submit(lambda conn: host_transfer.handoff_custody_move_conn(
            conn, source, source_generation, target, target_generation, transferred_questions, record=record))

    async def lifecycle_authority_carry_on_handoff(
        self, source: str, source_generation: str, successor: str,
        successor_generation: str, protected_role: str, *, handoff=None,
    ) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            try:
                if handoff and (handoff["stage"] != "authority_carry" or
                        (source, source_generation, successor, successor_generation) !=
                        (handoff["predecessor"], handoff["source_generation"],
                         handoff["successor"], handoff["successor_generation"])):
                    raise handoff_receipts.LostClaim
                if handoff and lifecycle_authority.current(conn) != handoff["authorization"]["grant"]:
                    raise handoff_receipts.Stop("handoff_grant_changed")
                moved = lifecycle_authority.carry_on_handoff(
                    conn, source, source_generation, successor, successor_generation, protected_role)
                # Front-desk mode has nothing to carry, so the step settles
                # in this transaction. A refused legacy carry stays unsettled.
                if handoff and (moved or lifecycle_authority.configured(conn)):
                    handoff_receipts.advance_conn(conn, handoff, stage="receipt",
                        **({"carried_grant": lifecycle_authority.current(conn)} if moved else {}),
                        steps={**handoff["steps"], "authority_carry": "done"})
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            return moved

        return await self.submit(_op)

    async def record_assistant_handoff_receipt(
        self, host: str, key: str, source: str, source_generation: str,
        token_hash: str, payload_hash: str, successor_name: str,
    ) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            lifecycle_authority.record_handoff_receipt(
                conn, host, key, source, source_generation, token_hash, payload_hash, successor_name)
            conn.commit()

        await self.submit(_op)

    async def retired_assistant_handoff_receipt(
        self, host: str, key: str, owner: dict[str, Any], payload_hash: str,
    ) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            try:
                return lifecycle_authority.retired_handoff_receipt(conn, host, key, owner, payload_hash)
            finally:
                conn.commit()

        return await self.submit(_op)

    # -- durable report ledger (B9) ----------------------------------------

    async def put_report(
        self,
        fields: dict[str, Any],
        *,
        routing_snapshot: dict[str, Any] | None = None,
        qa_attestation_mode: str = "warn",
        status_context: dict[str, Any] | None = None,
        announce: bool = True,
        _cancel_owner: asyncio.Task | None = None,
        advisor_actor: tuple[str, str] | None = None,
        advisor_binding_conn=None,
        reading: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist one validated report and return the stored row.

        Ingest is idempotent on `report_id`: a retried `report` returns the row
        already written rather than a second ledger row. The row is the answer
        `await_report` will give, so it is written whole — the caller has
        already validated it and nothing here is allowed to drop a field.

        ``routing_snapshot`` is the complete source snapshot observed immediately
        before this write. The worker re-reads that source in the same serialized
        store boundary and refuses a changed source before inserting anything.
        """

        fields, routing_snapshot = copy.deepcopy(fields), copy.deepcopy(routing_snapshot)
        from _shared.report_payload_v1 import is_advisor_rule_report
        from sessions import VerbError
        advisor_variant = is_advisor_rule_report(fields)
        if advisor_variant and (advisor_actor is None or advisor_binding_conn is None):
            raise VerbError("advisor_rule_advisor_unverified", "verified retained advisor required")

        def capture(conn):
            reporter = _session_for_stream_conn(conn, str(fields.get("from_stream_id") or ""))
            attestation = fields.get("qa_attestation")
            qa_id = attestation.get("stream_id") if isinstance(attestation, dict) else None
            report_id = attestation.get("report_id") if isinstance(attestation, dict) else None
            reviewer = _session_for_stream_conn(conn, qa_id) if qa_id else None
            report = conn.execute("SELECT * FROM v2_reports WHERE report_id=?", (report_id,)).fetchone() if report_id else None
            return (spec_binding_source(reporter), spec_binding_source(reviewer), dict(report) if report else None)

        def replay(conn):
            row = conn.execute("SELECT * FROM v2_reports WHERE report_id=?", (fields["report_id"],)).fetchone()
            if row is None:
                return None
            stored = _report_row(row, include_advisor_rule=advisor_variant)
            if not _report_replay_matches(stored, fields):
                raise ReportReplayConflict(str(fields["report_id"]))
            if advisor_variant:
                if (stored["from_stream_id"], stored["session_generation"]) != advisor_actor:
                    raise VerbError("advisor_rule_advisor_unverified", "report authorship generation differs")
                if stored.pop("advisor_rule_accept", None) is None:
                    raise VerbError("advisor_rule_event_unverified", "report has no durable advisor acceptance")
            stored["_report_inserted"] = False
            return stored

        def _put(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = replay(conn)
            if existing is not None:
                return existing
            advisor_accept = None
            if advisor_variant:
                advisor_accept = _advisor_rule_accept_conn(
                    conn, fields["extras"]["advisor_rule"], advisor_actor, advisor_binding_conn,
                )
            if capture(conn) != source:
                raise SpecInputsUnavailable("spec_inputs_changed")
            if not _complete_report_provenance(routing_snapshot, fields):
                raise ReportProvenanceUnavailable(routing_snapshot)
            stream_id = str(fields.get("from_stream_id") or "")
            host, _, session_name = stream_id.partition(":")
            current_row = None
            if host and session_name:
                current_row = conn.execute(
                    "SELECT s.created_at, s.status, s.requested_model, s.requested_effort, "
                    "s.effective_model, s.effective_effort, s.qualified_spec_ids, "
                    "g.generation AS session_generation "
                    "FROM sessions s LEFT JOIN v2_session_generations g "
                    "ON g.host=s.host AND g.session_name=s.session_name "
                    "WHERE s.host=? AND s.session_name=?",
                    (host, session_name),
                ).fetchone()
            current = dict(current_row) if current_row is not None else None
            agent_stop.gate_report(conn, stream_id, current, reading)
            tuple_fields = (
                "requested_model", "requested_effort", "effective_model", "effective_effort",
            )
            changed = current is None or (
                str((current or {}).get("created_at") or "")
                != str(routing_snapshot.get("generation") or "")
            ) or (
                str((current or {}).get("session_generation") or "")
                != str(routing_snapshot.get("session_generation") or "")
            ) or any(
                str((current or {}).get(field) or "")
                != str(routing_snapshot.get(field) or "")
                for field in tuple_fields
            ) or (
                normalize_spec_ids((current or {}).get("qualified_spec_ids"))
                != normalize_spec_ids(routing_snapshot.get("qualified_spec_ids"))
            )
            if changed:
                raise ReportProvenanceChanged(routing_snapshot, current)
            stored_fields = dict(fields)
            checkpoint = (stored_fields.get("extras") or {}).get("work_checkpoint")
            if stored_fields.get("completion_kind") == "implementation_ready" and checkpoint:
                # The coherent file snapshot must still belong to this exact
                # assignment/generation at the report commit. Replay returned above.
                if (checkpoint.get("spec_id") != effective_assignment(source[0])
                        or checkpoint.get("session_generation") != (current or {}).get("session_generation")):
                    raise SpecInputsUnavailable("checkpoint_assignment_changed")
            usage_row = _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
            ).fetchone())
            stored_fields["usage_snapshot"] = usage_row["usage"]
            accepted_at = time.time()
            from work_report_freshness import apply_report_gate
            apply_report_gate(conn, stored_fields, usage_row, status_context or {}, accepted_at)
            stored_fields.update({
                "session_generation": str(routing_snapshot["session_generation"]),
                "effective_model": routing_snapshot.get("effective_model"),
                "effective_effort": routing_snapshot.get("effective_effort"),
                "provenance_version": "v1",
                "provenance_generation": str(routing_snapshot["session_generation"]),
                "provenance_qualified_spec_ids": normalize_spec_ids(
                    routing_snapshot.get("qualified_spec_ids"),
                ),
                "provenance_routing_integrity": routing_snapshot.get("routing_integrity"),
                "provenance_requested_model": routing_snapshot.get("requested_model"),
                "provenance_requested_effort": routing_snapshot.get("requested_effort"),
                "provenance_effective_model": routing_snapshot.get("effective_model"),
                "provenance_effective_effort": routing_snapshot.get("effective_effort"),
            })
            validation = _qa_attestation_validation_conn(
                conn,
                reporting_stream_id=str(stored_fields.get("from_stream_id") or ""),
                completion_kind=stored_fields.get("completion_kind"),
                attestation=stored_fields.get("qa_attestation"),
                mode=qa_attestation_mode,
                canonical_spec_identity=lookup,
            )
            if qa_attestation_mode == "enforce" and validation and validation["state"] == "unverified":
                raise QAAttestationUnverified(validation)
            stored_fields["qa_attestation_validation"] = validation
            from store_qa import QaError
            try:
                self.model_routing.validate_verdict(
                    conn, usage_row, stored_fields,
                    authenticated_generation=(status_context or {}).get("authenticated_generation"))
            except QaError as exc:
                from sessions import VerbError
                raise VerbError(exc.code, str(exc), **exc.extra) from None
            values = [_enc_report(col, stored_fields.get(col)) for col in REPORT_COLUMNS]
            inserted = conn.execute(
                f"INSERT INTO v2_reports ({','.join(REPORT_COLUMNS)}, created_at, advisor_rule_accept)"
                f" VALUES ({','.join('?' * len(REPORT_COLUMNS))}, ?, ?)"
                " ON CONFLICT(report_id) DO NOTHING",
                [*values, accepted_at, json.dumps(advisor_accept, separators=(",", ":")) if advisor_accept else None],
            ).rowcount == 1
            stored = _report_row(conn.execute(
                "SELECT * FROM v2_reports WHERE report_id=?", (stored_fields["report_id"],)
            ).fetchone())
            if stored is not None and not inserted and not _report_replay_matches(stored, fields):
                raise ReportReplayConflict(str(fields["report_id"]))
            if inserted and stored is not None:
                from store_work_lanes import record_latest_report_conn
                stored["_latest_report_changed"] = record_latest_report_conn(
                    conn, stored, bindings=usage_row["spec_binding_provenance"])
                if self.report_accepted_projection is not None:
                    self.report_accepted_projection(conn, stored)
                binding = store_exchange.direct_pair(conn, stream_id, stored.get("to_stream_id"))
                text = "\n".join(str(part) for part in (stored.get("summary"), *(finding.get(key) for finding in stored.get("findings") or [] for key in ("where", "issue", "suggested_fix"))) if part)
                observation = store_exchange.source(binding, "report", stored["report_id"], text, stored["ingested_at"])
                store_exchange.append(conn, observation)
                conn.execute("UPDATE v2_reports SET exchange_json=? WHERE report_id=?", (json.dumps(observation), stored["report_id"]))
                live = store_exchange.session(conn, stream_id)
                if live and live["status"] == "open" and live["generation"] == stored["session_generation"]:
                    conn.execute("INSERT INTO v2_agent_report_state VALUES (?,?,?,?) ON CONFLICT(stream_id) DO UPDATE SET generation=excluded.generation,status=excluded.status,ts=CASE WHEN v2_agent_report_state.generation=excluded.generation AND (v2_agent_report_state.status=excluded.status OR (v2_agent_report_state.status IN ('done','aborted') AND excluded.status IN ('done','aborted'))) THEN v2_agent_report_state.ts ELSE excluded.ts END", (stream_id, stored["session_generation"], stored["status"], stored["ingested_at"]))
            if inserted and stored is not None and stored["status"] in {"done", "error", "aborted"}:
                # A real report has higher trust than a close outcome. Keep the
                # report insert and await-result promotion in one store-thread
                # transaction so a close/report race has one durable winner.
                _resolve_awaiters_for_report_conn(conn, stored)
            # D2 composes the accepted-report transaction; D1 append stays before this hook.
            with conn:
                if inserted and stored is not None and announce:
                    stored["_watch_notice_created"] = report_watch_conn(conn, stored)
            conn.commit()
            if stored is not None:
                stored["_report_inserted"] = inserted
            return stored

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return _put(conn)

        existing = await self.submit(replay)
        if existing is not None:
            return existing
        for attempt in range(2):
            source = await self.submit(capture)
            ids = []
            if fields.get("completion_kind") == "implementation_ready" and qa_attestation_mode != "off" and fields.get("qa_attestation") is not None:
                for row in source[:2]:
                    row = row or {}
                    ids.extend(normalize_spec_ids(row.get("qualified_spec_ids") or row.get("spec_ids"), row.get("spec_id")))
            try:
                lookup = await self._resolve_spec_inputs(ids, warn_single=qa_attestation_mode == "warn")
                # A stop of this agent is stored before this commit, or after it.
                async with self.agents.lock(str(fields.get("from_stream_id") or "")):
                    return await self._submit_spec_commit(_op, cancel_owner=_cancel_owner)
            except SpecInputsUnavailable:
                if attempt:
                    raise ReportProvenanceUnavailable(routing_snapshot) from None


    # -- durable awaiters (C5) --------------------------------------------

    async def register_awaiter(
        self, stream_id: str, msg_id: int | None,
    ) -> dict[str, Any]:
        """Record an await before its caller parks an asyncio future.

        Registration is also the late-awaiter recovery path: a terminal report
        or a confirmed-closed target is converted to a durable result in the
        same transaction that observes it. A reopened host/session name gets a
        fresh generation key and cannot inherit the predecessor's close result.
        """
        target_msg_id = _awaiter_target_msg_id(msg_id)

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            generation, terminal = _awaiter_session_state_conn(conn, stream_id)
            existing = conn.execute(
                "SELECT * FROM v2_awaiters "
                "WHERE stream_id=? AND session_generation=? AND target_msg_id=?",
                (stream_id, generation, target_msg_id),
            ).fetchone()
            report = _report_for_awaiter_conn(conn, stream_id, target_msg_id)
            now = iso_now()
            if report is not None:
                _write_awaiter_report_conn(
                    conn, stream_id, generation, target_msg_id, report, now,
                )
            elif existing is None:
                outcome = "closed_without_report" if terminal else "pending"
                conn.execute(
                    "INSERT INTO v2_awaiters "
                    "(stream_id,session_generation,target_msg_id,outcome,reason,requested_at,resolved_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        stream_id, generation, target_msg_id, outcome,
                        "target_closed_without_report" if terminal else None,
                        now, now if terminal else None,
                    ),
                )
            elif existing["outcome"] == "pending" and terminal:
                conn.execute(
                    "UPDATE v2_awaiters SET outcome='closed_without_report', "
                    "reason=?, resolved_at=? WHERE awaiter_id=?",
                    ("target_closed_without_report", now, existing["awaiter_id"]),
                )
            row = conn.execute(
                "SELECT * FROM v2_awaiters "
                "WHERE stream_id=? AND session_generation=? AND target_msg_id=?",
                (stream_id, generation, target_msg_id),
            ).fetchone()
            conn.commit()
            return _awaiter_row(conn, row)

        return await self.submit(_op)

    async def get_awaiter_result(
        self, stream_id: str, msg_id: int | None,
    ) -> dict[str, Any] | None:
        """Read the current-generation durable await result, if registered."""
        target_msg_id = _awaiter_target_msg_id(msg_id)

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            generation, _terminal = _awaiter_session_state_conn(conn, stream_id)
            row = conn.execute(
                "SELECT * FROM v2_awaiters "
                "WHERE stream_id=? AND session_generation=? AND target_msg_id=?",
                (stream_id, generation, target_msg_id),
            ).fetchone()
            return _awaiter_row(conn, row)

        return await self.submit(_op)

    async def resolve_awaiters_on_close(
        self, stream_id: str, *, session_generation: str | None = None,
        reason: str = "confirmed_dead_close",
    ) -> list[dict[str, Any]]:
        """Resolve pending awaiters after a confirmed-dead lifecycle close.

        The report lookup is inside the same SQLite transaction as the
        close-result write. If a terminal report was durably ingested first it
        wins; otherwise the one await row becomes `closed_without_report`.
        """
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            generation = session_generation
            if generation is None:
                generation, _terminal = _awaiter_session_state_conn(conn, stream_id)
            rows = conn.execute(
                "SELECT * FROM v2_awaiters WHERE stream_id=? AND outcome='pending' "
                "AND session_generation IN (?, '') ORDER BY awaiter_id",
                (stream_id, generation),
            ).fetchall()
            outcomes: list[dict[str, Any]] = []
            now = iso_now()
            for row in rows:
                target_msg_id = int(row["target_msg_id"])
                report = _report_for_awaiter_conn(conn, stream_id, target_msg_id)
                if report is not None:
                    _write_awaiter_report_conn(
                        conn, stream_id, str(row["session_generation"] or generation),
                        target_msg_id, report, now,
                    )
                else:
                    conn.execute(
                        "UPDATE v2_awaiters SET outcome='closed_without_report', "
                        "reason=?, resolved_at=? WHERE awaiter_id=? AND outcome='pending'",
                        (reason, now, row["awaiter_id"]),
                    )
                updated = conn.execute(
                    "SELECT * FROM v2_awaiters WHERE awaiter_id=?",
                    (row["awaiter_id"],),
                ).fetchone()
                outcomes.append(_awaiter_row(conn, updated))
            conn.commit()
            return outcomes

        return await self.submit(_op)

    async def resolve_closed_awaiters(self, *, limit: int = 500) -> list[dict[str, Any]]:
        """Re-drive pending rows whose child is durably terminal/dead.

        An explicitly open session always wins over stale reap metadata, which
        is the live-worker exclusion. The join also lets a restart recover a
        closed row before an in-memory callback can run.
        """
        cap = max(1, int(limit))

        def select_pending(conn: sqlite3.Connection, cap: int) -> sqlite3.Cursor:
            return conn.execute(
                "SELECT a.* FROM v2_awaiters a "
                "LEFT JOIN sessions s ON s.host || ':' || s.session_name = a.stream_id "
                "LEFT JOIN session_reap r ON r.stream_id = a.stream_id "
                "LEFT JOIN v2_session_generations g "
                "ON g.host=s.host AND g.session_name=s.session_name "
                "WHERE a.outcome='pending' "
                "AND ("
                "  (s.status IS NOT NULL AND s.status <> 'open' "
                "   AND a.session_generation IN (COALESCE(g.generation, ''), '')) "
                "  OR (s.status IS NULL AND r.reap_status='reaped')"
                ") ORDER BY a.awaiter_id LIMIT ?",
                (cap,),
            )

        def has_pending(conn: sqlite3.Connection) -> bool:
            with closing(select_pending(conn, 1)) as rows:
                return rows.fetchone() is not None

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = select_pending(conn, cap).fetchall()
            outcomes: list[dict[str, Any]] = []
            now = iso_now()
            for row in rows:
                target_msg_id = int(row["target_msg_id"])
                report = _report_for_awaiter_conn(conn, row["stream_id"], target_msg_id)
                if report is not None:
                    _write_awaiter_report_conn(
                        conn, row["stream_id"], row["session_generation"],
                        target_msg_id, report, now,
                    )
                else:
                    conn.execute(
                        "UPDATE v2_awaiters SET outcome='closed_without_report', "
                        "reason='terminal_session_without_report', resolved_at=? "
                        "WHERE awaiter_id=? AND outcome='pending'",
                        (now, row["awaiter_id"]),
                    )
                updated = conn.execute(
                    "SELECT * FROM v2_awaiters WHERE awaiter_id=?",
                    (row["awaiter_id"],),
                ).fetchone()
                outcomes.append(_awaiter_row(conn, updated))
            conn.commit()
            return outcomes

        try:
            pending = await self.read_feature(has_pending)
        except Exception:  # Recheck on the writer when the probe cannot answer.
            pending = True
        return await self.submit(_op) if pending else []

    async def find_report(
        self, from_stream_id: str, msg_id: int | None = None, *, statuses: tuple[str, ...] = (), session_generation: str | None = None
    ) -> dict[str, Any] | None:
        """The report an `await` is asking for: newest row for the stream,
        narrowed to one `msg_id` when the caller named one. `statuses` filters
        to terminal statuses so a `progress` report never settles an await."""

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            sql = "SELECT * FROM v2_reports WHERE from_stream_id=?"
            args: list[Any] = [from_stream_id]
            if session_generation is not None:
                sql += " AND session_generation=?"; args.append(session_generation)
            if msg_id is not None:
                sql += " AND msg_id=?"
                args.append(msg_id)
            if statuses:
                sql += f" AND status IN ({','.join('?' * len(statuses))})"
                args.extend(statuses)
            sql += " ORDER BY ledger_row_id DESC LIMIT 1"
            return _report_row(conn.execute(sql, args).fetchone())

        return await self.submit(_op)

    async def record_report_rejection(
        self, stream_id: str, *, session_generation: str, status: str, reason: str,
    ) -> None:
        """Durably record a REJECTED terminal-report attempt (pop2). Keyed to the
        seat's current generation so a resumed seat is never reaped on a stale
        rejection. Append-only; the sweep reads the newest."""

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO v2_report_rejections "
                "(stream_id, session_generation, status, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (stream_id, session_generation, status, reason, time.time()),
            )
            conn.commit()

        await self.submit(_op)

    async def find_report_rejection(
        self, stream_id: str, *, session_generation: str | None = None,
        statuses: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Newest recorded terminal-report rejection for the stream, mirroring
        `find_report`: generation- and status-scoped so the self-close sweep
        matches only a rejection of the row's CURRENT generation."""

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            sql = (
                "SELECT stream_id, session_generation, status, reason, created_at "
                "FROM v2_report_rejections WHERE stream_id=?"
            )
            args: list[Any] = [stream_id]
            if session_generation is not None:
                sql += " AND session_generation=?"; args.append(session_generation)
            if statuses:
                sql += f" AND status IN ({','.join('?' * len(statuses))})"
                args.extend(statuses)
            sql += " ORDER BY rejection_id DESC LIMIT 1"
            row = conn.execute(sql, args).fetchone()
            if row is None:
                return None
            return {
                "stream_id": row[0], "session_generation": row[1],
                "status": row[2], "reason": row[3], "created_at": row[4],
            }

        return await self.submit(_op)

    async def get_report(self, report_id: str, *, include_advisor_rule: bool = False) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return _report_row(conn.execute(
                "SELECT * FROM v2_reports WHERE report_id=?", (report_id,)
            ).fetchone(), include_advisor_rule=include_advisor_rule)

        return await self.submit(_op)

    # -- grant_token / register_push (UI-sent verbs) -----------------------

    async def grant_stream_token(self, host: str, session_name: str, token_hash: str, version: str) -> str:
        """Bootstrap-once, race-safe (v1 `set_token_hash_if_unset`): set the hash
        only on an OPEN row that has none. Returns `ok` / `stream_unknown` /
        `token_already_set` so the caller maps v1's grant_token vocabulary."""

        def _op(conn: sqlite3.Connection) -> str:
            row = conn.execute(
                "SELECT token_hash FROM sessions WHERE host=? AND session_name=? AND status='open'",
                (host, session_name),
            ).fetchone()
            if row is None:
                return "stream_unknown"
            if row[0]:
                return "token_already_set"
            cur = conn.execute(
                "UPDATE sessions SET token_hash=?, token_hash_version=? WHERE host=? AND session_name=?"
                " AND status='open' AND (token_hash IS NULL OR token_hash='')",
                (token_hash, version, host, session_name),
            )
            conn.commit()
            return "ok" if cur.rowcount == 1 else "token_already_set"

        return await self.submit(_op)

    async def stream_id_for_token_hash(self, token_hash: str) -> str | None:
        """The OPEN stream whose granted token hashes to `token_hash`, or None.

        The daemon's proof of a report/close caller's authenticated identity: a
        presented `stream_token` is hashed and matched here, so a spoofed
        `from_stream_id` can be rejected against the token-owner. Empty hash
        never matches (a tokenless caller has no authenticated identity)."""
        if not token_hash:
            return None

        def _op(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT host, session_name FROM sessions"
                " WHERE token_hash=? AND token_hash_version=? AND status='open'",
                (token_hash, STREAM_TOKEN_HASH_VERSION),
            ).fetchone()
            return f"{row[0]}:{row[1]}" if row is not None else None

        return await self.submit(_op)

    async def stream_token_state(self, token_hash: str) -> dict[str, str] | None:
        """Return the lifecycle state for a token hash without exposing it.

        Verification telemetry needs to distinguish a token that belonged to a
        closed seat (expired) from a token that belongs to another open seat
        (wrong-seat). The hash itself never leaves this store method.
        """
        if not token_hash:
            return None

        def _op(conn: sqlite3.Connection) -> dict[str, str] | None:
            row = conn.execute(
                """SELECT s.host, s.session_name, s.status, s.token_hash_version, g.generation
                   FROM sessions s
                   LEFT JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name
                   WHERE s.token_hash=?
                   ORDER BY CASE WHEN s.status='open' THEN 0 ELSE 1 END, s.rowid DESC
                   LIMIT 1""",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            return {
                "stream_id": f"{row['host']}:{row['session_name']}",
                "status": str(row["status"] or ""),
                "token_hash_version": str(row["token_hash_version"] or ""),
                "session_generation": str(row["generation"] or ""),
            }

        return await self.submit(_op)

    # -- helpers -----------------------------------------------------------

    # -- session_event_tail: chat transcript events (B13 ingest + backfill) --

    async def fetch_open_session_lifecycle(
        self,
        stream_id: str,
        *,
        pane_pid: str,
    ) -> dict[str, str] | None:
        """Return the current open lifecycle proven by one observed pane PID.

        This is an admission snapshot only.  Callers still must use
        :meth:`append_session_events_lifecycle_cas`, whose transaction repeats
        every predicate before writing; a snapshot alone is never authority to
        append after a close/reopen or pane replacement.
        """
        host, separator, session_name = str(stream_id or "").partition(":")
        expected_pid = str(pane_pid or "").strip()
        if not separator or not host or not session_name or not expected_pid:
            return None

        def _op(conn: sqlite3.Connection) -> dict[str, str] | None:
            row = conn.execute(
                """SELECT s.created_at AS session_created_at, g.generation, s.pane_pid
                   FROM sessions s
                   JOIN v2_session_generations g
                     ON g.host=s.host AND g.session_name=s.session_name
                   WHERE s.host=? AND s.session_name=? AND s.status='open'
                     AND s.pane_pid IS NOT NULL
                     AND CAST(s.pane_pid AS TEXT)=?
                """,
                (host, session_name, expected_pid),
            ).fetchone()
            if row is None:
                return None
            lifecycle = str(row["session_created_at"] or "").strip()
            generation = str(row["generation"] or "").strip()
            actual_pid = str(row["pane_pid"] or "").strip()
            if not lifecycle or not generation or not actual_pid:
                return None
            return {
                "pane_pid": actual_pid,
                "session_created_at": lifecycle,
                "generation": generation,
            }

        return await self.submit(_op)

    @staticmethod
    def first_session_event_by_identity_conn(
        conn: sqlite3.Connection, stream_id: str, identity: str,
    ) -> sqlite3.Row | None:
        """Recover the original receipt even if a resumed seat re-recorded it."""
        # Drive the join by lifecycle so every lookup uses the full
        # (stream_id, session_created_at, identity) unique key.
        return conn.execute(
            _EVENT_LIFECYCLES + """SELECT t.event_id, t.event_json
            FROM lifecycles AS b CROSS JOIN session_event_tail AS t
            WHERE t.stream_id=?1 AND t.session_created_at=b.created AND t.identity=?2
            ORDER BY t.event_id LIMIT 1""",
            (stream_id, identity),
        ).fetchone()

    def _recorded_by_other_lifecycle_conn(
        self, conn: sqlite3.Connection, stream_id: str, session_created_at: str,
        identity: str | None, event_id: int,
    ) -> bool:
        """True when another lifecycle of this stream already holds this record.

        De-duplication is per lifecycle (`session_created_at`), and a resumed
        seat is reopened with a new one while ingest re-reads its transcript
        from the start. A record with the same transcript identity under any
        other lifecycle of the same stream is that re-read history: the caller
        keeps the row and reports it as not new, so it is neither broadcast as
        a live event nor mirrored again. The other lifecycles of a stream are
        fixed once a lifecycle starts appending, so they are listed once.

        Retention may have moved the record, and may move it while we look: it
        commits the archive copy before it deletes the live row, so the live
        table is read first and the archive second. The caller releases
        `_archived_events` when its transaction is over.
        """
        if identity is None:
            return False
        key = (stream_id, session_created_at)
        others = self._other_event_lifecycles.get(key)
        if others is None:
            # One index seek per lifecycle, not a scan of the stream's rows.
            rows = conn.execute(
                _EVENT_LIFECYCLES + "SELECT created FROM lifecycles WHERE created IS NOT NULL",
                (stream_id,),
            ).fetchall()
            archived = self._archived_events.lifecycles(conn, stream_id)
            others = tuple(dict.fromkeys(
                created for created in [*(str(r[0]) for r in rows), *(archived or ())]
                if created != session_created_at))
            if archived is not None:  # an outage must not hide a lifecycle for good
                if len(self._other_event_lifecycles) >= 4096:
                    self._other_event_lifecycles.clear()
                self._other_event_lifecycles[key] = others
        for other in others:
            if conn.execute(
                "SELECT 1 FROM session_event_tail WHERE stream_id=? AND session_created_at=? "
                "AND identity=? AND event_id<>? LIMIT 1",
                (stream_id, other, identity, event_id),
            ).fetchone():
                return True
        return any(self._archived_events.holds(conn, stream_id, other, identity) for other in others)

    def recorded_in_other_run_conn(
        self, conn: sqlite3.Connection, stream_id: str, session_created_at: str, event_id: int,
    ) -> bool:
        """The same check for a stored row. It compares record identities, never the clocks of two hosts."""
        row = conn.execute("SELECT identity FROM session_event_tail WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return False
        try:
            return self._recorded_by_other_lifecycle_conn(conn, stream_id, session_created_at, row[0], event_id)
        finally:
            # Routing reads stored records outside the append transactions.
            self._archived_events.release()

    async def prepare_native_input_events(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        from tell_proof import split_native_input
        from native_input_lookup import PREPARE_SECONDS
        def prepare(conn):
            deadline = time.monotonic() + PREPARE_SECONDS
            return [segment for event in events
                    for segment in split_native_input(conn, event, lookup_deadline=deadline)]
        return await self.submit(prepare)

    @staticmethod
    def _insert_session_event_conn(conn, stream_id, session_created_at, event, identity):
        """The shared insert/dedupe floor for live and retained transcript reads."""
        raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
        if raw.get("native_input_version") == 1:
            # A pre-upgrade record is immutable. All its new segments inherit
            # the original record's replay floor, including changed event kinds.
            from ingest import _identity_key
            for legacy in raw.get("legacy_input_events") or []:
                # Earliest birth matches the deployed idx_session_event_tail_activity prefix (stream_id, session_created_at).
                row = conn.execute(
                    """WITH RECURSIVE lifecycles(created) AS (
                           SELECT min(session_created_at) FROM session_event_tail WHERE stream_id=?1
                           UNION ALL
                           SELECT (SELECT min(session_created_at) FROM session_event_tail
                                   WHERE stream_id=?1 AND session_created_at > lifecycles.created)
                           FROM lifecycles WHERE lifecycles.created IS NOT NULL)
                       SELECT t.event_json FROM lifecycles AS b CROSS JOIN session_event_tail AS t
                       WHERE t.stream_id=?1 AND t.session_created_at=b.created AND t.identity=?2
                       ORDER BY b.created LIMIT 1""",
                    (stream_id, _identity_key(legacy)),
                ).fetchone()
                if row and not (json.loads(row[0]).get("raw") or {}).get("native_input_version"):
                    return None
        event_json = json.dumps(event, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        cur = conn.execute(
            "INSERT OR IGNORE INTO session_event_tail "
            "(stream_id,session_created_at,event_key,event_json,event_ts,recorded_at,identity) "
            "VALUES (?,?,?,?,?,?,?)",
            (stream_id, session_created_at, hashlib.sha256(event_json.encode("utf-8")).hexdigest(),
             event_json, event.get("timestamp"), time.time(), identity),
        )
        if cur.rowcount <= 0:
            return None
        event_id = int(cur.lastrowid)
        if event.get("kind") in {"USER", "TELL"} and not event.get("receipt_id"):
            _bind_handoff_prompt(conn, stream_id, session_created_at, event, event_id)
        return event_id

    async def begin_satellite_push(self, host, sha, pid, incarnation, *, version_ok):
        """Record arrival without renewing the last completed admission."""
        def operation(conn):
            key = f"event_push.runtime.{host}"
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
                try:
                    previous = json.loads(row[0]) if row else {}
                except (TypeError, ValueError, RecursionError):
                    previous = None
                if not isinstance(previous, dict):
                    previous = None
                target = conn.execute("SELECT v FROM kv WHERE k=?", (EVENT_PUSH_TARGET_SHA_KEY,)).fetchone()
                valid_pid = pid if type(pid) is int and pid > 0 else None
                pin = target[0] if target else ""
                version_matches = version_ok and (not pin or pin == sha)
                # Reuse this generation across matching pushes. Completing any
                # of them may add useful events, even when their acks overlap.
                same = (version_matches and previous is not None and previous.get("target_sha") == pin
                        and previous.get("sha") == sha and previous.get("pid") == valid_pid
                        and previous.get("incarnation") == incarnation and previous.get("observation_generation"))
                now = time.time()
                if same:
                    runtime = previous
                else:
                    # A replacement drops the last report, finished or not: carry unless known clean.
                    # A refused arrival (no generation, nothing reported) was never an observation;
                    # daemon start and pin changes carry such rows in their own transaction.
                    never_observed = (previous is not None and not previous.get("observation_generation")
                                      and previous.get("recovery_gaps") is None
                                      and previous.get("recovery_pending") is None)
                    if row and not never_observed and not _satellite_report_clean(previous):
                        carry_satellite_obligation(conn, host, row[0], only_new_debt=True)
                    runtime = {"sha": sha, "pid": valid_pid, "incarnation": incarnation,
                               "target_sha": pin, "observation_generation": uuid.uuid4().hex if version_matches else None,
                               "admitted": False, "observed_at": iso_now(), "observed_at_epoch": now,
                               "useful_events": 0, "useful_observed_at_epoch": None,
                               "recovery_pending": None, "recovery_gaps": None}
                runtime["last_seen_at_epoch"] = now
                conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (key, json.dumps(runtime)))
                return runtime["observation_generation"]
        return await self.submit(operation)

    async def finish_satellite_push(self, host, generation, *, useful, recovery_pending, recovery_gaps):
        """Publish only while the same observation still owns the runtime row."""
        if not generation:
            return

        def operation(conn):
            key = f"event_push.runtime.{host}"
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
                runtime = json.loads(row[0]) if row else {}
                target = conn.execute("SELECT v FROM kv WHERE k=?", (EVENT_PUSH_TARGET_SHA_KEY,)).fetchone()
                pin = target[0] if target else ""
                if runtime.get("observation_generation") != generation or runtime.get("target_sha") != pin:
                    return
                now = time.time()
                # Unpinned and legacy frames still contribute delivery statistics.
                admitted = bool(pin and pin == runtime["sha"] and runtime["pid"] and runtime["incarnation"])
                runtime.update(admitted=admitted, observed_at=iso_now(), observed_at_epoch=now,
                               useful_events=runtime["useful_events"] + useful,
                               recovery_pending=recovery_pending, recovery_gaps=recovery_gaps)
                if useful:
                    runtime["useful_observed_at_epoch"] = now
                conn.execute("UPDATE kv SET v=? WHERE k=?", (json.dumps(runtime), key))
        await self.submit(operation)

    async def bind_chat_checkpoints(self, host, sources):
        if not sources:
            return []
        return await self.submit(lambda conn: chat_recovery.bind_live_conn(conn, host, sources))

    async def append_chat_recovery(self, host, batches):
        if not batches:
            return []
        # Historical append deliberately stops at the common durable insert.
        # No mirror, capacity observation, rebind or session mutation runs.
        return await self.submit(lambda conn: chat_recovery.append_recovery_conn(
            conn, host, batches, self._insert_session_event_conn,
        ))

    async def append_session_events_lifecycle_cas(
        self,
        entries: list[dict[str, Any]],
        *,
        limit: int,
        commit_gaps_ms: list[float] | None = None,
        mirror_fates: list[tuple[int, str] | None] | None = None,
    ) -> list[int | None | _EntryDropped] | None:
        """Append one submitted batch, fencing each lifecycle-bound row.

        An entry may carry ``lifecycle`` with the previously admitted
        ``pane_pid``, ``session_created_at``, and ``generation``, or a
        ``claude_binding`` fenced against an open row.  Each such append
        repeats its predicate inside this one transaction.  A miss is that
        ONE entry's verdict: it yields :data:`ENTRY_DROPPED` and the rest of
        the batch still commits, because a batch spans every session on a
        host and one stale pane must never stop the others from ingesting.
        Every predicate for an entry is evaluated before any write for it, so
        a drop leaves nothing partial behind.  Storage faults still fail the
        whole batch closed.  Entries without a lifecycle or binding retain the
        existing non-Codex ingest behaviour.  Given ``mirror_fates``, a committed
        batch appends one fate per result: the (event id, composite stream id)
        of the mirror that row's transaction wrote, or None.
        """
        if limit <= 0:
            return None
        prepared: list[tuple[str, str, str, str | None, float, dict[str, str] | None, str | None]] = []
        for entry in entries:
            stream_id = str(entry.get("stream_id") or "")
            event = entry.get("event")
            if not stream_id or not isinstance(event, dict):
                return None
            event_json = json.dumps(event, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
            event_key = hashlib.sha256(event_json.encode("utf-8")).hexdigest()
            identity = entry.get("identity")
            lifecycle = entry.get("lifecycle")
            if lifecycle is not None:
                if not isinstance(lifecycle, dict):
                    return None
                lifecycle = {
                    "pane_pid": str(lifecycle.get("pane_pid") or "").strip(),
                    "session_created_at": str(lifecycle.get("session_created_at") or "").strip(),
                    "generation": str(lifecycle.get("generation") or "").strip(),
                }
                if not all(lifecycle.values()):
                    return None
            prepared.append((
                stream_id,
                event_json,
                event_key,
                None if identity is None else str(identity),
                time.time(),
                lifecycle,
                str(entry.get("claude_binding") or "").strip() or None,
            ))
        if not prepared:
            return []

        def _op(conn: sqlite3.Connection) -> tuple[list[int | None | _EntryDropped], float | None,
                                                   dict[int, tuple[int, str]]]:
            conn.execute("BEGIN")
            try:
                inserted: list[int | None | _EntryDropped] = []
                fates: dict[int, tuple[int, str]] = {}
                for stream_id, event_json, event_key, identity, recorded_at, lifecycle, binding in prepared:
                    host, separator, session_name = stream_id.partition(":")
                    rebind: tuple[str, str] | None = None
                    if binding:
                        row = conn.execute(
                            "SELECT claude_session_id, claude_session_lineage FROM sessions WHERE host=? AND session_name=? AND status='open'",
                            (host, session_name),
                        ).fetchone()
                        if row is None:
                            inserted.append(ENTRY_DROPPED)
                            continue
                        current = str(row["claude_session_id"] or "")
                        lineage = str(row["claude_session_lineage"] or "").split(",") if row["claude_session_lineage"] else []
                        if binding != current:
                            if binding in lineage:
                                inserted.append(None)
                                continue
                            # Deferred until every predicate below has passed:
                            # a drop must not leave this rebind committed.
                            rebind = (binding, ",".join(dict.fromkeys([*lineage, current])))
                    if lifecycle is not None:
                        if not separator or not host or not session_name:
                            inserted.append(ENTRY_DROPPED)
                            continue
                        current = conn.execute(
                            """SELECT s.created_at
                               FROM sessions s
                               JOIN v2_session_generations g
                                 ON g.host=s.host AND g.session_name=s.session_name
                               WHERE s.host=? AND s.session_name=? AND s.status='open'
                                 AND s.pane_pid IS NOT NULL
                                 AND CAST(s.pane_pid AS TEXT)=?
                                 AND s.created_at=? AND g.generation=?
                            """,
                            (
                                host, session_name, lifecycle["pane_pid"],
                                lifecycle["session_created_at"], lifecycle["generation"],
                            ),
                        ).fetchone()
                        if current is None:
                            inserted.append(ENTRY_DROPPED)
                            continue
                        session_created_at = lifecycle["session_created_at"]
                    else:
                        session_created_at = ""
                        if separator:
                            row = conn.execute(
                                "SELECT created_at FROM sessions WHERE host=? AND session_name=?",
                                (host, session_name),
                            ).fetchone()
                            session_created_at = str(row["created_at"] or "") if row else ""
                    if rebind is not None:
                        conn.execute(
                            "UPDATE sessions SET claude_session_id=?, claude_session_lineage=? WHERE host=? AND session_name=?",
                            (*rebind, host, session_name),
                        )
                    source_id = self._insert_session_event_conn(
                        conn, stream_id, session_created_at, json.loads(event_json), identity,
                    )
                    if source_id is not None and self._recorded_by_other_lifecycle_conn(
                            conn, stream_id, session_created_at, identity, source_id):
                        # Re-read history of a resumed seat: the row stays for this
                        # lifecycle's history, but it is not a new event.
                        inserted.append(None)
                        continue
                    if source_id is not None:
                        store_capacity_retry.observe(conn, stream_id, json.loads(event_json),
                                                     source_id, lifecycle, recorded_at)
                    # The prose mirror must run for every admitted source event,
                    # whichever fence proved the append. A remote claude seat
                    # (satellite event.push) carries a `claude_binding`, not a
                    # `lifecycle` snapshot — the lifecycle CAS is codex-only — so
                    # gating the mirror on `lifecycle is not None` alone silently
                    # skipped a remote-hosted bound assistant's turn text, which
                    # only mirrored while it ran daemon-local (local ingest builds
                    # a lifecycle). `_mirror_source_event_conn` re-validates the
                    # durable binding stream/generation itself, so firing it on
                    # the binding fence is safe.
                    # bug_ref: assistant_proactive_chat_status_publish
                    if source_id is not None and (lifecycle is not None or binding is not None):
                        fate = self._mirror_source_event_conn(
                            conn, source_stream_id=stream_id,
                            source_event=json.loads(event_json), source_event_id=source_id,
                            recorded_at=recorded_at,
                        )
                        if fate is not None:
                            fates[len(inserted)] = fate
                    inserted.append(source_id)
                conn.commit()
                return inserted, time.time() if commit_gaps_ms is not None else None, fates
            except BaseException:
                conn.rollback()
                raise
            finally:
                self._archived_events.release()

        trace = next((e["send_trace"] for e in entries if e.get("send_trace")), None)
        inserted, committed_at, fates = await self.submit(_op, **({"send_trace": trace} if trace else {}))
        if mirror_fates is not None:
            mirror_fates.extend(fates.get(index) for index in range(len(inserted)))
        # Count committed sequences before post-commit proof reconciliation.
        timing = request_timing.get()
        if timing is not None and timing.owner is not None and timing.owner is asyncio.current_task():
            timing.events_appended += sum(isinstance(result, int) for result in inserted or ())
        if inserted is not None:
            for entry, result, prepared_row in zip(entries, inserted, prepared):
                if trace and entry.get("send_trace") is trace and type(result) is int and trace["event_id"] is None:
                    trace.update(prepare=prepared_row[4], event_id=result, commit=committed_at)
                if result is not ENTRY_DROPPED:
                    if committed_at is not None and result is not None:
                        transcript_at = _iso_epoch(entry["event"].get("timestamp"))
                        if transcript_at is not None:
                            commit_gaps_ms.append((committed_at - transcript_at) * 1000)
                    await self._reconcile_ingested_tell(entry["event"])
        return inserted

    # -- durable send receipts -------------------------------------------

    async def append_send_receipt(
        self,
        *,
        to_stream_id: str,
        request_id: str,
        receipt_id: str,
        state: str,
        wire_text: str,
        display_text: str,
        attachments: list[dict[str, Any]],
        delivery: str,
        submission_confirmed: bool,
        optimistic_id: str | None = None,
        reason: str | None = None,
        attempts: int | None = None,
        content_kind: str | None = None,
        created_at: str | None = None,
        from_stream_id: str | None = None,
        actor_stream_id: str | None = None,
        actor_trusted: bool = False,
        meta_json: str = "{}",
        choice_route: tuple[str, str] | None = None,
        alias_binding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append one immutable send receipt and return its safe wire shape.

        This intentionally has no upsert, uniqueness constraint, or payload
        comparison. A same-key retry is another physical attempt; confirmed
        delivery takes precedence only within the same immutable attempt.
        """
        if state not in {"accepted", "landed", "not_landed"}:
            raise ValueError("invalid_send_receipt_state")
        target = str(to_stream_id or "").strip()
        request = str(request_id or "").strip()
        receipt = str(receipt_id or "").strip()
        if not target or not request or not receipt:
            raise ValueError("invalid_send_receipt_key")
        normalized_attachments = [dict(item) for item in attachments if isinstance(item, dict)]
        kind = content_kind or (
            "image_and_text" if normalized_attachments and display_text else
            "attachment_only" if normalized_attachments else "text"
        )
        encoded_attachments = json.dumps(
            normalized_attachments, separators=(",", ":"), sort_keys=True,
        )
        timestamp = created_at or iso_now()

        # A peer send is pasted with a `[from …]` envelope but the normalizer
        # stores only the header-stripped payload as the event text; hash the
        # stripped basis so both the operator (unstamped) and peer (stamped→TELL)
        # events correlate here.
        wire_digest = _send_wire_digest(strip_peer_delivery_envelope(str(wire_text or "")))

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            # A close in the proof window swept this attempt and told its
            # sender; the send's own final row must not re-pend it (S3 S1).
            swept = conn.execute(
                "SELECT rowid AS receipt_rowid, * FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? "
                "AND receipt_id=? AND reason=? ORDER BY rowid DESC LIMIT 1",
                (target, request, receipt, SWEPT_REASON)).fetchone()
            if swept is not None:
                if state == "landed":
                    _log_late_proof_after_sweep(target, request)
                return _send_receipt_row(swept, include_rowid=True)
            metadata = meta_json
            outcome = state, delivery, submission_confirmed, reason
            receipt_attempts = attempts
            if state == delivery == "landed" and submission_confirmed and reason is None:
                decoded = _send_metadata({"meta_json": meta_json})
                binding = decoded.get("_input_proof") if decoded else None
                if isinstance(binding, dict) and binding.get("proof_event_id") is not None:
                    wire = binding["wire_text"]
                    proof = physical_send_user_occurrence(conn, target, (request, receipt), wire)
                    if proof is not None and binding["proof_event_id"] in proof.member_ids:
                        binding.update(proof_event_id=proof.anchor, proof_event_at=proof.timestamp)
                        metadata = json.dumps(decoded, separators=(",", ":"), sort_keys=True)
                        outcome = "landed", "landed", True, "late_user_proof"
                    else:
                        binding.pop("proof_state", None)
                        binding.pop("proof_event_id", None)
                        metadata = json.dumps(decoded, separators=(",", ":"), sort_keys=True)
                        outcome = "accepted", COMMITTED_PENDING_PROOF, False, "submit_unconfirmed"
            if delivery in (COMMITTED_PENDING_PROOF, "landed") and '"_input_proof"' in meta_json:
                latest = _effective_send_receipt_row(conn, target, request, receipt_id=receipt)
                if (latest is not None and latest["submission_confirmed"]
                        and (latest["reason"] == "provider_queued"
                             or delivery == COMMITTED_PENDING_PROOF and latest["reason"] == "late_user_proof")):
                    from receipt_proof import bound_input_proof

                    # Ingest settled after the last fast-proof poll. Keep its
                    # proof and this write's actual attempt count.
                    birth, generation = _history_lifecycle_conn(conn, target, None)
                    proved = bound_input_proof(latest, birth, generation)
                    original = json.loads(meta_json)["_input_proof"]
                    if proved and isinstance(original, dict) and all(proved[key] == original.get(key) for key in (
                            "proof_generation", "proof_session_created_at", "proof_watermark", "wire_sha256")):
                        outcome = "landed", "landed", True, latest["reason"]
                        metadata = latest["meta_json"]
            if state == delivery == "accepted" and '"_input_proof"' in meta_json:
                try:
                    decoded = json.loads(meta_json)
                except ValueError:
                    decoded = {}
                proof = decoded.get("_input_proof") if isinstance(decoded, dict) else None
                if isinstance(proof, dict):
                    self._check_attachment_intent(conn, target, proof)
                if isinstance(proof, dict) and proof.get("sender_kind") in {"peer", "unknown"}:
                    binding = self._input_recipient_binding(
                        conn, target, proof.get("proof_generation"), alias=alias_binding,
                        trusted_peer=proof.get("sender_verified") is True and proof.get("sender_kind") == "peer",
                    )
                    if binding:
                        proof.update(binding)
                        metadata = json.dumps(decoded, separators=(",", ":"), sort_keys=True)
            receipt_state, receipt_delivery, confirmed, receipt_reason = outcome
            # A choice discovered at the final guard is a proven pre-paste refusal.
            # Commit the receipt and release the matching intent together, so even
            # a restart before the caller sees this result cannot strand it.
            with conn:
                if choice_route and outcome == ("not_landed", "not_landed", False, "choice_list_open"):
                    conn.execute("BEGIN IMMEDIATE")
                    self._requeue_desk_choice(conn, *choice_route, target, request, timestamp)
                return _insert_send_receipt_row(
                    conn, to_stream_id=target, request_id=request, receipt_id=receipt,
                    state=receipt_state, optimistic_id=optimistic_id, wire_digest=wire_digest,
                    display_text=display_text, content_kind=kind,
                    attachments_json=encoded_attachments, delivery=receipt_delivery,
                    submission_confirmed=confirmed, reason=receipt_reason,
                    attempts=receipt_attempts, created_at=timestamp, from_stream_id=from_stream_id,
                    actor_stream_id=actor_stream_id, actor_trusted=actor_trusted,
                    meta_json=metadata,
                )

        receipt = await self.submit(_op)
        return receipt

    def _recover_interrupted_send(self, conn, rows):
        """Settle only a previous daemon's operator claim that never reached input."""
        if not rows:
            return rows
        last = rows[-1]
        if (last["receipt_rowid"] > self._prior_send_rowid or not _operator_send(last)
                or not last["optimistic_id"] or last["state"] != "accepted" or last["delivery"] != "accepted"
                or last["reason"] is not None or last["attempts"] is not None):
            return rows
        target, request = last["to_stream_id"], last["request_id"]
        # A retry can find an older attempt by message id. Never supersede a later outcome.
        history = _send_receipt_history(conn, target, request, receipt_stream=target)
        if history[-1]["receipt_rowid"] != last["receipt_rowid"]:
            return rows
        attempt = [r for r in history if r["receipt_id"] == last["receipt_id"]]
        claim = _send_metadata(attempt[0]) or {}
        if ("_thread_public_append" in claim
                or _send_lifecycle_marker(claim) != _history_lifecycle_conn(conn, target, None)):
            return rows
        # File staging can add another accepted row. The final wire and _input_proof
        # are committed together before any paste. An ambiguous attempt stays closed.
        for row in attempt:
            meta = _send_metadata(row)
            if (meta is None or "_input_proof" in meta or row["reason"] is not None
                    or row["attempts"] is not None or row["submission_confirmed"]
                    or (row["state"], row["delivery"]) != ("accepted", "accepted")
                    or _send_logical_identity(row) != _send_logical_identity(last)):
                return rows
        saved = _insert_send_receipt_row(
            conn, to_stream_id=target, request_id=request, receipt_id=last["receipt_id"],
            state="not_landed", delivery="not_landed", submission_confirmed=False,
            reason="cancelled_before_submission", attempts=None, created_at=iso_now(),
            optimistic_id=last["optimistic_id"], wire_digest=last["wire_digest"], display_text=last["display_text"],
            content_kind=last["content_kind"], attachments_json=last["attachments_json"],
            from_stream_id=last["from_stream_id"], actor_stream_id=last["actor_stream_id"],
            actor_trusted=True, meta_json=last["meta_json"], commit=not conn.in_transaction)
        settled = conn.execute("SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE rowid=?",
                               (saved["receipt_rowid"],)).fetchone()
        return [*rows, settled]

    async def get_send_receipt(self, to_stream_id: str, request_id: str, *, include_display_text: bool = False, include_submission_identity: bool = False) -> dict[str, Any] | None:
        """Project latest outcome, preserving same-attempt confirmed delivery."""
        target = str(to_stream_id or "").strip()
        request = str(request_id or "").strip()
        if not target or not request:
            return None

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row, result = _read_send_receipt(conn, target, request, include_display_text=include_display_text,
                                             recover=self._recover_interrupted_send)
            if row is None:
                return None
            if include_submission_identity:
                first = history_query(conn,
                    "SELECT created_at FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? "
                    "AND receipt_id=? ORDER BY rowid LIMIT 1", (target, request, row["receipt_id"]),
                    receipt_stream=target).fetchone()
                result["wire_digest"] = row["wire_digest"]
                result["first_created_at"] = first[0] if first else None
            return result

        return await self.submit(_op)

    async def replayed_send(
        self, to_stream_id: str, request_id: str, *, display_text: str, attachments: list[dict[str, Any]],
        optimistic_id: str | None, actor_stream_id: str | None, actor_trusted: bool, thread_id: str | None,
    ) -> dict[str, Any] | None:
        """Read-only: `_replayed_thread_send` for a message whose assignment check failed."""
        identity = (to_stream_id, _safe_provenance_id(actor_stream_id), actor_trusted, optimistic_id, display_text,
                    json.dumps(attachments, separators=(",", ":"), sort_keys=True))
        return await self.submit(lambda conn: _replayed_thread_send(
            conn, to_stream_id, _send_receipt_history(conn, to_stream_id, request_id, receipt_stream=to_stream_id),
            identity, thread_id))

    async def reconcile_send_receipt(
        self, to_stream_id: str, request_id: str, *, original_generation: str | None = None,
        allow_bound_tell: bool = False, settle_unproved_before: float | None = None,
    ) -> dict[str, Any] | None:
        """Append evidence-only landed proof; never perform another delivery.

        With ``settle_unproved_before`` it instead appends one
        ``unproved_after_deadline`` row for a pending attempt claimed before
        that time, in one writer transaction with the same effective-row check.
        """
        import asyncio
        import receipt_proof as proof
        from pathlib import Path
        from retention import default_archive_path

        target, request = str(to_stream_id or "").strip(), str(request_id or "").strip()
        if settle_unproved_before is not None:
            return await self.submit(
                lambda conn: _settle_unproved_send_conn(conn, target, request, settle_unproved_before))
        if not target or not request or self.path == ":memory:":
            return await self.get_send_receipt(target, request)

        def rows_for(conn):
            history = self._recover_interrupted_send(conn, _send_receipt_history(conn, target, request))
            rows = list(_eligible_send_receipt_rows(conn, history))
            if not rows or _send_is_alias(rows[-1]):
                return []
            rows = [row for row in rows if not _send_is_alias(row)]
            # A deadline-settled attempt is proved against its original rows;
            # its late proof is recorded once and the readback stays settled.
            if any(_send_late_proof(row) for row in rows):
                return []
            return [row for row in rows if row["delivery"] != SEND_UNPROVED_DELIVERY]

        def head(conn, latest):
            effective = _effective_send_receipt_row(conn, target, request)
            if effective is not None and effective["delivery"] == SEND_UNPROVED_DELIVERY:
                return _project_send_receipt_row(conn, effective)
            return _project_send_receipt_row(conn, latest)

        def lifecycle(conn):
            if ":" not in target:
                return None
            host, name = target.split(":", 1)
            return conn.execute(
                "SELECT s.created_at,g.generation FROM sessions s "
                "JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name "
                "WHERE s.host=? AND s.session_name=?", (host, name)).fetchone()

        def sequence(conn):
            row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='session_event_tail'").fetchone()
            return int(row[0]) if row else 0

        def observe(conn):
            rows = rows_for(conn)
            if not rows:
                return {"ready": False, "result": _read_send_receipt(conn, target, request)[1]}
            latest, current = rows[-1], lifecycle(conn)
            result = head(conn, latest)
            if (current is None or current["generation"] != original_generation or
                    not proof.pending(latest) or len({r["receipt_id"] for r in rows}) != 1):
                return {"ready": False, "result": result}
            birth = str(current["created_at"])
            binding = proof.bound_input_proof(latest, birth, original_generation) if allow_bound_tell else None
            anchor = binding["proof_event_id"] if binding is not None else None
            claim, birth_time = proof.epoch(rows[0]["created_at"]), proof.epoch(birth)
            legacy_times = claim is not None and birth_time is not None and birth_time < claim
            if anchor is None and not legacy_times:
                return {"ready": False, "result": result}
            prior, conflict = proof.proved_pending_precedence(rows)
            if prior is not None:
                return {"ready": False, "result": _project_send_receipt_row(conn, prior)}
            if conflict or any(not proof.pending(r) or
                               proof.immutable_identity(r) != proof.immutable_identity(latest)
                               for r in rows):
                return {"ready": False, "result": result}
            # Count against the whole hot lifecycle before reading claim payloads.
            # Keep the bound, payload selection and event sequence in one snapshot.
            conn.execute("SAVEPOINT receipt_proof_snapshot")
            try:
                hot_bound = proof.find_bound_event(conn, anchor) if anchor is not None else None
                # Only USER inference needs unique text and a claim-time search window.
                scan_users = (legacy_times and all(
                    _legacy_send_enrichment_agrees(row, birth, original_generation) for row in rows)
                              and _legacy_send_has_unique_owner(conn, latest, birth))
                overflow = scan_users and conn.execute(
                    "SELECT 1 FROM session_event_tail WHERE stream_id=? AND session_created_at=? "
                    "LIMIT 1 OFFSET ?", (target, birth, proof.HOT_ROW_LIMIT)).fetchone()
                if overflow:
                    scan_users = False
                if anchor is None and not scan_users:
                    return {"ready": False, "result": result}
                events = []
                if scan_users:
                    events = conn.execute(
                        "SELECT * FROM session_event_tail WHERE stream_id=? AND session_created_at=? "
                        "AND recorded_at>=? ORDER BY event_id DESC", (target, birth, claim)).fetchall()
                event_sequence = sequence(conn)
            finally:
                conn.execute("RELEASE receipt_proof_snapshot")
            # Preserve the original conversion for legacy values stored outside REAL affinity.
            hot = [{**dict(r), "proof_store": "hot"} for r in events if float(r["recorded_at"]) >= claim]
            return {"ready": True, "result": result, "hot": hot, "sequence": event_sequence,
                    "anchor": anchor, "binding": binding, "hot_bound": hot_bound, "scan_users": scan_users,
                    "birth": birth, "claim": claim, "signature": proof.immutable_identity(latest),
                    "first": (rows[0]["receipt_rowid"], rows[0]["created_at"], rows[0]["receipt_id"])}

        observed = await self.submit(observe)
        if not observed["ready"]:
            return observed["result"]
        archive_options = ({"anchor": observed["anchor"], "scan_users": observed["scan_users"]}
                           if observed["anchor"] is not None else {})
        archive, complete = await asyncio.to_thread(
            proof.scan_archive, await self.submit(lambda conn: conn.history_archive_path),
            target, observed["birth"], observed["claim"], **archive_options)
        if not complete:
            return await self.get_send_receipt(target, request)

        def finish(conn):
            rows = rows_for(conn)
            if not rows:
                return _read_send_receipt(conn, target, request)[1]
            latest, current = rows[-1], lifecycle(conn)
            result = head(conn, latest)
            if latest["state"] == "landed":
                return result
            if (current is None or current["generation"] != original_generation or
                    current["created_at"] != observed["birth"] or
                    (rows[0]["receipt_rowid"], rows[0]["created_at"], rows[0]["receipt_id"]) != observed["first"] or
                    len({r["receipt_id"] for r in rows}) != 1 or
                    proof.immutable_identity(latest) != observed["signature"] or
                    not proof.pending(latest)):
                return result
            scan_users = (observed["scan_users"] and sequence(conn) == observed["sequence"]
                          and all(_legacy_send_enrichment_agrees(row, observed["birth"], original_generation)
                                  for row in rows)
                          and not any(row.get("event_kind") == "TELL" for row in archive)
                          and _legacy_send_has_unique_owner(conn, latest, observed["birth"]))
            anchor = observed["anchor"]
            if not scan_users and anchor is None:
                return result
            prior, conflict = proof.proved_pending_precedence(rows)
            if prior is not None:
                return _project_send_receipt_row(conn, prior)
            if conflict or any(not proof.pending(r) or
                               proof.immutable_identity(r) != observed["signature"]
                               for r in rows):
                return result
            binding = proof.bound_input_proof(latest, observed["birth"], original_generation) if anchor is not None else None
            valid = (binding is not None and binding == observed["binding"] and (
                proof.revalidate_bound_tell(conn, observed["hot_bound"], archive, latest, binding)
                or (_send_attempt_lifecycle(conn, rows) == (observed["birth"], original_generation)
                    and _bound_send_user_is_valid(conn, rows[0], binding))
            ))
            if not valid and scan_users:
                valid, _reason = proof.decide(
                    observed["hot"] + archive, latest, observed["birth"], observed["claim"], _send_wire_digest,
                    generation=original_generation,
                )
            if not valid:
                return result
            settled = result["delivery"] == SEND_UNPROVED_DELIVERY
            inserted = _insert_send_receipt_row(
                conn, to_stream_id=target, request_id=request, receipt_id=latest["receipt_id"],
                state="accepted" if settled else "landed", optimistic_id=latest["optimistic_id"],
                wire_digest=latest["wire_digest"],
                display_text=latest["display_text"], content_kind=latest["content_kind"],
                attachments_json=latest["attachments_json"],
                delivery=SEND_UNPROVED_DELIVERY if settled else "landed", submission_confirmed=not settled,
                reason="late_proof:late_user_proof" if settled else "late_user_proof",
                attempts=latest["attempts"], created_at=iso_now(),
                from_stream_id=latest["from_stream_id"], actor_stream_id=latest["actor_stream_id"],
                actor_trusted=bool(latest["actor_trusted"]), meta_json=latest["meta_json"])
            row = history_query(conn, "SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE rowid=?",
                               (inserted["receipt_rowid"],)).fetchone()
            return _project_send_receipt_row(conn, row)

        return await self.submit(finish)

    async def pending_send_receipt_counts(self, *, older_than_s: float = 60.0,
                                          window_s: float = 3600.0) -> dict[str, int]:
        """Hourly `send_pending` line: requests whose latest row, written in the
        last window, is still pending after 60 s, split by whether the target
        seat is still open (S2 PR 3). A row whose echo ingest bound
        (`_input_proof.proof_event_id`) and that was never promoted is counted
        on its own, outside the seat-alive alarm."""
        import receipt_proof as proof

        def stamp(at: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))

        def _op(conn):
            now = time.time()
            marks = ",".join("?" for _ in proof.PENDING_DELIVERIES)
            targets = conn.execute(
                "SELECT r.to_stream_id, json_valid(r.meta_json) AND "
                "json_extract(r.meta_json,'$._input_proof.proof_event_id') IS NOT NULL "
                "FROM v2_send_receipts r JOIN (SELECT MAX(rowid) AS rid "
                "FROM v2_send_receipts WHERE created_at>=? GROUP BY to_stream_id, request_id) x ON x.rid=r.rowid "
                f"WHERE r.created_at<=? AND r.state='accepted' AND r.delivery IN ({marks}) AND NOT EXISTS ("
                "SELECT 1 FROM v2_send_receipts l WHERE l.to_stream_id=r.to_stream_id "
                "AND l.request_id=r.request_id AND l.state='landed')",
                (stamp(now - window_s - older_than_s), stamp(now - older_than_s),
                 *sorted(proof.PENDING_DELIVERIES))).fetchall()
            open_ids = {f"{h}:{n}" for h, n in conn.execute(
                "SELECT host, session_name FROM sessions WHERE status='open'")}
            unbound = [target for target, bound in targets if not bound]
            alive = sum(1 for target in unbound if target in open_ids)
            return {"pending_over_60s_seat_alive": alive, "pending_over_60s_seat_gone": len(unbound) - alive,
                    "bound_unpromoted_over_60s": len(targets) - len(unbound)}

        return await self.read(_op)

    async def promote_send_receipt_queued(self, to_stream_id: str, request_id: str) -> dict[str, Any] | None:
        """A late Claude `enqueue` for a still-pending send: append one
        evidence-only landed + provider_queued row (S2 PR 2). Never delivers.
        Only a `[send:]` header names the receipt; a no-header enqueue promotes
        nothing."""
        import receipt_proof as proof

        target = str(to_stream_id or "").strip()
        request = str(request_id or "").strip()
        if not target or not request:
            return None

        def _op(conn):
            rows = [row for row in _eligible_send_receipt_rows(conn, _send_receipt_history(conn, target, request))
                    if not _send_is_alias(row)]
            if not rows:
                return None
            latest = rows[-1]
            if latest["reason"] == SWEPT_REASON:
                _log_late_proof_after_sweep(target, request)
            prior, conflict = proof.proved_pending_precedence(rows)
            if (latest["state"] != "accepted" or latest["delivery"] not in proof.PENDING_DELIVERIES
                    or latest["reason"] == "front_desk_held" or prior is not None or conflict
                    or len({r["receipt_id"] for r in rows}) != 1
                    or _send_attempt_lifecycle(conn, rows) != _history_lifecycle_conn(conn, target, None)):
                return None
            inserted = _insert_observed_send_landing(conn, latest, reason="provider_queued")
            row = history_query(conn, "SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE rowid=?",
                               (inserted["receipt_rowid"],)).fetchone()
            return _project_send_receipt_row(conn, row)

        return await self.submit(_op)

    async def claim_or_coalesce_send(
        self,
        *,
        to_stream_id: str,
        request_id: str,
        receipt_id: str,
        wire_text: str,
        display_text: str,
        attachments: list[dict[str, Any]],
        optimistic_id: str | None,
        window_floor: str,
        from_stream_id: str | None = None,
        actor_stream_id: str | None = None,
        actor_trusted: bool = False,
        content_kind: str | None = None,
        created_at: str | None = None,
        meta_json: str = "{}",
        thread_public_claim: dict[str, Any] | None = None,
        video_message=None,
        home_guard=None,
    ) -> dict[str, Any]:
        """Observe an exact key, or atomically bind a new alias or physical claim."""
        target = str(to_stream_id or "").strip()
        request = str(request_id or "").strip()
        receipt = str(receipt_id or "").strip()
        if not target or not request or not receipt:
            raise ValueError("invalid_send_receipt_key")
        opt = str(optimistic_id or "").strip()
        actor = _safe_provenance_id(actor_stream_id)
        if video_message and display_text:
            content_kind = "video_and_text"
        wire_digest = _send_wire_digest(strip_peer_delivery_envelope(str(wire_text or "")))
        normalized_attachments = [dict(item) for item in attachments if isinstance(item, dict)]
        kind = content_kind or (
            "image_and_text" if normalized_attachments and display_text else
            "attachment_only" if normalized_attachments else "text"
        )
        encoded_attachments = json.dumps(
            normalized_attachments, separators=(",", ":"), sort_keys=True,
        )
        timestamp = created_at or iso_now()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            from account_pool_control import POOL_ERRORS

            if home_guard is not None:
                home_guard(conn, target, request, claim=True)
            # The same serialized writer owns both the explicit reservation
            # and the native send claim; generic sends cannot steal its key.
            has_public_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_thread_public_appends'").fetchone()
            public = (conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (request,)).fetchone()
                      if has_public_table else None)
            # A queued V1 route owns the native target before reservation.
            # A thread-owned V2 request must never become a native input.
            if thread_public_claim is None and conn.execute(
                    """SELECT 1 FROM v2_assistant_composite_routes
                       WHERE dispatch_id=? AND input_request_id=? AND
                         (route_target=? OR json_extract(route_json,'$.admission_mode')='thread_v2')""",
                    (thread_route_id(request), request, target)).fetchone():
                raise ValueError("thread_public_append_request_conflict")
            if public is not None and target != public["lead_stream_id"] and thread_public_claim is None:
                public = None  # Unrelated targets retain their normal key scope.
            if public is not None:
                expected_claim = {"thread_id": public["thread_id"], "request_id": request,
                                  "stream_id": public["lead_stream_id"], "generation": public["lead_generation"]}
                if (thread_public_claim != expected_claim or target != public["lead_stream_id"]
                        or actor != public["operator"] or not actor_trusted or normalized_attachments
                        or hashlib.sha256(str(display_text or "").encode()).hexdigest() != public["input_digest"]):
                    raise ValueError("thread_public_append_request_conflict")
            elif thread_public_claim is not None:
                raise ValueError("thread_public_append_request_conflict")
            scope = _history_lifecycle_conn(conn, target, None)
            meta = _send_metadata({"meta_json": meta_json}) or {}
            chat = meta.get("_registered_chat")
            payload_digest = _send_payload_digest({"meta_json": meta_json, "wire_digest": wire_digest})
            operator_chat = thread_public_claim is None and actor_trusted and str(actor).startswith("operator:")
            if operator_chat:
                if self.registered_chat is not None:
                    self.registered_chat.verify_binding(conn, target, chat, actor)
                elif chat:
                    raise ValueError("thread_chat_stale")
            identity = (target, actor, actor_trusted, opt or None, str(display_text or ""), encoded_attachments)

            def require_same_chat(admission):
                prior = (_send_metadata(admission) or {}).get("_registered_chat")
                if chat or prior:
                    if (prior != chat or _send_logical_identity(admission) != identity
                            or _send_payload_digest(admission) != payload_digest):
                        raise ValueError("thread_chat_request_conflict")

            history = _send_receipt_history(conn, target, request, receipt_stream=target)
            if operator_chat:
                history = self._recover_interrupted_send(conn, history)
            if self.chat_videos is not None and (video_message is not None or history or opt and actor_trusted):
                self.chat_videos.operator.guard_claim(conn, video_message, target, request, opt,
                                                      display_text, normalized_attachments, history, actor)

            refused = next((row for row in history if row["reason"] == STALE_RECIPIENT
                            and row["delivery"] == "not_landed"), None)
            if refused is not None:
                # The name may belong to another session by now; this ID was not meant for it.
                return {"coalesced": True, "winner": _send_receipt_row(refused, include_rowid=True)}
            if history:
                if (_send_payload_digest(history[0]) == payload_digest and (winner := _replayed_thread_send(
                        conn, target, history, identity, chat["thread_id"] if chat else None)) is not None):
                    return {"coalesced": True, "winner": winner}
                require_same_chat(history[0])
            exact = _select_send_receipt_row(conn, target, list(_eligible_send_receipt_rows(conn, history)))
            prior_delivery = None
            if exact is not None:
                if exact["reason"] in POOL_ERRORS:
                    return {"coalesced": True, "winner": _send_receipt_row(exact, include_rowid=True)}
                if _send_is_alias(exact) or "not_landed" not in (exact["state"], exact["delivery"]):
                    return {"coalesced": True, "winner": _coalesced_winner(conn, exact)}
                if _send_logical_identity(exact) == identity:
                    prior_delivery = exact
            elif history:
                if not _witnessed_alias_recovery(conn, history, scope, identity):
                    # Discarded history still occupies the exact key. Only a
                    # consistent witnessed pre-input failure admits an explicit retry.
                    latest = _project_send_receipt_row(conn, history[-1], include_rowid=True)
                    return {"coalesced": True, "winner": _unconfirmed_send_projection(latest)}
                prior_delivery = history[-1]

            meta["_send_lifecycle"] = list(scope)
            if opt:
                # As in assistant chat, the operator's message ID survives a new request ID.
                # Keep the existing receipt, payload and session checks regardless of age.
                floor = "" if operator_chat else window_floor
                matches = history_query(conn,
                    "SELECT rowid AS receipt_rowid,* FROM v2_send_receipts WHERE to_stream_id=? "
                    "AND optimistic_id=? AND display_text=? AND attachments_json=? AND actor_stream_id IS ? "
                    "AND actor_trusted=? AND created_at>=? ORDER BY rowid DESC",
                    (target, opt, str(display_text or ""), encoded_attachments, actor, bool(actor_trusted), floor),
                    receipt_stream=target,
                )
                visited = set()
                for match in _eligible_send_receipt_rows(conn, matches):
                    source = _send_replay_source(match) or _send_pair(match)
                    if source in visited:
                        continue
                    physical = _physical_send_rows(conn, target, source)
                    admission = physical[0]
                    require_same_chat(admission)
                    if _send_is_alias(match):
                        admission = _send_receipt_history(
                            conn, target, match["request_id"], receipt_id=match["receipt_id"], receipt_stream=target,
                        )[0]
                    if (match["receipt_rowid"] != admission["receipt_rowid"]
                            or _send_logical_identity(physical[0]) != identity
                            or _send_attempt_lifecycle(conn, physical) != scope):
                        continue
                    visited.add(source)
                    if operator_chat:
                        physical = self._recover_interrupted_send(conn, physical)
                    current = _select_send_receipt_row(conn, target, [
                        row for row in physical if _retained_send_landing_is_valid(conn, row)
                    ])
                    if current is None or current["reason"] in POOL_ERRORS:
                        continue
                    if "not_landed" in (current["state"], current["delivery"]):
                        if _send_is_alias(match) and not operator_chat:
                            return {"coalesced": True, "winner": _coalesced_winner(conn, match)}
                        if prior_delivery is None:
                            prior_delivery = current
                        continue
                    winner = _coalesced_winner(conn, current)
                    _inherit_front_desk_delivery_id(meta, current)
                    meta["_replay_source"] = list(source)
                    reason = f"coalesced_replay:{source[0]}"
                    if winner.get("reason") == "provider_queued":
                        reason += ";provider_queued"
                    _insert_send_receipt_row(
                        conn, to_stream_id=target, request_id=request, receipt_id=receipt,
                        state=winner["state"], optimistic_id=opt, wire_digest=wire_digest,
                        display_text=display_text, content_kind=kind, attachments_json=encoded_attachments,
                        delivery=winner["delivery"], submission_confirmed=winner["submission_confirmed"],
                        reason=reason, attempts=winner.get("attempts"), created_at=timestamp,
                        from_stream_id=from_stream_id, actor_stream_id=actor, actor_trusted=actor_trusted,
                        meta_json=json.dumps(meta, separators=(",", ":"), sort_keys=True),
                    )
                    return {"coalesced": True, "winner": winner}

            if prior_delivery is not None:
                _inherit_front_desk_delivery_id(meta, prior_delivery)
            if video_message is not None:
                video_message["_media_locator"] = self.chat_videos.operator.physical(
                    conn, video_message, target, request, opt, display_text, normalized_attachments, history)
            row = _insert_send_receipt_row(
                conn, to_stream_id=target, request_id=request, receipt_id=receipt,
                state="accepted", optimistic_id=opt or None, wire_digest=wire_digest,
                display_text=display_text, content_kind=kind,
                attachments_json=encoded_attachments, delivery="accepted",
                submission_confirmed=False, reason=None, attempts=None,
                created_at=timestamp, from_stream_id=from_stream_id,
                actor_stream_id=actor_stream_id, actor_trusted=actor_trusted,
                meta_json=json.dumps(meta, separators=(",", ":"), sort_keys=True),
            )
            row["meta"].pop("_send_lifecycle")
            if not row["meta"]:
                row.pop("meta")
            result = {"coalesced": False, "receipt": row, "lifecycle": scope}
            if delivery := meta.get("_front_desk_delivery"):
                result["front_desk_delivery"] = delivery
            return result

        return await self.submit(_op)

    def summary_block_for_route(self, route: dict[str, Any]) -> str:
        """The summary request for one operator input to the primary assistant."""
        rule = self.summary_rule
        if (rule is None or route.get("stream_id") != rule.composite_stream
                or not str(route.get("actor_stream_id") or "").startswith("operator:")):
            return ""
        reference = message_reference(route["stream_id"], str(route.get("input_identity") or ""))
        return summary_request_block(str(route.get("body") or ""), reference, rule)

    async def stamp_event_with_send_receipt(self, event: dict[str, Any], *, batch=None) -> dict[str, Any]:
        """Stamp one existing USER or peer-TELL event from its send-receipt projection.

        The event remains on the established ingest/broadcast route. This is a
        read at event acceptance time, not an observation row or a receipt push.
        A peer send now normalizes as TELL, and its receipt still carries the
        clean display_text/attachments; correlate it too so the card never shows
        the raw staged attachment path.
        """
        payload = dict(event)
        # This proof field is owned by ingress, never trusted from a producer.
        payload.pop("provider_text_digest", None)
        payload.pop("_materialized_send_display", None)
        kind = str(payload.get("kind") or "")
        stream_id = str(payload.get("stream_id") or "").strip()
        text = str(payload.get("text") or "")
        request_id = str(payload.get("request_id") or "").strip()
        receipt_id = payload.get("receipt_id")
        # A peer delivery (tell/send) carries its receipt identity as the
        # envelope anchor (raw.tell_id). Peer traffic correlates ONLY by that
        # anchor; the text-digest fallback below must never see it, or two
        # distinct peer sends with identical text would collapse onto one
        # receipt (re-QA reject #2, 2026-09-07).
        raw = payload.get("raw")
        peer_anchor = (
            str(raw.get("tell_id") or "").strip()
            if kind == "TELL" and isinstance(raw, dict) else ""
        )
        if kind not in ("USER", "TELL") or not stream_id or not text:
            return payload

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            # Peer deliveries correlate solely by their envelope anchor, never
            # by text digest; an anchorless peer TELL correlates to nothing.
            if kind == "TELL":
                if not peer_anchor:
                    return None
                anchored = _effective_send_receipt_row(conn, stream_id, peer_anchor)
                if (
                    anchored is not None
                    and str(anchored["wire_digest"] or "") == _send_wire_digest(text)
                ):
                    return _project_send_receipt_row(
                        conn, anchored, include_attachments=True, include_display_text=True,
                    )
                return None

            # An event already stamped with a client-minted request ID must
            # stay bound to that durable attempt when it is replayed.
            if _SEND_REQUEST_ID_RE.fullmatch(request_id):
                exact = _effective_send_receipt_row(
                    conn, stream_id, request_id,
                    receipt_id=receipt_id if isinstance(receipt_id, str) and receipt_id else None)
                if (
                    exact is not None
                    and str(exact["wire_digest"] or "") == _send_wire_digest(text)
                ):
                    return _project_send_receipt_row(
                        conn, exact, include_attachments=True, include_display_text=True,
                    )
                return None

            # Legacy events without a valid client request key can only use the
            # text-digest projection. Digest the event once and resolve the
            # current physical owner before adding a stamp.
            digest = _send_wire_digest(text)
            if not digest:
                return None
            if receipt_id:
                return None
            # Codex and satellite readers stamp the entire batch before the
            # first insert. Do not let two fresh inputs spend the same claim,
            # or a replay of an older input spend the next one.
            reserved = batch.setdefault(stream_id, {}) if batch is not None else {}
            row = _send_user_stamp_row(conn, stream_id, digest, payload, reserved=reserved.values())
            if row is not None and (not _operator_send(row) or _reserve_operator_input(conn, row, payload, reserved)):
                return _project_send_receipt_row(
                    conn, row, include_attachments=True, include_display_text=True,
                )
            return _unstamped_materialized_send_display(conn, stream_id, digest, payload)

        receipt = await self.submit(_op)
        if receipt is None:
            return payload
        # The transcript's USER record includes the literal staged attachment
        # path used for injection.  Its raw identity was captured by the caller
        # before this projection, so replacing that presentation text preserves
        # dedupe while preventing the path from entering public chat history.
        display_text = str(receipt.pop("display_text", ""))
        if display_text != text:
            payload["provider_text_digest"] = provider_text_digest(text)
        payload["text"] = display_text
        materialized = (
            "receipt_id" not in receipt
            or has_home_hint(text) and display_text != text
            or (receipt.get("attachments") and (operator_documents.starts_sentence(text) or text.startswith(VIDEO_COMMAND)))
            or ("\n<voice-context-v1>\n" in text and receipt.get("meta", {}).get("voice", {}).get("context_v1"))
        )
        if kind == "USER" and display_text != text and materialized:
            payload["_materialized_send_display"] = True
        if "receipt_id" not in receipt:
            if receipt.get("attachments"):
                payload["attachments"] = receipt["attachments"]
                payload["attachment_count"] = len(receipt["attachments"])
            return payload
        # A peer TELL renders from raw.peer_payload; restore the clean display
        # text there too so an attachment send's staged path never surfaces.
        if kind == "TELL" and isinstance(payload.get("raw"), dict):
            payload["raw"] = {**payload["raw"], "peer_payload": display_text}
        payload.update({
            "receipt_id": receipt["receipt_id"],
            "request_id": receipt["request_id"],
            "receipt_state": receipt["state"],
            "receipt_delivery": receipt["delivery"],
            "attachment_count": receipt["attachment_count"],
        })
        if receipt.get("optimistic_id"):
            payload["optimistic_id"] = receipt["optimistic_id"]
        if receipt.get("session_generation"):
            payload["session_generation"] = receipt["session_generation"]
        # Echo durable send metadata (meta.voice={duration_s}) so the voice-input
        # mic-glyph caption survives reload/reconcile. Additive; ignored by clients
        # that do not read it.
        payload.pop("meta", None)
        if receipt.get("meta"):
            payload["meta"] = receipt["meta"]
        attachments = receipt.pop("attachments", [])
        if attachments:
            payload["attachments"] = attachments
        return payload

    async def outbound_notice_for_dedupe(self, dedupe_key: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE dedupe_key=?",
                (dedupe_key,),
            ).fetchone()
            return None if row is None else dict(row)

        return await self.submit(_op)

    async def complete_trusted_status_notice(
        self,
        notice_id: str,
        *,
        owner: str,
        proof: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Fix one immutable status origin binding and settle its queue row."""
        proof_state = str(proof.get("proof_state") or "")
        proof_event_id = proof.get("proof_event_id")
        watermark = proof.get("proof_watermark")
        if (
            proof_state != "proven"
            or not isinstance(proof_event_id, int)
            or isinstance(proof_event_id, bool)
            or not isinstance(watermark, int)
            or isinstance(watermark, bool)
            or watermark < 0
            or proof_event_id <= watermark
            or str(proof.get("to_stream_id") or "") == ""
        ):
            return None

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                notice = conn.execute(
                    "SELECT * FROM v2_outbound_notices WHERE notice_id=?",
                    (notice_id,),
                ).fetchone()
                if (
                    notice is None
                    or notice["kind"] not in _TRUSTED_STATUS_NOTICE_KINDS
                    or notice["lease_owner"] != owner
                    or notice["delivered_at"] is not None
                    or notice["terminal_at"] is not None
                ):
                    conn.rollback()
                    return None
                stream_id = str(notice["recipient_stream_id"] or "")
                if str(proof.get("to_stream_id") or "") != stream_id:
                    conn.rollback()
                    return None
                host, separator, session_name = stream_id.partition(":")
                if not separator or not host or not session_name:
                    conn.rollback()
                    return None
                lifecycle = conn.execute(
                    """SELECT s.created_at, g.generation
                       FROM sessions s
                       LEFT JOIN v2_session_generations g
                         ON g.host=s.host AND g.session_name=s.session_name
                       WHERE s.host=? AND s.session_name=? AND s.status='open'""",
                    (host, session_name),
                ).fetchone()
                if lifecycle is None:
                    conn.rollback()
                    return None
                tell_row = conn.execute(
                    "SELECT reply FROM v2_tell_deliveries WHERE tell_id=?",
                    (str(notice["tell_id"] or ""),),
                ).fetchone()
                try:
                    tell_envelope = json.loads(tell_row["reply"]) if tell_row else None
                except (TypeError, ValueError):
                    tell_envelope = None
                delivery = (
                    tell_envelope.get("delivery")
                    if isinstance(tell_envelope, dict) else None
                )
                expected_payload_digest = hashlib.sha256(
                    f"{stream_id}\x00{str(notice['body'] or '')}".encode()
                ).hexdigest()
                if (
                    not isinstance(delivery, dict)
                    or tell_envelope.get("payload_digest") != expected_payload_digest
                    or delivery.get("to_stream_id") != stream_id
                    or delivery.get("text") != str(notice["body"] or "")
                    or delivery.get("proof_watermark") != watermark
                    or delivery.get("proof_event_id") != proof_event_id
                ):
                    conn.rollback()
                    return None
                generation = str(lifecycle["generation"] or "")
                event_row = conn.execute(
                    """SELECT event_json FROM session_event_tail
                       WHERE stream_id=? AND session_created_at=? AND event_id=?""",
                    (stream_id, str(lifecycle["created_at"] or ""), proof_event_id),
                ).fetchone()
                if event_row is None or not generation:
                    conn.rollback()
                    return None
                try:
                    event = json.loads(event_row["event_json"])
                except (TypeError, ValueError):
                    conn.rollback()
                    return None
                body = str(notice["body"] or "")
                if (
                    not isinstance(event, dict)
                    or str(event.get("kind") or "").upper() != "USER"
                    or str(event.get("stream_id") or stream_id) != stream_id
                    or str(event.get("text") or "") != body
                    or _nonempty_client_binding(event)
                ):
                    conn.rollback()
                    return None
                binding = {
                    "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    "kind": str(notice["kind"]),
                    "notice_id": str(notice["notice_id"]),
                    "pre_input_watermark": watermark,
                    "proof_event_id": proof_event_id,
                    "recipient_stream_id": stream_id,
                    "session_generation": generation,
                }
                binding_json = json.dumps(binding, sort_keys=True, separators=(",", ":"))
                existing = notice["proof_binding"]
                if existing is not None and existing != binding_json:
                    conn.rollback()
                    return None
                stamp = _routing_iso_now()
                cur = conn.execute(
                    """UPDATE v2_outbound_notices
                       SET proof_binding=?, delivered_at=?, last_error=NULL,
                           next_action=NULL, lease_owner=NULL, lease_until=NULL
                       WHERE notice_id=? AND lease_owner=?
                         AND proof_binding IS NULL
                         AND delivered_at IS NULL AND terminal_at IS NULL""",
                    (binding_json, stamp, notice_id, owner),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return None
                stored = conn.execute(
                    "SELECT * FROM v2_outbound_notices WHERE notice_id=?",
                    (notice_id,),
                ).fetchone()
                conn.commit()
                return dict(stored)
            except BaseException:
                conn.rollback()
                raise

        return await self.submit(_op)

    async def project_session_events(
        self, events: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not events:
            return []
        copies = [dict(event) for event in events]
        return await self.submit(
            lambda conn: _project_session_events_conn(conn, copies, mark=self.mark_last_line)
        )

    async def fetch_projected_session_event(
        self, stream_id: str, event_id: int,
    ) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            with _public_event_snapshot(conn):
                host, separator, session_name = str(stream_id or "").partition(":")
                if not separator or not host or not session_name:
                    return None
                row = conn.execute(
                    """SELECT t.event_json FROM session_event_tail t
                       JOIN sessions s ON s.host=? AND s.session_name=?
                       WHERE t.stream_id=? AND t.session_created_at=s.created_at
                         AND t.event_id=?""",
                    (host, session_name, stream_id, int(event_id)),
                ).fetchone()
                if row is None:
                    return None
                try:
                    event = json.loads(row["event_json"])
                except (TypeError, ValueError):
                    return None
                if not isinstance(event, dict):
                    return None
                event["daemon_seq"] = int(event_id)
                return _project_session_events_conn(conn, [event], mark=self.mark_last_line)[0]

        return await self.submit(_op)

    async def append_session_event(
        self, stream_id: str, event: dict[str, Any], *, identity: str | None, limit: int,
        mirror_fates: list[tuple[int, str] | None] | None = None,
    ) -> int | None:
        """Durably record one normalized transcript event; return its `event_id`
        (the durable per-daemon `daemon_seq`) iff it was newly inserted, else None
        (a same-event/same-identity durable replay). The truthy id lets the caller
        stamp the live `chat.event` broadcast with the SAME value the backfill
        (`fetch_session_event_tail`) later serves for that row — the identity the
        shared chat-core reducer's dedupe needs across a fetch/live overlap.

        Simplified lift of v1's `append_session_event`: the INSERT OR IGNORE keyed
        on `event_key` (sha256 of the canonical JSON) AND the `identity` unique
        index is the exactly-once floor B13 needs — a replay-from-start after a
        rediscovery re-appends nothing. v1's suppression_frontier / send-correlation
        machinery is NOT lifted (D3 removed in v2). The caller broadcasts
        `chat.event` iff this returns True, so a duplicate never re-broadcasts.
        It writes no assistant mirror, so a committed call reports a None fate."""
        if not stream_id or limit <= 0:
            return False
        event_json = json.dumps(event, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        event_key = hashlib.sha256(event_json.encode("utf-8")).hexdigest()
        recorded_at = time.time()

        def _op(conn: sqlite3.Connection) -> int | None:
            conn.execute("BEGIN")
            session_created_at = ""
            if ":" in stream_id:
                host, session_name = stream_id.split(":", 1)
                row = conn.execute(
                    "SELECT created_at FROM sessions WHERE host = ? AND session_name = ?",
                    (host, session_name),
                ).fetchone()
                session_created_at = str(row["created_at"] or "") if row else ""
            event_id = self._insert_session_event_conn(conn, stream_id, session_created_at, event, identity)
            if event_id is not None and self._recorded_by_other_lifecycle_conn(
                    conn, stream_id, session_created_at, identity, event_id):
                event_id = None  # re-read history of a resumed seat; kept, not new
            conn.commit()
            return event_id

        def transaction(conn):
            try:
                return _op(conn)
            except BaseException:
                conn.rollback()
                raise
            finally:
                self._archived_events.release()
        event_id = await self.submit(transaction)
        if mirror_fates is not None:
            mirror_fates.append(None)
        timing = request_timing.get()
        if (event_id is not None and timing is not None
                and timing.owner is not None and timing.owner is asyncio.current_task()):
            timing.events_appended += 1
        await self._reconcile_ingested_tell(event)
        return event_id

    async def _reconcile_ingested_tell(self, event: dict[str, Any]) -> None:
        """Bind late native input to the send or tell that submitted it.

        Run on durable replays too, so a crash after append cannot strand proof.
        The promotion rechecks original text, digest, watermark and generation;
        an ingest envelope alone never establishes delivery.
        """
        from queue_map import header_markers
        from tell_proof import (delivery_wire, is_native_input_event, is_structured_claude_queued_user,
                                queued_peer_wire_matches, retained_proof, send_proofs)

        target = str(event.get("stream_id") or "")
        wire = delivery_wire(event)
        queued = is_structured_claude_queued_user(event)

        def bind_send_occurrence(conn):
            from receipt_proof import PENDING_DELIVERIES

            occurrence_wire = wire
            if event.get("kind") == "USER" and event.get("provider_text_digest"):
                request, receipt = event.get("request_id"), event.get("receipt_id")
                stamp = _effective_send_receipt_row(conn, target, request, receipt_id=receipt)
                if stamp is None:
                    return
                source = _send_replay_source(stamp) or _send_pair(stamp)
                for row in reversed(_physical_send_rows(conn, target, source)):
                    anchor = (_send_metadata(row) or {}).get("_input_proof")
                    if isinstance(anchor, dict) and isinstance(anchor.get("wire_text"), str):
                        candidate = anchor["wire_text"]
                        if provider_text_digest(candidate) == event["provider_text_digest"]:
                            occurrence_wire = candidate
                            break
            scope = _history_lifecycle_conn(conn, target, None)
            # Even a quoted reply can help bind an earlier native input. Keep
            # trying on replay, but never let this optional read strand a
            # committed output before broadcast. Native proof stays mandatory.
            owned = not conn.in_transaction
            optional = owned and conn.history_archive_path is not None and not is_native_input_event(event)
            try:
                with nonblocking_history(conn, enabled=optional):
                    candidates = list(send_proofs(conn, target, occurrence_wire, scope=scope))
            except RetentionError as exc:
                if owned and conn.in_transaction:
                    conn.rollback()
                if not optional:
                    raise
                self._archived_events.record_lookup("receipts", exc)
                return
            self._archived_events.record_lookup("receipts")
            deliveries = [payload["delivery"] for payload, _ in candidates]
            for payload, row in candidates:
                delivery = payload["delivery"]
                already_bound = delivery.get("proof_event_id") is not None
                if already_bound and event.get("kind") != "USER":
                    continue
                # The anchor owns the proof fields. The latest row of the same
                # attempt owns state, delivery and attempts, including a fast
                # native-queue landing or a pending result written before us.
                latest = _effective_send_receipt_row(
                    conn, target, row["request_id"], receipt_stream=target)
                if latest is not None and latest["receipt_id"] != row["receipt_id"]:
                    # Older daemons wrote an alias even for an exact replay.
                    # Only its durable source link can lead back to this send.
                    if not _send_event_matches_source(conn, target, dict(latest), [row["request_id"], row["receipt_id"]]):
                        continue
                    latest = _effective_send_receipt_row(
                        conn, target, row["request_id"], receipt_id=row["receipt_id"],
                        receipt_stream=target)
                if latest is not None and latest["reason"] == SWEPT_REASON:
                    _log_late_proof_after_sweep(row["to_stream_id"], row["request_id"])
                    continue
                if latest is None or latest["receipt_id"] != row["receipt_id"]:
                    continue
                pending = (latest["state"] == "accepted" and latest["delivery"] in PENDING_DELIVERIES
                           and latest["reason"] != "front_desk_held")
                # A deadline-settled attempt takes native proof once, as late_proof.
                late = latest["delivery"] == SEND_UNPROVED_DELIVERY
                if late and _send_late_proof(latest):
                    continue
                if already_bound and not (pending or late):
                    continue
                key = (target, row["request_id"], row["receipt_id"])
                physical = _physical_send_rows(conn, target, (row["request_id"], row["receipt_id"]))
                if not physical or _send_attempt_lifecycle(conn, physical) != (
                        delivery["proof_session_created_at"], delivery["proof_generation"]):
                    continue
                occurrence = None
                operator_echo = (queued and _operator_send(row) and event.get("kind") == "USER"
                                 and _send_event_matches_source(conn, target, event, _send_pair(row)))
                queued_proof = False
                if queued and (late or pending and latest["delivery"] == COMMITTED_PENDING_PROOF
                               or operator_echo and (pending or latest["reason"] == "provider_queued")):
                    # The operator's own stamp decides, whatever the text quotes.
                    eligible = operator_echo
                    if pending and not eligible:
                        # Bare echoes require their existing receipt stamp. A structured
                        # peer echo can instead carry its authenticated physical request.
                        stamped = _send_event_matches_source(conn, target, event, _send_pair(row))
                        if header_markers(occurrence_wire):
                            unstamped = event.get("request_id") is None and event.get("receipt_id") is None
                            eligible = (unstamped or stamped) and queued_peer_wire_matches(event, delivery)
                        else:
                            eligible = stamped
                    if eligible:
                        occurrence = _proved_send_user_conn(conn, physical[0], delivery, deliveries, queued=True)
                    if occurrence and pending and not operator_echo:
                        _insert_observed_send_landing(conn, latest, reason="provider_queued")
                        continue
                    queued_proof = occurrence is not None
                occurrence = occurrence or _proved_send_user_conn(conn, physical[0], delivery, deliveries)
                if occurrence is not None:
                    proof = occurrence.proof(delivery)
                    if queued_proof:
                        proof["proof_queued"] = True
                elif event.get("kind") != "USER":
                    proof = retained_proof(conn, payload)
                    if proof is not None:
                        retained = _retained_send_events(conn, proof["proof_event_id"])
                        if retained is None or retained["event_kind"] != "TELL":
                            continue
                else:
                    continue
                if proof is None or (late and occurrence is None):
                    continue
                settled = pending and occurrence is not None
                if already_bound and not (settled or late):
                    continue
                attempts = latest["attempts"]
                if already_bound and latest["delivery"] == "accepted":
                    # The old binder copied its zero-attempt claim over the
                    # actual pending result. Recover that same attempt's count.
                    finish = history_query(conn,
                        "SELECT attempts FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? AND receipt_id=? "
                        "AND state='accepted' AND delivery=? ORDER BY rowid DESC LIMIT 1",
                        (*key, COMMITTED_PENDING_PROOF), receipt_stream=target).fetchone()
                    if finish is not None:
                        attempts = finish["attempts"]
                original_meta = json.loads(row["meta_json"])
                try:
                    meta = json.loads(latest["meta_json"])
                except (TypeError, ValueError):
                    meta = None
                if not isinstance(meta, dict):
                    meta = original_meta
                meta["_input_proof"] = {**original_meta["_input_proof"], **proof}
                row = latest
                _insert_send_receipt_row(conn, to_stream_id=row["to_stream_id"], request_id=row["request_id"],
                    receipt_id=row["receipt_id"], state="landed" if settled else row["state"], optimistic_id=row["optimistic_id"],
                    wire_digest=row["wire_digest"], display_text=row["display_text"], content_kind=row["content_kind"],
                    attachments_json=row["attachments_json"], delivery="landed" if settled else row["delivery"],
                    submission_confirmed=settled or bool(row["submission_confirmed"]),
                    reason=("late_proof:native_user_proof" if late else
                            "provider_queued" if queued_proof else "late_user_proof" if settled else row["reason"]),
                    attempts=attempts, created_at=iso_now(), from_stream_id=row["from_stream_id"],
                    actor_stream_id=row["actor_stream_id"], actor_trusted=bool(row["actor_trusted"]),
                    meta_json=json.dumps(meta, separators=(",", ":")))
        if isinstance(wire, str):
            await self.submit(bind_send_occurrence)
        raw = event.get("raw")
        tell_id = raw.get("tell_id") if event.get("kind") == "TELL" and isinstance(raw, dict) else None
        if (not isinstance(tell_id, str) or not tell_id) and event.get("kind") == "USER":
            # Queued native inputs retain their historical USER identity. Decode
            # only a candidate; promotion still requires exact occurrence proof.
            from message_envelopes import parse_peer_delivery
            candidate = parse_peer_delivery(wire) if isinstance(wire, str) else None
            if candidate:
                tell_id = candidate["id"]
            elif isinstance(wire, str) and wire.startswith("[pentacle-notice:"):
                tell_id = await self.submit(lambda conn: next((row[0] for row in conn.execute(
                    f"SELECT tell_id FROM v2_tell_deliveries WHERE {DELIVERY_PROOF_VALID} "
                    f"AND {DELIVERY_PROOF_TARGET}=? AND {DELIVERY_PROOF_WIRE}=?", (target, wire))), None))
        if not isinstance(tell_id, str) or not tell_id:
            return
        prior = await self.get_tell_delivery(tell_id)
        if (prior is not None and self._late_proof_eligible(prior)
                and prior["delivery"].get("to_stream_id") == event.get("stream_id")):
            await self.promote_tell_delivery(tell_id, prior["payload_digest"], reconcile=True)

    def _late_proof_eligible(self, prior: dict[str, Any]) -> bool:
        """A row the ordinary late-proof transition may retry; proof still decides."""
        delivery = prior.get("delivery")
        if (not isinstance(delivery, dict) or not isinstance(prior.get("payload_digest"), str)
                or delivery.get("delivery_status") not in COMMITTED_PENDING_PROOF_STATUSES | {"delivered"}
                or delivery.get("notification_answer_generation")):
            return False
        if delivery.get("delivery_status") == "proof_unavailable" and delivery.get("submission_attempts") == 0:
            # A preparation is its own boot's live custody. Only one stamped by
            # an earlier boot is abandoned; an unstamped row stays excluded.
            boot = delivery.get("prepared_boot_id")
            return isinstance(boot, str) and bool(boot) and boot != self.boot_id
        return True

    async def reconcile_prior_boot_tells(self) -> int:
        """Once per boot: retry exact proof for preparations an earlier boot left.

        Covers input the old process ingested before it died, which no later
        ingest replays. Returns the number of rows promoted.
        """
        def candidates(conn):
            return [(row[0], json.loads(row[1])) for row in conn.execute(
                "SELECT tell_id, reply FROM v2_tell_deliveries WHERE CASE WHEN json_valid(reply) THEN "
                "json_extract(reply,'$.delivery.delivery_status')='proof_unavailable' "
                "AND json_extract(reply,'$.delivery.submission_attempts')=0 "
                "AND json_extract(reply,'$.delivery.prepared_boot_id') IS NOT NULL END")]
        started = time.monotonic()
        rows = await self.submit(candidates)
        promoted = 0
        for tell_id, prior in rows:
            try:
                if self._late_proof_eligible(prior) and await self.promote_tell_delivery(
                        tell_id, prior["payload_digest"], reconcile=True):
                    promoted += 1
            except Exception as exc:  # noqa: BLE001 - one bad row never blocks the rest
                log.warning("prior-boot tell sweep skipped tell_id=%s: %s", tell_id, exc)
        log.info("prior-boot tell sweep candidates=%d promoted=%d elapsed_ms=%.1f",
                 len(rows), promoted, (time.monotonic() - started) * 1000)
        return promoted

    async def tell_event_identity(
        self, stream_id: str, identity: str, event: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Probe, and when `event` is given atomically append, one backend
        routine event by its retained `(stream_id, session_created_at, identity)`.

        Returns `{"state": "existing"|"absent"|"inserted", "event": ...}`. An
        existing row is returned untouched so the caller can compare it with the
        retried payload; nothing is ever overwritten. Used by keyed tell/send
        routine ingress; other event writers use `append_session_event`."""
        event_json = (
            json.dumps(event, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
            if event is not None else None
        )

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            session_created_at = ""
            if ":" in stream_id:
                host, session_name = stream_id.split(":", 1)
                row = conn.execute(
                    "SELECT created_at FROM sessions WHERE host = ? AND session_name = ?",
                    (host, session_name),
                ).fetchone()
                session_created_at = str(row["created_at"] or "") if row else ""
            retained = conn.execute(
                "SELECT event_json FROM session_event_tail "
                "WHERE stream_id = ? AND session_created_at = ? AND identity = ?",
                (stream_id, session_created_at, identity),
            ).fetchone()
            if retained is not None:
                try:
                    prior = json.loads(retained["event_json"])
                except (TypeError, ValueError):
                    prior = None
                return {"state": "existing", "event": prior if isinstance(prior, dict) else {}}
            if event_json is None:
                return {"state": "absent", "event": None}
            conn.execute(
                """
                INSERT OR IGNORE INTO session_event_tail(
                    stream_id, session_created_at, event_key, event_json, event_ts,
                    recorded_at, identity
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (stream_id, session_created_at,
                 hashlib.sha256(event_json.encode("utf-8")).hexdigest(), event_json,
                 event.get("timestamp"), time.time(), identity),
            )
            conn.commit()
            return {"state": "inserted", "event": event}

        return await self.submit(_op)

    async def chat_history_readable(self, stream_id, generation):
        host, _, name = stream_id.partition(":")
        return await self.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_chat_checkpoints c JOIN v2_session_generation_history h "
            "USING(host,session_name,generation) WHERE c.host=? AND c.session_name=? "
            "AND c.generation=? LIMIT 1", (host, name, generation),
        ).fetchone() is not None)

    def _history_deliveries(self, conn, shared):
        """Called on the connection's own thread, inside the reader's savepoint."""
        if conn.history_reader:
            from tell_proof import DeliveryLookup, ProjectionDeliveries, ProjectionReuse
            version = _history_delivery_key(conn)
            previous = getattr(conn, "projection_version", None)
            if previous != version:
                changes = DeliveryLookup.changes(self._delivery_changes, previous, version)
                if not changes or not conn.projection_deliveries.advance(changes):
                    conn.projection_deliveries = ProjectionDeliveries()
                conn.projection_version = version
            deliveries = conn.projection_deliveries
            deliveries.reuse = deliveries.reuse or ProjectionReuse()
        else:
            deliveries = conn.delivery_lookup.get(conn, shared=shared)
        deliveries.reuse.enable_dispatch()
        deliveries.reuse.enable_exact_anchors()
        return deliveries

    async def fetch_session_event_page(
        self,
        stream_id: str,
        *,
        before_daemon_seq: int | None,
        limit: int,
        generation: str | None = None,
        after_daemon_seq: int | None = None,
        history: bool = False,
        history_name: str = store_call_diag.WIRE_HISTORY_PAGE,
    ) -> list[dict[str, Any]]:
        """Fetch one newest-first cursor page, returned oldest-first.

        The SQL limit is the page bound, not the requested history length. A
        caller can therefore walk a permanently large tail without loading the
        whole stream into one Python list or frame.
        ``after_daemon_seq`` filters raw rows before that bound and projection;
        it preserves filtering the returned newest page by the same watermark.

        The connection keeps its delivery lookup across unrelated local writes,
        and a history reader across unrelated commits. A caller's outer transaction always gets a private lookup instead.

        The result is a ``SessionEventPage`` carrying the lifecycle this same
        snapshot read. A zero-limit history read reads only that lifecycle.
        """
        read = self._session_event_page_reader(
            stream_id, before_daemon_seq=before_daemon_seq, limit=limit,
            generation=generation, after_daemon_seq=after_daemon_seq,
        )
        if read is None and not (history and limit <= 0):
            return []

        # The snapshot owns one sample. Do not capture the snapshot itself in
        # its closure or leave a reference on the connection's delivery cache.
        sample = {} if history and history_name == store_call_diag.WIRE_HISTORY_PAGE else None

        def snapshot(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            shared = not conn.in_transaction
            conn.execute("SAVEPOINT session_history_snapshot")
            try:
                phases = sample if conn.history_reader else None
                with store_call_diag.episode_phase(phases, "lifecycle"):
                    created_at, session_generation = _history_lifecycle_conn(conn, stream_id, generation)
                with store_call_diag.episode_phase(phases, "rows"):
                    newest_first = read(conn) if read is not None else None
                if newest_first is None:
                    return SessionEventPage(session_created_at=created_at,
                                            session_generation=session_generation)
                with store_call_diag.episode_phase(phases, "lookup"):
                    deliveries = self._history_deliveries(conn, shared)
                    if conn.history_reader:
                        # Keep only this recipient's indexed proof rows on the history
                        # reader. Each page still checks the current delivery revision.
                        deliveries = deliveries.for_proof(stream_id)
                        conn.projection_deliveries = deliveries
                try:
                    if phases is not None:
                        deliveries.reuse.rebuild_timer = lambda: store_call_diag.episode_phase(phases, "delivery_rebuild")
                    with store_call_diag.episode_phase(phases, "projection_inclusive"):
                        return SessionEventPage(reversed(_project_session_events_conn(
                            conn, newest_first, deliveries=deliveries, source_scope=(created_at, session_generation),
                            mark=self.mark_last_line)),
                            session_created_at=created_at, session_generation=session_generation)
                finally:
                    deliveries.reuse = None
            finally:
                conn.execute("RELEASE session_history_snapshot")

        if history:
            snapshot.__qualname__ = history_name
            if sample is not None:
                snapshot._history_phase_ms = sample
            return await self.read_history(snapshot)
        return await self.submit(snapshot)

    def _session_event_page_reader(
        self,
        stream_id: str,
        *,
        before_daemon_seq: int | None,
        limit: int,
        generation: str | None,
        after_daemon_seq: int | None,
    ) -> Callable[[sqlite3.Connection], list[dict[str, Any]] | None] | None:
        if not stream_id or limit <= 0:
            return None

        host, separator, session_name = str(stream_id or "").partition(":")
        if not separator or not host or not session_name:
            return None

        def read(conn: sqlite3.Connection) -> list[dict[str, Any]] | None:
            where = "t.stream_id = ? AND t.session_created_at = s.created_at"
            params: list[Any] = [host, session_name, stream_id]
            if generation is not None:
                proof = conn.execute(
                    "SELECT c.session_created_at FROM v2_chat_checkpoints c "
                    "JOIN v2_session_generation_history h USING(host,session_name,generation) "
                    "WHERE c.host=? AND c.session_name=? AND c.generation=? LIMIT 1",
                    (host, session_name, generation),
                ).fetchone()
                if proof is None:
                    return None
                where = "t.stream_id = ? AND t.session_created_at = ?"
                params = [stream_id, proof[0]]
            if before_daemon_seq is not None:
                where += " AND t.event_id < ?"
                params.append(int(before_daemon_seq))
            if after_daemon_seq is not None:
                where += " AND t.event_id > ?"
                params.append(int(after_daemon_seq))
            params.append(int(limit))
            join = "JOIN sessions s ON s.host=? AND s.session_name=?" if generation is None else ""
            rows = conn.execute(
                f"""
                SELECT t.event_id, t.event_json FROM session_event_tail t
                {join}
                WHERE {where}
                ORDER BY t.event_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            newest_first: list[dict[str, Any]] = []
            for row in rows:
                try:
                    event = json.loads(row["event_json"])
                except (TypeError, ValueError):
                    continue
                if isinstance(event, dict):
                    # Stamp the durable per-daemon `daemon_seq` the reducer keys on.
                    # event_id is NOT persisted inside event_json (it's the row id,
                    # assigned post-serialize), so the same row carries the same
                    # value here as on its live broadcast (append_session_event).
                    event["daemon_seq"] = int(row["event_id"])
                    newest_first.append(event)
            return newest_first

        return read

    async def fetch_session_event_tail_for_proof(
        self, stream_id: str, *, after_daemon_seq: int, limit: int, generation: str | None = None,
        physical_send: tuple[str, str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read bounded proof rows in the current or requested lifecycle.

        On the writer, so behind every write queued before it: only here may a
        missing row end a wait for proof."""
        snapshot = self._proof_tail_snapshot(
            stream_id, after_daemon_seq=after_daemon_seq, limit=limit, generation=generation,
            physical_send=physical_send)
        return [] if snapshot is None else await self.submit(snapshot)

    async def read_session_event_tail_for_proof(
        self, stream_id: str, *, wait_s: float, after_daemon_seq: int, limit: int,
        generation: str | None = None, physical_send: tuple[str, str, str] | None = None,
    ) -> list[dict[str, Any]] | None:
        """The same rows from the history reader's committed snapshot, off the writer.

        Only a hint: a row committed a moment later can take a match away. None when
        that reader has no answer within `wait_s`: there is none, it has other work,
        such as opening a chat, or it failed. The caller then asks the writer."""
        if not self._shareable or self._history_binding is None:
            return None
        snapshot = self._proof_tail_snapshot(
            stream_id, after_daemon_seq=after_daemon_seq, limit=limit, generation=generation,
            physical_send=physical_send)
        if snapshot is None:
            return []
        deadline = time.monotonic() + wait_s

        @wraps(snapshot)
        def timely(conn):
            # The reader's connection may have opened only now.
            if time.monotonic() >= deadline:
                raise TimeoutError("proof read expired before execution")
            return snapshot(conn)
        try:
            async with asyncio.timeout(wait_s):
                return await self.read_history(timely, deadline=deadline, only_idle=True)
        except (TimeoutError, StoreReadBusy):
            return None
        except Exception:
            if not self._proof_reader_failed:
                self._proof_reader_failed = True
                log.warning("proof read failed on the history reader; the writer answers", exc_info=True)
            return None

    def _proof_tail_snapshot(self, stream_id, *, after_daemon_seq, limit, generation, physical_send):
        from tell_proof import delivery_wire, input_origin

        read = self._session_event_page_reader(
            stream_id, before_daemon_seq=None, limit=limit, generation=generation,
            after_daemon_seq=after_daemon_seq,
        )
        if read is None:
            return None

        def snapshot(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            shared = not conn.in_transaction
            deliveries = None
            conn.execute("SAVEPOINT session_history_snapshot")
            try:
                events = []
                native_user = None
                queued_user = None
                for row in read(conn) or []:
                    event = _strip_reserved_daemon_notice(row)
                    if physical_send is not None and event.get("kind") == "USER":
                        request, receipt, wire = physical_send
                        raw = event.get("raw") or {}
                        if raw.get("subtype") == "queued-command":
                            if queued_user is None:
                                rows = _physical_send_rows(conn, stream_id, (request, receipt))
                                if rows and _operator_send(rows[0]):
                                    echo = physical_send_user_occurrence(
                                        conn, stream_id, (request, receipt), wire, queue_echo=True)
                                    queued_user = echo.member_ids if echo else frozenset()
                                else:
                                    queued_user = False
                            if queued_user is not False and event["daemon_seq"] not in queued_user:
                                continue
                            if (event.get("receipt_id") and not _send_event_matches_source(
                                    conn, stream_id, event, (request, receipt))):
                                continue
                        else:
                            if native_user is None:
                                occurrence = physical_send_user_occurrence(conn, stream_id, (request, receipt), wire)
                                native_user = occurrence.member_ids if occurrence is not None else frozenset()
                            if event["daemon_seq"] not in native_user:
                                continue
                    if event.get("kind") == "TELL":
                        # History uses the full wire for non-peer native TELLs.
                        wire = delivery_wire(event)
                        if wire != event.get("text"):
                            if deliveries is None:
                                deliveries = self._history_deliveries(conn, shared).for_proof(stream_id)
                            origin = input_origin(conn, event, event["daemon_seq"], deliveries=deliveries)
                            if origin["kind"] != "peer":
                                event["text"] = wire
                    events.append(event)
                return list(reversed(events))
            finally:
                if deliveries is not None:
                    deliveries.reuse = None
                conn.execute("RELEASE session_history_snapshot")

        snapshot.__qualname__ = "Store.fetch_session_event_tail_for_proof.<locals>.snapshot"
        return snapshot

    async def fetch_session_event_watermark(self, stream_id: str) -> int:
        """Newest durable row in the current session, without decode/projection.

        Undecodable rows still fence the next append: all future events receive
        larger IDs, so they cannot change a post-watermark proof outcome.
        """
        host, separator, session_name = str(stream_id or "").partition(":")
        if not separator or not host or not session_name:
            return 0

        def _op(conn: sqlite3.Connection) -> int:
            row = conn.execute(
                "SELECT max(t.event_id) FROM session_event_tail t "
                "JOIN sessions s ON s.host=? AND s.session_name=? "
                "WHERE t.stream_id=? AND t.session_created_at=s.created_at",
                (host, session_name, stream_id),
            ).fetchone()
            return int(row[0] or 0)

        return await self.submit(_op)

    async def fetch_session_event_tail(
        self, stream_id: str, *, limit: int, generation: str | None = None,
        after_daemon_seq: int | None = None,
    ) -> list[dict[str, Any]]:
        """Newest `limit` raw rows after an optional watermark, oldest-first.

        The bound applies before decoding, exactly as for an unfiltered tail.
        """
        return await self.fetch_session_event_page(
            stream_id, before_daemon_seq=None, limit=limit, generation=generation,
            after_daemon_seq=after_daemon_seq,
        )

    async def list_open_usage_fence_rows(self, host: str) -> list[dict[str, Any]]:
        """Current host fence metadata in one snapshot, without history hydration."""
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                """SELECT s.host, s.session_name, s.provider, s.pane_pid,
                          s.created_at, s.account_binding,
                          g.generation AS session_generation
                   FROM sessions s
                   LEFT JOIN v2_session_generations g
                     ON g.host=s.host AND g.session_name=s.session_name
                   WHERE s.host=? AND s.status='open'
                     AND s.provider IN ('codex','claude')
                   ORDER BY s.rowid""",
                (host,),
            ).fetchall()
            # Preserve the ordinary row decoder's optional binding semantics;
            # _session_row would also hydrate usage/report/capacity state.
            return [_row(row) for row in rows]

        return await self.submit(_op)

    async def list_open_sessions_with_event_summary(self) -> list[dict[str, Any]]:
        """Open rows plus lifecycle-matched event state from one DB snapshot."""

        def _op(conn: sqlite3.Connection, shared: bool) -> list[dict[str, Any]]:
            rows = conn.execute(
                f"""
                SELECT s.*,
                       EXISTS (
                           SELECT 1 FROM session_event_tail t
                           WHERE t.stream_id = s.host || ':' || s.session_name
                             AND t.session_created_at = s.created_at
                       ) AS _bootstrap_event_seen,
                       COALESCE((
                           SELECT event_ts FROM (
                               SELECT * FROM (
                                   SELECT event_ts, event_id, {EVENT_ACTIVITY_RANK} AS rank
                                   FROM session_event_tail
                                   WHERE stream_id = s.host || ':' || s.session_name
                                     AND session_created_at = s.created_at
                                     AND {EVENT_ACTIVITY_RANK} >= 0
                                   ORDER BY rank DESC, event_id DESC LIMIT 1
                               )
                               UNION ALL
                               SELECT * FROM (
                                   SELECT event_ts, event_id, julianday(event_ts) AS rank
                                   FROM session_event_tail
                                   WHERE stream_id = s.host || ':' || s.session_name
                                     AND session_created_at = s.created_at
                                     AND {EVENT_ACTIVITY_RANK} = -1
                                     AND julianday(event_ts) IS NOT NULL
                                   ORDER BY rank DESC, event_id DESC LIMIT 1
                               )
                           ) ORDER BY rank DESC, event_id DESC LIMIT 1
                       ), '') AS last_event_at
                FROM sessions s
                WHERE s.status = 'open'
                ORDER BY s.rowid
                """
            ).fetchall()
            result = [_session_row(conn, row) for row in rows]
            deliveries = self._history_deliveries(conn, shared)
            try:
                for session in result:
                    _restore_message_summary_conn(conn, session, deliveries=deliveries, mark=self.mark_last_line)
                return result
            finally:
                deliveries.reuse = None

        def snapshot(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            shared = not conn.in_transaction
            conn.execute("SAVEPOINT session_inventory_snapshot")
            try:
                return _op(conn, shared)
            finally:
                conn.execute("RELEASE session_inventory_snapshot")

        return await self.submit(snapshot)

    async def bind_observer_transcript(
        self, stream_id: str, *, generation: str, pane_pid: str,
        expected: dict[str, Any], transcript: dict[str, Any],
    ) -> bool:
        """Retain the first proven file under the same open provider birth."""
        host, _, name = stream_id.partition(":")
        def op(conn: sqlite3.Connection) -> bool:
            row = _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=? AND status='open'",
                (host, name),
            ).fetchone())
            if not row or row.get("session_generation") != generation or str(row.get("pane_pid") or "") != pane_pid:
                return False
            binding = row.get("observer_binding")
            if not isinstance(binding, dict) or binding != expected or binding.get("generation") != generation:
                return False
            prior = binding.get("transcript")
            if prior is not None and prior != transcript:
                return False
            conn.execute("UPDATE sessions SET observer_binding=? WHERE host=? AND session_name=?",
                         (json.dumps({**binding, "transcript": transcript}, separators=(",", ":")), host, name))
            conn.commit()
            return True
        return await self.submit(op)

    async def rebind_observer_pane(
        self, stream_id: str, *, generation: str, pane_pid: str,
        pane_started_at: str, expected: dict[str, Any], pane_birth: list | None = None,
    ) -> dict[str, Any] | None:
        """Retarget a PROVEN binding's stale pane PID/start to the in-place
        replacement process within the SAME generation, keeping every other
        proven field (generation, executable, transcript). Returns the new
        binding on success, else None.

        The atomic CAS against ``expected`` is the only guarantee here: it fails
        closed if the binding changed underneath (a concurrent rebind), if the
        row is no longer open or on a different generation, if the durable row's
        pane_pid is not already the replacement pane (so a rebind can only follow
        the reconciler, never lead it), or if the binding has no proven transcript
        anchor. Same-rollout identity is the caller's proof (see
        ``Ingest._maybe_rebind_observer_pane``)."""
        pane_started_at = canonical_start(pane_started_at)
        if not pane_started_at:
            return None
        host, _, name = stream_id.partition(":")
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = _session_row(conn, conn.execute(
                "SELECT * FROM sessions WHERE host=? AND session_name=? AND status='open'",
                (host, name),
            ).fetchone())
            if not row or row.get("session_generation") != generation or str(row.get("pane_pid") or "") != pane_pid:
                return None
            binding = row.get("observer_binding")
            if not isinstance(binding, dict) or binding != expected or binding.get("generation") != generation:
                return None
            if not isinstance(binding.get("transcript"), dict):
                return None
            if binding.get("pane_pid") == pane_pid and (binding.get("birth") == pane_birth
                    if pane_birth is not None else canonical_start(binding.get("pane_started_at")) == pane_started_at):
                return None
            updated = {**binding, "pane_pid": pane_pid, "pane_started_at": pane_started_at}
            if pane_birth is not None:
                updated["birth"] = pane_birth
            conn.execute("UPDATE sessions SET observer_binding=? WHERE host=? AND session_name=?",
                         (json.dumps(updated, separators=(",", ":")), host, name))
            conn.commit()
            return updated
        return await self.submit(op)

    async def count_session_events(
        self,
        stream_id: str,
        *,
        kind: str,
        minimum: int | None = None,
        session_created_at: str | None = None,
        provider: str | None = None,
        exclude_sidechain: bool = False,
        recorded_before: float | None = None,
        operator_only: bool = False,
        operator_after: float | None = None,
    ) -> int:
        """Count matching normalized events without crossing lifecycle bounds.

        ``session_created_at`` is the durable v2 lifecycle boundary copied onto
        each tail row. Callers that need lifecycle-scoped evidence must provide
        it; an empty supplied boundary fails closed because legacy rows without
        a boundary cannot be proven to belong to the live generation. Optional
        provider and sidechain filters are applied to the normalized JSON.
        When ``recorded_before`` is supplied, only rows durably recorded at or
        before that wall-clock cutoff are considered.
        For operator-only counts, ``operator_after`` bounds the normalized
        human turn timestamp, so replayed older input cannot rearm a reminder.
        When ``minimum`` is supplied, stop after reaching that threshold while
        iterating the cursor rather than materializing the complete tail.
        """
        if not stream_id or not kind:
            return 0
        threshold = None if minimum is None else max(0, int(minimum))
        if threshold == 0:
            return 0
        lifecycle = None if session_created_at is None else str(session_created_at or "").strip()
        if lifecycle == "":
            return 0
        provider_name = None if provider is None else str(provider or "").strip().lower()
        if provider is not None and not provider_name:
            return 0
        host, separator, session_name = str(stream_id or "").partition(":")
        if not separator or not host or not session_name:
            return 0

        def _op(conn: sqlite3.Connection) -> int:
            clauses = ["t.stream_id = ?", "t.session_created_at = s.created_at"]
            params: list[Any] = [host, session_name, stream_id]
            if lifecycle is not None:
                clauses.append("t.session_created_at = ?")
                params.append(lifecycle)
            if recorded_before is not None:
                clauses.append("t.recorded_at <= ?")
                params.append(float(recorded_before))
            rows = conn.execute(
                "SELECT t.event_json FROM session_event_tail t "
                "JOIN sessions s ON s.host=? AND s.session_name=? WHERE "
                + " AND ".join(clauses)
                + " ORDER BY t.event_id DESC",
                params,
            )
            count = 0
            for row in rows:
                try:
                    event = json.loads(row["event_json"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(event, dict) or str(event.get("kind") or "") != kind:
                    continue
                if provider_name is not None and str(event.get("provider") or "").lower() != provider_name:
                    continue
                if exclude_sidechain:
                    raw = event.get("raw")
                    if isinstance(raw, dict) and bool(raw.get("is_sidechain", raw.get("isSidechain", False))):
                        continue
                if operator_only:
                    from sessions import operator_user_epoch
                    epoch = operator_user_epoch(event, lifecycle)
                    if epoch is None or (operator_after is not None and epoch <= operator_after):
                        continue
                count += 1
                if threshold is not None and count >= threshold:
                    return count
            return count

        return await self.submit(_op)

    def _known(self, fields: dict[str, Any]) -> dict[str, Any]:
        """Drop keys that are not real `sessions` columns — callers pass
        presentation-only fields such as `stream_id` alongside durable columns."""
        return {k: v for k, v in fields.items() if k in self._columns and k not in ("host", "session_name")}


def _enc_report(column: str, value: Any) -> Any:
    if value is None:
        return None
    return json.dumps(value, separators=(",", ":")) if column in REPORT_JSON_COLUMNS else value


def _decode_tell_envelope(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Decode a durable tell envelope without changing its state."""
    if row is None:
        return None
    try:
        payload = json.loads(row["reply"])
    except (TypeError, ValueError, KeyError):
        return None
    if not isinstance(payload, dict):
        return None
    payload.setdefault("ledger_row_id", int(row["ledger_row_id"]))
    payload.setdefault("created_at", row["created_at"])
    return payload


def _advisor_rule_principal(conn, binding_conn):
    from store_assistant_binding import _seat_conn
    from store_host_transfer import authority_state

    try:
        advisor = binding_conn(conn)
    except ValueError:
        return None
    if advisor["state"] != "ready":
        return None
    stream, generation = advisor["stream_id"], advisor["generation"]
    seat = _seat_conn(conn, stream)
    if (seat is None or seat.get("closed_at") or seat.get("presumed_dead_at")
            or authority_state(conn, stream, generation)):
        return None
    return advisor


def _advisor_rule_accept_conn(conn, review, actor, binding_conn):
    from _shared.advisor_rule import STAMP_FIELDS, valid_principals, valid_review
    from sessions import VerbError

    if not valid_review(review):
        raise VerbError("advisor_rule_invalid", "invalid advisor rule report")
    advisor = _advisor_rule_principal(conn, binding_conn)
    if advisor is None or (advisor["stream_id"], advisor["generation"]) != actor:
        raise VerbError("advisor_rule_advisor_unverified", "live retained advisor required")

    tell_id = review["fd_event_id"]
    row = conn.execute(
        "SELECT rowid AS ledger_row_id,reply,created_at FROM v2_tell_deliveries WHERE tell_id=?",
        (tell_id,),
    ).fetchone()
    envelope = _decode_tell_envelope(row) or {}
    intent, reply, delivery = (envelope.get(key) for key in ("advisor_rule_intent", "reply", "delivery"))
    event_error = VerbError("advisor_rule_event_unverified", "confirmed advisor-rule dispatch required")
    if (not all(isinstance(part, dict) for part in (intent, reply, delivery))
            or intent.keys() != STAMP_FIELDS | {"operator_message_id", "wire_sha256"}
            or not valid_principals(intent) or intent["operator_message_id"] != review["operator_message_id"]):
        raise event_error
    for part in (reply, delivery):
        if (part.get("tell_id") != tell_id or part.get("delivery_status") != "delivered"
                or part.get("submission_confirmed") is not True
                or part.get("to_stream_id") != intent["advisor_stream_id"]):
            raise event_error
    if (delivery.get("original_to_stream_id") != intent["advisor_stream_id"]
            or delivery.get("route_hops") != [intent["advisor_stream_id"]]
            or delivery.get("proof_generation") != intent["advisor_generation"]
            or delivery.get("proof_state") != "proven"
            or type(delivery.get("proof_event_id")) is not int
            or type(delivery.get("proof_watermark")) is not int
            or delivery["proof_event_id"] <= delivery["proof_watermark"]
            or delivery.get("sender_kind") != "peer" or delivery.get("sender_verified") is not True
            or (delivery.get("from_stream_id"), delivery.get("sender_generation"))
               != (intent["fd_stream_id"], intent["fd_generation"])
            or not envelope.get("payload_digest") or delivery.get("request_payload_hash") != envelope["payload_digest"]):
        raise event_error
    wire = delivery.get("text")
    if not isinstance(wire, str):
        raise event_error
    header, separator, body = wire.partition("\n")
    if (not separator or not body or header != f"[from {intent['fd_stream_id']}] [tell:{tell_id}]"
            or hashlib.sha256(wire.encode("utf-8")).hexdigest() != intent["wire_sha256"]
            or hashlib.sha256(body.encode("utf-8")).hexdigest() != intent["operator_text_sha256"]):
        raise event_error
    if (intent["advisor_stream_id"], intent["advisor_generation"]) != actor:
        raise VerbError("advisor_rule_advisor_unverified", "dispatch belongs to another advisor generation")
    return {**review, **{key: intent[key] for key in STAMP_FIELDS}}


def _report_row(row: sqlite3.Row | None, *, include_advisor_rule: bool = False) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out.pop("exchange_json", None)
    raw_accept = out.pop("advisor_rule_accept", None)
    for col in REPORT_JSON_COLUMNS:
        raw = out.get(col)
        out[col] = json.loads(raw) if isinstance(raw, str) and raw else None
    if include_advisor_rule and raw_accept is not None:
        from _shared.advisor_rule import valid_accept
        try:
            stamp = json.loads(raw_accept)
        except (TypeError, ValueError):
            stamp = None
        if valid_accept(stamp, out):
            out["advisor_rule_accept"] = stamp
    return out


def _report_replay_matches(stored: dict[str, Any], incoming: dict[str, Any]) -> bool:
    recorded_hash = str(stored.get("request_payload_hash") or "")
    incoming_hash = str(incoming.get("request_payload_hash") or "")
    if recorded_hash and incoming_hash:
        return recorded_hash == incoming_hash
    return all(stored.get(column) == incoming.get(column) for column in REPORT_IDENTITY_COLUMNS)


def _session_for_stream_conn(conn: sqlite3.Connection, stream_id: str) -> dict[str, Any] | None:
    host, separator, session_name = str(stream_id or "").partition(":")
    if not separator or not host or not session_name:
        return None
    return _session_row(conn, conn.execute(
        "SELECT * FROM sessions WHERE host=? AND session_name=?", (host, session_name)
    ).fetchone())


def _attestation_spec_identities(
    session: dict[str, Any] | None,
    canonical_spec_identity: Callable[[str | None], str | None] | None,
) -> set[str]:
    """Return only resolver-proven canonical IDs for QA attestation.

    Stored raw spellings remain readable for historical compatibility, but no
    raw value may authorize READY when catalog resolution is unavailable,
    ambiguous, missing, or errors.
    """
    if not callable(canonical_spec_identity):
        return set()
    source = (session or {}).get("qualified_spec_ids") or (session or {}).get("spec_ids")
    identities: set[str] = set()
    for spec_id in normalize_spec_ids(source, (session or {}).get("spec_id")):
        try:
            resolved = canonical_spec_identity(spec_id)
        except SpecInputsUnavailable:
            raise
        except Exception:
            continue
        identity = str(resolved or "").strip()
        if identity:
            identities.add(identity)
    return identities


def _qa_attestation_validation_conn(
    conn: sqlite3.Connection,
    *,
    reporting_stream_id: str,
    completion_kind: object,
    attestation: object,
    mode: str,
    canonical_spec_identity: Callable[[str | None], str | None] | None = None,
) -> dict[str, Any] | None:
    """Derive READY authority only from the serialized v2 durable ledger."""
    if completion_kind != "implementation_ready" or mode == "off":
        return None

    qa_stream_id = attestation.get("stream_id") if isinstance(attestation, dict) else None
    qa_report_id = attestation.get("report_id") if isinstance(attestation, dict) else None
    reasons: list[str] = []
    matched_spec_ids: list[str] = []
    if attestation is None:
        reasons.append("missing_attestation")
    else:
        if qa_stream_id == reporting_stream_id:
            reasons.append("self_reference")
        reporter = _session_for_stream_conn(conn, reporting_stream_id)
        qa_session = _session_for_stream_conn(conn, str(qa_stream_id or ""))
        if qa_session is None:
            reasons.append("unknown_qa_stream")
        reporter_specs = _attestation_spec_identities(reporter, canonical_spec_identity)
        qa_specs = _attestation_spec_identities(qa_session, canonical_spec_identity)
        matched_spec_ids = sorted(reporter_specs & qa_specs)
        if not matched_spec_ids:
            reasons.append("spec_binding_mismatch")
        qa_report = _report_row(conn.execute(
            "SELECT * FROM v2_reports WHERE report_id=?", (qa_report_id,)
        ).fetchone()) if qa_report_id else None
        if qa_report is None:
            reasons.append("unknown_qa_report")
        else:
            if qa_report.get("from_stream_id") != qa_stream_id:
                reasons.append("qa_report_stream_mismatch")
            if qa_report.get("status") != "done":
                reasons.append("qa_report_not_done")
            if qa_report.get("qa_verdict") != "accept":
                reasons.append("qa_verdict_not_accept")

    ordered_reasons = [reason for reason in QA_ATTESTATION_REASON_ORDER if reason in reasons]
    return {
        "state": "verified" if not ordered_reasons else "unverified",
        "reasons": ordered_reasons,
        "matched_spec_ids": matched_spec_ids,
        "qa_stream_id": qa_stream_id,
        "qa_report_id": qa_report_id,
    }


def _awaiter_target_msg_id(msg_id: int | None) -> int:
    """Use a non-NULL key for the stream-only await form."""
    return -1 if msg_id is None else int(msg_id)


def _awaiter_session_state_conn(
    conn: sqlite3.Connection, stream_id: str,
) -> tuple[str, bool]:
    """Return `(current_generation, terminal)` for one target stream."""
    host, separator, session_name = str(stream_id or "").partition(":")
    if not separator or not host or not session_name:
        return "", False
    row = conn.execute(
        "SELECT s.status, COALESCE(g.generation, '') AS generation "
        "FROM sessions s LEFT JOIN v2_session_generations g "
        "ON g.host=s.host AND g.session_name=s.session_name "
        "WHERE s.host=? AND s.session_name=?",
        (host, session_name),
    ).fetchone()
    if row is not None:
        return str(row["generation"] or ""), str(row["status"] or "") != "open"
    reap = conn.execute(
        "SELECT reap_status FROM session_reap WHERE stream_id=?",
        (stream_id,),
    ).fetchone()
    return "", reap is not None and str(reap["reap_status"] or "") == "reaped"


def _report_for_awaiter_conn(
    conn: sqlite3.Connection, stream_id: str, target_msg_id: int,
) -> dict[str, Any] | None:
    sql = "SELECT * FROM v2_reports WHERE from_stream_id=? "
    args: list[Any] = [stream_id]
    if target_msg_id >= 0:
        sql += "AND msg_id=? "
        args.append(target_msg_id)
    sql += "AND status IN ('done','error','aborted') "
    sql += "ORDER BY ledger_row_id DESC LIMIT 1"
    return _report_row(conn.execute(sql, args).fetchone())


def _write_awaiter_report_conn(
    conn: sqlite3.Connection,
    stream_id: str,
    session_generation: str,
    target_msg_id: int,
    report: dict[str, Any],
    resolved_at: str,
) -> None:
    conn.execute(
        "INSERT INTO v2_awaiters "
        "(stream_id,session_generation,target_msg_id,outcome,report_id,ledger_row_id,reason,requested_at,resolved_at) "
        "VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(stream_id,session_generation,target_msg_id) DO UPDATE SET "
        "outcome='report',report_id=excluded.report_id,ledger_row_id=excluded.ledger_row_id, "
        "reason='report_ingested',resolved_at=excluded.resolved_at",
        (
            stream_id, session_generation, target_msg_id, "report",
            report["report_id"], report["ledger_row_id"], "report_ingested",
            resolved_at, resolved_at,
        ),
    )


def _resolve_awaiters_for_report_conn(
    conn: sqlite3.Connection, report: dict[str, Any],
) -> None:
    """Promote pending or lower-trust close outcomes to one real report."""
    conn.execute(
        "UPDATE v2_awaiters SET outcome='report', report_id=?, ledger_row_id=?, "
        "reason='report_ingested', resolved_at=? "
        "WHERE stream_id=? AND outcome IN ('pending','closed_without_report') "
        "AND (target_msg_id=? OR target_msg_id=-1)",
        (
            report["report_id"], report["ledger_row_id"], iso_now(),
            report["from_stream_id"], report["msg_id"],
        ),
    )


def _awaiter_row(conn: sqlite3.Connection, row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    target_msg_id = int(out.get("target_msg_id", -1))
    out["msg_id"] = None if target_msg_id < 0 else target_msg_id
    out["result_kind"] = out.get("outcome")
    out["report"] = None
    if out.get("report_id"):
        out["report"] = _report_row(conn.execute(
            "SELECT * FROM v2_reports WHERE report_id=?", (out["report_id"],)
        ).fetchone())
    return out


def _session_reap_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    raw = out.get("survivors")
    if isinstance(raw, str):
        try:
            out["survivors"] = json.loads(raw)
        except (TypeError, ValueError):
            out["survivors"] = []
    out["survivors"] = _sanitize_session_reap_survivors(out.get("survivors"))
    return out


def _sanitize_session_reap_survivors(value: object) -> list[dict[str, Any]]:
    """Keep close/reconcile readback a bounded array of safe records."""
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    overflow = False
    for item in value:
        if not isinstance(item, dict):
            continue
        if item.get("pid") is None:
            continue
        try:
            pid = int(item.get("pid"))
        except (TypeError, ValueError):
            pid = -1
        if pid == 0 or pid < -1:
            continue
        proof = item.get("ownership_proof_v2")
        clean_proof: dict[str, Any] | None = None
        if isinstance(proof, dict):
            # Preserve the complete proof needed for generation-safe reaping,
            # while bounding every field that came from a process command or
            # remote inventory.
            clean_proof = {
                "version": proof.get("version"),
                "host": str(proof.get("host") or "")[:128],
                "uid": proof.get("uid"),
                "boot_id": str(proof.get("boot_id") or "")[:256],
                "pid": proof.get("pid"),
                "start_id": str(proof.get("start_id") or "")[:128],
                "ppid": proof.get("ppid"),
                "pgid": proof.get("pgid"),
                "sid": proof.get("sid"),
                "tmux_socket": str(proof.get("tmux_socket") or "")[:512],
                "tmux_session": str(proof.get("tmux_session") or "")[:256],
                "tmux_pane": str(proof.get("tmux_pane") or "")[:128],
                "tty": str(proof.get("tty") or "")[:256],
                "captured_at": str(proof.get("captured_at") or "")[:64],
                "command_fingerprint": str(proof.get("command_fingerprint") or "")[:128],
            }
        clean_item: dict[str, Any] = {
            "pid": pid,
            "command": str(item.get("command") or "")[:512],
            "first_seen": str(item.get("first_seen") or "")[:64],
        }
        if item.get("reap_reason") is not None:
            clean_item["reap_reason"] = str(item.get("reap_reason") or "signal_unconfirmed")[:64]
        if clean_proof is not None:
            clean_item["ownership_proof_v2"] = clean_proof
        if len(result) >= MAX_SESSION_REAP_SURVIVORS - 1:
            overflow = True
            continue
        result.append(clean_item)
    if overflow:
        result.append({
            "pid": -1,
            "command": "",
            "first_seen": "",
            "reap_reason": "survivor_limit_exceeded",
        })
    return result


def _set_result(fut: asyncio.Future, value: Any) -> None:
    if not fut.done():
        fut.set_result(value)


def _set_exception(fut: asyncio.Future, exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)
