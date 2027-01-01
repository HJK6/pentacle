"""Durable notification store for the Pentacle notifications foundation.

This is the storage layer for operator-facing notifications produced by the
daemon and its subsystems (schedule failures, recovery prompts, etc.). It is
intentionally self-contained — it does not import the daemon, emit
observability events, or know anything about the WebSocket broadcast layer.
Later stages (chat_streamd wiring + renderer) consume these records; this
module only persists them.

Storage idiom matches ``schedule_store.py`` / ``session_store.py``:

* a SQLite file co-located under ``~/.local/share/pentacle-stream`` with a
  ``PENTACLE_STREAM_NOTIFICATIONS_DB`` env override;
* WAL journal mode (skipped for ``:memory:``);
* ``PRAGMA integrity_check`` on open with a ``NotificationStoreUnhealthy``
  raise so a caller can convert it into an observability event;
* a single ``threading.Lock`` around the shared connection
  (``check_same_thread=False``) so the daemon's asyncio loop and sync callers
  can share it.

Notifications have a small lifecycle. They are born ``open`` and move to
exactly one terminal state when an operator (or the system) resolves them:

    open ──▶ acked        (ack action)
        ├──▶ answered     (yes_no action)
        ├──▶ spawned      (spawn_worker action)
        ├──▶ resolved     (generic resolve)
        └──▶ expired      (TTL elapsed; system-driven)

``dedup_key`` lets a producer collapse repeated notifications about the same
condition into a single ``open`` row (partial unique index on
``(producer, dedup_key) WHERE state='open'``). Re-creating an open dedup row
refreshes its presentation fields rather than inserting a duplicate.

Retention is bounded by ``prune_resolved`` so the table does not grow without
limit. ``open`` rows are never pruned.
"""

from __future__ import annotations

import contextlib
import json
import math
import numbers
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .question_card import (QUESTION_SKIP_TEXT, SAVED_AS, SECRET_DECLINE_VALUE, is_secret_answer_text,
                            CardFormatError, is_secret_card, validate_question_card)
from .notification_errors import ErrorNotificationMixin, init_schema as init_error_schema
from . import secret_view as _secret_view
from .secret_view_store import (SecretViewStoreMixin, asked_audit, closing_audit,
                                init_schema as init_secret_view_schema)


DEFAULT_DB_PATH = Path.home() / ".local/share/pentacle-stream/notifications.db"
DB_PATH_ENV = "PENTACLE_STREAM_NOTIFICATIONS_DB"
RESOLVED_KEEP_ENV = "PENTACLE_NOTIFICATIONS_RESOLVED_KEEP"
RESOLVED_MAX_AGE_DAYS_ENV = "PENTACLE_NOTIFICATIONS_RESOLVED_MAX_AGE_DAYS"

DEFAULT_RESOLVED_KEEP = 200
DEFAULT_RESOLVED_MAX_AGE_DAYS = 30
DEFAULT_RESURFACE_SECONDS = 24 * 60 * 60
DEFAULT_FIRING_HISTORY_LIMIT = 50
DEFAULT_NOTIFICATION_TTL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_CRITICAL_NOTIFICATION_TTL_SECONDS = 30 * 24 * 60 * 60
_SNOOZE_UTC_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)", re.ASCII)


# Notification lifecycle states.
STATE_OPEN = "open"
STATE_ACKED = "acked"
STATE_ANSWERED = "answered"
STATE_SPAWNED = "spawned"
STATE_RESOLVED = "resolved"
STATE_EXPIRED = "expired"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_INDETERMINATE = "indeterminate"

# Everything except ``open``/``running`` is terminal (resolved/closed). The
# store never re-opens a row; resolution is a one-way transition.
TERMINAL_STATES = frozenset(
    {
        STATE_ACKED,
        STATE_ANSWERED,
        STATE_SPAWNED,
        STATE_RESOLVED,
        STATE_EXPIRED,
        STATE_DONE,
        STATE_FAILED,
        STATE_INDETERMINATE,
    }
)
ALL_STATES = frozenset({STATE_OPEN, STATE_RUNNING}) | TERMINAL_STATES

SEVERITIES = frozenset({"info", "warning", "critical"})

# Action kinds an operator can take on an open notification.
ACTION_KINDS = frozenset({"ack", "yes_no", "spawn_worker", "run_command", "resolved"})

# ``resolve_notification`` accepts the operator action kinds plus the generic
# ``resolved`` kind (a dismiss with no specific action attached).
RESOLVE_ACTION_KINDS = (ACTION_KINDS - frozenset({"run_command"})) | frozenset(
    {"resolved"}
)

# action_kind -> terminal state mapping for resolve_notification.
_ACTION_TO_STATE = {
    "ack": STATE_ACKED,
    "yes_no": STATE_ANSWERED,
    "spawn_worker": STATE_SPAWNED,
    "resolved": STATE_RESOLVED,
}


# Columns in stable order for SELECT and dict conversion. Kept module-level so
# tests and schema-introspection callers can assert the shape without touching
# internal state.
NOTIFICATION_COLUMNS = (
    "notification_id",
    "created_at",
    "updated_at",
    "producer",
    "severity",
    "title",
    "body",
    "dedup_key",
    "state",
    "actions",
    "resolution",
    "ttl_seconds",
    "expires_at",
    "resolved_at",
    "answer_to_stream_id",
    "first_fired_at",
    "last_fired_at",
    "firing_count",
    "firing_history",
    "last_resurfaced_at",
)

QUESTION_STATE_OPEN = "open"
QUESTION_STATE_ANSWERED = "answered"
QUESTION_STATE_CONSUMED = "consumed"
QUESTION_STATE_DISMISSED = "dismissed"
QUESTION_STATE_EXPIRED = "expired"
#: Why a plan question closed when its own asker replaced it.
PLAN_SUPERSEDED = "plan_superseded"
QUESTION_STATES = frozenset(
    {
        QUESTION_STATE_OPEN,
        QUESTION_STATE_ANSWERED,
        QUESTION_STATE_CONSUMED,
        QUESTION_STATE_DISMISSED,
        QUESTION_STATE_EXPIRED,
    }
)

AGENT_QUESTION_COLUMNS = (
    "question_id",
    "schema_version",
    "created_at",
    "updated_at",
    "answered_at",
    "producer_stream_id",
    "producer_provider",
    "producer_session_generation",
    "origin_thread_id",
    "spec_id",
    "dedup_key",
    "notification_id",
    "state",
    "envelope",
    "answer",
    "snoozed_until",
)

# D3 (daemon_updates_2026_09): the one-time bounce-A open-question clear stamps
# this marker inside the same write transaction as the expiries, so a retry
# after commit is a no-op and post-clear questions are never swept.
QUESTION_CLEAR_MARKER_A = "daemon_updates_A_question_clear_v1"


def thread_card_consumed(db, card):
    """Consumed is terminal for this exact thread, publisher, asset and revision."""
    return db.execute("""SELECT 1 FROM agent_questions
        WHERE state='consumed' AND origin_thread_id=?
          AND json_extract(envelope,'$.card.kind')='review'
          AND json_extract(envelope,'$.card.subkind')='report'
          AND json_extract(envelope,'$.card.report.stream_id')=?
          AND json_extract(envelope,'$.card.report.asset_id')=?
          AND json_extract(envelope,'$.card.report.revision')=? LIMIT 1""", card).fetchone() is not None


class NotificationStoreError(Exception):
    """Base for notification store errors."""


class NotificationStoreNotStarted(NotificationStoreError):
    """The service has not opened its store yet, or has closed it."""


class NotificationStoreUnhealthy(NotificationStoreError):
    """Raised when ``PRAGMA integrity_check`` fails on store open.

    Callers should translate this into an observability event signalling the
    notification store is unsafe to use.
    """


class NotificationNotFound(NotificationStoreError):
    """Raised when an operation targets a non-existent ``notification_id``."""


class NotificationTerminalState(NotificationStoreError):
    """Raised when ``resolve_notification`` targets an already-resolved row.

    ``args[0]`` carries the current (terminal) state for the caller's
    convenience.
    """


class NotificationResolutionConflict(NotificationStoreError):
    """Raised when a notification id is replayed with different canonical intent."""


class NotificationResolutionInProgress(NotificationStoreError):
    """Raised when an identical external-effect resolution is still claimed."""


class AnswerSourceReused(NotificationStoreError):
    """The verified chat message already answered another question."""


class PlanAnswerRefused(NotificationStoreError, ValueError):
    """A plan question refused an answer or a replacement. ``code`` is the wire error code."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.message = code, message


class InvalidNotification(NotificationStoreError):
    """Raised on invalid create/resolve input (bad severity, action, etc.)."""


class ReportPreflightPassed(Exception):
    """The Submit probe reached the last check before the question write."""


def _default_path() -> str:
    return os.environ.get(DB_PATH_ENV) or str(DEFAULT_DB_PATH)


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _iso_now() -> str:
    """ISO-8601 UTC timestamp with a trailing ``Z``.

    Matches ``schedule_store._utc_now_iso`` so timestamps are uniform across
    the shared pentacle-stream DB ecosystem. All internal comparisons go
    through :func:`_parse_iso`, which tolerates both ``Z`` and explicit
    offsets, so the shape change is purely cosmetic for correctness.
    """
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    # Tolerate a trailing ``Z`` as well as explicit offsets so seeded test
    # timestamps and production values both compare correctly.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso_z(dt: datetime) -> str:
    """Render a datetime as ISO-8601 with a trailing ``Z`` (house shape)."""
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_ttl_seconds(ttl_seconds: Any) -> int | None:
    """Validate ``ttl_seconds`` and normalize "no expiry" to ``None``.

    * ``bool`` is rejected explicitly (``True``/``False`` are ``int`` in
      Python and would otherwise coerce to a ttl of 1/0).
    * negative values are rejected.
    * ``0`` and ``None`` both mean "no expiry" and collapse to ``None`` so the
      stored column reflects intent (NULL) rather than a coerced sentinel.
    """
    if ttl_seconds is None:
        return None
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise InvalidNotification(
            f"ttl_seconds must be an int or None; got {type(ttl_seconds).__name__}"
        )
    if ttl_seconds < 0:
        raise InvalidNotification(f"ttl_seconds must be >= 0; got {ttl_seconds}")
    return ttl_seconds or None


def _default_ttl_seconds_for(severity: str) -> int:
    if severity == "critical":
        return DEFAULT_CRITICAL_NOTIFICATION_TTL_SECONDS
    return DEFAULT_NOTIFICATION_TTL_SECONDS


def _validate_spawn_worker_action(action: dict) -> None:
    if action.get("kind") != "spawn_worker":
        raise InvalidNotification("on_failure must be a spawn_worker action")
    if not action.get("provider"):
        raise InvalidNotification("spawn_worker action requires a 'provider'")
    if not (action.get("prompt") or action.get("spec_id")):
        raise InvalidNotification(
            "spawn_worker action requires one of 'prompt' or 'spec_id'"
        )


def _validate_run_command_action(action: dict) -> None:
    command_id = action.get("command_id")
    if not isinstance(command_id, str) or not command_id.strip():
        raise InvalidNotification("run_command action requires a non-empty 'command_id'")
    if "args" in action and not isinstance(action["args"], dict):
        raise InvalidNotification("run_command action 'args' must be an object")
    if "timeout_seconds" in action:
        timeout_seconds = action["timeout_seconds"]
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, numbers.Real)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise InvalidNotification(
                "run_command action 'timeout_seconds' must be a positive number"
            )
    if "on_failure" in action:
        on_failure = action["on_failure"]
        if not isinstance(on_failure, dict):
            raise InvalidNotification("run_command action 'on_failure' must be an object")
        _validate_spawn_worker_action(on_failure)


def _validate_run_command_result(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise InvalidNotification("run_command result must be a dict")
    required = {
        "command_id",
        "exit_code",
        "stdout_tail",
        "stderr_tail",
        "timed_out",
        "ran_at",
    }
    missing = required - set(result)
    if missing:
        missing_keys = ", ".join(sorted(missing))
        raise InvalidNotification(f"run_command result missing keys: {missing_keys}")
    if not isinstance(result["command_id"], str) or not result["command_id"].strip():
        raise InvalidNotification("run_command result command_id must be non-empty")
    if result["exit_code"] is not None and (
        isinstance(result["exit_code"], bool) or not isinstance(result["exit_code"], int)
    ):
        raise InvalidNotification("run_command result exit_code must be an int or null")
    if not isinstance(result["stdout_tail"], str):
        raise InvalidNotification("run_command result stdout_tail must be a string")
    if not isinstance(result["stderr_tail"], str):
        raise InvalidNotification("run_command result stderr_tail must be a string")
    if not isinstance(result["timed_out"], bool):
        raise InvalidNotification("run_command result timed_out must be a bool")
    if not isinstance(result["ran_at"], str) or not result["ran_at"].strip():
        raise InvalidNotification("run_command result ran_at must be non-empty")
    if "spawned_stream_id" in result and not isinstance(result["spawned_stream_id"], str):
        raise InvalidNotification("run_command result spawned_stream_id must be a string")
    return dict(result)


def _validate_actions(actions: Any) -> list[dict]:
    """Validate and normalize an actions list. Returns a list of dicts.

    Each action must be a dict with ``kind`` in :data:`ACTION_KINDS`. A
    ``spawn_worker`` action must additionally carry ``provider`` and at least
    one of ``prompt`` / ``spec_id``.
    """
    if actions is None:
        return []
    if not isinstance(actions, (list, tuple)):
        raise InvalidNotification("actions must be a list of action dicts")
    normalized: list[dict] = []
    seen_action_ids: set[str] = set()
    for index, action in enumerate(actions):
        if not isinstance(action, dict):
            raise InvalidNotification(f"action must be a dict; got {type(action).__name__}")
        kind = action.get("kind")
        if kind not in ACTION_KINDS:
            raise InvalidNotification(f"invalid action kind: {kind!r}")
        if kind == "spawn_worker":
            _validate_spawn_worker_action(action)
        if kind == "run_command":
            _validate_run_command_action(action)
        normalized_action = dict(action)
        if "action_id" in normalized_action:
            action_id = normalized_action["action_id"]
            if not isinstance(action_id, str) or not action_id.strip():
                raise InvalidNotification("action_id must be a non-empty string")
            action_id = action_id.strip()
        else:
            action_id = f"a{index}"
        if action_id in seen_action_ids:
            raise InvalidNotification(f"duplicate action_id: {action_id!r}")
        seen_action_ids.add(action_id)
        normalized_action["action_id"] = action_id
        normalized.append(normalized_action)
    return normalized


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidNotification(f"{field} must be a non-empty string")
    return value.strip()


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


_ACTOR_PROVENANCE_KEYS = (
    "actor_class",
    "actor_stream_id",
    "actor_client",
    "actor_verified",
    "claimed_by",
)


def _normalize_actor_provenance(value: Any) -> dict[str, Any]:
    """Keep the additive actor fields closed and JSON-safe at the store edge."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InvalidNotification("actor_provenance must be an object")
    normalized: dict[str, Any] = {}
    for key in _ACTOR_PROVENANCE_KEYS:
        if key not in value:
            continue
        item = value[key]
        if key in {"actor_class", "actor_stream_id", "actor_client", "claimed_by"}:
            if item is not None and not isinstance(item, str):
                raise InvalidNotification(f"{key} must be a string or null")
            if isinstance(item, str):
                item = item.strip() or None
        elif key == "actor_verified" and not isinstance(item, bool):
            raise InvalidNotification("actor_verified must be a bool")
        if key == "claimed_by" and item is None:
            continue
        normalized[key] = item
    return normalized


