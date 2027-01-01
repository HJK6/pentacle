"""notify.py - questions (`prompt.*`) + notifications/updates, LIFTED from v1.

Per `v1_code_reuse_map.md` these subsystems are healthy in prod (operator
testimony; B11 already fixed in v1), so this is a migration, not a rewrite:

  - The store is the shared `notifications_store.NotificationStore` under
    `services/_shared/`. It owns `notifications.db` + the `agent_questions` table, the dedup unique
    index, TTL/expiry, the state machine, and the client-record shapes. A prompt
    question is one notification row (`producer='agent_question.v1'`) plus a
    linked durable question row - the "Updates card" mobile renders.
  - The handler orchestration + serialization (`_serialize_notification_for_client`,
    `_notification_answer_payload`, the prompt/notification verb dispatch, the
    push gate) are lifted from `chat_streamd.py` and adapted at ONE seam only:
    **I/O placement** (`v1_code_reuse_map.md` cross-cutting rule). The synchronous
    store runs behind a single worker thread (never on the loop), and the
    answer-back that v1 pushed through its peer-queue subsystem is delivered
    through v2's one injection path (`comms.tell`) instead.

Wire parity is therefore free and verified against the consumers: mobile renders
the `notification` push (`producer`/`severity`/`title`/`body`/`actions[kind,
action_id,label]`/`resolution`) and answers with `notification.resolve`
(`pentacle-mobile` `pentacleStream.ts`); agents ask with `prompt.ask` and await
the answer with `notification.await` (`agent-orch prompt`).

Expiry loop rules (spec constraint / loop rule 2): cadence
(`--notification-expiry-interval-s`), per-pass cap on rows post-processed,
backoff on failure, kill switch `--disable-notification-expiry`.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager, nullcontext

from error_adapters import FAMILY_CODES, adapt
import asyncio
import contextlib
import copy
import functools
import hashlib
import json
import logging
import os
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

SERVICES_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICES_ROOT))

from _shared import design_review
from _shared.report_review import ReviewError
from _shared import secret_view as sv
from secret_view_ask import SecretViewNotify
from _shared.question_card import (
    CardFormatError, DESIGN_ID, QUESTION_SKIP_TEXT, SECRET_DECLINE_VALUE, check_report_at_ask, collect_blobs,
    option_extras, validate_question_card,
)
from _shared.notifications_store import (
    AnswerSourceReused,
    InvalidNotification,
    NotificationNotFound,
    NotificationResolutionConflict,
    NotificationResolutionInProgress,
    ReportPreflightPassed,
    NotificationStore,
    NotificationStoreError,
    NotificationStoreNotStarted,
    NotificationStoreUnhealthy,
    NotificationTerminalState,
    PlanAnswerRefused,
    QUESTION_STATE_OPEN,
    QUESTION_STATES,
    TERMINAL_STATES,
    check_plan_answer,
    plan_revision_of,
)
import thread_assets
from secret_entry import SecretEntry
from v2_runtime import env_number
from message_envelopes import build_message_envelope
from outbound_notices import (
    NOTICE_KIND_NOTIFICATION_ANSWER, NOTICE_KIND_NOTIFICATION_SNOOZED, NOTICE_KIND_NOTIFICATION_SUPERSEDED,
    NoticeDecision, OutboundNoticeConflict,
)
import voice_answers as voice_answers_v1

log = logging.getLogger("chat_streamd_v2.notify")

DEFAULT_NOTIFICATIONS_DB = str(Path.home() / ".local/share/pentacle-stream/notifications.db")
HELLO_SNAPSHOT_NOTIFICATIONS_LIMIT = 100
#: Summary-mode (mobile) clients get a small hello/reconnect notification page and
#: backfill the rest via `notification.list`. A full 100-row page is ~157 KB and,
#: re-sent on every reconnect, head-of-line-blocks the focused-liveness pong on a
#: slow link past the client's 1 s probe window -> 4000 focused_heartbeat_timeout
#: churn (spec_example_2026_01). Per-subscription:
#: full-mode (desktop) keeps 100.
SUMMARY_SNAPSHOT_NOTIFICATIONS_LIMIT = 20
DEFAULT_NOTIFICATION_RECOVERY_STALE_AFTER_S = 300.0
#: Default page cap when `notification.list` omits `limit`. v1 (and this lift)
#: applied NO default: a bare `notification.list` returned every row, which on
#: prod is 1.6k rows / >1MiB (the payload-bloat this closes). Both real
#: consumers already send `limit:100` — mobile `useNotifications.ts` and desktop
#: `notifications.js` — so bounding a *bare* call to the same 100 changes only
#: unbounded callers (CLI, harness, stale builds), never mobile/desktop wire
#: behaviour. `states` is deliberately NOT defaulted: mobile omits it on purpose
#: to fetch all states (terminal cards in the Updates feed), so a default state
#: filter WOULD change mobile. An explicit `limit` (any size) still lists fully.
DEFAULT_NOTIFICATION_LIST_LIMIT = 100
ANSWER_BACK_MAX_CHARS = 800
ANSWERED_QUESTION_RECOVERY_LIMIT = 100
ANSWER_TELL_ID_PREFIX = "notification-answer-"
FIXED_SYSTEM_PRODUCER_STREAM_ID = "altum-bot-cd"
#: Fixed daemon-owned principal for warning/critical cards from any other producer.
OPERATOR_NOTIFY_PRINCIPAL = "system:operator-notify"
_AGENT_QUESTION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
#: D3 (daemon_updates_2026_09): ack is deleted from accepted modes. A question
#: is a choice (single/multi) or pure free text; every mode admits free text via
#: canonical ``allow_custom=true``.
_AGENT_QUESTION_RESPONSE_MODES = frozenset({"single_choice", "multi_choice", "free_text"})
_CHOICE_RESPONSE_MODES = frozenset({"single_choice", "multi_choice"})

#: Admission format caps (locked by the banked read-only replay boundaries;
#: `_artifacts/question_format_boundaries_20260908.json`). Measured in Unicode
#: code points, enforced here at daemon admission and mirrored in the CLI.
QUESTION_TITLE_MAX = 90
QUESTION_BODY_MAX = 1200
QUESTION_BLOCK_MAX = 300
QUESTION_BLOCK_MAX_LINES = 3
QUESTION_OPTION_MIN = 1
QUESTION_OPTION_MAX = 5
QUESTION_OPTION_LABEL_MAX = 40
QUESTION_OPTION_DESC_MAX = 100


#: Lets a seat ask with a plan. Reading, answering and withdrawing a plan question never depend on it.
PLAN_CARDS_ENV = "PENTACLE_PLAN_CARDS"
_SWITCH_ON = frozenset({"1", "true", "on", "yes"})


def _nullable_text(value: object) -> str:
    text = str(value).strip() if isinstance(value, str) else ""
    return text


def _is_assistant_composite_question(question: dict[str, Any] | None) -> bool:
    """Whether this established question row is bound to a composite lane."""
    if not isinstance(question, dict):
        return False
    envelope = question.get("envelope")
    return isinstance(envelope, dict) and envelope.get("_assistant_composite_question_proxy") is True


#: Off until the web and phone builds that draw the card are out (spec item 6).
SECRET_CARDS_ENV = "PENTACLE_SECRET_CARDS"
SECRET_TEXT_REFUSED = ("a secret question takes only \u201cI don\u2019t have it\u201d or Skip; "
                       "enter the value on the secret card in an updated app")
_SECRET_ACTION_KINDS = frozenset({"", "resolved", "yes_no"})
#: What a rejection log may say of a resolve's action_kind: the known discriminators, never other text.
_LOGGABLE_ACTION_KINDS = frozenset({"", "resolved", "yes_no", "ack", "spawn_worker", "run_command"})


def _is_secret_envelope(envelope: dict[str, Any] | None) -> bool:
    card = (envelope or {}).get("card")
    return isinstance(card, dict) and card.get("kind") == "input" and card.get("subkind") == "secret"


def _is_secret_question(question: dict[str, Any] | None) -> bool:
    return isinstance(question, dict) and _is_secret_envelope(question.get("envelope"))


def _is_secret_view_envelope(envelope: dict[str, Any] | None) -> bool:
    return isinstance(envelope, dict) and sv.is_secret_view_card(envelope.get("card"))


def _freeze_prompt(envelope, actions, msg):
    if _is_secret_view_envelope(envelope):
        action = {"kind": "yes_no", "action_id": "a0", "label": sv.DECLINE_LABEL, "choice": True,
                  "value": {"schema_version": 1, "question_id": envelope["question_id"], "answer": sv.DECLINE_VALUE}}
        return {"envelope": envelope, "actions": [action], "severity": "info"}
    return {"envelope": envelope, "actions": actions, "severity": str(msg.get("severity") or "info")}


def _is_secret_view_question(question: dict[str, Any] | None) -> bool:
    return isinstance(question, dict) and _is_secret_view_envelope(question.get("envelope"))


def _without_later(question: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """A client offers Later on a question that carries `snoozed_until`; a secret view card cannot be
    snoozed, so its rows leave the key out. `prompt.snooze` is still refused as the second line."""
    if _is_secret_view_question(question):
        row = {key: value for key, value in row.items() if key != "snoozed_until"}
    return row


def _without_plan(question: Any) -> Any:
    """The question with only the revision of its plan. The text is read in one place, `prompt.status`."""
    if plan_revision_of(question) is None:
        return question
    envelope = question["envelope"]
    return {**question, "envelope": {**envelope, "card": _card_without_plan(envelope["card"])}}


def _card_without_plan(card: dict[str, Any]) -> dict[str, Any]:
    plan = card.get("plan")
    return {**card, "plan": {"revision": plan["revision"]}} if isinstance(plan, dict) and "revision" in plan else {
        key: value for key, value in card.items() if key != "plan"}


def _plan_names(msg: dict[str, Any]) -> dict[str, Any]:
    return {key: msg.get(key) for key in ("question_id", "notification_id")}


def _with_predecessor(envelope: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
    """Carry the question this one replaces from the request itself. The asker's envelope never names it."""
    envelope = {key: value for key, value in envelope.items() if key != "supersedes_question_id"}
    previous = msg.get("supersedes_question_id")
    if previous is None:
        return envelope
    if not isinstance(previous, str) or not _AGENT_QUESTION_ID_RE.fullmatch(previous) or previous == envelope["question_id"]:
        raise ValueError("supersedes_question_id must name another question")
    if plan_revision_of({"envelope": envelope}) is None:
        raise ValueError("a question that replaces a plan needs a plan")
    return {**envelope, "supersedes_question_id": previous}


def _decline_credential(question, msg):
    # Only the server-injected operator identity belongs in the private audit.
    if not _is_secret_view_question(question):
        return None
    auth = msg.get("_auth_context") or {}
    credential = auth.get("credential_id")
    if (auth.get("operator_authenticated") is True and not auth.get("token_verified")
            and isinstance(credential, str) and credential
            and auth.get("operator_principal") == "operator:" + credential):
        return credential
    return None


def _secret_view_answer_allowed(msg: dict[str, Any]) -> bool:
    """The one answer a client may give a secret view card: Don't show, with nothing beside it."""
    if any(msg.get(key) is not None for key in ("note", "text", "custom_text")):
        return False
    if msg.get("selections") != [sv.DECLINE_VALUE]:
        return False
    value = msg.get("value")
    return value is None or value == sv.DECLINE_VALUE


def _secret_answer_allowed(*, selections: object, text: object, custom_text: object, note: object) -> bool:
    """The two answers a client may give a secret question: the decline, or the shared skip text.

    Values of any type count as present, so a number, list or object is refused like a string.
    """
    if note is not None:
        return False
    if selections not in (None, []):
        return selections == [SECRET_DECLINE_VALUE] and text is None and custom_text is None
    given = [value for value in (text, custom_text) if value is not None]
    return len(given) == 1 and given[0] == QUESTION_SKIP_TEXT


def _card_report(envelope: dict[str, Any] | None) -> dict | None:
    """The report a report review card names, or None for any other question."""
    card = (envelope or {}).get("card")
    if isinstance(card, dict) and card.get("kind") == "review" and card.get("subkind") == "report":
        report = card.get("report")
        return report if isinstance(report, dict) else None
    return None


def _same_report(report: dict | None, target: dict) -> bool:
    return (isinstance(report, dict) and report.get("asset_id") == target["asset_id"]
            and report.get("stream_id") == target["stream_id"])


def _question_format_error(exc: CardFormatError) -> "QuestionFormatError":
    return QuestionFormatError(field=exc.field, rule=exc.rule, message=exc.message,
                               limit=exc.limit, actual=exc.actual)


class QuestionFormatError(ValueError):
    """Admission-format rejection carrying the field, rule, limit/actual and a
    correction hint so the caller can fix the exact violation."""

    def __init__(self, *, field: str, rule: str, message: str,
                 limit: object = None, actual: object = None) -> None:
        parts = [f"{field}: {message} (rule={rule}"]
        if limit is not None:
            parts.append(f", limit={limit}")
        if actual is not None:
            parts.append(f", actual={actual}")
        parts.append(")")
        super().__init__("".join(parts))
        self.field = field
        self.rule = rule


_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$")


def _normalize_and_validate_question_body(raw: object) -> str:
    """Normalize + enforce the body contract (D3 admission format).

    CRLF -> LF, reject a bare CR, trim outer whitespace; nonempty; <=1200 code
    points total; blocks (separated by >=1 blank line) each <=300 code points and
    <=3 raw LF-separated lines; no code fences or markdown tables.
    """
    if not isinstance(raw, str):
        raise QuestionFormatError(field="body", rule="body_type",
                                  message="body must be a string")
    if "\r\n" in raw:
        raw = raw.replace("\r\n", "\n")
    if "\r" in raw:
        raise QuestionFormatError(field="body", rule="body_bare_cr",
                                  message="bare carriage returns are not allowed; use LF newlines")
    body = raw.strip()
    if not body:
        raise QuestionFormatError(field="body", rule="body_required",
                                  message="body is required")
    total = len(body)
    if total > QUESTION_BODY_MAX:
        raise QuestionFormatError(field="body", rule="body_total_cap",
                                  message="body is too long; shorten it",
                                  limit=QUESTION_BODY_MAX, actual=total)
    if "```" in body:
        raise QuestionFormatError(field="body", rule="body_no_fences",
                                  message="code fences are not allowed in body")
    lines = body.split("\n")
    for prev, cur in zip(lines, lines[1:]):
        if "|" in prev and _TABLE_SEP_RE.match(cur):
            raise QuestionFormatError(field="body", rule="body_no_tables",
                                      message="markdown tables are not allowed in body")
    # Blocks are separated by one or more blank (whitespace-only) lines.
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.strip() == "":
            if current:
                blocks.append(current)
                current = []
        else:
            current.append(line)
    if current:
        blocks.append(current)
    for block in blocks:
        if len(block) > QUESTION_BLOCK_MAX_LINES:
            raise QuestionFormatError(
                field="body", rule="body_block_lines",
                message="a block has too many lines; split with a blank line",
                limit=QUESTION_BLOCK_MAX_LINES, actual=len(block))
        block_len = len("\n".join(block))
        if block_len > QUESTION_BLOCK_MAX:
            raise QuestionFormatError(
                field="body", rule="body_block_cap",
                message="a block is too long; shorten or split it",
                limit=QUESTION_BLOCK_MAX, actual=block_len)
    return body


def _actor_provenance(msg: dict[str, Any], *, system: bool = False) -> dict[str, Any]:
    """Derive resolution provenance from the server-injected auth context."""
    context = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
    stream_id = _nullable_text(context.get("stream_id")) or None
    actor_client = _nullable_text(context.get("connection_client")) or None
    claimed_by = _nullable_text(msg.get("by")) or None

    if context.get("token_verified") is True and stream_id:
        actor_class = "verified_agent_relay"
        actor_verified = True
        derived_by = f"agent_relay:{stream_id}"
        actor_stream_id = stream_id
    elif context.get("operator_authenticated") is True:
        actor_class = "direct_operator"
        actor_verified = True
        derived_by = "operator"
        actor_stream_id = None
    elif system:
        actor_class = "system"
        actor_verified = False
        derived_by = "system"
        actor_stream_id = None
    else:
        actor_class = "unverified_direct_client"
        actor_verified = False
        derived_by = f"client:{actor_client or 'unknown'}"
        actor_stream_id = None

    provenance: dict[str, Any] = {
        "actor_class": actor_class,
        "actor_stream_id": actor_stream_id,
        "actor_client": actor_client,
        "actor_verified": actor_verified,
        "by": derived_by,
    }
    if claimed_by is not None:
        provenance["claimed_by"] = claimed_by
    return provenance


def _question_mutation_authorized(
    msg: dict[str, Any],
    question: dict[str, Any],
    *,
    allow_verified_agent_relay: bool = False,
) -> bool:
    """Authorize the operator or the permitted verified question actor."""
    context = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
    if context.get("operator_authenticated") is True:
        return True
    owner = _nullable_text(context.get("stream_id"))
    if allow_verified_agent_relay and context.get("token_verified") is True and owner:
        return True
    producer = _nullable_text(question.get("producer_stream_id"))
    return bool(context.get("token_verified") is True and owner and owner == producer)


class _StoreThread:
    """v1's `NotificationStore` behind a single worker thread. The store is
    synchronous (its own `threading.Lock`, `check_same_thread=False`); routing
    every call through one thread keeps SQLite off the event loop (the sole
    adaptation the reuse map allows) and preserves single-writer ordering."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notif-store")
        self._store: NotificationStore | None = None
        #: Called on the loop once the store is open and after every committed change of a question.
        self.questions_changed: Callable[[], None] | None = None

    async def start(self) -> None:
        # open() runs PRAGMA integrity_check + WAL — off the loop.
        self._store = await self._run(NotificationStore, self._path)
        if self.questions_changed is not None:
            self.questions_changed()

    async def stop(self) -> None:
        if self._store is not None:
            try:
                await self._run(self._store.close)
            except Exception:  # pragma: no cover - best-effort teardown
                pass
        self._pool.shutdown(wait=False)

    async def call(self, method: str, /, *args: Any, **kwargs: Any) -> Any:
        store = self._store
        if store is None:
            raise NotificationStoreNotStarted("notification store not started")
        loop = asyncio.get_running_loop()

        def run() -> Any:
            # On the worker, so that a caller cancelled meanwhile does not lose the change.
            try:
                return getattr(store, method)(*args, **kwargs)
            finally:
                if store.take_questions_changed() and self.questions_changed is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(self.questions_changed)
        return await self._run(run)

    async def _run(self, fn: Callable[..., Any], *args: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, functools.partial(fn, *args))


async def offline_close_notification(notify: Any, store: Any, deferred: dict[str, Any]) -> None:
    """Tell the operator an offline host's session closed with its pane cleanup deferred."""
    if notify is None:
        return
    sid = deferred["stream_id"]
    audit = await store.latest_close_audit(sid) or {}
    try:
        await notify.create_internal_notification(
            producer="session_close", title="Offline session closed",
            body=f"{audit.get('closed_by') or 'Authorized caller'} closed {sid} on "
                 f"{deferred['host']} at {deferred['requested_at']}. Pane cleanup is deferred "
                 "until the host returns; process death has not been verified.",
            dedup_key=f"operator_offline_close:{sid}:{deferred['generation']}",
        )
    except Exception:  # notification failure cannot undo committed intent
        log.exception("offline close notification failed stream=%s", sid)


_POINTER_MAX_BYTES = 4096


def _design_revision_current(design: dict) -> bool | None:
    """True when the Design library's selected revision for the project is `revision_id`,
    False when another is selected, None when the library cannot be read. The root is
    resolved as `scripts/design-library.cjs` does."""
    root = os.environ.get("PENTACLE_DESIGN_LIBRARY_ROOT") or str(
        Path.home() / "agent-workspace" / "design-library")
    project = design.get("project_id")
    # The id rule keeps a stored card from steering the read outside the library root.
    if not isinstance(project, str) or not DESIGN_ID.fullmatch(project):
        return None
    try:
        with open(Path(root) / "projects" / project / "current.json", "rb") as fh:
            raw = fh.read(_POINTER_MAX_BYTES + 1)
        if len(raw) > _POINTER_MAX_BYTES:
            return None
        pointer = json.loads(raw)
        if (pointer.get("schema") != "design-current.v1" or pointer.get("project_id") != design["project_id"]
                or not isinstance(pointer.get("revision_id"), str)):
            return None
        return pointer["revision_id"] == design["revision_id"]
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def _servable_card(card: dict, envelope: dict) -> bool:
    """A card stored before the contract was checked (the key was once kept unread) is not served."""
    try:
        validate_question_card(card, response_mode=envelope.get("response_mode"),
                               options=envelope.get("options") or [])
    except CardFormatError:
        return False
    return True


def _is_own_asker(msg: dict, question: dict) -> bool:
    auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
    stream_id = _nullable_text(auth.get("stream_id"))
    return (auth.get("token_verified") is True and bool(stream_id)
            and stream_id == _nullable_text(question.get("producer_stream_id")))


def _unservable_secret(question: dict) -> bool:
    envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
    return (_is_secret_envelope(envelope) or _is_secret_view_envelope(envelope)) and not _servable_card(
        envelope["card"], envelope)


