"""Durable daemon-originated outbound notices.

The v2 daemon has one outbound-notice substrate for messages it creates on its
own behalf. Producers persist a notice before attempting delivery; this module
owns the claim/lease, retry, terminal-state, and recipient-pane recovery loop.
Interactive ``tell`` calls still use :class:`comms.Comms` directly, but daemon
notices enter here so a restart cannot lose a report or reconciler tell.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import json
import logging
import os
import sqlite3
import time
from typing import Any, Awaitable, Callable, Iterable, NamedTuple
import uuid

import agent_stop
from tmux_transport import never_typed
import outcome_custody
import scheduled_job_producer
from account_notices import NOTICE_KINDS as ACCOUNT_NOTICE_KINDS, PRIMARY_KINDS as ACCOUNT_PRIMARY_NOTICE_KINDS
from receipt_proof import STALE_RECIPIENT
from thread_promise_refusals import KIND as PROMISE_REFUSAL
from submission_events import COMMITTED_PENDING_PROOF_STATUSES, PROOF_TERMINAL_BOUND_S
from message_envelopes import build_message_envelope, build_notice_body
from v2_runtime import env_number

log = logging.getLogger("chat_streamd_v2.outbound_notices")

NOTICE_KIND_FD_TURN_BUDGET = "fd_turn_budget"
NOTICE_KIND_REPORT = "report"
NOTICE_KIND_RECONCILER = "reconciler"
NOTICE_KIND_SPAWN_FAILURE = "spawn_failure"
NOTICE_KIND_NOTIFICATION_ANSWER = "notification_answer"
NOTICE_KIND_NOTIFICATION_SNOOZED = "notification_snoozed"
NOTICE_KIND_NOTIFICATION_SUPERSEDED = "notification_superseded"
NOTICE_KIND_STATUS_CARD = "status_card"
NOTICE_KIND_STATUS_CARD_COMBINED = "status_card_combined"
NOTICE_KIND_TREE_IDLE = "tree_idle"
NOTICE_KIND_LANE_DIGEST = "lane_digest"
# A reminder that the front desk owes an external-work check; see external_work.py.
NOTICE_KIND_EXTERNAL_WORK_DUE = "external_work_due"
# A prepared guidance review batch for the current desk; the packet stays in guidance_cursor.
NOTICE_KIND_GUIDANCE_BATCH = "guidance_batch"
# A primary composite terminal or decision gate is still delivered through this
# established durable outbox.  It is a narrow authority wake, not a second
# inbox or routing queue.
NOTICE_KIND_ASSISTANT_COMPOSITE_AUTHORITY = "assistant_composite_authority"
NOTICE_KIND_ASSISTANT_AUTHORITY_REQUEST = "assistant_composite_authority_request"
NOTICE_KIND_ASSISTANT_LANE_RULING = "assistant_lane_ruling_request"
NOTICE_KIND_ASSISTANT_LANE_RULING_RESULT = "assistant_lane_ruling_result"
# Object identity cannot be supplied by a JSON wire caller.
ASSISTANT_AUTHORITY_REQUEST_TOKEN = object()
TRACKING_INPUT_TOKEN = object()

# Only kinds explicitly intended to interrupt an active turn belong here.
HEARTBEAT_SILENCE = "heartbeat_silence"
# Fleet check notices go to the current desk, fenced on its generation like the silence notice.
FLEET_CHECK_KINDS = frozenset({"fleet_gap", "fleet_check_fault"})
_URGENT_KINDS = frozenset({"wake_urgent", "screen_lease_revoked", HEARTBEAT_SILENCE})

_TERMINAL_CODES = frozenset({
    "assistant_ruling_overdue_stale",
    "pool_at_cap", "pool_blocked", "pool_usage_unknown",
    "pool_notice_stale",
    "bad_request",
    "from_stream_id_forbidden",
    "seat_closed_by_account_control",
    "tell_id_conflict",
    "unsupported_host",
    "unknown_session",
})

# Delivery policy is deliberately fixed in the module. Only the lease and
# retry budget are fleet-level controls: those values depend on recipient
# latency and the acceptable terminal-failure boundary, respectively.
NOTICE_INTERVAL_S = 5.0
NOTICE_MAX_PER_PASS = 32
NOTICE_LEASE_S = 30.0
NOTICE_BACKOFF_BASE_S = 2.0
NOTICE_BACKOFF_MAX_S = 60.0
NOTICE_MAX_ATTEMPTS = 10
NOTICE_FIRST_DELAY_S = 0.0
# A proof-pending delivery settles as unproved once this long has passed since
# the row was created; the input is never resent.
PROOF_SETTLE_S = 1800.0
# Each reconcile pass reads every error row, so it runs on a slower cadence
# than notice delivery. Error alerts and their recovered/cancelled suppression
# can lag by about 30-35 s (one interval plus up to one drain period); a
# deferred voice alert can be delivered for up to that long after its receipt
# confirmed. Server-owned send recovery still runs on every drain.
ERROR_ALERT_RECONCILE_INTERVAL_S = 30.0


def _iso_from_epoch(value: float) -> str:
    return datetime.fromtimestamp(float(value), timezone.utc).isoformat().replace("+00:00", "Z")


def _epoch_from_iso(value: object) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def notice_needle(tell_id: str) -> str:
    """Return the stable pane marker used to prove a prior paste landed."""
    return build_message_envelope("notice_marker", notice_id=tell_id)


def ensure_notice_marker(tell_id: str, body: str) -> str:
    """Make the tell id observable in the recipient capture exactly once."""
    return build_notice_body(tell_id, body)


# Private thread-lead prompts: fenced to the addressed lead generation and rechecked before input.
THREAD_LEAD_PROMPTS = frozenset({"thread_plus_title", "thread_lane"})


def recipient_generation_key(kind: str) -> str | None:
    """The metadata key whose generation delivery fences against the recipient's open session.

    Mirrors the `_notification_answer_generation` and authority-generation
    mapping in `OutboundNoticeQueue._deliver_claimed`; None when unfenced.
    """
    if kind in ACCOUNT_NOTICE_KINDS or kind == HEARTBEAT_SILENCE or kind in FLEET_CHECK_KINDS or kind == "title_nudge":
        return "recipient_generation"
    if kind in THREAD_LEAD_PROMPTS:
        return "recipient_generation"
    if kind in {"work_item_tracking", "operator_close_children", "agent_stop", "spec_completion_subscription",
                "thread_delivery", "thread_lead_return", "error_alert", "thread_status_reminder",
                "message_summary_reminder", "thread_review_notice"}:
        return "root_generation"
    if kind == "spawn_delivery_failed":
        return "parent_generation"
    if kind in {"owed_due", "assistant_filing_deferred", PROMISE_REFUSAL}:
        return "generation"
    if kind in {NOTICE_KIND_NOTIFICATION_ANSWER, NOTICE_KIND_NOTIFICATION_SNOOZED, NOTICE_KIND_NOTIFICATION_SUPERSEDED}:
        return "producer_session_generation"
    if kind in {NOTICE_KIND_ASSISTANT_AUTHORITY_REQUEST, NOTICE_KIND_ASSISTANT_LANE_RULING,
                NOTICE_KIND_ASSISTANT_LANE_RULING_RESULT, "gate_queue", "screen_lease_contended"}:
        return "authority_generation"
    return None


def lane_ruling_overdue_role(notice_id: str, rid: str) -> str | None:
    """Overdue rows share the result kind with terminal ruling notices; the id names the role."""
    requester_notice = f"assistant-lane-ruling-overdue:{rid}"
    if notice_id == requester_notice or notice_id.startswith(requester_notice + ":"):
        return "requester"
    if notice_id.startswith(f"assistant-lane-ruling:{rid}:overdue:"):
        return "authority"
    return None


_PRODUCER = ("producer_stream_id", "producer_session_generation")
# Kinds a handoff never readdresses: an answer belongs to its asking generation
# (notifications store owner of record); a cap reminder and a revoked screen
# lease are about that seat itself.
HANDOFF_STAYS = frozenset({NOTICE_KIND_NOTIFICATION_ANSWER, "account_cap_reminder", "screen_lease_revoked",
                          "thread_lead_return", PROMISE_REFUSAL, "thread_status_reminder", "title_nudge",
                          "message_summary_reminder", "thread_review_notice"}) | THREAD_LEAD_PROMPTS
# Delivery forwards these fences only when present (legacy rows lack them).
_OPTIONAL_FENCES = frozenset({"spawn_delivery_failed", "gate_queue", "screen_lease_contended"})
# Fences only the kind's registered guard checks; delivery forwards no wire field for them.
GUARD_FENCES = {NOTICE_KIND_TREE_IDLE: "root_generation", NOTICE_KIND_LANE_DIGEST: "root_generation",
                "assignment_gap": "root_generation",
                "account_pool_cap_warning": "recipient_generation",
                "account_pool_meter_problem": "recipient_generation",
                "account_pool_meter_recovered": "recipient_generation",
                NOTICE_KIND_EXTERNAL_WORK_DUE: "recipient_generation",
                NOTICE_KIND_GUIDANCE_BATCH: "recipient_generation", "review_due": "recipient_generation"}


class NoticeIdentity(NamedTuple):
    """How a kind names seats. A pair is (stream key, generation key), rewritten only as a unit."""

    follow: tuple[tuple[str, str], ...]  # pairs that follow the recipient
    fixed: tuple[tuple[str, str], ...]  # pairs naming another subject
    fence: str | None  # the generation delivery or its guard checks against the recipient
    required: bool  # whether a row without the fence can still be delivered


def notice_identity(kind: str) -> NoticeIdentity:
    if kind in {NOTICE_KIND_NOTIFICATION_ANSWER, NOTICE_KIND_NOTIFICATION_SNOOZED, NOTICE_KIND_NOTIFICATION_SUPERSEDED}:
        return NoticeIdentity((_PRODUCER,), (), _PRODUCER[1], True)
    if kind in {"account_cap_reminder", "account_cap_blocker"}:
        # stream/generation name the capped seat; only the blocker's recipient follows.
        return NoticeIdentity((_PRODUCER,), (("stream", "generation"),),
                              "recipient_generation" if kind == "account_cap_blocker" else None, True)
    return NoticeIdentity((_PRODUCER,), (), recipient_generation_key(kind) or GUARD_FENCES.get(kind),
                          kind not in _OPTIONAL_FENCES)


@dataclass(frozen=True)
class OutboundNoticeConfig:
    lease_s: float = NOTICE_LEASE_S
    max_attempts: int = NOTICE_MAX_ATTEMPTS

    @classmethod
    def from_env(cls) -> "OutboundNoticeConfig":
        return cls(
            lease_s=max(
                0.1,
                env_number(os.environ, "PENTACLE_OUTBOUND_NOTICE_LEASE_S", cls.lease_s, float),
            ),
            max_attempts=max(
                1,
                env_number(
                    os.environ, "PENTACLE_OUTBOUND_NOTICE_MAX_ATTEMPTS", cls.max_attempts, int,
                ),
            ),
        )


@dataclass(frozen=True)
class NoticeDecision:
    """A producer-specific pre-delivery decision."""

    action: str = "deliver"
    reason: str = ""
    next_action: str = ""

    @classmethod
    def retry(cls, reason: str, next_action: str = "") -> "NoticeDecision":
        return cls("retry", reason, next_action)

    @classmethod
    def defer(cls, reason: str, next_action: str = "") -> "NoticeDecision":
        """Not attempted yet: retry on a later pass without spending a transport attempt."""
        return cls("defer", reason, next_action)

    @classmethod
    def terminal(cls, reason: str, next_action: str = "") -> "NoticeDecision":
        return cls("terminal", reason, next_action)


class OutboundNoticeConflict(ValueError):
    """A dedupe key was reused for a different recipient or payload."""


Guard = Callable[[dict[str, Any]], Awaitable[NoticeDecision | None]]
TerminalCallback = Callable[[dict[str, Any], str, str], Awaitable[None]]
LockFactory = Callable[[dict[str, Any]], Any]


async def native_delivery_failure_notice(store, sessions, host, name, request_id, parent_id, code, classification):
    """Tell the spawning parent its child's native initial prompt did not land."""
    import hashlib
    import json
    if not parent_id or ":" not in parent_id:
        return
    notice_id = "spawn-delivery-failed:" + hashlib.sha256(
        json.dumps([host, name, request_id]).encode()).hexdigest()
    try:
        parent = await store.fetch_session(*sessions.split(parent_id))
        await store.enqueue_outbound_notice(
            notice_id=notice_id, tell_id=notice_id, kind="spawn_delivery_failed", dedupe_key=notice_id,
            recipient_stream_id=parent_id, source_stream_id=f"{host}:{name}",
            body=build_notice_body(notice_id,
                f"Native spawn delivery failed for {host}:{name}; key={request_id}; "
                f"failure_code={code}; pane_classification={classification}. "
                "Inspect the existing spawn handle before recovery; do not spawn a duplicate."),
            metadata={"failure_code": code, "pane_classification": classification,
                      "parent_generation": (parent or {}).get("session_generation")})
    except Exception:
        log.exception("native failure parent notice persistence failed stream=%s", f"{host}:{name}")