def _with_legacy_actor_provenance(value: dict[str, Any]) -> dict[str, Any]:
    """Expose old rows as unknown/system without rewriting their JSON."""
    normalized = dict(value)
    # ``run_command`` claims are a separate in-progress state and use
    # ``claimed_by``/``claimed_at`` rather than user-resolution ``by``/``at``.
    if "by" not in normalized and "claimed_by" in normalized:
        return normalized
    actor_class = normalized.get("actor_class")
    if not isinstance(actor_class, str) or not actor_class:
        prior_by = normalized.get("by")
        action_kind = str(normalized.get("action_kind") or "")
        normalized["actor_class"] = (
            "system" if prior_by == "system" or action_kind == "expired" else "legacy_unknown"
        )
    normalized.setdefault("actor_stream_id", None)
    normalized.setdefault("actor_client", None)
    normalized.setdefault("actor_verified", False)
    return normalized


def _row_to_dict(row: sqlite3.Row) -> dict:
    """Convert a row into the public dict shape, decoding JSON columns.

    ``actions`` decodes to a list (default ``[]``) and ``resolution`` decodes
    to a dict or ``None``.
    """
    record = dict(row)
    raw_actions = record.get("actions")
    if raw_actions is None or raw_actions == "":
        record["actions"] = []
    else:
        decoded = json.loads(raw_actions)
        record["actions"] = decoded if isinstance(decoded, list) else []
    raw_resolution = record.get("resolution")
    if raw_resolution is None or raw_resolution == "":
        record["resolution"] = None
    else:
        decoded = json.loads(raw_resolution)
        record["resolution"] = (
            _with_legacy_actor_provenance(decoded) if isinstance(decoded, dict) else None
        )
    raw_history = record.get("firing_history")
    if raw_history is None or raw_history == "":
        record["firing_history"] = []
    else:
        decoded = json.loads(raw_history)
        record["firing_history"] = decoded if isinstance(decoded, list) else []
    if record.get("firing_count") is None:
        record["firing_count"] = len(record["firing_history"]) or 1
    record.setdefault("should_resurface", False)
    return record


def _append_firing_history(raw_history: str | None, ts: str) -> tuple[list[str], str]:
    history: list[str] = []
    if raw_history:
        try:
            decoded = json.loads(raw_history)
        except json.JSONDecodeError:
            decoded = []
        if isinstance(decoded, list):
            history = [str(item) for item in decoded if isinstance(item, str) and item]
    history.append(ts)
    history = history[-DEFAULT_FIRING_HISTORY_LIMIT:]
    return history, json.dumps(history, separators=(",", ":"))


def _resurface_due(last_resurfaced_at: str | None, ts: str) -> bool:
    if not last_resurfaced_at:
        return True
    try:
        return (_parse_iso(ts) - _parse_iso(last_resurfaced_at)).total_seconds() >= DEFAULT_RESURFACE_SECONDS
    except (TypeError, ValueError):
        return True


def _question_row_to_dict(row: sqlite3.Row) -> dict:
    record = dict(row)
    if record.get("origin_thread_id") is None:
        record.pop("origin_thread_id", None)
    if record["state"] != QUESTION_STATE_OPEN:
        record["snoozed_until"] = None
    raw_envelope = record.get("envelope")
    if raw_envelope is None or raw_envelope == "":
        record["envelope"] = {}
    else:
        decoded = json.loads(raw_envelope)
        record["envelope"] = decoded if isinstance(decoded, dict) else {}
    raw_answer = record.get("answer")
    if raw_answer is None or raw_answer == "":
        record["answer"] = None
    else:
        decoded = json.loads(raw_answer)
        record["answer"] = (
            _with_legacy_actor_provenance(decoded) if isinstance(decoded, dict) else None
        )
    return record


def _agent_question_response_mode(question: dict) -> str:
    envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
    return str(envelope.get("response_mode") or "")


def _agent_question_option_values(question: dict) -> set[str]:
    envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
    values: set[str] = set()
    for option in envelope.get("options") or []:
        if isinstance(option, dict) and isinstance(option.get("value"), str):
            values.add(str(option["value"]))
    return values


def _validate_agent_question_selections(
    question: dict, selections: Any, note: Any
) -> list[str]:
    if note is not None and not isinstance(note, str):
        raise InvalidNotification("note must be a string")
    if not isinstance(selections, list):
        raise InvalidNotification("selections must be a list")
    normalized = selections[:]
    if not normalized:
        raise InvalidNotification("selections must contain at least one value")
    if any(not isinstance(item, str) or not item for item in normalized):
        raise InvalidNotification("selections must contain non-empty strings")
    if len(set(normalized)) != len(normalized):
        raise InvalidNotification("selections must be unique")
    option_values = _agent_question_option_values(question)
    invalid = [item for item in normalized if item not in option_values]
    if invalid:
        raise InvalidNotification("selections must be option values for the question")
    response_mode = _agent_question_response_mode(question)
    if response_mode == "single_choice" and len(normalized) != 1:
        raise InvalidNotification("single_choice questions require exactly one selection")
    if response_mode == "multi_choice" and len(normalized) < 1:
        raise InvalidNotification("multi_choice questions require at least one selection")
    if response_mode not in {"single_choice", "multi_choice"}:
        raise InvalidNotification("question response_mode is invalid")
    return normalized


def _normalize_agent_question_text(question: dict, answer: dict[str, Any]) -> str:
    text = answer.get("text")
    if not isinstance(text, str):
        raise InvalidNotification("answer text is required")
    if not text.strip():
        raise InvalidNotification("answer text must be non-empty")
    return text


def _derive_agent_question_selections(answer: dict[str, Any]) -> list[str] | None:
    raw_selections = answer.get("selections")
    if raw_selections is not None:
        return raw_selections if isinstance(raw_selections, list) else []
    raw_value = answer.get("value")
    if isinstance(raw_value, dict) and isinstance(raw_value.get("answer"), str):
        return [raw_value["answer"]]
    if isinstance(raw_value, str):
        return [raw_value]
    return None


_SECRET_ANSWER_RECORD_KEYS = ("notification_id", "action_id", "action_kind", "label", "by", "at", "source",
                              *_ACTOR_PROVENANCE_KEYS)


def _is_secret_question(question: dict | None) -> bool:
    envelope = (question or {}).get("envelope")
    return isinstance(envelope, dict) and is_secret_card(envelope.get("card"))


def _normalize_secret_answer(question: dict, answer: dict[str, Any]) -> dict[str, Any]:
    """A secret question's three answers, in their one stored form each: the decline (selection ``none``), the
    shared skip (as ``text`` or ``custom_text``) and the daemon's own ``Saved as <name>`` for this card's name.
    The daemon refuses every other client answer first; here, too, any other content or a note is refused, and
    only the answer's own record keys are kept, so nothing else a caller sent is stored with it."""
    refused = InvalidNotification("a secret question takes only the decline, the skip or Saved as <name>")
    text, custom_text, value = answer.get("text"), answer.get("custom_text"), answer.get("value")
    selections = answer.get("selections")
    if answer.get("note") is not None or selections not in (None, [], [SECRET_DECLINE_VALUE]):
        raise refused
    kept = {key: answer[key] for key in _SECRET_ANSWER_RECORD_KEYS if key in answer}
    if text is not None or custom_text is not None:
        name = question["envelope"]["card"]["secret"]["name"]
        said = text if text is not None else custom_text
        allowed = {QUESTION_SKIP_TEXT, SAVED_AS + name} if text is not None else {QUESTION_SKIP_TEXT}
        if ((text is not None and custom_text is not None) or selections or value is not None
                or not is_secret_answer_text(said) or said not in allowed):
            raise refused
        return {**kept, "selections": [], "text" if text is not None else "custom_text": said, "note": None}
    canonical = {"schema_version": 1, "question_id": question.get("question_id"), "answer": SECRET_DECLINE_VALUE}
    if value not in (None, SECRET_DECLINE_VALUE, {"answer": SECRET_DECLINE_VALUE}, canonical):
        raise refused
    if selections != [SECRET_DECLINE_VALUE] and value is None:
        raise InvalidNotification("answer selections are required")
    return {**kept, "selections": [SECRET_DECLINE_VALUE], "note": None, "value": canonical, "choice": True}


def _legacy_choice_text(envelope: dict, text: str) -> bool:
    """Allow words on ordinary choices saved before allow_custom was canonical."""
    if (envelope.get("allow_custom", False) is not False or text.strip() == QUESTION_SKIP_TEXT
            or envelope.get("response_mode") not in ("single_choice", "multi_choice")
            or envelope.get("context") not in (None, "") or "approval_material_sha256" in envelope):
        return False
    options = envelope.get("options")
    if not isinstance(options, list) or not options or not all(
            isinstance(option, dict) and isinstance(option.get("value"), str) and option["value"].strip()
            for option in options):
        return False
    if "card" not in envelope:
        return True
    try:
        card = validate_question_card(envelope["card"], response_mode=envelope["response_mode"], options=options)
    except CardFormatError:
        return False
    return card["kind"] in ("approval", "decision", "check", "action") and card.get("subkind") != "code"


def _is_secret_view_question(question: dict | None) -> bool:
    envelope = (question or {}).get("envelope")
    return isinstance(envelope, dict) and _secret_view.is_secret_view_card(envelope.get("card"))


_SECRET_VIEW_COMMIT = object()


def _normalize_secret_view_answer(question_id: str, answer: dict[str, Any]) -> dict[str, Any]:
    """The close action can decline. Only the release transaction may record a display outcome."""
    if answer.get("_secret_view_release") is not _SECRET_VIEW_COMMIT:
        canonical = {"schema_version": 1, "question_id": question_id, "answer": _secret_view.DECLINE_VALUE}
        if (answer.get("selections") != [_secret_view.DECLINE_VALUE]
                or answer.get("value") not in (None, _secret_view.DECLINE_VALUE, canonical)
                or any(answer.get(k) is not None for k in ("text", "note", "custom_text"))):
            raise InvalidNotification("only the fixed decline is allowed")
        kept = {key: answer[key] for key in _SECRET_ANSWER_RECORD_KEYS if key in answer}
        return {**kept, "selections": [_secret_view.DECLINE_VALUE], "note": None, "value": canonical, "choice": True}
    text = answer.get("text")
    if (text not in (_secret_view.SHOWN, _secret_view.FAILED)
            or answer.get("selections") not in (None, [])
            or any(answer.get(k) is not None for k in ("value", "custom_text", "note"))):
        raise InvalidNotification("a secret view cannot be answered")
    kept = {key: answer[key] for key in _SECRET_ANSWER_RECORD_KEYS if key in answer}
    return {**kept, "selections": [], "text": text, "note": None}