class Notify(SecretViewNotify):
    """Questions + notifications, lifted. Injected with v2's `broadcast` (server
    fan-out) and `comms` (the one injection path for answer-back)."""

    def __init__(
        self,
        db_path: str = DEFAULT_NOTIFICATIONS_DB,
        *,
        comms: Any = None,
        broadcast: Any = None,
        recovery_stale_after_s: float | None = None,
        sessions: Any = None,
        notice_store: Any = None,
        outbound: Any = None,
        assistant_binding: Any = None,
        lane_rulings: Any = None,
        assistant_stream_id: str = "",
        alerts: Any = None,
        blob_check: Callable[[dict], Awaitable[str | None]] | None = None,
        report_assets: Any = None,
        secret_cards_enabled: Callable[[], bool] | None = None,
        secret_store: Any = None,
    ) -> None:
        self._secret_cards_enabled = secret_cards_enabled
        self._secret_store = secret_store
        self._db = _StoreThread(db_path)
        #: Whether a blob is in the blob store; a typed card may name only blobs that are.
        self._blob_check = blob_check
        # Reads report rows for report review cards: report_row(stream_id, asset_id) and
        # report_may_read(producer, row). Set by the daemon to its Assets handler.
        self.report_assets = report_assets
        self._goal_question_input = asyncio.Lock()
        self._wait_question_input = asyncio.Lock()
        self.alerts = alerts
        self._comms = comms
        self._broadcast = broadcast
        self._sessions = sessions
        self._host_transfer_lock = asyncio.Lock()
        self._notice_store = notice_store
        self._outbound = outbound
        self._assistant_binding = assistant_binding
        self._lane_rulings = lane_rulings
        self._assistant_stream_id = str(assistant_stream_id or "")
        self._transfer_recovery_after = 0
        self._answer_recovery_after = ""
        #: QuestionGuard (question_guard.py), wired by main; None leaves answers unguarded.
        self.question_guard: Any = None
        #: Thread ledger (thread_ledger.py), wired by main; files a parentless hidden seat's question.
        self.thread_ledger: Any = None
        if outbound is not None:
            outbound.register_kind(NOTICE_KIND_NOTIFICATION_ANSWER, guard=self._answer_delivery_guard,
                                   lock_factory=self._answer_delivery_lock,
                                   on_delivered=self._answer_delivered, on_terminal=self._answer_terminal)
            outbound.register_kind(NOTICE_KIND_NOTIFICATION_SNOOZED, guard=self._snooze_delivery_guard,
                                   lock_factory=self._answer_delivery_lock)
            outbound.register_kind(NOTICE_KIND_NOTIFICATION_SUPERSEDED, guard=self._superseded_delivery_guard,
                                   lock_factory=self._answer_delivery_lock, on_delivered=self._feedback_delivered)
        configured_recovery_age = (
            DEFAULT_NOTIFICATION_RECOVERY_STALE_AFTER_S
            if recovery_stale_after_s is None
            else float(recovery_stale_after_s)
        )
        self._recovery_stale_after_s = max(
            0.0,
            env_number(
                os.environ, "PENTACLE_NOTIFICATION_RECOVERY_STALE_AFTER_S",
                configured_recovery_age, float,
            ),
        )
        #: notification.await futures parked by notification_id (B11 await).
        self._await_waiters: dict[str, set[asyncio.Future]] = {}
        #: Set once the store is open. A tier-0 `prompt.*`/`notification.*` verb
        #: arriving in the sub-second boot window waits on this rather than
        #: erroring `notification store not started` (questions are a cutover
        #: blocker; a brief park is correct, a spurious error is not).
        self._ready = asyncio.Event()

    async def start(self) -> None:
        await self._db.start()
        recovered = await self._db.call(
            "recover_claimed_external_resolutions",
            stale_after_s=self._recovery_stale_after_s,
        )
        if recovered:
            log.info(
                "startup: marked %s stale notification resolution claim(s) indeterminate",
                recovered,
            )
        reconciled = await self._reconcile_answered_question_deliveries()
        if reconciled:
            log.info("startup: consumed %s previously delivered agent-question answer(s)", reconciled)
        await self._recover_owned_answers()
        self._ready.set()
        try:
            stale = await self.reconcile_open_questions_against_sessions()
            if stale:
                log.info("startup: expired %s open question(s) whose asker is gone", stale)
        except Exception:  # noqa: BLE001 - reconciliation is best-effort at boot
            log.exception("startup: open-question asker reconciliation failed")

    async def _await_ready(self) -> None:
        if not self._ready.is_set():
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=10.0)
            except asyncio.TimeoutError:  # pragma: no cover - store genuinely down
                raise NotificationStoreError("notification store not started")

    async def stop(self) -> None:
        await self._db.stop()

    async def recover_once(self) -> int:
        """Recover only claims older than the configured lease age."""
        await self._await_ready()
        recovered = await self._db.call(
            "recover_claimed_external_resolutions",
            stale_after_s=self._recovery_stale_after_s,
        )
        if recovered:
            log.info("recovered %s stale notification resolution claim(s)", recovered)
        await self._recover_owned_answers()
        if self.thread_ledger and self.report_assets:
            await self.report_assets.recover_submits(bound_only=True)
        return recovered

    async def _reconcile_answered_question_deliveries(self) -> int:
        """Consume only answers proven delivered by v2's local tell ledger.

        This starts from ``v2_tell_deliveries``, not from the shared questions
        table.  A matching deterministic tell ID is a positive proof that v2
        performed the answer delivery.  Absent/partial/foreign evidence is
        intentionally unselectable, so startup cannot retry or consume any
        ambiguous answered row.
        """
        if self._comms is None:
            return 0
        tell_ids = await self._comms.store.list_delivered_tell_ids(
            prefix=ANSWER_TELL_ID_PREFIX,
            limit=ANSWERED_QUESTION_RECOVERY_LIMIT,
        )
        reconciled = 0
        for tell_id in tell_ids:
            notification_id = str(tell_id).removeprefix(ANSWER_TELL_ID_PREFIX)
            if not notification_id:
                continue
            question = await self._db.call(
                "get_agent_question_for_notification", notification_id
            )
            if question is None or question.get("state") != "answered":
                continue
            consumed = await self._db.call(
                "consume_answered_agent_question_for_notification", notification_id
            )
            if consumed is None or consumed.get("state") != "consumed":
                continue
            reconciled += 1
            record = await self._db.call("get_notification", notification_id)
            if record is not None:
                client_record = await self._serialize(record)
                if self._broadcast is not None:
                    await self._broadcast({"type": "notification", "notification": client_record})
        return reconciled

    def wire_handlers(self) -> dict[str, Callable[[dict[str, Any]], Awaitable[Any]]]:
        prompt = {f"prompt.{v}": self.prompt
                  for v in ("ask", "status", "cancel", "list", "snooze", "disposition")}
        notif = {f"notification.{v}": self.notification
                 for v in ("create", "resolve_by_dedup", "await", "list", "resolve")}
        return {**prompt, **notif, "prompt.answer": self._prompt_answer_wire,
                "voice_answer.answer": self.voice_answer, **self.secret_entry.wire_handlers(),
                **self.secret_reveal.wire_handlers()}

    async def _prompt_answer_wire(self, msg: dict[str, Any]) -> dict[str, Any]:
        # Installed phones settle a pending answer only on prompt.answer.ok or .error.
        reply = await self.prompt(msg)
        if reply.get("type") == "prompt.error":
            return {**reply, "type": "prompt.answer.error"}
        return reply

    # -- hello snapshot ----------------------------------------------------

    async def snapshot_notifications(self, *, summary: bool = False, auth=None) -> list[dict[str, Any]]:
        # hello is on the hot connect path and can arrive in the sub-second
        # window before `start()` opens the store. An empty list then is
        # correct-enough (the client backfills via `notification.list`); never
        # fail a hello over it.
        if self._db._store is None:
            return []
        limit = SUMMARY_SNAPSHOT_NOTIFICATIONS_LIMIT if summary else HELLO_SNAPSHOT_NOTIFICATIONS_LIMIT
        records = await self._db.call("list_notifications", states=["open"], limit=limit)
        serialized: list[dict[str, Any]] = []
        for record in records:
            if record.get('producer') in FAMILY_CODES:
                continue  # Typed error facts reach the front desk only through the outbox.
            if str(record.get('producer') or '').startswith('consent.'):
                continue  # Consent authority is only the credential-projected Store.
            # Do not expose an open question whose asker is gone/replaced; the
            # close hook and background sweep expire it durably out of band.
            if self._sessions is not None and record.get("producer") == "agent_question.v1":
                question = await self._agent_question_for_notification(record)
                if (question is not None and question.get("state") == "open"
                        and not await self._producer_is_current(question)):
                    continue
            if await self._private_notification_allowed(record, auth or {}):
                serialized.append(await self._serialize(record))
        return serialized

    # -- client serialization (lifted) ------------------------------------

    async def _agent_question_for_notification(self, record: dict) -> dict | None:
        if record.get("producer") != "agent_question.v1":
            return None
        notification_id = str(record.get("notification_id") or "")
        if not notification_id:
            return None
        return await self._db.call("get_agent_question_for_notification", notification_id)

    async def home_question_state(self, stream_id, question_id):
        ledger = self.thread_ledger
        if not ledger or not ledger.protected_home or ledger.composite_stream != stream_id:
            return None
        await self._await_ready()
        question = await self._db.call("get_agent_question", question_id)
        if not _is_assistant_composite_question(question) or not question.get("origin_thread_id"):
            return None
        from thread_home import source_belongs

        if await ledger.write(lambda conn: source_belongs(conn, stream_id, question["origin_thread_id"])):
            return question["state"]
        return None

    async def recover_home_question(self, stream_id, input_id, question_id):
        """Reconcile a previously accepted operator action from its durable source."""
        from thread_home import pending_answer

        ledger = self.thread_ledger
        if not ledger or not ledger.protected_home or ledger.composite_stream != stream_id:
            return False
        await self._await_ready()
        initial = await self._db.call("get_agent_question", question_id)
        if not _is_assistant_composite_question(initial):
            return False
        async with self._secret_name_held(initial), self._host_transfer_lock:
            question = await self._db.call("get_agent_question", question_id)
            if not _is_assistant_composite_question(question):
                return False
            body = await ledger.write(lambda conn: pending_answer(conn, ledger, stream_id, input_id, question))
            if body is None:
                return False
            source = {"message_id": input_id, "body": body, "verified": True, "route": "assistant_composite_reply"}
            if question["state"] == QUESTION_STATE_OPEN:
                provenance = {"actor_class": "direct_operator", "actor_stream_id": None, "actor_client": None,
                              "actor_verified": True, "by": "operator"}
                try:
                    _, resolved, _, _ = await self._apply_answer(
                        question, {"text": body}, "assistant-question-answer:" + input_id,
                        provenance, self._prompt_error, proxy_source=source, recovering_home_answer=True)
                except (InvalidNotification, NotificationResolutionConflict, NotificationNotFound):
                    resolved = None
                question = resolved or await self._db.call("get_agent_question", question_id)
                if not _is_assistant_composite_question(question):
                    return False
            if (question.get("answer") or {}).get("source") == source:
                return True
            if question["state"] in QUESTION_STATES and question["state"] != QUESTION_STATE_OPEN:
                await ledger.store.complete_assistant_home_question(stream_id=stream_id, input_identity=input_id,
                                                                    question_id=question_id, settled_elsewhere=True)
            return False

    async def _private_question_allowed(self, question, auth, *, allow_lead=True, admitting=False):
        from thread_direct import native_access, reserved_name
        if (question or {}).get("origin_thread_id"):
            try:
                await thread_assets.authorized_handler(self.thread_ledger, question["origin_thread_id"],
                                                       auth, item=question, allow_lead=allow_lead)
            except ValueError:
                return False
        producer = (question or {}).get("producer_stream_id")
        if not reserved_name(producer):
            return True
        store = getattr(self._comms, "store", None)
        if store is None:
            return False
        # Admission holds the producer lifecycle lock through the question commit.
        read = self.thread_ledger.write if admitting and self.thread_ledger is not None else store.read_feature
        return await read(lambda conn: native_access(conn, producer, auth, allow_lead=allow_lead))

    def _access_beside_write(self, question, auth, *, allow_lead):
        """`_private_question_allowed` for the store's worker to ask inside its write transaction."""
        from thread_direct import native_access, reserved_name
        ledger = self.thread_ledger
        private = reserved_name(question.get("producer_stream_id"))
        if not question.get("origin_thread_id") and not private:
            return None
        store = ledger.store if ledger is not None else getattr(self._comms, "store", None)

        def read(conn, current):
            if origin := current.get("origin_thread_id"):
                try:
                    thread_assets.read_handler(conn, ledger, origin, auth, item=current, allow_lead=allow_lead)
                except ValueError:
                    return False
            return not private or native_access(conn, current["producer_stream_id"], auth, allow_lead=allow_lead)

        return lambda current: store is not None and store.read_beside_write(lambda conn: read(conn, current))

    def _plan_answer(self, question, msg, *, voice=False):
        """What the store checks again as it saves an answer to a plan. Nothing for any other question."""
        if plan_revision_of(question) is None:
            return {}
        auth = msg.get("_auth_context") or {}
        return {"plan_revision": msg.get("plan_revision"), "plan_names": _plan_names(msg),
                "plan_access": self._access_beside_write(question, auth, allow_lead=False),
                "agent": {"auth": auth, "voice": voice} if auth.get("token_verified") is True else None}

    async def _save_answer(self, nid, *, plan=None, **fields):
        """Resolve the card. While an agent answers a plan for the operator, no other seat becomes the desk
        between the last check of its place and the commit."""
        plan = dict(plan or {})
        agent = plan.pop("agent", None)
        async with AsyncExitStack() as held:
            if agent and self._notice_store is not None:
                try:
                    # Only voice may queue here. A relay holds the host transfer lock, which a report submit
                    # wants under the review lock, which a thread publish wants under this fence.
                    async with asyncio.timeout(None if agent["voice"] else 0):
                        await held.enter_async_context(self._notice_store.front_desk_fence())
                except TimeoutError:
                    raise PlanAnswerRefused("plan_answer_busy", "the operator's answer is not stored yet, "
                                            "run the same command again") from None
            if agent and agent["voice"] and not await self._is_bound_front_desk(agent["auth"]):
                raise PlanAnswerRefused("voice_answer_seat_unauthorized")
            return await self._db.call("resolve_notification", nid, **fields, **plan)

    async def _check_plan(self, question, revision, names):
        """Refuse a wrong plan answer early, with nothing written. The store checks again as it commits."""
        if plan_revision_of(question) is None:
            return None
        record = await self._db.call("get_notification", str(question.get("notification_id") or ""))
        return check_plan_answer(question, (record or {}).get("resolution"), revision, names)

    async def _private_notification_allowed(self, record, auth):
        question = await self._agent_question_for_notification(record)
        return await self._private_question_allowed(question, auth)

    @staticmethod
    def _question_client_payload(question: dict) -> dict:
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        options = envelope.get("options") if isinstance(envelope.get("options"), list) else []
        payload = {
            "question_id": question.get("question_id"),
            "producer_stream_id": question.get("producer_stream_id"),
            "response_mode": envelope.get("response_mode"),
            "options": options,
            "state": question.get("state"),
            "answer": question.get("answer"),
            "snoozed_until": question.get("snoozed_until"),
        }
        payload = _without_later(question, payload)
        if _is_secret_view_question(question) and question.get("origin_thread_id"):
            payload["origin_thread_id"] = question["origin_thread_id"]
        if envelope.get("allow_custom") is True:
            payload["allow_custom"] = True
        if isinstance(envelope.get("card"), dict) and _servable_card(envelope["card"], envelope):
            payload["card"] = copy.deepcopy(_card_without_plan(envelope["card"]))
            design = payload["card"].get("design")
            if isinstance(design, dict):
                # Computed at delivery, never stored: is this still the library's selected revision?
                design["current"] = _design_revision_current(design)
        return payload

    async def _serialize(self, record: dict | None) -> dict | None:
        if record is None:
            return None
        client_record = dict(record)
        client_record.pop("_resolution_replayed", None)
        if record.get("producer") != "agent_question.v1":
            client_record.pop("question", None)
            return client_record
        question = await self._agent_question_for_notification(record)
        if question is not None and _unservable_secret(question):
            # A stored secret card that no longer passes the checker is not served at all: without its
            # card a client would draw a plain question, with a text box, voice and Later.
            log.warning("secret question withheld: its stored card no longer validates question=%s",
                        question.get("question_id"))
            question = None
        if question is not None:
            client_record["question"] = self._question_client_payload(question)
            # The bound assistant is hidden; its cards belong to the composite chat.
            producer = _nullable_text(question.get("producer_stream_id"))
            from thread_direct import audience, membership, reserved_name
            if reserved_name(producer):
                client_record["_thread_direct_audience"] = (await self.thread_ledger.write(
                    lambda conn: audience(conn, membership(conn, producer))) if self.thread_ledger else None)
            origin = question.get("origin_thread_id")
            home = False
            if origin and self.thread_ledger and self.thread_ledger.protected_home:
                from thread_home import source_belongs

                home = await self.thread_ledger.write(
                    lambda conn: source_belongs(conn, self.thread_ledger.composite_stream, origin))
            if home:
                client_record["question"]["assistant_home"] = True
            if home or producer and producer == await self._bound_assistant_stream_id():
                client_record["surfaced_to_stream_id"] = self._assistant_stream_id
                people = (question.get("envelope") or {}).get("_home_recipients")
                if isinstance(people, list):
                    client_record["home_people"] = list(people)
        return client_record

    async def _bound_assistant_stream_id(self) -> str:
        """The composite chat's current direct-primary seat, or '' when none."""
        if not self._assistant_stream_id or self._assistant_binding is None:
            return ""
        try:
            binding = await self._assistant_binding()
        except Exception:  # noqa: BLE001 - a binding read must never fail hello or a list
            return ""
        return _nullable_text(binding.get("stream_id")) if isinstance(binding, dict) else ""

    # -- answer payload (lifted verbatim) ---------------------------------

    @staticmethod
    def _action_for_resolution(record: dict, resolution: dict) -> dict | None:
        actions = record.get("actions") or []
        action_id = resolution.get("action_id")
        if isinstance(action_id, str) and action_id:
            for action in actions:
                if isinstance(action, dict) and action.get("action_id") == action_id:
                    return action
        action_kind = str(resolution.get("action_kind") or "")
        for action in actions:
            if isinstance(action, dict) and action.get("kind") == action_kind:
                return action
        return None

    def _selection_values(self, record: dict, resolution: dict) -> list[str]:
        selections = resolution.get("selections")
        if isinstance(selections, list) and all(isinstance(i, str) for i in selections):
            return selections[:]
        raw_value = resolution.get("value")
        if isinstance(raw_value, dict) and isinstance(raw_value.get("answer"), str):
            return [raw_value["answer"]]
        action = self._action_for_resolution(record, resolution)
        if isinstance(action, dict):
            action_value = action.get("value")
            if isinstance(action_value, dict) and isinstance(action_value.get("answer"), str):
                return [action_value["answer"]]
            if isinstance(action_value, str):
                return [action_value]
        if isinstance(raw_value, str):
            return [raw_value]
        return []

    async def design_comments_line(self, question_id: str) -> str:
        """Where to read an answered review's comments, for an answer that reaches the front desk as a chat message."""
        await self._await_ready()  # The front desk's queue recovers before this store starts.
        question = await self._db.call("get_agent_question", question_id)
        record = await self._db.call("get_notification", question["notification_id"]) if question else None
        count = ((record or {}).get("resolution") or {}).get("design_comments")
        return _comments_line(count, design_review.asset_id_for(question_id)) if count else ""

    def _answer_payload(self, record: dict) -> dict | None:
        if record.get("state") not in TERMINAL_STATES:
            return None
        resolution = record.get("resolution")
        if not isinstance(resolution, dict):
            return None
        action_kind = str(resolution.get("action_kind") or "")
        if not action_kind:
            return None
        if (record.get("producer") == "agent_question.v1" and action_kind == "resolved"
                and not isinstance(resolution.get("text"), str)
                and not isinstance(resolution.get("custom_text"), str)
                and not resolution.get("selections")):
            return None
        action = self._action_for_resolution(record, resolution)
        action_id = str(resolution.get("action_id")
                        or ((action or {}).get("action_id") if isinstance(action, dict) else "") or "")
        label = str(resolution.get("label")
                    or ((action or {}).get("label") if isinstance(action, dict) else "") or action_kind)
        payload: dict[str, Any] = {
            "notification_id": record.get("notification_id"),
            "action_id": action_id,
            "action_kind": action_kind,
            "label": label,
            "by": resolution.get("by") or resolution.get("claimed_by") or "system",
            "at": resolution.get("at") or resolution.get("claimed_at") or record.get("resolved_at"),
            "selections": self._selection_values(record, resolution),
            "note": resolution["note"] if isinstance(resolution.get("note"), str) else None,
        }
        if isinstance(resolution.get("text"), str):
            payload["text"] = resolution["text"]
        if isinstance(resolution.get("custom_text"), str):
            payload["custom_text"] = resolution["custom_text"]
        if action_kind == "yes_no" and isinstance(resolution.get("choice"), bool):
            payload["choice"] = bool(resolution["choice"])
        if "value" in resolution:
            payload["value"] = resolution["value"]
        elif isinstance(action, dict) and "value" in action:
            payload["value"] = action["value"]
        for key in ("actor_class", "actor_stream_id", "actor_client", "actor_verified", "claimed_by", "source",
                    "plan_revision", "design_comments"):
            if key in resolution:
                payload[key] = resolution[key]
        return payload

    # -- post-resolution fan-out ------------------------------------------

    async def _answer_owner(self, question: dict | None) -> dict | None:
        # The accepted composite USER route is delivered to the current lane
        # binding. Never queue a second answer tell to historical provenance.
        if _is_assistant_composite_question(question):
            return None
        if question is None or self._sessions is None or self._outbound is None:
            return None
        producer = str(question.get("producer_stream_id") or "")
        row = self._sessions.get(producer)
        # The question owns its asking generation. Legacy questions snapshot the
        # live generation before any awaited selection lookup can replace it.
        generation = self._stored_generation(question) or (row or {}).get("session_generation")
        if not generation:
            return None
        if not question.get("origin_thread_id"):
            producer, generation = await self._effective_host_owner(producer, generation)
        return {"schema": "v2_notification_answer_v1", "producer_stream_id": producer,
                "producer_session_generation": generation,
                "notification_id": question["notification_id"], "question_id": question["question_id"]}

    async def _owned_answer(self, record: dict) -> dict | None:
        resolution = record.get("resolution") or {}
        owner = resolution.get("v2_answer_delivery")
        if not isinstance(owner, dict) or owner.get("schema") != "v2_notification_answer_v1":
            return None
        question = await self._agent_question_for_notification(record)
        if (question is None or owner.get("notification_id") != record.get("notification_id")
                or owner.get("question_id") != question.get("question_id")
                or not owner.get("producer_session_generation")
                or owner.get("canonical_intent") != resolution.get("canonical_intent")):
            return None
        stored = self._stored_generation(question)
        if origin := question.get("origin_thread_id"):
            # The durable answer is tied to its original question. Only the
            # transient queue recipient tracks the current thread assignment.
            if (owner["producer_stream_id"] != question["producer_stream_id"]
                    or record.get("answer_to_stream_id") != question["producer_stream_id"]
                    or owner["producer_session_generation"] != stored):
                return None
            handler = await thread_assets.answer_handler(self.thread_ledger, origin, question)
            if not handler:
                return None
            return {**owner, "origin_thread_id": origin, "producer_stream_id": handler["stream_id"],
                    "producer_session_generation": handler["generation"]}
        effective = await self._effective_host_owner(owner['producer_stream_id'], owner['producer_session_generation'])
        question_owner = await self._effective_host_owner(question.get('producer_stream_id'), stored or owner['producer_session_generation'])
        record_owner = await self._effective_host_owner(record.get('answer_to_stream_id'), owner['producer_session_generation'])
        if effective != question_owner or effective != record_owner:
            return None
        from thread_direct import reserved_name
        if self.thread_ledger and reserved_name(effective[0]):
            from thread_direct_answers import recipient
            target = await self.thread_ledger.write(lambda conn: recipient(conn, owner["notification_id"], effective[0]))
            if target is not None:
                effective = target["stream_id"], target["generation"]
        return {**owner,'producer_stream_id':effective[0],'producer_session_generation':effective[1]}

    @staticmethod
    def _notice_metadata(row: dict) -> dict:
        metadata = row.get("metadata") or "{}"
        return json.loads(metadata) if isinstance(metadata, str) else metadata

    def _answer_delivery_lock(self, row: dict):
        host, name = self._sessions.split(str(row["recipient_stream_id"]))
        return self._sessions._lifecycle_lock(host, name)

    async def _answer_delivery_guard(self, row: dict) -> NoticeDecision | None:
        metadata = self._notice_metadata(row)
        record = await self._db.call("get_notification", metadata["notification_id"])
        owner = await self._owned_answer(record) if record else None
        if metadata.get("origin_thread_id") and record:
            if owner != metadata or row["recipient_stream_id"] != metadata["producer_stream_id"]:
                return NoticeDecision.defer("thread_answer_pending", "await the current authorized thread handler")
        effective = await self._effective_host_owner(metadata.get('producer_stream_id'), metadata.get('producer_session_generation'))
        if effective != (metadata.get('producer_stream_id'), metadata.get('producer_session_generation')):
            return NoticeDecision.retry('answer_owner_transferred', 'retry the durable successor recipient')
        if owner != metadata:
            return NoticeDecision.terminal("answer_ownership_invalid", "inspect the original answer")
        prior = await self._comms.reconcile_notification_answer(
            str(row["tell_id"]), owner["producer_stream_id"], owner["producer_session_generation"])
        if prior is not None and prior.get("reply", {}).get("delivery_status") == "delivered":
            return None
        if owner.get("origin_thread_id") and owner.get("report_submit_id"):
            if prior is not None or row["attempts"] > 1 or row.get("proof_binding"):
                return NoticeDecision.defer("thread_feedback_uncertain", "reconcile the original attempt")
            if not self.report_assets:
                return NoticeDecision.defer("thread_feedback_pending")
            receipt = await self.report_assets.pending_feedback(owner["report_submit_id"])
            if (not receipt or receipt.get("notification_id") != owner["notification_id"]
                    or not await self._feedback_owner(receipt)):
                return NoticeDecision.defer("thread_feedback_pending", "check the original publication")
        host, name = self._sessions.split(owner["producer_stream_id"])
        from thread_direct import reserved_name, membership
        if reserved_name(owner["producer_stream_id"]):
            from thread_leads import lead_may_read
            if not self.thread_ledger or not await self.thread_ledger.write(lambda conn: lead_may_read(conn,
                    owner["producer_stream_id"], owner["producer_session_generation"],
                    membership(conn, owner["producer_stream_id"]))):
                return NoticeDecision.terminal("question_producer_gone", "the private asking generation is no longer bound")
            from thread_direct_answers import waiting_for_input
            if await self.thread_ledger.write(lambda conn: waiting_for_input(conn, owner)):
                return NoticeDecision.defer("thread_direct_input_pending")
        current = await self._comms.store.fetch_session(host, name)
        if (current is None or current.get("status") != "open"
                or current.get("session_generation") != owner["producer_session_generation"]):
            if prior is not None:
                return NoticeDecision.retry("original_generation_unavailable",
                                            "reconcile original-generation evidence; do not resend")
            return NoticeDecision.terminal(
                "question_producer_gone", "the asking generation is gone; create a new question if needed")
        return None

    async def _answer_delivered(self, row: dict) -> None:
        nid = self._notice_metadata(row)["notification_id"]
        record = await self._db.call("get_notification", nid)
        if not record or await self._owned_answer(record) is None:
            return
        question = await self._db.call("consume_answered_agent_question_for_notification", nid)
        await self._db.call("update_delivery_status", nid, status="delivered", reason="", next_action="")
        await self._feedback_delivered(row)
        from thread_direct import reserved_name
        if (self.thread_ledger and question and question["state"] == "consumed"
                and reserved_name(row["recipient_stream_id"])):
            from thread_direct_answers import acknowledge
            await self.thread_ledger.write(lambda conn: acknowledge(conn, row["notice_id"], row["recipient_stream_id"]))
        log.info("answer delivery confirmed nid=%s", nid,
                 extra={"subsystem": "notify", "bug_ref": "notification_answer_disconnect_delivery_2026_09"})
        await self._broadcast_notification_by_id(nid)
        if self._broadcast is not None:
            tell = await self._comms.store.get_tell_delivery(str(row["tell_id"]))
            delivery = tell.get("delivery") if isinstance(tell, dict) else None
            event_id = delivery.get("proof_event_id") if isinstance(delivery, dict) else None
            if isinstance(event_id, int) and not isinstance(event_id, bool) and event_id > 0:
                event = await self._comms.store.fetch_projected_session_event(
                    str(row["recipient_stream_id"]), event_id,
                )
                if event is not None:
                    await self._broadcast({"type": "chat.event", "event": event})

    async def _answer_terminal(self, row: dict, reason: str, next_action: str) -> None:
        nid = self._notice_metadata(row)["notification_id"]
        record = await self._db.call("get_notification", nid)
        if not record or await self._owned_answer(record) is None:
            return
        prior = await self._comms.store.get_tell_delivery(str(row["tell_id"]))
        await self._db.call("update_delivery_status", nid,
                            status="unconfirmed" if prior is not None or reason == "unconfirmed_after_bound" else "failed",
                            reason=reason, next_action=next_action)
        log.info("answer delivery disposition nid=%s reason=%s", nid, reason,
                 extra={"subsystem": "notify", "bug_ref": "notification_answer_disconnect_delivery_2026_09"})
        await self._broadcast_notification_by_id(nid)

    async def _queue_answer(self, record: dict) -> None:
        if self._outbound is None:
            return
        owner = await self._owned_answer(record)
        answer = self._answer_payload(record)
        if owner is None or answer is None:
            return
        nid = str(record["notification_id"])
        tell_id = ANSWER_TELL_ID_PREFIX + nid
        if answer.get("design_comments"):
            question = await self._agent_question_for_notification(record)
            answer["comments_asset_id"] = design_review.asset_id_for(question["question_id"])
        body = build_message_envelope("notification_answer", notice_id=tell_id, body=_answer_back_text(answer))
        row = await self._enqueue_owned_notice(NOTICE_KIND_NOTIFICATION_ANSWER, tell_id, body, owner)
        if row.get("created"):
            log.info("saved answer queued nid=%s", nid,
                     extra={"subsystem": "notify", "bug_ref": "notification_answer_disconnect_delivery_2026_09"})
        if row.get("delivered_at"):
            await self._answer_delivered(row)
        elif row.get("terminal_at"):
            if row.get("terminal_reason") == "unconfirmed_after_bound":
                # Match normal queue delivery: lifecycle ownership spans the
                # current-generation event lookup and durable promotion.
                async with self._answer_delivery_lock(row):
                    proof = await self._comms.reconcile_notification_answer(
                        str(row["tell_id"]), owner["producer_stream_id"], owner["producer_session_generation"])
                    if proof is not None and proof.get("reply", {}).get("delivery_status") == "delivered":
                        await self._outbound.confirm_late_answer(row)
                        return
            if (record.get("resolution") or {}).get("delivery_status") != "unconfirmed":
                await self._answer_terminal(row, str(row.get("terminal_reason") or "delivery_failed"),
                                            str(row.get("next_action") or "inspect the original answer"))

    async def _recover_owned_answers(self) -> None:
        if self._outbound is None:
            return
        # A failed private answer can have a completed replacement notice after
        # a crash. Recover by its durable ID independently of the tell history.
        if self.thread_ledger:
            from thread_direct_answers import completed
            batch = await self.thread_ledger.write(lambda conn: completed(
                conn, self._transfer_recovery_after, ANSWERED_QUESTION_RECOVERY_LIMIT))
            for row in batch:
                await self._answer_delivered(row)
            self._transfer_recovery_after = (batch[-1]["transfer_row"]
                if len(batch) == ANSWERED_QUESTION_RECOVERY_LIMIT else 0)
        records = await self._db.call("list_v2_answer_deliveries", after=self._answer_recovery_after)
        for record in records:
            await self._queue_answer(record)
        self._answer_recovery_after = str(records[-1]["notification_id"]) if len(records) == 200 else ""

    async def _after_resolution(self, record: dict, *, request_id: str = "") -> dict | None:
        """Acknowledge saved state; the one durable queue owns all answer input."""
        answer = self._answer_payload(record)
        notification_id = str(record.get("notification_id") or "")
        if answer is not None and notification_id:
            log.info("answer saved nid=%s request_id=%s saved_at=%s replayed=%s",
                     notification_id, request_id, record.get("resolved_at"),
                     bool(record.get("_resolution_replayed")),
                     extra={"subsystem": "notify", "bug_ref": "notification_answer_disconnect_delivery_2026_09"})
            await self._db.call("answer_agent_question_for_notification", notification_id, answer)
            self._wake_await_waiters(notification_id, answer)
            await self._queue_answer(record)
        await self._question_guard_changed(record)
        current = await self._db.call("get_notification", notification_id)
        client_record = await self._serialize(current or record)
        if self._broadcast is not None:
            await self._broadcast({"type": "notification", "notification": client_record})
        return client_record

    async def _question_guard_changed(self, record: dict) -> None:
        """Copy a terminal answer's decision onto bound actions; polling repairs a lost copy."""
        if self.question_guard is None or record.get("producer") != "agent_question.v1":
            return
        question = await self._agent_question_for_notification(record)
        if question is None:
            return
        try:
            await self.question_guard.reconcile_question(str(question["question_id"]))
        except Exception:
            log.exception("question guard reconcile failed qid=%s", question.get("question_id"))

    async def _prompt_disposition(self, msg: dict, request_id: str) -> dict:
        qid = str(msg.get("question_id") or "")
        if self.question_guard is None:
            return self._prompt_error(request_id, "question_guard_unsupported", question_id=qid)
        from sessions import VerbError
        try:
            result = await self.question_guard.disposition(msg)
        except VerbError as exc:
            return self._prompt_error(request_id, exc.code, **{**exc.extra, "question_id": qid, "message": str(exc)})
        return {"type": "prompt.disposition.ok", "request_id": request_id, "ok": True, **result}

    def _wake_await_waiters(self, notification_id: str, answer: dict) -> None:
        for future in list(self._await_waiters.get(notification_id, set())):
            if not future.done():
                future.set_result(answer)

    async def create_internal_notification(
        self,
        *,
        producer: str,
        title: str,
        body: str,
        severity: str = "warning",
        dedup_key: str | None = None,
    ) -> dict:
        """Create and surface a daemon-owned notification without a wire round trip."""
        await self._await_ready()
        record = await self._db.call(
            "create_notification",
            producer=producer,
            title=title,
            body=body,
            severity=severity,
            dedup_key=dedup_key,
            actions=None,
            ttl_seconds=None,
            answer_to_stream_id=None,
        )
        client_record = await self._serialize(record)
        if self._broadcast is not None:
            await self._broadcast({"type": "notification", "notification": client_record})
        return client_record or {}

    async def get_internal_notification_by_dedup(self, *, producer: str, dedup_key: str) -> dict | None:
        """Reconcile daemon publication across open and historical rows."""
        await self._await_ready()
        return await self._db.call("get_latest_by_dedup", producer=producer, dedup_key=dedup_key)

    # -- prompt.* dispatch (lifted) ---------------------------------------

    async def prompt(self, msg: dict[str, Any]) -> dict[str, Any]:
        # A secret card's name is held outside the host-transfer lock, the order secret.put takes them.
        try:
            question = await self._secret_question_answered_by(msg)
        except Exception as exc:  # noqa: BLE001 - never answer a card whose lock could not be found
            log.warning("prompt refused: its question could not be read error=%s", type(exc).__name__)
            return self._prompt_error(str(msg.get("request_id") or ""), "question_read_failed",
                                      message="the question could not be read; try again")
        async with self._secret_name_held(question):
            reply = await self._prompt_dispatch(msg)
        # The full plan leaves in one place: the open question an authorized reader asked for by its ID.
        if msg.get("type") != "prompt.status" or (reply.get("question") or {}).get("state") != QUESTION_STATE_OPEN:
            reply = {**reply, **({"question": _without_plan(reply["question"])} if "question" in reply else {}),
                     **({"questions": [_without_plan(q) for q in reply["questions"]]} if "questions" in reply else {})}
        return reply

    async def _prompt_dispatch(self, msg: dict[str, Any]) -> dict[str, Any]:
        async with self._host_transfer_lock:
            await self.project_host_transfer()
            auth = msg.get('_auth_context') or {}
            store = getattr(self._sessions, 'store', None)
            if auth.get('token_verified') and store is not None:
                sid = auth.get('stream_id')
                row = await store.fetch_session(*sid.split(':',1)) if sid and ':' in sid else None
                generation = auth.get('session_generation') or (row or {}).get('session_generation')
                from store_host_transfer import TransferError
                try:
                    await store.require_current_actor(sid, generation)
                except TransferError as exc:
                    code = 'stream_ownership_unverified' if exc.code == 'actor_generation_changed' else exc.code
                    return self._prompt_error(str(msg.get('request_id') or ''), code)
            return await self._prompt_locked(msg)

    async def _prompt_locked(self, msg: dict[str, Any]) -> dict[str, Any]:
        request_id = str(msg.get("request_id") or "")
        verb = str(msg.get("type") or "")
        try:
            await self._await_ready()
            if verb in {"prompt.status", "prompt.cancel", "prompt.disposition", "prompt.snooze"}:
                question = await self._db.call("get_agent_question", str(msg.get("question_id") or ""))
                if verb == "prompt.status" and (question or {}).get("origin_thread_id"):
                    try:
                        handler = await thread_assets.authorized_handler(
                            self.thread_ledger, question["origin_thread_id"], msg.get("_auth_context") or {}, item=question)
                    except ValueError:
                        return self._prompt_error(request_id, "question_unauthorized")
                    return {"type": "prompt.status.ok", "request_id": request_id, "ok": True,
                            "question": thread_assets.project(question, handler)}
                if not await self._private_question_allowed(question, msg.get("_auth_context") or {},
                        allow_lead=verb in {"prompt.status", "prompt.cancel"}):
                    return self._prompt_error(request_id, "question_unauthorized")
            if verb == "prompt.ask":
                raw = msg.get("envelope")
                if "origin_thread_id" in msg or (isinstance(raw, dict)
                                                 and ("origin_thread_id" in raw or "thread_id" in raw)):
                    return self._prompt_error(request_id, "prompt_invalid", message="use top-level thread_id")
                # A known replay is resolved before the producer lifecycle lock:
                # publication holds that lock, and an approved replay must still
                # return its in-flight state without waiting for publication.
                auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
                from thread_direct import reserved_name
                if (self._lane_rulings is not None and isinstance(raw, dict)
                        and not reserved_name(raw.get("producer_stream_id"))
                        and auth.get("token_verified") is True
                        and auth.get("stream_id") == raw.get("producer_stream_id") == msg.get("from_stream_id")
                        and auth.get("session_generation")
                        and not raw.get("_assistant_composite_question_proxy")
                        and not auth.get("assistant_composite_question_proxy")):
                    envelope, actions = self._validate_prompt_envelope_and_actions(raw, msg.get("actions"))
                    envelope = _with_predecessor(envelope, msg)
                    row = await self._lane_rulings.question_row(str(auth["stream_id"]), str(auth["session_generation"]), str(envelope.get("question_id") or ""))
                    if row:
                        intent = json.loads(row["intent_json"])
                        origin = intent.get("origin_thread_id")
                        if origin:
                            if (msg.get("thread_id", origin) != origin
                                    or await thread_assets.desk_home(self.thread_ledger, auth) != origin):
                                return self._prompt_error(request_id, "assistant_ruling_intent_changed")
                        elif "thread_id" in msg:
                            return self._prompt_error(request_id, "assistant_ruling_intent_changed")
                        original = intent["envelope"]
                        if not envelope.get("spec_id"):
                            envelope = {**envelope, "spec_id": original.get("spec_id")}
                        if _is_secret_view_envelope(envelope):
                            # A held retry keeps the server's original identity and clock.
                            envelope["producer_session_generation"] = auth["session_generation"]
                            refused = await self.secret_view_ask_refusal(msg, envelope, request_id)
                            if refused is None:
                                envelope, refused = await self.secret_view_ask_card(msg, envelope, request_id, held=original)
                            if refused is not None:
                                return refused
                        frozen = _freeze_prompt(envelope, actions, msg)
                        from assistant_lane_rulings import _question_digest
                        if _question_digest(frozen) != row["intent_digest"]:
                            return self._prompt_error(request_id, "assistant_ruling_intent_changed", question_id=str(envelope.get("question_id") or ""))
                        return {**self._lane_rulings.question_reply(row), "request_id": request_id}
                # Ask admission cannot slip behind a handoff's transfer/close.
                producer = str((msg.get("envelope") or {}).get("producer_stream_id") or "") if isinstance(msg.get("envelope"), dict) else ""
                lock = getattr(self._sessions, "_lifecycle_lock", None)
                lifecycle = lock(*self._sessions.split(producer)) if callable(lock) and ":" in producer else nullcontext()
                from work_goal_tracking import QUESTION_PREFIX
                if (isinstance(raw, dict) and not reserved_name(producer) and not _is_secret_envelope(raw)
                        and not _nullable_text(raw.get("dedup_key")).startswith(QUESTION_PREFIX)):
                    msg = await thread_assets.with_desk_home(self.thread_ledger, msg, auth)
                fence = thread_assets.admission_fence(self.thread_ledger) if "thread_id" in msg else nullcontext()
                async with fence, lifecycle:
                    return await self._prompt_ask(msg, request_id)
            if verb == "prompt.status":
                qid = str(msg.get("question_id") or "")
                if question is None:
                    auth = msg.get("_auth_context") or {}
                    row = await self._lane_rulings.question_row(str(auth.get("stream_id") or ""), str(auth.get("session_generation") or ""), qid) if self._lane_rulings and auth.get("token_verified") else None
                    if row is None and self._lane_rulings:
                        row = await self._lane_rulings.question_row_by_id(qid)
                    if row:
                        held = self._lane_rulings.question_reply(row)
                        return {"type": "prompt.status.ok", "request_id": request_id, "ok": True,
                                "state": "held", **{k: v for k, v in held.items() if k not in {"type"}}}
                    return self._prompt_error(request_id, "question_not_found", question_id=qid)
                question = await self._expire_if_stale(question)
                return {"type": "prompt.status.ok", "request_id": request_id, "ok": True,
                        "question": _without_later(question, question)}
            if verb == "prompt.answer":
                return await self._prompt_answer(msg, request_id)
            if verb == "prompt.disposition":
                return await self._prompt_disposition(msg, request_id)
            if verb == "prompt.cancel":
                return await self._prompt_cancel(msg, request_id)
            if verb == "prompt.snooze":
                return await self._prompt_snooze(msg, request_id)
            if verb == "prompt.list":
                return await self._prompt_list(msg, request_id)
            return self._prompt_error(request_id, "prompt_unknown_command", command=verb)
        except PlanAnswerRefused as exc:
            return self._prompt_error(request_id, exc.code, question_id=str(msg.get("question_id") or ""),
                                      message=exc.message or exc.code)
        except QuestionFormatError as exc:
            error_code = "ack_removed" if exc.rule == "ack_removed" else "prompt_invalid"
            return self._prompt_error(request_id, error_code, message=str(exc),
                                      field=exc.field, rule=exc.rule)
        except InvalidNotification as exc:
            return self._prompt_error(request_id, "prompt_invalid", message=str(exc))
        except NotificationTerminalState as exc:
            return self._prompt_error(request_id, "question_terminal_state",
                                      question_id=str(msg.get("question_id") or ""),
                                      state=str(exc.args[0] if exc.args else ""))
        except NotificationNotFound:
            return self._prompt_error(request_id, "question_not_found",
                                      question_id=str(msg.get("question_id") or ""))
        except ValueError as exc:
            if str(exc) == "thread_writer_upgrade_required":
                return self._prompt_error(request_id, str(exc), message=(
                    "Use --thread-id for the thread you lead or ask through the desk."))
            return self._prompt_error(request_id, "prompt_invalid", message=str(exc))
        except NotificationStoreError as exc:
            return self._prompt_error(request_id, "notification_store_error", message=str(exc))

    async def _prompt_ask(self, msg: dict, request_id: str) -> dict:
        envelope = msg.get("envelope")
        if not isinstance(envelope, dict):
            return self._prompt_error(request_id, "prompt_invalid", message="envelope must be an object")
        if _is_secret_view_envelope(envelope):
            refused = await self.secret_view_ask_refusal(msg, envelope, request_id)
            if refused is not None:
                return refused
        envelope, actions = self._validate_prompt_envelope_and_actions(envelope, msg.get("actions"))
        envelope = _with_predecessor(envelope, msg)
        await self._require_card_blobs(envelope)
        producer = str(envelope.get("producer_stream_id") or "").strip()
        question_id = str(envelope.get("question_id") or "")
        if not producer:
            return self._prompt_error(request_id, "producer_unverified", question_id=question_id,
                                      message="producer_stream_id is required")
        # Verified producer identity: the ask must carry a verified stream token
        # whose owner is the producer. This rejects a forged payload identity and
        # an unverified/service-only producer rather than storing a NULL producer.
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        assistant_proxy = bool(
            auth.get("assistant_composite_question_proxy") is True
            and envelope.get("_assistant_composite_question_proxy") is True
        )
        if envelope.get("_assistant_composite_question_proxy") is True and not assistant_proxy:
            return self._prompt_error(request_id, "assistant_question_proxy_unverified",
                                      question_id=question_id)
        if _is_secret_envelope(envelope):
            await self._check_secret_ask(envelope, assistant_proxy)
        if not (
            auth.get("token_verified") is True
            and str(auth.get("stream_id") or "") == producer
            and str(msg.get("from_stream_id") or "") == producer
        ):
            return self._prompt_error(request_id, "stream_ownership_unverified",
                                      question_id=question_id,
                                      message="prompt.ask requires a verified producer stream token")
        if plan_revision_of({"envelope": envelope}) is not None:
            if assistant_proxy:
                raise QuestionFormatError(
                    field="card", rule="plan_asker_refused",
                    message="a question answered by chat reply cannot carry a plan; ask with prompt ask instead")
            self._require_plan_fits(msg, envelope, actions)
            if not self.plan_cards_on and await self._db.call("get_agent_question", question_id) is None:
                return self._plan_disabled(request_id, question_id)
        # An open visible seat or the authenticated current assistant may ask.
        # Other hidden/subagent seats must ask their parent by a normal tell.
        # Rechecked here under the current session inventory before creation.
        from work_goal_tracking import QUESTION_BINDING, QUESTION_KEY, QUESTION_PREFIX
        key = envelope["dedup_key"]
        envelope.pop(QUESTION_BINDING, None)
        goal_question = key.startswith(QUESTION_PREFIX)
        if goal_question and _is_secret_view_envelope(envelope):
            return self._prompt_error(request_id, "secret_view_request_invalid", question_id=question_id)
        if goal_question and not QUESTION_KEY.fullmatch(key):
            return self._prompt_error(request_id, "prompt_invalid", question_id=question_id,
                                      message="invalid goal disposition key")
        from thread_direct import reserved_name
        private = reserved_name(producer)
        if "thread_id" in msg:
            if (private or goal_question or _is_secret_envelope(envelope)
                    or self._sessions is None):
                return self._prompt_error(request_id, "question_unauthorized", question_id=question_id)
        if private and not await self._private_question_allowed({"producer_stream_id": producer}, auth, admitting=True):
            return self._prompt_error(request_id, "question_unauthorized", question_id=question_id)
        # Private question cards use the direct owner audience, never a
        # front-desk proxy or a broader lane's ruling queue.
        generation: str | None = None
        if self._sessions is not None:
            row = self._sessions.get(producer)
            if not isinstance(row, dict) and self._notice_store is not None:
                host, name = self._sessions.split(producer)
                row = await self._notice_store.fetch_session(host, name)
            if not isinstance(row, dict) or str(row.get("status") or "open") != "open":
                return self._prompt_error(request_id, "producer_not_open",
                                          question_id=question_id,
                                          message="producer session is not open")
            generation = _nullable_text(row.get("session_generation")) or None
            # Other visibility classes require current-binding authentication.
            visibility = str(row.get("visibility") or "")
            if visibility not in ("default", "visible") and not assistant_proxy and not private:
                binding = await self._assistant_binding() if self._assistant_binding else {}
                bound_assistant = bool(
                    generation and isinstance(binding, dict)
                    and binding.get("stream_id") == producer
                    and auth.get("session_generation") == generation == binding.get("generation")
                )
                if not bound_assistant:
                    if "thread_id" in msg or _is_secret_view_envelope(envelope):
                        return self._prompt_error(request_id, "ask_parent", question_id=question_id)
                    parent = _nullable_text(row.get("parent_stream_id")) or None
                    if not parent and self.thread_ledger is not None:
                        # No parent to ask: file it as a request, which reaches the lane lead or the front desk.
                        words = (f"Question for the operator from hidden seat {producer}, which has no parent. "
                                 "Ask the operator or answer it by tell.\n" + json.dumps(
                                     {key: envelope.get(key) for key in ("question_id", "title", "body", "options")}))
                        try:
                            filed = await self.thread_ledger.request(
                                "request", {"words": words[:2000], "request_id": "question:" + question_id}, auth)
                        except ValueError:
                            filed = {"deliveries": []}
                        if filed["deliveries"]:
                            return {"type": "prompt.ask.held", "request_id": request_id, "ok": True,
                                    "question_id": question_id,
                                    "routed_to": [item["recipient"][0] for item in filed["deliveries"]]}
                    message = (
                        "only an operator-visible seat may ask; ask your parent by a normal tell"
                        if parent else
                        "only an operator-visible seat may ask, and no parent is registered"
                    )
                    return self._prompt_error(request_id, "ask_parent", question_id=question_id,
                                              parent_stream_id=parent, message=message)
        if "home_people" in envelope or "home_message_ids" in envelope:
            import home_profiles
            ledger = self.thread_ledger
            if (not ledger or not await self._is_bound_front_desk(auth)
                    or not home_profiles.settings() or _is_secret_envelope(envelope)):
                return self._prompt_error(request_id, "question_unauthorized", question_id=question_id)
            if "home_message_ids" in envelope:
                ids = envelope["home_message_ids"]
                if ("home_people" in envelope or not isinstance(ids, list) or not 1 <= len(ids) <= 128
                        or not all(isinstance(i, str) and 1 <= len(i) <= 256 for i in ids)):
                    raise ValueError("home_source_invalid")
                audience = await ledger.write(lambda conn: home_profiles.recipients(conn, ledger.composite_stream, ids))
            else:
                people = home_profiles.explicit(envelope["home_people"])
                audience = await ledger.write(lambda conn: home_profiles.started(conn, people))
            envelope["_home_recipients"] = audience
        if generation is not None:
            envelope = {**envelope, "producer_session_generation": generation}
        spec_omitted = not envelope.get("spec_id")
        if spec_omitted and not goal_question and self._sessions is not None and isinstance(row, dict):
            # A question belongs to the asker's work assignment unless it names one (D1).
            from store_specs import effective_assignment
            assigned = effective_assignment(row)
            if assigned:
                envelope = {**envelope, "spec_id": assigned}

        if _is_secret_view_envelope(envelope):
            envelope, refused = await self.secret_view_ask_card(msg, envelope, request_id)
            if refused is not None:
                return refused
        frozen = _freeze_prompt(envelope, actions, msg)
        if "thread_id" in msg:
            if generation != auth.get("session_generation"):
                return self._prompt_error(request_id, "question_unauthorized", question_id=question_id)
            if assistant_proxy:
                from thread_home import source_belongs

                ledger = self.thread_ledger
                if not ledger or not ledger.protected_home or not await ledger.write(
                        lambda conn: source_belongs(conn, ledger.composite_stream, msg["thread_id"])):
                    return self._prompt_error(request_id, "question_unauthorized", question_id=question_id)
            report = _card_report(envelope)
            if report and msg["thread_id"] == "new":
                raise ValueError("report_thread_mismatch")
            card = envelope.get("card") or {}
            plain_question = (not report and "design" not in card
                              and not collect_blobs(card, envelope["options"]))
            frozen["origin_thread_id"], _, _ = await thread_assets.admit(
                self.thread_ledger, msg["thread_id"], auth, producer,
                kind="report" if report else "question", key=report["asset_id"] if report else question_id,
                question_key=question_id, plain_question=plain_question)
        if goal_question:
            async with self._goal_question_input:
                if not await self._is_bound_front_desk(auth):
                    return self._prompt_error(request_id, "question_unauthorized", question_id=question_id)
                envelope[QUESTION_BINDING] = True
                envelope.pop("spec_id", None)
                return await self._prompt_publish(frozen, request_id=request_id, spec_omitted=spec_omitted)
        if self._lane_rulings is not None and not assistant_proxy and not private:
            if await self._db.call("get_agent_question", question_id) is None:
                # A held ask is checked now, as well as when it is released.
                await self._require_report(envelope, frozen.get("origin_thread_id"))
            try:
                held = await self._lane_rulings.request_question(frozen, auth, spec_omitted=spec_omitted)
            except ValueError as exc:
                if str(exc) == "assistant_ruling_intent_changed":
                    return self._prompt_error(request_id, str(exc), question_id=question_id)
                raise
            if held is not None:
                return {**held, "request_id": request_id}
        return await self._prompt_publish(frozen, request_id=request_id, spec_omitted=spec_omitted)

    @property
    def plan_cards_on(self) -> bool:
        return os.environ.get(PLAN_CARDS_ENV, "1").strip().lower() in _SWITCH_ON

    def _plan_disabled(self, request_id: str, question_id: str) -> dict:
        return self._prompt_error(request_id, "plan_disabled", question_id=question_id,
                                  message="plans on question cards are turned off here")

    @staticmethod
    def _require_plan_fits(msg: dict, envelope: dict, actions: list) -> None:
        """Refuse a question no reader could receive. The largest reply repeats the envelope's fields in the
        question, its columns and its notification, and holds the plan once."""
        from server import WS_MAX_SIZE, _encode_frame

        def size(value: Any) -> int:
            return len(_encode_frame(value).encode("utf-8"))

        card = envelope["card"]
        rest = size({**envelope, "card": _card_without_plan(card)})
        largest = max(size({key: value for key, value in msg.items() if key != "_auth_context"}),
                      3 * rest + 2 * size(actions) + size(card["plan"]) + 4096)
        if largest > WS_MAX_SIZE:
            raise QuestionFormatError(field="envelope", rule="frame_size", limit=WS_MAX_SIZE, actual=largest,
                                      message="the question is too large for one message frame")

    @property
    def secret_entry(self) -> SecretEntry:
        """The `secret.put` handler, made on first use so it needs nothing from construction."""
        entry = self.__dict__.get("_secret_entry")
        if entry is None:
            entry = self._secret_entry = SecretEntry(self, store=self.__dict__.get("_secret_store"))
        return entry

    def secret_cards_on(self) -> bool:
        """Whether a secret card may be asked or saved: the setting of spec item 6, off by default."""
        enabled = self.__dict__.get("_secret_cards_enabled")
        if enabled is not None:
            return bool(enabled())
        return os.environ.get(SECRET_CARDS_ENV, "").strip().lower() in _SWITCH_ON

    async def _check_secret_ask(self, envelope: dict, assistant_proxy: bool) -> None:
        if not self.secret_cards_on():
            raise QuestionFormatError(field="card", rule="secret_disabled",
                                      message="secret cards are not turned on in this daemon yet")
        producer = _nullable_text(envelope.get("producer_stream_id"))
        if assistant_proxy or (producer and producer == await self._bound_assistant_stream_id()):
            raise QuestionFormatError(
                field="card", rule="secret_asker_refused",
                message="the assistant answers by chat reply and cannot ask a secret card; ask a seat to ask it")

    async def secret_question(self, question_id: str) -> dict | None:
        """The stored question row for ``secret.put``, expired first if its asker is gone."""
        await self._await_ready()
        question = await self._db.call("get_agent_question", question_id)
        return await self._expire_if_stale(question) if question is not None else None

    async def record_secret_saved(self, msg: dict, question_id: str, name: str,
                                  still_trusted: Callable[[], bool]) -> str:
        """Answer a secret question ``Saved as <name>`` once every value is in the store.

        Returns ``saved``, ``closed`` (no longer an open secret question), ``unauthorized`` (the
        saving connection lost the operator's trust before the answer) or ``failed``. The answer is
        recorded here and nowhere else may carry text besides the skip.
        """
        async with self._host_transfer_lock:
            await self.project_host_transfer()
            question = await self._db.call("get_agent_question", question_id)
            if (question is None or not _is_secret_question(question)
                    or question.get("state") != QUESTION_STATE_OPEN or not await self._producer_is_current(question)):
                return "closed"
            if not still_trusted():
                return "unauthorized"
            _question, _client, already = await self._answer_free_text(
                question, text=f"Saved as {name}", note=None, actor_provenance=_actor_provenance(msg),
                request_id=str(msg.get("request_id") or ""))
            return "closed" if already else "saved"

    async def _bound_review_exists(self, record, *, include_open=False):
        return await self._db.call("bound_report_review_exists", record["origin_thread_id"],
                                   record["stream_id"], record["asset_id"], record["revision"],
                                   include_open=include_open)

    @asynccontextmanager
    async def standalone_review(self, record):
        # A linked question and a standalone review must not both decide this revision.
        async with self._wait_question_input:
            if await self._bound_review_exists(record, include_open=True):
                raise ReviewError("report_card_exists")
            yield

    async def _require_report(self, envelope: dict, origin_thread_id: str | None) -> None:
        """A report card names a current report its asker may read and no other open card names.

        Run when the question is asked, when a held ask is released and when it is published,
        never on delivery, so a later publish of the report does not hide the card.
        """
        report = _card_report(envelope)
        if report is None:
            return
        row = None
        may_read = False
        if self.report_assets is not None:
            row = await self.report_assets.report_row(report["stream_id"], report["asset_id"])
            if row is not None:
                may_read = await self.report_assets.report_may_read(str(envelope.get("producer_stream_id") or ""), row)
                if may_read and row.get("origin_thread_id") != origin_thread_id:
                    raise ValueError("report_thread_mismatch")
                if may_read and origin_thread_id and (row["review_status"] != "pending_review"
                                                      or await self._bound_review_exists(row)):
                    raise ValueError("report_already_reviewed")
        if row is not None and isinstance(row.get("revision"), int):
            # A publish whose hook failed left a card for an older publication: clear it now.
            await self._clear_report_cards(report["stream_id"], report["asset_id"], row["revision"])
        question_id = str(envelope.get("question_id") or "")
        open_ids = [question["question_id"] for question in await self._db.call("list_agent_questions", open_only=True)
                    if question["question_id"] != question_id and _same_report(_card_report(question.get("envelope")), report)]
        try:
            check_report_at_ask(report, row, may_read=may_read, open_card_ids=open_ids)
        except CardFormatError as exc:
            raise _question_format_error(exc) from exc

    async def _report_stale(self, question: dict | None) -> bool:
        """An answer to a report card whose publication is no longer the current one."""
        report = _card_report((question or {}).get("envelope"))
        if report is None or question.get("state") != QUESTION_STATE_OPEN:
            return False
        row = await self.report_assets.report_row(report["stream_id"], report["asset_id"]) if self.report_assets else None
        return row is None or row.get("revision") != report.get("revision")

    async def open_report_question(self, stream_id: str, asset_id: str) -> dict | None:
        """The open question (Later included) whose card names this report row, if any."""
        target = {"stream_id": stream_id, "asset_id": asset_id}
        for question in await self._db.call("list_agent_questions", open_only=True):
            if _same_report(_card_report(question.get("envelope")), target):
                return question
        return None

    async def bound_report_published(self, stream_id, asset_id, revision):
        # Bound questions never transfer with the publisher. Serialize with
        # card creation without taking the transfer lock under the seat lock.
        async with self._wait_question_input:
            return await self._clear_report_cards(stream_id, asset_id, revision)

    async def report_published(self, stream_id: str, asset_id: str, revision: int) -> list[str]:
        """The report row was published again: clear the cards that name an older publication.

        Each leaves every client as a question closed elsewhere, and its asker is told once
        through the outbox. Returns the cleared question ids.
        """
        async with self._host_transfer_lock:
            return await self._clear_report_cards(stream_id, asset_id, revision)

    async def _clear_report_cards(self, stream_id: str, asset_id: str, revision: int) -> list[str]:
        """`report_published` for a caller that already holds the transfer lock, or needs none."""
        cleared: list[str] = []
        target = {"stream_id": stream_id, "asset_id": asset_id}
        for question in await self._db.call("list_agent_questions", open_only=True):
            report = _card_report(question.get("envelope"))
            if not _same_report(report, target) or report.get("revision") == revision:
                continue
            nid = str(question.get("notification_id") or "")
            if not nid or not await self._db.call("expire_open_question", nid, reason="report_superseded"):
                continue
            cleared.append(str(question["question_id"]))
            await self._broadcast_notification_by_id(nid)
            await self._queue_superseded_notice(question, asset_id, revision)
        return cleared

    def _report_guard(self, question, *, recovering_home_answer=False):
        if design_review.card_design(question) is not None and hasattr(self.report_assets, "design_answered"):
            question_id = str(question.get("question_id") or "")
            # Counts the review's comments inside the answer's acceptance; writes nothing (Contract 11).
            return lambda answer: self.report_assets.design_answered(question_id, answer)
        report = _card_report((question or {}).get("envelope"))
        guard = getattr(self.report_assets, "answer_guard", None)
        if not report or guard is None:
            return None

        def check(answer):
            if answer.get("selections") or answer.get("custom_text") != QUESTION_SKIP_TEXT:
                # Only a recovered direct USER with proof in the canonical home
                # can proceed past a later saved Submit for this same question.
                # Its committed answer causes that receipt to become superseded.
                if recovering_home_answer:
                    guard(report, accepted_home_question=question["question_id"])
                else:
                    guard(report)
        return check

    async def _resume_pending(self, exc):
        pending = exc.fields.get("pending")
        if pending and not pending.get("home_answer_actor"):
            try:
                await self.report_assets._deliver_submit(pending)
            except Exception as failure:
                # The older answer is still refused with report_unsent_pending.
                log.warning("report Submit still pending after answer guard: %s", type(failure).__name__)

    async def home_report_submit_actor(self, question, auth):
        if not _is_assistant_composite_question(question) or not question.get("origin_thread_id"):
            return None
        ledger = self.thread_ledger
        if not ledger or not ledger.protected_home or not auth.get("credential_id"):
            return None
        from thread_home import source_belongs
        from thread_record import operator

        stream = ledger.composite_stream
        if not await ledger.write(lambda conn: source_belongs(conn, stream, question["origin_thread_id"])):
            return None
        try:
            return operator(ledger, auth)
        except ValueError:
            return None

    async def check_report_submit(self, msg, question, *, home_answer_actor=None):
        # Reuse the actual answer route all the way through validation, including
        # its generation and source checks. No wire value can request a dry run.
        probe = dict(type="prompt.answer", question_id=question["question_id"],
                     selections=["accept"], _auth_context=msg["_auth_context"])
        if home_answer_actor:
            probe["_auth_context"] = {**probe["_auth_context"], "assistant_composite_question_answer_proxy": True}
        if "source_message_id" in msg:
            probe["source_message_id"] = msg["source_message_id"]
        bound = question.get("origin_thread_id")
        async with self._wait_question_input if bound else self._host_transfer_lock:
            if not bound:
                await self.project_host_transfer()
            try:
                result = await self._prompt_answer(probe, msg.get("request_id", ""), preflight=True)
            except ReportPreflightPassed:
                return None
            except (InvalidNotification, NotificationResolutionConflict, NotificationNotFound) as exc:
                return self._prompt_error("", "prompt_invalid", message=str(exc))
            return result if result.get("error_code") else self._prompt_error("", "report_card_missing")

    async def _feedback_delivered(self, row):
        metadata = self._notice_metadata(row)
        if self.report_assets and metadata.get("origin_thread_id") and metadata.get("report_submit_id"):
            await self.report_assets.feedback_delivered(metadata["report_submit_id"])

    async def _feedback_owner(self, receipt):
        """Derive the recipient only from the durable review and current assignment."""
        report = await self.report_assets.report_row(receipt["stream_id"], receipt["asset_id"])
        if not self.report_assets.same_publication(report, receipt):
            return None
        if receipt.get("standalone"):
            if report["review_status"] != receipt["result"]["outcome"]:
                return None
        else:
            question = await self._db.call("get_agent_question", receipt["question_id"])
            if not question or any(question.get(key) != receipt[key] for key in (
                    "notification_id", "origin_thread_id", "producer_stream_id", "producer_session_generation")):
                return None
            card = _card_report(question["envelope"])
            if not card or any(card.get(k) != report[k] for k in ("stream_id", "asset_id", "revision")):
                return None
        handler = await thread_assets.answer_handler(self.thread_ledger, receipt["origin_thread_id"], report)
        if not handler:
            return None
        return dict(origin_thread_id=receipt["origin_thread_id"], stream_id=receipt["stream_id"],
                    asset_id=receipt["asset_id"], revision=report["revision"],
                    report_submit_id=receipt["result"]["submit_id"],
                    question_id=receipt.get("question_id"), notification_id=receipt.get("notification_id"),
                    producer_stream_id=handler["stream_id"], producer_session_generation=handler["generation"])

    async def _enqueue_owned_notice(self, kind, notice, body, owner):
        try:
            return await self._outbound.enqueue(
                kind=kind, dedupe_key=notice, tell_id=notice, body=body,
                recipient_stream_id=owner["producer_stream_id"], metadata=owner)
        except OutboundNoticeConflict:
            if not owner.get("origin_thread_id"):
                raise
            prior = await self.thread_ledger.write(lambda conn: thread_assets.refresh_notice(
                conn, self.thread_ledger, kind, notice, body, owner))
            if not prior:
                raise
            # Only confirmed proof can settle a prior recipient's notice.
            return prior if prior.get("delivered_at") else {}

    async def _queue_feedback(self, receipt, notice, body):
        owner = await self._feedback_owner(receipt)
        if not owner or not self._outbound:
            return "pending"
        row = await self._enqueue_owned_notice(NOTICE_KIND_NOTIFICATION_SUPERSEDED, notice, body, owner)
        # A restart can interrupt the callback after the outbox commits proof.
        return "delivered" if row.get("delivered_at") else "pending"

    async def deliver_report_submit(self, receipt):
        result = receipt["result"]
        submit_id = result["submit_id"]
        if result["left"] or receipt.get("standalone"):
            notice = "report-submitted-" + hashlib.sha256(submit_id.encode()).hexdigest()
            if receipt.get("standalone"):
                body = (f"[asset.review] {result['outcome']} stream_id={receipt['stream_id']} "
                        f"asset_id={receipt['asset_id']} revision={result['revision']} unresolved={receipt['unresolved']}")
                return await self._queue_feedback(receipt, notice, body)
            nid, aid = receipt["notification_id"], receipt["asset_id"]
            body = (f"[report.submitted] notification_id={nid} asset_id={aid} revision={result['revision']} "
                    f"accepted={result['accepted']} comments={result['comments']} left={result['left']}")
            if receipt.get("origin_thread_id"):
                return await self._queue_feedback(receipt, notice, body)
            await self._outbound.enqueue(
                kind=NOTICE_KIND_NOTIFICATION_SUPERSEDED, dedupe_key=notice, tell_id=notice,
                recipient_stream_id=receipt["producer_stream_id"], body=body,
                metadata={**{k: receipt[k] for k in ("notification_id", "question_id", "producer_stream_id",
                                                      "producer_session_generation", "asset_id")},
                          "revision": result["revision"]})
            return "delivered"

        question = await self._db.call("get_agent_question", receipt["question_id"])
        if not question or question["notification_id"] != receipt["notification_id"]:
            return "superseded"
        if receipt.get("home_answer_actor"):
            return await self._deliver_home_report_submit(receipt, question)
        if question["state"] == "open" and not await self._report_stale(question):
            count = receipt["unresolved"]
            text = ("1 comment" if count == 1 else f"{count} comments") if count else None
            try:
                await self._answer_choice(
                    question, value=None, selections=[result["outcome"]], custom_text=text, note=None,
                    actor_provenance=_actor_provenance({"_auth_context": {"operator_authenticated": True}}),
                    submit_id=submit_id)
            except (NotificationResolutionConflict, NotificationTerminalState):
                pass  # Another answer won. Check the durable owner below.
        stored = await self._db.call("get_notification", receipt["notification_id"])
        owner = ((stored or {}).get("resolution") or {}).get("v2_answer_delivery") or {}
        if owner.get("report_submit_id") != submit_id:
            return "superseded"
        if receipt.get("origin_thread_id") and stored["resolution"].get("delivery_status") != "delivered":
            return "pending"
        return "delivered"

    async def _deliver_home_report_submit(self, receipt, question):
        ledger = self.thread_ledger
        if not ledger or not ledger.protected_home or not _is_assistant_composite_question(question):
            return "pending"
        result = receipt["result"]
        report = await self.report_assets.report_row(receipt["stream_id"], receipt["asset_id"])
        card = _card_report(question["envelope"])
        origin = receipt["origin_thread_id"]
        if (not self.report_assets.same_publication(report, receipt) or not card
                or question.get("origin_thread_id") != origin
                or any(question.get(key) != receipt[key] for key in ("producer_stream_id", "producer_session_generation"))
                or any(card.get(key) != report[key] for key in ("stream_id", "asset_id", "revision"))):
            return "superseded"
        from thread_home import _owner, source_belongs

        composite, stream = ledger.composite, ledger.composite_stream
        home = await ledger.write(lambda conn: _owner(conn, stream) if source_belongs(conn, stream, origin) else None)
        if not home:
            return "pending"
        proof = {"thread_id": home, "submit_id": result["submit_id"], "asset_stream_id": receipt["stream_id"],
                 "asset_id": receipt["asset_id"], "revision": result["revision"], "question_id": question["question_id"]}
        input_id = "report-submit-" + hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
        body = "Accepted the report." if result["outcome"] == "accept" else "Submitted report feedback."
        source = {"message_id": input_id, "body": body, "verified": True, "route": "assistant_composite_reply",
                  "report_submit_id": proof["submit_id"], "report_revision": proof["revision"]}
        if question["state"] == "open":
            try:
                await composite.accept_input({"msg_id": input_id, "message": body,
                                              "reply_to_question_id": question["question_id"], "thread_home_v2": True},
                                             operator_principal=receipt["home_answer_actor"], home_report=proof)
            except ValueError as exc:
                if str(exc) in {"assistant_home_report_pending", "thread_append_v2_disabled", "assistant_direct_binding_invalid",
                                "assistant_home_question_settled", "assistant_home_question_answer_pending"}:
                    return "pending"
                raise
        async with self._wait_question_input:
            current = await self._db.call("get_agent_question", question["question_id"])
            if not current:
                return "superseded"
            if current["state"] == "open":
                count = receipt["unresolved"]
                text = ("1 comment" if count == 1 else f"{count} comments") if count else None
                try:
                    current, _, _ = await self._answer_choice(
                        current, value=None, selections=[result["outcome"]], custom_text=text, note=None,
                        actor_provenance=_actor_provenance({"_auth_context": {"operator_authenticated": True}}),
                        answer_source=source, submit_id=proof["submit_id"])
                except (NotificationResolutionConflict, NotificationTerminalState):
                    return "pending"
            if (current.get("answer") or {}).get("source") != source:
                return "superseded"
        await composite.store.complete_assistant_home_question(stream_id=stream, input_identity=input_id,
                                                                question_id=question["question_id"])
        route = await composite.store.get_assistant_composite_route(stream_id=stream, input_identity=input_id)
        if route and route.get("delivery_state") == "landed":
            return "delivered"
        composite.wake_route_worker()
        return "pending"

    async def _queue_superseded_notice(self, question: dict, asset_id: str, revision: int) -> None:
        producer = _nullable_text(question.get("producer_stream_id"))
        generation = _nullable_text(question.get("producer_session_generation"))
        if self._outbound is None or not producer or not generation:
            return
        notice_id = f"notification-superseded-{uuid.uuid4().hex}"
        nid = str(question["notification_id"])
        body = f"[notification.superseded] notification_id={nid} asset_id={asset_id} revision={revision}"
        await self._outbound.enqueue(
            kind=NOTICE_KIND_NOTIFICATION_SUPERSEDED, dedupe_key=notice_id, recipient_stream_id=producer,
            body=body, tell_id=notice_id,
            metadata={"notification_id": nid, "question_id": question.get("question_id"),
                      "producer_stream_id": producer, "producer_session_generation": generation,
                      "asset_id": asset_id, "revision": revision})

    async def _superseded_delivery_guard(self, row: dict) -> NoticeDecision | None:
        metadata = self._notice_metadata(row)
        if metadata.get("origin_thread_id"):
            if not self.report_assets:
                return NoticeDecision.defer("thread_feedback_pending")
            receipt = await self.report_assets.pending_feedback(metadata["report_submit_id"])
            if (not receipt or row["recipient_stream_id"] != metadata["producer_stream_id"]
                    or await self._feedback_owner(receipt) != metadata):
                return NoticeDecision.defer("thread_feedback_pending", "await the current authorized handler")
            if (row["attempts"] > 1 or row.get("proof_binding")
                    or await self._comms.store.get_tell_delivery(row["tell_id"])):
                return NoticeDecision.defer("thread_feedback_uncertain", "reconcile the original attempt")
            return None
        host, name = self._sessions.split(metadata["producer_stream_id"])
        current = await self._comms.store.fetch_session(host, name)
        if (current is None or current.get("status") != "open"
                or current.get("session_generation") != metadata["producer_session_generation"]):
            return NoticeDecision.terminal(
                "question_producer_gone", "the asking generation is gone; nothing to tell")
        return None

    async def _require_card_blobs(self, envelope: dict) -> None:
        """A typed card names only pictures that are already in the blob store."""
        card = envelope.get("card")
        if card is None or self._blob_check is None:
            return
        claims = {(b["sha"], b["mime"], b["bytes"]): b for b in collect_blobs(card, envelope["options"])}
        for blob in claims.values():
            problem = await self._blob_check(blob)
            if problem == "missing":
                raise QuestionFormatError(
                    field="card", rule="card_blob_missing",
                    message=f"names a blob that is not in the blob store ({blob['sha'][:12]}); upload it first")
            if problem:
                raise QuestionFormatError(
                    field="card", rule="card_blob_mismatch",
                    message=f"gives a size or picture type that differs from the stored blob ({blob['sha'][:12]})")

    async def _prompt_publish(self, frozen: dict, request_id: str, *, spec_omitted: bool = False,
                              released_for: dict | None = None) -> dict:
        """`released_for` is the asker of a held question, whose place in its thread is checked again now."""
        envelope, actions = frozen["envelope"], frozen["actions"]
        question_id = str(envelope.get("question_id") or "")
        generation = envelope.get("producer_session_generation")
        existing = await self._db.call("get_agent_question", question_id)
        if isinstance(existing, dict):
            if existing.get("origin_thread_id") != frozen.get("origin_thread_id"):
                return self._prompt_error(request_id, "prompt_question_replay_conflict", question_id=question_id)
            existing_envelope = (
                existing.get("envelope")
                if isinstance(existing.get("envelope"), dict) else {}
            )
            existing_generation = (
                _nullable_text(existing_envelope.get("producer_session_generation")) or None
            )
            if (generation is not None and existing_generation is not None
                    and existing_generation != generation):
                return self._prompt_error(
                    request_id, "prompt_question_generation_conflict",
                    question_id=question_id,
                    message="question_id belongs to a prior producer generation; use a fresh id")
            existing_notification = await self._db.call(
                "get_notification", str(existing.get("notification_id") or "")
            )
            existing_actions = (
                existing_notification.get("actions")
                if isinstance(existing_notification, dict)
                and isinstance(existing_notification.get("actions"), list)
                else []
            )
            # An omitted spec_id is not the caller's input: a retry replays the stored one.
            retried = {**envelope, "spec_id": existing_envelope.get("spec_id")} if spec_omitted else envelope
            if self._prompt_notice_material(
                existing_envelope, existing_actions
            ) != self._prompt_notice_material(retried, actions):
                return self._prompt_error(request_id, "prompt_question_replay_conflict",
                                          question_id=question_id)
            await thread_assets.finish_admission(self.thread_ledger, existing, "question")
            binding = await self._bind_design_review(existing) if existing.get("state") == "open" else None
            client_notification = await self._serialize(existing_notification)
            return {
                "type": "prompt.ask.ok", "request_id": request_id, "ok": True,
                "question": _without_plan(existing), "notification": client_notification,
                **self._comments_asset(binding),
            }
        if plan_revision_of({"envelope": envelope}) is not None and not self.plan_cards_on:
            return self._plan_disabled(request_id, question_id)

        origin = frozen.get("origin_thread_id")
        if origin and released_for is not None and plan_revision_of({"envelope": envelope}) is not None:
            try:
                await thread_assets.admit(self.thread_ledger, origin, released_for, envelope["producer_stream_id"],
                                          kind="question", key=question_id, question_key=question_id,
                                          plain_question=not collect_blobs(envelope["card"], envelope["options"]))
            except ValueError as exc:
                return self._prompt_error(request_id, str(exc), question_id=question_id)
        if not origin:
            from thread_direct import reserved_name
            from work_goal_tracking import QUESTION_BINDING
            if (not reserved_name(envelope.get("producer_stream_id")) and not _is_secret_envelope(envelope)
                    and not _is_secret_view_envelope(envelope) and not envelope.get(QUESTION_BINDING)):
                await thread_assets.require_legacy_writer(self.thread_ledger)
            await self._require_report(envelope, origin)
        # A secret view ask keeps the deadline it was given when asked. Whether it is already over is decided
        # at the write itself, under the store lock: one whose deadline passed, or whose switch was turned
        # off, while it was held or queued is created expired, with its audit row, and is never open.
        expire_check = self.secret_view_expiry_check(envelope["card"]) if _is_secret_view_envelope(envelope) else None
        if expire_check is not None:
            # Retire this producer's expired prompt without waiting for the next sweep.
            # The store still checks for another open card inside its write transaction.
            await self.expire_due_secret_views(self.secret_view_now(), producer=envelope["producer_stream_id"])
        async with self._wait_question_input:
            if origin:
                await self._require_report(envelope, origin)
            previous = envelope.get("supersedes_question_id")
            try:
                question = await self._db.call(
                    "create_agent_question", envelope=envelope, actions=actions,
                    severity=frozen["severity"], origin_thread_id=frozen.get("origin_thread_id"),
                    **({"expire_check": expire_check} if expire_check is not None else {}),
                    **({"supersedes": previous} if previous is not None else {}),
                )
            except PlanAnswerRefused as exc:
                return self._prompt_error(request_id, exc.code, question_id=question_id, message=exc.message or exc.code)
        if previous is not None:
            await self._question_replaced(previous)
        await thread_assets.finish_admission(self.thread_ledger, question, "question")
        # After the question row exists and before it is delivered. A failure still delivers it.
        binding = await self._bind_design_review(question)
        notification = await self._db.call("get_notification", str(question.get("notification_id") or ""))
        client_notification = await self._serialize(notification)
        # Checked once more immediately before the send, with nothing awaited in between: a card over since the
        # write expires (with its row), is answered in its closed state and is never sent as open.
        late = expire_check() if expire_check is not None and question.get("state") == "open" else None
        if late is not None:
            await self._db.call("expire_open_question", str(question.get("notification_id") or ""), reason=late)
            question = await self._db.call("get_agent_question", str(question.get("question_id") or ""))
            notification = await self._db.call("get_notification", str(question.get("notification_id") or ""))
            client_notification = await self._serialize(notification)
        if late is None and notification is not None and question.get("state") == "open":
            if self._broadcast is not None:
                await self._broadcast({"type": "notification", "notification": client_notification})
        return {
            "type": "prompt.ask.ok", "request_id": request_id, "ok": True,
            "question": _without_plan(question), "notification": client_notification,
            **self._comments_asset(binding),
        }

    async def _question_replaced(self, question_id: str) -> None:
        """Take the retired question off every screen before its successor appears."""
        question = await self._db.call("get_agent_question", question_id)
        record = await self._db.call("get_notification", str(question["notification_id"]))
        await self._question_guard_changed(record)
        await self._broadcast_notification_by_id(record["notification_id"])

    async def _bind_design_review(self, question: dict) -> dict | None:
        """The review's comment binding, created if absent. Any failure leaves the review without one."""
        if design_review.card_design(question) is None or not hasattr(self.report_assets, "bind_design_review"):
            return None
        try:
            return await self.report_assets.bind_design_review(question)
        except Exception as exc:  # noqa: BLE001 - the question is delivered either way
            log.error("design review binding not created question_id=%s error=%s",
                      question.get("question_id"), type(exc).__name__)
            return None

    @staticmethod
    def _comments_asset(binding: dict | None) -> dict:
        return {"comments_asset_id": binding["asset_id"]} if binding else {}

    async def design_review_question(self, asset_id: str) -> dict | None:
        """The design review question a reserved asset id names, if it exists."""
        question = await self._db.call("get_agent_question", asset_id[len(design_review.PREFIX):])
        return question if design_review.card_design(question) is not None else None

    async def design_guarded(self, asset_id: str, fn):
        """Run ``fn(question, is_open)`` under the notification store's lock (``with_question_open``)."""
        def run(question, is_open):
            if design_review.card_design(question) is None:
                question, is_open = None, False
            return fn(question, is_open)
        return await self._db.call("with_question_open", asset_id[len(design_review.PREFIX):], run)

    async def design_review_seats(self, question: dict | None, binding: dict | None) -> set[str]:
        """Seats that may list and resolve a review's comments: the asker and where its answer goes."""
        seats = {binding["stream_id"]} if binding else set()
        if question is None:
            return seats
        producer = _nullable_text(question.get("producer_stream_id"))
        seats.add(producer)
        if origin := question.get("origin_thread_id"):
            handler = await thread_assets.answer_handler(self.thread_ledger, origin, question)
            if handler:
                seats.add(handler["stream_id"])
        else:
            seats.add((await self._effective_host_owner(producer, self._stored_generation(question)))[0])
        from thread_direct import reserved_name
        if self.thread_ledger and reserved_name(producer):
            from thread_direct_answers import recipient
            nid = str(question.get("notification_id") or "")
            target = await self.thread_ledger.write(lambda conn: recipient(conn, nid, producer))
            if target is not None:
                seats.add(target["stream_id"])
        if _is_assistant_composite_question(question):
            seats.add(await self._bound_assistant_stream_id())
        return {seat for seat in seats if seat}

    @staticmethod
    def _prompt_notice_material(envelope: dict, actions: object) -> dict[str, Any]:
        material = {
            "envelope": {
                key: envelope.get(key)
                for key in (
                    "schema_version", "question_id", "title", "body", "context",
                    "dedup_key", "producer_stream_id", "producer_provider", "spec_id",
                    "response_mode", "options", "allow_custom", "ttl_seconds",
                    "default_action",
                )
            },
            "actions": list(actions) if isinstance(actions, list) else [],
        }
        for field in ("home_people", "home_message_ids", "supersedes_question_id"):
            if field in envelope:
                material["envelope"][field] = envelope[field]
        # Only a typed question adds the key: a question held or stored before cards
        # keeps its digest.
        if envelope.get("card") is not None:
            material["envelope"]["card"] = envelope["card"]
        return material

    @contextlib.asynccontextmanager
    async def _secret_name_held(self, question: dict | None):
        """Hold a secret card's name, as ``secret.put`` does, while another answer or Later is applied to it.

        A skip, decline or Later sent while a save is writing waits for that save, and then finds the card
        answered; it can never answer the card over a value that was stored.
        """
        envelope = (question or {}).get("envelope") if isinstance(question, dict) else None
        secret = envelope["card"].get("secret") if _is_secret_envelope(envelope) else None
        name = secret.get("name") if isinstance(secret, dict) else None
        if not isinstance(name, str) or not name:
            yield
            return
        async with self.secret_entry.name_lock(name):
            yield

    async def _secret_question_answered_by(self, msg: dict[str, Any]) -> dict | None:
        """The question a prompt.answer, prompt.snooze or notification.resolve acts on, read only to find a
        secret card's name; None for any other verb. The id is read exactly as that verb's own route reads it,
        so every id form that reaches a card also finds its lock. A failed read raises: the caller refuses the
        request rather than let it run without the lock."""
        verb = str(msg.get("type") or "")
        if verb == "prompt.answer":  # _prompt_answer: str(question_id or "")
            key, read = str(msg.get("question_id") or ""), "get_agent_question"
        elif verb == "prompt.snooze":  # _prompt_snooze takes only an exact string id
            raw = msg.get("question_id")
            key, read = (raw if isinstance(raw, str) else ""), "get_agent_question"
        elif verb == "notification.resolve":  # _notif_resolve: str(notification_id or "")
            key, read = str(msg.get("notification_id") or ""), "get_agent_question_for_notification"
        else:
            return None
        if not key:
            return None
        await self._await_ready()
        return await self._db.call(read, key)

    async def _prompt_answer(self, msg: dict, request_id: str, *, preflight=False) -> dict:
        qid = str(msg.get("question_id") or "")
        if msg.get("custom_text") == QUESTION_SKIP_TEXT and msg.get("text") is None and not any(
                msg.get(key) is not None for key in ("note", "value", "selections")):
            # A secret card's Skip as the web sends it. Every other custom_text stays refused below.
            if _is_secret_question(await self._db.call("get_agent_question", qid)):
                msg = {**{k: v for k, v in msg.items() if k != "custom_text"}, "text": QUESTION_SKIP_TEXT}
        invalid = self._answer_payload_error(msg, request_id, qid, self._prompt_error)
        if invalid is not None:
            return invalid
        question = await self._db.call("get_agent_question", qid)
        if question is None:
            return self._prompt_error(request_id, "question_not_found", question_id=qid)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if not await self._private_question_allowed(question, auth, allow_lead=False):
            return self._prompt_error(request_id, "question_unauthorized", question_id=qid)
        if (_is_assistant_composite_question(question)
                and auth.get("assistant_composite_question_answer_proxy") is not True):
            return self._prompt_error(
                request_id, "assistant_question_reply_requires_chat", question_id=qid,
                message="answer this assistant question through its composite chat reply",
            )
        if not _question_mutation_authorized(msg, question, allow_verified_agent_relay=True):
            return self._prompt_error(request_id, "question_unauthorized", question_id=qid)
        await self._check_plan(question, msg.get("plan_revision"), _plan_names(msg))
        # Only the server's composite reply route may carry its own operator message as the source.
        proxy_source = (msg.get("_answer_source") if auth.get("assistant_composite_question_answer_proxy") is True
                        and isinstance(msg.get("_answer_source"), dict) else None)
        failed, question, client, already = await self._apply_answer(
            question, msg, request_id, _actor_provenance(msg), self._prompt_error, proxy_source=proxy_source, preflight=preflight)
        if failed is not None:
            return failed
        response = {"type": "prompt.answer.ok", "request_id": request_id, "ok": True, "question": question}
        if already:
            response["already_answered"] = True
        else:
            response["notification"] = client
        return response

    @staticmethod
    def _answer_payload_error(msg: dict, request_id: str, qid: str, error: Callable[..., dict]) -> dict | None:
        # Canonical answer payload (D3): {question_id, selections?: [str], text?: str}.
        # Legacy aliases are rejected rather than guessed at.
        for legacy in ("custom_text", "value", "note"):
            if msg.get(legacy) is not None:
                return error(request_id, "prompt_invalid", question_id=qid,
                             message=f"{legacy} is not a valid answer field; "
                                     "send selections and/or text")
        if msg.get("text") is not None and not isinstance(msg.get("text"), str):
            return error(request_id, "prompt_invalid", question_id=qid,
                         message="text must be a string")
        if msg.get("selections") is not None and not isinstance(msg.get("selections"), list):
            return error(request_id, "prompt_invalid", question_id=qid,
                         message="selections must be a list")
        source = msg.get("source_message_id")
        if source is not None and (not isinstance(source, str) or not source.strip() or source != source.strip()):
            return error(request_id, "prompt_invalid", question_id=qid,
                         message="source_message_id must be an exact nonempty message ID")
        return None

    async def _apply_answer(
        self, question: dict, msg: dict, request_id: str, provenance: dict, error: Callable[..., dict],
        *, proxy_source: dict | None = None, preflight=False, recovering_home_answer=False,
    ) -> tuple[dict | None, dict | None, dict | None, bool]:
        """The one answer implementation beneath prompt.answer and voice_answer.answer.

        Returns ``(error_frame, question, client_notification, already_answered)``.
        """
        qid = str(question.get("question_id") or "")
        if _is_secret_view_question(question) and not _secret_view_answer_allowed(msg):
            return error(request_id, "secret_view_answer_refused", question_id=qid), None, None, False
        if _is_secret_question(question) and not _secret_answer_allowed(
                selections=msg.get("selections"), text=msg.get("text"), custom_text=msg.get("custom_text"),
                note=msg.get("note")):
            return error(request_id, "secret_text_refused", question_id=qid,
                         message=SECRET_TEXT_REFUSED), None, None, False
        # Recheck producer liveness/generation before answering so recovery cannot
        # expose an actionable stale question and an answer cannot be delivered to
        # a replacement generation that reused the producer stream id.
        if question.get("state") == "open" and not await self._producer_is_current(question):
            expired = await self._expire_stale_question(question)
            return error(request_id, "question_producer_gone", question_id=qid,
                         question=_without_plan(expired),
                         message="the asking session is gone; the question expired"), None, None, False
        if await self._report_stale(question):
            return error(request_id, "report_stale", question_id=qid,
                         message="the report was published again; this card's publication is gone"), None, None, False
        source = proxy_source
        if source is None and self.question_guard is not None and not _is_assistant_composite_question(question):
            # A guarded relay proves its chat source before the card can change.
            source, source_error = await self.question_guard.verify_answer(question, msg)
            if source_error is not None:
                return error(request_id, source_error, question_id=qid,
                             message="the relayed answer needs its verified original chat message"), None, None, False
        elif source is None and msg.get("source_message_id") is not None:
            return error(request_id, "answer_source_unverified", question_id=qid,
                         message="source verification is unavailable here"), None, None, False
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        plan = self._plan_answer(question, msg, voice=provenance["actor_class"] == "front_desk_voice_answer")
        text = msg.get("text") if isinstance(msg.get("text"), str) else None
        selections = list(msg["selections"]) if isinstance(msg.get("selections"), list) else None
        try:
            return await self._apply_answer_payload(question, envelope, text, selections, provenance,
                                                    request_id, error, source, preflight, recovering_home_answer,
                                                    _decline_credential(question, msg), plan)
        except ReviewError as exc:
            if not preflight:
                await self._resume_pending(exc)
            return error(request_id, str(exc), question_id=qid), None, None, False
        except AnswerSourceReused:
            return error(request_id, "answer_source_reused", question_id=qid,
                         message="that chat message already answered another question"), None, None, False

    async def _apply_answer_payload(self, question, envelope, text, selections, provenance, request_id, error, source,
                                    preflight, recovering_home_answer, decline_credential_id, plan):
        qid = str(question.get("question_id") or "")
        if str(envelope.get("response_mode") or "") != "free_text":
            # A choice accepts selected values, nonblank text alone, or both.
            # The free-text portion maps to the store's existing custom_text path.
            choice_text = text if (text is not None and text.strip()) else None
            question, client, already = await self._answer_choice(
                question, value=None, selections=selections,
                custom_text=choice_text, note=None, actor_provenance=provenance, request_id=request_id,
                decline_credential_id=decline_credential_id,
                answer_source=source, preflight=preflight, recovering_home_answer=recovering_home_answer, plan=plan)
        else:
            if selections:
                return error(request_id, "prompt_invalid", question_id=qid,
                             message="free_text questions take text only, not selections"), None, None, False
            if not isinstance(text, str) or not text.strip():
                return error(request_id, "prompt_invalid", question_id=qid,
                             message="text must be a non-empty string"), None, None, False
            question, client, already = await self._answer_free_text(
                question, text=text, note=None, actor_provenance=provenance, request_id=request_id,
                answer_source=source, plan=plan,
            )
        return None, question, client, already

    # -- voice_answers.v1 (binding validation + binding-scoped answer) ------

    async def validate_voice_answers(
        self, binding: dict[str, Any], *, stream_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Check a normalized binding against the question store; never closes one.

        Returns ``(voice_answers_status, binding with per-item stale flags)``.
        """
        if not self._assistant_stream_id or stream_id != self._assistant_stream_id:
            return voice_answers_v1.status("dropped", reason="not_assistant_thread"), binding
        await self._await_ready()
        items: list[dict[str, Any]] = []
        stale_keys: list[str] = []
        for item in binding["items"]:
            question = await self._db.call("get_agent_question", item["question_id"])
            reason = None
            if question is None:
                reason = "unknown_question"
            elif _is_secret_view_question(question):
                reason = "secret_view_answer_refused"
            elif str(question.get("notification_id") or "") != item["notification_id"]:
                reason = "notification_mismatch"
            elif _nullable_text(question.get("producer_stream_id")) != item["producer_stream_id"]:
                reason = "producer_mismatch"
            elif item["producer_stream_id"] not in (
                await self._question_scope(item["surface_stream_id"]) or [item["surface_stream_id"]]
            ):
                reason = "surface_mismatch"
            if reason is not None:
                return voice_answers_v1.status("dropped", reason=reason), binding
            stale = question.get("state") != "open" or not await self._producer_is_current(question)
            if stale:
                stale_keys.append(item["key"])
            items.append({**item, "stale": stale})
        return voice_answers_v1.status("bound", stale_keys=stale_keys), {**binding, "items": items}

    async def voice_answer(self, msg: dict[str, Any]) -> dict[str, Any]:
        """``voice_answer.answer {recording_id, question_id, selections?, text?}``."""
        request_id = str(msg.get("request_id") or "")
        qid = _nullable_text(msg.get("question_id"))
        try:
            await self._await_ready()
            async with self._secret_name_held(await self._db.call("get_agent_question", qid) if qid else None):
                return await self._voice_answer(msg, request_id, qid)
        except PlanAnswerRefused as exc:
            return self._voice_error(request_id, exc.code, question_id=qid, message=exc.message or exc.code)
        except InvalidNotification as exc:
            return self._voice_error(request_id, "prompt_invalid", question_id=qid, message=str(exc))
        except NotificationNotFound:
            return self._voice_error(request_id, "question_not_found", question_id=qid)
        except Exception as exc:  # noqa: BLE001 - outcome unknown; a retry re-derives it
            log.exception("voice_answer.answer failed question_id=%s", qid)
            return self._voice_error(request_id, "voice_answer_failed", question_id=qid,
                                     outcome="failed", message=str(exc))

    async def _voice_answer(self, msg: dict[str, Any], request_id: str, qid: str) -> dict[str, Any]:
        recording_id = _nullable_text(msg.get("recording_id"))
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if not await self._is_bound_front_desk(auth):
            return self._voice_error(request_id, "voice_answer_seat_unauthorized", question_id=qid)
        if not recording_id or not qid:
            return self._voice_error(request_id, "prompt_invalid", question_id=qid,
                                     message="recording_id and question_id are required")
        invalid = self._answer_payload_error(msg, request_id, qid, self._voice_error)
        if invalid is not None:
            return invalid
        store = self._notice_store
        if store is None or not hasattr(store, "get_voice_answer_binding"):
            return self._voice_error(request_id, "voice_answer_unavailable", question_id=qid)
        binding = await store.get_voice_answer_binding(recording_id)
        if binding is None or binding["stream_id"] != self._assistant_stream_id:
            return self._voice_error(request_id, "voice_answer_binding_not_found",
                                     recording_id=recording_id, question_id=qid)
        if binding["state"] != "bound":
            return self._voice_error(request_id, "voice_answer_binding_dropped",
                                     recording_id=recording_id, question_id=qid,
                                     reason=binding.get("reason"))
        if not str(binding.get("actor_stream_id") or "").startswith("operator:"):
            return self._voice_error(request_id, "voice_answer_binding_unauthenticated",
                                     recording_id=recording_id, question_id=qid)
        item = next((i for i in binding["items"] if i.get("question_id") == qid), None)
        if item is None:
            return self._voice_error(request_id, "voice_answer_question_not_bound",
                                     recording_id=recording_id, question_id=qid)
        question = await self._db.call("get_agent_question", qid)
        if plan_revision_of(question) is not None:
            # Both the take and this answer name the plan, also on a repeat of an acknowledged answer.
            if not await self._private_question_allowed(question, auth, allow_lead=False):
                return self._voice_error(request_id, "question_unauthorized", question_id=qid)
            for revision, names in ((item.get("plan_revision"), item), (msg.get("plan_revision"), msg)):
                await self._check_plan(question, revision, _plan_names(names))
        if qid in binding["acks"]:
            return self._voice_ok(request_id, binding["acks"][qid], replayed=True)
        if question is None:
            return self._voice_error(request_id, "question_not_found", question_id=qid)
        if _is_secret_view_question(question):
            return self._voice_error(request_id, "secret_view_answer_refused", question_id=qid)
        if not await self._private_question_allowed(question, auth, allow_lead=False):
            return self._voice_error(request_id, "question_unauthorized", question_id=qid)
        if (str(question.get("notification_id") or "") != item.get("notification_id")
                or _nullable_text(question.get("producer_stream_id")) != item.get("producer_stream_id")):
            return self._voice_error(request_id, "voice_answer_origin_mismatch",
                                     recording_id=recording_id, question_id=qid)
        by = voice_answers_v1.voice_answer_by(recording_id)
        if question.get("state") != "open":
            # Our own earlier answer whose acknowledgement was lost, or another path.
            return await self._voice_settle(request_id, question, item, recording_id, by, replayed=True)
        if _is_assistant_composite_question(question):
            return self._voice_error(request_id, "assistant_question_reply_requires_chat", question_id=qid)
        provenance = {
            "actor_class": "front_desk_voice_answer",
            "actor_stream_id": _nullable_text(auth.get("stream_id")) or None,
            "actor_client": _nullable_text(auth.get("connection_client")) or None,
            "actor_verified": True,
            "by": by,
        }
        try:
            failed, question, _client, already = await self._apply_answer(
                question, msg, request_id, provenance, self._voice_error)
        except (NotificationResolutionConflict, NotificationResolutionInProgress):
            question, already, failed = await self._db.call("get_agent_question", qid), True, None
        if failed is not None:
            if failed.get("error_code") == "question_producer_gone":
                failed["outcome"] = "stale"
            return failed
        return await self._voice_settle(request_id, question, item, recording_id, by, replayed=already)

    async def _voice_settle(
        self, request_id: str, question: dict | None, item: dict, recording_id: str, by: str, *, replayed: bool,
    ) -> dict[str, Any]:
        """Acknowledge an answer this take applied; anything else closed it first.

        Ownership is read from the notification resolution, which the store
        writes in the same transaction as the answer itself.
        """
        qid = str(item.get("question_id") or "")
        record = await self._db.call("get_notification", str(item.get("notification_id") or ""))
        answer = (record or {}).get("resolution") if isinstance((record or {}).get("resolution"), dict) else {}
        if answer.get("by") != by:
            return self._voice_error(request_id, "voice_answer_stale", outcome="stale",
                                     recording_id=recording_id, question_id=qid,
                                     state=(question or {}).get("state"))
        ack = {
            "recording_id": recording_id,
            "question_id": qid,
            "notification_id": item.get("notification_id"),
            "producer_stream_id": item.get("producer_stream_id"),
            "outcome": "answered",
            "answered_at": answer.get("at"),
            "provenance": {"actor": "front_desk", "on_behalf_of": "operator",
                           "recording_id": recording_id, "actor_stream_id": answer.get("actor_stream_id")},
        }
        stored = await self._notice_store.record_voice_answer_ack(
            recording_id=recording_id, question_id=qid, ack=ack, created_at=str(answer.get("at") or ""),
        )
        return self._voice_ok(request_id, stored, replayed=replayed)

    async def _is_bound_front_desk(self, auth: dict[str, Any]) -> bool:
        """Only the seat currently bound to the assistant thread, at its generation."""
        stream_id = _nullable_text(auth.get("stream_id"))
        if auth.get("token_verified") is not True or not stream_id or self._assistant_binding is None:
            return False
        try:
            binding = await self._assistant_binding()
        except Exception:  # noqa: BLE001 - no readable binding authorizes nobody
            return False
        generation = _nullable_text(binding.get("generation")) if isinstance(binding, dict) else ""
        return bool(
            generation and binding.get("stream_id") == stream_id
            and _nullable_text(auth.get("session_generation")) == generation
        )

    @staticmethod
    def _voice_ok(request_id: str, ack: dict[str, Any], *, replayed: bool) -> dict[str, Any]:
        return {"type": "voice_answer.answer.ok", "request_id": request_id, "ok": True,
                "recording_id": ack.get("recording_id"), "question_id": ack.get("question_id"),
                "outcome": "answered", "replayed": replayed, "ack": ack}

    @staticmethod
    def _voice_error(request_id: str, error_code: str, **extra: Any) -> dict[str, Any]:
        return {"type": "voice_answer.answer.error", "request_id": request_id, "ok": False,
                "error_code": error_code, "error": error_code, **extra}

    async def _prompt_cancel(self, msg: dict, request_id: str) -> dict:
        qid = str(msg.get("question_id") or "")
        if msg.get("note") is not None and not isinstance(msg.get("note"), str):
            return self._prompt_error(request_id, "prompt_invalid", question_id=qid,
                                      message="note must be a string")
        question = await self._db.call("get_agent_question", qid)
        if question is None:
            auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
            if self._lane_rulings and auth.get("token_verified"):
                row = await self._lane_rulings.withdraw_question(str(auth.get("stream_id") or ""), str(auth.get("session_generation") or ""), qid)
                if row:
                    if row["state"] == "withdrawn" and row["_withdrawn_now"]:
                        return {"type": "prompt.cancel.ok", "request_id": request_id, "ok": True, "held": True, "state": "withdrawn"}
                    return self._prompt_error(request_id, "question_release_pending" if row["state"] == "approved" else "question_terminal_state", question_id=qid, state=row["state"])
            return self._prompt_error(request_id, "question_not_found", question_id=qid)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        proxy_cancel = bool(
            _is_assistant_composite_question(question)
            and auth.get("assistant_composite_question_proxy") is True
            and auth.get("token_verified") is True
            and _nullable_text(auth.get("stream_id"))
        )
        if not proxy_cancel and not _question_mutation_authorized(msg, question):
            return self._prompt_error(request_id, "question_unauthorized", question_id=qid)
        state = str(question.get("state") or "")
        if _is_secret_view_question(question):
            return await self._secret_view_withdraw(question, state, request_id)
        if state != "open":
            if proxy_cancel and state == "expired":
                # The lane-bound caller may clear a terminal pending pointer.
                # Preserve expiry and all original question evidence; do not
                # revive the question or manufacture an operator answer.
                return {"type": "prompt.cancel.ok", "request_id": request_id, "ok": True,
                        "question": question, "already_terminal": True}
            if state == "dismissed":
                return {"type": "prompt.cancel.ok", "request_id": request_id, "ok": True,
                        "question": question, "already_cancelled": True}
            return self._prompt_error(request_id, "question_terminal_state", question_id=qid, state=state)
        provenance = _actor_provenance(msg)
        question, client, already = await self._cancel_question(
            question, note=msg.get("note") if isinstance(msg.get("note"), str) else None,
            actor_provenance=provenance)
        response = {"type": "prompt.cancel.ok", "request_id": request_id, "ok": True, "question": question}
        if already:
            response["already_cancelled"] = True
        else:
            response["notification"] = client
        return response

    async def _prompt_snooze(self, msg: dict, request_id: str) -> dict:
        qid = msg.get("question_id")
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("operator_authenticated") is not True and not await self._is_bound_front_desk(auth):
            return self._prompt_error(request_id, "question_unauthorized", question_id=_nullable_text(qid))
        fields = {"type", "request_id", "from_stream_id", "actor_stream_id", "stream_token", "local_admin_token",
                  "_auth_context", "question_id", "until"}
        if msg.keys() - fields:
            return self._prompt_error(request_id, "prompt_invalid", message="unexpected snooze fields")
        if not isinstance(qid, str) or not qid or qid != qid.strip():
            return self._prompt_error(request_id, "prompt_invalid", message="question_id must be an exact nonempty ID")
        until = msg.get("until")
        if "until" not in msg or (until is not None and not isinstance(until, str)):
            return self._prompt_error(request_id, "prompt_invalid", question_id=qid,
                                      message="until must be a future UTC timestamp or null")
        if _is_secret_view_question(await self._db.call("get_agent_question", qid)):
            return self._prompt_error(request_id, "secret_view_snooze_refused", question_id=qid)
        question, changed, previous = await self._db.call("snooze_agent_question", qid, until)
        # Only a new future time tells the asker: a retry with the same time and a clear do not.
        # Queued before the broadcast so a failed fan-out cannot lose the notice.
        if until is not None and question.get("snoozed_until") != previous:
            await self._queue_snooze_notice(question, _actor_provenance(msg)["by"])
        if changed:
            await self._broadcast_notification_by_id(question["notification_id"])
        return {"type": "prompt.snooze.ok", "request_id": request_id, "ok": True, "question": question}

    async def _queue_snooze_notice(self, question: dict, by: str) -> None:
        """Tell the asking seat, through the answer outbox, that its question was put off."""
        producer = _nullable_text(question.get("producer_stream_id"))
        generation = _nullable_text(question.get("producer_session_generation"))
        if self._outbound is None or not producer or not generation:
            return
        until = str(question["snoozed_until"])
        notice_id = f"notification-snoozed-{uuid.uuid4().hex}"
        nid = str(question["notification_id"])
        body = f"[notification.snoozed]\nnotification_id={nid}\nuntil={until}\nby={by}"
        await self._outbound.enqueue(
            kind=NOTICE_KIND_NOTIFICATION_SNOOZED, dedupe_key=notice_id, recipient_stream_id=producer,
            body=body, tell_id=notice_id,
            metadata={"notification_id": nid, "question_id": question.get("question_id"),
                      "producer_stream_id": producer, "producer_session_generation": generation,
                      "until": until, "by": by})

    async def _snooze_delivery_guard(self, row: dict) -> NoticeDecision | None:
        metadata = self._notice_metadata(row)
        host, name = self._sessions.split(metadata["producer_stream_id"])
        current = await self._comms.store.fetch_session(host, name)
        if (current is None or current.get("status") != "open"
                or current.get("session_generation") != metadata["producer_session_generation"]):
            return NoticeDecision.terminal(
                "question_producer_gone", "the asking generation is gone; nothing to tell")
        question = await self._db.call("get_agent_question_for_notification", metadata["notification_id"])
        if (not isinstance(question, dict) or question.get("state") != QUESTION_STATE_OPEN
                or question.get("snoozed_until") != metadata["until"]):
            return NoticeDecision.terminal(
                "question_changed", "the question was answered, cleared or snoozed again; nothing to tell")
        return None

    def on_questions_changed(self, callback: Callable[[], None]) -> None:
        self._db.questions_changed = callback

    async def open_goal_questions(self) -> frozenset[str]:
        """Read all pending disposition keys, including snoozed questions."""
        from work_goal_tracking import QUESTION_BINDING, QUESTION_KEY

        return frozenset(
            question["dedup_key"]
            for question in await self._db.call("list_agent_questions", open_only=True)
            if question["envelope"].get(QUESTION_BINDING) is True
            and QUESTION_KEY.fullmatch(question.get("dedup_key") or "")
        )

    @asynccontextmanager
    async def goal_tracking_input(self):
        # Serialize a new question with the outbox's final input reservation.
        async with self._goal_question_input:
            yield await self.open_goal_questions()

    @asynccontextmanager
    async def wait_question_input(self, spec_id):
        async with self._wait_question_input:
            yield await self._db.call("wait_question_history", spec_id)

    async def open_questions_by_spec(self) -> dict[str, dict[str, Any]]:
        """Keep every open item's key and count only questions that need an answer now."""
        now = datetime.now(timezone.utc)
        out: dict[str, dict[str, Any]] = {}
        for question in await self._db.call("list_agent_questions", open_only=True):
            spec_id = question.get("spec_id")
            if spec_id:
                entry = out.setdefault(spec_id, {"count": 0, "first_question_id": None})
                until = question.get("snoozed_until")
                if until is not None and datetime.fromisoformat(until) > now:
                    continue
                entry["count"] += 1
                entry["first_question_id"] = question.get("question_id")  # newest first: ends on the oldest
        return out

    async def _prompt_list(self, msg: dict, request_id: str) -> dict:
        raw_open = msg.get("open")
        if raw_open is not None and not isinstance(raw_open, bool):
            return self._prompt_error(request_id, "prompt_invalid", message="open must be a boolean")
        raw_limit = msg.get("limit")
        if raw_limit is not None and (isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 0):
            return self._prompt_error(request_id, "prompt_invalid", message="limit must be a nonnegative integer")
        producer_stream_id = _nullable_text(msg.get("producer_stream_id")) or None
        # v1 parity: `--from <viewer>` is a VISIBILITY scope, not a literal
        # producer match. A lead must see the questions its hidden workers asked,
        # so the viewer expands to itself + the descendants it owns (nearest
        # operator-visible ancestor == viewer). Without a sessions registry
        # (unit tests build Notify with comms=None) fall back to the literal
        # filter — the only behaviour that path could offer.
        scope = await self._question_scope(producer_stream_id) if producer_stream_id else None
        questions = await self._db.call(
            "list_agent_questions",
            producer_stream_id=producer_stream_id if scope is None else None,
            producer_stream_ids=scope,
            spec_id=_nullable_text(msg.get("spec_id")) or None,
            open_only=bool(raw_open),
            limit=raw_limit if isinstance(raw_limit, int) else None,
        )
        questions = await self._sweep_stale_open_questions(questions)
        # A stored secret card that no longer validates is withheld here as from every notification frame;
        # only its own asker still lists it, to cancel it.
        questions = [question for question in questions
                     if (not _unservable_secret(question) or _is_own_asker(msg, question))
                     and await self._private_question_allowed(question, msg.get("_auth_context") or {})]
        if self._lane_rulings is not None:
            auth = msg.get("_auth_context") or {}
            producer = str(auth.get("stream_id") or "")
            generation = str(auth.get("session_generation") or "")
            if auth.get("token_verified") and producer and (not producer_stream_id or producer_stream_id == producer):
                rows = await self._lane_rulings.store.submit(lambda conn: [dict(row) for row in conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE action='question' AND requester_stream_id=? AND requester_generation=? AND state != 'done' ORDER BY created_at DESC",
                    (producer, generation))])
                for row in rows:
                    intent = json.loads(row["intent_json"])
                    if msg.get("spec_id") and intent["envelope"].get("spec_id") != msg["spec_id"]:
                        continue
                    if raw_open and row["state"] not in {"pending", "approved", "bypassed", "unruled_disabled"}:
                        continue
                    questions.append({"question_id": intent["envelope"].get("question_id"), "state": "held",
                                      **{k: v for k, v in self._lane_rulings.question_reply(row).items() if k != "type"}})
                if raw_limit is not None:
                    questions = questions[:raw_limit]
        questions = [_without_later(question, question) for question in questions]
        response = {"type": "prompt.list.ok", "request_id": request_id, "ok": True, "questions": questions}
        if scope is not None:
            response["producer_stream_ids"] = scope
            response["surfaced_to_stream_id"] = producer_stream_id
        return response

    async def _question_scope(self, viewer_stream_id: str) -> list[str] | None:
        sessions = getattr(self._comms, "sessions", None) if self._comms is not None else None
        resolver = getattr(sessions, "visible_question_scope_stream_ids", None)
        scope = await resolver(viewer_stream_id) if resolver is not None else None
        if viewer_stream_id == self._assistant_stream_id:
            # The composite chat also shows its current direct-primary seat's questions.
            bound = await self._bound_assistant_stream_id()
            if bound:
                scope = [viewer_stream_id] if scope is None else scope
                if bound not in scope:
                    scope = [*scope, bound]
        return scope

    # -- prompt answer/cancel helpers (lifted) ----------------------------

    async def _answer_free_text(self, question, *, text, note, actor_provenance, request_id="", answer_source=None, plan=None):
        qid = str(question.get("question_id") or "")
        nid = str(question.get("notification_id") or "")
        try:
            record = await self._save_answer(nid, plan=plan, action_kind="resolved",
                                             by=actor_provenance["by"], actor_provenance=actor_provenance,
                                             selections=[], text=text, note=note, v2_answer_delivery=await self._answer_owner(question),
                                             answer_source=answer_source,
                                             expected_question_owner=(question["producer_stream_id"], question.get("producer_session_generation")))
        except NotificationTerminalState:
            return await self._db.call("get_agent_question", qid), None, True
        replayed = bool(record.get("_resolution_replayed"))
        client = await self._after_resolution(record, request_id=request_id)
        return await self._db.call("get_agent_question", qid), client, replayed

    async def _answer_choice(self, question, *, value, selections, custom_text, note, actor_provenance, request_id="",
                             answer_source=None, preflight=False, submit_id=None, recovering_home_answer=False,
                             decline_credential_id=None, plan=None):
        if value is not None and selections is not None:
            raise InvalidNotification("value cannot be combined with selections")
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise InvalidNotification("value must be a non-empty string")
            selections = [value]
        if selections is None and custom_text is None:
            raise InvalidNotification("selections are required")
        if selections is not None and not selections:
            raise InvalidNotification("selections must contain at least one value")
        if selections is not None and any(not isinstance(i, str) or not i for i in selections):
            raise InvalidNotification("selections must contain non-empty strings")
        if selections is not None and len(set(selections)) != len(selections):
            raise InvalidNotification("selections must be unique")
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        response_mode = str(envelope.get("response_mode") or "")
        if response_mode not in _CHOICE_RESPONSE_MODES:
            raise InvalidNotification("selections are only valid for choice questions")
        if selections is not None and response_mode == "single_choice" and len(selections) != 1:
            raise InvalidNotification("single_choice questions require exactly one selection")
        option_values = {str(o["value"]) for o in envelope.get("options") or []
                         if isinstance(o, dict) and isinstance(o.get("value"), str)}
        if selections is not None and any(i not in option_values for i in selections):
            raise InvalidNotification("selections must be option values for the question")
        qid = str(question.get("question_id") or "")
        nid = str(question.get("notification_id") or "")
        owner = await self._answer_owner(question)
        notification = await self._db.call("get_notification", nid)
        if notification is None:
            raise NotificationNotFound(nid)
        action = self._action_for_selection(notification, selections[0]) if selections else None
        if selections and action is None:
            raise InvalidNotification("notification action for first selection not found")
        action_kind = str(action.get("kind") or "") if action is not None else "resolved"
        choice = (bool(action["choice"]) if action is not None and action_kind == "yes_no"
                  and isinstance(action.get("choice"), bool) else None)
        guard = self._report_guard(question, recovering_home_answer=recovering_home_answer)
        if submit_id is not None:
            guard = None
            if owner is not None:
                owner["report_submit_id"] = submit_id
        try:
            record = await self._save_answer(
                nid, plan=plan, action_kind=action_kind, by=actor_provenance["by"],
                actor_provenance=actor_provenance, choice=choice, decline_credential_id=decline_credential_id,
                expected_question_owner=(question["producer_stream_id"], question.get("producer_session_generation")),
                v2_answer_delivery=owner, selections=selections, custom_text=custom_text, note=note,
                answer_source=answer_source, before_report_answer=guard, report_preflight=preflight,
                action_id=str(action.get("action_id") or "") if action and action.get("action_id") else None,
                label=str(action.get("label") or "") if action and action.get("label") else None,
                value=action.get("value") if action is not None and "value" in action else None)
        except NotificationTerminalState:
            return await self._db.call("get_agent_question", qid), None, True
        replayed = bool(record.get("_resolution_replayed"))
        client = await self._after_resolution(record, request_id=request_id)
        return await self._db.call("get_agent_question", qid), client, replayed

    @staticmethod
    def _action_for_selection(record: dict, selection: str) -> dict | None:
        for action in record.get("actions") or []:
            if not isinstance(action, dict):
                continue
            value = action.get("value")
            if isinstance(value, dict) and value.get("answer") == selection:
                return action
            if value == selection:
                return action
        return None

    async def _secret_view_withdraw(self, question: dict, state: str, request_id: str) -> dict:
        """The asker withdraws a secret view card: its audited expiry, never a dismissal. No note or answer text
        is kept; a repeated withdrawal answers as already done."""
        qid = str(question.get("question_id") or "")
        nid = str(question.get("notification_id") or "")
        if state == "open":
            if await self._db.call("expire_open_question", nid, reason="secret_view_withdrawn"):
                await self._broadcast_notification_by_id(nid)
                question = await self._db.call("get_agent_question", qid)
                return {"type": "prompt.cancel.ok", "request_id": request_id, "ok": True, "question": question,
                        "notification": await self._serialize(await self._db.call("get_notification", nid))}
            question = await self._db.call("get_agent_question", qid)
            state = str(question.get("state") or "")
        record = await self._db.call("get_notification", nid)
        if state == "expired" and ((record or {}).get("resolution") or {}).get("reason") == "secret_view_withdrawn":
            return {"type": "prompt.cancel.ok", "request_id": request_id, "ok": True, "question": question,
                    "already_cancelled": True}
        return self._prompt_error(request_id, "question_terminal_state", question_id=qid, state=state)

    async def _cancel_question(self, question, *, note, actor_provenance):
        qid = str(question.get("question_id") or "")
        nid = str(question.get("notification_id") or "")
        try:
            record = await self._db.call(
                "resolve_notification", nid, action_kind="resolved", by=actor_provenance["by"],
                actor_provenance=actor_provenance, note=note, plan_withdrawal=True,
                expected_question_owner=(question["producer_stream_id"], question.get("producer_session_generation")),
            )
        except NotificationTerminalState:
            q = await self._db.call("get_agent_question", qid)
            if q is not None and q.get("state") == "dismissed":
                return q, None, True
            raise
        client = await self._after_resolution(record)
        return await self._db.call("get_agent_question", qid), client, False

    # -- notification.* dispatch (lifted) ---------------------------------

    async def notification(self, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("type") == "notification.await":
            # Await owns a short setup lock; parking must not block answers or
            # host transfer. Keep the normal error/diagnostic dispatch path.
            return await self._notification_dispatch_logged(msg)
        try:
            question = await self._secret_question_answered_by(msg)
        except Exception as exc:  # noqa: BLE001 - never answer a card whose lock could not be found
            log.warning("notification refused: its question could not be read error=%s", type(exc).__name__)
            return self._notif_error(str(msg.get("request_id") or ""), "question_read_failed",
                                     notification_id=str(msg.get("notification_id") or ""),
                                     message="the question could not be read; try again")
        async with self._secret_name_held(question):
            async with self._host_transfer_lock:
                await self.project_host_transfer()
                return await self._notification_dispatch_logged(msg)

    async def _notification_dispatch_logged(self, msg: dict[str, Any]) -> dict[str, Any]:
        verb = str(msg.get("type") or "")
        reply = await self._dispatch_notification(msg)
        # Cutover diagnostic (forward-moving, no behavior change): a rejected
        # resolve from a real consumer is otherwise invisible. When a
        # `notification.*` verb is refused as invalid or unknown, log ONE bounded
        # WARNING describing the SHAPE of what arrived — the payload's keys and
        # the resolve-relevant fields — so a stale installed mobile build sending
        # the wrong payload (e.g. a resolve missing `choice`) is diagnosable from
        # the daemon log alone. Never logs bodies/titles or the choice VALUE.
        if reply.get("error_code") in ("notification_invalid", "notification_unknown_command"):
            self._log_notification_rejection(verb, reply, msg)
        return reply

    async def _dispatch_notification(self, msg: dict[str, Any]) -> dict[str, Any]:
        request_id = str(msg.get("request_id") or "")
        verb = str(msg.get("type") or "")
        try:
            await self._await_ready()
            if verb == "notification.create":
                return await self._notif_create(msg, request_id)
            if verb == "notification.resolve_by_dedup":
                return await self._notif_resolve_by_dedup(msg, request_id)
            if verb == "notification.await":
                return await self._notif_await(msg, request_id)
            if verb == "notification.list":
                return await self._notif_list(msg, request_id)
            if verb == "notification.resolve":
                return await self._notif_resolve(msg, request_id)
            return self._notif_error(request_id, "notification_unknown_command", command=verb)
        except PlanAnswerRefused as exc:
            return self._notif_error(request_id, exc.code, notification_id=str(msg.get("notification_id") or ""),
                                     message=exc.message or exc.code)
        except ReviewError as exc:
            await self._resume_pending(exc)
            return self._notif_error(request_id, str(exc), notification_id=msg.get("notification_id"))
        except NotificationResolutionConflict:
            return self._notif_error(request_id, "notification_resolution_conflict",
                                     notification_id=str(msg.get("notification_id") or ""))
        except NotificationResolutionInProgress:
            return self._notif_error(request_id, "notification_resolution_in_progress",
                                     notification_id=str(msg.get("notification_id") or ""))
        except InvalidNotification as exc:
            return self._notif_error(request_id, "notification_invalid", message=str(exc))
        except NotificationNotFound:
            return self._notif_error(request_id, "notification_not_found",
                                     notification_id=str(msg.get("notification_id") or ""))
        except NotificationTerminalState as exc:
            return self._notif_error(request_id, "notification_terminal_state",
                                     notification_id=str(msg.get("notification_id") or ""),
                                     state=str(exc.args[0] if exc.args else ""))
        except ValueError as exc:
            return self._notif_error(request_id, "notification_invalid", message=str(exc))
        except NotificationStoreError as exc:
            return self._notif_error(request_id, "notification_store_error", message=str(exc))

    async def _notif_create(self, msg: dict, request_id: str) -> dict:
        from server import WMI_BACKUP_PRODUCER_STREAM_ID

        if str(msg.get('producer') or '').startswith('consent.'):
            return self._notif_error(request_id, 'notification_invalid', message='consent producers are reserved')
        # v2 removes investigation routing (spec constraint 3): a warning/critical
        # notification is stored + surfaced, never diverted to a spawner.
        record = await self._db.call(
            "create_notification",
            producer=str(msg.get("producer") or ""),
            title=str(msg.get("title") or ""),
            body=_nullable_text(msg.get("body")) or None,
            severity=str(msg.get("severity") or "info"),
            dedup_key=_nullable_text(msg.get("dedup_key")) or None,
            actions=msg.get("actions") if isinstance(msg.get("actions"), list) else None,
            ttl_seconds=msg.get("ttl_seconds"),
            answer_to_stream_id=_nullable_text(msg.get("answer_to_stream_id")) or None,
            refuse_privileged_dedup_refresh=bool(
                (msg.get("_auth_context") or {}).get("service_authenticated")
                and (msg.get("_auth_context") or {}).get("service_actor")
                in {FIXED_SYSTEM_PRODUCER_STREAM_ID, WMI_BACKUP_PRODUCER_STREAM_ID, "bot-messaging-desk"}
            ),
        )
        auth = msg.get("_auth_context") or {}
        actor = auth.get("service_actor") if auth.get("service_authenticated") else None
        kind = {
            FIXED_SYSTEM_PRODUCER_STREAM_ID: "system_deploy_failed",
            WMI_BACKUP_PRODUCER_STREAM_ID: "system_backup_failed",
            "bot-messaging-desk": "bot_messaging_failed",
        }.get(actor)
        fact = None
        if kind is not None:
            fields = {"severity": msg.get("severity"), "dedup_key": msg.get("dedup_key")}
            if kind == "bot_messaging_failed":
                parts = str(msg.get("dedup_key") or "").split("|")
                fields = dict(zip(("subsystem", "step", "status_class", "operation_id"), parts))
            fact = adapt(kind, fields)
            if fact is not None:
                try:
                    nid = None if self.alerts is None else await self.alerts.error(fact, principal=f"system:{actor}")
                    if nid is None:
                        log.warning("subsystem=error_adapters actor=%s action=sink_unavailable", actor)
                except Exception:
                    log.warning("subsystem=error_adapters actor=%s action=sink_failed", actor)
        severity = record.get("severity")
        if fact is None and (severity == "critical" or (severity == "warning" and kind is None)):
            # Any other warning/critical card reaches the FD as a typed fact; a
            # fixed actor's declined frame does only when critical (an error).
            fact = adapt("operator_notification", record)
            if fact is not None:
                try:
                    nid = None if self.alerts is None else await self.alerts.error(
                        fact, principal=OPERATOR_NOTIFY_PRINCIPAL,
                        source_notification_id=record["notification_id"])
                    if nid is None:
                        log.warning("subsystem=error_adapters kind=operator_notification action=sink_unavailable")
                except Exception:
                    log.warning("subsystem=error_adapters kind=operator_notification action=sink_failed")
        client_record = await self._serialize(record)
        if self._broadcast is not None:
            await self._broadcast({"type": "notification", "notification": client_record})
        return {"type": "notification.create.ok", "request_id": request_id, "notification": client_record}

    async def _notif_resolve_by_dedup(self, msg: dict, request_id: str) -> dict:
        producer = str(msg.get("producer") or "")
        dedup_key = _nullable_text(msg.get("dedup_key")) or ""
        existing = await self._db.call(
            "get_latest_by_dedup", producer=producer, dedup_key=dedup_key
        )
        if existing is None:
            return {"type": "notification.resolve_by_dedup.ok", "request_id": request_id,
                    "resolved": False, "notification": None}
        question = await self._db.call(
            "get_agent_question_for_notification", existing["notification_id"]
        )
        if question is not None and (not _question_mutation_authorized(msg, question)
                or not await self._private_question_allowed(question, msg.get("_auth_context") or {})):
            return self._notif_error(
                request_id, "question_unauthorized",
                notification_id=str(existing["notification_id"]),
            )
        provenance = _actor_provenance(msg, system=True)
        record = await self._db.call(
            "resolve_open_dedup", producer=producer, dedup_key=dedup_key,
            by=provenance["by"], actor_provenance=provenance,
            expected_notification_id=str(existing["notification_id"]))
        client_record = await self._after_resolution(record, request_id=request_id) if record else None
        return {"type": "notification.resolve_by_dedup.ok", "request_id": request_id,
                "resolved": client_record is not None, "notification": client_record}

    async def _notif_list(self, msg: dict, request_id: str) -> dict:
        if 'notification_ids' in msg:
            ids = msg['notification_ids']
            if (not isinstance(ids, list) or len(ids) > DEFAULT_NOTIFICATION_LIST_LIMIT
                    or any(not isinstance(nid, str) or not nid.strip() for nid in ids)):
                return self._notif_error(request_id, 'notification_invalid',
                                         message='notification_ids must be a bounded list of nonempty strings')
            records = []
            for nid in dict.fromkeys(ids):
                record = await self._db.call('get_notification', nid)
                if (record is not None and not str(record.get('producer') or '').startswith('consent.')
                        and await self._private_notification_allowed(record, msg.get("_auth_context") or {})):
                    records.append(await self._serialize(record))
            if getattr(self, 'consent_snapshot', None):
                records.extend(r for r in await self.consent_snapshot(msg) if r['notification_id'] in ids)
            return {'type': 'notification.list.ok', 'request_id': request_id, 'notifications': records}
        states = msg.get("states") if isinstance(msg.get("states"), list) else None
        raw_limit = msg.get("limit")
        # Omitted (or non-int) limit -> the default page cap, not unbounded, so a
        # bare `notification.list` cannot pull the full 1.6k-row / >1MiB backlog.
        # An explicit int (incl. a large one for a full listing, or 0 for empty)
        # is honoured verbatim; a negative int falls through to the store's
        # ValueError -> notification_invalid, as before.
        limit = (int(raw_limit) if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                 else DEFAULT_NOTIFICATION_LIST_LIMIT)
        records = [await self._serialize(r)
                   for r in await self._db.call("list_notifications", states=states, limit=limit)
                   if not str(r.get("producer") or "").startswith("consent.")
                   and await self._private_notification_allowed(r, msg.get("_auth_context") or {})]
        if getattr(self, 'consent_snapshot', None) and limit > 0:
            consent_records = [r for r in await self.consent_snapshot(msg) if not states or r['state'] in states]
            records = (consent_records + records)[:limit]
        return {"type": "notification.list.ok", "request_id": request_id, "notifications": records}

    async def _notif_resolve(self, msg: dict, request_id: str) -> dict:
        nid = str(msg.get("notification_id") or "")
        question = await self._db.call("get_agent_question_for_notification", nid)
        if _is_assistant_composite_question(question):
            return self._notif_error(
                request_id, "assistant_question_reply_requires_chat", notification_id=nid,
                message="answer this assistant question through its composite chat reply",
            )
        # This is the mobile/desktop question-answer route. prompt.cancel and
        # notification.resolve_by_dedup retain the producer/operator-only rule.
        if question is not None and (not _question_mutation_authorized(
            msg, question, allow_verified_agent_relay=True
        ) or not await self._private_question_allowed(question, msg.get("_auth_context") or {}, allow_lead=False)):
            return self._notif_error(
                request_id, "question_unauthorized", notification_id=nid
            )
        await self._check_plan(question, msg.get("plan_revision"), _plan_names(msg))
        if _is_secret_view_question(question) and not (
                _secret_view_answer_allowed(msg) and msg.get("action_kind") in (None, *_SECRET_ACTION_KINDS)):
            return self._notif_error(request_id, "secret_view_answer_refused", notification_id=nid)
        if _is_secret_question(question) and not await self._secret_resolve_allowed(msg, nid):
            return self._notif_error(request_id, "secret_text_refused", notification_id=nid,
                                     message=SECRET_TEXT_REFUSED)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if (question is not None and self.question_guard is not None
                and auth.get("token_verified") is True and auth.get("operator_authenticated") is not True
                and await self.question_guard.is_guarded(str(question.get("question_id") or ""))):
            # A guarded relay proves its chat source through prompt.answer only.
            return self._notif_error(request_id, "answer_source_required", notification_id=nid,
                                     message="relay this answer with prompt answer --source-message-id")
        # Recheck producer liveness/generation before answering an agent_question
        # through this route too, so a stale asker's card cannot be answered and
        # an answer cannot be delivered to a replacement generation.
        if (question is not None and question.get("state") == "open"
                and not await self._producer_is_current(question)):
            await self._expire_stale_question(question)
            return self._notif_error(request_id, "question_producer_gone",
                                     notification_id=nid,
                                     message="the asking session is gone; the question expired")
        if await self._report_stale(question):
            return self._notif_error(request_id, "report_stale", notification_id=nid,
                                     message="the report was published again; this card's publication is gone")
        owner = await self._answer_owner(question)
        action_kind = str(msg.get("action_kind") or "")
        # v2 supports the question-answering resolution kinds mobile sends (ack /
        # yes_no) plus generic `resolved`. spawn_worker/run_command resolutions
        # drive spawning + host command execution - REDESIGN-out subsystems (spec
        # constraint 3); they answer structurally rather than acting.
        if action_kind in {"spawn_worker", "run_command"}:
            return self._notif_error(request_id, "notification_invalid",
                                     notification_id=nid,
                                     message=f"{action_kind} resolutions are not supported in v2")
        raw_action_id = msg.get("action_id")
        action_id = None
        if raw_action_id is not None:
            if not isinstance(raw_action_id, str) or not raw_action_id.strip():
                return self._notif_error(request_id, "notification_invalid", notification_id=nid,
                                         message="action_id must be a non-empty string")
            action_id = raw_action_id.strip()
        choice = msg.get("choice") if isinstance(msg.get("choice"), bool) else None
        selections = msg.get("selections") if isinstance(msg.get("selections"), list) else None
        text = msg.get("text") if isinstance(msg.get("text"), str) else None
        custom_text = msg.get("custom_text") if isinstance(msg.get("custom_text"), str) else None
        note = msg.get("note") if isinstance(msg.get("note"), str) else None
        if question is not None and (question.get("envelope") or {}).get("response_mode") in _CHOICE_RESPONSE_MODES:
            # Older clients put the words alongside a selection in note. Never
            # discard a malformed or contradictory qualification and keep the choice.
            if any(msg.get(key) is not None and not isinstance(msg[key], str) for key in ("note", "custom_text")):
                raise InvalidNotification("note and custom_text must be strings")
            if note and note.strip() and custom_text is not None and note != custom_text:
                raise InvalidNotification("note and custom_text disagree")

        # The desktop and mobile question cards submit the selected option
        # value(s), while the stored ``yes_no`` action owns the corresponding
        # boolean choice. V1 resolves that action before calling the store; v2
        # previously forwarded the selection with ``choice=None``, so the
        # store rejected every normal single-choice card as
        # ``notification_invalid``. Keep the client payload contract stable and
        # derive the complete resolution from the durable action here.
        if text is None and selections is not None:
            if not selections:
                raise InvalidNotification("selections must contain at least one value")
            notification = await self._db.call("get_notification", nid)
            if notification is None:
                raise NotificationNotFound(nid)
            action = self._action_for_selection(notification, selections[0])
            if action is None:
                raise InvalidNotification("notification action for first selection not found")
            stored_action_id = _nullable_text(action.get("action_id"))
            if action_id is not None and action_id != stored_action_id:
                raise InvalidNotification("action_id must match the first selection")
            action_id = action_id or stored_action_id or None
            action_kind = str(action.get("kind") or action_kind or "")
            if (
                action_kind == "yes_no"
                and choice is None
                and isinstance(action.get("choice"), bool)
            ):
                choice = bool(action["choice"])
        elif custom_text is not None:
            # A custom-only choice answer has no option from which to select an
            # action. V1 records it as a generic resolved answer, which still
            # updates the linked durable question row.
            if action_id is not None:
                raise InvalidNotification("action_id requires a selection")
            action_kind = "resolved"
        elif action_id is not None:
            notification = await self._db.call("get_notification", nid)
            if notification is None:
                raise NotificationNotFound(nid)
            if not any(
                isinstance(action, dict) and action.get("action_id") == action_id
                for action in notification.get("actions") or []
            ):
                raise InvalidNotification("notification action_id not found")

        provenance = _actor_provenance(msg)
        if owner is not None:
            notification = await self._db.call("get_notification", nid)
            owner["_answer"] = self._answer_payload({**notification, "state": "resolved", "resolution": {
                "action_kind": action_kind or "resolved", "action_id": action_id,
                "choice": choice, "selections": selections, "text": text,
                "custom_text": custom_text, "note": note, **provenance}})
        record = await self._save_answer(
            nid, plan=self._plan_answer(question, msg), action_kind=action_kind or "resolved",
            by=provenance["by"], actor_provenance=provenance,
            decline_credential_id=_decline_credential(question, msg),
            before_report_answer=self._report_guard(question),
            v2_answer_delivery=owner, choice=choice, selections=selections,
            note=note, text=text, custom_text=custom_text, action_id=action_id)
        replayed = bool(record.get("_resolution_replayed"))
        client_record = await self._after_resolution(record, request_id=request_id)
        response = {"type": "notification.resolve.ok", "request_id": request_id,
                    "notification": client_record, "replayed": replayed}
        return response

    async def _secret_resolve_allowed(self, msg: dict, nid: str) -> bool:
        """A resolve of a secret question: the decline (with its own action) or the skip, nothing else."""
        if not _secret_answer_allowed(selections=msg.get("selections"), text=msg.get("text"),
                                      custom_text=msg.get("custom_text"), note=msg.get("note")):
            return False
        action_kind, action_id = msg.get("action_kind"), msg.get("action_id")
        if action_kind is not None and action_kind not in _SECRET_ACTION_KINDS:
            return False
        if action_id is None:
            return True
        if msg.get("selections") != [SECRET_DECLINE_VALUE]:
            return False
        notification = await self._db.call("get_notification", nid)
        action = self._action_for_selection(notification or {}, SECRET_DECLINE_VALUE)
        return action is not None and action_id == action.get("action_id")

    async def _notif_await(self, msg: dict, request_id: str) -> dict:
        nid = str(msg.get("notification_id") or "")
        if not nid:
            return self._notif_error(request_id, "notification_invalid", message="notification_id is required")
        try:
            timeout = float(msg.get("timeout", 30.0))
        except (TypeError, ValueError):
            return self._notif_error(request_id, "notification_invalid", notification_id=nid,
                                     message="timeout must be a non-negative number")
        if timeout < 0:
            return self._notif_error(request_id, "notification_invalid", notification_id=nid,
                                     message="timeout must be a non-negative number")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        try:
            async with self._host_transfer_lock:
                await self.project_host_transfer()
                # Register before the asynchronous read so a resolution during
                # that read cannot be missed. Setup remains transfer-serialized.
                self._await_waiters.setdefault(nid, set()).add(fut)
                record = await self._db.call("get_notification", nid)
                if record is None or not await self._private_notification_allowed(record, msg.get("_auth_context") or {}):
                    return self._notif_error(request_id, "notification_not_found", notification_id=nid)
                answer = self._answer_payload(record)
                if answer is not None:
                    return {"type": "notification.await.ok", "request_id": request_id, "ok": True,
                            "notification_id": nid, "answer": answer}
            # Only this request parks; concurrent answers and transfer can run.
            answer = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return {"type": "notification.await.timeout", "request_id": request_id, "ok": False,
                    "notification_id": nid, "error": "await_timeout", "reason": "await_timeout",
                    "message": f"notification.await timed out after {timeout:.2f}s"}
        finally:
            waiters = self._await_waiters.get(nid)
            if waiters is not None:
                waiters.discard(fut)
                if not waiters:
                    self._await_waiters.pop(nid, None)
        if not await self._private_notification_allowed(record, msg.get("_auth_context") or {}):
            return self._notif_error(request_id, "notification_not_found", notification_id=nid)
        return {"type": "notification.await.ok", "request_id": request_id, "ok": True,
                "notification_id": nid, "answer": answer}

    # -- expiry loop (loop rules) -----------------------------------------

    async def expire_once(self, *, cap: int = 200) -> int:
        """Expire due notifications, broadcast up to `cap` expirations and return due snoozes."""
        await self.recover_once()
        try:  # the secret view sweep never stops the sweep every card shares
            await self.secret_view_expire_when_off()
        except Exception as exc:  # noqa: BLE001 - tried again on the next sweep
            log.warning("secret view sweep failed error=%s", type(exc).__name__)
        expired_ids = await self._db.call("expire_due")
        for nid in list(expired_ids)[:cap]:
            record = await self._db.call("get_notification", str(nid))
            if record is None:
                continue
            client_record = await self._serialize(record)
            if self._broadcast is not None:
                await self._broadcast({"type": "notification", "notification": client_record})
        for nid in await self._db.call("return_due_snoozed_questions"):
            await self._broadcast_notification_by_id(nid)
        return len(expired_ids)

    # -- asker lifetime (D3) ----------------------------------------------

    async def _broadcast_notification_by_id(self, nid: str) -> None:
        record = await self._db.call("get_notification", str(nid))
        if record is not None and self._broadcast is not None:
            await self._broadcast({
                "type": "notification", "notification": await self._serialize(record)
            })

    def _stored_generation(self, question: dict) -> str | None:
        gen = _nullable_text(question.get("producer_session_generation"))
        if gen:
            return gen
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        return _nullable_text(envelope.get("producer_session_generation")) or None

    async def _producer_is_current(self, question: dict) -> bool:
        """Whether the question's asker is still open at its stored generation.

        With no sessions registry (unit tests) the answer is 'current' — the
        daemon always has a registry. A missing/NULL producer is left to the
        bounce-A clear, not treated as stale here.
        """
        if (not _is_secret_view_question(question)
                and (question.get("origin_thread_id") or _is_assistant_composite_question(question))):
            # The producer is historical provenance. Thread and composite
            # questions retain their own access and delivery checks.
            return True
        if self._sessions is None:
            return True
        producer = _nullable_text(question.get("producer_stream_id"))
        if not producer:
            return True
        stored = self._stored_generation(question)
        original = producer
        owner = tuple(await self._effective_host_owner(producer, stored))
        if _is_secret_view_question(question) and owner != (producer, stored):
            # A secret view card is bound to the generation that asked. Once a committed transfer retires
            # that generation (its seat stays open), the card's asker is gone; it never follows a successor.
            return False
        producer, stored = owner
        row = self._sessions.get(producer)
        if producer != original:
            row = await self._sessions.store.fetch_session(*producer.split(':',1))
        if not isinstance(row, dict) or str(row.get("status") or "open") != "open":
            return False
        if not stored:
            return True
        return _nullable_text(row.get("session_generation")) == stored

    async def _expire_stale_question(self, question: dict) -> dict | None:
        producer = _nullable_text(question.get("producer_stream_id"))
        if producer:
            superseding = None
            if self._sessions is not None:
                row = self._sessions.get(producer)
                if isinstance(row, dict) and str(row.get("status") or "open") == "open":
                    superseding = _nullable_text(row.get("session_generation")) or None
            nids = await self._db.call(
                "expire_open_questions_for_producer", producer,
                superseding_generation=superseding, reason="asker_gone",
            )
            for nid in nids:
                await self._broadcast_notification_by_id(nid)
        return await self._db.call("get_agent_question", str(question.get("question_id") or ""))

    async def expire_questions_for_closed_producer(
        self, producer_stream_id: str, *, generation: str | None = None,
    ) -> list[str]:
        """Expire every open question a now-closed producer asked, terminalizing
        BOTH the notification and agent_question through the shared path. Wired to
        the session close/replacement hook so a departing asker cannot leave an
        actionable question behind. Broadcasts the terminal cards."""
        await self._await_ready()
        # Lifecycle close holds the source lock: a committed migration may
        # already own these questions even before the notifications projection.
        # Do not take the transfer lock here (transfer takes lifecycle locks).
        closed_generation = _nullable_text(generation) or None
        if closed_generation and await self._effective_host_owner(
                producer_stream_id, closed_generation) != (producer_stream_id, closed_generation):
            return []
        # Scope to the closed generation (+ generationless rows) so a handoff
        # successor already open at a newer generation keeps its own questions.
        nids = await self._db.call(
            "expire_open_questions_for_producer", producer_stream_id,
            only_generation=closed_generation, reason="asker_closed",
        )
        for nid in nids:
            await self._broadcast_notification_by_id(nid)
        return nids

    async def _effective_host_owner(self, sid, generation):
        store = getattr(self._sessions, 'store', None)
        if generation and store is not None:
            return await store.transfer_successor(sid, generation)
        return sid, generation

    async def project_host_transfer(self, parts=None):
        store = getattr(self._sessions, 'store', None)
        if store is None:
            return
        await self._await_ready()
        if parts is None:
            parts = await store.submit(lambda c: [dict(r) for r in c.execute(
                "SELECT s.* FROM v2_host_transfer_seats s JOIN v2_host_transfers t USING(command_id) "
                "WHERE t.state IN ('committed','complete') ORDER BY t.rowid")])
        if parts:
            # A secret view card of a moved seat expires inside the projection's transaction; told after it.
            expired: list[str] = []
            await self._db.call('project_host_transfers', parts, expired_into=expired)
            for nid in expired:
                await self._broadcast_notification_by_id(nid)

    async def transfer_questions_for_handoff(
        self, source: dict, successor: dict, *, recover_questions: frozenset[str] = frozenset(),
    ) -> int:
        """Caller retains the source/successor lifecycle locks through close."""
        await self._await_ready()
        # A secret view card stays with the generation that asked: it expires, with its audit row, in the
        # transfer's own transaction, and is told once that has committed.
        expired: list[str] = []
        nids = await self._db.call("transfer_open_questions_for_handoff",
            source["stream_id"], source["session_generation"],
            successor["stream_id"], successor["session_generation"], expired_into=expired)
        for nid in expired:
            # The card is already expired in the store; a tell that fails must not keep the bindings below
            # from moving. Clients find it expired on their next read.
            try:
                await self._broadcast_notification_by_id(nid)
            except Exception as exc:  # noqa: BLE001
                log.warning("handoff: broadcast of an expired secret view card failed error=%s", type(exc).__name__)
        if self.question_guard is not None:
            # The bound action and its release authority follow the same verified transition.
            await self.question_guard.transfer_bindings(source, successor)
        if recover_questions:
            # A previous attempt can commit the address before guard transfer.
            # Rebuild only open cards still held by this exact successor.
            owned = await self._open_seat_questions(successor["stream_id"], successor["session_generation"])
            recovered = [q["notification_id"] for q in owned if q["question_id"] in recover_questions]
            nids = list(dict.fromkeys([*nids, *recovered]))
        for nid in nids:
            await self._broadcast_notification_by_id(nid)
        return len(nids)

    async def handoff_question_state(self, question_id: str) -> dict | None:
        await self._await_ready()
        row = await self._db.call("get_agent_question", question_id)
        if row:
            return {field: row.get(field) for field in
                    ("state", "producer_stream_id", "producer_session_generation")}

    async def _open_seat_questions(self, stream_id: str, generation: str) -> list[dict]:
        """Thread questions retain their author. Their handler follows the thread binding."""
        await self._await_ready()
        questions = await self._db.call("list_agent_questions", producer_stream_id=stream_id,
                                        open_only=True, limit=None)
        return [q for q in questions if q.get("origin_thread_id") is None
                and q.get("producer_stream_id") == stream_id
                and q.get("producer_session_generation") == generation]

    async def handoff_references(self, stream_id: str, generation: str) -> dict:
        """Read both stores separately so an interrupted guard transfer is visible."""
        questions = await self._open_seat_questions(stream_id, generation)
        guards = (await self.question_guard.pending_references(stream_id, generation)
                  if self.question_guard is not None else [])
        return {"questions": [q["question_id"] for q in questions], "permissions": guards}

    async def questions_owned_by(self, stream_id: str, generation: str) -> frozenset[str]:
        """Notification IDs held directly by this seat generation."""
        questions = await self._open_seat_questions(stream_id, generation)
        return frozenset(str(q["notification_id"]) for q in questions)

    async def _expire_if_stale(self, question: dict | None) -> dict | None:
        """If an open question's asker is gone/replaced, expire the pair and
        return the refreshed terminal row; otherwise return it unchanged. Used on
        the read path so status/list never serve an actionable stale question."""
        if (question is None or question.get("state") != "open"
                or await self._producer_is_current(question)):
            return question
        return await self._expire_stale_question(question)

    async def _sweep_stale_open_questions(self, questions: list[dict]) -> list[dict]:
        if self._sessions is None or not questions:
            return questions
        stale_producers: set[str] = set()
        for question in questions:
            if question.get("state") == "open" and not await self._producer_is_current(question):
                producer = _nullable_text(question.get("producer_stream_id"))
                if producer and producer not in stale_producers:
                    stale_producers.add(producer)
                    await self._expire_stale_question(question)
        if not stale_producers:
            return questions
        refreshed: list[dict] = []
        for question in questions:
            if _nullable_text(question.get("producer_stream_id")) in stale_producers:
                current = await self._db.call(
                    "get_agent_question", str(question.get("question_id") or "")
                )
                refreshed.append(current if current is not None else question)
            else:
                refreshed.append(question)
        return refreshed

    async def reconcile_open_questions_against_sessions(self) -> int:
        """Startup reconciliation across the two databases: a crash after a
        session closed (sessions.db) but before its questions expired
        (notifications.db) leaves an open question with no live asker. Expire
        those pairs so recovery never serves a stale, answerable question."""
        if self._sessions is None:
            return 0
        open_questions = await self._db.call("list_agent_questions", open_only=True, limit=None)
        expired = 0
        seen: set[str] = set()
        for question in open_questions or []:
            producer = _nullable_text(question.get("producer_stream_id"))
            if not producer or producer in seen:
                continue
            if await self._producer_is_current(question):
                continue
            seen.add(producer)
            nids = await self._db.call(
                "expire_open_questions_for_producer", producer,
                superseding_generation=None, reason="startup_asker_gone",
            )
            for nid in nids:
                await self._broadcast_notification_by_id(nid)
            expired += len(nids)
        return expired

    # -- error frames (lifted) --------------------------------------------

    @staticmethod
    def _prompt_error(request_id: str, error_code: str, **extra: Any) -> dict:
        return {"type": "prompt.error", "request_id": request_id, "ok": False,
                "error_code": error_code, "error": error_code, **extra}

    @staticmethod
    def _notif_error(request_id: str, error_code: str, **extra: Any) -> dict:
        return {"type": "notification.error", "request_id": request_id,
                "error_code": error_code, "error": error_code, **extra}

    @staticmethod
    def _log_notification_rejection(verb: str, reply: dict, msg: dict) -> None:
        """One bounded WARNING per rejected `notification.*` verb (see caller).
        Privacy: emits the payload's KEY names and the resolve-relevant field
        SHAPES only — `action_kind` is a short enum discriminator (safe to log),
        `action_id`/`choice` as TYPE names — never any body, title, or the choice
        value itself."""
        log.warning(
            "notification %s rejected code=%s error=%s payload_keys=%s "
            "action_kind=%r action_id=%s choice=%s",
            verb or "<none>",
            reply.get("error_code"),
            reply.get("message") or reply.get("error"),
            sorted(msg.keys()),
            kind if (kind := str(msg.get("action_kind") or "")) in _LOGGABLE_ACTION_KINDS else "other",
            type(msg.get("action_id")).__name__,
            type(msg.get("choice")).__name__,
        )

    # -- prompt envelope validation (lifted verbatim) ---------------------

    def _validate_prompt_envelope_and_actions(self, envelope: dict, raw_actions: Any) -> tuple[dict, list[dict]]:
        schema_version = envelope.get("schema_version")
        if isinstance(schema_version, bool) or schema_version != 1:
            raise ValueError("schema_version must be 1")
        question_id = envelope.get("question_id")
        if not isinstance(question_id, str) or not _AGENT_QUESTION_ID_RE.fullmatch(question_id):
            raise ValueError("question_id must be 1-120 chars: letters, digits, underscore, dash, dot, colon")
        raw_response_mode = str(envelope.get("response_mode") or "")
        if raw_response_mode == "ack":
            raise QuestionFormatError(
                field="response_mode", rule="ack_removed",
                message="ack mode is removed; use a Done/Not yet choice question for an "
                        "action request, or status/notify for an FYI")
        title = _nullable_text(envelope.get("title"))
        dedup_key = _nullable_text(envelope.get("dedup_key"))
        if not title:
            raise QuestionFormatError(field="title", rule="title_required",
                                      message="title is required")
        if "\n" in title or "\r" in title:
            raise QuestionFormatError(field="title", rule="title_one_line",
                                      message="title must be a single raw line")
        if len(title) > QUESTION_TITLE_MAX:
            raise QuestionFormatError(field="title", rule="title_cap",
                                      message="title is too long; shorten it",
                                      limit=QUESTION_TITLE_MAX, actual=len(title))
        body = _normalize_and_validate_question_body(envelope.get("body"))
        # `context` is not a second prose channel: authors put context in `body`.
        raw_context = envelope.get("context")
        if isinstance(raw_context, str) and raw_context.strip():
            raise QuestionFormatError(
                field="context", rule="context_cap_bypass",
                message="a separate context is not allowed; put all readable context in "
                        "body (which enforces the format caps)")
        if not dedup_key:
            raise QuestionFormatError(field="dedup_key", rule="dedup_key_required",
                                      message="dedup_key is required")
        response_mode = raw_response_mode
        if response_mode not in _AGENT_QUESTION_RESPONSE_MODES:
            raise QuestionFormatError(
                field="response_mode", rule="response_mode",
                message="response_mode must be single_choice, multi_choice, or free_text")
        ttl_seconds = envelope.get("ttl_seconds")
        if ttl_seconds is not None and (isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int)
                                        or ttl_seconds <= 0):
            raise ValueError("ttl_seconds must be a positive int or null")
        options = envelope.get("options")
        if not isinstance(options, list):
            raise ValueError("options must be a list")
        normalized_options: list[dict[str, Any]] = []
        seen_values: set[str] = set()
        card = envelope.get("card") if "card" in envelope else None
        if "card" in envelope and card is None:
            raise QuestionFormatError(field="card", rule="card_type", message="must be an object")
        for option in options:
            if not isinstance(option, dict):
                raise ValueError("options must contain objects")
            label = _nullable_text(option.get("label"))
            value = _nullable_text(option.get("value"))
            description = option.get("description")
            if not label:
                raise ValueError("option labels must be non-empty")
            if len(label) > QUESTION_OPTION_LABEL_MAX:
                raise QuestionFormatError(field="option.label", rule="option_label_cap",
                                          message="option label is too long",
                                          limit=QUESTION_OPTION_LABEL_MAX, actual=len(label))
            if "\n" in label or "\r" in label:
                raise QuestionFormatError(field="option.label", rule="option_label_one_line",
                                          message="option label must be a single line")
            if not value:
                raise ValueError("option values must be non-empty")
            if value in seen_values:
                raise ValueError("option values must be unique")
            seen_values.add(value)
            normalized_option = {"label": label, "value": value}
            if description is not None:
                if not isinstance(description, str):
                    raise ValueError("option description must be a string")
                clean = description.strip()
                if "\n" in clean or "\r" in clean:
                    raise QuestionFormatError(field="option.description",
                                              rule="option_desc_one_line",
                                              message="option description must be a single line")
                if len(clean) > QUESTION_OPTION_DESC_MAX:
                    raise QuestionFormatError(field="option.description", rule="option_desc_cap",
                                              message="option description is too long",
                                              limit=QUESTION_OPTION_DESC_MAX, actual=len(clean))
                if clean:
                    normalized_option["description"] = clean
            if card is not None:
                try:
                    normalized_option.update(copy.deepcopy(option_extras(option, f"options[{len(normalized_options)}]")))
                except CardFormatError as exc:
                    raise _question_format_error(exc) from exc
            normalized_options.append(normalized_option)
        allow_custom = envelope.get("allow_custom")
        if allow_custom is not None and not isinstance(allow_custom, bool):
            raise ValueError("allow_custom must be a boolean when present")
        secret = _is_secret_envelope({"card": card}) or _is_secret_view_envelope({"card": card})
        if secret and allow_custom:
            raise QuestionFormatError(field="allow_custom", rule="secret_allow_custom",
                                      message="a secret card is never a text box; leave allow_custom out")
        if response_mode == "free_text":
            if normalized_options:
                raise ValueError("free_text prompts cannot define options")
        elif not normalized_options:
            raise QuestionFormatError(field="options", rule="option_min",
                                      message=f"{response_mode} prompts require at least one option",
                                      limit=QUESTION_OPTION_MIN, actual=0)
        elif len(normalized_options) > QUESTION_OPTION_MAX:
            raise QuestionFormatError(field="options", rule="option_max",
                                      message="too many options",
                                      limit=QUESTION_OPTION_MAX, actual=len(normalized_options))
        if not isinstance(raw_actions, list):
            raise ValueError("actions must be a list")
        if len(raw_actions) != len(normalized_options):
            raise ValueError("actions must match options length")
        normalized_actions: list[dict] = []
        for index, raw_action in enumerate(raw_actions):
            if not isinstance(raw_action, dict):
                raise ValueError("actions must contain objects")
            action = dict(raw_action)
            expected_kind = "yes_no"
            if action.get("kind") != expected_kind:
                raise ValueError(f"action {index} kind must be {expected_kind}")
            action_id = _nullable_text(action.get("action_id"))
            if not action_id:
                raise ValueError("action_id must be a non-empty string")
            value = action.get("value")
            if not isinstance(value, dict):
                raise ValueError("action value must be an object")
            if value.get("schema_version") != 1:
                raise ValueError("action value schema_version must be 1")
            if value.get("question_id") != question_id:
                raise ValueError("action value question_id must match envelope")
            if value.get("answer") != normalized_options[index]["value"]:
                raise ValueError("action value answer must match option value")
            if expected_kind == "yes_no" and not isinstance(action.get("choice"), bool):
                raise ValueError("yes_no prompt actions require choice bool")
            normalized_actions.append(action)
        if card is not None:
            try:
                validate_question_card(card, response_mode=response_mode, options=normalized_options)
            except CardFormatError as exc:
                raise _question_format_error(exc) from exc
        normalized_envelope = dict(envelope)
        normalized_envelope.pop("_home_recipients", None)  # server-derived only
        normalized_envelope.update({
            "schema_version": 1, "question_id": question_id, "title": title, "body": body,
            "dedup_key": dedup_key, "response_mode": response_mode,
            "options": normalized_options, "ttl_seconds": ttl_seconds,
            # allow_custom is canonical true on EVERY question (free text is
            # always admissible), and context is never a second prose channel.
            "allow_custom": True,
            "context": None,
        })
        if secret:
            # The one exception: a secret question is never drawn as a text box, so no client reads the key.
            normalized_envelope.pop("allow_custom")
        return normalized_envelope, normalized_actions


