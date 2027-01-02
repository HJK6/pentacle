"""Named Store call timing: slow-call lines, an hourly top list and a daily alert.

`Store.submit` captures the operation and caller at admission. The worker
hands them and its existing timestamps to `StoreCallDiag.record` after the
call's outcome is captured. Lines and alerts carry safe names and numbers only:
never a repr, argument, payload, id or credential. Capture failures fall back
to safe labels; worker instrumentation failures are counted and dropped.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import math
import time
from contextlib import contextmanager
import logging
import re
import sys

from send_timing import send_counter

log = logging.getLogger("chat_streamd_v2.store")

#: Execution above this writes one `store_call_slow` line.
SLOW_LINE_S = 0.25
#: Execution above this raises `store_call_slow`, once per operation per UTC day.
ALERT_S = 2.0
SUMMARY_INTERVAL_S = 3600.0
TOP_N = 5
UNGROUPED_TOP_N = 10
WIRE_HISTORY_PAGE = "Store.fetch_wire_history_page"
HISTORY_PHASE_KEYS = frozenset(("thread_cpu", "process_cpu", "lifecycle", "rows", "lookup",
                                "projection_inclusive", "delivery_rebuild"))
EPISODE_CALLBACK = "WorkLaneEpisodesStoreMixin.reconcile_work_lane_episodes.locals.evaluate"
# These are fixed, aggregate wall times. Lane-row and observation fetch include
# SQLite iteration and Python row/JSON work; they are nested within lane_rows.
# Item and goal tracking include their own SQL and Python work. The callback's
# existing execution_ms remains the outer bound, including unmeasured phases.
# Observation query times cover the first query only. Sample fetch/decode times
# cover at most the first 64 streamed rows; counts are emitted separately.
EPISODE_PHASE_KEYS = frozenset(("begin_wait", "lane_rows_inclusive", "lane_query_fetch", "observation_fetch_decode",
                                "lane_observation_query", "lane_observation_sample_fetch", "lane_observation_sample_decode",
                                "tracking_observation_query", "tracking_observation_sample_fetch", "tracking_observation_sample_decode",
                                "item_tracking_inclusive", "goal_tracking_inclusive"))


@contextmanager
def episode_phase(phases, name):
    """Bounded diagnostic clocks; missing timing must never alter Store work."""
    if phases is None:
        yield
        return
    try:
        started = time.monotonic()
    except Exception:
        started = None
    try:
        yield
    finally:
        if started is not None:
            try:
                phases[name] = phases.get(name, 0.0) + max(0.0, (time.monotonic() - started) * 1000.0)
            except Exception:
                pass


def sampled_observation_rows(cursor, phases, prefix, decoder=None):
    """Time at most the first 64 rows without fetching or decoding ahead.

    The sample is a prefix, not a population estimate. After it, the cursor
    continues one row at a time without diagnostic clocks.
    """
    decoder = json.loads if decoder is None else decoder
    count_key = "_" + prefix + "_sample_rows"
    iterator = iter(cursor)
    if phases is not None:
        while phases.get(count_key, 0) < 64:
            try:
                with episode_phase(phases, prefix + "_observation_sample_fetch"):
                    row = next(iterator)
            except StopIteration:
                return
            with episode_phase(phases, prefix + "_observation_sample_decode"):
                record = decoder(row[1])
            phases[count_key] = phases.get(count_key, 0) + 1
            yield row, record
    for row in iterator:
        yield row, decoder(row[1])


def _safe_episode_samples(name, phases):
    if name != EPISODE_CALLBACK or not isinstance(phases, dict):
        return {}
    try:
        return {key: phases["_" + key + "_sample_rows"] for key in ("lane", "tracking")
                if type(phases.get("_" + key + "_sample_rows")) is int
                and 0 < phases["_" + key + "_sample_rows"] <= 64}
    except Exception:
        return {}


def history_sample(worker, name, fn):
    if worker == "history" and name == WIRE_HISTORY_PAGE:
        try:
            phases = getattr(fn, "_history_phase_ms", None)
            if type(phases) is dict:
                return phases
        except Exception:
            pass
    return None


def history_cpu(phases, *, start):
    # No CPU clocks for unrelated calls. One missing clock must not lose the other.
    for key, clock in (("thread_cpu", "thread_time"), ("process_cpu", "process_time")):
        try:
            now = getattr(time, clock)()
            phases[key] = now if start else (now - phases[key]) * 1000
        except Exception:
            phases.pop(key, None)


def _safe_phases(phases, keys):
    if not isinstance(phases, dict):
        return {}
    try:
        return {key: round(value, 3) for key, value in phases.items()
                if key in keys and type(value) in (int, float)
                and 0 <= value <= 86400000 and math.isfinite(value)}
    except Exception:
        return {}


def episode_phases_for(name, fn):
    if name != EPISODE_CALLBACK:
        return None
    try:
        return getattr(fn, "_episode_phase_ms", None)
    except Exception:
        return None


GROUPS = (
    ("lane_reads", ("_WorkLanesStoreMixin.get_work_lane", "_WorkLanesStoreMixin.work_lane_snapshot",
                    "_WorkLanesStoreMixin.work_item_seats", "WorkLanesInventory.feed")),
    ("rulings_loop", ("AssistantLaneRulings.",)),
    ("advisor_checks", ("AdvisorSessions.",)),
    ("alert_notice_reads", ("ErrorAlerts.notice_rows",)),
    ("alert_snapshot", ("ErrorAlerts.advisory_snapshot",)),
    ("consent_timers", ("Store.consent_expire", "Store.consent_push_due")),
    ("queued_send_now", ("QueuedSendNow.",)),
    ("lane_episodes", ("WorkLaneEpisodesStoreMixin.",)),
    ("closed_awaiters", ("Store.resolve_closed_awaiters",)),
    ("history_pages", ("Store.fetch_session_event_page",)),
    ("wire_history_pages", (WIRE_HISTORY_PAGE,)),
    ("proof_reads", ("Store.fetch_session_event_tail_for_proof",)),
    ("routing_positions", ("RoutingIntegrity._advance_locked",)),
)
#: Reported apart from `groups`, so `feature_total` keeps its earlier sum.
FEATURE_GROUPS = (
    ("model_routing", ("ModelRoutingHooks.",)),
    ("thread_ledger", ("ThreadLedger",)),
    ("home_profiles", ("home_profile.locals.", "home_dashboard_visibility.locals.")),
    ("start_threads", ("StartThreads.",)),
    ("desk_heartbeat", ("DeskHeartbeat.",)),
    ("codex_guard", ("CodexGuard.",)),
    ("retro_guidance", ("RetroGuidance.",)),
    ("mirror_lookup", ("Store.assistant_mirror_event",)),
    ("lane_lifecycle", ("_WorkLanesStoreMixin.reconcile_lane_lifecycle",)),
    ("watch_wake", ("_WatchWakeStoreMixin.evaluate_watch_wake", "_WatchWakeStoreMixin.missed_wake_alarm",
                    "_WatchWakeStoreMixin.wakes_due.")),
    ("window_schedule", ("WindowSchedule.run_forever.locals.due", "WindowSchedule.materialise_due_recurring.locals.due")),
    ("owed_items", ("OwedItems.tick",)),
    ("thread_promise_notices", ("thread_promise_notices.",)),
    ("external_work", ("_ExternalWorkStoreMixin._external_work_txn",)),
    ("front_desk_digest", ("FrontDeskDigest.tick",)),
    ("outbound_finisher", ("VoiceOperationsStoreMixin.outbound_rows",)),
    ("voice_reconcile", ("VoiceOperationsStoreMixin.voice_list", "VoiceOperationsStoreMixin.voice_projected",
                         "VoiceOperationsStoreMixin.voice_prune")),
    ("capacity_retry", ("CapacityRetry.tick",)),
    ("work_index_sweep", ("WorkIndexStoreMixin.reconcile_work_observations.locals.writer_barrier",)),
    ("nudge_history_tail", ("NudgeJob.event_tail",)),
    ("nudge_states", ("Store.nudge_states",)),
    ("usage_provenance", ("UsageStoreMixin.usage_provenance_summary",)),
    ("usage_accounting", ("UsageStoreMixin.record_usage_checked",)),
    ("session_lineage", ("Store.list_session_lineage",)),
    ("composite_activity", ("_RoutingStoreMixin.assistant_composite_activity_summary",)),
    ("direct_queued_delivery", ("AssistantComposite.reconcile_direct_delivery.",)),
    ("desk_child_transfer", ("Store._children_for_desk_transfer.",)),
    ("overdue_reminders", ("AssistantLaneRulings._overdue_unchanged.",)),
    ("work_projects", ("WorkProjects.",)),
    ("commissioner_capacity", ("CommissionerCapacity.",)),
    ("question_guard", ("QuestionGuard.",)),
    ("close_waiting", ("CloseWaiting.",)),
    ("chat_videos", ("ChatVideos.",)),
)
_GROUPED = tuple(prefix for _, prefixes in GROUPS + FEATURE_GROUPS for prefix in prefixes)
#: The chat core (see FEATURE-RULES.md). A call from any other module that matches
#: no group counts in the hourly `feature_ungrouped` bucket.
CORE_MODULES = frozenset((
    "server comms tmux_transport boot_ready hosts machines store store_specs session_summary "
    "submission_events receipt_proof tell_proof native_input_lookup retention message_envelopes "
    "send_metadata send_timing blobs store_attachments attachment_locks chat_attachment_types "
    "sessions spawnctl spawn_creation handoff launch reconciler session_names prockill ingest event_push "
    "chat_recovery ingest_checkpoint store_ingest_checkpoint claude_jsonl_norm codex_rollout_norm "
    "cursor_stream_norm gemini_jsonl_norm provider_wrappers cursor_admission cursor_receipts "
    "cursor_repl daemon_identity loop_watchdog shutdown_budget store_call_diag v2_runtime "
    "commit_wake queue_map").split())
NAME_MAX = 96
UNNAMED = "unnamed"
UNKNOWN = "unknown"
CALLER_FRAME_LIMIT = 12
_UNSAFE = re.compile(r"[^A-Za-z0-9._:-]")

#: True inside the alert task: Store calls admitted under it never alert.
alert_path: ContextVar[bool] = ContextVar("store_call_alert_path", default=False)


def call_name(fn) -> str:
    """The callable's static qualname, reduced to safe characters and bounded."""
    qualname = getattr(fn, "__qualname__", None)
    if not isinstance(qualname, str):
        return UNNAMED
    return _UNSAFE.sub("", qualname)[:NAME_MAX] or UNNAMED