def _normalize_agent_question_answer(question: dict, answer: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(answer, dict):
        raise InvalidNotification("answer must be an object")
    response_mode = _agent_question_response_mode(question)
    if _is_secret_view_question(question) or answer.get("_secret_view_release") is _SECRET_VIEW_COMMIT:
        if not _is_secret_view_question(question):
            raise InvalidNotification("only a secret view question is answered by a release")
        return _normalize_secret_view_answer(question["question_id"], answer)
    if _is_secret_question(question):
        return _normalize_secret_answer(question, answer)
    note = answer.get("note")
    if note is not None and not isinstance(note, str):
        raise InvalidNotification("note must be a string")
    custom_text = answer.get("custom_text")
    if custom_text is not None:
        if not isinstance(custom_text, str):
            raise InvalidNotification("custom_text must be a string")
        if not custom_text.strip():
            raise InvalidNotification("custom_text must be non-empty")
    if response_mode == "free_text":
        if custom_text is not None:
            raise InvalidNotification("custom_text is only valid for choice questions")
        normalized = dict(answer)
        normalized["text"] = _normalize_agent_question_text(question, answer)
        normalized["note"] = note if note is not None else None
        normalized["selections"] = []
        return normalized
    if answer.get("text") is not None:
        raise InvalidNotification("text is only valid for free_text questions")
    if custom_text is not None:
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        if envelope.get("allow_custom") is not True and not _legacy_choice_text(envelope, custom_text):
            raise InvalidNotification("custom_text is not allowed for this question")
        if response_mode not in {"single_choice", "multi_choice"}:
            raise InvalidNotification("custom_text is only valid for choice questions")
    selections = _derive_agent_question_selections(answer)
    if custom_text is not None and selections == []:
        selections = None
    if selections is None and custom_text is None:
        raise InvalidNotification("answer selections are required")
    normalized_selections = (
        _validate_agent_question_selections(question, selections, note)
        if selections is not None
        else []
    )
    normalized = dict(answer)
    normalized["selections"] = normalized_selections
    normalized["note"] = note if note is not None else None
    if custom_text is not None:
        normalized["custom_text"] = custom_text
    if response_mode == "single_choice" and normalized_selections:
        first = normalized_selections[0]
        normalized.setdefault(
            "value",
            {
                "schema_version": 1,
                "question_id": question.get("question_id"),
                "answer": first,
            },
        )
        if not isinstance(normalized.get("choice"), bool):
            normalized["choice"] = True
    return normalized


def plan_revision_of(question: dict | None) -> str | None:
    """The stored revision of a plan question, None for any other. A plan that no longer reads as one
    gives a revision no answer can match."""
    envelope = question.get("envelope") if isinstance(question, dict) else None
    card = envelope.get("card") if isinstance(envelope, dict) else None
    if not isinstance(card, dict) or "plan" not in card:
        return None
    plan = card["plan"]
    return str(plan.get("revision") or "") if isinstance(plan, dict) else ""


def check_plan_answer(question: dict | None, resolution: dict | None, revision: Any, names: dict[str, Any]) -> str | None:
    """Refuse an answer that does not name exactly the plan this question shows; return the revision it named.

    ``names`` holds the IDs the request named. One of another question, or any answer to a replaced
    question, is stale whatever revision it carries."""
    stored = plan_revision_of(question)
    if stored is None:
        return None
    if (any(value is not None and value != question.get(key) for key, value in names.items())
            or (resolution or {}).get("reason") == PLAN_SUPERSEDED):
        raise PlanAnswerRefused("plan_stale", "this answer belongs to another version of the question; open it again")
    if revision is None:
        raise PlanAnswerRefused("plan_revision_required", "open this question in an updated Pentacle app to read "
                                                          "its plan, then answer there")
    if not stored or revision != stored:
        raise PlanAnswerRefused("plan_stale", "this answer belongs to another version of the plan; open it again")
    return stored


def _canonical_selections(question: dict | None, selections: list[str] | None) -> list[str]:
    values = list(selections or [])
    if not question or not values:
        return values
    envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
    order = {
        str(option.get("value")): index
        for index, option in enumerate(envelope.get("options") or [])
        if isinstance(option, dict) and isinstance(option.get("value"), str)
    }
    return sorted(values, key=lambda value: order.get(value, len(order)))


def _canonical_resolution_intent(
    *,
    notification_id: str,
    action_kind: str,
    action_id: str | None,
    choice: bool | None,
    value: Any,
    selections: list[str] | None,
    text: str | None,
    custom_text: str | None,
    note: str | None,
    effective_spawn_spec: dict[str, Any] | None = None,
    source_message_id: str | None = None,
    plan: dict[str, str] | None = None,
) -> dict[str, Any]:
    intent = {
        "notification_id": notification_id,
        "action_id": action_id,
        "action_kind": action_kind,
        "choice": choice,
        "value": value,
        "selections": list(selections or []),
        "text": text,
        "custom_text": custom_text,
        "note": note,
        "effective_spawn_spec": effective_spawn_spec,
    }
    if source_message_id is not None:
        # A verified chat source is part of the answer's identity: a retry with
        # another source is a conflict, never a silent replay.
        intent["source_message_id"] = source_message_id
    intent.update(plan or {})
    return intent


def _intent_from_resolution(notification_id: str, resolution: dict[str, Any]) -> dict[str, Any]:
    canonical = resolution.get("canonical_intent")
    if isinstance(canonical, dict):
        return canonical
    return _canonical_resolution_intent(
        notification_id=notification_id,
        action_kind=str(resolution.get("action_kind") or ""),
        action_id=resolution.get("action_id") if isinstance(resolution.get("action_id"), str) else None,
        choice=resolution.get("choice") if isinstance(resolution.get("choice"), bool) else None,
        value=resolution.get("value"),
        selections=resolution.get("selections") if isinstance(resolution.get("selections"), list) else None,
        text=resolution.get("text") if isinstance(resolution.get("text"), str) else None,
        custom_text=resolution.get("custom_text") if isinstance(resolution.get("custom_text"), str) else None,
        note=resolution.get("note") if isinstance(resolution.get("note"), str) else None,
        effective_spawn_spec=(
            resolution.get("effective_spawn_spec")
            if isinstance(resolution.get("effective_spawn_spec"), dict)
            else None
        ),
    )


def _notification_resolution_payload(
    notification_id: str,
    resolution: dict[str, Any],
    *,
    terminal_state: str,
) -> dict[str, Any]:
    resolution = _with_legacy_actor_provenance(resolution)
    payload: dict[str, Any] = {
        "notification_id": notification_id,
        "action_kind": str(resolution.get("action_kind") or terminal_state),
        "by": resolution.get("by") or resolution.get("claimed_by") or "system",
        "at": resolution.get("at") or resolution.get("claimed_at"),
        "state": terminal_state,
    }
    for key in (
        "action_id",
        "label",
        "note",
        "choice",
        "selections",
        "custom_text",
        "value",
        "spawned_stream_id",
        "result",
        "actor_class",
        "actor_stream_id",
        "actor_client",
        "actor_verified",
        "claimed_by",
    ):
        if key in resolution:
            payload[key] = resolution[key]
    return payload


class NotificationStore(ErrorNotificationMixin, SecretViewStoreMixin):
    """SQLite-backed durable notification store.

    Thread-safe via a single ``threading.Lock`` around the connection. The
    connection is opened with ``check_same_thread=False`` so the daemon's
    asyncio loop and any sync callers can share it. ``:memory:`` is supported
    for tests (WAL is skipped for it).

    Retention bounds (``resolved_keep`` / ``resolved_max_age_days``) follow the
    precedence: explicit constructor arg > env override > hardcoded default.
    """

    DEFAULT_DB_PATH = DEFAULT_DB_PATH

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        resolved_keep: int | None = None,
        resolved_max_age_days: int | None = None,
    ) -> None:
        self.path = str(path or _default_path())

        if resolved_keep is not None:
            self.resolved_keep = int(resolved_keep)
        else:
            env_keep = _env_int(RESOLVED_KEEP_ENV)
            self.resolved_keep = env_keep if env_keep is not None else DEFAULT_RESOLVED_KEEP

        if resolved_max_age_days is not None:
            self.resolved_max_age_days = int(resolved_max_age_days)
        else:
            env_age = _env_int(RESOLVED_MAX_AGE_DAYS_ENV)
            self.resolved_max_age_days = (
                env_age if env_age is not None else DEFAULT_RESOLVED_MAX_AGE_DAYS
            )

        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._closed = False
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            integrity_rows = self._conn.execute("PRAGMA integrity_check").fetchall()
            integrity = [str(row[0]) for row in integrity_rows]
            if integrity != ["ok"]:
                try:
                    self._conn.close()
                finally:
                    self._closed = True
                raise NotificationStoreUnhealthy(
                    f"sqlite integrity_check failed on {self.path}: {integrity!r}"
                )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    notification_id TEXT NOT NULL PRIMARY KEY,
                    created_at TEXT,
                    updated_at TEXT,
                    producer TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT,
                    dedup_key TEXT,
                    state TEXT NOT NULL,
                    actions TEXT,
                    resolution TEXT,
                    ttl_seconds INTEGER,
                    expires_at TEXT,
                    resolved_at TEXT,
                    answer_to_stream_id TEXT,
                    first_fired_at TEXT,
                    last_fired_at TEXT,
                    firing_count INTEGER,
                    firing_history TEXT,
                    last_resurfaced_at TEXT
                )
                """
            )
            columns = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(notifications)").fetchall()
            }
            if "answer_to_stream_id" not in columns:
                self._conn.execute(
                    "ALTER TABLE notifications ADD COLUMN answer_to_stream_id TEXT"
                )
            for column, ddl in {
                "first_fired_at": "ALTER TABLE notifications ADD COLUMN first_fired_at TEXT",
                "last_fired_at": "ALTER TABLE notifications ADD COLUMN last_fired_at TEXT",
                "firing_count": "ALTER TABLE notifications ADD COLUMN firing_count INTEGER",
                "firing_history": "ALTER TABLE notifications ADD COLUMN firing_history TEXT",
                "last_resurfaced_at": "ALTER TABLE notifications ADD COLUMN last_resurfaced_at TEXT",
            }.items():
                if column not in columns:
                    self._conn.execute(ddl)
            init_error_schema(self._conn)
            init_secret_view_schema(self._conn)
            # Partial unique index: at most one OPEN notification per
            # (producer, dedup_key). Resolved rows are exempt so a new dedup
            # row can be created after the open one is resolved.
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_open_dedup "
                "ON notifications(producer, dedup_key) "
                "WHERE state='open' AND dedup_key IS NOT NULL"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notifications_state "
                "ON notifications(state)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_questions (
                    question_id TEXT NOT NULL PRIMARY KEY,
                    schema_version INTEGER NOT NULL,
                    created_at TEXT,
                    updated_at TEXT,
                    answered_at TEXT,
                    producer_stream_id TEXT,
                    producer_provider TEXT,
                    spec_id TEXT,
                    dedup_key TEXT,
                    notification_id TEXT,
                    state TEXT NOT NULL,
                    envelope TEXT NOT NULL,
                    answer TEXT,
                    producer_session_generation TEXT,
                    snoozed_until TEXT
                )
                """
            )
            # Additive column for existing databases (D3): the verified producer
            # session generation, so a stale/replaced asker's open question is
            # distinguishable and answers cannot target a replacement generation.
            question_columns = {
                str(row["name"])
                for row in self._conn.execute(
                    "PRAGMA table_info(agent_questions)"
                ).fetchall()
            }
            if "producer_session_generation" not in question_columns:
                self._conn.execute(
                    "ALTER TABLE agent_questions "
                    "ADD COLUMN producer_session_generation TEXT"
                )
            if "origin_thread_id" not in question_columns:
                self._conn.execute("ALTER TABLE agent_questions ADD COLUMN origin_thread_id TEXT")
            self._conn.execute("""CREATE INDEX IF NOT EXISTS idx_pending_thread_questions
                ON agent_questions(origin_thread_id)
                WHERE state IN ('open','answered') AND origin_thread_id IS NOT NULL""")
            self._conn.execute("""CREATE INDEX IF NOT EXISTS idx_consumed_report_card
                ON agent_questions(origin_thread_id, json_extract(envelope,'$.card.report.stream_id'),
                    json_extract(envelope,'$.card.report.asset_id'), json_extract(envelope,'$.card.report.revision'))
                WHERE state='consumed' AND origin_thread_id IS NOT NULL""")
            if "snoozed_until" not in question_columns:
                self._conn.execute("ALTER TABLE agent_questions ADD COLUMN snoozed_until TEXT")
            # One-shot markers (D3 bounce-A clear): a marker row means the
            # associated one-time write already committed and must never repeat.
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_markers (
                    marker TEXT NOT NULL PRIMARY KEY,
                    cutoff TEXT,
                    counts TEXT,
                    created_at TEXT
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_questions_notification_id "
                "ON agent_questions(notification_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_questions_producer_stream "
                "ON agent_questions(producer_stream_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_questions_spec_id "
                "ON agent_questions(spec_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_questions_state "
                "ON agent_questions(state)"
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_questions_open_dedup "
                "ON agent_questions(dedup_key) "
                "WHERE state='open' AND dedup_key IS NOT NULL"
            )
            # This connection's own triggers see every write to a question, whichever method makes it.
            self._questions_changed = False
            self._conn.create_function("note_question_change", 0, self._note_question_change)
            for event in ("INSERT", "DELETE", "UPDATE OF state,snoozed_until,spec_id"):
                self._conn.execute(
                    f"CREATE TEMP TRIGGER note_question_{event.split()[0].lower()} AFTER {event} "
                    "ON main.agent_questions BEGIN SELECT note_question_change(); END"
                )
            self._conn.commit()

    def _note_question_change(self) -> None:
        self._questions_changed = True

    def take_questions_changed(self) -> bool:
        """Whether a question changed since the last call. A write that was rolled back may count too."""
        changed, self._questions_changed = self._questions_changed, False
        return changed

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    def create_notification(
        self,
        *,
        producer: str,
        title: str,
        body: str | None = None,
        severity: str = "info",
        dedup_key: str | None = None,
        actions: Iterable[dict] | None = None,
        ttl_seconds: int | None = None,
        answer_to_stream_id: str | None = None,
        notification_id: str | None = None,
        now: str | None = None,
        refuse_privileged_dedup_refresh: bool = False,
    ) -> dict:
        """Create a new ``open`` notification, or refresh an open dedup row.

        Validation:
        * ``producer`` and ``title`` must be non-empty.
        * ``severity`` must be one of ``info`` / ``warning`` / ``critical``.
        * each action (if given) must be a valid action dict.
        * ``ttl_seconds`` must be a non-negative int or ``None``; ``bool`` is
          rejected. ``0`` means explicit "no expiry"; ``None`` gets the
          severity default unless this is an ``agent_question.v1`` notification.

        Dedup: when ``dedup_key`` is given and an ``open`` row already exists
        with the same ``(producer, dedup_key)``, that row's
        ``title``/``body``/``severity``/``actions`` are refreshed and
        ``updated_at`` is bumped (original ``created_at`` and ``state='open'``
        are preserved); the refreshed row is returned without inserting a
        duplicate. The refresh always rewrites ``actions``, so omitting
        ``actions`` on a refresh resets the stored actions to ``[]``. Otherwise
        a new row is inserted.

        ``refuse_privileged_dedup_refresh`` is an internal least-privilege
        guard for non-actionable service producers. Under the same store lock
        as the refresh, it refuses an existing row that has actions, an answer
        target, or a linked question. Normal callers retain the legacy refresh.

        ``now`` (ISO string) is injectable for tests.
        """
        with self._lock:
            self._require_open()
            record = self._create_notification_locked(
                producer=producer, title=title, body=body, severity=severity, dedup_key=dedup_key,
                actions=actions, ttl_seconds=ttl_seconds, answer_to_stream_id=answer_to_stream_id,
                notification_id=notification_id, now=now,
                refuse_privileged_dedup_refresh=refuse_privileged_dedup_refresh)
            self._conn.commit()
            return record

    def _create_notification_locked(
        self,
        *,
        producer: str,
        title: str,
        body: str | None = None,
        severity: str = "info",
        dedup_key: str | None = None,
        actions: Iterable[dict] | None = None,
        ttl_seconds: int | None = None,
        answer_to_stream_id: str | None = None,
        notification_id: str | None = None,
        now: str | None = None,
        refuse_privileged_dedup_refresh: bool = False,
    ) -> dict:
        """`create_notification` without its lock and commit: the caller holds the lock and commits,
        so the notification can be written in one transaction with its question."""
        if not producer:
            raise InvalidNotification("producer must be non-empty")
        if not title:
            raise InvalidNotification("title must be non-empty")
        if severity not in SEVERITIES:
            raise InvalidNotification(f"invalid severity: {severity!r}")
        normalized_actions = _validate_actions(actions)
        ttl_seconds_omitted = ttl_seconds is None
        # Normalize ttl_seconds: reject bool (a stray ``True`` must not coerce
        # to ttl=1) and negatives; 0 means explicit "no expiry" and is stored
        # as NULL so the column reflects intent rather than a coerced sentinel.
        ttl_seconds = _normalize_ttl_seconds(ttl_seconds)
        if ttl_seconds_omitted and producer != "agent_question.v1":
            ttl_seconds = _default_ttl_seconds_for(severity)

        ts = now or _iso_now()
        actions_json = json.dumps(normalized_actions)
        history, history_json = _append_firing_history(None, ts)

        expires_at: str | None = None
        if ttl_seconds is not None:
            expires_at = _iso_z(_parse_iso(ts) + timedelta(seconds=ttl_seconds))

        if dedup_key is not None:
            existing = self._conn.execute(
                "SELECT notification_id, first_fired_at, firing_count, firing_history, "
                "last_resurfaced_at, actions, answer_to_stream_id, "
                "EXISTS(SELECT 1 FROM agent_questions q "
                "WHERE q.notification_id = notifications.notification_id) AS question_bound "
                "FROM notifications WHERE producer = ? AND dedup_key = ? AND state = ?",
                (producer, dedup_key, STATE_OPEN),
            ).fetchone()
            if existing is not None:
                if refuse_privileged_dedup_refresh:
                    try:
                        existing_actions = json.loads(existing["actions"] or "[]")
                    except (TypeError, ValueError):
                        existing_actions = ["malformed"]
                    if (
                        existing_actions
                        or existing["answer_to_stream_id"]
                        or existing["question_bound"]
                    ):
                        raise InvalidNotification(
                            "refusing privileged notification dedup refresh"
                        )
                existing_id = existing["notification_id"]
                history, history_json = _append_firing_history(existing["firing_history"], ts)
                first_fired_at = existing["first_fired_at"] or history[0]
                firing_count = int(existing["firing_count"] or 0) + 1
                should_resurface = _resurface_due(existing["last_resurfaced_at"], ts)
                last_resurfaced_at = ts if should_resurface else existing["last_resurfaced_at"]
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET title = ?, body = ?, severity = ?, actions = ?,
                        updated_at = ?, answer_to_stream_id = ?,
                        first_fired_at = ?, last_fired_at = ?,
                        firing_count = ?, firing_history = ?,
                        last_resurfaced_at = ?
                    WHERE notification_id = ?
                    """,
                    (
                        title,
                        body,
                        severity,
                        actions_json,
                        ts,
                        answer_to_stream_id,
                        first_fired_at,
                        ts,
                        firing_count,
                        history_json,
                        last_resurfaced_at,
                        existing_id,
                    ),
                )
                refreshed = self._get_locked(existing_id)
                refreshed["should_resurface"] = should_resurface
                return refreshed

        nid = notification_id or str(uuid.uuid4())
        self._conn.execute(
            """
            INSERT INTO notifications (
                notification_id, created_at, updated_at, producer, severity,
                title, body, dedup_key, state, actions, resolution,
                ttl_seconds, expires_at, resolved_at, answer_to_stream_id,
                first_fired_at, last_fired_at, firing_count, firing_history,
                last_resurfaced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
            """,
            (
                nid,
                ts,
                ts,
                producer,
                severity,
                title,
                body,
                dedup_key,
                STATE_OPEN,
                actions_json,
                ttl_seconds,
                expires_at,
                answer_to_stream_id,
                ts,
                ts,
                1,
                history_json,
                ts,
            ),
        )
        return self._get_locked(nid)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get_notification(self, notification_id: str) -> dict | None:
        with self._lock:
            self._require_open()
            return self._get_locked(notification_id)

    def get_latest_by_dedup(self, *, producer: str, dedup_key: str) -> dict | None:
        """Return the newest matching row across all lifecycle states."""
        if not producer:
            raise InvalidNotification("producer must be non-empty")
        if not dedup_key:
            raise InvalidNotification("dedup_key must be non-empty")
        with self._lock:
            self._require_open()
            row = self._conn.execute(
                "SELECT notification_id FROM notifications "
                "WHERE producer = ? AND dedup_key = ? "
                "ORDER BY created_at DESC, notification_id DESC LIMIT 1",
                (producer, dedup_key),
            ).fetchone()
            return self._get_locked(str(row["notification_id"])) if row is not None else None

    def list_notifications(
        self,
        states: Iterable[str] | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Return notifications newest-first by ``created_at``.

        ``states`` filters by lifecycle state when given; ``limit`` caps the
        result count when given.

        Unknown state strings raise ``ValueError`` rather than silently
        returning ``[]`` (matches ``schedule_store.list_schedules``), so a
        caller typo surfaces instead of masquerading as "no matches".

        ``limit=None`` means no limit; ``limit=0`` returns an empty list
        (the natural SQLite ``LIMIT 0`` semantics). A negative ``limit``
        raises ``ValueError`` because SQLite treats a negative LIMIT as
        unlimited, which would silently return everything.
        """
        if limit is not None and int(limit) < 0:
            raise ValueError(f"limit must be >= 0 or None; got {limit}")
        cols = ", ".join(NOTIFICATION_COLUMNS)
        sql = f"SELECT {cols} FROM notifications"
        params: list[Any] = []
        if states is not None:
            states_list = list(states)
            for s in states_list:
                if s not in ALL_STATES:
                    raise ValueError(f"unknown notification state: {s!r}")
            if states_list:
                placeholders = ", ".join("?" * len(states_list))
                sql += f" WHERE state IN ({placeholders})"
                params.extend(states_list)
            else:
                # An empty states filter matches nothing.
                return []
        # Tie-break on notification_id (not rowid): SQLite reuses rowids after
        # deletes, so after a prune_resolved a fresh row can take a lower rowid
        # than an older survivor with an identical created_at, inverting the
        # intended newest-first order. notification_id is stable.
        sql += " ORDER BY created_at DESC, notification_id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            self._require_open()
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [_row_to_dict(row) for row in rows]

    def count_open(self) -> int:
        with self._lock:
            self._require_open()
            row = self._conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE state = ?",
                (STATE_OPEN,),
            ).fetchone()
        return int(row[0])

    # ------------------------------------------------------------------
    # Agent questions
    # ------------------------------------------------------------------

    def create_agent_question(
        self,
        *,
        envelope: dict[str, Any],
        origin_thread_id: str | None = None,
        actions: Iterable[dict] | None = None,
        severity: str = "info",
        expire_check: Callable[[], str | None] | None = None,
        supersedes: str | None = None,
        now: str | None = None,
    ) -> dict:
        """Create or refresh a durable ``agent_question.v1`` prompt.

        ``question_id`` is the stable public key. An already-answered question
        is returned as-is; an open question refreshes its linked notification.
        With ``expire_check`` (a secret view card) the notification, the question,
        its `asked` audit row and, when the check names a reason, its expiry and
        closing audit row are
        written in one transaction, and the check runs under the store lock at
        that write: a card whose deadline passed, or whose switch was turned off,
        while it waited is created already expired and is never open for anyone.
        With ``supersedes`` the plan question of that ID is retired and this one is created in one
        transaction: either the old question is open and unanswered, or the new one is, never both or neither.
        """
        actions = list(actions or [])
        question_id = _require_text(envelope.get("question_id"), "question_id")
        title = _require_text(envelope.get("title"), "title")
        body = _require_text(envelope.get("body"), "body")
        raw_dedup_key = envelope.get("dedup_key")
        dedup_key = _optional_text(raw_dedup_key)
        producer_stream_id = _optional_text(envelope.get("producer_stream_id"))
        producer_provider = _optional_text(envelope.get("producer_provider"))
        producer_session_generation = _optional_text(
            envelope.get("producer_session_generation")
        )
        spec_id = _optional_text(envelope.get("spec_id"))
        schema_version = int(envelope.get("schema_version") or 1)
        ttl_seconds = envelope.get("ttl_seconds")
        raw_context = envelope.get("context")
        try:
            handoff_context = json.loads(raw_context) if isinstance(raw_context, str) else raw_context
        except ValueError:
            handoff_context = None
        is_handoff_approval = (
            not dedup_key
            and isinstance(handoff_context, dict)
            and handoff_context.get("schema") == "HandoffModelChangeApprovalV1"
        )
        if is_handoff_approval:
            dedup_key = f"handoff-approval:{question_id}"
        if not dedup_key:
            raise InvalidNotification("dedup_key is required")
        answer_to_stream_id = producer_stream_id
        ts = now or _iso_now()

        if origin_thread_id is not None and (not origin_thread_id or not producer_stream_id
                                             or not producer_session_generation):
            raise InvalidNotification("invalid thread question author")
        existing = self.get_agent_question(question_id)
        if existing and (existing.get("origin_thread_id") or origin_thread_id):
            # Bound questions replay at the service boundary, never refresh in place.
            raise InvalidNotification("prompt_question_immutable_conflict")

        def approval_projection(candidate: dict[str, Any], candidate_actions: object) -> str | None:
            raw_context = candidate.get("context")
            try:
                context = json.loads(raw_context) if isinstance(raw_context, str) else raw_context
            except ValueError:
                context = None
            if not isinstance(context, dict) or context.get("schema") != "HandoffModelChangeApprovalV1":
                return None
            projected = {
                key: candidate.get(key)
                for key in (
                    "question_id", "title", "body", "dedup_key", "producer_stream_id",
                    "producer_provider", "response_mode", "options", "allow_custom",
                    "ttl_seconds", "default_action", "context", "creator",
                )
            }
            projected["actions"] = list(candidate_actions or [])
            return json.dumps(projected, separators=(",", ":"), sort_keys=True)

        if existing is not None:
            old_notification = self.get_notification(str(existing.get("notification_id") or ""))
            old_actions = old_notification.get("actions") if isinstance(old_notification, dict) else []
            previous = approval_projection(
                existing.get("envelope") if isinstance(existing.get("envelope"), dict) else {},
                old_actions,
            )
            proposed = approval_projection(envelope, actions)
            if previous is not None and proposed != previous:
                raise InvalidNotification("prompt_question_immutable_conflict")
        if existing is not None and existing.get("state") != QUESTION_STATE_OPEN:
            return existing
        if existing is not None:
            dedup_key = str(existing.get("dedup_key") or dedup_key)
            envelope = dict(envelope)
            envelope["dedup_key"] = None if is_handoff_approval else dedup_key
            envelope["created_at"] = existing.get("created_at") or envelope.get("created_at")
            envelope["answered_at"] = None
            envelope["answer"] = None
        def conflict_check() -> None:
            conflicting = self._conn.execute(
                "SELECT question_id FROM agent_questions "
                "WHERE dedup_key = ? AND state = ? AND question_id != ?",
                (dedup_key, QUESTION_STATE_OPEN, question_id),
            ).fetchone()
            if conflicting is not None:
                raise InvalidNotification(
                    "dedup_key already belongs to open question_id: "
                    f"{conflicting['question_id']}"
                )

        notification_fields = dict(
            producer="agent_question.v1",
            title=title,
            body=body,
            severity=severity,
            dedup_key=dedup_key,
            actions=actions,
            ttl_seconds=ttl_seconds if isinstance(ttl_seconds, int) else None,
            answer_to_stream_id=answer_to_stream_id,
            now=ts,
        )

        def write_question(record: dict) -> None:
            notification_id = str(record["notification_id"])
            created_at = str(envelope.get("created_at") or ts)
            written = dict(envelope)
            written["created_at"] = created_at
            written["updated_at"] = ts
            written["dedup_key"] = None if is_handoff_approval else dedup_key
            written["answer"] = None
            written["answered_at"] = None
            envelope_json = json.dumps(written, separators=(",", ":"), sort_keys=True)
            self._conn.execute(
                """
                INSERT INTO agent_questions (
                    question_id, schema_version, created_at, updated_at,
                    answered_at, producer_stream_id, producer_provider,
                    producer_session_generation, origin_thread_id, spec_id,
                    dedup_key, notification_id, state, envelope, answer
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(question_id) DO UPDATE SET
                    schema_version = excluded.schema_version,
                    updated_at = excluded.updated_at,
                    producer_stream_id = excluded.producer_stream_id,
                    producer_provider = excluded.producer_provider,
                    producer_session_generation = excluded.producer_session_generation,
                    spec_id = excluded.spec_id,
                    dedup_key = excluded.dedup_key,
                    notification_id = excluded.notification_id,
                    state = excluded.state,
                    envelope = excluded.envelope,
                    answer = NULL,
                    answered_at = NULL
                """,
                (
                    question_id,
                    schema_version,
                    created_at,
                    ts,
                    producer_stream_id,
                    producer_provider,
                    producer_session_generation,
                    origin_thread_id,
                    spec_id,
                    dedup_key,
                    notification_id,
                    QUESTION_STATE_OPEN,
                    envelope_json,
                ),
            )

        def written_question() -> dict | None:
            question = self._get_agent_question_locked(question_id)
            if question is not None and is_handoff_approval:
                question["dedup_key"] = None
            return question

        if expire_check is not None:
            with self._lock:
                self._require_open()
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    conflict_check()
                    if self._conn.execute(
                            "SELECT 1 FROM agent_questions q JOIN secret_view_audit a ON a.question_id=q.question_id "
                            "WHERE q.producer_stream_id=? AND q.state='open' AND a.outcome='asked' LIMIT 1",
                            (producer_stream_id,)).fetchone():
                        raise InvalidNotification("secret_view_already_open")
                    record = self._create_notification_locked(**notification_fields)
                    write_question(record)
                    asked_audit(self._conn, envelope)
                    reason = expire_check()
                    if reason is not None:
                        self._expire_notification_and_question_locked(
                            str(record["notification_id"]), now=ts, extra={"reason": reason})
                    self._conn.commit()
                except BaseException:
                    self._conn.rollback()
                    raise
                return written_question()

        if supersedes is not None:
            with self._lock:
                self._require_open()
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    if self._get_agent_question_locked(question_id) is not None:
                        raise InvalidNotification("prompt_question_immutable_conflict")
                    self._retire_plan_question_locked(supersedes, envelope, origin_thread_id, now=ts)
                    conflict_check()
                    write_question(self._create_notification_locked(**notification_fields))
                    self._conn.commit()
                except BaseException:
                    self._conn.rollback()
                    raise
                return written_question()

        with self._lock:
            self._require_open()
            conflict_check()
        record = self.create_notification(**notification_fields)
        with self._lock:
            self._require_open()
            write_question(record)
            self._conn.commit()
            return written_question()

    def _retire_plan_question_locked(self, question_id: str, successor: dict[str, Any],
                                     origin_thread_id: str | None, *, now: str) -> None:
        """Close an open plan question for the one its own asker replaces it with. Nobody else may do that."""
        question = self._get_agent_question_locked(question_id)
        envelope = (question or {}).get("envelope") or {}

        def author(fields: dict[str, Any], origin: str | None) -> tuple:
            return (_optional_text(fields.get("producer_stream_id")), _optional_text(fields.get("producer_session_generation")),
                    origin, fields.get("_assistant_composite_question_proxy") is True, fields.get("_home_recipients"))

        if question is None or author({**envelope, **{key: question[key] for key in (
                "producer_stream_id", "producer_session_generation")}}, question.get("origin_thread_id")
                                      ) != author(successor, origin_thread_id):
            raise PlanAnswerRefused("question_unauthorized")
        if question["state"] != QUESTION_STATE_OPEN or plan_revision_of(question) is None:
            raise PlanAnswerRefused("plan_supersede_conflict", (
                "the previous question has no plan" if question["state"] == QUESTION_STATE_OPEN
                else "the previous question is already closed; read its answer, then ask a new question"))
        if not self._expire_notification_and_question_locked(
                str(question["notification_id"]), now=now, extra={"reason": PLAN_SUPERSEDED}):
            raise PlanAnswerRefused("plan_supersede_conflict", "the previous question is already closed")

    def thread_cards_consumed(self, cards):
        """Each proof names one bound publication. Consumed is terminal."""
        with self._lock:
            self._require_open()
            return all(thread_card_consumed(self._conn, card) for card in cards)

    def wait_question_history(self, spec_id=None):
        """Minimal history including prompts answered between two tracking passes."""
        with self._lock:
            self._require_open()
            sql = "SELECT spec_id,created_at,state FROM agent_questions WHERE spec_id IS NOT NULL"
            rows = self._conn.execute(sql + " AND spec_id=?", (spec_id,)) if spec_id else self._conn.execute(sql)
            result = {}
            for item, created, state in rows:
                result.setdefault(item, []).append((created, state == QUESTION_STATE_OPEN))
            return result

    def get_agent_question(self, question_id: str) -> dict | None:
        with self._lock:
            self._require_open()
            return self._get_agent_question_locked(question_id)

    def with_question_open(self, question_id: str, fn, *, now: str | None = None):
        """Run ``fn(question, is_open)`` under this store's lock.

        Every answer, cancellation and expiry takes the same lock, so none can commit between the
        check and what ``fn`` writes elsewhere (a design review's comments). Open means the question
        and its notification are open and its deadline, if any, has not passed. ``fn`` must not call
        back into this store.
        """
        with self._lock:
            self._require_open()
            question = self._get_agent_question_locked(question_id)
            is_open = False
            if question is not None and question.get("state") == QUESTION_STATE_OPEN:
                row = self._conn.execute("SELECT state, expires_at FROM notifications WHERE notification_id=?",
                                         (question.get("notification_id"),)).fetchone()
                is_open = (row is not None and row["state"] == STATE_OPEN
                           and (not row["expires_at"] or _parse_iso(row["expires_at"]) > _parse_iso(now or _iso_now())))
            return fn(question, is_open)

    def bound_report_review_exists(self, origin, publisher, asset_id, revision, *, include_open=False):
        """Check a single publication without loading other questions or their answers."""
        with self._lock:
            self._require_open()
            return self._conn.execute("""
                SELECT 1 FROM agent_questions WHERE origin_thread_id=?
                  AND (state IN ('answered','consumed') OR (? AND state='open'))
                  AND json_extract(envelope,'$.card.kind')='review'
                  AND json_extract(envelope,'$.card.subkind')='report'
                  AND json_extract(envelope,'$.card.report.stream_id')=?
                  AND json_extract(envelope,'$.card.report.asset_id')=?
                  AND json_extract(envelope,'$.card.report.revision')=? LIMIT 1""",
                (origin, include_open, publisher, asset_id, revision)).fetchone() is not None

    def get_agent_question_for_notification(self, notification_id: str) -> dict | None:
        with self._lock:
            self._require_open()
            row = self._conn.execute(
                f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} "
                "FROM agent_questions WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            question = _question_row_to_dict(row) if row is not None else None
            if question is not None:
                envelope = question.get("envelope")
                context = envelope.get("context") if isinstance(envelope, dict) else None
                if isinstance(context, dict) and context.get("schema") == "HandoffModelChangeApprovalV1":
                    question["dedup_key"] = None
            return question

    def snooze_agent_question(self, question_id: str, until: str | None) -> tuple[dict, bool, str | None]:
        """Set a return time and permanently clear the linked notification's TTL.

        Returns the question, whether anything changed and the return time it replaced."""
        with self._lock:
            self._require_open()
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                question = self._get_agent_question_locked(question_id)
                if question is None:
                    raise NotificationNotFound(question_id)
                if question["state"] != QUESTION_STATE_OPEN:
                    raise NotificationTerminalState(question["state"])
                previous = question["snoozed_until"]
                if until is None and previous is None:
                    return question, False, previous
                if until is not None:
                    try:
                        if not _SNOOZE_UTC_TIMESTAMP.fullmatch(until):
                            raise ValueError
                        parsed = datetime.fromisoformat(until)
                        if parsed <= _parse_iso(_iso_now()):
                            raise ValueError
                    except (TypeError, ValueError) as exc:
                        raise InvalidNotification("until must be a future UTC timestamp or null") from exc
                    until = _iso_z(parsed)
                    self._conn.execute(
                        "UPDATE notifications SET ttl_seconds=NULL, expires_at=NULL WHERE notification_id=?",
                        (question["notification_id"],),
                    )
                self._conn.execute(
                    "UPDATE agent_questions SET snoozed_until=? WHERE question_id=?",
                    (until, question_id),
                )
                question["snoozed_until"] = until
                return question, True, previous

    def return_due_snoozed_questions(self) -> list[str]:
        """Clear each due open question once and return its notification ID."""
        now = _parse_iso(_iso_now())
        with self._lock:
            self._require_open()
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                rows = self._conn.execute(
                    "SELECT question_id, notification_id, snoozed_until FROM agent_questions "
                    "WHERE state=? AND snoozed_until IS NOT NULL", (QUESTION_STATE_OPEN,),
                )
                due = [row for row in rows if _parse_iso(row["snoozed_until"]) <= now]
                self._conn.executemany(
                    "UPDATE agent_questions SET snoozed_until=NULL WHERE question_id=?",
                    [(row["question_id"],) for row in due],
                )
                return [row["notification_id"] for row in due]

    def stamp_agent_question_answer_operator_auth(
        self, question_id: str, operator_auth: dict[str, Any]
    ) -> dict | None:
        """Server-stamp the answer provenance after a v2 websocket response."""
        with self._lock:
            self._require_open()
            question = self._get_agent_question_locked(question_id)
            if question is None or question.get("state") not in {
                QUESTION_STATE_ANSWERED,
                QUESTION_STATE_CONSUMED,
            }:
                return question
            answer = question.get("answer") if isinstance(question.get("answer"), dict) else {}
            answer = {**answer, "operator_auth": dict(operator_auth)}
            envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
            envelope = {**envelope, "answer": answer}
            self._conn.execute(
                """
                UPDATE agent_questions
                   SET envelope = ?, answer = ?
                 WHERE question_id = ? AND state = ?
                """,
                (
                    json.dumps(envelope, separators=(",", ":"), sort_keys=True),
                    json.dumps(answer, separators=(",", ":"), sort_keys=True),
                    question_id,
                    question["state"],
                ),
            )
            self._conn.commit()
            return self._get_agent_question_locked(question_id)

    def list_agent_questions(
        self,
        *,
        producer_stream_id: str | None = None,
        producer_stream_ids: Iterable[str] | None = None,
        spec_id: str | None = None,
        open_only: bool = False,
        limit: int | None = None,
    ) -> list[dict]:
        if limit is not None and int(limit) < 0:
            raise ValueError(f"limit must be >= 0 or None; got {limit}")
        sql = f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} FROM agent_questions"
        clauses: list[str] = []
        params: list[Any] = []
        stream_ids: list[str] = []
        if producer_stream_ids is not None:
            seen_stream_ids: set[str] = set()
            for value in producer_stream_ids:
                text = str(value or "").strip()
                if not text or text in seen_stream_ids:
                    continue
                seen_stream_ids.add(text)
                stream_ids.append(text)
            if not stream_ids:
                clauses.append("1 = 0")
            else:
                placeholders = ",".join("?" for _ in stream_ids)
                clauses.append(f"producer_stream_id IN ({placeholders})")
                params.extend(stream_ids)
        elif producer_stream_id:
            clauses.append("producer_stream_id = ?")
            params.append(producer_stream_id)
        if spec_id:
            clauses.append("spec_id = ?")
            params.append(spec_id)
        if open_only:
            clauses.append("state = ?")
            params.append(QUESTION_STATE_OPEN)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        if limit is not None:
            sql += " ORDER BY created_at DESC, question_id DESC LIMIT ?"
            params.append(int(limit))
        with self._lock:
            self._require_open()
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        if limit is None:
            # Every matching row is already in this snapshot. Sort references by
            # key so SQLite needn't spill the envelopes and answers to disk.
            # Descending BINARY order on TEXT columns puts blobs first, NULL last.
            def newest(row):
                stamp, identity = row["created_at"], row["question_id"]
                return (isinstance(stamp, bytes), stamp is not None, stamp,
                        isinstance(identity, bytes), identity)

            rows.sort(key=newest, reverse=True)
        return [_question_row_to_dict(row) for row in rows]

    def answer_agent_question_for_notification(
        self, notification_id: str, answer: dict[str, Any], *, now: str | None = None
    ) -> dict | None:
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            row = self._conn.execute(
                f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} "
                "FROM agent_questions WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            if row is None:
                return None
            question = _question_row_to_dict(row)
            if question.get("state") != QUESTION_STATE_OPEN:
                return question
            answer = _normalize_agent_question_answer(question, answer)
            if plan_revision_of(question) is not None:
                # This copies an accepted resolution. It is never a way to answer a plan by itself.
                record = self._get_locked(notification_id)
                resolution = (record or {}).get("resolution") or {}
                revision = check_plan_answer(question, resolution, resolution.get("plan_revision"), {})
                if record["state"] == STATE_OPEN:
                    raise PlanAnswerRefused("plan_revision_required")
                answer["plan_revision"] = revision
            envelope = dict(question.get("envelope") or {})
            envelope["updated_at"] = ts
            envelope["answered_at"] = ts
            envelope["answer"] = answer
            self._conn.execute(
                """
                UPDATE agent_questions
                SET state = ?, updated_at = ?, answered_at = ?, envelope = ?, answer = ?
                WHERE question_id = ?
                """,
                (
                    QUESTION_STATE_ANSWERED,
                    ts,
                    ts,
                    json.dumps(envelope, separators=(",", ":"), sort_keys=True),
                    json.dumps(answer, separators=(",", ":"), sort_keys=True),
                    question["question_id"],
                ),
            )
            self._conn.commit()
            return self._get_agent_question_locked(str(question["question_id"]))

    def consume_answered_agent_question_for_notification(
        self, notification_id: str, *, now: str | None = None
    ) -> dict | None:
        """Mark an answered question consumed after its deterministic tell lands.

        The caller owns the proof that its delivery transaction succeeded.  The
        shared state machine deliberately has no daemon-kind or origin filter:
        ownership belongs at the acting transaction boundary, not in a
        fail-open shared-row classifier.
        """
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            row = self._conn.execute(
                f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} "
                "FROM agent_questions WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            if row is None:
                return None
            question = _question_row_to_dict(row)
            if question.get("state") != QUESTION_STATE_ANSWERED:
                return question
            envelope = dict(question.get("envelope") or {})
            envelope["updated_at"] = ts
            envelope["consumed_at"] = ts
            self._conn.execute(
                """
                UPDATE agent_questions
                SET state = ?, updated_at = ?, envelope = ?
                WHERE question_id = ? AND state = ?
                """,
                (
                    QUESTION_STATE_CONSUMED,
                    ts,
                    json.dumps(envelope, separators=(",", ":"), sort_keys=True),
                    question["question_id"],
                    QUESTION_STATE_ANSWERED,
                ),
            )
            self._conn.commit()
            return self._get_agent_question_locked(str(question["question_id"]))


    def _terminalize_agent_question_for_notification_locked(
        self,
        notification_id: str,
        *,
        state: str,
        resolution: dict[str, Any],
        now: str,
    ) -> dict | None:
        row = self._conn.execute(
            f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} "
            "FROM agent_questions WHERE notification_id = ?",
            (notification_id,),
        ).fetchone()
        if row is None:
            return None
        question = _question_row_to_dict(row)
        if question.get("state") != QUESTION_STATE_OPEN:
            return question
        payload = _notification_resolution_payload(
            notification_id,
            resolution,
            terminal_state=state,
        )
        if not payload.get("at"):
            payload["at"] = now
        envelope = dict(question.get("envelope") or {})
        envelope["updated_at"] = now
        if state == QUESTION_STATE_DISMISSED:
            envelope["answered_at"] = now
            envelope["dismissed_at"] = now
            envelope["dismissal"] = payload
        elif state == QUESTION_STATE_EXPIRED:
            envelope["expired_at"] = now
            envelope["expiry"] = payload
        # Closing a plan without a choice is never kept as an answer to it.
        answered = state == QUESTION_STATE_DISMISSED and plan_revision_of(question) is None
        view_expiry = state == QUESTION_STATE_EXPIRED and _is_secret_view_question(question)
        with self._secret_view_savepoint_locked(view_expiry):
            self._conn.execute(
                """
                UPDATE agent_questions
                SET state = ?, updated_at = ?, answered_at = ?, envelope = ?, answer = ?
                WHERE question_id = ? AND state = ?
                """,
                (
                    state,
                    now,
                    now if state == QUESTION_STATE_DISMISSED else None,
                    json.dumps(envelope, separators=(",", ":"), sort_keys=True),
                    json.dumps(payload, separators=(",", ":"), sort_keys=True) if answered else None,
                    question["question_id"],
                    QUESTION_STATE_OPEN,
                ),
            )
            if view_expiry:
                # Every way a secret view card expires (its deadline, the switch, the asker gone or replaced)
                # passes here, so it ends with its one closing row, in the same transaction.
                closing_audit(self._conn, question, "expired")
        return self._get_agent_question_locked(str(question["question_id"]))

    @contextlib.contextmanager
    def _secret_view_savepoint_locked(self, applies: bool):
        """For a secret view card's expiry only: everything inside happens with its closing row or not at all.
        A failure (the closing row cannot be written) undoes the changes made inside, on this connection, and
        is raised; a later commit cannot keep them without their row. Anything else runs as it always has.

        The savepoint never commits by itself. With no transaction open, a plain one is begun first, as the
        first write would have begun it, so the rows commit at the caller's own commit together with the other
        rows of its batch; if that transaction is ours and the inside fails, it is rolled back whole."""
        if not applies:
            yield
            return
        began = not self._conn.in_transaction
        if began:
            self._conn.execute("BEGIN")
        name = f"secret_view_{uuid.uuid4().hex}"
        self._conn.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            if began:
                self._conn.rollback()
            else:
                self._conn.execute(f"ROLLBACK TO {name}")
                self._conn.execute(f"RELEASE {name}")
            raise
        self._conn.execute(f"RELEASE {name}")

    def secret_view_open_questions(self, *, producer=None) -> list[dict]:
        """The open secret view questions, for their sweep. It only reads, and a row it cannot read is not one,
        so it never fails on a question of any other kind."""
        with self._lock:
            self._require_open()
            found: list[dict] = []
            sql = f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} FROM agent_questions WHERE state = ?"
            args = [QUESTION_STATE_OPEN]
            if producer is not None:
                sql += " AND producer_stream_id = ?"
                args.append(producer)
            for row in self._conn.execute(sql, args).fetchall():
                try:
                    question = _question_row_to_dict(row)
                except Exception:  # noqa: BLE001
                    continue
                if _is_secret_view_question(question):
                    found.append(question)
            return found

    def _is_open_secret_view_pair_locked(self, notification_id: str) -> bool:
        """Whether the open question paired with this notification is a secret view card. It never raises and
        writes nothing: a row it cannot read is not one, and its path runs exactly as before."""
        try:
            row = self._conn.execute(
                "SELECT state, envelope FROM agent_questions WHERE notification_id = ?", (notification_id,),
            ).fetchone()
            return (row is not None and row["state"] == QUESTION_STATE_OPEN
                    and _is_secret_view_question({"envelope": json.loads(row["envelope"])}))
        except Exception:  # noqa: BLE001
            return False

    def reconcile_agent_questions_with_terminal_notifications(
        self, *, now: str | None = None
    ) -> list[str]:
        """Close open question rows whose linked notification is already terminal."""
        ts = now or _iso_now()
        reconciled: list[str] = []
        with self._lock:
            self._require_open()
            rows = self._conn.execute(
                "SELECT question_id, notification_id FROM agent_questions "
                "WHERE state = ? AND notification_id IS NOT NULL",
                (QUESTION_STATE_OPEN,),
            ).fetchall()
            for row in rows:
                notification_id = str(row["notification_id"] or "")
                if not notification_id:
                    continue
                notification = self._get_locked(notification_id)
                if notification is None or notification.get("state") not in TERMINAL_STATES:
                    continue
                resolution = notification.get("resolution")
                if not isinstance(resolution, dict):
                    resolution = {
                        "by": "system",
                        "at": notification.get("resolved_at") or ts,
                        "action_kind": notification.get("state") or "terminal",
                    }
                action_kind = str(resolution.get("action_kind") or "")
                if action_kind == "resolved" and "text" not in resolution:
                    # A secret view question is never dismissed: such a pair closes as expired, with its row.
                    state = (QUESTION_STATE_EXPIRED if self._is_open_secret_view_pair_locked(notification_id)
                             else QUESTION_STATE_DISMISSED)
                elif action_kind == "expired" or notification.get("state") == STATE_EXPIRED:
                    state = QUESTION_STATE_EXPIRED
                else:
                    continue
                updated = self._terminalize_agent_question_for_notification_locked(
                    notification_id,
                    state=state,
                    resolution=resolution,
                    now=str(notification.get("resolved_at") or ts),
                )
                if updated is not None and updated.get("question_id"):
                    reconciled.append(str(updated["question_id"]))
            if reconciled:
                self._conn.commit()
        return reconciled

    # ------------------------------------------------------------------
    # Shared terminalization (D3): TTL, asker close/replacement and the
    # one-shot bounce-A clear all expire the notification AND its paired
    # agent_question through this single helper. Caller holds ``self._lock``
    # and owns the commit.
    # ------------------------------------------------------------------

    def _expire_notification_and_question_locked(
        self,
        notification_id: str,
        *,
        now: str,
        extra: dict[str, Any] | None = None,
    ) -> bool:
        """Move an OPEN notification and its paired open question to expired.

        Preserves already-terminal rows (answers/history are never overwritten):
        a non-open notification is skipped, and the paired-question terminalizer
        only touches an OPEN question. Returns True when the notification row
        itself transitioned open->expired.
        """
        system_resolution: dict[str, Any] = {
            "by": "system",
            "at": now,
            "action_kind": "expired",
            "actor_class": "system",
            "actor_stream_id": None,
            "actor_client": None,
            "actor_verified": False,
        }
        if extra:
            system_resolution.update(extra)
        with self._secret_view_savepoint_locked(self._is_open_secret_view_pair_locked(notification_id)):
            return self._expire_pair_locked(notification_id, system_resolution, now)

    def _expire_pair_locked(self, notification_id: str, system_resolution: dict[str, Any], now: str) -> bool:
        row = self._conn.execute(
            "SELECT state FROM notifications WHERE notification_id = ?",
            (notification_id,),
        ).fetchone()
        transitioned = False
        if row is not None and str(row["state"]) == STATE_OPEN:
            self._conn.execute(
                """
                UPDATE notifications
                SET state = ?, resolution = ?, resolved_at = ?, updated_at = ?
                WHERE notification_id = ? AND state = ?
                """,
                (
                    STATE_EXPIRED,
                    json.dumps(system_resolution),
                    now,
                    now,
                    notification_id,
                    STATE_OPEN,
                ),
            )
            transitioned = True
        self._terminalize_agent_question_for_notification_locked(
            notification_id,
            state=QUESTION_STATE_EXPIRED,
            resolution=system_resolution,
            now=now,
        )
        return transitioned

    def _expire_secret_views_of_owner_locked(self, source: str, source_generation: str, now: str) -> list[str]:
        """Expire the open secret view cards this exact seat asked. They are bound to the generation that
        asked and never follow a successor; each ends with its `expired` audit row, in the caller's transaction.
        Only a secret view card is written. A row whose envelope cannot be read is left to the caller's own
        rules, so this never fails a transfer that would otherwise complete."""
        expired: list[str] = []
        for row in self._conn.execute(
                "SELECT q.notification_id,q.producer_session_generation,q.envelope FROM agent_questions q"
                " JOIN notifications n ON n.notification_id=q.notification_id"
                " WHERE q.producer_stream_id=? AND q.state=? AND n.state=?",
                (source, QUESTION_STATE_OPEN, STATE_OPEN)).fetchall():
            try:
                envelope = json.loads(row["envelope"])
                view = isinstance(envelope, dict) and _secret_view.is_secret_view_card(envelope.get("card"))
            except Exception:  # noqa: BLE001 - not readable as a secret view card
                continue
            if not view:
                continue
            generation = row["producer_session_generation"] or envelope.get("producer_session_generation")
            if generation and generation != source_generation:
                continue
            if self._expire_notification_and_question_locked(
                    row["notification_id"], now=now, extra={"reason": "secret_view_asker_changed"}):
                expired.append(row["notification_id"])
        return expired

    def transfer_open_questions_for_handoff(
        self, source: str, source_generation: str, successor: str, successor_generation: str,
        *, expired_into: list[str] | None = None,
    ) -> list[str]:
        """Move ordinary OPEN question/card pairs atomically, preserving identity.

        Terminal answers and generation-bound approval/proxy authority never move. A secret view card
        is expired with its audit row instead, in the same transaction; its notification id is added to
        ``expired_into`` once that transaction has committed, for the caller to broadcast.
        The caller holds both seats' lifecycle fences until predecessor retirement.
        """
        if not all((source, source_generation, successor, successor_generation)) or source == successor:
            raise InvalidNotification("handoff requires distinct generation-bound seats")
        moved: list[str] = []
        with self._lock:
            self._require_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                expired = self._expire_secret_views_of_owner_locked(source, source_generation, _iso_now())
                rows = self._conn.execute(
                    "SELECT q.question_id,q.notification_id,q.producer_session_generation,q.envelope,"
                    " n.answer_to_stream_id FROM agent_questions q JOIN notifications n"
                    " ON n.notification_id=q.notification_id"
                    " WHERE q.producer_stream_id=? AND q.state=? AND n.state=? AND q.origin_thread_id IS NULL",
                    (source, QUESTION_STATE_OPEN, STATE_OPEN),
                ).fetchall()
                for row in rows:
                    envelope = json.loads(row["envelope"])
                    generation = row["producer_session_generation"] or envelope.get("producer_session_generation")
                    if generation and generation != source_generation:
                        continue
                    context = envelope.get("context")
                    if isinstance(context, str):
                        try:
                            context = json.loads(context)
                        except ValueError:
                            context = None
                    if (envelope.get("_assistant_composite_question_proxy") is True
                            or isinstance(context, dict) and context.get("schema") == "HandoffModelChangeApprovalV1"
                            or _secret_view.is_secret_view_card(envelope.get("card"))):
                        continue
                    if row["answer_to_stream_id"] != source:
                        raise InvalidNotification("handoff question/card owner mismatch")
                    envelope.setdefault("_handoff_origin", {
                        "producer_stream_id": source, "producer_session_generation": generation,
                    })
                    envelope.update(producer_stream_id=successor, producer_session_generation=successor_generation)
                    self._conn.execute(
                        "UPDATE agent_questions SET producer_stream_id=?,producer_session_generation=?,envelope=?"
                        " WHERE question_id=?",
                        (successor, successor_generation, json.dumps(envelope), row["question_id"]),
                    )
                    self._conn.execute("UPDATE notifications SET answer_to_stream_id=? WHERE notification_id=?",
                                       (successor, row["notification_id"]))
                    moved.append(row["notification_id"])
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        if expired_into is not None:
            expired_into.extend(expired)
        return moved

    def _host_transfer_rows_locked(self, part: dict):
        """Use the same exact owners and exclusions for precommit and projection."""
        rows = self._conn.execute(
            'SELECT q.question_id,q.notification_id,q.envelope,q.origin_thread_id,n.answer_to_stream_id,n.resolution '
            'FROM agent_questions q JOIN notifications n USING(notification_id) '
            'WHERE q.producer_stream_id=? AND q.producer_session_generation=?',
            (part['source'], part['source_generation'])).fetchall()
        for row in rows:
            envelope = json.loads(row['envelope'])
            context = envelope.get('context')
            if isinstance(context, str):
                try:
                    context = json.loads(context)
                except ValueError:
                    context = None
            if (row['origin_thread_id'] is not None or envelope.get('_assistant_composite_question_proxy') is True
                    or isinstance(context, dict) and context.get('schema') == 'HandoffModelChangeApprovalV1'
                    or _secret_view.is_secret_view_card(envelope.get('card'))):
                yield row, None, None
                continue
            if row['answer_to_stream_id'] != part['source']:
                raise InvalidNotification('migration question owner mismatch')
            resolution = json.loads(row['resolution'] or '{}')
            delivery = resolution.get('v2_answer_delivery')
            if isinstance(delivery, dict) and (
                    delivery.get('producer_stream_id'), delivery.get('producer_session_generation')
            ) != (part['source'], part['source_generation']):
                raise InvalidNotification('migration answer owner mismatch')
            yield row, envelope, resolution

    def host_transfer_questions(self, parts: list[dict]) -> dict[tuple[str, str, str], bool]:
        """Snapshot every candidate question, including explicit exclusions and late binds."""
        with self._lock:
            self._require_open()
            return {(p['source'], p['source_generation'], row['question_id']): envelope is not None
                    for p in parts for row, envelope, _ in self._host_transfer_rows_locked(p)}

    def project_host_transfers(self, parts: list[dict], *, expired_into: list[str] | None = None) -> int:
        """Idempotent projection of committed exact-generation custody.

        Ordinary questions retain their id, state and accepted answer. Consent
        and proxy questions carry separate authority and are never transferred.
        A secret view card is bound to the generation that asked: it is expired
        with its audit row, never transferred, and its notification id is added
        to ``expired_into`` once the projection has committed.
        The session journal, not this projection, is the authority record.
        """
        changed = 0
        expired: list[str] = []
        with self._lock:
            self._require_open()
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                for part in parts:
                    expired += self._expire_secret_views_of_owner_locked(part['source'], part['source_generation'],
                                                                         _iso_now())
                    for row, envelope, resolution in self._host_transfer_rows_locked(part):
                        if envelope is None:
                            continue
                        envelope.setdefault('_handoff_origin',{
                            'producer_stream_id':part['source'],
                            'producer_session_generation':part['source_generation']})
                        envelope.update(producer_stream_id=part['target'],producer_session_generation=part['target_generation'])
                        delivery = resolution.get('v2_answer_delivery')
                        if isinstance(delivery, dict):
                            delivery.update(producer_stream_id=part['target'],producer_session_generation=part['target_generation'])
                        self._conn.execute('UPDATE agent_questions SET producer_stream_id=?,producer_session_generation=?,envelope=? WHERE question_id=?',
                            (part['target'],part['target_generation'],json.dumps(envelope),row['question_id']))
                        self._conn.execute('UPDATE notifications SET answer_to_stream_id=?,resolution=? WHERE notification_id=?',
                            (part['target'],json.dumps(resolution) if row['resolution'] else row['resolution'],row['notification_id']))
                        changed += 1
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        if expired_into is not None:
            expired_into.extend(expired)
        return changed

    def expire_open_question(self, notification_id: str, *, reason: str, now: str | None = None) -> bool:
        """Expire one open question and its notification, as a question closed elsewhere."""
        with self._lock:
            self._require_open()
            changed = self._expire_notification_and_question_locked(
                notification_id, now=now or _iso_now(), extra={"reason": reason})
            self._conn.commit()
            return changed

    def expire_open_questions_for_producer(
        self,
        producer_stream_id: str,
        *,
        only_generation: str | None = None,
        superseding_generation: str | None = None,
        now: str | None = None,
        reason: str = "asker_closed",
    ) -> list[str]:
        """Expire the open questions asked by a producer whose asker is gone.

        Selection (at most one of the two generation modes):
        - ``only_generation`` — expire only questions stamped with THAT generation
          (or with no generation). Used on a confirmed-dead close so a handoff
          successor already open at a newer generation keeps its own questions.
        - ``superseding_generation`` — expire only questions stamped with a
          DIFFERENT generation (the asker was replaced); the successor's own
          questions survive.
        - neither — expire every open question for the producer.

        Answered/terminal rows are preserved. Returns the notification ids that
        transitioned so the caller can broadcast the terminal cards.
        """
        producer_stream_id = _optional_text(producer_stream_id) or ""
        if not producer_stream_id:
            return []
        only_generation = _optional_text(only_generation) if only_generation is not None else None
        superseding_generation = (
            _optional_text(superseding_generation)
            if superseding_generation is not None else None
        )
        ts = now or _iso_now()
        expired_notification_ids: list[str] = []
        with self._lock:
            self._require_open()
            rows = self._conn.execute(
                "SELECT notification_id, producer_session_generation, envelope "
                "FROM agent_questions "
                "WHERE producer_stream_id = ? AND state = ? AND origin_thread_id IS NULL "
                "AND notification_id IS NOT NULL",
                (producer_stream_id, QUESTION_STATE_OPEN),
            ).fetchall()
            for row in rows:
                # Composite questions belong to a durable lane; the issuer is
                # historical provenance. The daemon validates its current lead
                # on answer/cancel. Closing an issuer during managed handoff
                # must not retire that lane's still-pending decision.
                envelope = json.loads(row["envelope"])
                if envelope.get("_assistant_composite_question_proxy") is True:
                    continue
                nid = str(row["notification_id"] or "")
                if not nid:
                    continue
                stored = _optional_text(row["producer_session_generation"])
                if only_generation is not None:
                    # Expire the closed generation's questions and any generationless
                    # rows; never a distinct successor generation's questions.
                    if stored is not None and stored != only_generation:
                        continue
                elif superseding_generation is not None:
                    if stored is not None and stored == superseding_generation:
                        continue
                if self._expire_notification_and_question_locked(
                    nid, now=ts, extra={"reason": reason}
                ):
                    expired_notification_ids.append(nid)
            if expired_notification_ids:
                self._conn.commit()
        return expired_notification_ids

    def clear_open_agent_questions_once(
        self,
        marker: str = QUESTION_CLEAR_MARKER_A,
        *,
        cutoff: str | None = None,
        now: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """One-shot: expire every stored OPEN agent_question (and its paired
        notification) created at/before ``cutoff``, then stamp ``marker`` in the
        SAME transaction. Idempotent: once the marker exists this is a no-op and
        post-clear questions are never swept. Includes NULL producers and legacy
        ack; preserves terminal answers/history. ``dry_run`` counts without
        writing and never stamps the marker.
        """
        ts = now or _iso_now()
        cutoff_ts = cutoff or ts
        with self._lock:
            self._require_open()
            existing = self._conn.execute(
                "SELECT marker, cutoff, counts, created_at "
                "FROM notification_markers WHERE marker = ?",
                (marker,),
            ).fetchone()
            open_before = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM agent_questions WHERE state = ?",
                    (QUESTION_STATE_OPEN,),
                ).fetchone()[0]
            )
            if existing is not None:
                try:
                    banked = json.loads(existing["counts"]) if existing["counts"] else {}
                except ValueError:
                    banked = {}
                return {
                    "marker": marker,
                    "already": True,
                    "dry_run": bool(dry_run),
                    "cutoff": existing["cutoff"],
                    "cleared": int(banked.get("cleared", 0)),
                    "open_before": open_before,
                    "open_after": open_before,
                }
            due = self._conn.execute(
                "SELECT notification_id FROM agent_questions "
                "WHERE state = ? AND notification_id IS NOT NULL "
                "AND (created_at IS NULL OR created_at <= ?)",
                (QUESTION_STATE_OPEN, cutoff_ts),
            ).fetchall()
            due_ids = [str(r["notification_id"]) for r in due if r["notification_id"]]
            if dry_run:
                return {
                    "marker": marker,
                    "already": False,
                    "dry_run": True,
                    "cutoff": cutoff_ts,
                    "cleared": len(due_ids),
                    "open_before": open_before,
                    "open_after": open_before,
                }
            cleared_ids: list[str] = []
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for nid in due_ids:
                    self._expire_notification_and_question_locked(
                        nid, now=ts, extra={"reason": marker}
                    )
                    cleared_ids.append(nid)
                counts = {"cleared": len(cleared_ids), "open_before": open_before}
                self._conn.execute(
                    "INSERT INTO notification_markers (marker, cutoff, counts, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (marker, cutoff_ts, json.dumps(counts, sort_keys=True), ts),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            open_after = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM agent_questions WHERE state = ?",
                    (QUESTION_STATE_OPEN,),
                ).fetchone()[0]
            )
            return {
                "marker": marker,
                "already": False,
                "dry_run": False,
                "cutoff": cutoff_ts,
                "cleared": len(cleared_ids),
                "cleared_notification_ids": cleared_ids,
                "open_before": open_before,
                "open_after": open_after,
            }

    # ------------------------------------------------------------------
    # Resolve / expire
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _plan_answer_locked(self, notification_id: str, revision: Any, names: dict[str, Any] | None,
                            access: Callable[[dict], bool] | None, withdrawal: bool):
        """Hold one write transaction from the check of a plan answer to its commit.

        The caller's access, the named question and its plan are read inside that transaction, so none of
        them can change before the answer is saved. Yields the fields a plan answer records. Any other
        question runs exactly as before."""
        def question() -> dict | None:
            row = self._conn.execute(
                f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} FROM agent_questions WHERE notification_id = ?",
                (notification_id,)).fetchone()
            return _question_row_to_dict(row) if row is not None else None

        self._require_open()
        if withdrawal or plan_revision_of(question()) is None:
            yield {}
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            current = question()
            if current is not None and access is not None and not access(current):
                raise PlanAnswerRefused("question_unauthorized")
            record = self._get_locked(notification_id)
            stored = check_plan_answer(current, (record or {}).get("resolution"), revision, names or {})
            yield {"plan_revision": stored} if stored is not None else {}
        finally:
            if self._conn.in_transaction:
                self._conn.rollback()

    def resolve_notification(
        self,
        notification_id: str,
        *,
        action_kind: str,
        by: str,
        choice: bool | None = None,
        selections: list[str] | None = None,
        note: str | None = None,
        spawned_stream_id: str | None = None,
        action_id: str | None = None,
        label: str | None = None,
        value: Any | None = None,
        text: str | None = None,
        custom_text: str | None = None,
        effective_spawn_spec: dict[str, Any] | None = None,
        actor_provenance: dict[str, Any] | None = None,
        v2_answer_delivery: dict[str, Any] | None = None,
        expected_question_owner: tuple[str, str | None] | None = None,
        answer_source: dict[str, Any] | None = None,
        before_report_answer: Callable[[dict], None] | None = None,
        report_preflight: bool = False,
        secret_view_release: Callable[[sqlite3.Connection], None] | None = None,
        decline_credential_id: str | None = None,
        plan_revision: Any = None,
        plan_names: dict[str, Any] | None = None,
        plan_access: Callable[[dict], bool] | None = None,
        plan_withdrawal: bool = False,
        now: str | None = None,
    ) -> dict:
        """Resolve an ``open`` notification via an operator/system action.

        ``secret_view_release`` is the daemon's own release of a secret view card (never wire data): it
        records Shown or Failed inside the transaction that spends the approval.

        Every resolution of a plan question names its ``plan_revision``, also a repeated one. Only the
        withdrawal routes pass ``plan_withdrawal``, which never records an answer.

        Raises ``NotificationNotFound`` if the row is missing and
        ``NotificationTerminalState`` if it is already resolved. ``action_kind``
        must be in :data:`RESOLVE_ACTION_KINDS`; for ``yes_no`` the ``choice``
        must be a bool.
        """
        if action_kind not in RESOLVE_ACTION_KINDS:
            raise InvalidNotification(f"invalid action_kind: {action_kind!r}")
        if action_kind == "yes_no" and not isinstance(choice, bool):
            raise InvalidNotification("yes_no resolution requires a bool 'choice'")
        if note is not None and not isinstance(note, str):
            raise InvalidNotification("note must be a string")
        if text is not None and not isinstance(text, str):
            raise InvalidNotification("text must be a string")
        if custom_text is not None and not isinstance(custom_text, str):
            raise InvalidNotification("custom_text must be a string")
        if text is not None and custom_text is not None:
            raise InvalidNotification("text cannot be combined with custom_text")
        if effective_spawn_spec is not None and not isinstance(effective_spawn_spec, dict):
            raise InvalidNotification("effective_spawn_spec must be an object")
        if plan_withdrawal and any(field is not None for field in (choice, selections, text, custom_text)):
            raise InvalidNotification("a withdrawal carries no answer")

        ts = now or _iso_now()
        new_state = _ACTION_TO_STATE[action_kind]
        actor_provenance = _normalize_actor_provenance(actor_provenance)

        resolution: dict[str, Any] = {
            "by": by,
            "at": ts,
            "action_kind": action_kind,
        }
        resolution.update(actor_provenance)
        if choice is not None:
            resolution["choice"] = choice
        if selections is not None:
            resolution["selections"] = selections
        if note is not None:
            resolution["note"] = note
        if spawned_stream_id is not None:
            resolution["spawned_stream_id"] = spawned_stream_id
        if action_id is not None:
            resolution["action_id"] = action_id
        if label is not None:
            resolution["label"] = label
        if value is not None:
            resolution["value"] = value
        if text is not None:
            resolution["text"] = text
        if custom_text is not None:
            resolution["custom_text"] = custom_text
        if effective_spawn_spec is not None:
            resolution["effective_spawn_spec"] = effective_spawn_spec
        source_message_id = None
        if answer_source is not None:
            if not isinstance(answer_source, dict) or not isinstance(answer_source.get("message_id"), str):
                raise InvalidNotification("answer_source must name its message")
            source_message_id = answer_source["message_id"]
            resolution["source"] = answer_source

        with self._lock, self._plan_answer_locked(
                notification_id, plan_revision, plan_names, plan_access, plan_withdrawal) as plan:
            resolution.update(plan)
            row = self._conn.execute(
                "SELECT state, resolution, answer_to_stream_id FROM notifications WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            if row is None:
                raise NotificationNotFound(notification_id)
            if (secret_view_release is None and selections != [_secret_view.DECLINE_VALUE]
                    and self._is_open_secret_view_pair_locked(notification_id)):
                raise InvalidNotification("only the fixed decline is allowed")
            if row["state"] != STATE_OPEN:
                if report_preflight:
                    raise NotificationTerminalState(row["state"])
                existing_resolution = json.loads(row["resolution"] or "{}")
                existing_intent = _intent_from_resolution(notification_id, existing_resolution)
                replay_question_row = self._conn.execute(
                    f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} "
                    "FROM agent_questions WHERE notification_id = ?",
                    (notification_id,),
                ).fetchone()
                replay_question = (
                    _question_row_to_dict(replay_question_row) if replay_question_row is not None else None
                )
                requested_intent = _canonical_resolution_intent(
                    notification_id=notification_id,
                    action_kind=action_kind,
                    action_id=action_id,
                    choice=choice,
                    value=value,
                    selections=_canonical_selections(replay_question, selections),
                    text=text,
                    custom_text=custom_text,
                    note=note,
                    effective_spawn_spec=effective_spawn_spec,
                    source_message_id=source_message_id,
                    plan=plan,
                )
                if existing_intent == requested_intent and row["state"] in TERMINAL_STATES:
                    replayed = self._get_locked(notification_id)
                    replayed["_resolution_replayed"] = True
                    return replayed
                if row["state"] == STATE_RUNNING and existing_intent == requested_intent:
                    raise NotificationResolutionInProgress(notification_id)
                raise NotificationResolutionConflict(notification_id)
            if expected_question_owner is not None:
                current = self._conn.execute(
                    "SELECT producer_stream_id,producer_session_generation FROM agent_questions WHERE notification_id=?",
                    (notification_id,),
                ).fetchone()
                if current is None or tuple(current) != expected_question_owner:
                    raise InvalidNotification("question ownership changed; retry against the current owner")
            question: dict[str, Any] | None = None
            normalized_answer: dict[str, Any] | None = None
            if selections is not None or text is not None or custom_text is not None or (
                note is not None and action_kind != "resolved"
            ):
                question_row = self._conn.execute(
                    f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} "
                    "FROM agent_questions WHERE notification_id = ?",
                    (notification_id,),
                ).fetchone()
                if question_row is not None:
                    question = _question_row_to_dict(question_row)
                    response_mode = _agent_question_response_mode(question)
                    if text is not None:
                        if (response_mode != "free_text" and not _is_secret_question(question)
                                and secret_view_release is None):
                            raise InvalidNotification("text is only valid for free_text questions")
                        normalized_answer = _normalize_agent_question_answer(
                            question,
                            {
                                "notification_id": notification_id,
                                "action_id": action_id or "",
                                "action_kind": action_kind,
                                "label": label or action_kind,
                                "by": by,
                                "at": ts,
                                **actor_provenance,
                                "selections": [],
                                "text": text,
                                "note": note,
                                **({"source": answer_source} if answer_source is not None else {}),
                                **({"_secret_view_release": _SECRET_VIEW_COMMIT} if secret_view_release is not None else {}),
                            },
                        )
                    else:
                        normalized_answer = _normalize_agent_question_answer(
                            question,
                            {
                                "notification_id": notification_id,
                                "action_id": action_id or "",
                                "action_kind": action_kind,
                                "label": label or action_kind,
                                "by": by,
                                "at": ts,
                                **actor_provenance,
                                "selections": selections,
                                "note": note,
                                "custom_text": custom_text,
                                "value": value,
                                "choice": choice,
                                **({"source": answer_source} if answer_source is not None else {}),
                            },
                        )
            if (normalized_answer is None and isinstance(v2_answer_delivery, dict)
                    and isinstance(v2_answer_delivery.get("_answer"), dict)):
                question_row = self._conn.execute(
                    f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} FROM agent_questions WHERE notification_id=?",
                    (notification_id,),
                ).fetchone()
                if question_row is not None:
                    question = _question_row_to_dict(question_row)
                    normalized_answer = _normalize_agent_question_answer(question,
                        {**v2_answer_delivery["_answer"], "at": ts, "by": by, **actor_provenance})
            if secret_view_release is not None and (normalized_answer is None
                                                    or normalized_answer.get("text") not in (_secret_view.SHOWN, _secret_view.FAILED)):
                raise InvalidNotification("invalid secret view outcome")
            if normalized_answer is not None:
                normalized_answer.update(plan)
            canonical_selections = _canonical_selections(question, selections)
            if selections is not None:
                resolution["selections"] = canonical_selections
            canonical_intent = _canonical_resolution_intent(
                notification_id=notification_id,
                action_kind=action_kind,
                action_id=action_id,
                choice=choice,
                value=value,
                selections=canonical_selections,
                text=text,
                custom_text=custom_text,
                note=note,
                effective_spawn_spec=effective_spawn_spec,
                source_message_id=source_message_id,
                plan=plan,
            )
            resolution["canonical_intent"] = canonical_intent
            source_marker = None
            if answer_source is not None:
                source_marker = f"answer_source:{answer_source.get('to_stream_id') or ''}:{source_message_id}"
                if self._conn.execute("SELECT 1 FROM notification_markers WHERE marker=?",
                                      (source_marker,)).fetchone() is not None:
                    raise AnswerSourceReused(source_message_id)
            if normalized_answer is not None and row["answer_to_stream_id"]:
                resolution["delivery_status"] = "pending"
                if v2_answer_delivery is not None:
                    # Internal daemon argument, never copied from a wire payload.
                    # Persist ownership with the answer, before a second store
                    # can enqueue delivery. Replays return before this point.
                    owner = dict(v2_answer_delivery)
                    owner.pop("_answer", None)
                    if (question is None or owner.get("schema") != "v2_notification_answer_v1"
                            or owner.get("producer_stream_id") != question.get("producer_stream_id")
                            or owner.get("notification_id") != notification_id
                            or not owner.get("producer_session_generation")):
                        raise InvalidNotification("invalid v2 answer delivery ownership")
                    owner["canonical_intent"] = canonical_intent
                    resolution["v2_answer_delivery"] = owner
            # After every normal refusal, including answer normalization and source
            # reuse, but before closing the question or consuming a source.
            if report_preflight:
                if normalized_answer is None:
                    raise InvalidNotification("report preflight requires a normalized answer")
                raise ReportPreflightPassed()
            if before_report_answer is not None and normalized_answer is not None:
                # A design review's hook returns the answer text with its stored comment count, and that count.
                text, comments = before_report_answer(normalized_answer) or (None, 0)
                if text and isinstance(normalized_answer.get("custom_text"), str):
                    resolution["custom_text"] = normalized_answer["custom_text"] = text
                if comments:
                    resolution["design_comments"] = comments
            resolution_json = json.dumps(resolution)
            if not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET state = ?, resolution = ?, resolved_at = ?, updated_at = ?
                    WHERE notification_id = ?
                    """,
                    (new_state, resolution_json, ts, ts, notification_id),
                )
                if source_marker is not None:
                    # One-shot: a verified chat message answers one question only.
                    self._conn.execute(
                        "INSERT INTO notification_markers(marker,cutoff,counts,created_at) VALUES (?,?,?,?)",
                        (source_marker, None, json.dumps({"notification_id": notification_id}), ts))
                if normalized_answer is not None and question is not None:
                    envelope = dict(question.get("envelope") or {})
                    envelope.update({"updated_at": ts, "answered_at": ts, "answer": normalized_answer})
                    self._conn.execute(
                        """
                        UPDATE agent_questions
                        SET state = ?, updated_at = ?, answered_at = ?, envelope = ?, answer = ?
                        WHERE question_id = ? AND state = ?
                        """,
                        (
                            QUESTION_STATE_ANSWERED,
                            ts,
                            ts,
                            json.dumps(envelope, separators=(",", ":"), sort_keys=True),
                            json.dumps(normalized_answer, separators=(",", ":"), sort_keys=True),
                            question["question_id"],
                            QUESTION_STATE_OPEN,
                        ),
                    )
                elif action_kind == "resolved" and text is None and custom_text is None:
                    dismissed = question
                    if dismissed is None:  # a bare dismissal reads no question above; read it here
                        found = self._conn.execute(
                            f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} FROM agent_questions WHERE notification_id = ?",
                            (notification_id,)).fetchone()
                        dismissed = _question_row_to_dict(found) if found is not None else None
                    if _is_secret_view_question(dismissed):
                        # Four outcomes only: a secret view card is withdrawn through its audited expiry.
                        raise InvalidNotification("a secret view question is never dismissed")
                    self._terminalize_agent_question_for_notification_locked(
                        notification_id,
                        state=QUESTION_STATE_DISMISSED,
                        resolution=resolution,
                        now=ts,
                    )
                if secret_view_release is not None:
                    secret_view_release(self._conn)
                elif _is_secret_view_question(question):
                    closing_audit(self._conn, question, "declined", credential_id=decline_credential_id)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            return self._get_locked(notification_id)

    def resolve_open_dedup(
        self,
        *,
        producer: str,
        dedup_key: str,
        by: str,
        actor_provenance: dict[str, Any] | None = None,
        expected_notification_id: str | None = None,
        now: str | None = None,
    ) -> dict | None:
        """Resolve the matching open notification if present.

        ``expected_notification_id`` binds callers that authorize a prior
        read to that immutable row. If dedup rollover replaced it before this
        call, the replacement is left open rather than inheriting the prior
        row's authorization.
        """
        if not producer:
            raise InvalidNotification("producer must be non-empty")
        if not dedup_key:
            raise InvalidNotification("dedup_key must be non-empty")
        with self._lock:
            self._require_open()
            if expected_notification_id is None:
                row = self._conn.execute(
                    "SELECT notification_id FROM notifications "
                    "WHERE producer = ? AND dedup_key = ? AND state = ?",
                    (producer, dedup_key, STATE_OPEN),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT notification_id FROM notifications "
                    "WHERE producer = ? AND dedup_key = ? AND state = ? "
                    "AND notification_id = ?",
                    (producer, dedup_key, STATE_OPEN, expected_notification_id),
                ).fetchone()
        if row is None:
            return None
        return self.resolve_notification(
            str(row["notification_id"]),
            action_kind="resolved",
            by=by,
            actor_provenance=actor_provenance,
            plan_withdrawal=True,
            now=now,
        )

    def claim_run_command(
        self,
        notification_id: str,
        *,
        by: str,
        now: str | None = None,
    ) -> dict:
        """Atomically claim an ``open`` run-command notification.

        The claim is the side-effect guard for daemon execution: only the
        caller that transitions ``open`` -> ``running`` should run the command.
        Missing rows raise ``NotificationNotFound``; any non-open state raises
        ``NotificationTerminalState`` carrying the current state.
        """
        ts = now or _iso_now()
        resolution_json = json.dumps(
            {
                "claimed_by": by,
                "claimed_at": ts,
                "action_kind": "run_command",
            }
        )

        with self._lock:
            self._require_open()
            cursor = self._conn.execute(
                """
                UPDATE notifications
                SET state = ?, resolution = ?, updated_at = ?
                WHERE notification_id = ? AND state = ?
                """,
                (STATE_RUNNING, resolution_json, ts, notification_id, STATE_OPEN),
            )
            if cursor.rowcount != 1:
                row = self._conn.execute(
                    "SELECT state FROM notifications WHERE notification_id = ?",
                    (notification_id,),
                ).fetchone()
                if row is None:
                    raise NotificationNotFound(notification_id)
                raise NotificationTerminalState(row["state"])
            self._conn.commit()
            return self._get_locked(notification_id)

    def claim_external_resolution(
        self,
        notification_id: str,
        *,
        canonical_intent: dict[str, Any],
        by: str,
        action_kind: str,
        now: str | None = None,
    ) -> dict[str, Any]:
        if action_kind not in {"spawn_worker", "run_command"}:
            raise InvalidNotification("external resolution action must be spawn_worker or run_command")
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            record = self._get_locked(notification_id)
            if record is None:
                raise NotificationNotFound(notification_id)
            resolution = record.get("resolution") if isinstance(record.get("resolution"), dict) else {}
            if record["state"] != STATE_OPEN:
                existing_intent = _intent_from_resolution(notification_id, resolution)
                if existing_intent != canonical_intent:
                    raise NotificationResolutionConflict(notification_id)
                if record["state"] == STATE_RUNNING:
                    return {"state": "in_progress", "record": record}
                if record["state"] == STATE_INDETERMINATE:
                    return {"state": "indeterminate", "record": record}
                return {"state": "completed", "record": record}
            claim = {
                "claimed_by": by,
                "claimed_at": ts,
                "action_kind": action_kind,
                "resolution_status": "claimed",
                "canonical_intent": canonical_intent,
            }
            cursor = self._conn.execute(
                """
                UPDATE notifications
                SET state = ?, resolution = ?, updated_at = ?
                WHERE notification_id = ? AND state = ?
                """,
                (STATE_RUNNING, json.dumps(claim), ts, notification_id, STATE_OPEN),
            )
            if cursor.rowcount != 1:
                self._conn.rollback()
                raise NotificationResolutionInProgress(notification_id)
            self._conn.commit()
            return {"state": "claimed", "record": self._get_locked(notification_id)}


    def recover_claimed_external_resolutions(
        self,
        *,
        now: str | None = None,
        stale_after_s: float = 0.0,
    ) -> int:
        """Finish abandoned external claims without stealing active work.

        ``stale_after_s=0`` preserves the v1/direct-store recovery contract.
        Daemon startup and the periodic recovery pass provide a positive lease
        age, so a claim updated recently by another worker remains running.
        """
        if stale_after_s < 0:
            raise ValueError("stale_after_s must be non-negative")
        ts = now or _iso_now()
        cutoff = _parse_iso(ts) - timedelta(seconds=float(stale_after_s))
        with self._lock:
            self._require_open()
            rows = self._conn.execute(
                "SELECT notification_id, resolution, updated_at FROM notifications WHERE state = ?",
                (STATE_RUNNING,),
            ).fetchall()
            stale_rows = []
            for row in rows:
                if stale_after_s > 0:
                    try:
                        updated_at = _parse_iso(str(row["updated_at"] or ""))
                    except (TypeError, ValueError):
                        # A malformed lease timestamp cannot prove that work is
                        # active; recover it with an explicit audit reason.
                        updated_at = None
                    if updated_at is not None and updated_at > cutoff:
                        continue
                stale_rows.append(row)
            for row in stale_rows:
                resolution = json.loads(row["resolution"] or "{}")
                resolution.update(
                    {
                        "resolution_status": "indeterminate",
                        "indeterminate_at": ts,
                        "indeterminate_reason": "stale_external_resolution_claim",
                        "recovery_reason": "daemon_restart_or_lease_expired",
                    }
                )
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET state = ?, resolution = ?, resolved_at = ?, updated_at = ?
                    WHERE notification_id = ? AND state = ?
                    """,
                    (
                        STATE_INDETERMINATE,
                        json.dumps(resolution),
                        ts,
                        ts,
                        row["notification_id"],
                        STATE_RUNNING,
                    ),
                )
            self._conn.commit()
            return len(stale_rows)


    def update_delivery_status(
        self,
        notification_id: str,
        *,
        status: str,
        reason: str | None = None,
        next_action: str | None = None,
        now: str | None = None,
    ) -> dict:
        if status not in {"pending", "queued", "failed", "delivered", "unconfirmed"}:
            raise InvalidNotification("invalid notification delivery status")
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            record = self._get_locked(notification_id)
            if record is None:
                raise NotificationNotFound(notification_id)
            resolution = record.get("resolution") if isinstance(record.get("resolution"), dict) else {}
            resolution = dict(resolution)
            resolution["delivery_status"] = status
            resolution["delivery_updated_at"] = ts
            if reason is not None:
                resolution["delivery_reason"] = reason
            if next_action is not None:
                resolution["delivery_next_action"] = next_action
            self._conn.execute(
                "UPDATE notifications SET resolution = ?, updated_at = ? WHERE notification_id = ?",
                (json.dumps(resolution), ts, notification_id),
            )
            self._conn.commit()
            return self._get_locked(notification_id)

    def list_v2_answer_deliveries(self, *, limit: int = 200, after: str = "") -> list[dict]:
        """Page only explicitly owned answers; legacy/shared rows cannot qualify."""
        with self._lock:
            self._require_open()
            rows = self._conn.execute(
                "SELECT notification_id FROM notifications WHERE notification_id > ? "
                "AND json_extract(resolution, '$.v2_answer_delivery.schema') = ? "
                "AND json_extract(resolution, '$.delivery_status') IN ('pending','queued','unconfirmed') "
                "ORDER BY notification_id LIMIT ?",
                (after, "v2_notification_answer_v1", max(1, min(limit, 200))),
            ).fetchall()
            return [self._get_locked(row["notification_id"]) for row in rows]

    def finish_run_command(
        self,
        notification_id: str,
        *,
        terminal_state: str,
        result: dict[str, Any],
        by: str,
        action_id: str | None = None,
        label: str | None = None,
        value: Any | None = None,
        now: str | None = None,
    ) -> dict:
        """Finish a claimed run-command notification as ``done`` or ``failed``."""
        if terminal_state not in {STATE_DONE, STATE_FAILED}:
            raise ValueError(f"terminal_state must be 'done' or 'failed'; got {terminal_state!r}")
        normalized_result = _validate_run_command_result(result)
        ts = now or _iso_now()

        with self._lock:
            self._require_open()
            row = self._conn.execute(
                "SELECT state, resolution FROM notifications WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            if row is None:
                raise NotificationNotFound(notification_id)
            if row["state"] != STATE_RUNNING:
                raise NotificationTerminalState(row["state"])

            resolution: dict[str, Any] = {}
            if row["resolution"]:
                decoded = json.loads(row["resolution"])
                if isinstance(decoded, dict):
                    resolution.update(decoded)
            resolution.update(
                {
                    "by": by,
                    "at": ts,
                    "action_kind": "run_command",
                    "result": normalized_result,
                }
            )
            if action_id is not None:
                resolution["action_id"] = action_id
            if label is not None:
                resolution["label"] = label
            if value is not None:
                resolution["value"] = value
            resolution_json = json.dumps(resolution)
            cursor = self._conn.execute(
                """
                UPDATE notifications
                SET state = ?, resolution = ?, resolved_at = ?, updated_at = ?
                WHERE notification_id = ? AND state = ?
                """,
                (terminal_state, resolution_json, ts, ts, notification_id, STATE_RUNNING),
            )
            if cursor.rowcount != 1:
                current = self._conn.execute(
                    "SELECT state FROM notifications WHERE notification_id = ?",
                    (notification_id,),
                ).fetchone()
                if current is None:
                    raise NotificationNotFound(notification_id)
                raise NotificationTerminalState(current["state"])
            self._conn.commit()
            return self._get_locked(notification_id)

    def expire_due(self, now: str | None = None) -> list[str]:
        """Expire every ``open`` row whose ``expires_at`` is due (``<= now``).

        Returns the ids that transitioned to ``expired``. Expiry is
        system-driven: each expired row gets a
        ``resolution={"by": "system", "action_kind": "expired", ...}``.
        """
        ts = now or _iso_now()
        now_dt = _parse_iso(ts)
        expired_ids: list[str] = []
        with self._lock:
            self._require_open()
            rows = self._conn.execute(
                "SELECT notification_id, expires_at FROM notifications "
                "WHERE state = ? AND expires_at IS NOT NULL",
                (STATE_OPEN,),
            ).fetchall()
            for row in rows:
                if _parse_iso(row["expires_at"]) <= now_dt:
                    expired_ids.append(row["notification_id"])
            skipped: list[str] = []
            for nid in expired_ids:
                system_resolution = {
                    "by": "system",
                    "at": ts,
                    "action_kind": "expired",
                    "actor_class": "system",
                    "actor_stream_id": None,
                    "actor_client": None,
                    "actor_verified": False,
                }
                resolution_json = json.dumps(
                    system_resolution
                )
                view = self._is_open_secret_view_pair_locked(nid)
                try:
                    with self._secret_view_savepoint_locked(view):
                        self._conn.execute(
                            """
                            UPDATE notifications
                            SET state = ?, resolution = ?, resolved_at = ?, updated_at = ?
                            WHERE notification_id = ?
                            """,
                            (STATE_EXPIRED, resolution_json, ts, ts, nid),
                        )
                        self._terminalize_agent_question_for_notification_locked(
                            nid,
                            state=QUESTION_STATE_EXPIRED,
                            resolution=system_resolution,
                            now=ts,
                        )
                except Exception:
                    if not view:
                        raise
                    # A secret view card whose closing row cannot be written stays open, untouched, for its own
                    # sweep; every other card of this sweep expires as it would without it.
                    skipped.append(nid)
            expired_ids = [nid for nid in expired_ids if nid not in skipped]
            if expired_ids:
                self._conn.commit()
        return expired_ids

    # ------------------------------------------------------------------
    # Retention
    # ------------------------------------------------------------------

    def prune_resolved(self, now: str | None = None, *, settled_error_ids: set[str] | None = None) -> int:
        """Bound the size/age of terminal rows. Non-terminal rows are never pruned.

        Among terminal rows, delete:
        * everything beyond the most recent ``resolved_keep`` (ordered by
          ``resolved_at`` DESC, tie-break rowid DESC); and
        * any terminal row whose ``resolved_at`` is older than
          ``resolved_max_age_days``.

        Returns the number of rows deleted. Idempotent: a second call with no
        new data deletes 0.
        """
        ts = now or _iso_now()
        cutoff = _parse_iso(ts) - timedelta(days=self.resolved_max_age_days)
        with self._lock:
            self._require_open()
            # Terminal rows newest-first. resolved_at should always be set for
            # terminal rows, but tolerate NULL by sorting it last. Tie-break on
            # notification_id (not rowid) because rowids are reused after
            # deletes, which would make the keep-N survivor set unstable across
            # successive prunes.
            terminal_placeholders = ", ".join("?" for _ in TERMINAL_STATES)
            rows = self._conn.execute(
                "SELECT notification_id, resolved_at, error_context FROM notifications "
                f"WHERE state IN ({terminal_placeholders}) "
                "ORDER BY (resolved_at IS NULL), resolved_at DESC, notification_id DESC",
                tuple(TERMINAL_STATES),
            ).fetchall()

            to_delete: set[str] = set()
            for index, row in enumerate(rows):
                nid = row["notification_id"]
                # Fail closed without a fresh cross-store delivery readback.
                if row["error_context"] and nid not in (settled_error_ids or set()):
                    continue
                # Keep-N: anything past the most recent resolved_keep is pruned.
                if index >= self.resolved_keep:
                    to_delete.add(nid)
                    continue
                # Age bound: prune rows older than the max age regardless of
                # their keep-N position.
                resolved_at = row["resolved_at"]
                if resolved_at is not None and _parse_iso(resolved_at) < cutoff:
                    to_delete.add(nid)

            if not to_delete:
                return 0
            self._conn.executemany(
                "DELETE FROM notifications WHERE notification_id = ?",
                [(nid,) for nid in to_delete],
            )
            self._conn.commit()
        return len(to_delete)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("notification store is closed")

    def _get_locked(self, notification_id: str) -> dict | None:
        row = self._conn.execute(
            f"SELECT {', '.join(NOTIFICATION_COLUMNS)} "
            "FROM notifications WHERE notification_id = ?",
            (notification_id,),
        ).fetchone()
        return _row_to_dict(row) if row else None

    def _get_agent_question_locked(self, question_id: str) -> dict | None:
        row = self._conn.execute(
            f"SELECT {', '.join(AGENT_QUESTION_COLUMNS)} "
            "FROM agent_questions WHERE question_id = ?",
            (question_id,),
        ).fetchone()
        if row is None:
            return None
        question = _question_row_to_dict(row)
        envelope = question.get("envelope")
        context = envelope.get("context") if isinstance(envelope, dict) else None
        if isinstance(context, dict) and context.get("schema") == "HandoffModelChangeApprovalV1":
            # The internal question-id dedup key is deliberately not part of
            # the strict, operator-visible approval envelope.
            question["dedup_key"] = None
        return question


def open_store(path: str | os.PathLike[str] | None = None) -> NotificationStore:
    return NotificationStore(path)