def _comments_line(count: int, asset_id: str) -> str:
    return f"comments={count}, read them with: agent-orch asset comments {asset_id}"


def _answer_back_text(answer: dict) -> str:
    """A readable pane message carrying the operator's answer to the asking
    agent (v2's one-injection-path replacement for v1's peer-queue
    `notification.answer` payload)."""
    encoded = False

    def answer_field(key: str, value: str) -> str:
        nonlocal encoded
        # An explicit spelling avoids interpreting legacy literal backslashes
        # as escapes and keeps every existing one-line wire byte unchanged.
        if "\n" in value or "\r" in value:
            encoded = True
            return key + "_json=" + json.dumps(value, ensure_ascii=False)
        return key + "=" + value

    parts = ["[notification.answer]", f"notification_id={answer.get('notification_id')}"]
    if answer.get("comments_asset_id"):
        # Before the words, which a long answer may cut. Clients show the words alone.
        parts.append(_comments_line(answer["design_comments"], answer["comments_asset_id"]))
    if answer.get("selections"):
        parts.append(answer_field("answer", ", ".join(str(s) for s in answer["selections"])))
    if isinstance(answer.get("text"), str):
        parts.append(answer_field("text", answer["text"]))
    if isinstance(answer.get("custom_text"), str):
        parts.append(answer_field("custom_text", answer["custom_text"]))
    elif answer.get("selections") and isinstance(answer.get("note"), str) and answer["note"].strip():
        parts.append(answer_field("custom_text", answer["note"]))
    if "choice" in answer:
        parts.append(f"choice={answer['choice']}")
    parts.append(f"by={answer.get('by')}")
    text = "\n".join(parts)
    if len(text) > ANSWER_BACK_MAX_CHARS:
        # A cut inside by= must not authenticate a partial actor. Keep the
        # legacy one-line bytes, but make encoded truncation unregistrable.
        suffix = "\n[answer truncated]" if encoded else "..."
        text = text[: ANSWER_BACK_MAX_CHARS - len(suffix)] + suffix
    return text


class NotificationExpiry:
    """Background expiry sweep under the four loop rules: cadence, per-pass cap,
    backoff on failure, kill switch (`--disable-notification-expiry`)."""

    def __init__(self, notify: Notify, *, interval_s: float = 60.0, cap: int = 200,
                 backoff_max_s: float = 300.0, first_delay_s: float | None = None) -> None:
        self._notify = notify
        self._interval_s = interval_s
        self._cap = cap
        self._backoff_max_s = backoff_max_s
        self._first_delay_s = interval_s if first_delay_s is None else first_delay_s

    async def run_forever(self) -> None:
        await asyncio.sleep(self._first_delay_s)
        backoff = 1.0
        while True:
            try:
                await self._notify.expire_once(cap=self._cap)
                backoff = 1.0
                await asyncio.sleep(self._interval_s)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a sweep failure must not kill the loop
                log.exception("notification expiry pass failed")
                await asyncio.sleep(min(backoff, self._backoff_max_s))
                backoff = min(backoff * 2, self._backoff_max_s)