def admit(fn) -> tuple[str, bool]:
    """Name and alert-path flag for a call at admission; naming never fails it."""
    try:
        name = call_name(fn)
    except Exception:
        name = UNNAMED
    return name, alert_path.get()


def capture_caller(store_classes: frozenset[str]) -> str:
    """Capture a safe outside caller; never retain the frame."""
    try:
        frame = sys._getframe(1)
        for depth in range(CALLER_FRAME_LIMIT):
            if frame is None:
                break
            code = frame.f_code
            module = frame.f_globals.get("__name__")
            qualname = code.co_qualname
            if (qualname.partition(".")[0] in store_classes and "." in qualname
                    or module == __name__
                    or module == "asyncio"
                    or isinstance(module, str) and module.startswith("asyncio.")):
                if depth == CALLER_FRAME_LIMIT - 1:
                    break
                frame = frame.f_back
                continue
            if not isinstance(module, str) or not module:
                return UNKNOWN
            return _UNSAFE.sub("", f"{module}.{qualname}")[:NAME_MAX] or UNKNOWN
    except Exception:
        pass
    return UNKNOWN


def _utc_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class StoreCallDiag:
    """Totals and alert state touched only by the Store worker thread."""

    def __init__(self, *, today=_utc_day, summary_label="store_call_top", flush_send=True,
                 worker="writer", window_origin=None) -> None:
        #: async callable(name, day), once per name and UTC day; main attaches it.
        self.on_slow_call = None
        self.failures = 0
        self._today = today
        self._summary_label = summary_label
        self._flush_send = flush_send
        self.worker = worker
        self.expired = 0
        self._queue_wait = self._queue_max = 0.0
        #: Most reads waiting at once in this window; set by the reader thread at dequeue.
        self.queue_depth_max = 0
        #: Feature-read timeouts since start, [queued, running]; callers add under the Store's reader lock.
        self.timeouts = [0, 0]
        self.timeouts_reported = (0, 0)
        self._ungrouped = [0, 0.0]
        #: Per-callable totals behind `_ungrouped`, reset with it each window.
        self._ungrouped_names: dict[str, list] = {}
        self._window_origin: float | None = window_origin
        self._totals: dict[str, list] = {}
        #: Cumulative (calls, queue_s, execution_s) per operation, never reset.
        #: Values are replaced, not mutated, so a copy from another thread is consistent.
        self.ops: dict[str, tuple[int, float, float]] = {}
        self._window_start: float | None = None
        self._alert_day: str | None = None
        self._alerted: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    def record(self, name: str, quiet: bool, loop, queued: float, started: float, finished: float,
               caller: str = UNKNOWN, episode_phases=None, history_phases=None) -> None:
        try:
            if self._window_start is None:
                if self._window_origin is None:
                    self._window_origin = finished
                self._window_start = self._window_boundary(finished)
            elif finished - self._window_start >= SUMMARY_INTERVAL_S:
                self._summarize(finished)
                if self._flush_send and loop is not None:
                    loop.call_soon_threadsafe(send_counter.flush, finished)
            execution = max(0.0, finished - started)
            queue_wait = max(0.0, started - queued)
            if self.worker != "writer":
                self._queue_wait += queue_wait
                self._queue_max = max(self._queue_max, queue_wait)
            if (caller != UNKNOWN and caller.partition(".")[0] not in CORE_MODULES
                    and not name.startswith(_GROUPED)):
                self._ungrouped[0] += 1
                self._ungrouped[1] += execution
                named = self._ungrouped_names.setdefault(name, [0, 0.0])
                named[0] += 1
                named[1] += execution
            totals = self._totals.setdefault(name, [0, 0.0])
            totals[0] += 1
            totals[1] += execution
            calls, queued_s, executed_s = self.ops.get(name, (0, 0.0, 0.0))
            self.ops[name] = (calls + 1, queued_s + queue_wait, executed_s + execution)
            if execution > SLOW_LINE_S:
                line = {"name": name, "caller": caller, "queue_ms": round(queue_wait * 1000, 3),
                        "execution_ms": round(execution * 1000, 3), "worker": self.worker}
                if name == EPISODE_CALLBACK:
                    phases = _safe_phases(episode_phases, EPISODE_PHASE_KEYS)
                    if phases:
                        line["episode_phase_ms"] = phases
                if self.worker == "history" and name == WIRE_HISTORY_PAGE:
                    phases = _safe_phases(history_phases, HISTORY_PHASE_KEYS)
                    if phases:
                        line["history_phase_ms"] = phases
                samples = _safe_episode_samples(name, episode_phases)
                if samples:
                    line["episode_sample_rows"] = samples
                log.info("store_call_slow %s", json.dumps(line, separators=(",", ":")))
                if execution > ALERT_S and not quiet:
                    self._hand_off(name, loop)
        except Exception:
            self.failures += 1

    def _window_boundary(self, now):
        if SUMMARY_INTERVAL_S:
            return now - (now - self._window_origin) % SUMMARY_INTERVAL_S
        return now

    def _summarize(self, now: float) -> None:
        top = sorted(self._totals.items(), key=lambda item: item[1][1], reverse=True)[:TOP_N]
        ungrouped_top = sorted(self._ungrouped_names.items(), key=lambda item: item[1][1], reverse=True)[:UNGROUPED_TOP_N]
        groups = {}
        for group, prefixes in GROUPS + FEATURE_GROUPS:
            matching = [totals for name, totals in self._totals.items() if name.startswith(prefixes)]
            groups[group] = {"calls": sum(t[0] for t in matching),
                             "execution_ms": round(sum(t[1] for t in matching) * 1000, 3)}
        feature_groups = {group: groups.pop(group) for group, _ in FEATURE_GROUPS}
        timeouts = tuple(self.timeouts)
        queued, running = (total - reported for total, reported in zip(timeouts, self.timeouts_reported))
        log.info(self._summary_label + " %s", json.dumps(
            {"window_s": round(now - self._window_start, 3),
             "top": [{"name": name, "calls": calls, "execution_ms": round(total * 1000, 3)}
                     for name, (calls, total) in top],
             "groups": groups,
             "feature_groups": feature_groups,
             "feature_total": {key: round(sum(value[key] for group, value in groups.items()
                                               if group not in {"history_pages", "wire_history_pages", "proof_reads"}), 3) for key in ("calls", "execution_ms")},
             "feature_ungrouped": {"calls": self._ungrouped[0], "execution_ms": round(self._ungrouped[1] * 1000, 3)},
             "feature_ungrouped_top": [{"name": name, "calls": calls, "execution_ms": round(total * 1000, 3)}
                                       for name, (calls, total) in ungrouped_top],
             "all_calls": {"calls": sum(t[0] for t in self._totals.values()),
                           "execution_ms": round(sum(t[1] for t in self._totals.values()) * 1000, 3)},
             "instrumentation_failures": self.failures, "worker": self.worker, "expired": self.expired,
             **({"queue_ms": round(self._queue_wait * 1000, 3), "queue_max_ms": round(self._queue_max * 1000, 3)}
                if self.worker != "writer" else {}),
             **({"queue_depth_max": self.queue_depth_max} if self.worker in ("feature", "slow", "filing", "operator") else {}),
             **({"timeouts": {"queued": queued, "running": running}}
                if self.worker in ("feature", "slow", "history", "filing", "operator") else {})},
            separators=(",", ":")))
        self._totals, self._window_start = {}, self._window_boundary(now)
        self.expired, self._queue_wait, self._queue_max, self._ungrouped = 0, 0.0, 0.0, [0, 0.0]
        self._ungrouped_names = {}
        self.queue_depth_max = 0
        self.timeouts_reported = timeouts

    def _hand_off(self, name: str, loop) -> None:
        # Schedule only; the worker never waits on, re-enters or networks for the alert.
        if self.on_slow_call is None:
            return
        day = self._today()
        if day != self._alert_day:
            self._alert_day, self._alerted = day, set()
        if name in self._alerted:
            return
        self._alerted.add(name)
        loop.call_soon_threadsafe(self._start_alert, name, day)

    def _start_alert(self, name: str, day: str) -> None:
        try:
            task = asyncio.get_running_loop().create_task(self._alert(name, day))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        except Exception:
            self.failures += 1

    async def _alert(self, name: str, day: str) -> None:
        alert_path.set(True)
        try:
            await self.on_slow_call(name, day)
        except Exception:
            self.failures += 1
            log.warning("store_call_alert_failed name=%s", name)