class OutboundNoticeQueue:
    """Single durable producer/consumer queue for daemon-originated tells."""

    def __init__(
        self,
        store: Any,
        comms: Any = None,
        *,
        config: OutboundNoticeConfig | None = None,
        owner: str | None = None,
    ) -> None:
        self.store = store
        self.comms = comms
        self.config = config or OutboundNoticeConfig.from_env()
        self.owner = owner or f"outbound:{os.getpid()}:{uuid.uuid4().hex}"
        self.front_desk_digest = None
        self.external_work = None
        self.owed = []
        self.thread_filing = None
        self.error_alerts = None
        self.monotonic = time.monotonic
        self._error_alerts_reconciled_at: float | None = None
        # Last rowid read per standalone receipt family; wraps after a short page.
        self._receipt_cursor = {"tell": 0, "send": 0}
        self.thread_ledger = None
        self._file_tasks: dict[str, asyncio.Task] = {}
        self._copy_hosts: set[str] = set()
        self._guards: dict[str, Guard] = {}
        self._input_checks: dict[str, Callable[..., None]] = {}
        self._terminal_callbacks: dict[str, TerminalCallback] = {}
        self._delivered_callbacks: dict[str, Callable[[dict[str, Any]], Awaitable[None]]] = {}
        self._lock_factories: dict[str, LockFactory] = {}
        self.register_kind(NOTICE_KIND_FD_TURN_BUDGET, guard=self._fd_turn_budget_guard)

    async def _fd_turn_budget_guard(self, row: dict[str, Any]) -> NoticeDecision | None:
        # Tombstone for persisted notices from the retired observer.
        return NoticeDecision.terminal("fd_turn_budget_stale_or_disabled", "observation retained; observer retired")

    def register_kind(
        self,
        kind: str,
        *,
        guard: Guard | None = None,
        on_terminal: TerminalCallback | None = None,
        lock_factory: LockFactory | None = None,
        on_delivered: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        input_check: Callable[..., None] | None = None,
    ) -> None:
        """`input_check` runs in the writer transaction before the paste; `<kind>_stale` drops the notice."""
        if input_check is not None:
            self._input_checks[kind] = input_check
        if guard is not None:
            self._guards[kind] = guard
        if on_terminal is not None:
            self._terminal_callbacks[kind] = on_terminal
        if lock_factory is not None:
            self._lock_factories[kind] = lock_factory
        if on_delivered is not None:
            self._delivered_callbacks[kind] = on_delivered

    async def enqueue(
        self,
        *,
        kind: str,
        dedupe_key: str,
        recipient_stream_id: str,
        body: str,
        tell_id: str,
        source_stream_id: str | None = None,
        episode_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: str | None = None,
        watch_fact: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a notice before any delivery attempt is scheduled."""
        marked_body = ensure_notice_marker(tell_id, body)
        try:
            return await self.store.enqueue_outbound_notice(
                notice_id=tell_id,
                kind=kind,
                dedupe_key=dedupe_key,
                recipient_stream_id=recipient_stream_id,
                tell_id=tell_id,
                body=marked_body,
                source_stream_id=source_stream_id,
                episode_id=episode_id,
                metadata=metadata,
                created_at=created_at,
                watch_fact=watch_fact,
            )
        except ValueError as exc:
            if "outbound_notice_conflict" in str(exc):
                raise OutboundNoticeConflict(str(exc)) from exc
            raise

    async def deliver_now(self, notice_id: str, *, lock_held: bool = False) -> bool:
        """Claim and attempt one notice immediately, ignoring its backoff timer."""
        if notice_id in self._file_tasks:
            return False
        row = await self.store.claim_outbound_notice(
            notice_id,
            owner=self.owner,
            lease_s=self.config.lease_s,
            force=True,
        )
        if row is None:
            return False
        return (await self._deliver_claimed(row, lock_held=lock_held)) == "delivered"

    async def confirm_late_answer(self, row: dict[str, Any]) -> bool:
        """The queue owns late completion as well as first-attempt completion."""
        if not await self.store.complete_answer_notice_from_proof(str(row["notice_id"])):
            return False
        callback = self._delivered_callbacks.get(NOTICE_KIND_NOTIFICATION_ANSWER)
        if callback is not None:
            await callback(row)
        return True

    async def drain_once(
        self,
        *,
        limit: int | None = None,
        kinds: Iterable[str] | None = None,
        force: bool = False,
    ) -> int:
        """Claim due notices atomically and process one bounded batch."""
        if self.error_alerts is not None and self._error_alerts_due(force):
            self._error_alerts_reconciled_at = self.monotonic()
            try:
                await self.error_alerts.reconcile()
            except Exception:
                log.warning("subsystem=error_alerts bug_ref=error_alerts_v1 action=reconcile_failed")
        elif self.error_alerts is not None and self.error_alerts.finisher is not None:
            # Reconcile runs this pass first; a gated drain still runs it so
            # dead send workers and ambiguous submissions recover every drain.
            try:
                await self.error_alerts.finisher.reconcile_pass()
            except Exception:
                log.warning("subsystem=error_alerts bug_ref=outbound_commit_v1 action=finisher_pass_failed")
        if self.front_desk_digest is not None:
            try:
                await self.front_desk_digest.tick()
            except Exception:
                log.exception("subsystem=front_desk_digest action=tick_failed")
        if self.external_work is not None:
            try:
                await self.external_work.tick()
            except Exception:  # noqa: BLE001 - a failed check must not skip other notices
                log.exception("subsystem=external_work action=tick_failed")
        for owed in self.owed:
            try:
                await owed.tick()
            except Exception:
                log.exception("subsystem=assistant_owed action=tick_failed")
        if self.thread_filing is not None:
            try:
                await self.thread_filing.tick()
            except Exception:
                log.exception("subsystem=thread_filing action=tick_failed")
        cap = max(1, int(limit or NOTICE_MAX_PER_PASS))
        kind_set = set(kinds) if kinds is not None else None
        notice_ids = await self.store.list_outbound_notice_ids(
            limit=cap,
            now=time.time(),
            kinds=kind_set,
            force=force,
            busy_copy_hosts=tuple(self._copy_hosts),
        )
        completed = 0
        for notice_id in notice_ids:
            if notice_id in self._file_tasks:
                continue
            row = await self.store.claim_outbound_notice(
                notice_id,
                owner=self.owner,
                lease_s=self.config.lease_s,
                force=force,
            )
            if row is None:
                continue
            # Only explicit maintenance drains wait for staging. The periodic
            # sweep must keep delivering notices and running deadline checks.
            if not force and row["kind"] == "thread_delivery" and json.loads(row["metadata"]).get("attachments"):
                host = row["recipient_stream_id"].partition(":")[0]
                if host in self._copy_hosts:
                    await self._release_copy(row["notice_id"])
                else:
                    self._copy_hosts.add(host)
                    self._file_tasks[notice_id] = asyncio.create_task(self._stage_copy(row, host))
                continue
            if (await self._deliver_claimed(row)) == "delivered":
                completed += 1
        return completed

    async def _release_copy(self, notice_id):
        # Nothing has reached a pane. Give back this attempt so the normal
        # delivery pass rechecks the recipient and reserves the first input.
        await self.store.fail_outbound_notice(
            notice_id, owner=self.owner, error="", next_attempt_at=time.time(),
            next_action="deliver thread copy", count_attempt=False)

    async def _stage_copy(self, row, host):
        try:
            await self._deliver_claimed(row, stage_only=True)
        except asyncio.CancelledError:
            await self._release_copy(row["notice_id"])
            raise
        except Exception:
            log.exception("thread file staging failed notice=%s", row["notice_id"])
        finally:
            self._copy_hosts.discard(host)
            self._file_tasks.pop(row["notice_id"], None)

    def _error_alerts_due(self, force: bool) -> bool:
        # Only explicit drains pass force (the periodic loop never does), and
        # they mean "ignore timers now", so they also skip the reconcile gate.
        last = self._error_alerts_reconciled_at
        return force or last is None or self.monotonic() - last >= ERROR_ALERT_RECONCILE_INTERVAL_S

    async def _deliver_outcome(self, row, metadata):
        """Only proof can finish a possible input. Never enter ordinary retry settlement."""
        target = row["recipient_stream_id"]
        generation = metadata["outcome_generation"]
        error = "outcome_unconfirmed"
        try:
            async with self._lease_renewed(row):
                if metadata.get("legacy_target"):
                    prior = await self.store.get_tell_delivery(row["tell_id"])
                    if prior:
                        await self.store.promote_tell_delivery(row["tell_id"], prior["payload_digest"], reconcile=True)
                elif metadata.get("outcome_attempted"):
                    await self.comms.reconcile_notification_answer(row["tell_id"], target, generation)
                else:
                    message = {
                        "_outbound_notice_kind": row["kind"], "_outbound_notice_id": row["notice_id"],
                        "_outcome_claim": row["lease_owner"], "_notification_answer_generation": generation,
                        "tell_id": row["tell_id"], "stream_id": target, "to_stream_id": target,
                        "message": row["body"], "urgent": False,
                    }
                    if row["kind"] == outcome_custody.ADVISORY or metadata.get("outcome_recovery"):
                        from front_desk_digest import WAKE_TOKEN
                        message["_front_desk_wake_token"] = WAKE_TOKEN
                    reply = await self.comms.deliver_outbound_notice(message)
                    if reply.get("assistant_backend_ingress") == "persisted_suppressed":
                        disposition = reply.get("front_desk_disposition")
                        if disposition == "hold":
                            # The hold transaction already took custody.
                            return "terminal"
                        committed = await self.store.terminal_outbound_notice(
                            row["notice_id"], owner=row["lease_owner"], reason="persisted_suppressed",
                            next_action="routine ingress persisted without provider delivery",
                            delivery_disposition="dropped" if disposition == "drop" else "record_only")
                        return "terminal" if committed else "retry"
        except Exception as exc:  # Durable retry, including pre-input route changes.
            error = str(getattr(exc, "code", "") or type(exc).__name__)
        refusals = 0 if metadata.get("outcome_attempted") else metadata.get("pre_input_refusals", 0)
        retry_at = self._retry_at(min(row["attempts"] + refusals, 6))
        return await self.store.complete_outbound_notice(
            row["notice_id"], owner=row["lease_owner"],
            outcome=outcome_custody.Settlement(error, retry_at, self.config.max_attempts, PROOF_SETTLE_S))

    def _claim_owner(self, row):
        if row.get("kind") in outcome_custody.KINDS or row["notice_id"].startswith("child-report-ready-v2-"):
            return row["lease_owner"]
        return self.owner

    async def _deliver_claimed(self, row: dict[str, Any], *, lock_held: bool = False,
                               stage_only: bool = False) -> str:
        kind = str(row.get("kind") or "")
        metadata = row.get("metadata") or {}
        metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
        job_warning = kind == scheduled_job_producer.NOTICE_KIND
        if job_warning:
            prior = await self.store.get_tell_delivery(row["tell_id"])
            if metadata.get("input_reserved") or prior is not None:
                delivery = (prior or {}).get("delivery") or {}
                if (delivery.get("to_stream_id") == row["recipient_stream_id"]
                        and delivery.get("proof_generation") == metadata.get("recipient_generation")):
                    proved = await self.store.promote_tell_delivery(
                        row["tell_id"], prior["payload_digest"], reconcile=True,
                    ) or prior
                    if proved["reply"].get("submission_confirmed"):
                        if await self.store.complete_outbound_notice(row["notice_id"], owner=self.owner):
                            return "delivered"
                return await self._retry(row, "submission_proof_pending", "check the original desk receipt",
                                         proof_pending=True)
        from work_item_tracking import resolved_notice
        import thread_status_reminders as status_reminders

        status_reminder = kind == status_reminders.KIND
        if kind == "thread_review_notice":
            if not self.thread_ledger or not self.thread_ledger.available:
                await self.store.fail_outbound_notice(row["notice_id"], owner=self.owner,
                    error="thread_review_not_ready", next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="wait for the thread ledger", count_attempt=False)
                return "retry"
            if row["attempts"] > 1 and not await self.store.get_tell_delivery(row["tell_id"]):
                await self._terminal(row, "thread_review_unconfirmed", "check the outstanding review")
                return "terminal"
        if status_reminder:
            prior = await self.store.get_tell_delivery(row["tell_id"])
            if prior is None and row["attempts"] > 1:
                await self._terminal(row, status_reminders.STALE, "retain pending status references")
                return "terminal"
            if self.thread_ledger is None or not self.thread_ledger.available:
                await self.store.fail_outbound_notice(row["notice_id"], owner=self.owner,
                    error="thread_status_not_ready", next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="wait for the thread ledger", count_attempt=False)
                return "retry"
            if prior is None:
                sessions = getattr(self.comms, "sessions", None)
                live = sessions.get(row["recipient_stream_id"]) if sessions is not None else None
                if live and live.get("working") is True:
                    await self.store.fail_outbound_notice(row["notice_id"], owner=self.owner,
                        error="thread_status_turn_working", next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                        next_action="wait for the current turn to finish", count_attempt=False)
                    return "retry"
                try:
                    current = await self.store.read_feature(lambda conn: status_reminders.notice_current(
                        conn, self.thread_ledger, row, row["recipient_stream_id"], metadata["root_generation"]), slow=True)
                except status_reminders.SOURCE_ERRORS:
                    current = False
                if not current:
                    await self._terminal(row, status_reminders.STALE, "retain pending status references")
                    return "terminal"

        if kind in outcome_custody.KINDS:
            return await self._deliver_outcome(row, metadata)
        if self.store.agents.stop(row["recipient_stream_id"]) is not None:
            await self.store.fail_outbound_notice(
                row["notice_id"], owner=self._claim_owner(row), error=agent_stop.STOPPED,
                next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                next_action="wait until the front desk lifts the stop or replaces the agent", count_attempt=False)
            return "retry"
        tracking = kind == "work_item_tracking" or resolved_notice(row, metadata)
        work_notice = False
        operator_attachment = (kind == "thread_delivery" and isinstance(metadata, dict)
                               and metadata.get("delivery_path") == "operator_attachment")
        if kind == "thread_delivery":
            # A subsequent filing cannot turn a private home film into files for another lead.
            if isinstance(metadata, dict) and any(
                isinstance(item, dict) and item.get("mime") == "video/mp4" for item in metadata.get("attachments") or ()
            ):
                await self._terminal(row, "attachment_unavailable", "video belongs to the original recipient")
                return "terminal"
            import thread_work_notice
            work_notice = thread_work_notice.owns(row["notice_id"])
            if work_notice and (not self.thread_ledger or not self.thread_ledger.available
                                or not callable(getattr(self.comms, "deliver_outbound_notice", None))):
                await self.store.fail_outbound_notice(
                    row["notice_id"], owner=self.owner, error="thread_work_not_ready",
                    next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="wait for the ledger and guarded tell transport", count_attempt=False)
                return "retry"
            import thread_replace
            if await self.store.read_feature(lambda conn: thread_replace.held(conn, row["recipient_stream_id"])):
                await self.store.fail_outbound_notice(
                    row["notice_id"], owner=self._claim_owner(row), error=thread_replace.PENDING,
                    next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="wait until the thread's agent is confirmed", count_attempt=False)
                return "retry"
        watch_report = kind == "thread_delivery" and bool(metadata.get("report_id"))
        desk_copy = (kind == "spec_completion_subscription"
                     or kind == "thread_delivery" and metadata.get("managed_desk_copy") is True)
        guard_kind = NOTICE_KIND_REPORT if watch_report else kind
        if not lock_held:
            lock_factory = self._lock_factories.get(guard_kind)
            if lock_factory is not None:
                async with lock_factory(row):
                    return await self._deliver_claimed(row, lock_held=True, stage_only=stage_only)
        if desk_copy:
            outcome = await self._attempted_desk_copy(row)
            if outcome is not None:
                return outcome
        refusal = kind == PROMISE_REFUSAL
        reminder = kind == "owed_due" and metadata.get("promise_revision")
        first_input = job_warning or int(row.get("attempts") or 0) <= 1
        if watch_report and metadata.get("report_input"):
            first_input = metadata["report_input"] == "unreserved"
        if (reminder or refusal) and not first_input:
            # An unreserved body was never pasted. Retire a crashed
            # preparation under the new lease so only the current handler
            # can receive a fresh attempt on the same logical episode.
            if metadata.get("guarded_input"):
                from thread_promise_notices import read_evidence
                state, _ = await read_evidence(self.store, row, metadata)
                if state == "delivered":
                    if await self.store.complete_outbound_notice(row["notice_id"], owner=self.owner) and reminder:
                        await self._delivered_callbacks[kind](row)
                    return "delivered"
                if state == "conflict":
                    return await self._retry(row, "receipt_conflict", "reconcile the original check-in receipt",
                                             proof_pending=True)
                if state in {"negative", "unreserved"}:
                    if reminder:
                        reason = "not_landed" if state == "negative" else "assistant_owed_stale"
                        await self._terminal(row, reason, "reselect the current handler",
                                             failure_code="assistant_owed_stale")
                        return "terminal"
                    first_input = state == "unreserved"
            if not first_input:
                # An ingress reservation authorizes receipt lookup after a handoff.
                try:
                    prior = await self.comms.reconcile_notification_answer(
                        row["tell_id"], row["recipient_stream_id"], metadata["generation"])
                except Exception:
                    prior = None
                status = (prior or {}).get("reply", {}).get("delivery_status")
                if status == "delivered":
                    if await self.store.complete_outbound_notice(row["notice_id"], owner=self.owner) and reminder:
                        await self._delivered_callbacks[kind](row)
                    return "delivered"
                if status == "not_landed" and reminder:
                    await self._terminal(row, "not_landed", "recheck the current handler")
                    return "terminal"
                return await self._retry(row, "submission_proof_pending", "recover the original promise notice receipt",
                                         proof_pending=True)
        guard = self._guards.get(guard_kind)
        legacy_card = kind in {NOTICE_KIND_STATUS_CARD, NOTICE_KIND_STATUS_CARD_COMBINED}
        if (guard is None and (legacy_card or kind == "title_nudge" or kind in THREAD_LEAD_PROMPTS)
                and self.thread_ledger is not None and self.comms is not None):
            sessions = getattr(self.comms, "sessions", None)
            if sessions is not None:
                # Persisted notices can outlive a disabled nudge scheduler.
                from ledger import NudgeJob

                job = NudgeJob(sessions, self.comms, self.store)
                job.outbound = self
                guard = (job._status_notice_guard if legacy_card else job._title_notice_guard
                         if kind == "title_nudge" else job._thread_prompt_guard)
        if guard is None and kind in THREAD_LEAD_PROMPTS:
            # Never paste an unchecked lead prompt. Wait for the thread ledger.
            await self.store.fail_outbound_notice(
                str(row["notice_id"]), owner=self.owner, error="thread_prompt_guard_unavailable",
                next_attempt_at=time.time() + NOTICE_INTERVAL_S, next_action="wait for the thread ledger",
                count_attempt=False)
            return "retry"
        if guard is not None:
            try:
                decision = await guard(row)
            except Exception as exc:  # noqa: BLE001 - guard failure is retryable
                return await self._retry(
                    row,
                    'absence_readback_unknown:notice_guard_failed' if self._pending_digest(row)
                    else f"notice guard failed: {exc}",
                    "retry the guarded notice",
                    proof_pending=self._pending_digest(row), digest_readback=False,
                )
            if decision is not None and decision.action != "deliver":
                if decision.action == "terminal":
                    await self._terminal(row, decision.reason, decision.next_action,
                                         failure_code=decision.reason if metadata.get("promise_revision") else None)
                    return "terminal"
                if decision.action == "defer":
                    # Nothing was sent, so the next pass must still be a first
                    # attempt: a counted retry would be an evidence-only readback.
                    await self.store.fail_outbound_notice(
                        str(row["notice_id"]), owner=self._claim_owner(row), error=decision.reason,
                        next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                        next_action=decision.next_action, count_attempt=False,
                    )
                    return "retry"
                return await self._retry(row, decision.reason, decision.next_action)

        try:
            if self.comms is None:
                raise RuntimeError("outbound transport unavailable")
            if files := metadata.get("attachments"):
                from thread_home_route import place_files
                from thread_reply_duty import check_notice
                recipient = {"to_stream_id": row["recipient_stream_id"],
                             "notification_answer_generation": metadata["root_generation"]}
                async with self._lease_renewed(row):
                    # Keep copy authorization in writer order with changes to the lead.
                    await self.thread_ledger.write(
                        lambda conn: check_notice(self.owner, conn, row["tell_id"], recipient))
                    paths = await self.comms.stage_attachments(row["recipient_stream_id"], files)
                    row = await self.thread_ledger.write(partial(
                        place_files, row=row, owner=self.owner, paths=paths, release=stage_only))
                if stage_only:
                    return "staged"
            message = {
                # The old desk-only input fence still owns managed copies.
                "_outbound_notice_kind": "spec_completion_subscription" if desk_copy else kind,
                "_outbound_notice_id": str(row["notice_id"]),
                "tell_id": str(row["tell_id"]),
                "stream_id": str(row["recipient_stream_id"]),
                "to_stream_id": str(row["recipient_stream_id"]),
                "message": str(row["body"]),
                "urgent": kind in _URGENT_KINDS,
            }
            if job_warning:
                actor = row["source_stream_id"]
                message.update(
                    from_stream_id=actor,
                    _auth_context={"service_authenticated": True, "service_actor": actor},
                    _thread_work_check=partial(scheduled_job_producer.reserve_input, self.owner),
                )
            if watch_report:
                message["_parent_report"] = True
                if metadata.get("report_input") == "unreserved":
                    from parent_report_notice import reserve
                    message["_thread_work_check"] = partial(reserve, row)
            if work_notice:
                import work_lane_vacancy
                check = (work_lane_vacancy.check_input if row["notice_id"].startswith(work_lane_vacancy.PREFIX)
                         else thread_work_notice.check_input)
                message["_thread_work_check"] = partial(check, self.thread_ledger, self.owner)
            if (kind in {"thread_lead_return", "dispatch_no_reply"}
                    or kind == "thread_delivery" and metadata.get("delivery_path") == "thread_lead"):
                from thread_reply_duty import check_notice
                message["_thread_work_check"] = partial(check_notice, self.owner)
            if operator_attachment:
                message["_operator_video_owner"] = self.owner
            if kind in {"account_cap_reminder","account_cap_blocker"}:
                from account_pool_control import NOTICE_TOKEN
                message.update(_pool_notice_token=NOTICE_TOKEN,_pool_notice_metadata=metadata,_pool_notice_kind=kind)
                if kind=="account_cap_blocker":
                    from front_desk_digest import WAKE_TOKEN
                    message['_front_desk_wake_token']=WAKE_TOKEN
            if kind in {"account_pool_cap_warning","account_pool_meter_problem","account_pool_meter_recovered"}:
                from account_pool_control import NOTICE_TOKEN
                from front_desk_digest import WAKE_TOKEN
                message.update(_pool_notice_token=NOTICE_TOKEN,_pool_notice_metadata=metadata,
                               _pool_notice_kind=kind,_front_desk_wake_token=WAKE_TOKEN)
            if kind in ACCOUNT_NOTICE_KINDS:
                from account_pool_control import NOTICE_TOKEN

                message.update(_pool_notice_token=NOTICE_TOKEN, _pool_notice_metadata=metadata,
                               _pool_notice_kind=kind, _notification_answer_generation=metadata["recipient_generation"])
                if metadata.get("pending_recipient"):
                    from account_notices import recipient_launch_pending

                    pending = await self.store.read_feature(lambda conn: recipient_launch_pending(
                        conn, message["stream_id"], metadata["recipient_generation"],
                    ))
                    if pending:
                        await self.store.fail_outbound_notice(
                            str(row["notice_id"]), owner=self.owner, error="account_notice_recipient_pending",
                            next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                            next_action="wait for the admitted recipient generation to open", count_attempt=False,
                        )
                        return "retry"
                if kind in ACCOUNT_PRIMARY_NOTICE_KINDS:
                    from front_desk_digest import WAKE_TOKEN
                    message["_front_desk_wake_token"] = WAKE_TOKEN
            if kind == NOTICE_KIND_LANE_DIGEST or metadata.get('front_desk_digest'):
                from front_desk_digest import DIGEST_TOKEN
                message['_front_desk_digest_token'] = DIGEST_TOKEN
            if kind == NOTICE_KIND_LANE_DIGEST and metadata.get("report_warnings"):
                from parent_report_notice import check_digest
                message["_thread_work_check"] = partial(check_digest, row)
            if tracking:
                message["_tracking_input_token"] = TRACKING_INPUT_TOKEN
                if metadata.get("goal_tracking"):
                    message["_tracking_goal_notice"] = True
            if kind in {"assignment_gap", "work_item_tracking", "operator_close_children", "agent_stop", "spec_completion_subscription",
                        "thread_delivery", "thread_lead_return", "message_summary_reminder", "thread_review_notice"}:
                from front_desk_digest import WAKE_TOKEN
                message["_front_desk_wake_token"] = WAKE_TOKEN
                message["_notification_answer_generation"] = metadata["root_generation"]
            if kind == "thread_review_notice":
                from thread_review_events import check_input
                message["_thread_work_check"] = partial(check_input, self.thread_ledger, self.owner)
            if kind in self._input_checks:
                message["_thread_work_check"] = self._input_checks[kind]
            if kind in {"dispatch_no_reply", "assistant_filing_deferred"}:
                from front_desk_digest import WAKE_TOKEN
                message["_front_desk_wake_token"] = WAKE_TOKEN
            if kind == HEARTBEAT_SILENCE or kind in FLEET_CHECK_KINDS or kind in (NOTICE_KIND_GUIDANCE_BATCH, "review_due"):
                message["_notification_answer_generation"] = metadata["recipient_generation"]
            if kind in FLEET_CHECK_KINDS or kind in (NOTICE_KIND_GUIDANCE_BATCH, "review_due"):
                from front_desk_digest import WAKE_TOKEN
                message["_front_desk_wake_token"] = WAKE_TOKEN
            if kind == "spawn_delivery_failed" and metadata.get("parent_generation"):
                message["_notification_answer_generation"] = metadata["parent_generation"]
            if status_reminder:
                message["_notification_answer_generation"] = metadata["root_generation"]
                message["_thread_work_check"] = partial(status_reminders.check_input, self.thread_ledger, self.owner)
            # Only a real possible-input receipt makes a retry a readback. An unreserved retry is fenced again.
            if (legacy_card and self.thread_ledger is not None
                    and (first_input or not await self.store.get_tell_delivery(row["tell_id"]))):
                from thread_status_enforcement import legacy_generation, check_legacy_card

                generation = await self.store.read_feature(lambda conn: legacy_generation(
                    conn, self.thread_ledger, row["recipient_stream_id"]))
                if generation:
                    message["_notification_answer_generation"] = generation
                    message["_thread_work_check"] = partial(check_legacy_card, self.thread_ledger, self.owner)
            if kind == "title_nudge" or kind in THREAD_LEAD_PROMPTS:
                message["_notification_answer_generation"] = metadata["recipient_generation"]
            if kind == "title_nudge":
                from thread_chat import check_title_input
                message["_thread_work_check"] = partial(check_title_input, self.owner)
            if kind in THREAD_LEAD_PROMPTS and self.thread_ledger is not None:
                from thread_chat import check_prompt_input
                message["_thread_work_check"] = partial(check_prompt_input, self.thread_ledger, self.owner)
            if kind == "error_alert":
                # Reuse the existing generation-fenced, pre-input proof path.
                message["_notification_answer_generation"] = metadata["root_generation"]
                # The only immediate work-lane alert is a lost lead; it wakes the
                # front desk instead of joining its routine hold.
                if metadata.get("family") == "work_lane.v1" and metadata.get("policy_mode") == "immediate":
                    from front_desk_digest import WAKE_TOKEN
                    message["_front_desk_wake_token"] = WAKE_TOKEN
            if kind in {"owed_due", "assistant_filing_deferred", PROMISE_REFUSAL}:
                message["_notification_answer_generation"] = metadata["generation"]
            if reminder or refusal:
                owner = next((x for x in self.owed if x.composite.config.stream_id == row["source_stream_id"]), None)
                if owner is None:
                    raise ValueError("assistant_owed_unavailable")
                from thread_promise_notices import admission, paste
                message["_promise_admission"] = admission(owner, row, metadata)
                message["_promise_paste"] = partial(paste, self.store)
            if refusal:
                from front_desk_digest import WAKE_TOKEN
                message["_front_desk_wake_token"] = WAKE_TOKEN
            if kind in {"gate_queue", "screen_lease_contended"} and metadata.get("authority_generation"):
                # Desk-addressed: the claim retargets to the current desk first.
                message["_notification_answer_generation"] = metadata["authority_generation"]
            if kind in {NOTICE_KIND_NOTIFICATION_ANSWER, NOTICE_KIND_NOTIFICATION_SNOOZED,
                        NOTICE_KIND_NOTIFICATION_SUPERSEDED}:
                message["_notification_answer_generation"] = metadata["producer_session_generation"]
            if kind in {NOTICE_KIND_ASSISTANT_AUTHORITY_REQUEST, NOTICE_KIND_ASSISTANT_LANE_RULING,
                        NOTICE_KIND_ASSISTANT_LANE_RULING_RESULT}:
                message["_assistant_authority_request_token"] = ASSISTANT_AUTHORITY_REQUEST_TOKEN
                message["_assistant_authority_request_generation"] = metadata["authority_generation"]
                # A lane-ruling request/result wakes its own bound target (the
                # configured lane authority, or the requesting lead for a result),
                # which is NOT pinned to the composite's astra backend seat. The
                # marker lets the ingress policy deliver it to that target instead
                # of rejecting every non-astra authority as a misconfiguration.
                if kind in {NOTICE_KIND_ASSISTANT_LANE_RULING, NOTICE_KIND_ASSISTANT_LANE_RULING_RESULT}:
                    message["_assistant_lane_ruling"] = True
                if kind == NOTICE_KIND_ASSISTANT_LANE_RULING:
                    message["_assistant_lane_ruling_request_id"] = metadata["ruling_request_id"]
                elif kind == NOTICE_KIND_ASSISTANT_LANE_RULING_RESULT and (rid := metadata.get("ruling_request_id")):
                    if role := lane_ruling_overdue_role(str(row["notice_id"]), rid):
                        from assistant_lane_rulings import overdue_recipient_is_current_conn

                        message["_assistant_lane_ruling_overdue_check"] = partial(
                            overdue_recipient_is_current_conn, rid=rid, role=role,
                        )
            from front_desk_digest import ResolvedTiming

            digest = self.front_desk_digest
            ledger = self.thread_ledger
            switched_timing = ledger is not None and ledger.subscriber_timing
            if refusal or kind == "thread_delivery" or (switched_timing and (desk_copy or tracking)):
                # Claimable copies and reminders have already selected immediate.
                message["_thread_desk_timing"] = ResolvedTiming("immediate", tuple(metadata.get("thread_subject", ())))
            elif (digest is not None and switched_timing and not metadata.get("front_desk_digest")
                  and (desk := digest.binding()) and desk[0] == row["recipient_stream_id"]):
                from thread_delivery_cutover import desk_notice_timing

                previous = digest._legacy_disposition(desk[0], message["message"], message, "notice")
                old_timing = {"bypass": "immediate", "hold": "next_wake", "drop": "dropped"}[previous]
                result = await ledger.write(lambda conn: desk_notice_timing(conn, row, metadata, desk, old_timing))
                if result:
                    message["_thread_desk_timing"] = ResolvedTiming(*result)
            deliver_notice = getattr(self.comms, "deliver_outbound_notice", None)
            async with self._lease_renewed(row):
                if callable(deliver_notice):
                    reply = await deliver_notice(
                        message,
                        check_existing=not first_input,
                    )
                else:
                    # Small in-process test transports and older adapters expose
                    # only the established tell seam. Production Comms always has
                    # deliver_outbound_notice, which is where marker scans live.
                    if "_operator_video_owner" in message:
                        raise RuntimeError("video delivery requires receipt reconciliation")
                    reply = await self.comms.tell(message)
        except Exception as exc:  # noqa: BLE001 - durable failure state below
            if desk_copy:
                outcome = await self._attempted_desk_copy(row)
                if outcome is not None:
                    return outcome
            code = str(getattr(exc, "code", "") or "")
            reason = str(exc)[:400]
            if code == "report_attempt_stale":
                return "retry"
            if never_typed(exc):
                await self.store.fail_outbound_notice(
                    row["notice_id"], owner=self._claim_owner(row), error=code, next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="wait until the agent takes input again", count_attempt=False)
                return "retry"
            if job_warning and code in {
                scheduled_job_producer.INPUT_STALE, "unknown_session", "seat_closed_by_account_control",
            }:
                await self.store.fail_outbound_notice(
                    row["notice_id"], owner=self.owner, error=code,
                    next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="recheck the current primary desk", count_attempt=False,
                )
                return "retry"
            if refusal:
                return await self._retry(row, code or "promise_input_pending", "verify current desk and original receipt",
                                         proof_pending=True)
            if operator_attachment and code in {
                "operator_videos_disabled", "operator_video_receiver_unavailable",
            }:
                await self._terminal(row, code, "check the receiver installation before resending")
                return "terminal"
            if operator_attachment and code == "thread_reply_superseded":
                await self._terminal(row, code, "attachment recipient is no longer authorized")
                return "terminal"
            if reminder and code == "assistant_owed_stale":
                await self._terminal(row, code, "select the current handler and revision", failure_code=code)
                return "terminal"
            if desk_copy and code in {"subscription_binding_changed", "unknown_session"}:
                await self.store.fail_outbound_notice(
                    str(row["notice_id"]), owner=self.owner, error=code,
                    next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="recheck current front desk", count_attempt=False,
                )
                return "retry"
            if code=="pool_notice_deferred":
                await self.store.fail_outbound_notice(str(row['notice_id']),owner=self.owner,error=code,
                    next_attempt_at=time.time()+NOTICE_INTERVAL_S,next_action='wait for fresh autonomous evidence',count_attempt=False)
                return "retry"
            if tracking:
                return await self._retry(row, reason, "recheck the item, current front desk and original tell receipt")
            if legacy_card and code == "thread_status_card_exempt":
                # Custody changed between the queue guard and the actual input
                # reservation. Nothing crossed the fence, so preserve the title
                # through the same guard before retiring the card.
                try:
                    decision = await guard(row) if guard else None
                except Exception:
                    decision = None
                if decision and decision.action == "terminal":
                    await self._terminal(row, decision.reason, decision.next_action)
                    return "terminal"
                await self.store.fail_outbound_notice(row["notice_id"], owner=self.owner,
                    error=code, next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="recheck card eligibility", count_attempt=False)
                return "retry"
            if code == "thread_reply_waiting":
                await self.store.fail_outbound_notice(row["notice_id"], owner=self.owner,
                    error=code, next_attempt_at=time.time() + NOTICE_INTERVAL_S,
                    next_action="wait for the transferred dispatch to land", count_attempt=False)
                return "retry"
            if code == "thread_reply_superseded":
                await self._terminal(row, code, "check the current reply duty", failure_code=code)
                return "terminal"
            if kind == "thread_review_notice" and code == STALE_RECIPIENT and row["attempts"] == 1:
                from thread_review_events import OFF_REMINDER

                # A stale recipient can stop staging or settle a zero-attempt
                # reservation as unsent. A retained receipt still fences retry.
                if (metadata.get("review") == OFF_REMINDER and getattr(exc, "extra", {}).get("phase") == "not_started"
                        and await self.store.get_tell_delivery(row["tell_id"]) is None):
                    code = kind + "_stale"
            if (kind in self._input_checks or kind == "thread_review_notice") and code == kind + "_stale":
                await self._terminal(row, code, "no longer due")
                return "terminal"
            if status_reminder and code == status_reminders.STALE:
                await self._terminal(row, code, "retain pending status references")
                return "terminal"
            if kind in THREAD_LEAD_PROMPTS and code == "thread_prompt_stale":
                await self._terminal(row, code, "the prompt no longer applies")
                return "terminal"
            if kind == "title_nudge" and code == "title_nudge_stale":
                await self._terminal(row, code, "the Plus title reminder covers this generation")
                return "terminal"
            if work_notice and code in thread_work_notice.STOPS:
                await self._terminal(row, code, "review the current thread assignment", failure_code=code)
                return "terminal"
            if code in _TERMINAL_CODES:
                await self._terminal(
                    row, reason, "inspect the terminal notice reason and recipient lifecycle",
                    failure_code=code,
                )
                return "terminal"
            return await self._retry(row, reason, "retry after the recorded backoff",
                                     proof_pending=self._pending_digest(row))

        if refusal and (not isinstance(reply, dict) or reply.get("delivery_status") != "delivered"):
            return await self._retry(row, "promise_input_pending", "verify current desk and original receipt",
                                     proof_pending=True)
        if isinstance(reply, dict) and reply.get("assistant_backend_ingress") == "persisted_suppressed":
            await self._terminal(row, "persisted_suppressed", "routine ingress persisted without provider delivery",
                                 disposition={"drop": "dropped", "hold": "next_wake"}.get(
                                     reply.get("front_desk_disposition"), "record_only"))
            return "terminal"
        from account_pool_control import POOL_ERRORS
        if isinstance(reply,dict) and reply.get("error_code") in POOL_ERRORS:
            await self._terminal(row, reply["error_code"], "pool refusal is terminal; inspect current account status",
                                 failure_code=reply["error_code"] if work_notice or metadata.get("promise_revision") else None)
            return "terminal"
        if not (isinstance(reply, dict) and reply.get("delivery_status") == "delivered"):
            proof_pending = (
                isinstance(reply, dict)
                and reply.get("delivery_status") in COMMITTED_PENDING_PROOF_STATUSES
            )
            if desk_copy and proof_pending:
                return await self._attempted_desk_copy(row, proof_pending=True)
            if (
                proof_pending
                and reply.get("proof_state") == "row_missing"
                and self._past_proof_floor(row)
                and not self._pending_digest(row)
                and not tracking
            ):
                await self._terminal(
                    row,
                    "tell_row_missing: no delivery proof row (never persisted or pruned)",
                    "inspect the recipient transcript for the notice marker; resend deliberately only if absent",
                    undeliverable=True,
                )
                return "terminal"
            authoritative_negative = proof_pending and reply.get("proof_state") == "pending"
            return await self._retry(
                row,
                "submission_proof_pending" if proof_pending else "submission_unconfirmed",
                "retry evidence-only recipient readback",
                proof_pending=proof_pending,
                authoritative_negative=authoritative_negative,
            )

        if kind in {NOTICE_KIND_STATUS_CARD, NOTICE_KIND_STATUS_CARD_COMBINED}:
            completed = await self.store.complete_trusted_status_notice(
                str(row["notice_id"]),
                owner=self.owner,
                proof=reply,
            )
            if completed is None:
                return await self._retry(
                    row,
                    "status_notice_proof_binding_failed",
                    "retry evidence-only proof binding for the existing tell id",
                )
            row = completed
        else:
            committed = await self.store.complete_outbound_notice(str(row["notice_id"]), owner=self._claim_owner(row))
            if not committed:
                # A reclaim found the row already completed; its callbacks ran then.
                return "delivered"
            if kind == NOTICE_KIND_LANE_DIGEST and self.front_desk_digest is not None:
                self.front_desk_digest.record_notice(row, "delivered", proof_event_id=reply.get("proof_event_id"))
        callback = self._delivered_callbacks.get(kind)
        if callback is not None:
            await callback(row)
        return "delivered"

    @asynccontextmanager
    async def _lease_renewed(self, row: dict[str, Any]):
        """Keep this owner's claim while a pane step outlives the lease."""
        lease_s = max(0.1, float(self.config.lease_s))
        owner = self._claim_owner(row)

        async def renew() -> None:
            try:
                while True:
                    await asyncio.sleep(lease_s / 3)
                    if await self.store.claim_outbound_notice(
                            str(row["notice_id"]), owner=owner, lease_s=lease_s, renew=True) is None:
                        return
            except (sqlite3.Error, TimeoutError):
                # The pane step continues; a lost renewal only reopens the reclaim race.
                log.warning("outbound notice lease renewal failed notice=%s", row["notice_id"], exc_info=True)

        task = asyncio.create_task(renew())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _attempted_desk_copy(self, row, *, proof_pending=False):
        """Once attempted, enter only original-generation evidence reconciliation."""
        from digest_delivery_proof import managed_claim_receipt, managed_envelope, reconcile
        from sessions import VerbError

        async def receipt():
            return await self.store.read_feature(lambda conn: managed_claim_receipt(conn, row, self.owner))

        async def promote(previous):
            result = await self.comms.reconcile_notification_answer(
                row["tell_id"], row["recipient_stream_id"], meta["root_generation"],
            )
            if result is not None and result["reply"]["delivery_status"] == "delivered":
                _, current = await receipt()
                if current is not None and current[:2] == previous[:2]:
                    return current
            return None

        try:
            owned, saved = await receipt()
            if not owned:
                return "retry"
            if saved is None and not proof_pending and row.get("last_error") != "submission_proof_pending":
                return None
            meta = json.loads(row["metadata"])
            retry_at = self._retry_at(min(row["attempts"], self.config.max_attempts - 1))
            settle = partial(reconcile, self.store, row["notice_id"], self.owner,
                             max_attempts=self.config.max_attempts, managed_claim=row, retry_at=retry_at)
            if self.comms is not None and managed_envelope(row, meta, saved)[1] == "prepared":
                promoted = await promote(saved)
                if promoted is not None:
                    outcome = await settle(receipt=promoted, positive_only=True)
                else:
                    outcome = await settle(receipt=saved)
                    if outcome["state"] == "proven" and (promoted := await promote(saved)) is not None:
                        outcome = await settle(receipt=promoted, positive_only=True)
            else:
                outcome = await settle(receipt=saved)
        except (sqlite3.Error, TimeoutError, VerbError):
            log.warning("managed desk notice evidence read failed notice=%s", row["notice_id"], exc_info=True)
            return "retry"

        state = outcome["state"]
        if state == "delivered":
            callback = self._delivered_callbacks.get(row["kind"])
            if callback is not None:
                await callback(row)
        return state if state in {"delivered", "terminal"} else "retry"

    @staticmethod
    def _retry_at(attempts):
        delay = min(NOTICE_BACKOFF_MAX_S, NOTICE_BACKOFF_BASE_S * (2 ** max(0, attempts - 1)))
        return time.time() + delay

    async def _retry(
        self, row: dict[str, Any], error: str, next_action: str, *, proof_pending: bool = False,
        authoritative_negative: bool = False, digest_readback: bool = True,
    ) -> str:
        attempts = max(1, int(row.get("attempts") or 1))
        # Proof-bound outcomes (digest readback, the answer bound, a closed
        # recipient) run first; still-unknown proof then settles as unproved.
        settle_due = proof_pending and self._past_settle_deadline(row)
        from work_item_tracking import resolved_notice

        metadata = row.get("metadata") or {}
        metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
        if proof_pending and (row.get("kind") == PROMISE_REFUSAL
                              or row.get("kind") == "owed_due" and metadata.get("promise_revision")):
            # A receipt may arrive after the normal proof deadline. Keep
            # reconciling the same tell, never create a new physical input.
            settle_due = False
            attempts = min(attempts, 6)
        elif row.get("kind") == "work_item_tracking" or resolved_notice(row, metadata):
            # Keep one intent through an extended outage. The generation-fenced
            # transport checks existing proof before any input.
            attempts = min(attempts, 6)
        elif attempts >= self.config.max_attempts:
            if (digest_readback and row.get('kind') == NOTICE_KIND_LANE_DIGEST and proof_pending
                    and self._past_proof_floor(row)):
                from digest_delivery_proof import reconcile
                outcome = await reconcile(self.store, str(row['notice_id']), self.owner,
                                          max_attempts=self.config.max_attempts)
                if outcome['state'] == 'terminal':
                    if self.front_desk_digest is not None:
                        self.front_desk_digest.record_notice(row, "failure", failure_detail="delivery")
                    return 'terminal'
                if outcome['state'] == 'proven':
                    promoted = await self.store.promote_tell_delivery(
                        outcome['tell_id'], outcome['digest'], proof=outcome['proof'])
                    if promoted is not None:
                        completed = await self.store.complete_outbound_notice(
                            str(row['notice_id']), owner=self.owner)
                        if completed:
                            if self.front_desk_digest is not None:
                                self.front_desk_digest.record_notice(
                                    row, "delivered", proof_event_id=outcome['proof'].get('proof_event_id'))
                            callback = self._delivered_callbacks.get(str(row['kind']))
                            if callback is not None:
                                await callback(row)
                            return 'delivered'
                    outcome = {'state': 'unknown', 'reason': 'positive_proof_fence_changed'}
                error = 'absence_readback_unknown:' + outcome['reason']
                next_action = 'retry complete original-generation digest readback; never resend'
            if str(row.get("kind")) == NOTICE_KIND_NOTIFICATION_ANSWER:
                await self._terminal(row, "unconfirmed_after_bound",
                                     "inspect the original producer transcript; reconcile this intent, do not resend")
                return "terminal"
            if proof_pending and not (
                authoritative_negative and await self._terminal_proof_negative(row)
            ):
                if settle_due:
                    return await self._settle_unproved(row)
                attempts = self.config.max_attempts - 1
            else:
                await self._terminal(
                    row,
                    "retry_budget_exhausted: " + error,
                    "inspect transport and replay deliberately", undeliverable=True,
                )
                return "terminal"
        if settle_due and not (digest_readback and row.get("kind") == NOTICE_KIND_LANE_DIGEST):
            # A digest settles only after its original-generation readback at the bound.
            return await self._settle_unproved(row)
        await self.store.fail_outbound_notice(
            str(row["notice_id"]),
            owner=self._claim_owner(row),
            error=error,
            next_attempt_at=self._retry_at(attempts),
            next_action=next_action,
        )
        return "retry"

    @staticmethod
    def _pending_digest(row: dict[str, Any]) -> bool:
        return (row.get('kind') == NOTICE_KIND_LANE_DIGEST and str(row.get('last_error') or '').startswith(
            ('submission_proof_pending', 'absence_readback_unknown:')))

    @staticmethod
    def _past_proof_floor(row: dict[str, Any]) -> bool:
        created = _epoch_from_iso(row.get("created_at"))
        return created is not None and time.time() - created >= PROOF_TERMINAL_BOUND_S

    async def _settle_unproved(self, row: dict[str, Any]) -> str:
        if await self._terminal(
            row, f"unproved_after_deadline: no submission proof within {int(PROOF_SETTLE_S)}s",
            "inspect the recipient transcript for the notice marker; never resend automatically",
            undeliverable=True,
        ):
            return "terminal"
        # Proof won the race; the next evidence-only claim completes it as delivered.
        await self.store.fail_outbound_notice(
            str(row["notice_id"]), owner=self._claim_owner(row), error="submission_proof_pending",
            next_attempt_at=time.time(), next_action="complete from the committed proof; never resend",
        )
        return "retry"

    @staticmethod
    def _past_settle_deadline(row: dict[str, Any]) -> bool:
        created = _epoch_from_iso(row.get("created_at"))
        return created is not None and time.time() - created >= PROOF_SETTLE_S

    async def _terminal_proof_negative(self, row: dict[str, Any]) -> bool:
        """A missing event is terminal only after time and lifecycle evidence."""
        if not self._past_proof_floor(row):
            return False
        stream_id = str(row.get("recipient_stream_id") or "")
        host, sep, name = stream_id.partition(":")
        if not sep or not host or not name:
            return False
        recipient = await self.store.fetch_session(host, name)
        return isinstance(recipient, dict) and str(recipient.get("status") or "") == "closed"

    async def _terminal(self, row: dict[str, Any], reason: str, next_action: str,
                        *, disposition: str | None = None, undeliverable: bool = False,
                        failure_code: str | None = None) -> bool:
        committed = await self.store.terminal_outbound_notice(
            str(row["notice_id"]),
            owner=self._claim_owner(row),
            reason=reason or "terminal outbound notice failure",
            next_action=next_action or "inspect the outbound notice row",
            undeliverable=undeliverable,
            delivery_disposition={"hold": "next_wake", "drop": "dropped"}.get(disposition, disposition),
            terminal_transport_code=failure_code,
            **({"expected_attempt": row["attempts"]} if row.get("kind") == "owed_due" else {}),
        )
        if (committed and undeliverable and row.get('kind') == NOTICE_KIND_LANE_DIGEST
                and self.front_desk_digest is not None):
            self.front_desk_digest.record_notice(row, "failure", failure_detail="delivery")
        if committed and self.front_desk_digest is not None and disposition in {"hold", "drop"}:
            feature = self.front_desk_digest
            fact = feature.delivery(str(row["recipient_stream_id"]), {
                "_outbound_notice_id": row["notice_id"], "_outbound_notice_kind": row["kind"],
            }, "notice", row["tell_id"])
            feature.record(fact, disposition, timing="next_wake" if disposition == "hold" else "dropped")
        callback = self._terminal_callbacks.get(str(row.get("kind") or ""))
        if committed and callback is not None:
            # A losing writer (lease lost to a reclaim) fires nothing.
            try:
                await callback(row, reason, next_action)
            except Exception:  # noqa: BLE001 - terminal state is already durable
                log.exception("outbound notice terminal callback failed notice=%s", row.get("notice_id"))
        return bool(committed)

    async def settle_expired_receipts(self) -> list[str]:
        """One bounded pass over standalone receipts past the settle deadline.

        Each family resumes after the last row it read, so rows the writer
        refuses cannot hold the page, and a full page of one family leaves
        half the budget to the other."""
        from store import expired_send_candidates, expired_tell_candidates

        cutoff = time.time() - PROOF_SETTLE_S
        cursor = dict(self._receipt_cursor)
        read = await self.store.read_feature(lambda conn: {
            "tell": expired_tell_candidates(conn, cutoff, NOTICE_MAX_PER_PASS, cursor["tell"]),
            "send": expired_send_candidates(conn, _iso_from_epoch(cutoff), NOTICE_MAX_PER_PASS, cursor["send"])})
        tells = read["tell"][:NOTICE_MAX_PER_PASS - min(len(read["send"]), NOTICE_MAX_PER_PASS // 2)]
        sends = read["send"][:NOTICE_MAX_PER_PASS - len(tells)]
        for family, page in (("tell", tells), ("send", sends)):
            more = len(read[family]) == NOTICE_MAX_PER_PASS or len(page) < len(read[family])
            self._receipt_cursor[family] = page[-1][0] if more else 0
        settled = []
        # Each writer re-checks eligibility; a proof that committed first wins.
        for _rowid, tell_id, digest in tells:
            if await self.store.promote_tell_delivery(tell_id, digest, settle_unproved_before=cutoff):
                settled.append(tell_id)
                log.warning("standalone tell receipt settled unproved_after_deadline tell=%s", tell_id)
        for _rowid, target, request in sends:
            if await self.store.reconcile_send_receipt(target, request, settle_unproved_before=cutoff):
                settled.append(f"send:{target}:{request}")
                log.warning("standalone send receipt settled unproved_after_deadline to=%s request=%s",
                            target, request)
        return settled

    async def run_forever(self) -> None:
        """Restart sweep plus bounded periodic retry loop."""
        try:
            await self._sweep()
        finally:
            tasks = list(self._file_tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # A task cancelled before its first step never ran its finally.
            for notice_id in self._file_tasks:
                await self._release_copy(notice_id)
            self._file_tasks.clear()
            self._copy_hosts.clear()

    async def _sweep(self):
        failures = 0
        delay = NOTICE_FIRST_DELAY_S
        while True:
            try:
                if delay:
                    if self.front_desk_digest is not None and failures == 0:
                        await self.front_desk_digest.signal.wait(delay)
                    else:
                        await asyncio.sleep(delay)
                await self.drain_once()
                try:
                    await self.settle_expired_receipts()
                except Exception:  # noqa: BLE001 - a failed receipt pass must not slow notice retries
                    log.exception("standalone receipt settlement pass failed")
                failures = 0
                delay = NOTICE_INTERVAL_S
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad pass must not kill retries
                failures += 1
                delay = min(
                    NOTICE_BACKOFF_MAX_S,
                    NOTICE_BACKOFF_BASE_S * (2 ** min(failures - 1, 1023)),
                )
                log.exception("outbound notice sweep failed; retrying in %.1fs", delay)


_reconciler_log = logging.getLogger("chat_streamd_v2.reconciler")


async def reconciler_dead_session_notice(reconciler, row: dict[str, Any], episode: dict[str, Any], reason: str) -> None:
    """Alert, notify, or tell the parent that a reconciled session's pane is confirmed dead."""
    episode_id = str(
        episode.get("episode_id")
        or f"reconciler:c1:{row['host']}:{row['session_name']}:{episode.get('episode_start_ts')}"
    )
    payload = {
        "episode_id": episode_id,
        "class": "row_open_session_dead",
        "stream_id": f"{row['host']}:{row['session_name']}",
        "host": row.get("host"),
        "visibility": row.get("visibility"),
        "suspected_cause": reason or "dead_pane",
        "survivors": None,
        "next_action": "inspect the peer and resume or respawn the session",
    }
    surface_allowed = (
        str(row.get("visibility") or "default") == "default"
        and not row.get("parent_stream_id")
    )
    if reconciler.alerts is not None and surface_allowed:
        await reconciler.alerts.record("reconciler_session_dead", **payload)
    if reconciler.notify is not None and surface_allowed:
        try:
            await reconciler.notify.notification({
                "type": "notification.create",
                "producer": "session_reconciler",
                "dedup_key": payload["episode_id"],
                "severity": "warning",
                "title": "Session pane is gone",
                "body": (
                    f"{payload['stream_id']} on {payload['host']} was confirmed dead after "
                    f"{reconciler.cfg.threshold_checks} consecutive observations."
                ),
                "actions": [],
            })
        except Exception:  # noqa: BLE001 - surfacing never blocks cleanup
            _reconciler_log.exception("reconciler notification failed stream=%s", payload["stream_id"])
    if not surface_allowed and row.get("parent_stream_id"):
        if await reconciler._has_authorized_terminal_report(row):
            _reconciler_log.info("reconciler child terminal report owns close stream=%s", payload["stream_id"])
            return
        notice_id = str(payload["episode_id"])
        try:
            await reconciler.outbound.enqueue(
                kind=NOTICE_KIND_RECONCILER,
                dedupe_key=f"reconciler:{notice_id}",
                recipient_stream_id=str(row["parent_stream_id"]),
                tell_id=notice_id,
                body=(
                    f"Child session {payload['stream_id']} was confirmed dead by the reconciler; "
                    "inspect or respawn it."
                ),
                source_stream_id=str(payload["stream_id"]),
                episode_id=notice_id,
                metadata={"class": payload["class"], "reason": reason},
            )
            await reconciler.outbound.deliver_now(notice_id)
        except Exception:  # noqa: BLE001 - the durable row is the retry boundary
            _reconciler_log.exception("reconciler parent notice queue failed stream=%s", payload["stream_id"])


async def reconciler_survivor_notice(reconciler, sid: str, survivors: list[dict[str, Any]], exhausted: bool) -> None:
    """Alert, notify, or tell the parent that a closed session still has survivor processes."""
    row = await reconciler.store.fetch_session(*sid.split(":", 1)) if ":" in sid else None
    if not row:
        return
    if row.get("parent_stream_id"):
        notice_id = f"reconciler:c2:{sid}"
        try:
            await reconciler.outbound.enqueue(
                kind=NOTICE_KIND_RECONCILER,
                dedupe_key=f"reconciler:{notice_id}",
                recipient_stream_id=str(row["parent_stream_id"]),
                tell_id=notice_id,
                body=f"Child session {sid} still has survivor processes after close.",
                source_stream_id=sid,
                episode_id=notice_id,
                metadata={"class": "row_closed_tree_alive", "exhausted": exhausted},
            )
            await reconciler.outbound.deliver_now(notice_id)
        except Exception:  # noqa: BLE001 - the durable row is the retry boundary
            _reconciler_log.exception("reconciler parent survivor notice queue failed stream=%s", sid)
        return
    if str(row.get("visibility") or "default") != "default":
        return
    payload = {
        "episode_id": f"reconciler:c2:{sid}",
        "class": "row_closed_tree_alive",
        "stream_id": sid,
        "host": row.get("host"),
        "visibility": row.get("visibility"),
        "suspected_cause": "closed_session_survivors",
        "survivors": survivors,
        "next_action": "inspect the session-reap ledger and survivor processes",
    }
    if reconciler.alerts is not None:
        reconciler.alerts.emit("reconciler_session_survivors", **payload)
    if reconciler.notify is not None and exhausted:
        try:
            await reconciler.notify.notification({
                "type": "notification.create", "producer": "session_reconciler",
                "dedup_key": payload["episode_id"], "severity": "warning",
                "title": "Closed session still has survivor processes",
                "body": f"{sid} still has survivor processes after bounded reap attempts.",
                "actions": [],
            })
        except Exception:  # noqa: BLE001
            _reconciler_log.exception("reconciler survivor notification failed stream=%s", sid)
