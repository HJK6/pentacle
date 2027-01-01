"""Durable scheduling through caller-supplied store and spawn adapters.

Authentication arrives through the server's verified request context. Host,
provider, model, and specification policy belong to the supplied adapters; this
module contains no credentials or installation-specific configuration. Inline
prompts are caller-provided data. External prompt archives and installation
attestations are unsupported and fail closed, including on recovered rows.
"""

from __future__ import annotations

from _shared.spawn_objective import resolve_objective
from _shared.session_projection import public_session_reply

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from typing import Any, Awaitable, Callable

import model_routing_schedule as routing_schedule
import outcome_custody
import question_guard
import recurrence
import review_runs as reviews
import start_threads
import thread_direct
from cursor_admission import REFUSALS
from message_envelopes import build_notice_body
from session_names import is_direct_stream
from sessions import VerbError
from store_routing import _insert_outbound_notice_conn
from store_specs import effective_assignment, normalize_spec_ids
from lane_execution import held_specs, schedule_spec
from tmux_transport import sanitize_injectable


RESOURCE_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,127}\Z")
TARGET_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
SCHEDULE_TERMINAL = frozenset({"fired", "cancelled", "failed", "indeterminate", "expired"})
RECEIPT_RETENTION_DAYS = 30
INVALID_ATTESTATION_AUDIT_TOKEN = "invalid"
RECURRING_LATE_FIRE_GRACE_S = 900
RECURRING_DUE_LIMIT = 8
RECURRING_OWNER = "recurring"
RECURRING_OPEN_STATES = frozenset({"pending", "retry_pending", "firing"})
# Spawn-template fields; changing any of them re-runs spawn admission.
RECURRING_TEMPLATE_KEYS = frozenset({
    "account",
    "provider", "model", "effort", "host", "target_host", "role", "phase", "visibility",
    "parent", "spec_id", "spec_ids", "objective", "initial_prompt", "self_close_on_completion",
    "routing", *routing_schedule.QA_FIELDS,
})
RECURRING_SCHEDULE_KEYS = ("every", "at_time", "days", "tz")
RECURRING_PROOF_VERBS = frozenset({"schedule.recurring.create", "schedule.recurring.update"})
# The bound primary FD's audited override of a rule it did not create.
FD_OVERRIDE_VERB = "schedule.recurring.fd_override"
# A switch accepts exactly these keys; internal ``_`` context is the daemon's own.
FD_OVERRIDE_SET_KEYS = frozenset({
    "provider", "account", "model", "reason", "recurring_id", "expected_generation",
    "type", "request_id", "from_stream_id", "stream_token", "token", "identity_token",
})
FD_OVERRIDE_REASON_MAX = 500
# Admission codes meaning the destination cannot run the stored model.
FD_OVERRIDE_MODEL_INCOMPATIBLE = frozenset({"spawn_model_unsupported", "spawn_model_retired"})
# Receipts are read newest first in batches; this bounds one read, never the walk.
RECOVERY_LINK_BATCH = 32
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
log = logging.getLogger("chat_streamd_v2.window_schedule")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _compact(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _decode(value: Any, fallback: Any) -> Any:
    try:
        decoded = json.loads(str(value))
    except (TypeError, ValueError):
        return fallback
    return decoded


def _public_schedule_run_result(result: dict[str, Any]) -> dict[str, Any]:
    """Project the embedded spawn reply while preserving schedule semantics."""
    public = dict(result)
    spawn = public.get("spawn")
    if isinstance(spawn, dict):
        public["spawn"] = public_session_reply(spawn)
    return public


def _row(value: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(value) if value is not None else None


def _private_chat(row) -> str | None:
    """The private chat whose agent made this schedule or rule, if any. An occurrence names its rule's maker."""
    return next((row[key] for key in ("owner_stream_id", "created_by_stream_id")
                 if key in row.keys() and is_direct_stream(row[key])), None)


def _private_person(conn: sqlite3.Connection, row) -> str | None:
    """None: not private. Otherwise the person who has the chat, "" when nobody is known."""
    chat = _private_chat(row)
    return chat and (thread_direct.audience(conn, thread_direct.membership(conn, chat)) or "")


def _private_refused(conn: sqlite3.Connection, row, msg: dict[str, Any]) -> bool:
    """What an agent was told to do later is as private as its chat: for that agent and for the chat's person."""
    chat = _private_chat(row)
    if chat is None:
        return False
    auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
    if auth.get("token_verified") is True:
        return auth.get("stream_id") != chat
    return not thread_direct.native_access(conn, chat, auth, allow_lead=False)


def _for_reader(frame: dict[str, Any], person: str | None) -> dict[str, Any]:
    """`Server.broadcast` sends a frame with `_reader` to that person alone."""
    return frame if person is None else {**frame, "_reader": person}


def _recovery_template_digest(row: dict[str, Any]) -> str:
    """Bind recovery selection to the admitted template, not merged work tags."""
    keys = ("target_host", "role", "phase", "visibility", "parent_mode", "parent_stream_id",
            "handoff_from_stream_id", "created_by_stream_id", "owner_stream_id", "owner_service_actor",
            "owner_spec_ids_json", "owner_spec_provenance_json", "requested_provider", "requested_model",
            "requested_effort", "resolved_provider", "resolved_model", "resolved_effort", "prompt_sha256",
            "self_close_on_completion", "objective", "objective_source", "account", "account_owner_json")
    fields = {key: row.get(key) for key in keys}
    if row.get("routing_template_json") is not None:
        fields["routing_template_json"] = row["routing_template_json"]
    return hashlib.sha256(_compact(fields).encode()).hexdigest()


def _classify_start(
    outcome: dict[str, Any] | None,
    admitted: list[str] | None,
    *,
    target_host: str,
    request_id: str,
    spawn_key: str,
    prompt_required: bool,
) -> dict[str, str] | None:
    """What the stored outcome proves about exactly this start; None when it proves nothing.

    Live settlement and recovery both decide here. The outcome must carry this
    start's host, request id and key, and name the only child admitted for that
    key. A later readiness check can fail after delivery succeeds, so a delivery
    receipt counts for an indeterminate outcome too. A proven failure does not
    say that nothing was admitted and never releases a claim.
    """
    if not isinstance(outcome, dict) or (
            outcome.get("host"), outcome.get("request_id"), outcome.get("idempotency_key"),
    ) != (target_host, request_id, spawn_key):
        return None
    session_name = str(outcome.get("session_name") or "")
    if not session_name or admitted != [session_name]:
        return None
    receipt = outcome.get("delivery_receipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    prompt_status = str(receipt.get("delivery_status") or receipt.get("state") or "")
    if outcome.get("state") == "failed" and prompt_status != "delivered":
        return {"state": "failed",
                "reason": str(outcome.get("reason") or "").split(":", 1)[0].strip() or "spawn_failed"}
    if outcome.get("state") in {"delivered", "indeterminate"} and (
            prompt_status == "delivered" or not prompt_required and prompt_status == "not_requested"):
        return {"state": "fired", "child": f"{target_host}:{session_name}", "prompt_status": prompt_status}
    return None


def _b64_component(value: str) -> tuple[int, str]:
    raw = value.encode("utf-8")
    return len(raw), base64.urlsafe_b64encode(raw).decode("ascii")


def receipt_id(request_id: str, phase: str) -> str:
    phase_len, phase_b64 = _b64_component(phase)
    request_len, request_b64 = _b64_component(request_id)
    return f"receipt-v1:{phase_len}:{phase_b64}:{request_len}:{request_b64}"


def _payload_sha(msg: dict[str, Any]) -> str:
    safe = {
        str(key): value
        for key, value in msg.items()
        if not str(key).startswith("_") and key != "stream_token"
    }
    return hashlib.sha256(_compact(safe).encode("utf-8")).hexdigest()


def _insert_binding(assignment: Any, *, explicit: bool) -> dict[str, Any]:
    """The binding stub the insert-time work check sees, before any resolution.

    Only a spec the request itself named is ``spawn_explicit``; an assignment
    the owner's seat carries is not, so a front desk commission cannot reach
    its own item that way.
    """
    spec_id = normalize_spec_ids(spec_id=assignment)[0] if assignment else None
    return {"assigned_spec_id": spec_id,
            "spec_binding_provenance": [{"spec_id": spec_id, "provenance": "spawn_explicit"}] if spec_id and explicit else []}


def _valid_uuid(value: Any) -> str:
    raw = str(value or "")
    try:
        uuid.UUID(raw)
    except (ValueError, AttributeError) as exc:
        raise VerbError("invalid_request_id", "request_id must be a UUID") from exc
    return raw


def _parse_time(value: Any) -> str:
    raw = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise VerbError("invalid_fire_time", "fires_at_utc must be ISO-8601 with timezone") from exc
    if parsed.tzinfo is None:
        raise VerbError("invalid_fire_time", "fires_at_utc must include timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


#: Request fields that bind a start to one question (spec_pentacle__chat_answer_dependency_2026_12).
_GUARD_FIELDS = ("question_id", "question_permit_value", "question_confirm_token")


def _project_schedule(row: dict[str, Any] | None, *, include_prompt: bool = False) -> dict[str, Any] | None:
    if row is None:
        return None
    value = dict(row)
    value.pop("account_owner_json", None)
    routing_schedule.project(value)
    start_threads.project(value)
    value["owner_spec_ids"] = _decode(value.pop("owner_spec_ids_json", "[]"), [])
    value["owner_spec_provenance"] = _decode(
        value.pop("owner_spec_provenance_json", "[]"), []
    )
    value["confirm_model_change"] = bool(value.get("confirm_model_change"))
    for field in ("reparent_children", "self_close_on_completion", "no_watch"):
        if value.get(field) is not None:
            value[field] = bool(value[field])
    value.pop("attestation_json", None)
    value["provider"] = value.get("resolved_provider")
    value["model"] = value.get("resolved_model")
    value["effort"] = value.get("resolved_effort")
    if not include_prompt:
        value.pop("prompt_b64", None)
        value.pop("prompt_blob_id", None)
    else:
        value["initial_prompt_b64"] = value.pop("prompt_b64", None)
        value["initial_prompt_blob_sha"] = value.pop("prompt_blob_id", None)
    return value


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _from_iso(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _recurrence_error(exc: recurrence.RecurrenceError) -> VerbError:
    return VerbError(exc.code, str(exc))


def _project_recurring(row: dict[str, Any] | None, *, include_prompt: bool = False) -> dict[str, Any] | None:
    """Project a rule for the wire: recurrence in its zone, never the raw prompt."""
    if row is None:
        return None
    value = dict(row)
    value.pop("account_owner_json", None)
    routing_schedule.project(value)
    start_threads.project(value)
    rule = _decode(value.pop("recurrence_json", "{}"), {})
    value["recurrence"] = rule
    value["tz"] = rule.get("tz")
    value["recurrence_text"] = recurrence.describe(rule) if rule else ""
    try:
        value["next_fire_local"] = _from_iso(value["next_fire_at_utc"]).astimezone(
            recurrence.zone(str(rule.get("tz")))
        ).isoformat(timespec="seconds")
    except (KeyError, ValueError, recurrence.RecurrenceError):
        value["next_fire_local"] = None
    value["owner_spec_ids"] = _decode(value.pop("owner_spec_ids_json", "[]"), [])
    value["owner_spec_provenance"] = _decode(value.pop("owner_spec_provenance_json", "[]"), [])
    if value.get("self_close_on_completion") is not None:
        value["self_close_on_completion"] = bool(value["self_close_on_completion"])
    value["provider"] = value.get("resolved_provider")
    value["model"] = value.get("resolved_model")
    value["effort"] = value.get("resolved_effort")
    encoded = value.pop("prompt_b64", None)
    try:
        prompt = base64.b64decode(encoded or "").decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        prompt = ""
    value["prompt_preview"] = WindowSchedule._prompt_preview(prompt)
    if include_prompt:
        value["initial_prompt_b64"] = encoded
    fired, missed = value.get("last_fired_at_utc"), value.get("last_missed_at")
    if missed and (not fired or missed > fired):
        value.update(last_result="missed", last_result_at=missed, last_result_reason=value.get("last_missed_reason"))
    elif fired:
        value.update(last_result="fired", last_result_at=fired, last_result_reason=None)
    else:
        value.update(last_result=None, last_result_at=None, last_result_reason=None)
    return value


_RECURRING_SELECT = (
    "SELECT r.*,s.state AS last_schedule_state,"
    "CASE WHEN s.state='failed' THEN s.last_error_code END AS last_schedule_reason,"
    "d.child_stream_id AS last_child_stream_id "
    "FROM v2_recurring_schedules r "
    "LEFT JOIN v2_schedules s ON s.schedule_id=r.last_schedule_id "
    "LEFT JOIN v2_schedule_dispatches d ON d.schedule_id=s.schedule_id AND d.generation=s.generation "
)


def lane_deferral(conn, row, held):
    reason = held.get(schedule_spec(conn, row)) if held else None
    return "work_lane_" + reason[1] if reason else None


def schedule_holds(conn, row, held):
    """Every reason this row may not fire yet: lane eligibility first, then its question."""
    lane = lane_deferral(conn, row, held)
    return ([lane] if lane else []) + question_guard.QuestionGuard.hold_tx(conn, row["schedule_id"])


def hold_code(reasons):
    return ",".join(reasons)


def due_schedules(conn, now):
    """Apply eligibility before the eight-fire budget. Return changed holds separately."""
    ready, changed = [], []
    held = None
    for row in conn.execute("SELECT * FROM v2_schedules WHERE state IN ('pending','retry_pending') "
                            "AND fires_at_utc<=? ORDER BY fires_at_utc,schedule_id", (now,)):
        if "routing_pause_code" in row.keys() and row["routing_pause_code"]:
            continue
        if held is None:
            held = held_specs(conn)
        reasons = schedule_holds(conn, row, held)
        if reasons:
            if row["last_error_code"] != hold_code(reasons):
                changed.append(row["schedule_id"])
        elif len(ready) < 8:
            ready.append(row["schedule_id"])
        if len(ready) == 8:
            break
    return ready, changed


def _refuse_without_connectors(msg: dict[str, Any], seat: dict[str, Any] | None) -> None:
    """Schedules and seats without account tools do not mix; refused before anything is stored.

    A schedule another seat made can still fire on such a seat: that start goes
    through `SpawnCtl._connectors_off` like any other and never gets the tools."""
    if msg.get("no_connectors") not in (None, False):
        raise VerbError("no_connectors_schedule_unsupported",
                        "a seat without account tools cannot be started by a schedule or a recurring rule; "
                        "nothing was stored. Start it now instead, without a time")
    if (seat or {}).get("no_connectors") not in (None, False):
        raise VerbError("no_connectors_schedule_unsupported",
                        "this seat runs without account tools, so it cannot create or change a schedule or a "
                        "recurring rule; nothing was stored. Ask the seat that started it to do this")


class WindowSchedule:
    def __init__(
        self,
        store: Any,
        sessions: Any,
        comms: Any,
        spawnctl: Any,
        *,
        local_host: str,
        broadcast: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
        poll_interval_s: float = 0.5,
    ) -> None:
        self.store = store
        self.sessions = sessions
        self.comms = comms
        self.spawnctl = spawnctl
        self.local_host = local_host
        self.broadcast = broadcast
        self.poll_interval_s = poll_interval_s
        self.schema_health = "initializing"
        self.reviews_ready = False
        # Resolves the assistant alias to its currently bound seat id (or None).
        self.assistant_binding: Callable[[], Awaitable[str | None]] | None = None
        #: QuestionGuard (question_guard.py), wired by main. Due selection and
        #: prepare enforce stored guards even without it; it binds and reconciles.
        self.question_guard: Any = None

    def mark_store_ready(self) -> None:
        self.schema_health = "ok"

    def mark_store_failed(self) -> None:
        self.schema_health = "failed"

    def _require_store(self) -> None:
        if self.schema_health != "ok":
            raise VerbError("store_unavailable", "window/schedule schema is not healthy")

    @staticmethod
    def _prompt_preview(value: str) -> str:
        return re.sub(r"\s+", " ", value).strip()[:160]

    async def _schedule_transport_row(
        self, row: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Project a bounded prompt preview for authenticated operator clients."""
        if row is None:
            return None
        projected = _project_schedule(row) or {}
        projected["prompt_preview"] = self._prompt_preview(base64.b64decode(row.get("prompt_b64") or "").decode("utf-8"))
        return projected

    async def schedule_inventory(self, reader: str | None = None) -> list[dict[str, Any]]:
        """Return the complete schedule snapshot for the person signed in. Another person's private ones are left out."""
        if self.schema_health != "ok":
            return []

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            return [dict(row) for row in conn.execute(
                "SELECT s.*,d.child_stream_id "
                "FROM v2_schedules s LEFT JOIN v2_schedule_dispatches d "
                "ON d.schedule_id=s.schedule_id AND d.generation=s.generation "
                "ORDER BY s.fires_at_utc,s.schedule_id"
            ).fetchall() if _private_person(conn, row) in (None, reader)]

        rows = await self.store.submit(op)
        projected = await asyncio.gather(*(self._schedule_transport_row(row) for row in rows))
        return [row for row in projected if row is not None]

    async def _start_thread(self, msg: dict[str, Any], row: dict[str, Any] | None = None) -> str | None:
        """The thread choice this request stores with its schedule. An edit without one keeps the row's."""
        starts = getattr(self.spawnctl, "start_threads", None)
        if starts is None:
            return None
        if refusal := await starts.refusal(msg, row):
            raise refusal
        kept = starts.record(msg, row)
        return _compact(kept) if kept else None

    async def _broadcast_schedule_lifecycle(self, event: str, schedule_id: str) -> None:
        if self.broadcast is None:
            return

        def op(conn: sqlite3.Connection) -> tuple[dict[str, Any] | None, str | None]:
            row = _row(conn.execute(
                "SELECT s.*,d.child_stream_id "
                "FROM v2_schedules s LEFT JOIN v2_schedule_dispatches d "
                "ON d.schedule_id=s.schedule_id AND d.generation=s.generation "
                "WHERE s.schedule_id=?",
                (schedule_id,),
            ).fetchone())
            return row, row and _private_person(conn, row)

        try:
            row, person = await self.store.submit(op)
            row = await self._schedule_transport_row(row)
            if row is None:
                return
            await self.broadcast(_for_reader({
                "type": "schedule.lifecycle",
                "event": event,
                "schedule": row,
            }, person))
        except Exception:  # a committed mutation must not become a false RPC failure
            log.exception(
                "schedule lifecycle broadcast failed schedule_id=%s event=%s",
                schedule_id,
                event,
            )

    def wire_handlers(self) -> dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]:
        return {
            "schedule.insert": self.schedule_insert,
            "schedule.list": self.schedule_list,
            "schedule.get": self.schedule_get,
            "schedule.cancel": self.schedule_cancel,
            "schedule.reschedule": self.schedule_reschedule,
            "schedule.run": self.schedule_run,
            "schedule.receipt": self.schedule_receipt,
            "schedule.recurring.create": self.recurring_create,
            "schedule.recurring.list": self.recurring_list,
            "schedule.recurring.get": self.recurring_get,
            "schedule.recurring.review": self.recurring_review,
            "schedule.recurring.update": self.recurring_update,
            "schedule.recurring.pause": self.recurring_pause,
            "schedule.recurring.resume": self.recurring_resume,
            "schedule.recurring.run": self.recurring_run,
            "schedule.recurring.delete": self.recurring_delete,
        }

    async def _session(self, stream_id: str) -> dict[str, Any] | None:
        if ":" not in stream_id:
            return None
        current = self.sessions.get(stream_id)
        if current is not None:
            return dict(current)
        host, name = stream_id.split(":", 1)
        return await self.store.fetch_session(host, name)

    async def _seat(self, msg: dict[str, Any], *, live: bool = True) -> tuple[str, dict[str, Any]]:
        self._require_store()
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if not auth.get("token_verified"):
            raise VerbError("stream_ownership_unverified", "exact stream token required")
        actor = str(auth.get("stream_id") or "").strip()
        claimed = str(msg.get("from_stream_id") or "").strip()
        if not actor or claimed != actor:
            raise VerbError("stream_ownership_unverified", "token owner does not match from_stream_id")
        row = await self._session(actor)
        if row is None or (live and str(row.get("status") or "open") != "open"):
            raise VerbError("actor_not_live", "actor is not a live registered seat")
        return actor, row

    async def _actor(self, msg: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None]:
        self._require_store()
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("operator_authenticated"):
            return "operator", str(auth.get("operator_principal") or "operator"), None
        if auth.get("service_authenticated"):
            actor = str(auth.get("service_actor") or msg.get("from_stream_id") or "").strip()
            if not actor:
                raise VerbError("stream_ownership_unverified", "service actor is missing")
            return "service", actor, None
        actor, row = await self._seat(msg)
        return ("nexus" if row.get("role") == "nexus" else "seat"), actor, row

    @staticmethod
    def _receipt_command(surface: str, request_id: str, phase: str) -> str:
        return f"agent-orch {surface} receipt {request_id} --phase {phase}"

    async def _get_receipt(
        self, request_id: str, phase: str, *, front_desk: tuple[dict[str, Any], str] | None = None,
    ) -> dict[str, Any] | None:
        """The stored receipt; with ``front_desk=(msg, actor)`` an FD override receipt also
        carries, privately, whether that requester is the bound primary FD in the same read."""
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            if front_desk is None:
                return _row(conn.execute(
                    "SELECT * FROM v2_operation_receipts WHERE request_id=? AND phase=?",
                    (request_id, phase),
                ).fetchone())
            conn.execute("BEGIN")
            try:
                stored = _row(conn.execute(
                    "SELECT * FROM v2_operation_receipts WHERE request_id=? AND phase=?",
                    (request_id, phase),
                ).fetchone())
                if stored is not None and stored.get("verb") == FD_OVERRIDE_VERB:
                    stored["_front_desk_current"] = self._bound_primary_fd_tx(conn, *front_desk) is not None
                return stored
            finally:
                conn.rollback()
        return await self.store.submit(op)

    async def _mutation_replay(
        self, msg: dict[str, Any], *, phase: str, surface: str,
        actor_kind: str, actor_id: str, verb: str | None = None,
    ) -> dict[str, Any] | None:
        request_id = _valid_uuid(msg.get("request_id"))
        stored = await self._get_receipt(request_id, phase)
        if stored is None:
            return None
        self._check_receipt(
            stored, surface=surface, verb=verb or str(msg.get("type") or ""),
            actor_kind=actor_kind, actor_id=actor_id, payload_sha=_payload_sha(msg),
        )
        result = _decode(stored.get("result_json"), {})
        return _public_schedule_run_result(result) if stored.get("verb") == "schedule.run" else result

    @staticmethod
    def _check_receipt(
        stored: dict[str, Any], *, surface: str, verb: str, actor_kind: str,
        actor_id: str, payload_sha: str,
    ) -> None:
        expected = (surface, verb, actor_kind, actor_id, payload_sha)
        current = tuple(stored.get(key) for key in (
            "surface", "verb", "actor_kind", "actor_id", "canonical_payload_sha256",
        ))
        if current != expected:
            raise VerbError("request_phase_conflict", "request_id/phase is bound to different operation fields")

    @classmethod
    def _replay_receipt_tx(cls, conn, msg, *, kind, actor, phase="row_committed"):
        existing = _row(conn.execute(
            "SELECT * FROM v2_operation_receipts WHERE request_id=? AND phase=?",
            (msg["request_id"], phase),
        ).fetchone())
        if existing is None:
            return None
        cls._check_receipt(existing, surface="schedule", verb=msg["type"], actor_kind=kind,
                           actor_id=actor, payload_sha=_payload_sha(msg))
        return _decode(existing["result_json"], {})

    @staticmethod
    def _insert_receipt_tx(
        conn: sqlite3.Connection, *, request_id: str, phase: str, surface: str,
        verb: str, actor_kind: str, actor_id: str, payload_sha: str,
        target_id: str | None, measured: dict[str, Any], result: dict[str, Any],
        measured_at: str,
    ) -> dict[str, Any]:
        existing = _row(conn.execute(
            "SELECT * FROM v2_operation_receipts WHERE request_id=? AND phase=?",
            (request_id, phase),
        ).fetchone())
        if existing is not None:
            WindowSchedule._check_receipt(
                existing, surface=surface, verb=verb, actor_kind=actor_kind,
                actor_id=actor_id, payload_sha=payload_sha,
            )
            return existing
        retain_until = (
            datetime.now(timezone.utc) + timedelta(days=RECEIPT_RETENTION_DAYS)
        ).isoformat(timespec="microseconds").replace("+00:00", "Z")
        rid = receipt_id(request_id, phase)
        conn.execute(
            "INSERT INTO v2_operation_receipts "
            "(receipt_id,request_id,phase,surface,verb,actor_kind,actor_id,canonical_payload_sha256,"
            "target_id,measured_state_json,result_json,measured_at,retain_until) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, request_id, phase, surface, verb, actor_kind, actor_id, payload_sha,
             target_id, _compact(measured), _compact(result), measured_at, retain_until),
        )
        return _row(conn.execute("SELECT * FROM v2_operation_receipts WHERE receipt_id=?", (rid,)).fetchone()) or {}

    @staticmethod
    def _pin_schedule_receipts_tx(
        conn: sqlite3.Connection, schedule_id: str, terminal_at: str,
    ) -> str:
        parsed = datetime.fromisoformat(terminal_at.replace("Z", "+00:00"))
        retain_until = (
            parsed.astimezone(timezone.utc) + timedelta(days=RECEIPT_RETENTION_DAYS)
        ).isoformat(timespec="microseconds").replace("+00:00", "Z")
        conn.execute(
            "UPDATE v2_operation_receipts SET retain_until=? "
            "WHERE surface='schedule' AND target_id=?",
            (retain_until, schedule_id),
        )
        return retain_until

    async def _receipt_read(self, msg: dict[str, Any], surface: str) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        operation_id = str(msg.get("operation_request_id") or msg.get("target_request_id") or "").strip()
        phase = str(msg.get("phase") or "").strip()
        if not operation_id or not phase:
            raise VerbError("invalid_request", "operation_request_id and phase are required")
        stored = await self._get_receipt(operation_id, phase, front_desk=(msg, actor) if kind == "seat" else None)
        if stored is None:
            raise VerbError("not_found", "receipt not found")
        front_desk_current = stored.pop("_front_desk_current", False)
        if stored.get("surface") != surface:
            raise VerbError("not_found", "receipt not found")
        if stored.get("verb") == FD_OVERRIDE_VERB:
            # Readable by the operator, a nexus and whoever is the bound primary FD now.
            visible = kind in {"operator", "nexus"} or front_desk_current
        elif phase in {"routing_update", "routing_run"}:
            visible = kind in {"operator", "nexus"} or (
                actor == stored.get("actor_id") and kind == stored.get("actor_kind"))
        else:
            target_id = str(stored.get("target_id") or "")
            target = await self._schedule_target(target_id)
            visible = not await self._schedule_hidden(msg, target, kind, actor)
        if not visible:
            raise VerbError("not_found", "receipt not found")
        phase_result = _decode(stored.get("result_json"), {})
        if stored.get("verb") == "schedule.run":
            phase_result = _public_schedule_run_result(phase_result)
            stored["result_json"] = _compact(phase_result)
        return {
            "type": "schedule.receipt.ok",
            "receipt": {
                **stored,
                "measured_state": _decode(stored.get("measured_state_json"), {}),
                "phase_result": phase_result,
            },
        }

    async def schedule_receipt(self, msg: dict[str, Any]) -> dict[str, Any]:
        return await self._receipt_read(msg, "schedule")

    def _explicit_recovery_selection(self, requested, binding) -> list[str]:
        composite = getattr(getattr(self.sessions, "assistant", None), "front_desk", None)
        configured = composite.env_config.rebind_authorized_spec_ids if composite else frozenset()
        if not normalize_spec_ids(requested):
            return []
        # Admission resolved exactly this explicit selection from one identity
        # snapshot. Its binding already contains canonical document IDs, including
        # proved folder aliases; comparing their original spellings loses proof.
        # Callers keep owner fallback empty here, and omitted recurring edits reuse
        # the prior receipt subset rather than treating merged template IDs as explicit.
        return [sid for sid in binding.get("qualified_spec_ids", []) if sid in configured]

    @staticmethod
    def _recovery_measurement(row, subset, *, owner_generation=None):
        return {"configured_recovery_explicit_spec_ids": subset,
                "configured_recovery_template_sha256": _recovery_template_digest(row),
                "owner_session_generation": owner_generation}

    @staticmethod
    def _proved_recovery_subset_tx(conn, receipt, row, *, verbs, digest=None):
        """Missing, expired or mismatched proof leaves ordinary scheduling intact.

        ``digest`` replaces the row's template digest when an override chain
        proves which earlier template this receipt admitted.
        """
        if (not receipt or receipt.get("surface") != "schedule" or receipt.get("phase") != "row_committed"
                or receipt.get("verb") not in verbs or str(receipt.get("retain_until") or "") <= _now()
                or receipt.get("target_id") != row.get("schedule_id", row.get("recurring_id"))
                or (row.get("schedule_id") and receipt.get("request_id") != row.get("request_id"))):
            return []
        measured = _decode(receipt.get("measured_state_json"), {})
        if not isinstance(measured, dict) or measured.get("configured_recovery_template_sha256") != (
                _recovery_template_digest(row) if digest is None else digest):
            return []
        subset = measured.get("configured_recovery_explicit_spec_ids")
        if (not isinstance(subset, list) or not all(isinstance(s, str) for s in subset)
                or not set(subset) <= set(_decode(row.get("owner_spec_ids_json"), []))):
            return []
        if receipt.get("actor_kind") == "seat":
            actor = str(receipt.get("actor_id") or "")
            if actor != (row.get("owner_stream_id") or row.get("created_by_stream_id")) or ":" not in actor:
                return []
            generation = conn.execute("SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?",
                                      actor.split(":", 1)).fetchone()
            if not generation or not measured.get("owner_session_generation") or generation[0] != measured["owner_session_generation"]:
                return []
        elif receipt.get("actor_kind") != "service":
            return []
        elif row.get("owner_service_actor") and receipt.get("actor_id") != row["owner_service_actor"]:
            return []
        if receipt.get("verb") == "schedule.recurring.materialise":
            recurring_id = measured.get("recurring_id")
            try:
                rule_id = uuid.UUID(str(recurring_id))
            except (ValueError, TypeError):
                return []
            if row.get("request_id") not in {
                str(uuid.uuid5(rule_id, str(row.get("fires_at_utc")))),
                str(uuid.uuid5(rule_id, "manual:" + str(row.get("fires_at_utc")))),
            }:
                return []
            owner = measured.get("configured_recovery_owner_stream_id")
            if owner:
                if owner != row.get("created_by_stream_id") or ":" not in owner:
                    return []
                generation = conn.execute("SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?",
                                          owner.split(":", 1)).fetchone()
                if not generation or generation[0] != measured.get("owner_session_generation"):
                    return []
        return subset

    @staticmethod
    def _recurring_receipts_tx(conn, recurring_id):
        """A rule's committed template receipts, newest first, read in bounded batches."""
        before = None
        while True:
            rows = conn.execute(
                "SELECT rowid AS receipt_seq,* FROM v2_operation_receipts WHERE target_id=? "
                "AND phase='row_committed' AND verb IN (?,?,?) AND (? IS NULL OR rowid<?) "
                "ORDER BY rowid DESC LIMIT ?",
                (recurring_id, *sorted(RECURRING_PROOF_VERBS), FD_OVERRIDE_VERB, before, before,
                 RECOVERY_LINK_BATCH),
            ).fetchall()
            if not rows:
                return
            yield from (dict(row) for row in rows)
            before = rows[-1]["receipt_seq"]

    @staticmethod
    def _template_link(receipt):
        """Create, update and applied override switches prove templates; pauses and no-ops never do."""
        if receipt["verb"] in RECURRING_PROOF_VERBS:
            return True
        measured = _decode(receipt.get("measured_state_json"), {})
        return (receipt["verb"] == FD_OVERRIDE_VERB and isinstance(measured, dict)
                and measured.get("action") == "set" and measured.get("outcome") == "applied")

    @staticmethod
    def _recurring_recovery_subset_tx(conn, row):
        """The explicit subset proved for this template; override switches chain back to their root.

        Each switch cites the proof it replaced. The walk only moves to strictly
        earlier retained receipts, so it ends at a create/update root or fails
        closed; the subset can only narrow and the FD is never the creator.
        """
        receipts = WindowSchedule._recurring_receipts_tx(conn, row["recurring_id"])
        link = next((receipt for receipt in receipts if WindowSchedule._template_link(receipt)), None)
        digest, subset, seen = _recovery_template_digest(row), None, set()
        while link is not None and link["verb"] == FD_OVERRIDE_VERB:
            measured = _decode(link.get("measured_state_json"), {})
            if not isinstance(measured, dict):
                return []
            recorded = measured.get("configured_recovery_explicit_spec_ids")
            if (link["request_id"] in seen or str(link.get("retain_until") or "") <= _now()
                    or measured.get("configured_recovery_template_sha256") != digest
                    or not isinstance(recorded, list) or not all(isinstance(s, str) for s in recorded)
                    or not SHA256_RE.match(str(measured.get("prior_template_sha256") or ""))
                    or not isinstance(measured.get("prior_proof_request_id"), str)):
                return []
            seen.add(link["request_id"])
            subset = set(recorded) if subset is None else subset & set(recorded)
            cited, digest = measured.get("prior_proof_request_id"), measured["prior_template_sha256"]
            link = next((receipt for receipt in receipts if cited and receipt["request_id"] == cited), None)
            if link is None or not WindowSchedule._template_link(link):
                return []
        proved = WindowSchedule._proved_recovery_subset_tx(
            conn, link, row, verbs=RECURRING_PROOF_VERBS, digest=None if subset is None else digest)
        if subset is None:
            return proved
        owner = set(_decode(row.get("owner_spec_ids_json"), []))
        return [spec_id for spec_id in proved if spec_id in subset and spec_id in owner]

    async def schedule_insert(self, msg: dict[str, Any]) -> dict[str, Any]:
        # Objective resolution is lineage-aware and needs the parent, computed below.
        request_id = _valid_uuid(msg.get("request_id"))
        kind, actor, seat = await self._actor(msg)
        _refuse_without_connectors(msg, seat)
        auth = msg.get("_auth_context") or {}
        owner_generation = str(auth.get("session_generation") or "")
        if kind != "seat" or owner_generation != str((seat or {}).get("session_generation") or ""):
            owner_generation = ""
        if msg.get("agent_orch_attestation") is not None:
            raise VerbError("unsupported_configuration", "installation attestations are unsupported")
        if msg.get("initial_prompt_blob_sha"):
            raise VerbError("unsupported_configuration", "use an inline prompt")
        if kind not in {"seat", "service"}:
            raise VerbError("not_authorized", "schedule owner must be a seat or service actor")
        # A blank guard field is a guarded request that fails validation, never unguarded.
        guarded = any(msg.get(field) is not None for field in _GUARD_FIELDS)
        if guarded and self.question_guard is None:
            raise VerbError("question_guard_unsupported", "this daemon cannot hold a start on a question")
        if guarded and (kind != "seat" or not msg.get("question_id")):
            raise VerbError("question_guard_invalid", "a seat binds a start to one of its own questions")
        handoff = bool(msg.get("handoff") or msg.get("handoff_from_stream_id"))
        if not handoff:
            if msg.get("resume_session_id") is not None or msg.get("resume") is not None:
                raise VerbError("resume_not_schedulable", "resume cannot be scheduled")
            if msg.get("confirm_model_change"):
                raise VerbError("handoff_only_flag", "confirm_model_change applies only to handoff")
            if "idempotency_key" in msg:
                raise VerbError(
                    "idempotency_key_not_schedulable",
                    "schedule dispatch identity is generation-owned",
                )
        if "self_close_on_completion" in msg and msg["self_close_on_completion"] is not False and not (
            handoff or msg.get("parent_stream_id")
        ):
            raise VerbError(
                "self_close_requires_parent",
                "self_close_on_completion requires parent lineage",
            )
        for lineage_field in ("handoff_from_stream_id", "created_by_stream_id"):
            lineage_owner = str(msg.get(lineage_field) or "").strip()
            if lineage_owner and lineage_owner != actor:
                raise VerbError("not_authorized", "schedule lineage is not owner-authorized")
        if kind == "seat" and str(msg.get("created_by_stream_id") or actor) != actor:
            raise VerbError("not_authorized", "schedule creator does not match token owner")
        parent_stream_id = str(msg.get("parent_stream_id") or "").strip() or None
        if parent_stream_id is not None and await self._session(parent_stream_id) is None:
            raise VerbError("parent_not_found", "scheduled parent must exist at create")
        # Resolve an objective before storing the schedule.
        objective, objective_source, error = resolve_objective(
            msg.get("objective"), objective_supported=msg.get("objective_supported"),
            parent_stream_id=parent_stream_id,
            brief=str(msg.get("initial_prompt") or ""), title=msg.get("title"),
        )
        if error:
            raise VerbError(error, error)
        msg = {**msg, "objective": objective, "objective_source": objective_source}
        for field in ("reparent_children", "self_close_on_completion", "no_watch"):
            if field in msg and not isinstance(msg.get(field), bool):
                raise VerbError("invalid_request", f"{field} must be boolean when specified")
        replay = await self._mutation_replay(
            msg, phase="row_committed", surface="schedule", actor_kind=kind, actor_id=actor,
        )
        if replay is not None:
            return replay
        start_thread = await self._start_thread(msg)
        routing_schedule.validate_request(msg)
        guard_template = (await self.question_guard.prepare_binding(
            msg, actor=actor, generation=str(auth.get("session_generation") or ""))
            if guarded else None)
        owner_spec_ids = [
            str(value) for value in (seat or {}).get("qualified_spec_ids") or []
            if str(value)
        ]
        requested_spec_ids = list(msg.get("spec_ids") or ([msg["spec_id"]] if msg.get("spec_id") else []))
        admission_spec_ids = requested_spec_ids or owner_spec_ids
        if not admission_spec_ids:
            raise VerbError("not_authorized", "schedule owner must be spec-bound with provenance")
        link_refusal = getattr(self.spawnctl, "_work_link_refusal", None)
        if kind == "seat" and not handoff and link_refusal is not None:
            # R4: a scheduled new commission is checked here, at insert; the fire never refuses.
            # The assignment leads the stored ids, so the fire binds it instead of a portfolio tag.
            assignment = requested_spec_ids[0] if requested_spec_ids else effective_assignment(seat)
            refusal = await link_refusal(
                {**msg, "parent_stream_id": msg.get("parent_stream_id") or actor},
                _insert_binding(assignment, explicit=bool(requested_spec_ids)))
            if refusal is not None:
                raise refusal
            canonical = normalize_spec_ids(spec_id=assignment)[0]
            admission_spec_ids = [assignment, *[value for value in admission_spec_ids
                                                if normalize_spec_ids(spec_id=value) != [canonical]]]
        fires_at = _parse_time(msg.get("fires_at_utc"))
        requested_provider = str(
            (msg.get("requested_provider") if "requested_provider" in msg else msg.get("provider")) or ""
        ).strip()
        requested_model = str(
            (msg.get("requested_model") if "requested_model" in msg else msg.get("model")) or ""
        ).strip()
        requested_effort = str(
            (msg.get("requested_effort") if "requested_effort" in msg else msg.get("effort")) or ""
        ).strip()
        prompt_text = msg.get("initial_prompt")
        prompt_blob = str(msg.get("initial_prompt_blob_sha") or "").strip() or None
        if prompt_text is not None and prompt_blob is not None:
            raise VerbError("invalid_request", "prompt inline/blob are mutually exclusive")
        prompt_b64 = None
        prompt_sha = prompt_blob
        if prompt_text is not None:
            raw = str(prompt_text).encode("utf-8")
            prompt_b64 = base64.b64encode(raw).decode("ascii")
            prompt_sha = hashlib.sha256(raw).hexdigest()
        timestamp = _now()
        attestation_json = None
        raw_target_sha = msg.get("target_sha")
        if raw_target_sha is None:
            target_sha = None
        elif not isinstance(raw_target_sha, str):
            raise VerbError("invalid_request", "target_sha must be a full 40-hex Git SHA")
        else:
            target_sha = raw_target_sha.strip()
            if not target_sha:
                target_sha = None
            elif TARGET_SHA_RE.fullmatch(target_sha) is None:
                raise VerbError("invalid_request", "target_sha must be a full 40-hex Git SHA")
        digest = _payload_sha(msg)
        schedule_id = f"sched-{uuid.uuid4().hex}"
        verb = "schedule.insert"
        # The guard holds the fire, not the admission: a waiting start is admitted now.
        admission_msg = {key: value for key, value in msg.items() if key not in _GUARD_FIELDS}
        admission_msg.update({
            "host": str(msg.get("target_host") or self.local_host),
            "spec_ids": admission_spec_ids,
            "target_sha": target_sha,
        })
        # A fresh V2 request already carries the resolved tuple for validate_v2.
        # Its nullable requested fields describe only what the caller specified.
        if "routing" not in msg and (msg.get("schema") is None or msg.get("handoff")):
            admission_msg.update(provider=requested_provider or msg.get("provider"),
                                 model=requested_model or None, effort=requested_effort or None)
        if guard_template is not None:
            # A used or closed question is refused before admission contacts the
            # target; an unknown target is still refused first
            # (spec_pentacle__question_guard_before_reachability_probe_2026_12).
            known = getattr(self.spawnctl, "require_known_host", None)
            if known is not None:
                known(str(admission_msg["host"]).strip(), self.local_host, "schedule.insert")
            refusal = await self.question_guard.bind_refusal(guard_template)
            if refusal is not None:
                # An identical insert may have bound the question meanwhile.
                replay = await self._mutation_replay(
                    msg, phase="row_committed", surface="schedule", actor_kind=kind, actor_id=actor,
                )
                if replay is not None:
                    return replay
                raise refusal
        admission = await self.spawnctl.admit_schedule(
            admission_msg, self.local_host, admission_name=f"schedule-{schedule_id[-12:]}",
        )
        routing = routing_schedule.admitted_template(msg, admission, kind=kind, actor=actor, seat=seat)
        binding = admission.get("spec_binding")
        if not isinstance(binding, dict):
            raise VerbError("not_authorized", "schedule admission returned no canonical spec binding")
        spec_ids = [
            str(value) for value in binding.get("qualified_spec_ids") or []
            if str(value)
        ]
        canonical_provenance = binding.get("spec_binding_provenance")
        provenance = [
            dict(entry) for entry in canonical_provenance
            if isinstance(entry, dict) and str(entry.get("spec_id") or "") in spec_ids
        ] if isinstance(canonical_provenance, list) else []
        provenance_ids = [str(entry.get("spec_id") or "") for entry in provenance]
        if (
            not spec_ids
            or len(set(spec_ids)) != len(spec_ids)
            or len(provenance) != len(spec_ids)
            or set(provenance_ids) != set(spec_ids)
        ):
            raise VerbError(
                "not_authorized",
                "canonical schedule admission binding lacks complete spec provenance",
            )
        if kind == "seat" and any(spec_id not in owner_spec_ids for spec_id in spec_ids):
            raise VerbError(
                "not_authorized",
                "requested spec selection is outside the owner's qualified binding",
            )
        recovery_subset = self._explicit_recovery_selection(requested_spec_ids, binding)
        resolved_provider = str(admission.get("resolved_provider") or "").strip()
        resolved_model = str(admission.get("resolved_model") or "").strip()
        resolved_effort = str(admission.get("resolved_effort") or "").strip()
        account_owner = await self._account_owner(msg) if "account" in admission else None
        if not all((resolved_provider, resolved_model, resolved_effort)):
            raise VerbError("invalid_request", "scheduled spawn resolution is incomplete")

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._replay_receipt_tx(conn, msg, kind=kind, actor=actor)
                if existing is not None:
                    conn.rollback()
                    return existing
                prior = _row(conn.execute("SELECT * FROM v2_schedules WHERE request_id=?", (request_id,)).fetchone())
                if prior is None:
                    conn.execute(
                        "INSERT INTO v2_schedules "
                        "(schedule_id,request_id,owner_stream_id,owner_service_actor,owner_spec_ids_json,"
                        "owner_spec_provenance_json,parent_stream_id,handoff_from_stream_id,created_by_stream_id,"
                        "target_host,role,phase,visibility,requested_provider,requested_model,requested_effort,"
                        "resolved_provider,resolved_model,resolved_effort,disposition_waived_reason,confirm_model_change,"
                        "fires_at_utc,state,generation,prompt_sha256,prompt_b64,prompt_blob_id,created_at,updated_at,"
                        "target_sha,attestation_json,reparent_children,self_close_on_completion,objective,objective_source,no_watch) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',1,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (schedule_id, request_id, actor if kind == "seat" else None,
                         actor if kind == "service" else None, _compact(spec_ids), _compact(provenance),
                         parent_stream_id, msg.get("handoff_from_stream_id"),
                         actor if kind == "seat" else msg.get("created_by_stream_id"),
                         str(admission.get("host") or self.local_host), admission.get("role"), msg.get("phase"),
                         msg.get("visibility"), requested_provider, requested_model, requested_effort,
                         resolved_provider, resolved_model, resolved_effort,
                         msg.get("disposition_waived_reason"), 1 if msg.get("confirm_model_change") else 0,
                         fires_at, prompt_sha, prompt_b64, prompt_blob, timestamp, timestamp,
                         target_sha, attestation_json,
                         None if "reparent_children" not in msg else int(bool(msg["reparent_children"])),
                         None if "self_close_on_completion" not in msg else int(bool(msg["self_close_on_completion"])),
                         msg["objective"], msg.get("objective_source"), int(bool(msg.get("no_watch")))),
                    )
                    conn.execute("UPDATE v2_schedules SET qa_spec_id=?,qa_surface=?,qa_cycle=?,qa_owner_generation=? WHERE schedule_id=?",
                        (msg.get("qa_spec_id"), msg.get("qa_surface"), msg.get("qa_cycle"),
                         admission.get("qa_owner_generation"), schedule_id))
                    conn.execute("UPDATE v2_schedules SET account=?,account_owner_json=? WHERE schedule_id=?",
                                 (admission.get("account"), account_owner, schedule_id))
                    if routing is not None:
                        routing_schedule.verify_template(conn, routing)
                        conn.execute("UPDATE v2_schedules SET routing_template_json=? WHERE schedule_id=?",
                                     (_compact(routing), schedule_id))
                    if start_thread is not None:
                        conn.execute("UPDATE v2_schedules SET start_thread_json=? WHERE schedule_id=?",
                                     (start_thread, schedule_id))
                    if guard_template is not None:
                        # Schedule and binding commit together or not at all. The row
                        # starts held on its question, so a poll has nothing to announce.
                        self.question_guard.bind_tx(
                            conn, question_guard.SCHEDULE_PREFIX + schedule_id, guard_template)
                        conn.execute("UPDATE v2_schedules SET last_error_code='question_pending' WHERE schedule_id=?",
                                     (schedule_id,))
                    prior = _row(conn.execute("SELECT * FROM v2_schedules WHERE schedule_id=?", (schedule_id,)).fetchone())
                result = {
                    "type": "schedule.insert.ok", "schedule": _project_schedule(prior),
                    "receipt_command": self._receipt_command("schedule", request_id, "row_committed"),
                }
                bound = question_guard._load(conn, question_guard.SCHEDULE_PREFIX + str(prior["schedule_id"]))
                if bound is not None:
                    result["schedule"]["question_guard"] = question_guard.QuestionGuard.public(bound)
                self._insert_receipt_tx(
                    conn, request_id=request_id, phase="row_committed", surface="schedule",
                    verb=verb, actor_kind=kind, actor_id=actor, payload_sha=digest,
                    target_id=str(prior["schedule_id"]), measured={"state": prior["state"], "generation": prior["generation"],
                        **self._recovery_measurement(prior, recovery_subset, owner_generation=owner_generation or None)},
                    result=result, measured_at=timestamp,
                )
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise
        result = await self.store.submit(op)
        await self._broadcast_schedule_lifecycle(
            "created", str(result["schedule"]["schedule_id"]),
        )
        return result

    async def _schedule_target(self, schedule_id: str) -> dict[str, Any]:
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return _row(conn.execute("SELECT * FROM v2_schedules WHERE schedule_id=?", (schedule_id,)).fetchone())
        row = await self.store.submit(op)
        if row is None:
            raise VerbError("not_found", "schedule not found")
        return row

    async def _schedule_hidden(self, msg: dict[str, Any], row: dict[str, Any], kind: str, actor: str) -> bool:
        return not self._schedule_visible(row, kind, actor) or _private_chat(row) is not None and (
            await self.store.read_feature(lambda conn: _private_refused(conn, row, msg)))

    @staticmethod
    def _schedule_visible(row: dict[str, Any], kind: str, actor: str) -> bool:
        return (
            kind in {"operator", "nexus"} or row.get("owner_stream_id") == actor
            or row.get("owner_service_actor") == actor
            # The creating seat of a recurring rule sees the occurrences it owns.
            or (row.get("owner_service_actor") == RECURRING_OWNER
                and row.get("created_by_stream_id") == actor)
        )

    async def schedule_list(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        state = str(msg.get("state") or "").strip()
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if state:
                return [dict(row) for row in conn.execute(
                    "SELECT * FROM v2_schedules WHERE state=? ORDER BY fires_at_utc,schedule_id", (state,)
                ).fetchall()]
            return [dict(row) for row in conn.execute(
                "SELECT * FROM v2_schedules ORDER BY fires_at_utc,schedule_id"
            ).fetchall()]
        rows = await self.store.submit(lambda conn: [row for row in op(conn) if not _private_refused(conn, row, msg)])
        return {"type": "schedule.list.ok", "schedules": [
            _project_schedule(row) for row in rows if self._schedule_visible(row, kind, actor)
        ]}

    async def schedule_get(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        row = await self._schedule_target(str(msg.get("schedule_id") or ""))
        if await self._schedule_hidden(msg, row, kind, actor):
            raise VerbError("not_found", "schedule not found")
        include_prompt = kind == "operator" or row.get("owner_stream_id") == actor or row.get("owner_service_actor") == actor
        schedule = _project_schedule(row, include_prompt=include_prompt)
        key = question_guard.SCHEDULE_PREFIX + str(row["schedule_id"])
        bound = await self.store.read_feature(lambda conn: question_guard._load(conn, key))
        if bound is not None:
            # Readback of the guard and its committed decision for the owner and operator.
            schedule["question_guard"] = question_guard.QuestionGuard.public(bound)
        return {"type": "schedule.get.ok", "schedule": schedule}

    async def _authorize_schedule_mutation(self, msg: dict[str, Any], row: dict[str, Any]) -> tuple[str, str]:
        kind, actor, _ = await self._actor(msg)
        if await self._schedule_hidden(msg, row, kind, actor):
            raise VerbError("not_found", "schedule not found")
        if row.get("owner_stream_id") and kind == "seat" and row.get("owner_stream_id") != actor:
            raise VerbError("not_found", "schedule not found")
        return kind, actor

    async def _schedule_mutation(
        self, msg: dict[str, Any], row: dict[str, Any], *, phase: str, kind: str,
        actor: str, update: str, values: tuple[Any, ...], result_type: str,
        expected_states: tuple[str, ...],
    ) -> dict[str, Any]:
        request_id = _valid_uuid(msg.get("request_id"))
        digest = _payload_sha(msg)
        timestamp = _now()
        verb = str(msg.get("type") or "")
        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = _row(conn.execute(
                    "SELECT * FROM v2_operation_receipts WHERE request_id=? AND phase=?", (request_id, phase)
                ).fetchone())
                if existing is not None:
                    self._check_receipt(existing, surface="schedule", verb=verb, actor_kind=kind,
                                        actor_id=actor, payload_sha=digest)
                    conn.rollback()
                    return _decode(existing["result_json"], {})
                placeholders = ",".join("?" for _ in expected_states)
                changed = conn.execute(
                    f"UPDATE v2_schedules SET {update} WHERE schedule_id=? AND generation=? "
                    f"AND state IN ({placeholders})",
                    (*values, row["schedule_id"], row["generation"], *expected_states),
                ).rowcount
                if changed != 1:
                    raise VerbError("invalid_transition", "schedule state/generation changed before commit")
                current = _row(conn.execute("SELECT * FROM v2_schedules WHERE schedule_id=?", (row["schedule_id"],)).fetchone()) or {}
                result = {
                    "type": result_type, "schedule": _project_schedule(current),
                    "receipt_command": self._receipt_command("schedule", request_id, phase),
                }
                self._insert_receipt_tx(
                    conn, request_id=request_id, phase=phase, surface="schedule", verb=verb,
                    actor_kind=kind, actor_id=actor, payload_sha=digest,
                    target_id=str(row["schedule_id"]), measured={"state": current["state"], "generation": current["generation"]},
                    result=result, measured_at=timestamp,
                )
                if current.get("state") in SCHEDULE_TERMINAL and current.get("terminal_at"):
                    self._pin_schedule_receipts_tx(
                        conn, str(row["schedule_id"]), str(current["terminal_at"]),
                    )
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise
        return await self.store.submit(op)

    async def schedule_cancel(self, msg: dict[str, Any]) -> dict[str, Any]:
        await self._actor(msg)
        row = await self._schedule_target(str(msg.get("schedule_id") or ""))
        kind, actor = await self._authorize_schedule_mutation(msg, row)
        replay = await self._mutation_replay(
            msg, phase="terminal", surface="schedule", actor_kind=kind, actor_id=actor,
        )
        if replay is not None:
            return replay
        if row.get("state") not in {"pending", "retry_pending"}:
            raise VerbError("invalid_transition", "cancel requires pending/retry_pending")
        timestamp = _now()
        result = await self._schedule_mutation(
            msg, row, phase="terminal", kind=kind, actor=actor,
            update="state='cancelled',terminal_at=?,updated_at=?", values=(timestamp, timestamp),
            result_type="schedule.cancel.ok",
            expected_states=("pending", "retry_pending"),
        )
        await self._broadcast_schedule_lifecycle(
            "cancelled", str(result["schedule"]["schedule_id"]),
        )
        return result

    async def schedule_reschedule(self, msg: dict[str, Any]) -> dict[str, Any]:
        await self._actor(msg)
        row = await self._schedule_target(str(msg.get("schedule_id") or ""))
        kind, actor = await self._authorize_schedule_mutation(msg, row)
        replay = await self._mutation_replay(
            msg, phase="row_committed", surface="schedule", actor_kind=kind, actor_id=actor,
        )
        if replay is not None:
            return replay
        pause = row.get("routing_pause_code")
        if row.get("state") != "pending" and not (pause and row.get("state") == "retry_pending"):
            raise VerbError("invalid_transition", "reschedule requires pending")
        start_thread = await self._start_thread(msg, row)
        fires_at = _parse_time(msg.get("fires_at_utc"))
        timestamp = _now()
        result = await self._schedule_mutation(
            msg, row, phase="row_committed", kind=kind, actor=actor,
            update="fires_at_utc=?,generation=generation+1,updated_at=?" + (
                ",state='pending',routing_pause_code=NULL,last_error_code=NULL" if pause else ""
            ) + (",start_thread_json=?" if start_thread else ""),
            values=(fires_at, timestamp, *([start_thread] if start_thread else [])),
            result_type="schedule.reschedule.ok",
            expected_states=(str(row["state"]),),
        )
        await self._broadcast_schedule_lifecycle(
            "rescheduled", str(result["schedule"]["schedule_id"]),
        )
        return result

    async def schedule_run(self, msg: dict[str, Any]) -> dict[str, Any]:
        await self._actor(msg)
        row = await self._schedule_target(str(msg.get("schedule_id") or ""))
        kind, actor = await self._authorize_schedule_mutation(msg, row)
        for phase in ("spawn_delivered", "terminal", "routing_paused"):
            replay = await self._mutation_replay(
                msg, phase=phase, surface="schedule", actor_kind=kind, actor_id=actor,
            )
            if replay is not None:
                return replay
        if row.get("state") not in {"pending", "retry_pending"}:
            raise VerbError("invalid_transition", "run requires pending/retry_pending")
        return await self._fire_schedule(
            str(row["schedule_id"]), operation_request_id=_valid_uuid(msg.get("request_id")),
            operation_msg=msg, operation_actor=(kind, actor),
        )

    def _classify_schedule_fire(
        self,
        schedule: dict[str, Any],
        persisted_evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Refuse legacy installation data without accessing external systems."""
        unsupported = (
            schedule.get("attestation_json") is not None
            or bool(schedule.get("prompt_blob_id"))
        )
        return {
            "stored_attestation": None,
            "oracle_error": "unsupported_configuration" if unsupported else None,
        }

    async def _fire_schedule(
        self, schedule_id: str, *, operation_request_id: str | None = None, defer_only=False,
        operation_msg: dict[str, Any] | None = None,
        operation_actor: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        timestamp = _now()
        operation_msg = operation_msg or {"type": "schedule.run", "request_id": operation_request_id or ""}
        digest = _payload_sha(operation_msg)

        def defer(conn, row, reasons, *, unwind=False, receipt_command=None):
            changed = row["last_error_code"] != hold_code(reasons)
            if changed or unwind:
                conn.execute("UPDATE v2_schedules SET state=?,last_error_code=?,updated_at=? WHERE schedule_id=?",
                             (pending_state, hold_code(reasons), timestamp, schedule_id))
            conn.commit()
            result = {"type": "schedule.run.deferred", "error_code": reasons[0], "reasons": reasons,
                      "schedule_id": schedule_id, "state": pending_state, "changed": changed}
            if receipt_command is not None:
                result["receipt_command"] = receipt_command
            return result

        async def announce(result):
            if not result.pop("changed"):
                return result
            await self._broadcast_schedule_lifecycle("deferred", schedule_id)
            try:
                current = await self._schedule_target(schedule_id)
                owner = current.get("owner_stream_id")
                if (owner and not current.get("owner_service_actor")
                        and current["state"] == result["state"]
                        and current.get("last_error_code") == hold_code(result["reasons"])):
                    waits = [text for prefix, text in (("work_lane_", "the lane is eligible"),
                                                       ("question_", "its question permits it"))
                             if any(reason.startswith(prefix) for reason in result["reasons"])]
                    remedy = (f'It will be reconsidered when {" and ".join(waits)}.'
                              if waits else "Review the saved routing and retry the schedule.")
                    await self.comms.tell({
                        "stream_id": owner, "from_stream_id": "daemon:scheduler",
                        "tell_id": "schedule-deferred-" + uuid.uuid4().hex,
                        "message": f'Schedule {schedule_id} remains pending ({", ".join(result["reasons"])}). '
                                   + remedy,
                    })
            except Exception:
                log.exception("deferred schedule owner notification failed for %s", schedule_id)
            return result

        pending_state = None

        def prepare(conn: sqlite3.Connection):
            nonlocal pending_state
            conn.execute("BEGIN IMMEDIATE")
            try:
                schedule = _row(conn.execute("SELECT * FROM v2_schedules WHERE schedule_id=?", (schedule_id,)).fetchone())
                if schedule is None:
                    raise VerbError("not_found", "schedule not found")
                if schedule["state"] not in {"pending", "retry_pending"}:
                    raise VerbError("invalid_transition", "schedule already claimed")
                if schedule.get("routing_pause_code") and operation_request_id is None:
                    conn.commit()
                    return {"changed": False}
                pending_state = schedule["state"]
                # Lane eligibility and the question's decision of record, read in this
                # transaction before any dispatch row or state change. Either defers.
                if reasons := schedule_holds(conn, schedule, held_specs(conn)):
                    return defer(conn, schedule, reasons)
                if defer_only:
                    # A hold cleared after selection. Use the next due budget.
                    conn.commit()
                    return {"changed": False}
                owner_kind = "service" if schedule.get("owner_service_actor") else "seat"
                owner_id = str(schedule.get("owner_service_actor") or schedule.get("owner_stream_id"))
                receipt_kind, receipt_actor = operation_actor or (owner_kind, owner_id)
                op_id = operation_request_id or str(schedule["request_id"])
                dispatch = _row(conn.execute(
                    "SELECT * FROM v2_schedule_dispatches WHERE schedule_id=? AND generation=?",
                    (schedule_id, schedule["generation"]),
                ).fetchone())
                if dispatch is None:
                    spawn_key = f"schedule:{schedule_id}:{schedule['generation']}"
                    spawn_request_id = f"schedule-spawn:{schedule_id}:{schedule['generation']}"
                    conn.execute(
                        "INSERT INTO v2_schedule_dispatches "
                        "(schedule_id,generation,spawn_key,phase,spawn_request_id,prepared_at,evidence_json) "
                        "VALUES (?,? ,?,'prepared',?,?, '{}')",
                        (schedule_id, schedule["generation"], spawn_key, spawn_request_id, timestamp),
                    )
                    dispatch = _row(conn.execute(
                        "SELECT * FROM v2_schedule_dispatches WHERE schedule_id=? AND generation=?",
                        (schedule_id, schedule["generation"]),
                    ).fetchone())
                elif dispatch["phase"] != "prepared":
                    raise VerbError("invalid_transition", "generation dispatch is already claimed")
                dispatch["enrolled"] = self._enrolled_tx(conn, schedule_id)
                conn.execute("UPDATE v2_schedules SET state='firing',updated_at=? WHERE schedule_id=?", (timestamp, schedule_id))
                conn.commit()
                schedule["state"] = "firing"
                return schedule, dispatch or {}, op_id, receipt_kind, receipt_actor
            except Exception:
                conn.rollback()
                raise

        prepared = await self.store.submit(prepare)
        if isinstance(prepared, dict):
            return await announce(prepared)
        schedule, dispatch, op_id, receipt_kind, receipt_actor = prepared
        await self._broadcast_schedule_lifecycle("firing", schedule_id)
        claimed_at = _now()
        def claim(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute(
                    "UPDATE v2_schedule_dispatches SET phase='dispatch_claimed',claimed_at=? "
                    "WHERE schedule_id=? AND generation=? AND phase='prepared'",
                    (claimed_at, schedule_id, schedule["generation"]),
                ).rowcount
                if changed != 1:
                    raise VerbError("invalid_transition", "dispatch claim lost")
                self._insert_receipt_tx(
                    conn, request_id=op_id, phase="dispatch_claimed", surface="schedule",
                    verb="schedule.run", actor_kind=receipt_kind, actor_id=receipt_actor, payload_sha=digest,
                    target_id=schedule_id, measured={"state": "firing", "dispatch_phase": "dispatch_claimed"},
                    result={"type": "schedule.dispatch_claimed", "schedule_id": schedule_id}, measured_at=claimed_at,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        await self.store.submit(claim)
        classification = self._classify_schedule_fire(schedule)
        oracle_error = classification["oracle_error"]
        prompt = None
        if oracle_error is None and schedule.get("prompt_b64"):
            try:
                prompt = base64.b64decode(str(schedule["prompt_b64"]), validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                oracle_error = "invalid_prompt"
        # Retain the admitting generation rather than resolving today's owner.
        # Protected handoffs without that binding fail before dispatch.
        admission_receipt = await self._get_receipt(schedule["request_id"], "row_committed")
        measured_admission = _decode((admission_receipt or {}).get("measured_state_json"), {})
        recovery_subset = await self.store.submit(lambda conn: self._proved_recovery_subset_tx(
            conn, admission_receipt, schedule, verbs={"schedule.insert", "schedule.recurring.materialise"}))
        owner_generation = None
        if (admission_receipt and admission_receipt["surface"] == "schedule"
                and admission_receipt["verb"] == "schedule.insert"
                and admission_receipt["actor_kind"] == "seat"
                and admission_receipt["target_id"] == schedule_id):
            original_generation = measured_admission.get("owner_session_generation") if isinstance(measured_admission, dict) else None
            effective_owner, effective_generation = await self.store.transfer_successor(admission_receipt['actor_id'], original_generation)
            if effective_owner == schedule.get('owner_stream_id'):
                owner_generation = effective_generation
        source_id = str(schedule.get("handoff_from_stream_id") or "")
        if schedule.get("account") is not None:
            if _decode(schedule.get("account_owner_json"), {}).get("kind") == "front_desk":
                owner_current = await self.store.submit(self._front_desk_owner_current_tx)
            else:
                owner_current = await self._account_owner_current(schedule)
            if not owner_current:
                oracle_error = "stale_owner_generation"
        policy = getattr(self.sessions, "assistant", None)
        source = (await self.store.fetch_session(*source_id.split(":", 1))
                  if policy and ":" in source_id else None)
        if (source_id and policy and (policy.protects(source)
                or (policy.role and schedule.get("role") == policy.role))):
            if (not owner_generation or source_id != schedule.get("owner_stream_id")
                    or not source or source.get("status") != "open"
                    or source.get("session_generation") != owner_generation):
                oracle_error = "stale_owner_generation"
        saved_routing = routing_schedule.template(schedule)
        if saved_routing is not None and oracle_error == "stale_owner_generation":
            oracle_error = "model_routing_schedule_owner_stale"
        routing_owner = saved_routing["owner"] if saved_routing is not None else None
        if routing_owner is not None and routing_owner["kind"] == "seat":
            owner_generation = routing_owner["session_generation"]
        owner_stream_id = (routing_owner.get("stream_id") if routing_owner is not None
                           else schedule.get("owner_stream_id"))
        spawn_msg = {
            # The durable schedule was owner-authorized at admission; this
            # internal identity is never accepted from a client payload.
            "_auth_context": {
                "service_authenticated": True, "service_actor": "daemon:scheduler",
                "token_verified": bool(owner_stream_id),
                "stream_id": owner_stream_id,
                "session_generation": owner_generation,
                "configured_recovery_explicit_spec_ids": recovery_subset,
            },
            "type": "spawn", "request_id": dispatch["spawn_request_id"],
            "idempotency_key": dispatch["spawn_key"], "host": schedule["target_host"],
            "account": schedule.get("account"),
            "role": schedule.get("role"),
            "phase": schedule.get("phase"), "visibility": schedule.get("visibility"),
            "objective": schedule.get("objective"),
            "objective_source": schedule.get("objective_source"),
            "parent_stream_id": schedule.get("parent_stream_id"),
            "no_watch": bool(schedule.get("no_watch")),
            "handoff_from_stream_id": schedule.get("handoff_from_stream_id"),
            "handoff": bool(schedule.get("handoff_from_stream_id")),
            "spec_ids": _decode(schedule.get("owner_spec_ids_json"), []),
            "initial_prompt": prompt,
            "confirm_model_change": bool(schedule.get("confirm_model_change")),
            "disposition_waived_reason": schedule.get("disposition_waived_reason"),
            "reparent_children": (
                None if schedule.get("reparent_children") is None
                else bool(schedule.get("reparent_children"))
            ),
            "self_close_on_completion": (
                None if schedule.get("self_close_on_completion") is None
                else bool(schedule.get("self_close_on_completion"))
            ),
            "qa_spec_id": schedule.get("qa_spec_id"),
            "qa_surface": schedule.get("qa_surface"),
            "qa_cycle": schedule.get("qa_cycle"),
            "_qa_owner_generation": schedule.get("qa_owner_generation"),
            "target_sha": schedule.get("target_sha"),
        }
        if saved_routing is not None:
            spawn_msg["routing"] = saved_routing["intent"]
        else:
            spawn_msg.update(provider=schedule["resolved_provider"], model=schedule["resolved_model"],
                             effort=schedule["resolved_effort"])
        if schedule.get("start_thread_json"):
            spawn_msg["_start_thread"] = json.loads(schedule["start_thread_json"])
        spawn_msg = {key: value for key, value in spawn_msg.items() if value is not None}
        if not oracle_error and self.reviews_ready and schedule.get("owner_service_actor") == RECURRING_OWNER:
            oracle_error = await self.store.submit(lambda c: reviews.dispatch_error(c, schedule, _now()))
        if oracle_error is not None:
            response = {
                "type": "spawn.error",
                "error_code": oracle_error,
            }
        else:
            try:
                # Keep the dispatch claim and key. Only a local check that explicitly
                # made no commitment can get a second attempt in this firing pass.
                for attempt in range(2):
                    if saved_routing is not None:
                        await self.store.read_feature(lambda conn: routing_schedule.schedule_dispatch(
                            conn, spawn_msg, schedule["target_host"], recheck=True))
                    gate = getattr(self.spawnctl, "thread_gate", None) if spawn_msg.get("handoff") else None
                    if gate and (response := await gate.planned(spawn_msg)):
                        break
                    try:
                        response = await self.spawnctl.spawn(spawn_msg, self.local_host)
                        break
                    except VerbError as busy:
                        if (attempt or schedule.get("owner_service_actor") == RECURRING_OWNER
                                or busy.code != "account_pool_busy" or busy.extra.get("retryable") is not True
                                or busy.extra.get("action_committed") is not False):
                            raise
                        if await self.store.read_feature(lambda c: schedule_holds(c, schedule, held_specs(c))):
                            raise
                        if schedule.get("account") is not None:
                            if _decode(schedule.get("account_owner_json"), {}).get("kind") == "front_desk":
                                owner_current = await self.store.submit(self._front_desk_owner_current_tx)
                            else:
                                owner_current = await self._account_owner_current(schedule)
                            if not owner_current:
                                raise VerbError("stale_owner_generation") from None
            except VerbError as exc:
                response = {"type": "spawn.error", "error_code": exc.code, **getattr(exc, "extra", {})}
                if spawn_msg.get("provider") == "cursor" and exc.code in REFUSALS:
                    # A Cursor refusal keeps its sentence on the fired receipt.
                    response["error"] = str(exc)
            except Exception as exc:  # after claim: absence is unproved
                response = {"type": "spawn.error", "error_code": type(exc).__name__}
        transmitted_at = _now()
        child = str(response.get("stream_id") or (response.get("session") or {}).get("stream_id") or "")
        prompt_receipt = response.get("initial_prompt_delivery") if isinstance(response.get("initial_prompt_delivery"), dict) else {}
        prompt_status = str(prompt_receipt.get("delivery_status") or prompt_receipt.get("state") or "")
        prompt_required = bool(schedule.get("prompt_sha256"))
        delivered = response.get("type") == "spawn.ok" and bool(child) and (
            prompt_status == "delivered" if prompt_required else prompt_status in {"", "not_requested", "delivered"}
        ) or response.get("type") == "thread.replace.ok"  # The operation is stored and goes on by itself.
        reply_delivered = delivered
        admitted: list[str] | None = [] if oracle_error is not None else None
        if oracle_error is None:
            try:
                admitted = await self.store.admitted_session_names_for_key(
                    str(schedule["target_host"]), str(dispatch["spawn_key"]),
                )
            except Exception:  # verification failure is uncertainty, never absence
                admitted = None
        durable_outcome = None
        failure_reason = None
        if oracle_error is None and not delivered:
            try:
                durable_outcome = await self.store.get_spawn_outcome_by_request_id(
                    str(dispatch["spawn_request_id"]), host=str(schedule["target_host"]),
                )
            except Exception:  # verification failure is uncertainty, never proof
                durable_outcome = None
            proof = self._prove_start(durable_outcome, admitted, schedule, dispatch)
            if proof and proof["state"] == "fired":
                child, prompt_status = proof["child"], proof["prompt_status"]
                delivered = True
            elif proof:
                failure_reason = proof["reason"]
        response["delivery_proof"] = (
            "spawn_reply" if reply_delivered
            else "durable_spawn_outcome" if delivered
            else "unproved"
        )
        if durable_outcome is not None:
            response["measured_spawn_outcome"] = durable_outcome
        response["measured_admitted_sessions"] = admitted
        durable_rejection = response.get("type") == "spawn.error" and admitted == []
        error_code = None if delivered else failure_reason or str(
            response.get("error_code") or response.get("error") or "delivery_unproved")
        routing_pause = durable_rejection and bool(error_code and error_code.startswith(("model_routing_", "routing_")))
        recurring = schedule.get("owner_service_actor") == RECURRING_OWNER
        if durable_rejection and (error_code in {"work_lane_closed", "work_lane_parked"}
                                  or (routing_pause and not recurring)):
            # No launch was admitted. Revert only this generation's claim.
            def unwind(conn):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    deleted = conn.execute("DELETE FROM v2_schedule_dispatches WHERE schedule_id=? "
                                           "AND generation=? AND phase='dispatch_claimed'",
                                           (schedule_id, schedule["generation"]))
                    if deleted.rowcount != 1:
                        raise VerbError("invalid_transition", "dispatch claim lost")
                    conn.execute("DELETE FROM v2_operation_receipts WHERE request_id=? AND target_id=? "
                                 "AND phase='dispatch_claimed'", (op_id, schedule_id))
                    receipt_command = None
                    if routing_pause:
                        conn.execute("UPDATE v2_schedules SET routing_pause_code=? WHERE schedule_id=?",
                                     (error_code, schedule_id))
                        if operation_request_id is not None:
                            receipt_command = self._receipt_command("schedule", op_id, "routing_paused")
                            self._insert_receipt_tx(
                                conn, request_id=op_id, phase="routing_paused", surface="schedule",
                                verb="schedule.run", actor_kind=receipt_kind, actor_id=receipt_actor,
                                payload_sha=digest, target_id=schedule_id, measured_at=transmitted_at,
                                measured={"state": pending_state, "routing_pause_code": error_code},
                                result={"type": "schedule.run.deferred", "error_code": error_code,
                                        "reasons": [error_code], "schedule_id": schedule_id,
                                        "state": pending_state, "receipt_command": receipt_command},
                            )
                    return defer(conn, schedule, [error_code], unwind=True, receipt_command=receipt_command)
                except BaseException:
                    conn.rollback()
                    raise
            return await announce(await self.store.submit(unwind))
        final_state = "fired" if delivered else (
            "failed" if durable_rejection or failure_reason else "indeterminate")
        dispatch_phase = "spawn_delivered" if delivered else final_state
        terminal_at = _now()
        def finish(conn: sqlite3.Connection) -> tuple[dict[str, Any], str | None, str | None] | None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                held = conn.execute(
                    "UPDATE v2_schedule_dispatches SET phase='dispatch_transmitted',transmitted_at=? "
                    "WHERE schedule_id=? AND generation=? AND phase='dispatch_claimed' AND claimed_at=?",
                    (transmitted_at, schedule_id, schedule["generation"], claimed_at),
                ).rowcount
                if held != 1:  # Recovery settled this claim first; its result stands.
                    conn.rollback()
                    return None
                conn.execute(
                    "UPDATE v2_schedule_dispatches SET phase=?,outcome_at=?,"
                    "spawn_outcome_id=?,child_stream_id=?,prompt_delivery_status=?,error_code=?,evidence_json=? "
                    "WHERE schedule_id=? AND generation=? AND phase='dispatch_transmitted'",
                    (dispatch_phase, terminal_at, dispatch["spawn_request_id"], child or None,
                     prompt_status or ("not_requested" if not prompt_required else None), error_code,
                     _compact(response), schedule_id, schedule["generation"]),
                )
                conn.execute(
                    "UPDATE v2_schedules SET state=?,terminal_at=?,updated_at=?,last_error_code=? WHERE schedule_id=?",
                    (final_state, terminal_at, terminal_at, error_code, schedule_id),
                )
                if schedule.get("routing_pause_code"):
                    conn.execute("UPDATE v2_schedules SET routing_pause_code=NULL WHERE schedule_id=?", (schedule_id,))
                paused_rule = None
                if routing_pause and recurring:
                    rule_generation = measured_admission.get("recurring_generation") if isinstance(measured_admission, dict) else None
                    paused_rule = conn.execute(
                        "UPDATE v2_recurring_schedules SET state='paused',routing_pause_code=?,"
                        "generation=generation+1,updated_at=? WHERE last_schedule_id=? AND state='active' "
                        "AND routing_template_json IS ? AND (? IS NULL OR generation=?) RETURNING recurring_id",
                        (error_code, terminal_at, schedule_id, schedule.get("routing_template_json"),
                         rule_generation, rule_generation),
                    ).fetchone()
                current = _row(conn.execute("SELECT * FROM v2_schedules WHERE schedule_id=?", (schedule_id,)).fetchone()) or {}
                result = {
                    "type": "schedule.run.ok" if delivered else f"schedule.run.{final_state}",
                    "schedule": _project_schedule(current), "spawn": public_session_reply(response),
                    "receipt_command": self._receipt_command(
                        "schedule", op_id, "spawn_delivered" if delivered else "terminal",
                    ),
                }
                final_phase = "spawn_delivered" if delivered else "terminal"
                self._insert_receipt_tx(
                    conn, request_id=op_id, phase=final_phase, surface="schedule",
                    verb="schedule.run", actor_kind=receipt_kind, actor_id=receipt_actor, payload_sha=digest,
                    target_id=schedule_id, measured={"state": final_state, "dispatch_phase": dispatch_phase, "child_stream_id": child or None},
                    result=result, measured_at=terminal_at,
                )
                self._pin_schedule_receipts_tx(conn, schedule_id, terminal_at)
                failed_rule = self._alert_failed_occurrence_tx(conn, current)
                conn.commit()
                return result, paused_rule["recurring_id"] if paused_rule else None, failed_rule
            except Exception:
                conn.rollback()
                raise
        settled = await self.store.submit(finish)
        if settled is None:
            return await self._settled_elsewhere(op_id)
        result, paused_rule_id, failed_rule_id = settled
        await self._broadcast_schedule_lifecycle(final_state, schedule_id)
        if paused_rule_id:
            await self._broadcast_recurring("recurring_paused", paused_rule_id)
        elif failed_rule_id:
            await self._broadcast_recurring("recurring_updated", failed_rule_id)
        if not delivered and not routing_pause:
            sentence = response.get("error") if spawn_msg.get("provider") == "cursor" else None
            raise VerbError(final_state, sentence or f"schedule dispatch {final_state}", schedule=result["schedule"], spawn=result["spawn"],
                            receipt_command=self._receipt_command("schedule", op_id, "terminal"))
        return result

    @staticmethod
    def _prove_start(outcome, admitted, schedule, dispatch) -> dict[str, str] | None:
        """``_classify_start`` for one claim. An enrolled review keeps an admitted failure
        uncertain: its own check reports it, and a settled failure would let it start again.
        The transaction that claims or scans the dispatch reads ``enrolled``; a manual run
        holds its caller's actor lock here, so nothing may wait on a reader."""
        proof = _classify_start(
            outcome, admitted, target_host=str(schedule["target_host"]),
            request_id=str(dispatch["spawn_request_id"]), spawn_key=str(dispatch["spawn_key"]),
            prompt_required=bool(schedule.get("prompt_sha256")),
        )
        if proof and proof["state"] == "failed" and dispatch["enrolled"]:
            return None
        return proof

    def _enrolled_tx(self, conn: sqlite3.Connection, schedule_id: str) -> bool:
        return self.reviews_ready and bool(
            reviews.one(conn, "SELECT 1 FROM review_runs WHERE schedule=?", schedule_id))

    async def _settled_elsewhere(self, op_id: str) -> dict[str, Any]:
        """Answer a run whose claim was already settled with the stored result."""
        for phase in ("spawn_delivered", "terminal"):
            receipt = await self._get_receipt(op_id, phase)
            if receipt is not None:
                break
        else:
            raise VerbError("invalid_transition", "dispatch claim lost")
        result = _decode(receipt["result_json"], {})
        if phase == "terminal":
            state = result["schedule"]["state"]
            raise VerbError(state, f"schedule dispatch {state}", schedule=result["schedule"], spawn=result["spawn"],
                            receipt_command=self._receipt_command("schedule", op_id, phase))
        return result

    def _alert_failed_occurrence_tx(self, conn: sqlite3.Connection, schedule: dict[str, Any]) -> str | None:
        """Queue the one alert for a failed occurrence; return its rule id.

        The caller settles the occurrence in this same transaction. The outbox
        routes the alert to the seat generation recorded when the rule was made,
        while it is open, else to the current front desk, and holds it until one
        exists. An enrolled review already raises its own desk check.
        """
        if schedule.get("state") != "failed" or schedule.get("owner_service_actor") != RECURRING_OWNER:
            return None
        schedule_id = str(schedule["schedule_id"])
        admission = conn.execute(
            "SELECT measured_state_json FROM v2_operation_receipts WHERE request_id=? AND phase='row_committed'",
            (schedule["request_id"],),
        ).fetchone()
        recurring_id = _decode(admission[0], {}).get("recurring_id") if admission else None
        rule = conn.execute(
            "SELECT recurring_id,name FROM v2_recurring_schedules WHERE recurring_id=? OR last_schedule_id=?",
            (recurring_id, schedule_id),
        ).fetchone()
        rule_id = str(rule["recurring_id"]) if rule else None
        if self._enrolled_tx(conn, schedule_id):
            return rule_id
        creator = str(schedule.get("created_by_stream_id") or "")
        created = conn.execute(
            "SELECT measured_state_json FROM v2_operation_receipts WHERE target_id=? AND phase='row_committed' "
            "AND verb='schedule.recurring.create' AND actor_kind='seat' AND actor_id=?",
            (rule_id or recurring_id, creator),
        ).fetchone()
        # Without this proof the generation stays empty and the front desk gets the
        # alert: the seat that has the creator's name today may be another one.
        origin = {"original_target": creator or RECURRING_OWNER, "original_generation":
                  _decode(created[0], {}).get("owner_session_generation") if created else None}
        # The front desk gets this once that seat is closed. The name of a private chat's rule is not for it.
        name = (self._prompt_preview(str(rule["name"])) if rule and not is_direct_stream(creator)
                else str(recurring_id or schedule_id))
        notice = f"schedule-failed:{schedule_id}"
        code = schedule["last_error_code"]
        # A Cursor refusal reads as its sentence; the code stays on the schedule row.
        reason = REFUSALS[code] if schedule.get("resolved_provider") == "cursor" and code in REFUSALS else f"{code}."
        body = (f'Scheduled job "{name}" did not start for {schedule["fires_at_utc"]}. '
                f'Reason: {reason} This run will not be retried.')
        if rule_id:
            body += f" Inspect it with agent-orch schedule recurring get {rule_id}"
        _insert_outbound_notice_conn(
            conn, notice_id=notice, tell_id=notice, dedupe_key=notice, kind=outcome_custody.OUTCOME,
            recipient_stream_id=origin["original_target"],
            body=build_notice_body(notice, sanitize_injectable(body)), metadata=origin,
        )
        return rule_id

    async def recover(self) -> None:
        def scan(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            return [{**dict(row), "enrolled": self._enrolled_tx(conn, row["schedule_id"])} for row in conn.execute(
                "SELECT d.*,s.state AS schedule_state,s.target_host,s.prompt_sha256,"
                "s.attestation_json,s.prompt_blob_id,s.target_sha "
                "FROM v2_schedule_dispatches d "
                "JOIN v2_schedules s ON s.schedule_id=d.schedule_id "
                "WHERE s.state='firing'"
            ).fetchall()]
        rows = await self.store.submit(scan)
        for dispatch in rows:
            if dispatch["phase"] == "prepared":
                timestamp = _now()
                await self.store.submit(lambda conn, sid=dispatch["schedule_id"], ts=timestamp: (
                    conn.execute("UPDATE v2_schedules SET state='retry_pending',updated_at=? WHERE schedule_id=? AND state='firing'", (ts, sid)),
                    conn.commit(),
                ))
                await self._broadcast_schedule_lifecycle(
                    "retry_pending", str(dispatch["schedule_id"]),
                )
                continue
            persisted_evidence = _decode(dispatch.get("evidence_json"), {})
            if not isinstance(persisted_evidence, dict):
                persisted_evidence = {}
            classification = self._classify_schedule_fire(
                dispatch, persisted_evidence,
            )
            oracle_error = classification["oracle_error"]
            try:
                outcome = (
                    None
                    if oracle_error is not None
                    else await self.store.get_spawn_outcome_by_request_id(
                        str(dispatch["spawn_request_id"]), host=str(dispatch["target_host"]),
                    )
                )
            except Exception:  # failed verification is never proof of absence
                outcome = None
            try:
                admitted = (
                    []
                    if oracle_error is not None
                    else await self.store.admitted_session_names_for_key(
                        str(dispatch["target_host"]), str(dispatch["spawn_key"]),
                    )
                )
            except Exception:
                admitted = None
            proof = None
            if oracle_error is None:
                proof = self._prove_start(outcome, admitted, dispatch, dispatch)
            state = "failed" if oracle_error is not None else proof["state"] if proof else "indeterminate"
            child = proof.get("child") if proof else None
            timestamp = _now()
            evidence = {
                "recovered": True, "spawn_outcome": outcome,
                "measured_admitted_sessions": admitted,
            }
            error_code = (
                None
                if state == "fired"
                else (
                    oracle_error
                    if oracle_error is not None
                    else proof["reason"] if state == "failed" else "recovery_unproved"
                )
            )
            def settle(
                conn: sqlite3.Connection,
                sid=dispatch["schedule_id"],
                generation=dispatch["generation"],
                terminal=state,
                child_id=child,
                ts=timestamp,
                measured=evidence,
                terminal_error_code=error_code,
                scanned_claim=(dispatch["phase"], dispatch["claimed_at"]),
            ) -> tuple[bool, str | None]:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    final_phase = "spawn_delivered" if terminal == "fired" else "terminal"
                    dispatch_phase = "spawn_delivered" if terminal == "fired" else terminal
                    held = conn.execute(
                        "UPDATE v2_schedule_dispatches SET phase=?,outcome_at=?,child_stream_id=?,"
                        "spawn_outcome_id=?,error_code=?,evidence_json=? "
                        "WHERE schedule_id=? AND generation=? AND phase=? AND claimed_at IS ?",
                        (dispatch_phase, ts, child_id, dispatch["spawn_request_id"],
                         terminal_error_code, _compact(measured), sid, generation, *scanned_claim),
                    ).rowcount
                    if held != 1:  # The live run settled this claim or gave it back first.
                        conn.rollback()
                        return False, None
                    claim_receipt = _row(conn.execute(
                        "SELECT * FROM v2_operation_receipts WHERE target_id=? "
                        "AND phase='dispatch_claimed' ORDER BY measured_at DESC LIMIT 1",
                        (sid,),
                    ).fetchone())
                    if claim_receipt is None:
                        raise RuntimeError("claimed dispatch is missing its operation receipt")
                    conn.execute(
                        "UPDATE v2_schedules SET state=?,terminal_at=?,updated_at=?,last_error_code=? "
                        "WHERE schedule_id=?",
                        (terminal, ts, ts, terminal_error_code, sid),
                    )
                    current = _row(conn.execute(
                        "SELECT * FROM v2_schedules WHERE schedule_id=?", (sid,),
                    ).fetchone()) or {}
                    result = {
                        "type": "schedule.run.ok" if terminal == "fired" else f"schedule.run.{terminal}",
                        "schedule": _project_schedule(current),
                        "spawn": public_session_reply(measured["spawn_outcome"]) if isinstance(measured.get("spawn_outcome"), dict) else measured.get("spawn_outcome"),
                        "recovered": True,
                        "receipt_command": self._receipt_command(
                            "schedule", str(claim_receipt["request_id"]), final_phase,
                        ),
                    }
                    self._insert_receipt_tx(
                        conn, request_id=str(claim_receipt["request_id"]), phase=final_phase,
                        surface="schedule", verb=str(claim_receipt["verb"]),
                        actor_kind=str(claim_receipt["actor_kind"]), actor_id=str(claim_receipt["actor_id"]),
                        payload_sha=str(claim_receipt["canonical_payload_sha256"]), target_id=sid,
                        measured={"state": terminal, "dispatch_phase": dispatch_phase,
                                  "child_stream_id": child_id, "recovered": True},
                        result=result, measured_at=ts,
                    )
                    self._pin_schedule_receipts_tx(conn, sid, ts)
                    failed_rule = self._alert_failed_occurrence_tx(conn, current)
                    conn.commit()
                    return True, failed_rule
                except Exception:
                    conn.rollback()
                    raise
            settled, failed_rule_id = await self.store.submit(settle)
            if not settled:
                continue
            await self._broadcast_schedule_lifecycle(state, str(dispatch["schedule_id"]))
            if failed_rule_id:
                await self._broadcast_recurring("recurring_updated", failed_rule_id)
        # Same evaluation as the periodic pass, applied to every due active rule.
        while await self.materialise_due_recurring() >= RECURRING_DUE_LIMIT:
            pass

    # ---- recurring rules -------------------------------------------------

    async def initialize_reviews(self, outbound=None):
        import review_publication
        await self._recurring_write(reviews.initialize)
        self.store.review_publication_guard = review_publication.guard
        if outbound is not None:
            reviews.attach(outbound, self.store)
        self.reviews_ready = True

    async def recurring_review(self, msg):
        # A seat can use its own desk grant, never confer operator publication authority.
        if (msg.get("_auth_context") or {}).get("operator_authority_source") == "stream_token":
            actor, _ = await self._seat(msg)
            kind = "seat"
        else:
            kind, actor, _ = await self._actor(msg)
        rid = str(msg.get("recurring_id") or "")
        action = msg.get("action")
        mutation = action not in ("history", "findings")
        if mutation:
            request = _valid_uuid(msg.get("request_id"))
        if not self.reviews_ready:
            raise VerbError("invalid_transition", "review store unavailable")
        if action == "publish":
            import review_publication
            if kind != "seat":
                raise VerbError("not_authorized", "current desk required")
            return await review_publication.publish(self, msg, actor, request, _payload_sha(msg))

        def op(conn):
            if mutation:
                conn.execute("BEGIN IMMEDIATE")
            try:
                if kind != "operator" and not (kind == "seat" and self._bound_primary_fd_tx(conn, msg, actor)):
                    raise VerbError("not_authorized", "current primary desk or operator required")
                rule = conn.execute("SELECT created_by_stream_id FROM v2_recurring_schedules WHERE recurring_id=?", (rid,)).fetchone()
                if rule is not None and _private_refused(conn, rule, msg):
                    raise VerbError("not_found", "recurring schedule not found")
                if mutation:
                    digest = _payload_sha(msg)
                    prior = reviews.replay(conn, actor, request, digest)
                    if prior:
                        conn.rollback()
                        return prior
                result = reviews.command(conn, rid, action, msg.get("data", {}), actor, _now(),
                                         operator=kind == "operator")
                reply = {"type": "schedule.recurring.review.ok", "recurring_id": rid, **result}
                if mutation:
                    reviews.remember(conn, actor, request, digest, reply)
                    conn.commit()
                return reply
            except Exception:
                if mutation:
                    conn.rollback()
                raise
        if not mutation:
            return await self.store.read_feature(op)
        result = await self._recurring_write(op)
        if action in ("enroll", "retire"):
            await self._broadcast_recurring("recurring_updated", rid)
        return result

    async def reconcile_reviews(self, now=None):
        if not self.reviews_ready:
            return
        moment = now or datetime.now(timezone.utc)
        changes, retries = await self._recurring_write(lambda c: reviews.reconcile(c, _iso(moment)))
        for rid, run in retries:
            parent = await self._assistant_parent()
            outcome = await self._recurring_write(lambda c: self._materialise_tx(
                c, rid, now=moment, parent_stream=parent, manual=True, retry=run))
            if outcome["outcome"] == "materialised":
                await self._announce_materialised(outcome)
            changes.add(rid)
        for rid in changes:
            await self._broadcast_recurring("recurring_updated", rid)

    def _review_row(self, conn, row):
        return reviews.public(conn, row) if self.reviews_ready else row

    async def recurring_inventory(self, reader: str | None = None) -> list[dict[str, Any]]:
        """Every rule, projected for the person signed in. Another person's private ones are left out."""
        if self.schema_health != "ok":
            return []

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            return [self._review_row(conn, dict(row)) for row in conn.execute(
                _RECURRING_SELECT + "ORDER BY r.created_at,r.recurring_id"
            ).fetchall() if _private_person(conn, row) in (None, reader)]

        return [_project_recurring(row) or {} for row in await self.store.submit(op)]

    async def _recurring_row(self, recurring_id: str) -> dict[str, Any] | None:
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return self._review_row(conn, _row(conn.execute(
                _RECURRING_SELECT + "WHERE r.recurring_id=?", (recurring_id,),
            ).fetchone()))
        return await self.store.submit(op)

    @staticmethod
    def _retirement_creators_tx(conn: sqlite3.Connection, msg: dict[str, Any], actor: str) -> set[str]:
        """Historical creators eligible for retirement by the exact current primary FD.

        History only identifies targets. Authority comes from the generation-bound,
        open, unretired current binding and its enabled lifecycle policy, in this
        transaction. An unavailable proof never weakens ordinary creator access.
        """
        auth = msg.get("_auth_context") or {}
        if not auth.get("token_verified") or auth.get("stream_id") != actor or not auth.get("session_generation"):
            return set()
        try:
            import store_lifecycle_authority as authority
            from store_assistant_binding import front_desk_aliases_conn
            primary = authority.configured(conn)
            # holder_is also supports legacy grants; this exception does not.
            if not primary or not authority.holder_is(conn, actor, auth["session_generation"]):
                return set()
            return front_desk_aliases_conn(conn, primary)
        except Exception:
            log.warning("recurring retirement authority unavailable")
            return set()

    @staticmethod
    def _bound_primary_fd_tx(conn: sqlite3.Connection, msg: dict[str, Any], actor: str) -> dict[str, Any] | None:
        """The verified requester when it is the exact bound primary FD now, else None.

        Requires a configured primary desk and its enabled policy, read in this
        transaction. The legacy grant, secondary desks, aliases and predecessor
        generations never qualify; an unreadable binding grants nothing.
        """
        auth = msg.get("_auth_context") or {}
        generation = auth.get("session_generation")
        if not auth.get("token_verified") or auth.get("stream_id") != actor or not generation:
            return None
        try:
            import store_lifecycle_authority as authority
            front_desk = authority.configured(conn)
            if not front_desk or not authority.holder_is(conn, actor, generation):
                return None
        except Exception:
            log.warning("recurring override authority unavailable")
            return None
        return {"stream_id": actor, "generation": generation, "binding": front_desk["name"]}

    def _recurring_access_tx(
        self, conn: sqlite3.Connection, msg: dict[str, Any], kind: str, actor: str, *, retirement: bool,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """(rule, fd): today's access first; otherwise only the bound primary FD reaches a rule.

        ``fd`` is None on today's paths and names the proved FD on the override path.
        """
        try:
            return self._recurring_target_tx(conn, msg, kind, actor, retirement=retirement), None
        except VerbError as exc:
            if exc.code != "not_found" or kind != "seat":
                raise
            row = _row(conn.execute(
                _RECURRING_SELECT + "WHERE r.recurring_id=?", (str(msg.get("recurring_id") or ""),),
            ).fetchone())
            fd = self._bound_primary_fd_tx(conn, msg, actor) if row is not None and not _private_chat(row) else None
            if fd is None:
                raise
            return row, fd

    def _recurring_target_tx(
        self, conn: sqlite3.Connection, msg: dict[str, Any], kind: str, actor: str, *, retirement: bool = False,
    ) -> dict[str, Any]:
        row = _row(conn.execute(
            _RECURRING_SELECT + "WHERE r.recurring_id=?", (str(msg.get("recurring_id") or ""),),
        ).fetchone())
        if row is None or (kind == "seat" and row.get("created_by_stream_id") != actor
                           and (not retirement or not row.get("created_by_stream_id")
                                or row["created_by_stream_id"] not in self._retirement_creators_tx(conn, msg, actor))
                           ) or _private_refused(conn, row, msg):
            raise VerbError("not_found", "recurring schedule not found")
        saved_routing = routing_schedule.template(row)
        if (kind == "service" and saved_routing is not None
                and saved_routing["owner"] != {"kind": "service", "service_actor": actor}):
            raise VerbError("not_found", "recurring schedule not found")
        return row

    async def _recurring_target(
        self, msg: dict[str, Any], kind: str, actor: str, *, retirement: bool = False, override: bool = False,
    ) -> Any:
        """The rule under today's access; with ``override`` a ``(rule, fd)`` pair (see ``_recurring_access_tx``)."""
        def op(conn: sqlite3.Connection) -> Any:
            conn.execute("BEGIN")
            try:
                if override:
                    row, fd = self._recurring_access_tx(conn, msg, kind, actor, retirement=retirement)
                    return self._review_row(conn, row), fd
                return self._recurring_target_tx(conn, msg, kind, actor, retirement=retirement)
            finally:
                conn.rollback()
        async with self.store.front_desk_fence():
            return await self.store.submit(op)

    async def _broadcast_recurring(
        self, event: str, recurring_id: str, *, row: dict[str, Any] | None = None,
    ) -> None:
        if self.broadcast is None:
            return
        try:
            row = row or await self._recurring_row(recurring_id)
            if row is None:
                return
            person = (await self.store.read_feature(lambda conn: _private_person(conn, row))
                      if _private_chat(row) else None)
            await self.broadcast(_for_reader({
                "type": "schedule.lifecycle", "event": event,
                "recurring": _project_recurring(row),
            }, person))
        except Exception:  # a committed mutation must not become a false RPC failure
            log.exception("recurring lifecycle broadcast failed recurring_id=%s event=%s", recurring_id, event)

    async def _assistant_parent(self) -> str | None:
        """The open seat the assistant alias is bound to right now, else None."""
        if self.assistant_binding is None:
            return None
        try:
            stream_id = str(await self.assistant_binding() or "").strip()
        except Exception:
            log.exception("assistant binding lookup failed")
            return None
        seat = await self._session(stream_id) if stream_id else None
        if seat is None or str(seat.get("status") or "open") != "open":
            return None
        return stream_id

    async def _account_owner(self, msg):
        auth = msg.get("_auth_context") or {}
        if auth.get("token_verified") is True:
            actor = str(auth.get("stream_id") or "")
            seat = await self.store.fetch_session(*actor.split(":", 1)) if ":" in actor else None
            if (seat and seat.get("status") == "open" and auth.get("session_generation")
                    and seat.get("session_generation") == auth["session_generation"]):
                return _compact({"kind": "seat", "stream_id": actor,
                    "generation": auth["session_generation"], "token_hash": seat.get("token_hash")})
        elif auth.get("operator_authenticated") is True and auth.get("credential_id"):
            return _compact({"kind": "operator", "credential_id": auth["credential_id"]})
        raise VerbError("account_control_unauthorized", "explicit schedules need a current launch owner")

    @staticmethod
    def _front_desk_owner_current_tx(conn: sqlite3.Connection) -> bool:
        """An FD-set account fires while an enabled, open, unretired bound primary exists.

        Policy and principal are read in one transaction.
        """
        conn.execute("BEGIN")
        try:
            import store_lifecycle_authority as authority
            front_desk = authority.configured(conn)
            return bool(front_desk and authority.policy_state(conn)["state"] == "enabled"
                        and authority.front_desk_principal(conn, front_desk))
        except Exception:
            return False
        finally:
            conn.rollback()

    async def _account_owner_current(self, schedule):
        owner = _decode(schedule.get("account_owner_json"), {})
        if owner.get("kind") == "seat":
            stream, generation = await self.store.transfer_successor(owner.get("stream_id"), owner.get("generation"))
            seat = await self.store.fetch_session(*stream.split(":", 1)) if ":" in str(stream) else None
            if (not seat or seat.get("status") != "open" or seat.get("session_generation") != generation
                    or (stream == owner.get("stream_id") and seat.get("token_hash") != owner.get("token_hash"))):
                return False
            return set(_decode(schedule.get("owner_spec_ids_json"), [])) <= set(seat.get("qualified_spec_ids") or [])
        if owner.get("kind") == "operator":
            runtime = getattr(self.spawnctl, "account_runtime", None)
            registry = getattr(getattr(runtime, "server", None), "operator_credential_registry", None)
            if registry is None:
                return False
            try:
                snapshot = await asyncio.to_thread(registry.load)
                credential = snapshot.credentials.get(owner.get("credential_id"))
                return bool(credential and not credential.get("revoked_at") and not credential.get("scope"))
            except Exception:
                return False
        return False

    async def _recurring_template(
        self, msg: dict[str, Any], fields: dict[str, Any], *, kind: str, actor: str,
        seat: dict[str, Any] | None, admission_name: str,
        retained_owner: str | None = None,
        routing_prior: dict[str, Any] | None = None,
        routing_actor: tuple[str, str, dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Admit the spawn template once, mirroring ``schedule_insert`` admission.

        ``fields`` is the complete template (create: the request; update: the
        stored template overlaid with the request). Returns the columns to store.
        """
        if msg.get("agent_orch_attestation") is not None or fields.get("initial_prompt_blob_sha"):
            raise VerbError("unsupported_configuration", "use an inline prompt")
        if any(msg.get(key) for key in ("handoff", "handoff_from_stream_id")):
            raise VerbError("unsupported_configuration", "recurring rules cannot hand off")
        if msg.get("resume_session_id") is not None or msg.get("resume") is not None:
            raise VerbError("resume_not_schedulable", "resume cannot be scheduled")
        if msg.get("confirm_model_change"):
            raise VerbError("handoff_only_flag", "confirm_model_change applies only to handoff")
        if "idempotency_key" in msg:
            raise VerbError("idempotency_key_not_schedulable", "recurring dispatch identity is rule-owned")
        if "routing" not in fields and any(key in fields for key in routing_schedule.QA_FIELDS):
            raise VerbError("model_routing_schedule_intent", "recurring QA requires a routing intent")
        prompt_text = fields.get("initial_prompt")
        if not isinstance(prompt_text, str) or not prompt_text.strip():
            raise VerbError("invalid_request", "initial_prompt is required")
        parent_mode = str(fields.get("parent") or "assistant").strip()
        parent_stream_id = None
        if parent_mode not in {"assistant", "none"}:
            if ":" not in parent_mode or await self._session(parent_mode) is None:
                raise VerbError("parent_not_found", "recurring parent must exist at create")
            parent_stream_id = parent_mode
        self_close = fields.get("self_close_on_completion")
        if self_close is not None and not isinstance(self_close, bool):
            raise VerbError("invalid_request", "self_close_on_completion must be boolean when specified")
        if self_close is not None and parent_mode == "none":
            raise VerbError("self_close_requires_parent", "self_close_on_completion requires parent lineage")
        objective, objective_source, error = resolve_objective(
            fields.get("objective"), objective_supported=True,
            parent_stream_id=None if parent_mode == "none" else (parent_stream_id or "assistant"),
            brief=prompt_text, title=fields.get("name"),
        )
        if error:
            raise VerbError(error, error)
        owner_spec_ids = [
            str(value) for value in (seat or {}).get("qualified_spec_ids") or [] if str(value)
        ]
        requested_spec_ids = list(
            fields.get("spec_ids") or ([fields["spec_id"]] if fields.get("spec_id") else [])
        )
        admission_spec_ids = requested_spec_ids or owner_spec_ids
        if not admission_spec_ids:
            raise VerbError("not_authorized", "recurring owner must be spec-bound with provenance")
        link_refusal = getattr(self.spawnctl, "_work_link_refusal", None)
        if kind == "seat" and link_refusal is not None:
            # Admission-time only, like a one-shot insert; materialisation never refuses on it.
            assignment = requested_spec_ids[0] if requested_spec_ids else effective_assignment(seat)
            refusal = await link_refusal(
                {**msg, "parent_stream_id": parent_stream_id or actor},
                _insert_binding(assignment, explicit=bool(requested_spec_ids)))
            if refusal is not None:
                raise refusal
            canonical = normalize_spec_ids(spec_id=assignment)[0]
            admission_spec_ids = [assignment, *[value for value in admission_spec_ids
                                                if normalize_spec_ids(spec_id=value) != [canonical]]]
        requested = {
            key: str((fields[f"requested_{key}"] if f"requested_{key}" in fields else fields.get(key)) or "").strip()
            for key in ("provider", "model", "effort")
        }
        host = str(fields.get("target_host") or fields.get("host") or self.local_host)
        admission_msg = {
            **msg, "host": host,
            "spec_ids": admission_spec_ids, "target_sha": None, "objective": objective,
            "role": fields.get("role"), "phase": fields.get("phase"),
            "visibility": fields.get("visibility"), "initial_prompt": prompt_text,
        }
        if "routing" in fields:
            admission_msg["routing"] = fields["routing"]
            routing_schedule.validate_request(admission_msg)
            admission_msg.update({key: fields[key] for key in routing_schedule.QA_FIELDS if key in fields})
            if routing_prior is not None:
                admission_msg["_routing_schedule_owner"] = routing_prior["owner"]
        else:
            admission_msg.update(provider=requested["provider"] or msg.get("provider"),
                                 model=requested["model"] or None, effort=requested["effort"] or None)
        if fields.get("account") is not None or "account" in msg:
            admission_msg["account"] = fields.get("account")
        admission_msg.pop("spec_id", None)
        if parent_stream_id is not None:
            admission_msg["parent_stream_id"] = parent_stream_id
        else:
            admission_msg.pop("parent_stream_id", None)
        admission = await self.spawnctl.admit_schedule(
            admission_msg, self.local_host, admission_name=admission_name,
        )
        routing_kind, routing_id, routing_seat = routing_actor or (kind, actor, seat)
        saved_routing = routing_schedule.admitted_template(
            admission_msg, admission, kind=routing_kind, actor=routing_id, seat=routing_seat,
            prior=routing_prior,
        )
        binding = admission.get("spec_binding")
        if not isinstance(binding, dict):
            raise VerbError("not_authorized", "recurring admission returned no canonical spec binding")
        spec_ids = [str(value) for value in binding.get("qualified_spec_ids") or [] if str(value)]
        canonical_provenance = binding.get("spec_binding_provenance")
        provenance = [
            dict(entry) for entry in canonical_provenance
            if isinstance(entry, dict) and str(entry.get("spec_id") or "") in spec_ids
        ] if isinstance(canonical_provenance, list) else []
        if (
            not spec_ids or len(set(spec_ids)) != len(spec_ids)
            or {str(entry.get("spec_id") or "") for entry in provenance} != set(spec_ids)
            or len(provenance) != len(spec_ids)
        ):
            raise VerbError("not_authorized", "canonical recurring admission binding lacks complete spec provenance")
        if kind == "seat" and any(spec_id not in owner_spec_ids for spec_id in spec_ids):
            raise VerbError("not_authorized", "requested spec selection is outside the owner's qualified binding")
        resolved = {
            key: str(admission.get(f"resolved_{key}") or "").strip()
            for key in ("provider", "model", "effort")
        }
        if not all(resolved.values()):
            raise VerbError("invalid_request", "recurring spawn resolution is incomplete")
        raw = prompt_text.encode("utf-8")
        return {
            **({"routing_template_json": _compact(saved_routing)} if saved_routing is not None else {}),
            "account": admission.get("account"),
            "account_owner_json": (retained_owner or await self._account_owner(msg)) if "account" in admission else None,
            "parent_mode": parent_mode,
            "target_host": str(admission.get("host") or self.local_host),
            "requested_provider": requested["provider"], "requested_model": requested["model"],
            "requested_effort": requested["effort"],
            "resolved_provider": resolved["provider"], "resolved_model": resolved["model"],
            "resolved_effort": resolved["effort"],
            "role": admission.get("role"), "phase": fields.get("phase"),
            "visibility": fields.get("visibility"),
            "objective": objective, "objective_source": objective_source,
            "prompt_sha256": hashlib.sha256(raw).hexdigest(),
            "prompt_b64": base64.b64encode(raw).decode("ascii"),
            "owner_spec_ids_json": _compact(spec_ids),
            "owner_spec_provenance_json": _compact(provenance),
            "self_close_on_completion": None if self_close is None else int(self_close),
        }

    @staticmethod
    def _recurring_name(value: Any) -> str:
        name = str(value or "").strip()
        if not name or len(name) > 120 or len(name.splitlines()) != 1:
            raise VerbError("invalid_request", "name must be one line of 1-120 characters")
        return name

    @staticmethod
    def _recurring_rule(values: dict[str, Any]) -> dict[str, Any]:
        try:
            return recurrence.normalize(values)
        except recurrence.RecurrenceError as exc:
            raise _recurrence_error(exc) from exc

    @staticmethod
    def _next_fire(rule: dict[str, Any], after: datetime) -> str:
        try:
            return _iso(recurrence.next_occurrence(rule, after))
        except recurrence.RecurrenceError as exc:
            raise _recurrence_error(exc) from exc

    async def recurring_create(self, msg: dict[str, Any]) -> dict[str, Any]:
        request_id = _valid_uuid(msg.get("request_id"))
        kind, actor, seat = await self._actor(msg)
        _refuse_without_connectors(msg, seat)
        if kind not in {"seat", "service"}:
            raise VerbError("not_authorized", "recurring owner must be a seat or service actor")
        replay = await self._mutation_replay(
            msg, phase="row_committed", surface="schedule", actor_kind=kind, actor_id=actor,
        )
        if replay is not None:
            return replay
        start_thread = await self._start_thread(msg)
        name = self._recurring_name(msg.get("name"))
        rule = self._recurring_rule(msg)
        creator = actor if kind == "seat" else None
        recurring_id = str(uuid.uuid4())
        template = await self._recurring_template(
            msg, {**msg, "name": name}, kind=kind, actor=actor, seat=seat,
            admission_name=f"recurring-{recurring_id[-12:]}",
        )
        now = datetime.now(timezone.utc)
        timestamp = _iso(now)
        next_fire = self._next_fire(rule, now)
        digest = _payload_sha(msg)
        columns = {
            "recurring_id": recurring_id, "name": name, "state": "active",
            "recurrence_json": _compact(rule), "next_fire_at_utc": next_fire,
            "created_by_stream_id": creator, "generation": 1,
            "created_at": timestamp, "updated_at": timestamp, **template,
            **({"start_thread_json": start_thread} if start_thread else {}),
        }
        recovery_subset = self._explicit_recovery_selection(
            normalize_spec_ids(msg.get("spec_ids"), msg.get("spec_id")),
            {"qualified_spec_ids": _decode(template["owner_spec_ids_json"], [])})
        owner_generation = (seat or {}).get("session_generation") if kind == "seat" else None

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._replay_receipt_tx(conn, msg, kind=kind, actor=actor)
                if existing is not None:
                    conn.rollback()
                    return existing
                saved_routing = routing_schedule.template(columns)
                if saved_routing is not None:
                    routing_schedule.verify_template(conn, saved_routing)
                marks = ",".join("?" for _ in columns)
                conn.execute(
                    f"INSERT INTO v2_recurring_schedules ({','.join(columns)}) VALUES ({marks})",
                    tuple(columns.values()),
                )
                current = _row(conn.execute(
                    _RECURRING_SELECT + "WHERE r.recurring_id=?", (recurring_id,),
                ).fetchone())
                result = {
                    "type": "schedule.recurring.create.ok", "recurring": _project_recurring(current),
                    "receipt_command": self._receipt_command("schedule", request_id, "row_committed"),
                }
                self._insert_receipt_tx(
                    conn, request_id=request_id, phase="row_committed", surface="schedule",
                    verb="schedule.recurring.create", actor_kind=kind, actor_id=actor,
                    payload_sha=digest, target_id=recurring_id,
                    measured={"state": "active", "generation": 1,
                              **self._recovery_measurement(columns, recovery_subset, owner_generation=owner_generation)},
                    result=result, measured_at=timestamp,
                )
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise

        result = await self.store.submit(op)
        if result["recurring"]["recurring_id"] == recurring_id:
            await self._broadcast_recurring("recurring_created", recurring_id)
        return result

    async def recurring_list(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            conn.execute("BEGIN")
            try:
                creators = {actor} | self._retirement_creators_tx(conn, msg, actor) if kind == "seat" else set()
                every = kind != "seat" or self._bound_primary_fd_tx(conn, msg, actor) is not None
                rows = conn.execute(_RECURRING_SELECT + "ORDER BY r.created_at,r.recurring_id").fetchall()
                return [_project_recurring(self._review_row(conn, dict(row))) or {} for row in rows
                        if (every or row["created_by_stream_id"] in creators) and not _private_refused(conn, row, msg)]
            finally:
                conn.rollback()
        async with self.store.front_desk_fence():
            rows = await self.store.submit(op)
        return {"type": "schedule.recurring.list.ok", "recurring": rows}

    async def recurring_get(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        row, fd = await self._recurring_target(msg, kind, actor, retirement=True, override=True)
        # A foreign rule read by the FD omits the full prompt; the preview remains.
        return {"type": "schedule.recurring.get.ok", "recurring": _project_recurring(row, include_prompt=fd is None)}

    async def _recurring_write(self, transaction):
        """Serialize recurring rule, occurrence and review transactions with desk changes."""
        async with self.store.front_desk_fence():
            return await self.store.submit(transaction)

    async def _update_recurring(
        self, rule_row: dict[str, Any], assignments: dict[str, Any], *, expected_generation: Any,
        recompute: dict[str, Any] | None = None,
        recovery_proof: dict[str, Any] | None = None,
        routing_operation: tuple[dict[str, Any], str, str] | None = None,
        retirement_auth: tuple[dict[str, Any], str, str] | None = None,
        transaction: Callable[[sqlite3.Connection], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """One CAS-guarded UPDATE: bumps ``generation`` and, with ``recompute``, re-arms from now.

        A caller-built ``transaction`` (the FD override) runs instead under the same
        fence, and its own result is returned.
        """
        recurring_id = str(rule_row["recurring_id"])

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if routing_operation is not None:
                    msg, kind, actor = routing_operation
                    existing = self._replay_receipt_tx(conn, msg, kind=kind, actor=actor, phase="routing_update")
                    if existing is not None:
                        conn.rollback()
                        return existing
                current = _row(conn.execute(
                    "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", (recurring_id,),
                ).fetchone())
                if current is None:
                    raise VerbError("not_found", "recurring schedule not found")
                if retirement_auth is not None:
                    self._recurring_target_tx(conn, *retirement_auth, retirement=True)
                if expected_generation is not None and int(expected_generation) != int(current["generation"]):
                    raise VerbError("generation_conflict", "recurring schedule changed; re-read and retry")
                if recovery_proof is not None and current["generation"] != rule_row["generation"]:
                    raise VerbError("generation_conflict", "recurring template changed during admission")
                now = datetime.now(timezone.utc)
                values = dict(assignments)
                saved_routing = routing_schedule.template(values)
                if saved_routing is not None:
                    routing_schedule.verify_template(conn, saved_routing)
                if recompute is not None:
                    values["next_fire_at_utc"] = self._next_fire(recompute, now)
                if (recovery_proof and values.get("account_owner_json")
                        and _decode(values["account_owner_json"], {}).get("kind") == "front_desk"
                        and (not self.reviews_ready or not reviews.policy(conn, recurring_id)
                             or values["account_owner_json"] != current["account_owner_json"]
                             or values.get("account") != current["account"] or not reviews.desk(conn)
                             or reviews.owner(current) != reviews.authority.configured(conn)["name"])):
                    raise VerbError("not_authorized", "desk account binding changed")
                if self.reviews_ready:
                    reviews.preserve(conn, current, _iso(now), "rule_changed", values)
                values.update(updated_at=_iso(now), generation=int(current["generation"]) + 1)
                conn.execute(
                    "UPDATE v2_recurring_schedules SET "
                    + ",".join(f"{key}=?" for key in values) + " WHERE recurring_id=? AND generation=?",
                    (*values.values(), recurring_id, current["generation"]),
                )
                result = {}
                if routing_operation is not None:
                    updated = _row(conn.execute(
                        _RECURRING_SELECT + "WHERE r.recurring_id=?", (recurring_id,),
                    ).fetchone())
                    result = {"type": "schedule.recurring.update.ok", "recurring": _project_recurring(updated),
                              "receipt_command": self._receipt_command("schedule", msg["request_id"], "routing_update")}
                    self._insert_receipt_tx(
                        conn, request_id=msg["request_id"], phase="routing_update", surface="schedule",
                        verb="schedule.recurring.update", actor_kind=kind, actor_id=actor,
                        payload_sha=_payload_sha(msg), target_id=recurring_id,
                        measured={"generation": values["generation"]}, result=result, measured_at=_iso(now),
                    )
                if recovery_proof is not None:
                    before_receipt = {**current, **values}
                    self._insert_receipt_tx(
                        conn, request_id=str(uuid.uuid4()),
                        phase="row_committed", surface="schedule", verb="schedule.recurring.update",
                        actor_kind=recovery_proof["kind"], actor_id=recovery_proof["actor"],
                        payload_sha=_recovery_template_digest(before_receipt),
                        target_id=recurring_id, measured=self._recovery_measurement(
                            before_receipt, recovery_proof["subset"], owner_generation=recovery_proof["generation"]),
                        result={"type": "schedule.recurring.update.ok", "recurring_id": recurring_id},
                        measured_at=_iso(now),
                    )
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise

        result = await self._recurring_write(transaction or op)
        if transaction is not None or routing_operation is not None:
            return result
        return await self._recurring_row(recurring_id) or {}

    async def recurring_update(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, seat = await self._actor(msg)
        _refuse_without_connectors(msg, seat)
        if msg.get("request_id"):
            replay = await self._mutation_replay(
                msg, phase="routing_update", surface="schedule", actor_kind=kind, actor_id=actor,
            )
            if replay is not None:
                return replay
        row, fd = await self._recurring_target(msg, kind, actor, override=True)
        if fd is not None:
            return await self._recurring_override_set(msg, actor, row, fd)
        routed_edit = "routing" in msg or row.get("routing_template_json") is not None
        routing_operation = (msg, kind, actor) if routed_edit else None
        if routing_operation is not None:
            _valid_uuid(msg.get("request_id"))
        expected = msg.get("expected_generation")
        assignments: dict[str, Any] = {}
        recovery_proof = None
        recompute = None
        if start_thread := await self._start_thread(msg, row):
            assignments["start_thread_json"] = start_thread
        if "name" in msg:
            assignments["name"] = self._recurring_name(msg.get("name"))
        if any(key in msg for key in RECURRING_SCHEDULE_KEYS):
            current = _decode(row["recurrence_json"], {})
            merged = {**current, **{key: msg[key] for key in RECURRING_SCHEDULE_KEYS if key in msg}}
            if "every" in msg and "days" not in msg and merged["every"] != "weekly":
                merged["days"] = []
            recompute = self._recurring_rule(merged)
            assignments["recurrence_json"] = _compact(recompute)
        if RECURRING_TEMPLATE_KEYS & set(msg):
            # Template edits re-run spawn admission as the creating seat (operator-created
            # rules have no seat); plain name/schedule/pause edits never reach this branch.
            creator = row.get("created_by_stream_id")
            creator_row = seat if kind == "seat" else (await self._session(creator) if creator else None)
            prior = {
                **({"account": row["account"]} if row.get("account") is not None else {}),
                "provider": row["requested_provider"], "model": row["requested_model"],
                "effort": row["requested_effort"], "target_host": row["target_host"],
                "role": row.get("role"), "phase": row.get("phase"), "visibility": row.get("visibility"),
                "parent": row["parent_mode"], "spec_ids": _decode(row["owner_spec_ids_json"], []),
                "objective": row["objective"] if row.get("objective_source") == "explicit" else None,
                "initial_prompt": base64.b64decode(row["prompt_b64"]).decode("utf-8"),
                "self_close_on_completion": (
                    None if row.get("self_close_on_completion") is None
                    else bool(row["self_close_on_completion"])
                ),
                "name": assignments.get("name", row["name"]),
            }
            fields = {**prior, **{key: msg[key] for key in RECURRING_TEMPLATE_KEYS if key in msg}}
            saved_routing = routing_schedule.template(row)
            if saved_routing is not None:
                fields = {**saved_routing["qa"], "routing": saved_routing["intent"], **fields}
                if kind == "seat" and routing_schedule.seat_binding(msg["_auth_context"], seat or {}, actor) != saved_routing["owner"]:
                    raise VerbError("model_routing_schedule_owner_stale", "the recurring routing owner generation changed")
                if kind == "service" and saved_routing["owner"] != {"kind": "service", "service_actor": actor}:
                    raise VerbError("model_routing_schedule_owner_stale", "the recurring routing owner does not match")
            if "routing" in fields:
                # New routing intent replaces the legacy tuple without carrying its defaults.
                for field in ("provider", "model", "effort"):
                    fields.pop(field, None)
            if "spec_id" in msg and "spec_ids" not in msg:
                fields["spec_ids"] = []
            # Only an authenticated operator's inline prompt replacement may
            # retain the existing desk account. Admission and generation CAS still apply.
            retained = None
            if (kind == "operator" and msg["_auth_context"].get("operator_authority_source") != "stream_token"
                    and "loop_run" in row and row["state"] == "paused"
                    and RECURRING_TEMPLATE_KEYS & set(msg) == {"initial_prompt"}
                    and row.get("parent_mode") == "assistant" and not saved_routing
                    and _decode(row.get("account_owner_json"), {}).get("kind") == "front_desk"):
                retained = row["account_owner_json"]
            assignments.update(await self._recurring_template(
                msg, fields, kind="seat" if creator_row else "operator",
                actor=str(creator or actor), seat=creator_row,
                admission_name=f"recurring-{str(row['recurring_id'])[-12:]}",
                retained_owner=retained, routing_prior=saved_routing, routing_actor=(kind, actor, seat),
            ))
            if "spec_id" in msg or "spec_ids" in msg:
                subset = self._explicit_recovery_selection(
                    normalize_spec_ids(msg.get("spec_ids"), msg.get("spec_id")),
                    {"qualified_spec_ids": _decode(assignments["owner_spec_ids_json"], [])})
            else:
                subset = await self.store.submit(lambda conn: self._recurring_recovery_subset_tx(conn, row))
            recovery_proof = {"subset": subset, "kind": "seat" if creator_row else kind,
                              "actor": str(creator or actor), "generation": (creator_row or {}).get("session_generation")}
        if not assignments:
            raise VerbError("invalid_request", "nothing to update")
        updated = await self._update_recurring(row, assignments, expected_generation=expected, recompute=recompute,
                                             recovery_proof=recovery_proof, routing_operation=routing_operation)
        await self._broadcast_recurring("recurring_updated", str(row["recurring_id"]))
        return updated if routing_operation is not None else {
            "type": "schedule.recurring.update.ok", "recurring": _project_recurring(updated),
        }

    @staticmethod
    def _override_reason(msg: dict[str, Any]) -> str:
        import store_lifecycle_authority as authority
        reason = authority.scrub(msg.get("reason"), FD_OVERRIDE_REASON_MAX + 1)
        if not reason or len(reason) > FD_OVERRIDE_REASON_MAX:
            raise VerbError("not_authorized",
                            f"changing another creator's rule needs a reason of 1-{FD_OVERRIDE_REASON_MAX} characters")
        return reason

    async def _override_replay(self, msg: dict[str, Any], actor: str) -> dict[str, Any] | None:
        return await self._mutation_replay(msg, phase="row_committed", surface="schedule",
                                           actor_kind="seat", actor_id=actor, verb=FD_OVERRIDE_VERB)

    async def _recurring_override_set(
        self, msg: dict[str, Any], actor: str, row: dict[str, Any], fd: dict[str, Any],
    ) -> dict[str, Any]:
        """Switch another creator's rule to a new provider or account in place.

        Admission re-runs on the destination with the stored spec ids, model and
        effort, so no default drifts; a new model is accepted only when the
        destination cannot run the stored one. Nothing else in the rule changes.
        """
        replay = await self._override_replay(msg, actor)
        if replay is not None:
            return replay
        forbidden = sorted(key for key in msg if not str(key).startswith("_") and key not in FD_OVERRIDE_SET_KEYS)
        if forbidden:
            raise VerbError("not_authorized",
                            "an override changes only provider, account and model; refused: " + ",".join(forbidden))
        reason = self._override_reason(msg)
        requested_provider = str(msg.get("provider") or "").strip()
        provider = requested_provider or str(row["resolved_provider"])
        if provider == row["resolved_provider"] and ("account" not in msg or msg["account"] == row.get("account")):
            raise VerbError("override_no_change", "an override must change the provider or the account")
        account = msg["account"] if "account" in msg else row.get("account")
        fields = {
            **({"account": account} if account is not None else {}),
            "provider": provider, "effort": row["resolved_effort"], "target_host": row["target_host"],
            "role": row.get("role"), "phase": row.get("phase"), "visibility": row.get("visibility"),
            "parent": row["parent_mode"], "spec_ids": _decode(row["owner_spec_ids_json"], []),
            "objective": row["objective"] if row.get("objective_source") == "explicit" else None,
            "initial_prompt": base64.b64decode(row["prompt_b64"]).decode("utf-8"),
            "self_close_on_completion": (
                None if row.get("self_close_on_completion") is None else bool(row["self_close_on_completion"])
            ),
            "name": row["name"],
        }
        saved_routing = routing_schedule.template(row)
        if saved_routing is not None:
            if provider != row["resolved_provider"] or (
                "model" in msg and msg["model"] != row["resolved_model"]
            ):
                raise VerbError("model_routing_schedule_intent", "change the routing intent to change the model")
            account_msg = {key: value for key, value in msg.items() if key not in routing_schedule.TUPLE_FIELDS}
            template = await self._recurring_template(
                account_msg, {**fields, **saved_routing["qa"], "routing": saved_routing["intent"]},
                kind="front_desk", actor=actor, seat=None, routing_prior=saved_routing,
                routing_actor=("seat", actor, await self._session(actor)),
                admission_name=f"recurring-{str(row['recurring_id'])[-12:]}",
            )
            result = await self._update_recurring(row, {}, expected_generation=None, transaction=self._recurring_override_tx(
                msg, actor, row, fd, action="set", reason=reason, assignments={"account": template["account"]},
                result_type="schedule.recurring.update.ok"))
            await self._broadcast_recurring("recurring_updated", str(row["recurring_id"]))
            return result

        async def admit(model: str) -> dict[str, Any]:
            # Not a seat admission: the FD need not hold the rule's specs.
            return await self._recurring_template(
                msg, {**fields, "model": model}, kind="front_desk", actor=actor, seat=None,
                admission_name=f"recurring-{str(row['recurring_id'])[-12:]}",
            )

        stored_model, model = str(row["resolved_model"]), str(msg.get("model") or "").strip()
        try:
            template = await admit(stored_model)
        except VerbError as exc:
            if exc.code not in FD_OVERRIDE_MODEL_INCOMPATIBLE:
                raise
            if not model:
                raise VerbError("model_required", f"{provider} cannot run {stored_model}; pass a compatible --model") from None
            template = await admit(model)
        else:
            if model and model != stored_model:
                raise VerbError("model_change_not_required", f"{provider} runs the stored model {stored_model}; omit --model")
            model = ""
        if template["resolved_effort"] != row["resolved_effort"]:
            raise VerbError("invalid_request", "the destination changed the stored effort")
        assignments = {"account": template["account"], "resolved_provider": template["resolved_provider"]}
        if requested_provider:
            assignments["requested_provider"] = template["requested_provider"]
        if model:
            assignments.update(requested_model=template["requested_model"], resolved_model=template["resolved_model"])
        result = await self._update_recurring(row, {}, expected_generation=None, transaction=self._recurring_override_tx(
            msg, actor, row, fd, action="set", reason=reason, assignments=assignments,
            result_type="schedule.recurring.update.ok"))
        await self._broadcast_recurring("recurring_updated", str(row["recurring_id"]))
        return result

    def _recurring_override_tx(
        self, msg: dict[str, Any], actor: str, row: dict[str, Any], fd: dict[str, Any], *,
        action: str, reason: str, assignments: dict[str, Any] | None, result_type: str,
    ) -> Callable[[sqlite3.Connection], dict[str, Any]]:
        """Build the override transaction: re-prove the FD, compare-and-set the generation read at lookup,
        and write the change or audited no-op with its receipt."""
        request_id = _valid_uuid(msg.get("request_id"))
        recurring_id = str(row["recurring_id"])
        expected = msg.get("expected_generation")
        payload_sha = _payload_sha(msg)

        def side(value: dict[str, Any]) -> dict[str, Any]:
            return {"provider": value.get("resolved_provider"), "account": value.get("account"),
                    "model": value.get("resolved_model"), "state": value.get("state")}

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                stored = _row(conn.execute(
                    "SELECT * FROM v2_operation_receipts WHERE request_id=? AND phase='row_committed'", (request_id,),
                ).fetchone())
                if stored is not None:
                    self._check_receipt(stored, surface="schedule", verb=FD_OVERRIDE_VERB, actor_kind="seat",
                                        actor_id=actor, payload_sha=payload_sha)
                    conn.rollback()
                    return _decode(stored.get("result_json"), {})
                current = _row(conn.execute(
                    "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", (recurring_id,),
                ).fetchone())
                if current is None or self._bound_primary_fd_tx(conn, msg, actor) != fd:
                    raise VerbError("not_found", "recurring schedule not found")
                if expected is not None and int(expected) != int(current["generation"]):
                    raise VerbError("generation_conflict", "recurring schedule changed; re-read and retry")
                if current["generation"] != row["generation"]:
                    raise VerbError("generation_conflict", "recurring schedule changed; re-read and retry")
                now = datetime.now(timezone.utc)
                timestamp = _iso(now)
                values = dict(assignments or {})
                if action == "set":
                    values["account_owner_json"] = None if values["account"] is None else _compact({
                        "kind": "front_desk", "binding": fd["binding"], "set_by": actor,
                        "set_generation": fd["generation"], "request_id": request_id})
                elif action == "resume":
                    if current["state"] != "active":
                        values["state"] = "active"
                        values["next_fire_at_utc"] = self._next_fire(_decode(current["recurrence_json"], {}), now)
                        if current.get("routing_pause_code"):
                            values["routing_pause_code"] = None
                elif current["state"] != "paused":
                    values["state"] = "paused"
                if values:
                    if self.reviews_ready:
                        reviews.preserve(conn, current, timestamp, "rule_changed", values)
                    values.update(updated_at=timestamp, generation=int(current["generation"]) + 1)
                    conn.execute(
                        "UPDATE v2_recurring_schedules SET " + ",".join(f"{key}=?" for key in values)
                        + " WHERE recurring_id=? AND generation=?",
                        (*values.values(), recurring_id, current["generation"]),
                    )
                after = {**current, **values}
                measured = {
                    "authority": "front_desk", "binding": fd["binding"], "actor_generation": fd["generation"],
                    "creator": current.get("created_by_stream_id"), "reason": reason, "action": action,
                    "outcome": "applied" if values else "noop", "before": side(current), "after": side(after),
                    "generation_before": current["generation"], "generation_after": after["generation"],
                    "prior_template_sha256": _recovery_template_digest(current),
                }
                if action == "set":
                    # Link this switch to the proof it replaces so recovery tags survive it.
                    link = next((receipt for receipt in self._recurring_receipts_tx(conn, recurring_id)
                                 if self._template_link(receipt)), None)
                    measured.update(
                        prior_proof_request_id=link["request_id"] if link else None,
                        configured_recovery_template_sha256=_recovery_template_digest(after),
                        configured_recovery_explicit_spec_ids=self._recurring_recovery_subset_tx(conn, current),
                    )
                result = {
                    "type": result_type, "request_id": request_id,
                    "recurring": _project_recurring(_row(conn.execute(
                        _RECURRING_SELECT + "WHERE r.recurring_id=?", (recurring_id,),
                    ).fetchone())),
                    "receipt_command": self._receipt_command("schedule", request_id, "row_committed"),
                }
                self._insert_receipt_tx(
                    conn, request_id=request_id, phase="row_committed", surface="schedule", verb=FD_OVERRIDE_VERB,
                    actor_kind="seat", actor_id=actor, payload_sha=payload_sha, target_id=recurring_id,
                    measured=measured, result=result, measured_at=timestamp,
                )
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise

        return op

    async def _override_recurring_state(self, msg, actor, row, fd, action):
        replay = await self._override_replay(msg, actor)
        if replay is not None:
            return replay
        reason = self._override_reason(msg)
        result = await self._update_recurring(row, {}, expected_generation=None, transaction=self._recurring_override_tx(
            msg, actor, row, fd, action=action, reason=reason, assignments=None,
            result_type=f"schedule.recurring.{action}.ok"))
        await self._broadcast_recurring(f"recurring_{action}d", str(row["recurring_id"]))
        return result

    async def recurring_pause(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        # Own and FD-alias rules keep today's path; any other rule is an audited FD override.
        row, fd = await self._recurring_target(msg, kind, actor, retirement=True, override=True)
        if fd is not None:
            return await self._override_recurring_state(msg, actor, row, fd, "pause")
        if row["state"] == "paused":
            return {"type": "schedule.recurring.pause.ok", "recurring": _project_recurring(row)}
        updated = await self._update_recurring(
            row, {"state": "paused"}, expected_generation=msg.get("expected_generation"),
            retirement_auth=(msg, kind, actor),
        )
        await self._broadcast_recurring("recurring_paused", str(row["recurring_id"]))
        return {"type": "schedule.recurring.pause.ok", "recurring": _project_recurring(updated)}

    async def recurring_resume(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        row, fd = await self._recurring_target(msg, kind, actor, override=True)
        if fd is not None:
            return await self._override_recurring_state(msg, actor, row, fd, "resume")
        if row["state"] == "active":
            return {"type": "schedule.recurring.resume.ok", "recurring": _project_recurring(row)}
        # Re-arms from now: a paused interval is neither replayed nor counted as missed.
        updated = await self._update_recurring(
            row, {"state": "active", **({"routing_pause_code": None} if row.get("routing_pause_code") else {})},
            expected_generation=msg.get("expected_generation"),
            recompute=_decode(row["recurrence_json"], {}),
        )
        await self._broadcast_recurring("recurring_resumed", str(row["recurring_id"]))
        return {"type": "schedule.recurring.resume.ok", "recurring": _project_recurring(updated)}

    async def recurring_delete(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        recurring_id = str(msg.get("recurring_id") or "")

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._recurring_target_tx(conn, msg, kind, actor, retirement=True)
                if self.reviews_ready:
                    reviews.preserve(conn, row, _now(), "rule_deleted")
                conn.execute("DELETE FROM v2_recurring_schedules WHERE recurring_id=?", (recurring_id,))
                conn.commit()
                return row
            except Exception:
                conn.rollback()
                raise

        async with self.store.front_desk_fence():
            row = await self.store.submit(op)
        await self._broadcast_recurring("recurring_deleted", recurring_id, row=row)
        return {"type": "schedule.recurring.delete.ok", "recurring_id": recurring_id}

    async def recurring_run(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, actor, _ = await self._actor(msg)
        if msg.get("request_id"):
            # Preserve the ordinary transport replay, including after rule removal.
            rid = str(msg.get("recurring_id") or "")
            def scope(c):
                if reviews.one(c, "SELECT 1 FROM v2_recurring_schedules WHERE recurring_id=?", rid):
                    return bool(reviews.policy(c, rid) or reviews.one(c,
                        "SELECT 1 FROM review_requests WHERE actor=? AND request=?", actor,
                        reviews.manual_request(kind, rid, msg["request_id"])))
                # Deleted targets have no mutable authority left. The original
                # authenticated principal may retrieve only their own prior reply.
                return reviews.replay(c, actor, reviews.manual_request(kind, rid, msg["request_id"]), _payload_sha(msg))
            reviewed = self.reviews_ready and await self.store.read_feature(scope)
            if isinstance(reviewed, dict):
                if reviewed["outcome"] == "replay":
                    return reviewed["result"]
                raise VerbError(reviewed["reason"], "recurring run refused: " + reviewed["reason"],
                                state="failed", run=reviewed["run"])
            if not reviewed:
                prior = await self._mutation_replay(
                    msg, phase="routing_run", surface="schedule", actor_kind=kind, actor_id=actor)
                if prior is not None:
                    return prior
        row = await self._recurring_target(msg, kind, actor)
        operation = (msg, kind, actor) if msg.get("request_id") else None
        if operation is None and (row.get("routing_template_json") or row.get("routing_pause_code")):
            _valid_uuid(msg.get("request_id"))
        recurring_id = str(row["recurring_id"])
        await self._broadcast_recurring("recurring_run_requested", recurring_id)
        parent = await self._assistant_parent() if row["parent_mode"] == "assistant" else None
        now = datetime.now(timezone.utc)
        outcome = await self.store.submit(lambda conn: self._materialise_tx(
            conn, recurring_id, now=now, parent_stream=parent, manual=True, operation=operation,
        ))
        if outcome["outcome"] == "replay":
            return outcome["result"]
        if outcome["outcome"] != "materialised":
            if outcome["outcome"] == "refused" and self.reviews_ready:
                await self._broadcast_recurring("recurring_updated", recurring_id)
            reason = outcome.get("reason") or "not_found"
            extra = {"state": "failed", "run": outcome["run"]} if "run" in outcome else {}
            raise VerbError(reason, f"recurring run refused: {reason}", **extra)
        await self._announce_materialised(outcome)
        if operation is not None:
            return outcome["result"]
        updated = await self._recurring_row(recurring_id)
        return {
            "type": "schedule.recurring.run.ok", "recurring": _project_recurring(updated),
            "schedule_id": outcome["schedule_id"],
        }

    def _previous_run_open_tx(self, conn: sqlite3.Connection, rule: dict[str, Any]) -> bool:
        """True while the rule's last materialised row is non-terminal or its child seat is open."""
        last = rule.get("last_schedule_id")
        if not last:
            return False
        row = conn.execute(
            "SELECT s.state,d.child_stream_id FROM v2_schedules s "
            "LEFT JOIN v2_schedule_dispatches d ON d.schedule_id=s.schedule_id AND d.generation=s.generation "
            "WHERE s.schedule_id=?", (last,),
        ).fetchone()
        if row is None:
            return False
        if row["state"] in RECURRING_OPEN_STATES:
            return True
        child = str(row["child_stream_id"] or "")
        if ":" not in child:
            return False
        host, name = child.split(":", 1)
        seat = conn.execute(
            "SELECT status FROM sessions WHERE host=? AND session_name=?", (host, name),
        ).fetchone()
        return seat is not None and seat["status"] == "open"

    def _materialise_tx(
        self, conn: sqlite3.Connection, recurring_id: str, *, now: datetime,
        parent_stream: str | None, manual: bool,
        operation: tuple[dict[str, Any], str, str] | None = None,
        retry: str | None = None,
    ) -> dict[str, Any]:
        """One rule, one transaction: decide (miss/overlap/unbound/fire), insert, advance.

        The occurrence row is copied straight from the admitted template with a
        deterministic ``request_id`` (UNIQUE), so no restart can produce two rows
        for one occurrence; it never re-runs admission or the spec-link check.
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            config = reviews.policy(conn, recurring_id) if self.reviews_ready else None
            manual_key = None
            if manual and config and not operation and not retry:
                raise VerbError("invalid_request", "manual reviews require a request id")
            if operation is not None:
                msg, kind, actor = operation
                self._recurring_target_tx(conn, msg, kind, actor)
                request = _valid_uuid(msg["request_id"])
                if self.reviews_ready:
                    manual_key = f"manual:{kind}:{actor}:{request}"
                    request = reviews.manual_request(kind, recurring_id, request)
                    old = reviews.replay(conn, actor, request, _payload_sha(msg))
                    if old:
                        conn.rollback()
                        return old
                # A pre-enrollment invocation can still own this exact operation.
                # Ordinary receipts are global. Unrelated rules and principals
                # must not occupy a scoped review request.
                legacy = not config or reviews.one(conn, """SELECT 1 FROM v2_operation_receipts
                    WHERE phase='routing_run' AND request_id=? AND target_id=?
                    AND actor_kind=? AND actor_id=?""", msg["request_id"], recurring_id, kind, actor)
                existing = self._replay_receipt_tx(
                    conn, msg, kind=kind, actor=actor, phase="routing_run") if legacy else None
                if existing is not None:
                    conn.rollback()
                    return {"outcome": "replay", "result": existing}
            rule = _row(conn.execute(
                "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", (recurring_id,),
            ).fetchone())
            timestamp = _iso(now)
            if retry:
                prior = reviews.one(conn, "SELECT * FROM review_runs WHERE run=? AND retry_at<=?", retry, timestamp)
                if not prior or prior["rule"] != recurring_id or prior["state"] != "scheduled":
                    conn.rollback()
                    return {"outcome": "noop"}
                if (not rule or not config or rule["state"] != "active"
                        or rule["generation"] != prior["revision"] + 1
                        or prior["schedule"] != rule["last_schedule_id"] or timestamp >= prior["launch_by"]):
                    reviews.fail(conn, prior, timestamp, "retry_cancelled")
                    conn.commit()
                    return {"outcome": "refused"}
            if rule is None or (not manual and rule["state"] != "active"):
                conn.rollback()
                return {"outcome": "noop", "recurring_id": recurring_id}
            schedule_rule = _decode(rule["recurrence_json"], {})
            occurrence = timestamp if manual else str(rule["next_fire_at_utc"])
            if not manual and _from_iso(occurrence) > now:
                conn.rollback()
                return {"outcome": "noop", "recurring_id": recurring_id}
            if config and not retry:
                prior_run = reviews.one(conn, """SELECT * FROM review_runs WHERE rule=?
                    AND state IN ('scheduled','running') LIMIT 1""", recurring_id)
                if prior_run:
                    reviews.reconcile_run(conn, prior_run, timestamp)
                    config = reviews.policy(conn, recurring_id)
            reason = None
            grace = config["launch_s"] if config else RECURRING_LATE_FIRE_GRACE_S
            multiple = config and not manual and self._next_fire(schedule_rule, _from_iso(occurrence)) <= timestamp
            if multiple:
                reviews.preserve(conn, rule, timestamp, "late", {})
                reason = "late"
            elif config and rule["state"] != "active":
                reason = "paused"
            elif not manual and ((now - _from_iso(occurrence)).total_seconds() > grace
                                or config and now >= _from_iso(occurrence) + timedelta(seconds=grace)):
                reason = "late"
            elif self._previous_run_open_tx(conn, rule):
                reason = "previous_run_open"
            elif rule["parent_mode"] == "assistant" and parent_stream is None:
                reason = "parent_unbound"
            if config and not reason:
                primary = reviews.desk(conn)
                if (not primary or primary["stream_id"] != parent_stream
                        or reviews.owner(rule) != config["binding"]
                        or config["binding"] != reviews.authority.configured(conn)["name"]):
                    reason = "parent_unbound"
                elif reviews.one(conn, "SELECT 1 FROM review_gaps WHERE rule=?", recurring_id):
                    reason = "reconciling_history"
                elif reviews.uncertain(conn, recurring_id):
                    reason = "prior_launch_unconfirmed"
                elif reviews.one(conn, """SELECT 1 FROM review_runs WHERE rule=?
                        AND state IN ('scheduled','running') AND run IS NOT ?""", recurring_id, retry):
                    reason = "previous_run_open"
            if reason is not None:
                if retry:
                    reviews.fail(conn, prior, timestamp, reason)
                elif config and not multiple:
                    refused_run = reviews.record(conn, config, rule["generation"], occurrence, timestamp,
                                   manual_key=manual_key, reason=reason, tz=schedule_rule["tz"])
                if manual:
                    refused = {"outcome": "refused", "reason": reason, "recurring_id": recurring_id}
                    if config:
                        refused.update(state="failed", run=prior["run"] if retry else refused_run)
                        if operation:
                            reviews.remember(conn, actor, request, _payload_sha(msg), refused)
                        conn.commit()
                    else:
                        conn.rollback()
                    return refused
                conn.execute(
                    "UPDATE v2_recurring_schedules SET missed_count=missed_count+1,last_missed_at=?,"
                    "last_missed_reason=?,next_fire_at_utc=?,generation=generation+1,updated_at=? "
                    "WHERE recurring_id=?",
                    (timestamp, reason, self._next_fire(schedule_rule, now), timestamp, recurring_id),
                )
                conn.commit()
                return {"outcome": "missed", "reason": reason, "recurring_id": recurring_id}
            request_id = str(uuid.uuid5(
                uuid.UUID(recurring_id), f"retry:{retry}" if retry else
                (manual_key if config and manual else f"manual:{timestamp}" if manual else occurrence),
            ))
            existing = conn.execute(
                "SELECT schedule_id FROM v2_schedules WHERE request_id=?", (request_id,),
            ).fetchone()
            schedule_id = existing["schedule_id"] if existing else f"sched-{uuid.uuid4().hex}"
            parent = None if rule["parent_mode"] == "none" else (
                parent_stream if rule["parent_mode"] == "assistant" else rule["parent_mode"]
            )
            prompt, sha = rule["prompt_b64"], rule["prompt_sha256"]
            if config:
                if retry:
                    conn.execute("UPDATE review_runs SET schedule=?,retry_at=NULL,parent_generation=? WHERE run=?",
                                 (schedule_id, primary["session_generation"], retry))
                else:
                    reviews.record(conn, config, rule["generation"], occurrence, timestamp,
                        schedule=schedule_id, manual_key=manual_key, tz=schedule_rule["tz"],
                        parent_generation=primary["session_generation"])
                run = reviews.one(conn, "SELECT * FROM review_runs WHERE schedule=?", schedule_id)
                body = base64.b64decode(prompt or "", validate=True) + reviews.instructions(run).encode()
                prompt, sha = base64.b64encode(body).decode(), hashlib.sha256(body).hexdigest()
            if existing is None:
                creator = str(rule.get("created_by_stream_id") or "")
                creator_generation = conn.execute(
                    "SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?",
                    creator.split(":", 1),
                ).fetchone() if ":" in creator else None
                conn.execute(
                    "INSERT INTO v2_schedules "
                    "(schedule_id,request_id,owner_service_actor,owner_spec_ids_json,owner_spec_provenance_json,"
                    "parent_stream_id,created_by_stream_id,target_host,role,phase,visibility,"
                    "requested_provider,requested_model,requested_effort,resolved_provider,resolved_model,"
                    "resolved_effort,fires_at_utc,state,generation,prompt_sha256,prompt_b64,created_at,updated_at,"
                    "self_close_on_completion,objective,objective_source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',1,?,?,?,?,?,?,?)",
                    (schedule_id, request_id, RECURRING_OWNER, rule["owner_spec_ids_json"],
                     rule["owner_spec_provenance_json"], parent, rule["created_by_stream_id"],
                     rule["target_host"], rule["role"], rule["phase"], rule["visibility"],
                     rule["requested_provider"], rule["requested_model"], rule["requested_effort"],
                     rule["resolved_provider"], rule["resolved_model"], rule["resolved_effort"],
                     occurrence, sha, prompt, timestamp, timestamp,
                     rule["self_close_on_completion"], rule["objective"], rule["objective_source"]),
                )
                conn.execute("UPDATE v2_schedules SET account=?,account_owner_json=? WHERE schedule_id=?",
                             (rule.get("account"), rule.get("account_owner_json"), schedule_id))
                saved_routing = routing_schedule.template(rule)
                if saved_routing is not None:
                    qa = saved_routing["qa"]
                    conn.execute(
                        "UPDATE v2_schedules SET routing_template_json=?,qa_spec_id=?,qa_surface=?,"
                        "qa_cycle=?,qa_owner_generation=? WHERE schedule_id=?",
                        (rule["routing_template_json"], qa.get("qa_spec_id"), qa.get("qa_surface"),
                         qa.get("qa_cycle"), qa.get("qa_owner_generation"), schedule_id),
                    )
                if rule.get("start_thread_json"):
                    conn.execute("UPDATE v2_schedules SET start_thread_json=? WHERE schedule_id=?",
                                 (rule["start_thread_json"], schedule_id))
                self._insert_receipt_tx(
                    conn, request_id=request_id, phase="row_committed", surface="schedule",
                    verb="schedule.recurring.materialise", actor_kind="service", actor_id=RECURRING_OWNER,
                    payload_sha=hashlib.sha256(_compact(
                        {"recurring_id": recurring_id, "occurrence": occurrence}).encode()).hexdigest(),
                    target_id=schedule_id,
                    measured={"state": "pending", "generation": 1, "recurring_id": recurring_id,
                              "recurring_generation": int(rule["generation"]) + 1,
                              "configured_recovery_owner_stream_id": creator or None,
                              **self._recovery_measurement(dict(conn.execute(
                                  "SELECT * FROM v2_schedules WHERE schedule_id=?", (schedule_id,)).fetchone()),
                                  self._recurring_recovery_subset_tx(conn, rule),
                                  owner_generation=creator_generation[0] if creator_generation else None)},
                    result={"type": "schedule.recurring.materialise.ok",
                            "schedule_id": schedule_id, "recurring_id": recurring_id},
                    measured_at=timestamp,
                )
            advance = (
                {} if manual else {"next_fire_at_utc": self._next_fire(schedule_rule, now)}
            )
            values = {"last_fired_at_utc": occurrence, "last_schedule_id": schedule_id, **advance,
                      "updated_at": timestamp}
            conn.execute(
                "UPDATE v2_recurring_schedules SET "
                + ",".join(f"{key}=?" for key in values) + ",generation=generation+1 WHERE recurring_id=?",
                (*values.values(), recurring_id),
            )
            result = None
            if operation is not None:
                current = _row(conn.execute(
                    _RECURRING_SELECT + "WHERE r.recurring_id=?", (recurring_id,),
                ).fetchone())
                result = {"type": "schedule.recurring.run.ok", "recurring": _project_recurring(self._review_row(conn, current)),
                          "schedule_id": schedule_id,
                          "receipt_command": self._receipt_command("schedule", msg["request_id"], "routing_run")}
                if not config:
                    self._insert_receipt_tx(
                        conn, request_id=msg["request_id"], phase="routing_run", surface="schedule",
                        verb="schedule.recurring.run", actor_kind=kind, actor_id=actor,
                        payload_sha=_payload_sha(msg), target_id=recurring_id, measured_at=timestamp,
                        measured={"schedule_id": schedule_id}, result=result,
                    )
                else:
                    result.pop("receipt_command")
                    result["run"] = run["run"]
                    reviews.remember(conn, actor, request, _payload_sha(msg), {"outcome": "replay", "result": result})
            conn.commit()
            return {"outcome": "materialised", "schedule_id": schedule_id,
                    "recurring_id": recurring_id, "created": existing is None, "result": result}
        except Exception:
            conn.rollback()
            raise

    async def _announce_materialised(self, outcome: dict[str, Any]) -> None:
        if outcome.get("created", True):
            await self._broadcast_schedule_lifecycle("created", str(outcome["schedule_id"]))
        await self._broadcast_recurring("recurring_materialised", str(outcome["recurring_id"]))

    async def materialise_due_recurring(self, now: datetime | None = None) -> int:
        """One pass over due active rules; returns how many were due, or 0 when every one raised."""
        if self.schema_health != "ok":
            return 0
        moment = now or datetime.now(timezone.utc)
        horizon = _iso(moment)

        def due(conn: sqlite3.Connection) -> list[tuple[str, str]]:
            return [(str(row[0]), str(row[1])) for row in conn.execute(
                "SELECT recurring_id,parent_mode FROM v2_recurring_schedules "
                "WHERE state='active' AND next_fire_at_utc<=? ORDER BY next_fire_at_utc,recurring_id LIMIT ?",
                (horizon, RECURRING_DUE_LIMIT),
            ).fetchall()]

        # Each selected rule is only a hint: _materialise_tx re-reads and re-checks it in its transaction.
        try:
            rules = await self.store.read_feature(due)
        except Exception:
            log.exception("recurring due read failed")
            return 0
        parent = await self._assistant_parent() if any(mode == "assistant" for _, mode in rules) else None
        failed = 0
        for recurring_id, _mode in rules:
            try:
                outcome = await self.store.submit(lambda conn, rid=recurring_id: self._materialise_tx(
                    conn, rid, now=moment, parent_stream=parent, manual=False,
                ))
                if outcome["outcome"] == "materialised":
                    await self._announce_materialised(outcome)
                elif outcome["outcome"] == "missed":
                    await self._broadcast_recurring("recurring_missed", recurring_id)
            except Exception:
                failed += 1
                log.exception("recurring materialise failed recurring_id=%s", recurring_id)
        return len(rules) if failed < len(rules) else 0

    async def run_forever(self) -> None:
        await self.recover()
        while True:
            try:
                await self.materialise_due_recurring()
            except Exception:
                log.exception("recurring materialise pass failed")
            try:
                await self.reconcile_reviews()
            except Exception:
                log.exception("recurring review reconciliation failed")
            if self.question_guard is not None:
                # Refresh decisions from the answer store; this also repairs a lost copy.
                try:
                    await self.question_guard.reconcile_pending()
                except Exception:
                    log.exception("question guard reconcile pass failed")
            now = _now()

            def due(conn: sqlite3.Connection) -> tuple[list[str], list[str]] | None:
                ready, changed = due_schedules(conn, now)
                return (ready, changed) if ready or changed else None

            try:
                due_ids, changed = await self.store.read_feature(due) or ([], [])
            except Exception:
                log.exception("scheduled due read failed")
                due_ids, changed = [], []
            changed = set(changed)
            for schedule_id in [*due_ids, *sorted(changed)]:
                try:
                    await self._fire_schedule(schedule_id, defer_only=schedule_id in changed)
                except VerbError:
                    pass
                except Exception:
                    log.exception("scheduled spawn pass failed schedule_id=%s", schedule_id)
            await asyncio.sleep(self.poll_interval_s)
