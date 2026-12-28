"""ledger.py - reports, assets, ledger queries, status cards, titles.

Contract (v2_design.md module table):
  owns: reports, assets, ledger queries, status cards, titles.

Binding requirements:
  - B9: report-then-close is atomic; `await` reads from the durable ledger,
    never from transport; typed report fields are validated at ingest.
  - Asset and other CRUD-shaped verbs are served by the one dispatch table in
    `server.py`, not by bespoke per-verb code.
  - Title/status-card reminder nudges are KEPT (operator 2026-08-04) but
    bounded: cadence-limited and only to live visible sessions (the
    dead-nudge-spam class is pinned).

Awaiter-resolution loop rules: cadence configurable; per-pass cap on durable
rows resolved; backoff on failure; kill switch `--disable-awaiter-resolution`.
Nudge loop rules: cadence configurable; per-pass cap on nudges emitted;
backoff on failure; kill switch `--disable-nudges`.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import agent_stop
from commit_wake import CommitWake
from sessions import TITLE_SOURCE_PLACEHOLDER, VerbError, _finish_despite_cancel, public_report, public_usage
from store import (
    QAAttestationUnverified,
    ReportReplayConflict,
    ReportProvenanceChanged,
    ReportProvenanceUnavailable,
    normalize_spec_ids,
)
from outbound_notices import (
    NOTICE_KIND_STATUS_CARD,
    NOTICE_KIND_STATUS_CARD_COMBINED,
    THREAD_LEAD_PROMPTS,
    NoticeDecision,
    OutboundNoticeQueue,
)
from message_envelopes import build_notice_body
from submission_events import EventWatermark
from tmux_transport import sanitize_injectable

SERVICES_ROOT = str(Path(__file__).resolve().parents[1])
if SERVICES_ROOT not in sys.path:  # `_shared` is the fleet-wide schema, not a v2 copy
    sys.path.insert(0, SERVICES_ROOT)

from _shared.report_payload_v1 import (  # noqa: E402
    PLACEHOLDER_CODES,
    REPORT_PAYLOAD_FIELDS,
    SchemaError,
    is_advisor_rule_report,
    unknown_report_message_violations,
    validate_advisor_rule_envelope,
    validate as validate_report_payload,
)
from v2_runtime import env_number, iso_now
log = logging.getLogger("chat_streamd_v2.ledger")

#: v1 `chat_streamd.py:242`. A report outside this set (`progress`) is durable
#: but never settles an await and never announces `child_report_ready`.
TERMINAL_REPORT_STATUSES = frozenset({"done", "error", "aborted"})
REPORT_STATUSES = frozenset({"done", "progress", "error", "aborted"})
#: v1 `chat_streamd.py:270` — the payload fields `_shared.report_payload_v1`
#: validates, and exactly the set persisted as typed columns.
INLINE_SCHEMA_FIELDS = tuple(sorted(REPORT_PAYLOAD_FIELDS))
AWAIT_TIMEOUT_DEFAULT_S = 30.0
AWAIT_TIMEOUT_MAX_S = 900.0
TELL_SUMMARY_MAX_CHARS = 1000
RESULT_BLOB_UNSUPPORTED_HINT = (
    "Use agent-orch report --result with an inline ReportPayloadV1; for oversized "
    "evidence, commit the artifact and include its path in the inline report."
)
QA_ATTESTATION_MODE_ENV = "PENTACLE_QA_ATTESTATION_MODE"
QA_ATTESTATION_MODES = frozenset({"off", "warn", "enforce"})
AUDIT_DEFAULT_LIMIT = 50
AUDIT_MAX_LIMIT = 500
AUDIT_MUTATION_FIELDS = frozenset({"defer", "hold", "queue", "pending", "drain"})

GOAL_MAX_CHARS = 500
UPDATE_MAX_CHARS = 300
STEP_TEXT_MAX_CHARS = 200
PLAN_MAX_STEPS = 20
UPDATES_MAX = 50
STEP_PENDING, STEP_ACTIVE, STEP_DONE = "pending", "active", "done"
_CARD_FIELDS = ("goal", "plan", "step_done", "update", "handoff_planned", "eta")
_AC_CHECKBOX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[([ xX])\]")
_AC_CLAIM_TIMEOUT_S = 8.0


def _claim_wire_fields(
    claim_verified: str | None, mismatch: dict[str, Any] | None,
) -> dict[str, Any]:
    """Project claim verification onto report/close replies without inventing it."""
    if claim_verified not in {"match", "mismatch", "unverifiable"}:
        return {}
    result: dict[str, Any] = {"ac_claim_verified": claim_verified}
    if claim_verified == "mismatch" and isinstance(mismatch, dict):
        result["ac_claim_mismatch"] = mismatch
    return result


def _checkbox_state(spec_text: str) -> list[dict[str, Any]]:
    """Return the authoritative, one-based checkbox state in source order."""
    actual: list[dict[str, Any]] = []
    for line in spec_text.splitlines():
        match = _AC_CHECKBOX_RE.match(line)
        if match is not None:
            actual.append({"index": len(actual) + 1, "checked": match.group(1).lower() == "x"})
    return actual


async def verify_ac_claim(ac_claim: dict[str, Any] | None) -> tuple[str | None, dict[str, Any] | None]:
    """Re-derive a report's claimed AC state from the memory git tree.

    The claim is intentionally a report assertion. Only the path at the exact
    source SHA can produce the comparison record; absent/unreadable source is
    therefore ``unverifiable`` rather than an accidental match.
    """
    if ac_claim is None:
        return None, None
    try:
        from _shared.specs_service import _resolve_specs_memory_root
    except ImportError as exc:
        raise RuntimeError(
            "close verification requires the bundled specs dependency "
            "(_shared.specs_service)"
        ) from exc
    try:
        source = ac_claim["spec_source"]
        root, _ = _resolve_specs_memory_root()
        root = root.expanduser().resolve()
        requested = Path(str(source["path"]))
        source_path = (requested if requested.is_absolute() else root / requested).resolve()
        source_path.relative_to(root)
        relative = source_path.relative_to(root).as_posix()
        sha = str(source["sha"])
        completed = await asyncio.wait_for(
            asyncio.to_thread(
                subprocess.run,
                ["git", "show", f"{sha}:{relative}"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=_AC_CLAIM_TIMEOUT_S,
                check=False,
            ),
            timeout=_AC_CLAIM_TIMEOUT_S + 1.0,
        )
        if completed.returncode != 0 or not completed.stdout:
            return "unverifiable", None
        actual = _checkbox_state(completed.stdout)
        claimed = [dict(item) for item in ac_claim["claims"]]
        actual_by_index = {int(item["index"]): bool(item["checked"]) for item in actual}
        claimed_by_index: dict[int, bool] = {}
        duplicate_indices: set[int] = set()
        for item in claimed:
            index = int(item["index"])
            if index in claimed_by_index:
                duplicate_indices.add(index)
            claimed_by_index[index] = bool(item["checked"])
        unverified = sorted(
            index
            for index in set(actual_by_index) | set(claimed_by_index) | duplicate_indices
            if index in duplicate_indices
            or actual_by_index.get(index) != claimed_by_index.get(index)
        )
        if not unverified and len(actual_by_index) == len(claimed_by_index):
            return "match", None
        return "mismatch", {
            "spec_sha": sha,
            "unverified_indices": unverified,
            "claimed": claimed,
            "actual": actual,
        }
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError, asyncio.TimeoutError):
        return "unverifiable", None


class StatusCardError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


def _qa_attestation_mode(value: object = None) -> str:
    raw = str(
        value if value is not None else os.environ.get(QA_ATTESTATION_MODE_ENV, "warn")
    ).strip().lower()
    return raw if raw in QA_ATTESTATION_MODES else "warn"


def _clean(value: object, *, field: str, max_chars: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise StatusCardError("empty_field", f"{field} must not be empty")
    if len(text) > max_chars:
        raise StatusCardError("too_long", f"{field} must be {max_chars} characters or fewer")
    return text


def _recompute_active(plan: list[dict]) -> list[dict]:
    active_assigned = False
    result = []
    for step in plan:
        status = STEP_DONE if step["status"] == STEP_DONE else STEP_PENDING
        if status != STEP_DONE and not active_assigned:
            status, active_assigned = STEP_ACTIVE, True
        result.append({"text": step["text"], "status": status})
    return result


def apply_status_card_update(current: dict | None, fields: dict, *, now_iso: str) -> dict:
    """New card = `current` + the subset of `fields` present. v1-compatible
    shape (goal / plan[{text,status}] / update + updates[] / handoff_planned).
    On error nothing mutates and no card is returned."""
    if not any(k in fields for k in _CARD_FIELDS):
        raise StatusCardError("no_fields", "at least one card field is required")
    card: dict[str, Any] = dict(current) if isinstance(current, dict) else {}

    if "plan" in fields:  # plan before step_done, so a combined call marks the new plan
        steps = fields["plan"]
        if not isinstance(steps, list) or not steps:
            raise StatusCardError("empty_field", "plan must be a non-empty list of steps")
        if len(steps) > PLAN_MAX_STEPS:
            raise StatusCardError("too_many_steps", f"plan must have <= {PLAN_MAX_STEPS} steps")
        card["plan"] = _recompute_active(
            [{"text": _clean(s, field="plan step", max_chars=STEP_TEXT_MAX_CHARS), "status": STEP_PENDING}
             for s in steps]
        )
    if "step_done" in fields:
        plan = card.get("plan")
        if not isinstance(plan, list) or not plan:
            raise StatusCardError("no_plan", "step-done requires a plan")
        n = fields["step_done"]
        if not isinstance(n, int) or isinstance(n, bool) or not (1 <= n <= len(plan)):
            raise StatusCardError("step_out_of_range", f"step-done must be an integer in 1..{len(plan)}")
        plan = [dict(s) for s in plan]
        plan[n - 1]["status"] = STEP_DONE
        card["plan"] = _recompute_active(plan)
    if "goal" in fields:
        card["goal"] = _clean(fields["goal"], field="goal", max_chars=GOAL_MAX_CHARS)
    if "update" in fields:
        text = _clean(fields["update"], field="update", max_chars=UPDATE_MAX_CHARS)
        card["update"] = text
        history = list(card["updates"]) if isinstance(card.get("updates"), list) else []
        history.append({"ts": now_iso, "text": text})
        card["updates"] = history[-UPDATES_MAX:]
    if "handoff_planned" in fields:
        if not isinstance(fields["handoff_planned"], bool):
            raise StatusCardError("empty_field", "handoff_planned must be a boolean")
        card["handoff_planned"] = fields["handoff_planned"]
    if "eta" in fields:
        raw = fields["eta"]
        if raw == "none":
            card["eta_at"] = None
            card["eta_set_at"] = None
        else:
            if not isinstance(raw, str):
                raise StatusCardError("invalid_eta", "eta must be a timestamp, duration, or none")
            now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
            duration = re.fullmatch(r"([1-9][0-9]*)([mhd])", raw)
            try:
                if duration:
                    eta = now + timedelta(seconds=int(duration[1]) * {"m": 60, "h": 3600, "d": 86400}[duration[2]])
                elif re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", raw):
                    eta = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                else:
                    raise ValueError("invalid eta")
                if eta.tzinfo is None or eta <= now:
                    raise ValueError("eta must be future")
                card["eta_at"] = eta.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                card["eta_set_at"] = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            except (OverflowError, ValueError) as exc:
                raise StatusCardError("invalid_eta", "eta must be a future timezone-aware timestamp or positive m/h/d duration") from exc

    card["updated_at"] = now_iso
    return card


class Ledger:
    """The durable report ledger (B9).

    Three obligations, in order:

    1. **Validate then persist.** A report is typed at ingest against
       `_shared.report_payload_v1` — the same validator v1 uses — and rejected
       with v1's error vocabulary. A malformed report is never half-stored: the
       class of bug where `findings` landed NULL while `summary` survived is a
       partial write, so v2 writes every validated field as its own column or
       writes nothing at all.
    2. **Announce.** `child_report_ready` on BOTH paths (design L13): a
       top-level WS frame, and a pane tell to the parent that follows handoff
       lineage through `comms.tell` — the one injection path.
    3. **Answer from the table, never from transport.** `await_report` reads
       the row; a waiter exists only for a report that has not arrived yet. A
       report ingested with nobody listening is still returned by a later
       await — the durability contract v1 broke.
    """

    def __init__(
        self,
        store: Any,
        sessions: Any = None,
        comms: Any = None,
        broadcast: Any = None,
        routing_integrity: Any = None,
        outbound: OutboundNoticeQueue | None = None,
        alerts: Any = None,
    ) -> None:
        self.store = store
        self.sessions = sessions
        self.comms = comms
        self.routing_integrity = routing_integrity
        self.alerts = alerts
        self.qa_attestation_mode = _qa_attestation_mode()
        self.outbound = outbound or OutboundNoticeQueue(store, comms)
        #: async callable(frame) -> None, injected by `main.py` (server.broadcast).
        self._broadcast = broadcast
        #: Awaiters parked on a report that has not been ingested yet.
        self._waiters: list[tuple[str, int | None, asyncio.Future]] = []
        #: Pane tells in flight. Held so the loop cannot GC a live task, and so
        #: shutdown can see them; a tell must never block the ingest reply.
        self._tell_tasks: set[asyncio.Task] = set()
        if sessions is not None:
            set_resolver = getattr(sessions, "set_awaiter_resolver", None)
            if callable(set_resolver):
                set_resolver(self.resolve_awaiters_on_close)

    async def verify_ac_claim(
        self, ac_claim: dict[str, Any] | None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        return await verify_ac_claim(ac_claim)

    async def _alert_claim_result(
        self,
        state: str | None,
        mismatch: dict[str, Any] | None,
        *,
        report_id: str,
        from_stream_id: str,
    ) -> None:
        if state not in {"mismatch", "unverifiable"}:
            return
        alerts = self.alerts or getattr(self.sessions, "alerts", None)
        record = getattr(alerts, "record", None)
        if callable(record):
            fields: dict[str, Any] = {
                "report_id": report_id,
                "from_stream_id": from_stream_id,
                "claim_verified": state,
            }
            if isinstance(mismatch, dict):
                fields.update({
                    "spec_sha": mismatch.get("spec_sha"),
                    "unverified_indices": mismatch.get("unverified_indices", []),
                })
            await record("close_claim_mismatch", **fields)

    # -- read-only delivery audit -----------------------------------------

    async def ledger_get(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Read one completed tell record without changing delivery state.

        ``tell_id`` is the normal lookup key and ``ledger_row_id`` is accepted
        as the durable identity echoed by ``tell.ok``. Both paths use the same
        completed-delivery table that powers tell idempotency; neither can
        enqueue, retry, acknowledge, or otherwise mutate a delivery.
        """
        tell_id = msg.get("tell_id")
        row_id = msg.get("ledger_row_id")
        if tell_id is not None and (not isinstance(tell_id, str) or not tell_id.strip()):
            raise VerbError("invalid_request", "tell_id must be a non-empty string")
        if row_id is not None and (
            not isinstance(row_id, int) or isinstance(row_id, bool) or row_id < 1
        ):
            raise VerbError("invalid_request", "ledger_row_id must be a positive integer")
        if tell_id is None and row_id is None:
            raise VerbError("invalid_request", "tell_id or ledger_row_id is required")

        record = (
            await self.store.get_tell_delivery(str(tell_id))
            if tell_id is not None
            else await self.store.get_tell_delivery_by_ledger_row_id(int(row_id))
        )
        if record is None:
            raise VerbError("tell_not_found", "completed tell delivery was not found")
        tell = _tell_audit_record(record)
        return {
            "type": "ledger_get.ok",
            "tell_id": tell["tell_id"],
            "ledger_row_id": tell["ledger_row_id"],
            "tell": tell,
            "read_only": True,
            "source": "v2_tell_deliveries",
        }

    async def inbound_audit(self, msg: dict[str, Any]) -> dict[str, Any]:
        """List already-completed tells addressed to one stream.

        This is a derived view over durable delivery records, not an inbound
        store. Mutation-looking flags are rejected so callers cannot mistake
        the audit request for a defer/hold operation; the always-submit tell
        path remains the only delivery path.
        """
        if any(bool(msg.get(field)) for field in AUDIT_MUTATION_FIELDS):
            raise VerbError(
                "invalid_request",
                "inbound_audit is read-only; delivery is always-submit and cannot be deferred",
            )
        if self.sessions is None:
            raise VerbError("internal_error", "session resolver is not configured")
        host, name = await self.sessions.resolve(msg)
        stream_id = f"{host}:{name}"
        raw_limit = msg.get("limit", AUDIT_DEFAULT_LIMIT)
        if raw_limit is None:
            raw_limit = AUDIT_DEFAULT_LIMIT
        if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or raw_limit < 0:
            raise VerbError("invalid_request", "limit must be a non-negative integer")
        limit = min(int(raw_limit), AUDIT_MAX_LIMIT)
        records = await self.store.list_tell_deliveries(stream_id, limit=limit)
        frames = [_tell_audit_record(record) for record in records]
        return {
            "type": "inbound_audit.ok",
            "stream_id": stream_id,
            "frames": frames,
            "complete": len(frames) < limit if limit else True,
            "limit": limit,
            "read_only": True,
            "source": "v2_tell_deliveries",
        }

    # -- report ingest -----------------------------------------------------


    async def _report_routing_snapshot(self, stream_id: str) -> dict[str, Any] | None:
        """Obtain a write-time tuple snapshot without consulting the sweep field."""
        observer = self.routing_integrity
        if observer is None and self.sessions is not None:
            from routing_integrity import RoutingIntegrity

            observer = RoutingIntegrity(self.store, self.sessions)
            self.routing_integrity = observer
        if observer is None:
            return None
        fresh_source: bool | None = None
        refresh = getattr(observer, "refresh_for_report", None)
        if callable(refresh):
            try:
                refreshed = await refresh(stream_id)
            except Exception:  # noqa: BLE001 - the verdict gate fails closed below
                log.exception("routing-integrity report refresh failed stream=%s", stream_id)
                refreshed = False
            if refreshed is not None:
                fresh_source = bool(refreshed)
        return await observer.report_write_snapshot(stream_id, fresh_source=fresh_source)

    async def _is_qa_grade_reporter(self, stream_id: str) -> bool:
        """Classify from daemon-owned session role/phase, never report prose."""
        try:
            host, name = self.sessions.split(stream_id)
            row = self.sessions.get(stream_id) or await self.store.fetch_session(host, name)
        except Exception:  # noqa: BLE001 - unavailable provenance fails later at filing
            return False
        if not isinstance(row, dict):
            return False
        if any(str(row.get(field) or "").lower() == "qa" for field in ("role", "phase")):
            return True
        generation = row.get("session_generation")
        return bool(generation and await self.store.model_routing.has_review(stream_id, generation))

    @staticmethod
    def _routing_refusal(
        code: str,
        message: str,
        report_id: str,
        snapshot: dict[str, Any] | None,
    ) -> VerbError:
        snapshot = snapshot or {}
        return Ledger._error(
            code,
            message,
            report_id,
            requested_model=snapshot.get("requested_model"),
            requested_effort=snapshot.get("requested_effort"),
            effective_model=snapshot.get("effective_model"),
            effective_effort=snapshot.get("effective_effort"),
            routing_integrity=snapshot.get("routing_integrity"),
            routing_integrity_reason=snapshot.get("reason"),
            cycle_consuming=False,
            cycle_disposition="non_consuming",
        )

    async def report(self, msg: dict[str, Any], *,
                     before_close: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
                     advisor_binding_conn=None) -> dict[str, Any]:
        """`report`, with `--terminate` semantics.

        B9 atomicity: the row is durable BEFORE any close processing runs, so a
        `report --terminate` whose close fails (or whose daemon dies mid-close)
        still leaves the report retrievable. The close can be retried; a lost
        report cannot be reconstructed."""
        kwargs = {"advisor_binding_conn": advisor_binding_conn} if advisor_binding_conn is not None else {}
        row = await self.ingest(msg, announce=before_close is None, **kwargs)
        notice_delivery = row.pop("_notice_delivery", None)
        reply: dict[str, Any] = {
            "type": "report.ok",
            "usage_snapshot": public_usage(row.get("usage_snapshot")),
            "report_id": row["report_id"],
            "ledger_row_id": row["ledger_row_id"],
            "durability_ack": True,
            "completion_kind": row.get("completion_kind"),
            "qa_verdict": row.get("qa_verdict"),
            "target_sha": row.get("target_sha"),
            "qa_attestation": row.get("qa_attestation"),
            "agent_orch_attestation": row.get("agent_orch_attestation"),
            "effective_model": row.get("effective_model"),
            "effective_effort": row.get("effective_effort"),
            "qa_attestation_validation": row.get("qa_attestation_validation"),
            "to_stream_id": row.get("to_stream_id"),
        }
        reply.update(_claim_wire_fields(row.get("claim_verified"), row.get("ac_claim_mismatch")))
        if row.get("status_freshness"):
            reply["status_freshness"] = row["status_freshness"]
        checkpoint = (row.get("extras") or {}).get("work_checkpoint") if isinstance(row.get("extras"), dict) else None
        if checkpoint is not None:
            reply["work_checkpoint"] = checkpoint
        if notice_delivery is not None:
            reply["notice_delivery"] = notice_delivery
        validation = row.get("qa_attestation_validation")
        if isinstance(validation, dict) and validation.get("state") == "unverified":
            reply["warnings"] = [{
                "code": "qa_attestation_unverified",
                "reasons": list(validation.get("reasons") or []),
            }]
        # Composite completion owns its atomic authority notice and must commit
        # while the authenticated reporting generation is still open. Replaying
        # a durable report also replays this idempotent hook after a crash.
        if before_close is not None:
            await before_close(reply)
        auto_close = await self._self_close_on_completion(row)
        asked = bool(msg.get("terminate") or msg.get("close_on_ingest"))
        if asked or auto_close:
            close_msg = msg if not auto_close else {**msg, "close_on_ingest": True}
            refusal = await self._terminate_refusal(row, close_msg)
            if refusal is not None:
                reply.update(refusal)
            else:
                reply.update(await self._terminate_after_report(row, automatic=not asked))
        return reply

    async def _self_close_on_completion(self, row: dict[str, Any]) -> bool:
        """Honor the durable worker lifecycle bit for terminal reports."""
        if row.get("status") not in TERMINAL_REPORT_STATUSES or self.sessions is None:
            return False
        target = str(row.get("from_stream_id") or "")
        if not target:
            return False
        try:
            host, name = self.sessions.split(target)
            session = self.sessions.get(target) or await self.store.fetch_session(host, name)
        except Exception:  # noqa: BLE001 - report durability must remain primary
            return False
        return bool(isinstance(session, dict) and session.get("self_close_on_completion") is True)

    async def _self_close_generation(self, from_stream_id: str) -> str | None:
        """The current generation of a `self_close_on_completion` seat, else
        None. Reads the AUTHORITATIVE durable row (not the in-memory Sessions
        cache) and computes the reconciler's `_row_generation` formula against
        it, so a recorded rejection is keyed to the same generation the backlog
        sweep looks up (`reconciler._row_generation` reads the store row too)."""
        try:
            host, name = self.sessions.split(from_stream_id)
            session = await self.store.fetch_session(host, name)
            if session is None and self.sessions is not None:
                session = self.sessions.get(from_stream_id)
        except Exception:  # noqa: BLE001 - report durability must remain primary
            return None
        if not (isinstance(session, dict) and session.get("self_close_on_completion") is True):
            return None
        return str(session.get("session_generation") or f"created_at:{session.get('created_at') or ''}")

    async def _maybe_record_terminal_report_rejection(
        self, msg: dict[str, Any], reason: str
    ) -> None:
        """pop2: a schema-rejected TERMINAL report from a self-close seat leaves a
        durable trace so the finished seat can be reaped and the reason read.
        Safe to call at ANY pre-persist raise site (envelope or payload schema
        error): it re-derives identity and enforces the SAME attribution safety
        as the ingest gate — a caller may only attribute a rejection to itself,
        never to another seat — then records only for a terminal-status
        self-close seat. Best-effort; the raised schema rejection stays primary."""
        try:
            status = msg.get("status")
            if status not in TERMINAL_REPORT_STATUSES:
                return
            from_stream_id = str(msg.get("from_stream_id") or msg.get("stream_id") or "").strip()
            if not from_stream_id:
                return
            if self._unauthorized_reporter(msg, from_stream_id) is not None:
                return  # cross-stream claim: never file a rejection against a victim
            generation = await self._self_close_generation(from_stream_id)
            if generation is None:
                return
            await self.store.record_report_rejection(
                from_stream_id, session_generation=generation, status=str(status), reason=reason,
            )
        except Exception:  # noqa: BLE001 - the raised schema rejection stays primary
            log.exception("record report rejection failed")

    async def _owner_checkpoint(self, msg: dict[str, Any], report_id: str, from_stream_id: str,
                                status: str, *, item_claim: bool = False) -> dict[str, Any] | None:
        """Read the assigned source for an item claim or existing lead check.

        A stored replay retains its original checkpoint across later edits.
        """
        if ":" not in from_stream_id or await self.store.get_report(report_id) is not None:
            return None
        row = await self.store.fetch_session(*from_stream_id.split(":", 1))
        from store_specs import effective_assignment
        spec_id = effective_assignment(row)
        owner = row and row.get("role") == "lead" and row.get("phase") not in {"qa", "spec", "planning", "planner"}
        if not spec_id or row.get("status") != "open" or not (owner or item_claim):
            return None
        from _shared.work_checkpoint import work_checkpoint
        result = await asyncio.to_thread(work_checkpoint, spec_id, report_status=item_claim)
        result["session_generation"] = row.get("session_generation")
        result["_execution_owner"] = bool(owner)
        return result

    @staticmethod
    def _unauthorized_reporter(msg: dict[str, Any], from_stream_id: str) -> str | None:
        """None when the frame may file as `from_stream_id`, else the offending
        caller for the refusal. Identity comes only from the server-derived
        `_auth_context`: a verified seat token files only as itself; an operator
        or daemon service principal may file for a named seat; any other wire
        frame (a tokenless loopback claim included) is refused. In-process calls
        carry no context and are held only to their own caller claim."""
        # The derived reporter (`from_stream_id`, else the `stream_id` alias) is a claim too.
        claims = {str(msg.get(k) or "").strip() for k in ("caller_stream_id", "from_stream_id")} - {""}
        claims.add(from_stream_id)
        auth = msg.get("_auth_context")
        if not isinstance(auth, dict):
            claim = str(msg.get("caller_stream_id") or "").strip()
            return claim if claim and claim != from_stream_id else None
        if auth.get("token_verified"):
            caller = str(auth.get("stream_id") or "").strip()
            return None if caller and claims <= {caller} else (caller or "unverified")
        if auth.get("operator_authenticated") or auth.get("service_authenticated"):
            return None
        return str(msg.get("caller_stream_id") or "").strip() or "unverified"

    async def _terminate_refusal(self, row: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any] | None:
        """Refuse an auto-confirmed terminate of a VISIBLE TOP-LEVEL SEAT (parent
        null, visibility `default`) — the Nexus/operator-facing seats. Only an
        explicit operator confirmation on the frame may close one; the client's
        auto `close_on_ingest`/`terminate` classification must NEVER reap it
        (2026-08-05 root cause: `operator_confirm_auto=true` closed the Nexus).
        Returns a `closed: False` fragment on refusal — the report is already
        durable — or None to let the close proceed. A hidden/subagent seat or any
        seat with a parent self-terminates as before."""
        if bool(msg.get("operator_confirm")):
            return None
        target = row["from_stream_id"]
        host, name = self.sessions.split(target)
        session = self.sessions.get(target) or await self.store.fetch_session(host, name)
        if session is None:
            return None
        parent = str(session.get("parent_stream_id") or "").strip()
        visibility = str(session.get("visibility") or "default")
        if parent or visibility != "default":
            return None
        log.warning(
            "report --terminate refused: visible top-level seat %s requires operator confirm",
            target,
        )
        return {
            "closed": False,
            "close_error": "operator_confirm_required_for_top_level_seat",
        }

    async def ingest(self, msg: dict[str, Any], *, announce: bool = True,
                     advisor_binding_conn=None) -> dict[str, Any]:
        """Validate, persist, announce, settle awaiters. Returns the stored row."""
        advisor_variant = is_advisor_rule_report(msg)
        report_id = msg.get("report_id") if advisor_variant else str(msg.get("report_id") or "").strip() or uuid.uuid4().hex
        try:
            validate_advisor_rule_envelope(msg)
        except SchemaError as exc:
            raise self._error(exc.code, str(exc), report_id if isinstance(report_id, str) else "") from exc
        envelope_violations = unknown_report_message_violations(msg)
        if envelope_violations:
            # pop2: an unknown-envelope-field rejection of a TERMINAL report (the
            # observed `bounce_required` case) also vanishes today. Persist it
            # before raising; the helper re-derives identity and enforces the
            # same caller-attribution safety as the gate below.
            await self._maybe_record_terminal_report_rejection(
                msg, "; ".join(str(item["detail"]) for item in envelope_violations),
            )
            raise self._error(
                "schema_error",
                "; ".join(str(item["detail"]) for item in envelope_violations),
                report_id,
                schema_violations=envelope_violations,
            )
        from_stream_id = str(msg.get("from_stream_id") or msg.get("stream_id") or "").strip()
        if not from_stream_id:
            raise self._error("bad_request", "from_stream_id is required", report_id)

        # Attribution is bound to the AUTHENTICATED caller, never to the claimed
        # `from_stream_id` alone (2026-08-05 Nexus-seat kill: a worker passed the
        # Nexus id as `--from-stream-id` and the daemon trusted the override,
        # writing — and terminating — as the Nexus). A caller may only attribute
        # a report to itself; a cross-stream claim is rejected HERE, before any
        # ledger write, idempotency claim, broadcast, or close side effect. No
        # silent reattribution: the report is refused, not rebound.
        caller = self._unauthorized_reporter(msg, from_stream_id)
        if caller is not None:
            log.warning("report refused caller=%s claimed_from=%s", caller, from_stream_id)
            raise self._error(
                "report_unauthorized",
                "report requires a verified caller filing as itself; "
                "cross-stream attribution is not permitted",
                report_id,
                caller_stream_id=caller,
                claimed_from_stream_id=from_stream_id,
            )

        raw_msg_id = msg.get("msg_id", 0)
        if raw_msg_id is None:
            raw_msg_id = 0
        if not isinstance(raw_msg_id, int) or isinstance(raw_msg_id, bool) or raw_msg_id < 0:
            raise self._error("invalid_msg_id", "msg_id must be a non-negative integer", report_id)

        status = msg.get("status")
        if status not in REPORT_STATUSES:
            raise self._error("invalid_status", "status must be done, progress, error, or aborted", report_id)

        if msg.get("result_blob_sha"):
            # v2 has no blob store. Say so in the structured cutover vocabulary
            # rather than silently ingesting a report with no body.
            raise self._error(
                "unsupported_in_v2",
                "result_blob_sha reports are not implemented in v2",
                report_id,
                hint=RESULT_BLOB_UNSUPPORTED_HINT,
            )

        payload = {field: msg[field] for field in INLINE_SCHEMA_FIELDS if field in msg}
        qa_grade = await self._is_qa_grade_reporter(from_stream_id)
        try:
            try:
                validated = validate_report_payload(payload, str(status), qa_grade=qa_grade)
            except SchemaError as exc:
                # A report stored before the placeholder rule shipped still
                # replays (or conflicts) on its own id; new ids always get the rule.
                if not exc.violations or any(
                    v.get("code") not in PLACEHOLDER_CODES for v in exc.violations
                ) or await self.store.get_report(report_id) is None:
                    raise
                validated = validate_report_payload(
                    payload, str(status), qa_grade=qa_grade, reject_placeholders=False,
                )
        except SchemaError as exc:
            # pop2: a schema-rejected TERMINAL report from a self-close seat must
            # not vanish. Persist the rejected attempt before raising so the
            # finished seat leaves a durable completion signal the backlog sweep
            # can reap. (Attribution is already validated above; the helper
            # re-checks it, which is harmless.)
            if exc.code != "advisor_rule_invalid":
                await self._maybe_record_terminal_report_rejection(msg, str(exc))
            raise self._error(exc.code, str(exc), report_id, schema_violations=exc.violations) from exc

        claim_verified, claim_mismatch = await self.verify_ac_claim(validated.ac_claim)
        auth = msg.get("_auth_context") or {}
        generation = auth.get("session_generation") if auth.get("token_verified") and auth.get("stream_id") == from_stream_id else None
        if advisor_variant and (not generation or advisor_binding_conn is None):
            raise self._error("advisor_rule_advisor_unverified", "verified retained advisor required", report_id)
        verdict = bool(validated.qa_verdict and qa_grade and generation)
        item_claim = validated.status == "done" and not verdict and validated.completion_kind != "seat_only"
        checkpoint = None
        if validated.completion_kind != "seat_only" and not advisor_variant:
            checkpoint = await self._owner_checkpoint(msg, report_id, from_stream_id, str(validated.status), item_claim=item_claim)
        execution_owner = checkpoint.pop("_execution_owner") if checkpoint else False
        if (validated.completion_kind == "implementation_ready" and execution_owner
                and checkpoint["state"] != "valid"):
            code = "work_checkpoint_" + checkpoint["state"]
            raise self._error(code, "Repair the assigned spec checkpoint before asserting implementation readiness",
                              report_id, spec_id=checkpoint["spec_id"],
                              deficiencies=checkpoint["deficiencies"], work_checkpoint=checkpoint)

        reading = None
        if self.store.agents.guard is not None:
            try:
                reading = await self.store.agents.guard.before_report(from_stream_id, report_id, generation)
            except VerbError as exc:
                raise self._error(exc.code, str(exc), report_id, reason=exc.extra.get("reason")) from exc
        routing_snapshot = await self._report_routing_snapshot(from_stream_id)
        durable_parent = await self._parent_of(from_stream_id)
        request_identity = {
            "report_id": report_id,
            "from_stream_id": from_stream_id,
            "msg_id": raw_msg_id,
            "status": validated.status,
            "summary": validated.summary,
            "findings": validated.findings,
            "next_action": validated.next_action,
            "details": validated.details,
            "extras": validated.extras,
            "reason": validated.reason,
            "completion_kind": validated.completion_kind,
            "qa_verdict": validated.qa_verdict,
            "target_sha": validated.target_sha,
            "qa_attestation": validated.qa_attestation,
            "ac_claim": validated.ac_claim,
            "agent_orch_attestation": msg.get("agent_orch_attestation"),
            "terminate": bool(msg.get("terminate")),
            "close_on_ingest": bool(msg.get("close_on_ingest")),
            "operator_confirm": bool(msg.get("operator_confirm")),
        }

        report_fields = {
            "report_id": report_id,
            "from_stream_id": from_stream_id,
            "msg_id": raw_msg_id,
            "status": validated.status,
            "summary": validated.summary,
            "findings": validated.findings,
            "next_action": validated.next_action,
            "details": validated.details,
            # The checkpoint snapshot is stored beside the report but is not part of
            # its replay identity (request_payload_hash), so a retry still replays.
            "extras": ({**(validated.extras or {}), "work_checkpoint": checkpoint}
                       if checkpoint is not None else validated.extras),
            "reason": validated.reason,
            "completion_kind": validated.completion_kind,
            "qa_verdict": validated.qa_verdict,
            "target_sha": validated.target_sha,
            "qa_attestation": validated.qa_attestation,
            "ac_claim": validated.ac_claim,
            "claim_verified": claim_verified,
            "ac_claim_mismatch": claim_mismatch,
            "agent_orch_attestation": msg.get("agent_orch_attestation"),
            "to_stream_id": durable_parent or None,
            "request_payload_hash": hashlib.sha256(
                json.dumps(
                    request_identity, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
            "effective_model": (
                routing_snapshot.get("effective_model") if routing_snapshot is not None else None
            ),
            "effective_effort": (
                routing_snapshot.get("effective_effort") if routing_snapshot is not None else None
            ),
            "ingested_at": iso_now(),
        }
        request_owner = asyncio.current_task()

        async def persist_and_project():
            put_kwargs: dict[str, Any] = {}
            if validated.status == "done":
                put_kwargs["status_context"] = {"checkpoint": checkpoint, "authenticated_generation": generation}
            if not announce:
                put_kwargs["announce"] = False
            if reading is not None:
                put_kwargs["reading"] = reading
            if validated.completion_kind == "implementation_ready":
                put_kwargs["qa_attestation_mode"] = self.qa_attestation_mode
            if advisor_variant:
                put_kwargs.update(advisor_actor=(from_stream_id, generation), advisor_binding_conn=advisor_binding_conn)
            row = await self.store.put_report(
                report_fields,
                routing_snapshot=routing_snapshot,
                _cancel_owner=request_owner,
                **put_kwargs,
            )
            inserted = bool(row.pop("_report_inserted", True))
            latest_changed = row.pop("_latest_report_changed", False)
            if latest_changed and (refresh := getattr(self.sessions, "refresh_work_for_report", None)):
                refresh()
            if inserted:
                if apply_state := getattr(self.sessions, "apply_report_state", None):
                    try:
                        await apply_state(row)
                    except Exception:
                        log.exception("report roster projection failed after durable ingest")
            return row, inserted

        from work_report_freshness import ReportStatusRefusal
        from store_host_transfer import TransferError
        try:
            # Disconnect may cancel the report request after the Store commits.
            # Finish its roster projection before propagating cancellation;
            # notices, pane delivery and report-triggered close stay outside.
            row, inserted = await _finish_despite_cancel(persist_and_project())
        except TransferError as exc:
            if advisor_variant and exc.code in {"authority_retired", "authority_prepared"}:
                raise self._error("advisor_rule_advisor_unverified", "live retained advisor required", report_id) from exc
            raise
        except VerbError as exc:
            if exc.code not in (agent_stop.NOT_ACCEPTED, agent_stop.TRY_AGAIN):
                raise
            raise self._error(exc.code, str(exc), report_id, reason=exc.extra["reason"]) from exc
        except ReportStatusRefusal as exc:
            command = f'agent-orch report --msg-id {raw_msg_id} --status done --result "$(cat report.json)"'
            raise self._error(exc.code, f"{exc} Use {command}", report_id,
                              spec_id=exc.spec_id, reason=exc.reason, repair_command=command) from exc
        except ReportProvenanceUnavailable as exc:
            raise self._routing_refusal(
                "report_provenance_unavailable",
                "report provenance source is unavailable",
                report_id,
                exc.snapshot,
            ) from exc
        except ReportReplayConflict as exc:
            raise self._error(
                "report_id_replay_conflict",
                "report_id is already bound to different report material",
                report_id,
            ) from exc
        except ReportProvenanceChanged as exc:
            raise self._routing_refusal(
                "report_provenance_changed",
                "report provenance changed before durable write",
                report_id,
                exc.expected,
            ) from exc
        except QAAttestationUnverified as exc:
            raise self._error(
                "qa_attestation_unverified",
                "implementation_ready report does not cite a verified QA accept",
                report_id,
                schema_violations=[{"reasons": exc.validation["reasons"]}],
            ) from exc
        # Durable first, announced second: everything below is best-effort and
        # may not fail the ingest the caller was already told to trust.
        if inserted:
            if row.get("status") == "done" and row.get("qa_verdict") and not qa_grade:
                from qa_dispatch import warn_unclassified_verdict

                await warn_unclassified_verdict(self.store, row)
            await self._alert_claim_result(
                row.get("claim_verified"), row.get("ac_claim_mismatch"),
                report_id=str(row.get("report_id") or report_id),
                from_stream_id=str(row.get("from_stream_id") or from_stream_id),
            )
        if row["status"] in TERMINAL_REPORT_STATUSES:
            if inserted:
                self._settle_waiters(row)
            if announce:
                row["_notice_delivery"] = await self._announce_child_report_ready(row, inserted=inserted)
        return row

    @staticmethod
    def _error(code: str, message: str, report_id: str, **extra: Any) -> VerbError:
        # v1's report.error shape: error_code + error_message (+ schema_violations).
        return VerbError(code, message, error_message=message, report_id=report_id, **extra)

    async def _terminate_after_report(self, row: dict[str, Any], *, automatic: bool = False) -> dict[str, Any]:
        """Close the reporting stream once its report is durable. An `automatic`
        close, which the report did not ask for, spares leads and parents."""
        host, name = self.sessions.split(row["from_stream_id"])
        generation = row.get("session_generation")
        guard = functools.partial(self.sessions.guard_automatic_close, generation=generation) if automatic else None
        try:
            result = await self.sessions.close(host, name, "report_terminate",
                                               expected_generation=generation,
                                               operator_guard=True, admission_guard=guard, automatic=automatic)
        except VerbError as exc:
            if automatic:
                log.info("report-time self-close skipped stream=%s reason=%s",
                         row["from_stream_id"], exc.extra.get("cause") or exc.code)
            return {"closed": False, "close_error": str(exc), "close_error_code": exc.code, **exc.extra}
        except Exception as exc:  # noqa: BLE001 - a failed close never voids the report
            log.exception("report --terminate close failed stream=%s", row["from_stream_id"])
            return {"closed": False, "close_error": str(exc)}
        # The close ladder can honestly leave the row OPEN (`close.failed`, no
        # deliverable signal). The report is already durable either way, but the
        # terminate result must not claim a close that did not happen.
        if result.get("failed") or result.get("stale_generation"):
            return {"closed": False, "close_error": result.get("reason")}
        return {
            "closed": True,
            "already_closed": bool(result.get("already_closed")),
            "live_children": result.get("live_children", []),
            **_claim_wire_fields(row.get("claim_verified"), row.get("ac_claim_mismatch")),
        }

    # -- child_report_ready, both paths (design L13) -----------------------

    async def _announce_child_report_ready(
        self, row: dict[str, Any], *, inserted: bool = False,
    ) -> dict[str, Any] | None:
        receipt = await self._announce_ready_notice(row, inserted=inserted)
        if receipt is not None:
            # A report carries the exact durable queue admission beside its
            # receipt, so a late native proof is not reported as a loss.
            from thread_delivery_cutover import report_admission

            try:
                admission = await self.store.read_feature(lambda conn: report_admission(conn, row))
            except Exception:  # noqa: BLE001 - the report is durable; an unread admission is only absent
                log.exception("report admission read failed report_id=%s", row.get("report_id"))
                admission = None
            if admission:
                receipt["admission"] = admission
        return receipt

    async def _announce_ready_notice(
        self, row: dict[str, Any], *, inserted: bool = False,
    ) -> dict[str, Any] | None:
        """Path 1 is the top-level WS frame (v1 `:19252`); path 2 is the pane
        tell routed down handoff lineage (v1 `:19139`). Both are addressed to
        the reporting stream's PARENT, so a report from a parentless stream
        announces nothing."""
        parent = str(row.get("to_stream_id") or "")
        if not parent:
            return None
        frame = {
            "type": "child_report_ready",
            "report_id": row["report_id"],
            "ledger_row_id": row["ledger_row_id"],
            "child_stream_id": row["from_stream_id"],
            "parent_stream_id": parent,
            "msg_id": row["msg_id"],
            "qa_attestation_validation": row.get("qa_attestation_validation"),
        }
        body = child_report_ready_text(row)
        legacy_id = legacy_child_report_ready_tell_id(row["report_id"])
        legacy_record = await self.store.get_tell_delivery(legacy_id)
        if isinstance(legacy_record, dict):
            legacy_audit = _tell_audit_record(legacy_record)
            legacy_receipt = _canonical_notice_delivery(legacy_record)
            legacy_text = legacy_audit.get("text")
            matching_text = legacy_text in {
                body,
                build_notice_body(legacy_id, body),
            }
            if (
                legacy_audit.get("tell_id") == legacy_id
                and legacy_audit.get("from_stream_id") == row.get("from_stream_id")
                and matching_text
            ):
                if legacy_receipt.get("to_stream_id") != parent:
                    return _notice_delivery_failure(
                        to_stream_id=parent,
                        tell_id=legacy_id,
                        error_code="notice_receipt_target_mismatch",
                    )
                return legacy_receipt

        notice_id = child_report_ready_tell_id(row["report_id"])
        # The accepted-report hook queued the only pane notice. A report admitted
        # before retirement, or on a store without ledger tables, keeps the notice
        # its own ingest queued under the same identity; nothing new is queued here.
        from thread_delivery_cutover import report_for_announcement

        try:
            admitted = await self.store.read_feature(lambda conn: report_for_announcement(conn, row))
        except Exception:  # noqa: BLE001 - the report is durable; the queued notice is re-found below
            log.exception("report admission lookup failed report_id=%s", row.get("report_id"))
            admitted = None
        notice_row, unqueued = None, None
        if admitted is not None:
            notice_row = {"notice_id": admitted["delivery_id"], "created": inserted}
        else:
            try:
                existing = await self.store.read_feature(lambda conn: conn.execute(
                    "SELECT notice_id FROM v2_outbound_notices WHERE notice_id=?", (notice_id,)).fetchone())
            except Exception:  # noqa: BLE001 - the report is durable; announcement is best-effort
                log.exception("report notice lookup failed report_id=%s", row.get("report_id"))
                existing, unqueued = None, "report_announcement_unreadable"
            if existing is not None:
                notice_row = {"notice_id": existing[0], "created": inserted}
            else:
                unqueued = unqueued or "report_notice_not_queued"
        created = notice_row["created"] if notice_row is not None else inserted
        if self._broadcast is not None and (created is True or row.get("_watch_notice_created") is True):
            for field in ("effective_model", "effective_effort"):
                if row.get(field) is not None:
                    frame[field] = row[field]
            await self._broadcast(frame)
        if unqueued is not None:
            return _notice_delivery_failure(to_stream_id=parent, tell_id=notice_id, error_code=unqueued)
        if admitted is not None and admitted["decision"] is None:
            return _notice_delivery_failure(
                to_stream_id=parent, tell_id=notice_id, error_code="report_parent_binding_unavailable")
        if self.outbound.comms is None:
            return _notice_delivery_failure(
                to_stream_id=parent,
                tell_id=notice_id,
                error_code="outbound_transport_unavailable",
            )
        notice_id = str(notice_row["notice_id"])
        try:
            await self.outbound.deliver_now(notice_id)
        except Exception as exc:  # noqa: BLE001 - the durable row remains authoritative
            return _notice_delivery_failure(
                to_stream_id=parent,
                tell_id=notice_id,
                error_code=str(exc) or "delivery_not_submitted",
            )
        record = await self.store.get_tell_delivery(notice_id)
        if not isinstance(record, dict):
            return _notice_delivery_failure(
                to_stream_id=parent,
                tell_id=notice_id,
                error_code="notice_receipt_missing",
            )
        receipt = _canonical_notice_delivery(record)
        if receipt.get("tell_id") != notice_id:
            return _notice_delivery_failure(
                to_stream_id=parent,
                tell_id=notice_id,
                error_code="notice_receipt_identity_mismatch",
            )
        if receipt.get("to_stream_id") != parent:
            return _notice_delivery_failure(
                to_stream_id=parent,
                tell_id=notice_id,
                error_code="notice_receipt_target_mismatch",
            )
        return receipt

    async def _parent_of(self, stream_id: str) -> str:
        if self.sessions is not None:
            host, name = self.sessions.split(stream_id)
            row = self.sessions.get(stream_id) or await self.store.fetch_session(host, name)
        else:
            host, separator, name = str(stream_id or "").partition(":")
            row = await self.store.fetch_session(host, name) if separator else None
        return str((row or {}).get("parent_stream_id") or "")

    # -- await_report ------------------------------------------------------

    async def resolve_awaiters_on_close(
        self, stream_id: str, *, session_generation: str | None = None,
        reason: str = "confirmed_dead_close",
    ) -> list[dict[str, Any]]:
        outcomes = await self.store.resolve_awaiters_on_close(
            stream_id,
            session_generation=session_generation,
            reason=reason,
        )
        self._settle_awaiter_results(outcomes)
        return outcomes

    async def sweep_awaited_unreported(self, *, limit: int = 500) -> dict[str, int]:
        """Resolve rows whose child became terminal while this process was down."""
        outcomes = await self.store.resolve_closed_awaiters(limit=limit)
        self._settle_awaiter_results(outcomes)
        return {
            "checked": len(outcomes),
            "resolved": len(outcomes),
            "reports": sum(item.get("outcome") == "report" for item in outcomes),
            "closed_without_report": sum(
                item.get("outcome") == "closed_without_report" for item in outcomes
            ),
        }

    async def await_report(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Answer from the durable row if it exists; otherwise park a bounded
        waiter. The durable await row is registered before the future is
        parked, so a close or daemon restart cannot strand the result."""
        host, name = await self.sessions.resolve(msg)
        stream_id = f"{host}:{name}"
        msg_id = msg.get("msg_id")
        if msg_id is not None and (not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id < 0):
            raise VerbError("invalid_msg_id", "msg_id must be a non-negative integer")
        timeout = _await_timeout(msg.get("timeout"))

        registered = await self.store.register_awaiter(stream_id, msg_id)
        if registered.get("outcome") != "pending":
            return self._await_result_response(
                registered, stream_id, msg_id, source="ledger",
            )

        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        entry = (stream_id, msg_id, fut)
        self._waiters.append(entry)
        try:
            # A report/close can win between durable registration and adding
            # the in-memory future. Re-read the durable row to close that
            # scheduling window before waiting.
            current = await self.store.get_awaiter_result(stream_id, msg_id)
            if current is not None and current.get("outcome") != "pending":
                fut.set_result(current)
            row = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return {
                "type": "await_report.timeout", "ok": False,
                "stream_id": stream_id, "msg_id": msg_id,
                "error": "await_timeout", "reason": "await_timeout",
                "message": f"await_report timed out after {timeout:.2f}s",
                "result_kind": "timeout",
                "consumption_semantics": "idempotent_durable_row",
            }
        finally:
            if entry in self._waiters:
                self._waiters.remove(entry)
        return self._await_result_response(row, stream_id, msg_id, source="broadcast")

    def _settle_waiters(self, row: dict[str, Any]) -> None:
        for entry in list(self._waiters):
            stream_id, msg_id, fut = entry
            if stream_id != row["from_stream_id"]:
                continue
            if msg_id is not None and msg_id != row["msg_id"]:
                continue
            if not fut.done():
                fut.set_result(row)

    def _settle_awaiter_results(self, outcomes: list[dict[str, Any]]) -> None:
        for outcome in outcomes:
            if outcome.get("outcome") == "report" and outcome.get("report") is not None:
                self._settle_waiters(outcome["report"])
            else:
                self._settle_waiters_result(outcome)

    def _settle_waiters_result(self, outcome: dict[str, Any]) -> None:
        for entry in list(self._waiters):
            stream_id, msg_id, fut = entry
            if stream_id != outcome.get("stream_id") or fut.done():
                continue
            if msg_id != outcome.get("msg_id"):
                continue
            fut.set_result(outcome)

    def _await_result_response(
        self, result: dict[str, Any], stream_id: str, msg_id: int | None, *, source: str,
    ) -> dict[str, Any]:
        if result.get("outcome") == "report" and result.get("report") is not None:
            return self._await_ok(result["report"], stream_id, msg_id, source=source)
        # A report ingested while a waiter is parked is delivered through the
        # existing in-memory broadcast path as the raw report row. Treat that
        # row as the same terminal result as the durable awaiter wrapper.
        if result.get("report_id") and result.get("status") in TERMINAL_REPORT_STATUSES:
            return self._await_ok(result, stream_id, msg_id, source=source)
        return self._await_closed_without_report(result, stream_id, msg_id, source=source)

    @staticmethod
    def _await_closed_without_report(
        result: dict[str, Any], stream_id: str, msg_id: int | None, *, source: str,
    ) -> dict[str, Any]:
        return {
            "type": "await_report.closed_without_report",
            "ok": False,
            "stream_id": stream_id,
            "msg_id": msg_id,
            "source": source,
            "result_kind": "closed_without_report",
            "error": "closed_without_report",
            "reason": "closed_without_report",
            "message": "target closed before a terminal report was durably ingested",
            "consumption_semantics": "idempotent_durable_row",
            "result": {
                "awaiter_id": result.get("awaiter_id"),
                "resolved_at": result.get("resolved_at"),
                "reason": result.get("reason"),
            },
        }

    @staticmethod
    def _await_ok(row: dict[str, Any], stream_id: str, msg_id: int | None, *, source: str) -> dict[str, Any]:
        """v1's `await_report.ok` field set for the fields v2 persists. `ok` is
        status-derived: an `error`/`aborted` report is a successful await of an
        unsuccessful run, and callers distinguish them by this flag."""
        return {
            "type": "await_report.ok",
            "ok": row["status"] == "done",
            "stream_id": stream_id,
            "msg_id": msg_id,
            "source": source,
            "result_kind": "report",
            "consumption_semantics": "idempotent_durable_row",
            "report": public_report(row),
            "report_id": row["report_id"],
            "ledger_row_id": row["ledger_row_id"],
            "status": row["status"],
            "summary": row["summary"],
            "findings": row["findings"],
            "next_action": row["next_action"],
            "reason": row["reason"],
            "target_sha": row.get("target_sha"),
            "agent_orch_attestation": row.get("agent_orch_attestation"),
            "ingested_at": row["ingested_at"],
            "effective_model": row.get("effective_model"),
            "effective_effort": row.get("effective_effort"),
            "qa_attestation_validation": row.get("qa_attestation_validation"),
        }


def _tell_audit_record(record: dict[str, Any]) -> dict[str, Any]:
    """Project one stored tell envelope into the public audit shape.

    Older v2 rows may predate the ``delivery`` envelope and therefore cannot
    supply text retroactively. They remain identifiable, but new rows always
    carry the exact post-validation text written by ``Comms``.
    """
    reply = record.get("reply") if isinstance(record.get("reply"), dict) else {}
    delivery = record.get("delivery") if isinstance(record.get("delivery"), dict) else {}
    tell_id = str(delivery.get("tell_id") or reply.get("tell_id") or "")
    row_id = record.get("ledger_row_id") or reply.get("ledger_row_id")
    text = delivery.get("text")
    route_hops = delivery.get("route_hops")
    if not isinstance(route_hops, list):
        route_hops = list(reply.get("hops") or []) if isinstance(reply.get("hops"), list) else []
    delivered_at = delivery.get("delivered_at")
    submission_confirmed = delivery.get("submission_confirmed")
    if submission_confirmed is None:
        submission_confirmed = reply.get("submission_confirmed")
    # Confirmation evidence (pending, settled unproved or late proof), when recorded.
    confirmation = {
        key: reply[key] if key in reply else delivery[key]
        for key in ("confirmation_status", "confirmation_pending", "do_not_resubmit", "late_proof")
        if key in reply or key in delivery
    }
    return {
        "ledger_row_id": int(row_id) if isinstance(row_id, int) and not isinstance(row_id, bool) else row_id,
        "tell_id": tell_id,
        "from_stream_id": str(delivery.get("from_stream_id") or ""),
        "sender_verified": delivery.get("sender_verified") is True,
        "sender_generation": delivery.get("sender_generation") if delivery.get("sender_verified") is True and delivery.get("sender_kind") == "peer" else None,
        "sender_kind": delivery.get("sender_kind") if delivery.get("sender_verified") is True and delivery.get("sender_kind") in {"peer", "operator", "service"} else "unknown",
        "to_stream_id": str(delivery.get("to_stream_id") or reply.get("to_stream_id") or ""),
        "original_to_stream_id": str(
            delivery.get("original_to_stream_id")
            or reply.get("original_target")
            or reply.get("to_stream_id")
            or ""
        ),
        "route_hops": route_hops,
        "text": text if isinstance(text, str) else None,
        "text_available": isinstance(text, str),
        "delivery_status": str(delivery.get("delivery_status") or reply.get("delivery_status") or "delivered"),
        "delivery_attempts": int(delivery.get("delivery_attempts") or 1),
        # A preparation records an explicit zero: no input was made.
        "submission_attempts": int(next(
            (value for value in (delivery.get("submission_attempts"), reply.get("submission_attempts"),
                                 delivery.get("delivery_attempts"))
             if value is not None), 1)),
        "submission_confirmed": bool(submission_confirmed),
        "enqueued_at": delivery.get("enqueued_at"),
        "delivered_at": delivered_at,
        "delivery_ack_at": delivery.get("delivery_ack_at"),
        "request_payload_hash": str(
            delivery.get("request_payload_hash") or record.get("payload_digest") or ""
        ),
        "recorded_at": record.get("created_at"),
        **confirmation,
    }


def _notice_delivery_failure(
    *, to_stream_id: str, error_code: str, tell_id: str | None = None,
) -> dict[str, Any]:
    return {
        "delivery_status": "failed",
        "to_stream_id": to_stream_id,
        **({"tell_id": tell_id} if tell_id else {}),
        "error_code": error_code,
    }


def _canonical_notice_delivery(record: dict[str, Any]) -> dict[str, Any]:
    reply = record.get("reply") if isinstance(record.get("reply"), dict) else {}
    delivery = record.get("delivery") if isinstance(record.get("delivery"), dict) else {}
    values = {
        "tell_id": delivery.get("tell_id") or reply.get("tell_id"),
        "ledger_row_id": record.get("ledger_row_id") or reply.get("ledger_row_id"),
        "delivery_status": delivery.get("delivery_status") or reply.get("delivery_status"),
        "delivery_ack_at": (
            delivery.get("delivery_ack_at") or delivery.get("delivered_at")
            or reply.get("delivery_ack_at")
        ),
        "to_stream_id": delivery.get("to_stream_id") or reply.get("to_stream_id"),
        "error_code": delivery.get("error_code") or reply.get("error_code"),
        # Committed-but-late-proof authority survives projection (see the CLI's
        # _notice_delivery_is_authoritative).
        "action_committed": delivery.get("action_committed") or reply.get("action_committed"),
        "do_not_resubmit": delivery.get("do_not_resubmit") or reply.get("do_not_resubmit"),
    }
    return {field: value for field, value in values.items() if value is not None}


def child_report_ready_tell_id(report_id: object) -> str:
    """Deterministic in the report row (v1 `_child_report_ready_tell_id`): the
    tell dedupe in `comms` is what makes a retried announcement safe, and it
    keys on this id."""
    digest = hashlib.sha256(str(report_id or "").encode("utf-8")).hexdigest()
    return f"child-report-ready-v2-{digest}"


def legacy_child_report_ready_tell_id(report_id: object) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.:-]+", "-", str(report_id or "")).strip("-")
    return f"child-report-ready-{safe or uuid.uuid4().hex}"


def child_report_ready_text(row: dict[str, Any]) -> str:
    summary = str(row.get("summary") or "").strip()
    if len(summary) > TELL_SUMMARY_MAX_CHARS:
        summary = summary[: TELL_SUMMARY_MAX_CHARS - 3] + "..."
    lines = [
        "[child_report_ready]",
        f"report_id={row.get('report_id')}",
        f"ledger_row_id={row.get('ledger_row_id')}",
        f"child_stream_id={row.get('from_stream_id')}",
        f"msg_id={row.get('msg_id')}",
        f"status={row.get('status')}",
    ]
    validation = row.get("qa_attestation_validation")
    if isinstance(validation, dict) and validation.get("state") == "unverified":
        lines.extend((
            "qa_attestation_state=unverified",
            "qa_attestation_reasons=" + ",".join(
                str(reason) for reason in validation.get("reasons") or []
            ),
        ))
    lines.append(f"summary={summary}")
    if row.get("effective_model") is not None:
        lines.append(f"effective_model={row['effective_model']}")
    if row.get("effective_effort") is not None:
        lines.append(f"effective_effort={row['effective_effort']}")
    return "\n".join(lines)


def _await_timeout(raw: object) -> float:
    try:
        timeout = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return AWAIT_TIMEOUT_DEFAULT_S
    if timeout <= 0:
        return AWAIT_TIMEOUT_DEFAULT_S
    return min(timeout, AWAIT_TIMEOUT_MAX_S)


# --------------------------------------------------------------------------- #
# durable awaiter-resolution sweep (C5)
# --------------------------------------------------------------------------- #

AWAITER_RESOLUTION_DEFAULT_INTERVAL_S = 300.0
AWAITER_RESOLUTION_RECOVERY_DELAY_S = 30.0
AWAITER_RESOLUTION_DEFAULT_MAX_PER_PASS = 500
AWAITER_RESOLUTION_DEFAULT_BACKOFF_S = 5.0


@dataclass
class AwaiterResolutionConfig:
    """Loop-rule knobs for restart-safe awaited-unreported recovery."""

    interval_s: float = AWAITER_RESOLUTION_DEFAULT_INTERVAL_S
    max_per_pass: int = AWAITER_RESOLUTION_DEFAULT_MAX_PER_PASS
    error_backoff_s: float = AWAITER_RESOLUTION_DEFAULT_BACKOFF_S

    @classmethod
    def from_env(cls, env: dict | None = None) -> "AwaiterResolutionConfig":
        e = os.environ if env is None else env
        return cls(
            interval_s=env_number(
                e, "INTERVAL_S", cls.interval_s, float,
                prefix="PENTACLE_AWAITER_RESOLUTION_",
            ),
            max_per_pass=env_number(
                e, "MAX_PER_PASS", cls.max_per_pass, int,
                prefix="PENTACLE_AWAITER_RESOLUTION_",
            ),
            error_backoff_s=env_number(
                e, "ERROR_BACKOFF_S", cls.error_backoff_s, float,
                prefix="PENTACLE_AWAITER_RESOLUTION_",
            ),
        )


class AwaiterResolutionJob:
    """Re-drive pending await rows at boot, on close, and on recovery deadlines."""

    def __init__(
        self, ledger: Ledger, config: AwaiterResolutionConfig | None = None,
    ) -> None:
        self.ledger = ledger
        self.config = config or AwaiterResolutionConfig.from_env()
        self._wake = CommitWake()
        bind_wake = getattr(ledger.sessions, "set_awaiter_wake", None)
        if callable(bind_wake):
            bind_wake(self._wake.wake, self._schedule_recovery)

    def _schedule_recovery(self) -> None:
        self._wake.schedule_at(asyncio.get_running_loop().time() + AWAITER_RESOLUTION_RECOVERY_DELAY_S)

    async def sweep_once(self) -> dict[str, int]:
        return await self.ledger.sweep_awaited_unreported(
            limit=self.config.max_per_pass,
        )

    async def run_forever(self) -> None:
        while True:
            await self._wake.wait(self.config.interval_s)
            try:
                result = await self.sweep_once()
                if result["checked"] >= max(1, self.config.max_per_pass):
                    self._schedule_recovery()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - recovery stays supervised
                log.exception("awaiter resolution pass failed")
                await asyncio.sleep(self.config.error_backoff_s)
                self._wake.wake()


# --------------------------------------------------------------------------- #
# Context crossings and title/status-card reminders
# --------------------------------------------------------------------------- #
#
# Lifted from v1's `_nudge_unnamed_top_level_sessions` +
# `_nudge_stale_status_cards` (`daemon_lifecycle.py`). v1's LOGIC — ping a
# top-level operator-facing session that never titled itself or whose status
# card is missing/stale — ports as-is; v1's I/O placement does not: every
# SQLite touch here goes through `store.py`'s worker thread, and the pane
# injection reuses `comms.tell` (the one receipt-backed injection path) rather
# than v1's queue.
#
# The pinned dead-nudge-spam class (D2) drove the adaptations, all here:
#   * title/card candidates are live AND visible (visibility != hidden)
#     top-level sessions; context notifications independently include hidden children;
#   * a bounded cadence with a per-pass cap and exponential backoff;
#   * a durable per-(stream, kind) cooldown (`v2_nudge_state`) so a restart or a
#     sleep/wake flap cannot re-fire — the exact v1 failure (in-memory episode
#     timestamp re-minted on restart);
#   * the `--disable-nudges` kill switch (main.py never constructs the job).
#
# Context nudges have independent eligibility and durable ingestion epochs.
# For title/card reminders, both providers require
# two admitted current-generation operator USER turns. Trusted local mirror or
# remote capture must prove an idle, visible, live top-level session. Only USER
# engagement rearms reminders; tool/assistant/reminder feedback cannot do so.
# Status reminders count those turns after the most recent card write or
# reminder, while title reminders keep the session-lifetime grace.

NUDGE_KIND_TITLE = "title"
NUDGE_KIND_CARD = "status_card"
NUDGE_KIND_CONTEXT_ADVISORY = "context_advisory"
NUDGE_KIND_CONTEXT_COMPACT = "context_compact"
CONTEXT_COMPACT_COMMAND = (
    "/compact Preserve verbatim: spec id and path; open children with stream ids and roles; "
    "active grants, windows and holds; pending operator prompts; the last three decisions "
    "with evidence pointers; current next action. Drop tool output and resolved threads."
)

NUDGE_TITLE_TEXT = 'Please run: agent-orch title "<succinct durable goal>" (two or three words, five at most).'
NUDGE_CARD_TEXT = (
    'Please update your status card: agent-orch status --update "<one-line progress note>"'
    " [--step-done <N>]. Set --goal/--plan if unset; revise them if they have changed."
)

_NUDGE_ENV_PREFIX = "PENTACLE_NUDGE_"
NUDGE_DEFAULT_INTERVAL_S = 300.0
NUDGE_DEFAULT_MAX_PER_PASS = 10
NUDGE_DEFAULT_COOLDOWN_S = 3600.0
NUDGE_DEFAULT_STATUS_STALE_S = 1800.0
NUDGE_DEFAULT_ENGAGED_WINDOW_S = 1800.0
NUDGE_DEFAULT_BACKOFF_BASE_S = 30.0
NUDGE_DEFAULT_BACKOFF_MAX_S = 300.0
NUDGE_MIN_USER_EVENTS = 2

_NUDGE_VISIBLE = frozenset({"default", "visible"})
_NUDGE_PROVIDERS = frozenset({"claude", "codex"})


def _nudge_epoch(raw: object) -> float | None:
    """Parse an offset-bearing ISO stamp into a finite epoch.

    A naive ISO value is deliberately rejected.  The daemon must not interpret
    a card/activity stamp in its process-local timezone because that makes the
    nudge decision depend on where the daemon happens to be running.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        )
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        epoch = value.timestamp()
        return epoch if math.isfinite(epoch) else None
    except (ValueError, TypeError):
        return None


def _finite_epoch(raw: object) -> float | None:
    """Accept an already-materialized finite epoch or an offset ISO stamp."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if math.isfinite(value) else None
    return _nudge_epoch(raw)


@dataclass
class NudgeConfig:
    """Loop-rule knobs (v2_design.md § Event loop rules, rule 2).

    cadence      `interval_s`, default 5m, env `PENTACLE_NUDGE_INTERVAL_S`
    per-pass cap `max_per_pass` delivery attempts across context and title/card
    cooldown     `cooldown_s` per (stream, kind); restart-safe via `v2_nudge_state`
    staleness    `status_stale_s` — a card older than this is worth a nudge
    backoff      exponential from `backoff_base_s`, capped at `backoff_max_s`
    kill switch  `--disable-nudges` (main.py never constructs the job)
    """

    interval_s: float = NUDGE_DEFAULT_INTERVAL_S
    # None => wait a full interval before the first pass. Tests set a fraction of
    # a second; it is the "forced pass" trigger for a real daemon process, so no
    # test-only RPC verb has to exist on the wire (retention.py parity).
    first_delay_s: float | None = None
    max_per_pass: int = NUDGE_DEFAULT_MAX_PER_PASS
    cooldown_s: float = NUDGE_DEFAULT_COOLDOWN_S
    status_stale_s: float = NUDGE_DEFAULT_STATUS_STALE_S
    engaged_window_s: float = NUDGE_DEFAULT_ENGAGED_WINDOW_S
    backoff_base_s: float = NUDGE_DEFAULT_BACKOFF_BASE_S
    backoff_max_s: float = NUDGE_DEFAULT_BACKOFF_MAX_S
    compact_enabled: bool = True
    compact_cooldown_s: float = 600.0

    @classmethod
    def from_env(cls, env: dict | None = None) -> "NudgeConfig":
        e = os.environ if env is None else env
        return cls(
            interval_s=env_number(
                e, "INTERVAL_S", NUDGE_DEFAULT_INTERVAL_S, float,
                prefix=_NUDGE_ENV_PREFIX,
            ),
            first_delay_s=env_number(
                e, "FIRST_DELAY_S", None, float,
                prefix=_NUDGE_ENV_PREFIX,
            ),
            max_per_pass=env_number(
                e, "MAX_PER_PASS", NUDGE_DEFAULT_MAX_PER_PASS, int,
                prefix=_NUDGE_ENV_PREFIX,
            ),
            cooldown_s=env_number(
                e, "COOLDOWN_S", NUDGE_DEFAULT_COOLDOWN_S, float,
                prefix=_NUDGE_ENV_PREFIX,
            ),
            status_stale_s=env_number(
                e, "STATUS_STALE_S", NUDGE_DEFAULT_STATUS_STALE_S, float,
                prefix=_NUDGE_ENV_PREFIX,
            ),
            engaged_window_s=env_number(
                e, "ENGAGED_WINDOW_S", NUDGE_DEFAULT_ENGAGED_WINDOW_S, float,
                prefix=_NUDGE_ENV_PREFIX,
            ),
            compact_enabled=env_number(
                e, "COMPACT_ENABLED", 1, int, prefix="PENTACLE_CONTEXT_",
            ) != 0,
            compact_cooldown_s=env_number(
                e, "COMPACT_COOLDOWN_S", 600.0, float, prefix="PENTACLE_CONTEXT_",
            ),
        )


@dataclass
class NudgePassResult:
    attempted: int = 0
    pending: int = 0
    candidates: int = 0  # tell candidates eligible after the cooldown gate
    sent: int = 0
    errors: int = 0
    _capped: bool = field(default=False, repr=False)

    @property
    def capped(self) -> bool:
        """True when the per-pass cap was spent and candidates remained."""
        return self._capped


class NudgeJob:
    """One capped cadence for context crossings and title/card reminders.

    Context eligibility includes hidden/nested/working seats and uses durable
    ingestion episodes. Title/card reminders retain their existing visible,
    idle, operator-engaged eligibility. SQLite stays on the store worker and
    pane input stays on Comms; parentless context notices use Notify.
    """

    def __init__(
        self,
        sessions: Any,
        comms: Any,
        store: Any,
        config: NudgeConfig | None = None,
        *,
        notify: Any = None,
        outbound: OutboundNoticeQueue | None = None,
        broadcast: Any = None,
    ) -> None:
        self.sessions = sessions
        self.comms = comms
        self.store = store
        self.config = config or NudgeConfig()
        self.notify = notify
        self.outbound = outbound
        self.broadcast = broadcast
        self._last_tell_epoch_token: dict[str, int] = {}
        # Bounded "why was this seat skipped" diagnostics for the compact pass:
        # one INFO per (seat, generation, reason) transition, never per sweep,
        # and never the composer text itself.
        self._compact_skip_logged: dict[str, tuple[str, str]] = {}
        if self.outbound is not None:
            self.outbound.register_kind(
                NOTICE_KIND_STATUS_CARD,
                guard=self._status_notice_guard,
                on_delivered=self._status_notice_delivered,
            )
            self.outbound.register_kind(
                NOTICE_KIND_STATUS_CARD_COMBINED,
                guard=self._status_notice_guard,
                on_delivered=self._status_notice_delivered,
            )
            self.outbound.register_kind("title_nudge", guard=self._title_notice_guard)
            for kind in THREAD_LEAD_PROMPTS:
                self.outbound.register_kind(kind, guard=self._thread_prompt_guard)

    async def _card_exempt(self, row: dict[str, Any]) -> bool:
        ledger = getattr(self.outbound, "thread_ledger", None)
        if ledger is None or not ledger.available:
            return False
        from thread_status_enforcement import card_exempt

        return await self.store.read_feature(lambda conn: card_exempt(
            conn, ledger, row["stream_id"], row.get("session_generation")))

    async def _status_notice_guard(self, notice: dict[str, Any]) -> NoticeDecision | None:
        # Only a possibly pasted legacy card, one with a reservation receipt, keeps its original receipt path.
        if await self.store.get_tell_delivery(notice["tell_id"]):
            return None
        row = self.sessions.get(notice["recipient_stream_id"])
        if row is None:
            return None
        if not await self._card_exempt(row):
            from thread_chat import PLUS_TITLE
            if notice["kind"] == NOTICE_KIND_STATUS_CARD_COMBINED and await self._title_reminded(row, {PLUS_TITLE}):
                # The Plus title reminder already covers the title. Keep only the card.
                card_id = notice["notice_id"] + ":card"
                await self.outbound.enqueue(kind=NOTICE_KIND_STATUS_CARD, dedupe_key=card_id, tell_id=card_id,
                                            recipient_stream_id=row["stream_id"], body=NUDGE_CARD_TEXT,
                                            metadata={"producer": "nudge_job"})
                return NoticeDecision.terminal("title_nudge_stale", "the Plus title reminder covers this title")
            return None
        if (notice["kind"] == NOTICE_KIND_STATUS_CARD_COMBINED and self._eligible(row)
                and self._known_capture(row) and row.get("working") is False
                and self._needs_title(row) and self._has_activity_floor(row, now=time.time())
                and await self._passes_user_turn_grace(row)):
            # A stable child notice preserves the title that had already passed
            # the ordinary cooldown. It cannot be interpreted as a status card.
            title_id = notice["notice_id"] + ":title"
            await self.outbound.enqueue(kind="title_nudge", dedupe_key=title_id,
                tell_id=title_id, recipient_stream_id=row["stream_id"], body=NUDGE_TITLE_TEXT,
                metadata={"recipient_generation": row["session_generation"]})
        return NoticeDecision.terminal("thread_status_card_exempt", "use thread status coverage")

    async def _title_notice_guard(self, notice: dict[str, Any]) -> NoticeDecision | None:
        # An attempt that failed before input left no receipt and is rechecked like a first one.
        if await self.store.get_tell_delivery(notice["tell_id"]):
            return None
        row = self.sessions.get(notice["recipient_stream_id"])
        metadata = json.loads(notice["metadata"]) if isinstance(notice["metadata"], str) else notice["metadata"]
        if (not row or row.get("session_generation") != metadata["recipient_generation"]
                or not self._eligible(row) or not self._needs_title(row)):
            return NoticeDecision.terminal("title_nudge_stale", "title is no longer due")
        if not self._known_capture(row) or row.get("working") is not False:
            return NoticeDecision.defer("title_nudge_waiting", "wait for the ordinary title reminder conditions")
        if not self._has_activity_floor(row, now=time.time()) or not await self._passes_user_turn_grace(row):
            return NoticeDecision.terminal("title_nudge_stale", "title is no longer due")
        from thread_chat import PLUS_TITLE
        if await self._title_reminded(row, {PLUS_TITLE}):
            return NoticeDecision.terminal("title_nudge_stale", "the Plus title reminder covers this generation")
        return None

    async def _title_reminded(self, row: dict[str, Any], kinds: set[str], *, direct: bool = False) -> bool:
        """A title reminder of these kinds may have reached the pane in this generation."""
        sid, generation = row["stream_id"], row.get("session_generation")
        floor = _nudge_epoch(row.get("created_at"))
        prefix = f"nudge:{NUDGE_KIND_TITLE}:{sid}:"

        from thread_chat import REMINDED

        def read(conn):
            notices = [tuple(r) for r in conn.execute(f"""SELECT n.metadata,n.created_at FROM v2_outbound_notices n
                WHERE n.recipient_stream_id=? AND n.kind IN ({",".join("?" * len(kinds))})
                  AND {REMINDED}""", (sid, *sorted(kinds)))]
            # The exact prefix as a primary-key range: ';' is the character after the closing ':'.
            tells = [r[0] for r in conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id>=? AND tell_id<?",
                                                (prefix, prefix[:-1] + ";"))] if direct else []
            return notices, tells

        notices, tells = await self.store.read_feature(read)
        for envelope in tells:
            # A direct ordinary title tell counts only with its retained delivery proof for this generation.
            delivery = (json.loads(envelope) or {}).get("delivery") or {}
            if (delivery.get("delivery_status") == "delivered" and delivery.get("submission_confirmed") is True
                    and delivery.get("proof_generation") == generation):
                return True
        for metadata, created_at in notices:
            metadata = json.loads(metadata or "{}")
            if "recipient_generation" in metadata:
                if metadata["recipient_generation"] == generation:
                    return True
            elif floor is None or (_nudge_epoch(created_at) or 0.0) >= floor:
                # Legacy combined cards carry no generation: date them by the session's start.
                return True
        return False

    async def _thread_prompt_guard(self, notice: dict[str, Any]) -> NoticeDecision | None:
        """Timing only: an idle current lead. The pre-input fence rechecks the prompt itself."""
        if await self.store.get_tell_delivery(notice["tell_id"]):
            return None  # A possibly pasted prompt is reconciled from its own receipt.
        ledger = getattr(self.outbound, "thread_ledger", None)
        if ledger is None or not ledger.available:
            return NoticeDecision.defer("thread_prompt_waiting", "wait for the thread ledger")
        metadata = json.loads(notice["metadata"]) if isinstance(notice["metadata"], str) else notice["metadata"]
        row = self.sessions.get(notice["recipient_stream_id"])
        if not row or row.get("session_generation") != metadata["recipient_generation"]:
            return NoticeDecision.terminal("thread_prompt_stale", "the addressed lead generation changed")
        if not self._known_capture(row) or row.get("working") is not False:
            return NoticeDecision.defer("thread_prompt_waiting", "wait for an idle lead")
        return None

    async def _plus_state(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """What a current Plus lead still lacks, or None when the row leads no Plus thread."""
        ledger = getattr(self.outbound, "thread_ledger", None)
        if self.outbound is None or ledger is None or not ledger.available:
            return None
        from thread_chat import plus_thread, thread_title, title_missing
        import thread_organization as organization

        lead = dict(stream_id=row["stream_id"], generation=row.get("session_generation"))

        def read(conn):
            identity = plus_thread(conn, ledger, lead["stream_id"], lead["generation"])
            if not identity:
                return None
            return dict(thread_id=identity, title=title_missing(conn, identity), name=thread_title(conn, identity),
                        lane=organization._lane_lead(conn, ledger, identity, "plus") == lead)

        return await self.store.read_feature(read)

    async def _plus_prompt(self, row: dict[str, Any], plus: dict[str, Any], title_state: dict[str, Any] | None,
                           now: float) -> str | None:
        """Queue at most one once-only follow-up. The caller already applied the usual grace."""
        from thread_chat import PLUS_TITLE, follow, lane_text, title_text
        import thread_organization as organization

        ledger = self.outbound.thread_ledger
        sid, generation, identity = row["stream_id"], row["session_generation"], plus["thread_id"]
        if plus["title"] and not self._needs_title(row) and str(row.get("title") or "").strip() != plus["name"]:
            # A different session title missed its copy: repair instead of reminding. The follow
            # keeps the recorded first-message origin provisional, so this never promotes it.
            await follow(ledger, sid)
            return None
        if plus["title"]:
            notice = f"plus-title-{identity}:{generation}"
            # One title reminder per generation across the ordinary, combined and Plus kinds.
            if (await self.store.outbound_notice_for_dedupe(notice) is None
                    and not self._within_cooldown(row, NUDGE_KIND_TITLE, title_state, now=now)
                    and not await self._title_reminded(row, {"title_nudge", NOTICE_KIND_STATUS_CARD_COMBINED},
                                                       direct=True)):
                await self.outbound.enqueue(kind=PLUS_TITLE, dedupe_key=notice, tell_id=notice,
                                            recipient_stream_id=sid, body=title_text(identity),
                                            metadata={"recipient_generation": generation, "thread_id": identity})
                await self.store.record_nudge(sid, NUDGE_KIND_TITLE, now, "")
                return notice
        if plus["lane"]:
            notice = f"plus-lane-{identity}:{generation}"

            def queue(conn):
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    lead = organization.queue_lane_notice(conn, ledger, identity, notice, lane_text(identity),
                                                          source="plus")
                    return lead == dict(stream_id=sid, generation=generation)

            if await ledger.write(queue):
                return notice
        return None

    async def _status_notice_delivered(self, row: dict[str, Any]) -> None:
        if self.broadcast is None:
            return
        try:
            binding = json.loads(row.get("proof_binding") or "")
        except (TypeError, ValueError):
            return
        if not isinstance(binding, dict):
            return
        event = await self.store.fetch_projected_session_event(
            str(binding.get("recipient_stream_id") or ""),
            int(binding.get("proof_event_id") or 0),
        )
        if event is not None:
            await self.broadcast({"type": "chat.event", "event": event})

    @staticmethod
    def _status_notice_dedupe_key(
        sid: str,
        kinds: tuple[str, ...],
        row: dict[str, Any],
        states: dict[tuple[str, str], dict[str, Any]],
    ) -> str:
        identity = [
            sid,
            str(row.get("session_generation") or ""),
            list(kinds),
            NudgeJob._card_basis(row),
            [
                [
                    kind,
                    (states.get((sid, kind)) or {}).get("last_nudged_at"),
                    (states.get((sid, kind)) or {}).get("basis"),
                ]
                for kind in kinds
            ],
        ]
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return f"nudge-status:{digest}"

    # -- eligibility (v1 candidate predicate, minus v1-only I/O machinery) --

    @staticmethod
    def _is_live(row: dict[str, Any]) -> bool:
        """Pane affirmatively alive. `pane_status` is the durable mirror column,
        `online` its live overlay; the mirror writes them together. An unknown
        pane (never observed) is NOT live — the safe default. A persisted
        `pane_alive` that is actually dead is not caught here but downstream: the
        tell's echo receipt fails (`delivery_failed`) and the cooldown paces the
        retry, so at worst one harmless nudge is attempted."""
        if row.get("pane_status") == "pane_dead":
            return False
        return bool(row.get("online")) or row.get("pane_status") == "pane_alive"

    @classmethod
    def _eligible(cls, row: dict[str, Any]) -> bool:
        if str(row.get("status") or "open") != "open":
            return False
        if not cls._is_live(row):
            return False
        if str(row.get("visibility") or "default") not in _NUDGE_VISIBLE:
            return False
        if str(row.get("parent_stream_id") or "").strip():
            return False  # top-level only (a child is its lead's concern)
        return str(row.get("provider") or "").lower() in _NUDGE_PROVIDERS

    @staticmethod
    def _known_local_mirror(row: dict[str, Any]) -> bool:
        """Require a current-generation local mirror snapshot.

        `online`/`pane_status` alone are not sufficient: remote presence rows
        and persisted rows can carry those values without a local capture that
        established the working state and activity baseline.
        """
        generation = str(row.get("session_generation") or "").strip()
        mirror_generation = str(
            row.get("mirror_generation") or row.get("local_mirror_generation") or ""
        ).strip()
        marker = row.get("local_mirror") is True or row.get("mirror_local") is True
        return bool(
            generation
            and marker
            and mirror_generation == generation
            and isinstance(row.get("working"), bool)
        )

    @classmethod
    def _known_capture(cls, row: dict[str, Any]) -> bool:
        if cls._known_local_mirror(row):
            return row.get("capture_liveness", "idle") == "idle"
        generation = str(row.get("session_generation") or "")
        return bool(generation and row.get("capture_generation") == generation
                    and row.get("capture_liveness") == "idle"
                    and isinstance(row.get("working"), bool))

    @staticmethod
    def _needs_title(row: dict[str, Any]) -> bool:
        # `list_open` overlays a "New Chat - <Host>" placeholder onto untitled
        # rows for display; the nudge must still see those as untitled or a
        # titleless session would never be nudged. The placeholder marks itself
        # with `title_source == "placeholder"`, so key off that rather than the
        # (now non-empty) title string.
        if str(row.get("title_source") or "") == TITLE_SOURCE_PLACEHOLDER:
            return True
        return not str(row.get("title") or "").strip()

    def _needs_card(self, row: dict[str, Any], *, now: float) -> bool:
        card = row.get("status_card")
        if not isinstance(card, dict):
            return True  # never carded
        updated = _nudge_epoch(card.get("updated_at"))
        if updated is None:
            return True
        return (now - updated) >= self.config.status_stale_s

    @classmethod
    def _activity_epoch(cls, row: dict[str, Any]) -> float | None:
        if not cls._known_capture(row):
            return None
        generation = str(row.get("session_generation") or "").strip()
        activity_generation = str(row.get("operator_activity_generation") or "").strip()
        if activity_generation != generation:
            return None
        return _finite_epoch(row.get("operator_activity_at"))

    def _has_activity_floor(self, row: dict[str, Any], *, now: float) -> bool:
        activity = self._activity_epoch(row)
        return activity is not None and now - activity >= 0

    def _status_engaged(
        self,
        row: dict[str, Any],
        state: dict[str, Any] | None,
        *,
        now: float,
    ) -> bool:
        """Require durable turn activity after the card and nudge grace."""
        activity = self._activity_epoch(row)
        if activity is None:
            return False
        age = now - activity
        if age < 0 or age > self.config.engaged_window_s:
            return False
        card = row.get("status_card")
        if isinstance(card, dict):
            card_updated = _nudge_epoch(card.get("updated_at"))
            if card_updated is None or activity <= card_updated:
                return False
        if state is not None:
            last_nudge = _finite_epoch(state.get("last_nudged_at"))
            if last_nudge is None or activity < last_nudge + self.config.cooldown_s:
                return False
        return True

    async def _passes_user_turn_grace(self, row: dict[str, Any], *, after: float | None = None) -> bool:
        """Both providers get two admitted operator turns before a reminder."""
        stream_id = str(row.get("stream_id") or "")
        session_created_at = str(row.get("created_at") or "").strip()
        if not session_created_at:
            # Pre-cutover tail rows have no lifecycle boundary and cannot prove
            # that a USER event belongs to this live session generation.
            return False
        count = await self.store.count_session_events(
            stream_id,
            kind="USER",
            minimum=NUDGE_MIN_USER_EVENTS,
            session_created_at=session_created_at,
            provider=str(row.get("provider") or ""),
            exclude_sidechain=True,
            operator_only=True,
            operator_after=after,
        )
        return count >= NUDGE_MIN_USER_EVENTS

    def _within_cooldown(
        self, row: dict[str, Any], kind: str, state: dict[str, Any] | None, *, now: float
    ) -> bool:
        """A nudge sent < cooldown ago suppresses a resend — EXCEPT, for the card
        nudge, when the card was (re)written since (compliance): that write moves
        past the recorded `basis`, opening a fresh episode so a later staleness
        is nudged again. v1 `_status_nudge_within_cooldown`, restart-safe here
        because the last-nudge time is durable, not in-memory."""
        if state is None:
            return False
        if (now - float(state.get("last_nudged_at") or 0.0)) >= self.config.cooldown_s:
            return False
        if kind == NUDGE_KIND_CARD:
            card = row.get("status_card")
            card_ep = _nudge_epoch(card.get("updated_at")) if isinstance(card, dict) else None
            basis_ep = _nudge_epoch(state.get("basis"))
            if card_ep is not None and (basis_ep is None or card_ep > basis_ep):
                return False  # card advanced past the nudged-at basis: new episode
        return True

    @staticmethod
    def _card_basis(row: dict[str, Any]) -> str:
        card = row.get("status_card")
        return str(card.get("updated_at") or "") if isinstance(card, dict) else ""

    def _tell_epoch(self, stream_id: str, now: float) -> int:
        # Comms deduplicates tell ids durably. Millisecond precision keeps a
        # close/reopen/new-generation combined nudge distinct when both passes
        # happen inside one wall-clock second, while remaining an epoch token.
        token = int(now * 1000)
        previous = self._last_tell_epoch_token.get(stream_id)
        if previous is not None and token <= previous:
            token = previous + 1
        self._last_tell_epoch_token[stream_id] = token
        return token

    @classmethod
    def _context_recipient_live(cls, row: dict[str, Any]) -> bool:
        return (row.get("status") == "open" and cls._is_live(row)
                and row.get("host_status") != "offline"
                and row.get("routing_integrity") != "mismatch")

    def _context_fresh(self, row: dict[str, Any], now: float) -> bool:
        stamp = _nudge_epoch(row.get("context_updated_at"))
        created = _nudge_epoch(row.get("created_at"))
        tokens, window = row.get("context_tokens"), row.get("model_context_window")
        return bool(
            self._context_recipient_live(row)
            and row.get("provider") in _NUDGE_PROVIDERS
            and row.get("context_level") in {"advisory", "compact"}
            and isinstance(tokens, (int, float)) and not isinstance(tokens, bool)
            and math.isfinite(tokens) and tokens >= 0
            and isinstance(window, (int, float)) and not isinstance(window, bool)
            and math.isfinite(window) and window > 0
            and stamp is not None and created is not None
            and created <= stamp <= now and now - stamp <= 1800
        )

    @staticmethod
    def _context_delivery_outcome(reply: dict[str, Any]) -> str:
        status = str(reply.get("delivery_status") or "indeterminate")
        # Legacy Claude tells may label an unconfirmed paste "delivered".
        # A context advisory must not turn that into a receipt-backed success.
        if status == "delivered" and reply.get("submission_confirmed") is not True:
            return "committed_pending_proof"
        return status

    async def _context_pass(self, rows: list[dict[str, Any]], now: float) -> NudgePassResult:
        result = NudgePassResult()
        for initial in sorted(rows, key=lambda r: str(r.get("stream_id") or "")):
            sid = str(initial.get("stream_id") or "")
            if not sid:
                continue
            async with self.store.routing_integrity_lifecycle_lock(sid):
                row = self.sessions.get(sid) or {}
                if not self._context_fresh(row, now):
                    log.debug("subsystem=context_nudge bug_ref=context_notifications_handoff_proof "
                              "suppressed source=%s reason=ineligible_or_stale", sid)
                    continue
                kind = NUDGE_KIND_CONTEXT_ADVISORY
                state = await self.store.nudge_state(sid, kind)
                basis = json.loads(state["basis"]) if state else {}
                if (not basis.get("active") or basis.get("superseded")
                        or basis.get("generation") != row.get("created_at")):
                    continue
                recipients = [(sid, str(row["created_at"]))]
                parent = str(row.get("parent_stream_id") or "")
                if parent:
                    route = await self.comms.resolve_route_target(parent)
                    target = str(route.get("final_target") or "")
                    parent_row = self.sessions.get(target) or {}
                    if (route.get("ok") and target != sid
                            and self._context_recipient_live(parent_row)
                            and parent_row.get("provider") != "codex"):
                        recipients.append((target, str(parent_row["created_at"])))
                    else:
                        log.debug("subsystem=context_nudge bug_ref=context_notifications_handoff_proof "
                                  "suppressed source=%s parent=%s reason=parent_unavailable", sid, parent)
                else:
                    recipients.append(("operator", "operator"))
                deliveries = basis["deliveries"]
                for target, generation in recipients:
                    key = json.dumps([target, generation], separators=(",", ":"))
                    delivery = deliveries.get(key)
                    if delivery is not None:
                        if target != "operator":
                            prior = await self.store.get_tell_delivery(delivery["tell_id"])
                            if prior is not None:
                                # A committed receipt owns recovery. Never re-paste
                                # pending/unsubmitted messages to manufacture green.
                                delivery["outcome"] = self._context_delivery_outcome(prior["reply"])
                                await self.store.record_nudge(sid, kind, now, json.dumps(basis, sort_keys=True))
                                continue
                        if delivery["outcome"] == "attempting":
                            delivery["outcome"] = "indeterminate"
                            await self.store.record_nudge(sid, kind, now, json.dumps(basis, sort_keys=True))
                            log.warning("subsystem=context_nudge bug_ref=context_notifications_handoff_proof "
                                        "receipt_missing source=%s target=%s tell_id=%s action=owner_reconcile",
                                        sid, target, delivery["tell_id"])
                        if delivery["outcome"] not in {"retryable", "notify_retryable"}:
                            continue
                        if now - delivery["last_attempt"] < self.config.cooldown_s:
                            continue
                    result.candidates += 1
                    if result.attempted >= self.config.max_per_pass:
                        result._capped = True
                        continue
                    if target == "operator" and self.notify is None:
                        result.errors += 1
                        log.warning("subsystem=context_nudge bug_ref=context_notifications_handoff_proof "
                                    "operator_route_unavailable source=%s", sid)
                        continue
                    if delivery is None:
                        identity = [sid, row["created_at"], kind, basis["epoch"], target, generation]
                        tell_id = "context-nudge:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                        crossing = basis["crossing"]
                        action = (
                            "Compact at your next safe point: finish the current step, "
                            "write your checkpoint, carry the Operator directives register verbatim, then run agent-orch compact. "
                            "The daemon will submit /compact at the compact threshold if needed."
                        )
                        # Only the exact bound front-desk generation resumes from
                        # daemon state. Other seats retain their checkpoint contract.
                        guidelines = getattr(self.comms, "guidelines", None)
                        composite = getattr(guidelines, "composite", None)
                        if target == sid and composite is not None:
                            binding = await composite.binding()
                            if (binding.get("stream_id"), binding.get("generation")) == (sid, row.get("session_generation")):
                                action = (
                                    "Compact at your next safe point: finish the current step, "
                                    "then run agent-orch compact; a fresh daemon brief follows. "
                                    "The daemon will submit /compact at the compact threshold if needed."
                                )
                        if target != sid:
                            action = f"Coordinate safe compaction and checkpoint readiness for {sid}."
                        text = (f"{kind}: {sid} crossed {crossing['tokens']:,} context tokens "
                                f"of {crossing['window']:,} at {crossing['observed_at']}. {action}")
                        delivery = {"tell_id": tell_id, "message": text}
                        deliveries[key] = delivery
                    delivery.update(outcome="attempting", last_attempt=now)
                    # Crash without a receipt is ambiguous; the durable attempt
                    # fences automatic resubmission after restart.
                    await self.store.record_nudge(sid, kind, now, json.dumps(basis, sort_keys=True))
                    result.attempted += 1
                    try:
                        if target == "operator":
                            receipt = await self.notify.create_internal_notification(
                                producer="context_nudge", title=kind.replace("_", " ").capitalize(),
                                body=delivery["message"], dedup_key=delivery["tell_id"], severity="warning")
                            delivery.update(outcome="delivered", notification_id=receipt["notification_id"])
                            result.sent += 1
                        else:
                            reply = await self.comms.tell({
                                "tell_id": delivery["tell_id"], "stream_id": target, "message": delivery["message"],
                                "_notice_source": {"detail": kind, "subject_stream": sid,
                                                   "subject_generation": row["session_generation"]},
                            })
                            delivery["outcome"] = self._context_delivery_outcome(reply)
                            if delivery["outcome"] == "delivered":
                                result.sent += 1
                            else:
                                result.pending += 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # a failure must never mint a new tell ID
                        result.errors += 1
                        # Only route refusals prove there was no pane input.
                        # Generic delivery/transport errors may follow a paste.
                        precommit = isinstance(exc, VerbError) and exc.code in {
                            "unknown_session", "host_offline", "routing_integrity_mismatch",
                            "codex_reset_blocked", "codex_initial_prompt_pending",
                        }
                        delivery["outcome"] = ("notify_retryable" if target == "operator" else
                                               "retryable" if precommit else "indeterminate")
                        log.warning("subsystem=context_nudge bug_ref=context_notifications_handoff_proof "
                                    "delivery_failed source=%s target=%s outcome=%s error=%s",
                                    sid, target, delivery["outcome"], exc)
                    await self.store.record_nudge(sid, kind, now, json.dumps(basis, sort_keys=True))
                    log.info("subsystem=context_nudge bug_ref=context_notifications_handoff_proof "
                             "source=%s kind=%s epoch=%s target=%s outcome=%s tell_id=%s",
                             sid, kind, basis["epoch"], target, delivery["outcome"], delivery["tell_id"])
        return result

    async def _compact_pass(
        self, rows: list[dict[str, Any]], now: float, result: NudgePassResult,
    ) -> None:
        """Submit a compact command per durable crossing; retry unproven input after the cooldown."""
        if not self.config.compact_enabled:
            return
        command = sanitize_injectable(CONTEXT_COMPACT_COMMAND)
        for initial in sorted(rows, key=lambda r: str(r.get("stream_id") or "")):
            sid = str(initial.get("stream_id") or "")
            if not sid or initial.get("provider") != "claude":
                continue
            async with self.store.routing_integrity_lifecycle_lock(sid):
                row = self.sessions.get(sid) or {}
                if row.get("context_level") != "compact" or not self._context_fresh(row, now):
                    continue
                state = await self.store.nudge_state(sid, NUDGE_KIND_CONTEXT_COMPACT)
                basis = json.loads(state["basis"]) if state else {}
                if not basis.get("active") or basis.get("generation") != row.get("created_at"):
                    continue
                prior_pending = basis.get("pending_prior_attempt")
                # Late proof for carried input consumes this crossing as well.
                # Store discards submitted prior state on a genuine new crossing.
                if isinstance(prior_pending, dict) and prior_pending.get("outcome") == "submitted":
                    continue
                if (isinstance(prior_pending, dict)
                        and prior_pending.get("outcome") == "pending_input"):
                    saved = prior_pending.get("watermark")
                    if isinstance(saved, int):
                        proof = await self.comms.submission_proof.lookup(
                            sid, expected_text=command,
                            watermark=EventWatermark(sid, saved, "reachable"),
                        )
                        if proof.proven:
                            prior_pending.update(outcome="submitted", **proof.audit_fields())
                            await self.store.record_nudge(
                                sid, NUDGE_KIND_CONTEXT_COMPACT, now,
                                json.dumps(basis, sort_keys=True),
                            )
                    if prior_pending.get("outcome") == "pending_input":
                        if not self._compact_unproven_expired(prior_pending, now):
                            continue  # give the saved proof one cooldown to land
                        # A native queued command may still be waiting on this
                        # turn. Keep its proof fence until an idle retry actually
                        # reaches before_input under the pane lock.
                        if row.get("working") is not False:
                            continue
                    else:
                        continue
                attempt = basis.get("attempt")
                if isinstance(attempt, dict):
                    if attempt.get("outcome") == "submitted":
                        continue
                    if attempt.get("outcome") == "pending_input":
                        saved = attempt.get("watermark")
                        if isinstance(saved, int):
                            proof = await self.comms.submission_proof.lookup(
                                sid, expected_text=command,
                                watermark=EventWatermark(sid, saved, "reachable"),
                            )
                            if proof.proven:
                                attempt.update(outcome="submitted", **proof.audit_fields())
                                await self.store.record_nudge(
                                    sid, NUDGE_KIND_CONTEXT_COMPACT, now,
                                    json.dumps(basis, sort_keys=True),
                                )
                                continue
                        if not self._compact_unproven_expired(attempt, now):
                            continue
                        if row.get("working") is not False:
                            continue
                        # Unproven and still compact-level after the cooldown:
                        # retry under the same idle and empty-composer guards
                        # rather than leaving the seat to grow to its window.
                    elif attempt.get("outcome") != "no_input":
                        continue
                    elif now - float(attempt.get("at") or 0) < self.config.compact_cooldown_s:
                        continue
                possible_input_retry = (
                    isinstance(attempt, dict)
                    and attempt.get("outcome") == "pending_input"
                ) or (
                    isinstance(prior_pending, dict)
                    and prior_pending.get("outcome") in {"pending_input", "unproven_expired"}
                )
                result.candidates += 1
                if result.attempted >= self.config.max_per_pass:
                    result._capped = True
                    continue
                ordinal = int(attempt.get("ordinal") or 0) + 1 if isinstance(attempt, dict) else 1
                identity = [sid, row["created_at"], basis["epoch"], ordinal]
                attempt_id = "context-compact:" + hashlib.sha256(
                    json.dumps(identity, separators=(",", ":")).encode(),
                ).hexdigest()
                prepared = False

                async def before_input(watermark: EventWatermark) -> None:
                    nonlocal prepared
                    current = self.sessions.get(sid) or {}
                    if (current.get("context_level") != "compact"
                            or not self._context_fresh(current, time.time())
                            or not (current.get("working") is False
                                    or (not possible_input_retry and current.get("working") is True))):
                        raise VerbError(
                            "context_compact_not_idle",
                            "context or turn changed before pane input",
                            phase="not_started",
                        )
                    proof_watermark = watermark.daemon_seq
                    if possible_input_retry:
                        # Either the old queued command or this retry can prove
                        # submission. Do not lose an old USER receipt that lands
                        # between reconciliation and acquiring the pane lock.
                        for previous in (attempt, prior_pending):
                            saved = previous.get("watermark") if isinstance(previous, dict) else None
                            if isinstance(saved, int) and isinstance(proof_watermark, int):
                                proof_watermark = min(saved, proof_watermark)
                    if isinstance(prior_pending, dict) and prior_pending.get("outcome") == "pending_input":
                        prior_pending["outcome"] = "unproven_expired"
                    basis["attempt"] = {
                        "id": attempt_id, "ordinal": ordinal, "at": now,
                        "watermark": proof_watermark,
                        "outcome": "pending_input",
                    }
                    await self.store.record_nudge(
                        sid, NUDGE_KIND_CONTEXT_COMPACT, now,
                        json.dumps(basis, sort_keys=True),
                    )
                    prepared = True

                try:
                    reply = await self.comms.submit_context_compact(
                        sid, command, expected_generation=str(row["created_at"]),
                        before_input=before_input, allow_busy=not possible_input_retry,
                    )
                except asyncio.CancelledError:
                    raise  # persisted pending_input fences a restarted pass
                except Exception:
                    if prepared:
                        result.pending += 1
                        await self._alert_compact_pending(sid, attempt_id)
                    else:
                        result.errors += 1
                    log.exception(
                        "subsystem=context_compact bug_ref=assistant_context_compaction "
                        "attempt_failed stream=%s attempt_id=%s", sid, attempt_id,
                    )
                    continue
                if not prepared:
                    # An ineligible seat or occupied draft caused no input. This
                    # path records no basis attempt and used to be fully silent,
                    # which hid a persistent per-seat defer (e.g. an unparsed CLI
                    # update footer) for hours. Emit a bounded reason so a stuck
                    # seat is observable without logging any composer content.
                    reason = str(reply.get("reason") or reply.get("outcome") or "unknown")
                    skip_key = (str(row.get("created_at") or ""), reason)
                    if self._compact_skip_logged.get(sid) != skip_key:
                        self._compact_skip_logged[sid] = skip_key
                        log.info(
                            "subsystem=context_compact bug_ref=assistant_context_compaction "
                            "deferred stream=%s generation=%s reason=%s",
                            sid, row.get("created_at"), reason,
                        )
                    await self._alert_compact_deferred(sid, basis, now, reason)
                    continue
                self._compact_skip_logged.pop(sid, None)
                result.attempted += 1
                basis["attempt"].update(reply)
                if reply["outcome"] == "no_input" and possible_input_retry:
                    # This retry touched no input, but the earlier command is
                    # still uncertain. Keep the existing pending form so Store
                    # also carries that proof debt through a new crossing.
                    basis["attempt"].update(outcome="pending_input", last_retry_outcome="no_input")
                await self.store.record_nudge(
                    sid, NUDGE_KIND_CONTEXT_COMPACT, now,
                    json.dumps(basis, sort_keys=True),
                )
                log.info(
                    "subsystem=context_compact bug_ref=assistant_context_compaction "
                    "stream=%s generation=%s epoch=%s attempt_id=%s outcome=%s proof_event_id=%s",
                    sid, row["created_at"], basis["epoch"], attempt_id,
                    reply["outcome"], reply.get("proof_event_id"),
                )
                if reply["outcome"] == "submitted":
                    result.sent += 1
                elif reply["outcome"] == "no_input":
                    result.errors += 1
                else:
                    result.pending += 1
                    log.warning(
                        "subsystem=context_compact bug_ref=assistant_context_compaction "
                        "pending_input stream=%s attempt_id=%s", sid, attempt_id,
                    )
                    await self._alert_compact_pending(sid, attempt_id)

    async def _alert_compact_deferred(
        self, sid: str, basis: dict[str, Any], now: float, reason: str,
    ) -> None:
        """Surface a persistent safe-input hold once per durable crossing."""
        crossed = _nudge_epoch((basis.get("crossing") or {}).get("observed_at"))
        if (self.notify is None or basis.get("defer_alerted") or crossed is None
                or now - crossed < self.config.compact_cooldown_s):
            return
        identity = [sid, basis.get("generation"), basis.get("epoch")]
        key = "context-compact-deferred:" + hashlib.sha256(
            json.dumps(identity, separators=(",", ":")).encode(),
        ).hexdigest()
        try:
            await self.notify.create_internal_notification(
                producer="context_compact", title="Compaction remains deferred",
                body=(f"{sid} remains above the compact threshold without safe command input "
                      f"after the compact cooldown: {reason}. Review the seat's input state."),
                dedup_key=key, severity="warning",
            )
            basis["defer_alerted"] = True
            await self.store.record_nudge(
                sid, NUDGE_KIND_CONTEXT_COMPACT, now, json.dumps(basis, sort_keys=True),
            )
        except Exception:
            log.exception("subsystem=context_compact deferred_alert_failed stream=%s", sid)

    def _compact_unproven_expired(self, attempt: dict[str, Any], now: float) -> bool:
        """Whether an unconfirmed command has had its cooldown to prove itself."""
        return now - float(attempt.get("at") or 0) >= self.config.compact_cooldown_s

    async def _alert_compact_pending(self, sid: str, attempt_id: str) -> None:
        """Escalate one ambiguous command without letting alert I/O cause repaste."""
        if self.notify is None:
            return
        try:
            await self.notify.create_internal_notification(
                producer="context_compact",
                title="Compaction input needs review",
                body=(
                    f"{sid} has an unconfirmed /compact attempt {attempt_id}. "
                    "The daemon retries after the compact cooldown if the seat is idle "
                    "with an empty composer and still over the compact threshold."
                ),
                dedup_key=attempt_id,
                severity="warning",
            )
        except Exception:
            log.exception(
                "subsystem=context_compact bug_ref=assistant_context_compaction "
                "pending_alert_failed stream=%s attempt_id=%s", sid, attempt_id,
            )

    # -- one pass ----------------------------------------------------------

    async def run_pass(self) -> NudgePassResult:
        """One reminder sweep. The forced-trigger seam tests call directly, so no
        test waits out a cadence."""
        now = time.time()
        rows = [
            row for row in self.sessions.list_open()
            if str(row.get("provider") or "") != "composite"
        ]
        open_ids = {str(r.get("stream_id") or "") for r in rows if r.get("stream_id")}
        states = await self.store.nudge_states(keep_stream_ids=open_ids)

        # Deterministic order (stream_id, then title before card) so the per-pass
        # cap is stable across passes and reproducible in tests.  Group only
        # after each kind has passed its own need + cooldown gates: one stream
        # with two due kinds is one tell candidate, while a partial cooldown
        # leaves the other kind as a single-kind candidate.
        candidates: list[tuple[str, tuple[str, ...], dict[str, Any]]] = []
        prompts: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
        from thread_chat import PLUS_TITLE
        for row in sorted(rows, key=lambda r: str(r.get("stream_id") or "")):
            sid = str(row.get("stream_id") or "")
            if not sid or not self._eligible(row) or not self._known_capture(row):
                continue
            if row.get("working") is not False:
                continue
            if row.get("operator_activity_generation") != row.get("session_generation"):
                # The history API keeps this projection on the writer until archive
                # pairing is bound. The tail needs retained receipt metadata.
                page = await self.store.fetch_session_event_page(
                    sid, before_daemon_seq=None, limit=500, history=True,
                    history_name="NudgeJob.event_tail",
                )
                live = self.sessions.get(sid)
                if (live is None or live.get("created_at") != page.session_created_at
                        or live.get("session_generation") != page.session_generation
                        or row.get("created_at") != page.session_created_at
                        or row.get("session_generation") != page.session_generation):
                    continue
                restored = self.sessions.restore_genuine_activity(sid, page)
                if restored is None:
                    continue
                row = restored
            if not self._has_activity_floor(row, now=now):
                continue
            if not await self._passes_user_turn_grace(row):
                continue
            due: list[str] = []
            plus = await self._plus_state(row)
            if plus is not None:
                prompts.append((row, plus, states.get((sid, NUDGE_KIND_TITLE))))
            # A Plus lead's unresolved thread title has its own once-only reminder, and once it
            # exists for this generation no ordinary title reminder follows, even after a manual name.
            if (self._needs_title(row) and row.get("working") is False and not (plus and plus["title"])
                    and not (plus and await self._title_reminded(row, {PLUS_TITLE}))):
                if not self._within_cooldown(row, NUDGE_KIND_TITLE, states.get((sid, NUDGE_KIND_TITLE)), now=now):
                    due.append(NUDGE_KIND_TITLE)
            card_state = states.get((sid, NUDGE_KIND_CARD))
            if (self._needs_card(row, now=now) and self._status_engaged(row, card_state, now=now)
                    and not await self._card_exempt(row)):
                if not self._within_cooldown(row, NUDGE_KIND_CARD, card_state, now=now):
                    # A status update, reminder, or quiet stretch restarts the two-turn grace.
                    # The session-lifetime check above still governs title nudges.
                    card_updated = _nudge_epoch(self._card_basis(row))
                    if card_updated is not None and card_updated.is_integer():
                        # Older card writes recorded only whole seconds. Turns
                        # inside that second cannot prove which side they land on.
                        card_updated = math.nextafter(card_updated + 1, -math.inf)
                    last_nudge = _finite_epoch(card_state.get("last_nudged_at")) if card_state else None
                    after = max(stamp for stamp in (
                        card_updated, last_nudge, now - self.config.engaged_window_s,
                    ) if stamp is not None)
                    if await self._passes_user_turn_grace(row, after=after):
                        due.append(NUDGE_KIND_CARD)
            if due:
                candidates.append((sid, tuple(due), row))

        result = await self._context_pass(rows, now)
        await self._compact_pass(rows, now, result)
        remaining = max(0, self.config.max_per_pass - result.attempted)
        result.candidates += len(candidates)
        result._capped = result._capped or len(candidates) > remaining
        for sid, kinds, row in candidates:
            if remaining <= 0:
                break
            if NUDGE_KIND_CARD in kinds and await self._card_exempt(row):
                kinds = tuple(kind for kind in kinds if kind != NUDGE_KIND_CARD)
                if not kinds:
                    continue
            remaining -= 1
            result.attempted += 1
            combined = len(kinds) == 2
            text = (
                "\n".join((NUDGE_TITLE_TEXT, NUDGE_CARD_TEXT))
                if combined
                else (NUDGE_TITLE_TEXT if kinds[0] == NUDGE_KIND_TITLE else NUDGE_CARD_TEXT)
            )
            try:
                if NUDGE_KIND_CARD in kinds and self.outbound is not None:
                    notice_kind = (
                        NOTICE_KIND_STATUS_CARD_COMBINED
                        if combined else NOTICE_KIND_STATUS_CARD
                    )
                    dedupe_key = self._status_notice_dedupe_key(
                        sid, kinds, row, states,
                    )
                    prior = await self.store.outbound_notice_for_dedupe(dedupe_key)
                    notice_id = (
                        str(prior["notice_id"])
                        if prior is not None
                        else f"nudge:{notice_kind}:{uuid.uuid4().hex}"
                    )
                    stored = await self.outbound.enqueue(
                        kind=notice_kind,
                        dedupe_key=dedupe_key,
                        recipient_stream_id=sid,
                        tell_id=notice_id,
                        body=text,
                        metadata={"producer": "nudge_job"},
                    )
                    if stored.get("delivered_at"):
                        result.sent += 1
                    elif await self.outbound.deliver_now(notice_id):
                        result.sent += 1
                    else:
                        result.pending += 1
                else:
                    tell_id = f"nudge:{kinds[0]}:{sid}:{self._tell_epoch(sid, now)}"
                    await self.comms.tell({
                        "tell_id": tell_id,
                        "stream_id": sid,
                        "message": text,
                    })
                    result.sent += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a dead pane is not a pass failure
                result.errors += 1
                log.warning("nudge %s tell failed stream=%s: %s",
                            "combined" if combined else kinds[0], sid, exc)
            if combined:
                await self.store.record_nudges([
                    (sid, NUDGE_KIND_TITLE, now, ""),
                    (sid, NUDGE_KIND_CARD, now, self._card_basis(row)),
                ])
            else:
                kind = kinds[0]
                basis = "" if kind == NUDGE_KIND_TITLE else self._card_basis(row)
                # Stamp the cooldown on success OR failure: a pane that fails the
                # echo receipt must still be paced, never re-nudged every pass.
                await self.store.record_nudge(sid, kind, now, basis)
        for row, plus, title_state in prompts:
            if remaining <= 0:
                result._capped = True
                break
            try:
                notice = await self._plus_prompt(row, plus, title_state, now)
                if notice is None:
                    continue
                remaining -= 1
                result.attempted += 1
                if await self.outbound.deliver_now(notice):
                    result.sent += 1
                else:
                    result.pending += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one lead never fails the pass
                result.errors += 1
                log.warning("plus prompt failed stream=%s: %s", row.get("stream_id"), exc)
        return result

    async def run_forever(self) -> None:
        """Cadence + backoff. Cancelled at shutdown; never swallows Cancelled."""
        cfg = self.config
        delay = cfg.interval_s if cfg.first_delay_s is None else cfg.first_delay_s
        failures = 0
        while True:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            try:
                result = await self.run_pass()
                failures = 0
                delay = cfg.interval_s
                if result.sent or result.errors:
                    log.info("nudges: %d sent, %d error(s), %d candidate(s)%s",
                             result.sent, result.errors, result.candidates,
                             " (capped)" if result.capped else "")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                failures += 1
                delay = min(cfg.backoff_max_s, cfg.backoff_base_s * (2 ** min(failures - 1, 1023)))
                log.warning("nudge pass failed (%d): %s; retrying in %.0fs", failures, exc, delay)
