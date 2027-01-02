"""main.py — wiring, config, startup order.

Contract (v2_design.md module table):
  owns: wiring, config, startup order.
  notes: port binds **first**; all init after the accept-loop is live.

Startup order is the whole point of this file (spec constraint 1, and the
port-bind-after-reconcile wedge root cause):

    bind() -> serve hello/snapshot -> THEN start background tasks

Nothing that scans, reconciles, probes hosts, or opens a large DB may run
before `Server.bind()` returns. B10 restart survival (v2_design.md): shutdown
never touches panes; startup re-adopts live panes by stream id from persisted
pane state (implemented with `sessions.py`, not yet in the skeleton).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
import uuid

import socket
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from module_paths import install as install_module_paths
install_module_paths()

from alerts import Alerts
from loop_watchdog import LoopWatchdog
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from v2_runtime import primary_assistant_name
from assistant_model import AssistantModel
from assistant_router import AssistantRouterAdapter
import launch
from assets import DEFAULT_ASSETS_DB, DEFAULT_DASHBOARD_CATALOG_SPEC_ID, Assets
from blobs import DEFAULT_BLOB_ROOT, BlobStore
from comms import Comms
from daemon_lifecycle import DaemonLifecycle
from feature_task_watch import FeatureTaskWatch
from hosts import Hosts, HostsConfig
from machines import load_machines
from ledger import (
    AwaiterResolutionConfig,
    AwaiterResolutionJob,
    Ledger,
    NudgeConfig,
    NudgeJob,
)
from logging_config import configure_logging
from machine_stats import STATS_INTERVAL_S, sample_machine_stats
from inventory import InventoryEmitter
from work_lanes_projection import WorkLanesInventory
from agent_placement import AgentPlacement
from work_lane_alerts import WorkLaneAlertSink
from mirror import Mirror, MirrorConfig
from ingest import Ingest, IngestConfig
from notify import DEFAULT_NOTIFICATIONS_DB, Notify, NotificationExpiry
from outbound_notices import (
    NOTICE_INTERVAL_S,
    NOTICE_MAX_PER_PASS,
    OutboundNoticeConfig,
    OutboundNoticeQueue,
)
from presence import PresenceConfig, RemotePresence
from reconciler import ReconcileConfig, SessionReconciler
from event_push import EventPush
from usage_history import HISTORY_FILENAME, HistoryLog
from usage_provenance import ProvenanceSink
from retention import RetentionConfig, RetentionJob
from routing_integrity import RoutingIntegrity
from send_timing import send_counter
from server import RECENT_LIMIT, Server, ServerHooks
from shutdown_budget import ShutdownBudget, configured_budget_s
from sessions import Sessions, SessionsHooks
from spawnctl import SHUTDOWN_SPAWN_DRAIN_S, SpawnCtl
from tmux_transport import Tmux
from store import Store
from submission_events import DurableUserEventProof
from uiverbs import UIVerbs
from usage_publisher import UsageStatePublisher
from voice_answers import dispatch_block as voice_answers_dispatch_block
from send_metadata import voice_context_from_route, voice_context_dispatch_block
from window_schedule import WindowSchedule
from _shared.retired_options import accept_retired_option
import message_summaries
import restart_notice

log = logging.getLogger("chat_streamd_v2")


def _emit_boot_marker(host: str, port: int) -> None:
    # One synchronously flushed identity in both managed sinks. Keep the
    # listening prefix for existing boot consumers; never yield between writes.
    try:
        process_start = " ".join(subprocess.check_output(
            ["ps", "-p", str(os.getpid()), "-o", "lstart="], text=True,
            timeout=5, env=dict(os.environ, TZ="UTC0", LC_ALL="C"),
        ).split())
    except (OSError, subprocess.SubprocessError):
        process_start = ""  # The deploy selector will refuse unproven identity.
    generation = json.dumps({"pid": os.getpid(), "start": process_start,
                             "boot_uuid": str(uuid.uuid4())}, separators=(",", ":"))
    boot_line = f"generation={generation} chat_streamd_v2 listening on {host}:{port}"
    print(boot_line, file=sys.stdout, flush=True)
    print(boot_line, file=sys.stderr, flush=True)


async def _deliver_composite_notice(
    server: Any, store: Any, composite: Any, text: str, tell_id: str, *, from_stream_id: str,
) -> str:
    """Hand one daemon notice to the bound front desk, or queue it durably.

    Returns ``queued`` (unbound, dead or stale seat: flushed later by the restore
    or rebind path), ``committed`` (delivered or durably held by the digest) or
    ``handoff`` (a reply that is neither; the caller decides whether to queue).
    """
    from sessions import VerbError as _VerbError
    try:
        delivered = await server._deliver_composite_tell(
            composite, composite.config.stream_id, from_stream_id, text, tell_id, "",
        )
    except _VerbError:
        delivered = None
    if delivered is None:
        await store.enqueue_composite_tell(
            name=composite.config.name, tell_id=tell_id,
            from_stream_id=from_stream_id, body=text, request_id="",
        )
        return "queued"
    if server._composite_tell_committed(delivered) or await server._composite_tell_durably_held(delivered):
        return "committed"
    return "handoff"


def assemble_retention(store, config=None, videos=None) -> RetentionJob:
    """The construction path for RetentionJob that `run()` uses; the usage-history
    prune and the managed-attachment sweep follow their archive stages."""
    import attachment_retention
    import store_usage
    from retention import RetentionHooks
    job = RetentionJob(store, config)
    cursor = [""]

    async def sessions_archived(result) -> None:
        # Usage generation history (AC10) is never archived with its session:
        # a row is deleted only 30 days after its close, open rows never.
        result.history_pruned = await store.submit(
            lambda conn: store_usage.prune_generation_history_conn(conn, time.time()))

    async def events_stage_done(result, archive_path) -> None:
        cfg = job.config
        if videos is not None:
            try:
                await videos.tick()
            except Exception:  # noqa: BLE001 - films must not stop the retention pass
                log.exception("chat videos pass failed", extra={"subsystem": "chat_videos"})
        if cfg.blob_root is None:
            return
        # Advance past pinned digests so bounded batches cannot starve later orphans.
        counts = await store.submit(lambda conn: attachment_retention.sweep_managed(
            conn, cfg.blob_root, archive_path=archive_path,
            limit=min(cfg.batch_size, 500), after_sha=cursor[0]))
        cursor[0] = counts["next_cursor"]
        result.managed_blobs_deleted = counts["deleted"]
        result.managed_uploads_reconciled = counts["reconciled"]
        result.managed_uploads_promoted = counts["promoted"]

    job.hooks = RetentionHooks(on_sessions_archived=sessions_archived, on_events_stage_done=events_stage_done)
    return job


async def _start_restart_notice(*, enabled: bool, **kwargs: Any) -> "asyncio.Task | None":
    """Capture the startup snapshot and schedule the restart notice, or do nothing.

    `PENTACLE_RESTART_NOTICE=0` arrives as ``enabled=False``: no snapshot,
    compose, delivery or marker. Only the DB-only capture is awaited here.
    """
    if not enabled:
        return None
    notice = restart_notice.RestartNotice(**kwargs)
    try:
        snapshot = await notice.capture()
    except Exception:  # noqa: BLE001 - run_once still sends the header
        log.exception("restart notice snapshot failed", extra={"subsystem": "restart_notice"})
        snapshot = None
    return notice.schedule(snapshot)


def _wire_cosmo_reply_push(assistant_composites: dict, push_reply) -> None:
    """Wire the Cosmo reply-push hook to the Daff composite ONLY.

    The primary assistant must never push to the Cosmo audience (a primary-scoped token would
    otherwise receive primary reply text), so the primary composite gets NO hook and its
    publish never invokes push.  Deny-by-default: any non-Daff composite is left
    without a reply-push hook.
    """
    for name, composite in (assistant_composites or {}).items():
        composite.reply_push = push_reply if name == "daff" else None


def _read_checkout_sha() -> str:
    """Read this daemon checkout's HEAD; callers must run it off the event loop."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _read_deploy_stamp_sha(path: str | None) -> str:
    """A deploy stamp records the deployed SHA; use it when a
    non-git runtime (an exported tree) has no reachable git HEAD."""
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            stamp = json.load(handle)
    except (OSError, ValueError):
        return ""
    sha = stamp.get("sha") if isinstance(stamp, dict) else ""
    return str(sha or "").strip()


def _read_version_file_sha(path: Path) -> str:
    """A release tarball (no .git and no deploy stamp) may ship a VERSION file
    whose first line records the built SHA/version."""
    try:
        lines = path.read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        return ""
    return lines[0].strip() if lines else ""


def _select_runtime_sha(checkout_sha: str, deploy_stamp_path: str | None, version_path: Path) -> str:
    """Resolve the runtime SHA the welcome advertises: git HEAD, else the
    deploy-stamp SHA, else a shipped VERSION file. Empty only when none exist, so
    a non-git/tarball install no longer reports a spurious empty 'Daemon unknown'."""
    if checkout_sha.strip():
        return checkout_sha.strip()
    stamp_sha = _read_deploy_stamp_sha(deploy_stamp_path)
    if stamp_sha:
        return stamp_sha
    return _read_version_file_sha(version_path)


def _resolve_runtime_sha() -> str:
    """Off-loop runtime-SHA resolution; callers must run it off the event loop."""
    return _select_runtime_sha(
        _read_checkout_sha(),
        os.environ.get("PENTACLE_DEPLOY_STAMP_PATH"),
        Path(__file__).resolve().parents[2] / "VERSION",
    )


async def _run_machine_stats(server: Server, host: str) -> None:
    while True:
        try:
            sample = await asyncio.to_thread(sample_machine_stats, host)
            await server.merge_host_stats(host, sample)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a host sample must not stop the daemon
            log.warning("machine stats sample failed host=%s: %s", host, exc)
        await asyncio.sleep(STATS_INTERVAL_S)


def attach_reconciler_reactions(reconciler):
    """The presence overlay and the dead-session and survivor notices follow
    the reconcile facts; `run()` and the tests that assert them call this."""
    from outbound_notices import reconciler_dead_session_notice, reconciler_survivor_notice
    from reconciler import ReconcilerHooks

    async def hosts_observed(rows_by_host: dict, observations: dict) -> None:
        for host, rows in rows_by_host.items():
            reconciler.presence.apply_observation(rows, observations[host])
        await reconciler.presence.capture_previews()

    reconciler.hooks = ReconcilerHooks(
        on_hosts_observed=hosts_observed,
        on_session_confirmed_dead=lambda row, episode, reason: reconciler_dead_session_notice(
            reconciler, row, episode, reason),
        on_survivors_remain=lambda sid, survivors, exhausted: reconciler_survivor_notice(
            reconciler, sid, survivors, exhausted),
    )
    return reconciler


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="chat_streamd v2 (minimal core)")
    p.add_argument("--host", default="127.0.0.1", help="single-interface bind (alias for one --bind)")
    # v1 parity: bind multiple interfaces (Tailscale IP + 127.0.0.1) on one port.
    # Repeatable; when given it supersedes --host. All binds share --port, so a
    # multi-bind daemon needs an explicit port (not 0).
    p.add_argument("--bind", action="append", default=[], help="interface to bind; repeat for several")
    p.add_argument("--port", type=int, default=7791, help="0 picks a free port")
    p.add_argument("--db", default=":memory:", help="sessions.db path")
    p.add_argument("--log-level", default="INFO")
    p.add_argument("--local-host", default=socket.gethostname().split(".")[0], help="this machine's fleet name")
    p.add_argument("--tmux-bin", default="tmux")
    p.add_argument("--ssh-bin", default="ssh", help="ssh binary for remote host transport")
    p.add_argument("--spawn-command", default="", help="default provider command for `spawn`")
    # Local machine profile for the tuple-path launch-command + env construction
    # (item 1, lifted from v1). Overridable so a test can point a provider binary
    # at a stub and cwd at a tmp dir (the "profile override" the spawn-parity
    # validation uses). Lane 5 owns the full machines.json subsystem; these are
    # the lane-7 stopgap with v1's `_default_local_machine` defaults.
    p.add_argument("--claude-bin", default="", help="claude binary for tuple-path spawn")
    p.add_argument("--codex-bin", default="", help="codex binary for tuple-path spawn")
    p.add_argument("--gemini-bin", default="", help="gemini binary for tuple-path spawn")
    p.add_argument("--cursor-agent-bin", default="", help="absolute pinned Cursor launcher")
    p.add_argument("--cursor-repl", default="", help="absolute Cursor REPL script")
    p.add_argument("--cursor-version", default="", help="expected Cursor release version")
    p.add_argument("--spawn-cwd", default="", help="cwd a tuple-path spawn launches in")
    p.add_argument("--projects-root", default="", help="provider transcript projects root")
    p.add_argument("--agent-orch-bin-dir", default="", help="dir put on a spawned pane's PATH")
    p.add_argument("--notifications-db", default=DEFAULT_NOTIFICATIONS_DB, help="notifications.db path (v1's, for cutover)")
    p.add_argument("--assets-db", default=DEFAULT_ASSETS_DB, help="assets.db path (v1's, for cutover)")
    p.add_argument("--dashboard-catalog-spec-id", default=DEFAULT_DASHBOARD_CATALOG_SPEC_ID,
                   help="spec id of the catalog edited by dashboard add/remove")
    p.add_argument("--blob-root", default=DEFAULT_BLOB_ROOT, help="content-addressed blob store root")
    p.add_argument("--notification-expiry-interval-s", type=float, default=60.0)
    # Named kill switches, one per implemented recurring background task. Keep
    # this list aligned with the task owners and module docstrings; the
    # kill-switch actor pins that the two lists cannot drift.
    for task in (
        "mirror", "ingest", "hosts", "reconciler", "retention",
        "nudges", "notification-expiry",
        "remote-presence", "event-push-ingest",
        "outbound-notices",
        "awaiter-resolution",
        "window-schedule",
        "usage-state-publisher",
    ):
        p.add_argument(f"--disable-{task}", action="store_true")
    # Routing integrity has always been wired unconditionally. Keep old launch files valid.
    accept_retired_option(p, "--disable-routing-integrity")
    return p.parse_args(argv)


def _local_machine_for_spawn(args: argparse.Namespace, configured_machines: tuple[object, ...]):
    """Resolve the local launch profile from the same config as the peers."""
    local_profile = next(
        (
            profile
            for profile in configured_machines
            if profile.name == args.local_host and profile.is_local
        ),
        None,
    )
    if local_profile is not None:
        return launch.local_machine_from_config(
            local_profile,
            cwd=args.spawn_cwd or None,
            claude_bin=args.claude_bin or None,
            codex_bin=args.codex_bin or None,
            gemini_bin=args.gemini_bin or None,
            cursor_agent_bin=args.cursor_agent_bin or None,
            cursor_repl=args.cursor_repl or None,
            cursor_version=args.cursor_version or None,
            projects_root=args.projects_root or None,
            agent_orch_bin_dir=args.agent_orch_bin_dir or None,
        )
    return launch.local_machine(
        args.local_host,
        cwd=args.spawn_cwd or None,
        claude_bin=args.claude_bin or None,
        codex_bin=args.codex_bin or None,
        gemini_bin=args.gemini_bin or None,
        cursor_agent_bin=args.cursor_agent_bin or None,
        cursor_repl=args.cursor_repl or None,
        cursor_version=args.cursor_version or None,
        projects_root=args.projects_root or None,
        agent_orch_bin_dir=args.agent_orch_bin_dir or None,
    )


def attach_event_push_reactions(event_push):
    """Presence activity, the routing observer, the capacity refresh and the
    pin-drift episodes follow the sink's facts; `run()` and the tests that
    assert them call this."""
    from event_push import EventPushHooks
    from pin_drift import PinDrift

    def activity_admitted(stream_id: str, *, generation: str, now_ms: int) -> None:
        event_push.presence.record_admitted_activity(stream_id, generation=generation, now_ms=now_ms)

    async def event_appended(event: dict) -> None:
        if event_push.routing_integrity is not None:
            await event_push.routing_integrity.observe_claude_event(event)

    event_push.hooks = EventPushHooks(
        on_activity_admitted=activity_admitted, on_event_appended=event_appended,
        on_batch_broadcast=_refresh_capacity(event_push), on_pin_verdict=PinDrift(event_push).record)
    return event_push


def _refresh_capacity(owner):
    """The registry copy of capacity after a batch's frames, for event.push and ingest."""
    import store_capacity_retry

    async def batch_broadcast(stream_ids: list[str]) -> None:
        if owner.sessions is not None:
            for sid in stream_ids:
                await store_capacity_retry.refresh_after_broadcast(owner.store, owner.sessions, sid)
    return batch_broadcast


def attach_ingest_reactions(ingest, presence=None):
    """Provenance capture and realignment, the capacity refresh and the identity incident
    follow the pump's facts; `run()` and the tests that assert them call this."""
    import usage_accounting
    from error_adapters import ErrorFact
    from ingest import IngestHooks, log as ingest_log
    from usage_provenance import MAX_ITEMS, PAYLOAD_VERSION

    async def record_provenance(sid: str, provider: str, records: list[dict], st) -> None:
        """Local provenance through the same sink as satellites; best effort."""
        if ingest.provenance is None or not records:
            return
        try:
            bound = (st.path, st.session_id)
            if st.provenance_state.get("_bound") != bound:
                # Rebind (new file or native session) within one generation.
                st.provenance_state.clear()
                st.provenance_state["_bound"] = bound
            items = usage_accounting.native_provenance(
                provider, records, native_session_id=st.session_id or None,
                state=st.provenance_state, proof=True,
            )
            for start in range(0, len(items), MAX_ITEMS):
                result = await ingest.provenance.admit(ingest.local_host, {
                    "version": PAYLOAD_VERSION,
                    "items": items[start:start + MAX_ITEMS],
                })
                if isinstance(result, dict) and (result.get("error") or result.get("rejected")
                        or (result.get("counts") or {}).get("history_unavailable")):
                    ingest._hold_position(sid, st, "provenance_rejected")
        except Exception as exc:  # noqa: BLE001 - backfill is the authority; ingest continues
            ingest._hold_position(sid, st, "provenance_observation")
            ingest_log.warning("usage provenance failed sid=%s: %s", sid, exc)

    def span_partly_consumed(provider: str, consumed: list[dict], *, native_session_id, state: dict) -> None:
        usage_accounting.native_provenance(provider, consumed, native_session_id=native_session_id,
                                           state=state, proof=True)

    async def identity_blocked(episode: str, reason: str):
        fact = ErrorFact("integrity", "ingest_identity_blocked", episode, stage=reason)
        return await ingest.alerts.error(fact) if ingest.alerts is not None else None

    ingest.hooks = IngestHooks(on_provenance=record_provenance, on_span_partly_consumed=span_partly_consumed,
                               on_batch_broadcast=_refresh_capacity(ingest), on_identity_blocked=identity_blocked)
    if presence is not None:
        ingest.hooks.on_claude_turn = presence.observe_claude_turn
    return ingest


def _spec_catalog(sessions: Sessions) -> object | None:
    """Build the shared memory catalog without importing the v1 service tree."""
    services_root = Path(__file__).resolve().parents[1]
    if str(services_root) not in sys.path:
        sys.path.insert(0, str(services_root))
    try:
        from _shared.specs_service import SpecsSubsystem
    except ImportError as exc:  # pragma: no cover - deployment packaging fallback
        log.warning("spec binding catalog unavailable: %s", exc)
        return None
    return SpecsSubsystem(
        session_summaries=sessions.list_open,
        changed_callback=lambda _spec_ids: None,
    )


def stop_requester(server: Server, stop: asyncio.Future) -> Callable[..., None]:
    """The SIGTERM/SIGINT handler: make the stop transition at once, even
    mid-boot, so input and spawn admission close before boot finishes; the
    first signal also resolves `stop`, and a repeat is harmless."""
    def _request_stop(*_a: object) -> None:
        server.begin_stopping()
        if not stop.done():
            stop.set_result(None)
    return _request_stop


async def open_store(store, stop: asyncio.Future) -> None:
    """Wait for a slow open, because exiting only makes launchd open the same store again.

    The wait goes in short turns on the same worker, so a stop ends it well inside the
    time launchd allows and no executor thread outlives the daemon."""
    deadline = time.monotonic() + STORE_OPEN_TIMEOUT_S
    while True:
        try:
            return await asyncio.to_thread(store.start, STORE_OPEN_TURN_S)
        except TimeoutError:
            if stop.done():
                log.warning("stop requested while the store was opening")
                raise
            if time.monotonic() >= deadline:
                raise


def open_spawn_gate(server: Server) -> None:
    """Boot's one spawn-gate opening, which a requested stop overrides."""
    if not server.stopping:
        server.spawn_ready.set()


def assemble_sessions(store, **kwargs) -> Sessions:
    """The one construction path for Sessions, shared by `run()` and tests.
    A bare `Sessions(...)` has no assistant policy."""
    from assistant_policy import AssistantPolicy
    from close_waiting import CloseWaiting
    from notify import offline_close_notification
    from routing_integrity import overlay_inventory_episode
    from thread_ledger import ThreadLedger
    sessions = Sessions(store, **kwargs)
    sessions.assistant = AssistantPolicy(store, sessions.local_host)

    def condition(kind: str, **fields: Any) -> None:
        if sessions.alerts is not None:
            sessions.alerts.emit(kind, **fields)

    async def durable_condition(kind: str, **fields: Any) -> None:
        if sessions.alerts is not None:
            await sessions.alerts.record(kind, **fields)

    sessions.hooks = SessionsHooks(
        # Local close is reachable before server assembly or ledger startup.
        close_blocked=ThreadLedger(store=store).close_blocked,
        operator_waiting=CloseWaiting(store).ask,
        on_condition=condition, on_durable_condition=durable_condition,
        on_row_rebuilt=lambda sid, row: overlay_inventory_episode(sessions.store, sid, row),
        on_offline_close=lambda notify, deferred: offline_close_notification(notify, sessions.store, deferred),
    )
    return sessions


def slow_call_reaction(error: Callable[[Any], Awaitable[Any]]) -> Callable[[str, str], Awaitable[None]]:
    """A Store call past the alert bound becomes one typed daemon fact."""
    from error_adapters import ErrorFact

    async def slow_call(name: str, day: str) -> None:
        await error(ErrorFact("daemon_runtime.v1", "store_call_slow", f"{name}:{day}"))
    return slow_call


def loop_stall_reaction(alerts: Any) -> Callable[..., Awaitable[Any]]:
    """A stalled-loop episode is recorded as the `daemon_loop_stalled` alert."""
    return lambda **fields: alerts.record("daemon_loop_stalled", **fields)


def assemble_blobs(*args, **kwargs) -> BlobStore:
    """The one construction path for BlobStore, shared by `run()` and tests.
    A bare `BlobStore(...)` has no voice uploads."""
    from blobs import BlobHooks
    from voice_uploads import VoiceUploadStore
    blobs = BlobStore(*args, **kwargs)

    async def blob_committed(msg: dict, sha: str) -> None:
        finisher = getattr(blobs.error_alerts, "finisher", None)
        if finisher is not None:
            await finisher.kick_blob(await blobs.error_alerts.principal(msg), sha)

    async def voice_upload_committed(voice_operation: tuple, sha: str) -> None:
        await blobs.error_alerts.store.voice_milestone(*voice_operation, 'upload_committed', blob_sha=sha)

    blobs.hooks = BlobHooks(on_blob_committed=blob_committed, on_voice_upload_committed=voice_upload_committed)
    blobs.voice_uploads = VoiceUploadStore(blobs)
    return blobs


def assemble_chat_videos(server, blobs: BlobStore, root, *, settings=None, **kwargs):
    """The one construction path for ChatVideos, shared by `run()` and tests."""
    from chat_video_place import FolderPlace
    from chat_video_settings import VideoSettings
    from chat_videos import ChatVideos

    def sends_to(stream_id: str) -> bool:
        # Another person's assistant is read with a scoped credential, which plays no films.
        composite = server._composite_for(stream_id)
        return composite is None or composite is server._composites().get(primary_assistant_name())

    async def tell_desk(text: str, tell_id: str) -> None:
        composite, source = server._composites().get(primary_assistant_name()), "daemon:chat-videos"
        outcome = await _deliver_composite_notice(server, server.store, composite, text, tell_id, from_stream_id=source)
        if outcome not in ("queued", "committed"):
            await server.store.enqueue_composite_tell(
                name=composite.config.name, tell_id=tell_id, from_stream_id=source, body=text, request_id="")

    def desk_bound() -> bool:
        desk = server._composites().get(primary_assistant_name())
        return bool(desk and desk.enabled and desk.config.direct_primary)

    videos = ChatVideos(server.store, blobs, FolderPlace(root), settings or VideoSettings.from_env(),
                        desk_bound=desk_bound,
                        sends_to=sends_to, tell_desk=tell_desk, broadcast=server.broadcast, **kwargs)
    videos.operator.server = server
    server.chat_videos = server.store.chat_videos = videos
    server.handlers.update(videos.wire_handlers())
    server.lock_free_reads.update({"chat_video.read", "chat_video.get", "chat_video.limits"})
    return videos


def attach_spawnctl_reactions(spawnctl: SpawnCtl) -> None:
    """Reactions to facts spawn control recorded, read late so `run()` may
    attach the account runtime and notify after construction."""
    from account_runtime import signal_spawn_refusal
    from outbound_notices import native_delivery_failure_notice
    from provider_cli_upgrade import canary_admits
    from spawnctl import SpawnCtlHooks

    async def authority_carried(moved: dict, successor_stream_id: str, scheduled: bool) -> None:
        notify = getattr(spawnctl, "consent_notify", None)
        if notify is not None:
            await notify.notification({"type": "notification.create", "producer": "lifecycle.continuity",
                "title": "Lifecycle manager continued",
                "body": f"Lifecycle manager continued to {successor_stream_id} ({'scheduled' if scheduled else 'live'})",
                "severity": "info", "actions": [],
                "dedup_key": f"lifecycle-carry:{moved['revision']}"})

    spawnctl.hooks = SpawnCtlHooks(
        on_spawn_refused=lambda *refusal: signal_spawn_refusal(spawnctl, *refusal),
        on_token_staged=lambda **fields: spawnctl.token_telemetry.record_issuance(**fields),
        on_native_delivery_failed=lambda *failure: native_delivery_failure_notice(
            spawnctl.store, spawnctl.sessions, *failure),
        on_authority_carried=authority_carried,
        upgrade_canary_admits=canary_admits,
    )


def assemble_server(**kwargs) -> Server:
    """The one construction path for Server, shared by `run()` and tests.
    A bare `Server(...)` has no telemetry fallback, lane rulings, host
    transfer, watch/wake or household verbs."""
    from assistant_lane_rulings import AssistantLaneRulings
    from commissioner_capacity import CommissionerCapacity, VERB as CAPACITY_VERB
    from desk_heartbeat import DeskHeartbeat
    from host_transfer import HostTransfer
    from household import Household
    from retro_guidance_rpc import RetroGuidance
    import scheduled_job_producer
    from seat_token_telemetry import SeatTokenTelemetry
    from start_threads import StartThreads
    from thread_replace import Gate
    import thread_chat
    import thread_turns
    from thread_delivery_cutover import attachment_allowed, role_binding
    from thread_delivery_shadow import DeliveryShadow
    from thread_ledger import LOCK_FREE_READS, ThreadLedger
    from thread_source_events import report_accepted
    from watch_wake import WatchWake
    from functools import partial
    from work_item_tracking import deferral_handlers
    from work_wait_retirement import retire
    from work_waits import check_reader
    server = Server(**kwargs)
    scheduled_job_producer.register(server)
    server.token_telemetry = server.token_telemetry or SeatTokenTelemetry()
    if server.store is not None:
        server.lane_rulings = AssistantLaneRulings(server)
        from work_edit_gate import EditGate
        from _shared.specs_service import _resolve_specs_memory_root
        memory = getattr(getattr(server.spawnctl, "specs", None), "memory_root", None)
        server.edit_gate = EditGate(server.store, memory or _resolve_specs_memory_root()[0])
        server.handlers["work.edit.check"] = server.edit_gate.check
        server.lock_free_reads.add("work.edit.check")
        server.handlers.update(deferral_handlers(server.store, inventory=lambda: server.work_lanes))
        server.handlers["work.wait.check"] = partial(check_reader, server)
        server.handlers["work.wait.retire"] = partial(retire, server)
        server.handlers.update(restart_notice.wire_handlers(server.store, lambda: server.error_alerts))
    server.host_transfer = HostTransfer(server)
    if server.sessions is not None:
        server.sessions.actor_effect_lock = server.host_transfer.actor_lock
    server.handlers['assistant.transfer'] = server.host_transfer.operation
    server.watch_wake = WatchWake(getattr(server.sessions, "store", None), server.sessions)
    server.handlers.update(server.watch_wake.wire_handlers())
    # Operator-only adapter to the Cosmo household store (Pentacle Personal).
    server.handlers.update(Household().wire_handlers())
    if server.store is not None:
        from work_owed import owed_handlers
        from release_accountability import release_handlers, release_state_reader
        server.handlers.update(owed_handlers(server.store))
        server.handlers.update(release_handlers(server.store, server._work_report_service_reader))
        server.work_item_release = release_state_reader(server.store)
    from store_work_projects import WorkProjects
    server.work_projects = WorkProjects(server, server._work_lanes_reader)
    server.handlers.update(server.work_projects.wire_handlers())
    server.lock_free_reads.update({"work_projects.list", "work_projects.show", "work_lanes.updates"})
    server.thread_ledger = ThreadLedger(server=server, shadow=DeliveryShadow())
    if server.store is not None:
        server.store.report_accepted_projection = report_accepted
        server.store.attachment_intent_check = attachment_allowed
        server.store.subscriber_role_binding = role_binding
        server.store.registered_chat = thread_chat
        server.store.mark_last_line = thread_turns.mark_private_line
        server.store.on_spawn_delivered = StartThreads.launched
    server.handlers.update(server.thread_ledger.wire_handlers())
    server.lock_free_reads.update(LOCK_FREE_READS)
    server.retro_guidance = RetroGuidance(server) if server.store is not None else None
    if server.retro_guidance is not None:
        server.handlers.update(server.retro_guidance.wire_handlers())
    server.desk_heartbeat = DeskHeartbeat(server)
    server.handlers.update(server.desk_heartbeat.wire_handlers())
    server.lock_free_reads.update({"heartbeat.status", "heartbeat.checks"})
    capacity = CommissionerCapacity(server)
    server.handlers[CAPACITY_VERB] = capacity.capacity
    server.lock_free_reads.add(CAPACITY_VERB)
    if isinstance(server.spawnctl, SpawnCtl):
        server.spawnctl.commissioner_claim = capacity.prepare_claim
        server.spawnctl.home_launch = capacity.home_launch
        server.spawnctl.commissioner_refusal = capacity.pane_collision_before_refusal
        server.spawnctl.start_threads = StartThreads(server.thread_ledger)
        server.spawnctl.thread_gate = Gate(server.thread_ledger)
    _attach_server_reactions(server)
    return server


def _attach_server_reactions(server: Server) -> None:
    """Reactions to facts the server recorded, read late so tests and
    `run()` may replace the feature after assembly."""
    from datetime import datetime, timezone
    from error_adapters import ErrorFact
    import home_profiles
    import named_contact
    import re
    from sessions import VerbError

    async def broadcast_failed(site: str) -> None:
        if server.error_alerts is not None:
            await server.error_alerts.emit(ErrorFact("daemon_runtime.v1", "broadcast_failed",
                                                     f"{site}:{datetime.now(timezone.utc):%Y-%m-%d}", stage=site))

    async def scoped_blob_uploaded(sha: str, credential_id: str) -> None:
        await server.store.record_scoped_owner(kind="blob", key=sha, credential_id=credential_id)

    async def spawn_unfrozen() -> None:
        if server.lane_rulings is not None:
            await server.lane_rulings.tick()

    async def resolve_named_contact(dispatch: str, body: str, requested_name: object) -> str:
        try:
            name = named_contact.clean_name(requested_name)
            if not re.search(r"(?<![\w'-])" + re.escape(name) + r"(?![\w'-])", body, re.I):
                raise named_contact.Unresolved("recipient absent from dispatch")
            full, phone = await asyncio.to_thread(named_contact.resolve, name)
            return named_contact.binding(dispatch, name, full, phone)
        except named_contact.DirectoryUnavailable:
            raise VerbError("directory_unavailable", "SMS recipient directory unavailable") from None
        except named_contact.Unresolved:
            raise VerbError("recipient_unresolved", "Named SMS recipient or destination unclear") from None

    async def annotate_history(stream_id: str, events: list[dict]) -> list[dict]:
        return await message_summaries.annotate_history(server.store, stream_id, events)

    async def home_profile(admit):
        return await home_profiles.home_profile(server.thread_ledger, admit)

    async def dashboard_visibility(auth, person, hidden):
        return await home_profiles.home_dashboard_visibility(server.thread_ledger, auth, person, hidden)

    from thread_direct import native_access
    from _shared import secret_view
    server.hooks = ServerHooks(
        secret_view_enabled=secret_view.switch_on,
        direct_access=native_access,
        on_broadcast_failed=broadcast_failed,
        on_scoped_blob_uploaded=scoped_blob_uploaded,
        on_token_checked=lambda **fields: server.token_telemetry.record_verification(**fields),
        on_spawn_unfrozen=spawn_unfrozen,
        on_assistant_rebound=lambda composite: composite.wake_route_worker(),
        resolve_named_contact=resolve_named_contact,
        annotate_history=annotate_history,
        home_sender=home_profiles.sender,
        home_profile=home_profile,
        dashboard_visibility=dashboard_visibility,
    )


def attach_comms_reactions(comms: Comms) -> Comms:
    """Attach the reactions shared by daemon startup and composed tell tests."""
    from claude_jsonl_norm import strip_peer_delivery_envelope
    from comms import CommsHooks, payload_digest
    from sessions import VerbError
    from store_exchange import source
    from tmux_transport import sanitize_injectable

    async def tell_prerequisite_ready(route: dict, prerequisite: tuple[str, str, str]) -> None:
        from assistant_guidelines import DELIVERY_TOKEN

        # The caller's pane lock keeps the baseline immediately before its request.
        target = str(route["final_target"])
        generation, identity, baseline = prerequisite
        baseline_id = "guidelines:" + uuid.uuid4().hex
        baseline_msg = {
            "to_stream_id": target, "from_stream_id": "daemon:guidelines",
            "tell_id": baseline_id, "sanitize": True, "_guidelines_token": DELIVERY_TOKEN,
            "_guidelines_role": "advisor", "_guidelines_generation": generation,
        }
        baseline = sanitize_injectable(baseline)
        reply = await comms._deliver_tell(baseline_msg, baseline_id, route, baseline, payload_digest(target, baseline))
        status = reply.get("delivery_status")
        if status in {"delivered", "committed_pending_proof", "pasted_unsubmitted", "proof_unavailable"}:
            await comms.guidelines.advisor_record(target, generation, identity, baseline_id, status)
        if status not in {"delivered", "committed_pending_proof"}:
            raise VerbError("guidelines_delivery_unconfirmed", "advisor guidelines delivery is unconfirmed")

    def tell_delivery_fields(binding: dict | None, tell_id: str, body: str, enqueued_at: str) -> dict:
        return {"exchange": source(binding, "tell", tell_id, strip_peer_delivery_envelope(body), enqueued_at)}

    comms.hooks = CommsHooks(public_delivery=comms.hooks.public_delivery,
                            on_tell_prerequisite_ready=tell_prerequisite_ready,
                            tell_delivery_fields=tell_delivery_fields)
    return comms


async def run(args: argparse.Namespace) -> int:
    daemon_started_monotonic = time.monotonic()
    # A malformed value fails startup before anything is opened.
    from assistant_restore import parse_auto_restore_flag
    auto_restore_enabled = parse_auto_restore_flag(os.environ)
    restart_notice_enabled = restart_notice.parse_flag(os.environ)
    store = Store(args.db, daemon_start=True)
    lifecycle = DaemonLifecycle(store, host=args.local_host)
    tmux = Tmux(args.tmux_bin, host=args.local_host, agents=store.agents)
    alerts = Alerts(store)
    store.call_diag.on_slow_call = store.read_diag.on_slow_call = store.history_read_diag.on_slow_call = (
        slow_call_reaction(alerts.error))
    store.slow_read_diag.on_slow_call = store.filing_read_diag.on_slow_call = store.operator_read_diag.on_slow_call = (
        store.history_read_diag.on_slow_call)
    watchdog = LoopWatchdog.from_env(store, loop_stall_reaction(alerts))
    # Peers come from `machines.json` (lifted v1 config: PENTACLE_MACHINES_JSON /
    # PENTACLE_MACHINES_FILE / ~/.config/pentacle-stream/machines.json). Every
    # machine with an ssh_target that is not this host is a peer; with none, v2
    # stays localhost-only (spawn/tell/close to a foreign host is refused). The
    # probe pool owns the SSH transport seam; its status-change broadcast is
    # wired after the server exists.
    configured_machines = load_machines(os.environ)
    peers = {
        m.name: m
        for m in configured_machines
        if not m.is_local and m.name != args.local_host
    }
    hosts = Hosts(
        local_host=args.local_host, peers=peers,
        tmux_bin=args.tmux_bin, ssh_bin=args.ssh_bin, config=HostsConfig.from_env(),
        agents=store.agents,
    )
    presence_config = PresenceConfig.from_env()
    sessions = assemble_sessions(
        store, tmux=tmux, local_host=args.local_host, alerts=alerts, hosts=hosts,
        capture_timeout_s=presence_config.list_timeout_s,
    )
    machine = _local_machine_for_spawn(args, configured_machines)
    specs = _spec_catalog(sessions)
    store.set_spec_identity_resolver(
        getattr(specs, "canonical_spec_identity", None) if specs is not None else None,
        getattr(specs, "canonical_spec_identities", None) if specs is not None else None,
    )
    # Build the prompt blob store before spawnctl so blob-backed
    # `initial_prompt_file` requests can be dereferenced at the same durable
    # handoff boundary as inline prompts.
    blobs = assemble_blobs(args.blob_root, attachment_store=store)
    submission_proof = DurableUserEventProof(
        store, local_host=args.local_host,
    )
    spawnctl = SpawnCtl(
        store, sessions, tmux=tmux, default_command=args.spawn_command,
        machine=machine, hosts=hosts, prompt_blobs=blobs, specs=specs,
        # Durable ownership token for reservation identity (spec §D3/INV-2): the
        # daemon instance id, so a reconcile pass can tell a finishing in-process
        # spawn (owned by THIS instance) from a dead daemon's interrupted intent.
        owner_instance_id=lifecycle.instance_id,
        submission_proof=submission_proof,
    )
    attach_spawnctl_reactions(spawnctl)
    comms = Comms(
        store, sessions, spawnctl, hosts=hosts, blob_store=blobs,
        submission_proof=submission_proof,
    )
    attach_comms_reactions(comms)
    outbound = OutboundNoticeQueue(
        store,
        comms,
        config=OutboundNoticeConfig.from_env(),
    )
    binds = list(args.bind) or [args.host]
    server = assemble_server(
        host=binds[0], port=args.port, store=store, sessions=sessions,
        spawnctl=spawnctl, comms=comms, local_host=args.local_host, binds=binds,
        hosts=hosts,
    )
    if any(peer.gate_runner_profiles for peer in hosts.peers.values()):
        from gate_peer_route import GatePeerRoute
        server.gate_queue.peers = GatePeerRoute(hosts)
    from account_runtime import AccountRuntime, load_policy
    account_runtime = AccountRuntime(store, sessions,
        policy=load_policy(os.environ.get("PENTACLE_PROVIDER_ACCOUNT_POLICY")))
    account_runtime.attach(server, spawnctl, comms)
    account_runtime.cap_monitor.attach(outbound)
    if server.retro_guidance is not None:
        server.retro_guidance.attach(outbound, fleet=server.desk_heartbeat.fleet)
    from account_executor import AccountExecutor
    account_runtime.executor = AccountExecutor(account_runtime, hosts)
    # Fixed two-assistant map.  The primary reads the existing unprefixed
    # env keys byte-identically; daff reads PENTACLE_ASSISTANT_DAFF_* and stays
    # inert until configured.
    assistant_configs = AssistantCompositeConfig.all_from_env()
    primary_stream = assistant_configs[primary_assistant_name()].stream_id

    def _assistant_router_for(cfg: AssistantCompositeConfig):
        return (
            AssistantRouterAdapter(
                cfg.router_endpoint,
                timeout_s=cfg.router_timeout_s,
                ssh_bin=args.ssh_bin,
                action_path=cfg.router_action_path,
            ) if cfg.enabled and not cfg.direct_primary else None
        )

    async def _dispatch_assistant_route(route: dict[str, object]) -> dict[str, object]:
        """Deliver one already-intended backend turn without blocking routing.

        Shared across named assistants: the composite identity comes from the
        durable route row (its ``stream_id`` column), never a single config.
        """
        route_stream_id = str(route.get("stream_id") or "")
        target = str(route.get("route_target") or "")
        host, separator, session_name = target.partition(":")
        if not separator or not host or not session_name:
            return {"delivery": "failed", "reason": "assistant_backend_target_invalid"}
        try:
            attachments = json.loads(str(route.get("attachments_json") or "[]"))
        except (TypeError, ValueError):
            return {"delivery": "failed", "reason": "assistant_attachments_corrupt"}
        dispatch_id = str(route.get("dispatch_id") or "")
        source_message_id = str(route.get("input_identity") or "")
        body = str(route.get("body") or "")
        route_payload: dict[str, object] = {}
        try:
            loaded = json.loads(str(route.get("route_json") or "{}"))
            if isinstance(loaded, dict):
                route_payload = loaded
        except (TypeError, ValueError):
            return {"delivery": "failed", "reason": "assistant_route_payload_corrupt"}
        # The original body is preserved verbatim in this explicit envelope;
        # dispatch/correlation values come from durable daemon state, never a
        # model-generated reply id.  Attachments travel through the existing
        # send materializer unchanged.
        if route_payload.get("admission_mode") == "direct_primary":
            target_generation = str(route.get("route_target_generation") or "")
            if not target or not target_generation:
                return {"delivery": "failed", "reason": "assistant_direct_generation_conflict"}
            envelope = route_payload.get("direct_envelope")
            if not isinstance(envelope, dict) or (
                envelope.get("origin") != route_stream_id
                or envelope.get("dispatch_id") != dispatch_id
                or envelope.get("reply_to_message_id") != source_message_id
                or envelope.get("reply_to_question_id") != (str(route.get("reply_to_question_id") or "") or None)
                or envelope.get("target_stream_id") != target
                or envelope.get("target_generation") != target_generation
                or envelope.get("original_input") != {"text": body, "attachments": attachments}
                or envelope.get("context_v1") != voice_context_from_route(route)
                or not isinstance(envelope.get("wire_body"), str)
                or not isinstance(envelope.get("publish_command"), str)
                or envelope["publish_command"] not in envelope["wire_body"]
            ):
                return {"delivery": "failed", "reason": "assistant_direct_envelope_invalid"}
            wire_body = envelope["wire_body"]
        elif str(route.get("routing_state") or "") == "fallback_dispatched":
            routing_context = route_payload.get("routing_context")
            context_block = "{}"
            if isinstance(routing_context, dict):
                context_block = json.dumps(routing_context, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            wire_body = (
                "[assistant composite routing fallback]\n"
                f"dispatch_id: {dispatch_id}\n"
                f"reply_to_message_id: {source_message_id}\n"
                "Return no visible prose. Submit exactly one validated assistant-router/v1 "
                "classifier result with: agent-orch assistant operation --operation route.resolve "
                f"--request-id resolve:{dispatch_id} --composite-stream-id {route_stream_id} "
                f"--dispatch-id {dispatch_id} "
                f"--reply-to-message-id {source_message_id} --payload <router-result-json>\n"
                "Use only the supplied routing-context lane/unresolved IDs. If it does not establish "
                "one current target, resolve clarify.\n"
                "<assistant-routing-context>\n"
                f"{context_block}\n"
                "</assistant-routing-context>\n"
                "<assistant-original-input>\n"
                f"{body}\n"
                "</assistant-original-input>"
            )
        else:
            backend_context = route_payload.get("backend_context")
            context_block = "{}"
            if isinstance(backend_context, dict):
                context_block = json.dumps(
                    backend_context, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                )
            wire_body = (
                "[assistant composite dispatch]\n"
                f"dispatch_id: {dispatch_id}\n"
                f"reply_to_message_id: {source_message_id}\n"
                f"router_disposition: {route_payload.get('disposition', '')}\n"
                f"lane_id: {route_payload.get('lane_id', '')}\n"
                "Publish visible prose only with: agent-orch assistant publish "
                f"--request-id publish:{dispatch_id} --composite-stream-id {route_stream_id} "
                f"--dispatch-id {dispatch_id} --reply-to-message-id {source_message_id} "
                "--publish-kind prose --message <text>"
                # Only the primary assistant files by tag, as in its direct dispatch.
                f"{store.no_reply_final_suffix if route_stream_id == primary_stream else ''}\n"
                "For a bound lane's terminal report, use the existing agent-orch report --result "
                "JSON with extras.assistant_composite containing exactly stream_id (the composite), "
                "lane_id and dispatch_id from this task. Preserve the same report_id on retry. "
                "When commissioning the bound lead, pass these IDs with the original input; "
                "the lane binding delegates this dispatch without another operator message.\n"
                "Treat dispatch/lane state only as bounded evidence; server-side receipts remain "
                "authoritative for publication, operations and question consent.\n"
                "<assistant-backend-context>\n"
                f"{context_block}\n"
                "</assistant-backend-context>\n"
                "<assistant-original-input>\n"
                f"{body}\n"
                "</assistant-original-input>"
            ) + voice_answers_dispatch_block(await store.get_voice_answer_binding_for_input(
                stream_id=route_stream_id, input_identity=source_message_id,
            )) + voice_context_dispatch_block(voice_context_from_route(route)) + store.summary_block_for_route(route)
        return await comms.send_assistant_backend({
            "host": host,
            "session_name": session_name,
            "text": wire_body,
            "attachments": attachments,
            "request_id": dispatch_id,
            "optimistic_id": dispatch_id,
            "from_stream_id": route_stream_id,
            "_desk_choice_route": route["route_id"] if (
                route_stream_id == primary_stream and route_payload.get("admission_mode") == "direct_primary"
                and not route_payload.get("desk_dispatch") and str(route.get("actor_stream_id")).startswith("operator:")
            ) else None,
            "_assistant_expected_generation": str(route.get("route_target_generation") or "")
            if route_payload.get("admission_mode") == "direct_primary" or route.get("_accountable_lane_dispatch") else None,
        })

    async def _validate_voice_answers(binding, *, stream_id):
        # Notify is built after the composites; resolve it at call time.
        if server.notify is None:
            raise RuntimeError("voice answers validation unavailable")
        return await server.notify.validate_voice_answers(binding, stream_id=stream_id)

    assistant_composites: dict[str, AssistantComposite] = {}
    for _name, _cfg in assistant_configs.items():
        assistant_composites[_name] = AssistantComposite(
            store,
            config=_cfg,
            router=_assistant_router_for(_cfg),
            dispatch=_dispatch_assistant_route if _cfg.enabled else None,
            broadcast=server.broadcast,
            question_operation=server._assistant_question_operation,
            question_answer=server._assistant_question_answer,
            question_comments=server._assistant_question_comments,
            home_question_state=server._assistant_home_question_state,
            home_question_recover=server._recover_assistant_home_question,
            publication_attachments=server._assistant_publication_attachments,
            dashboard_boards=server._dashboard_catalog_boards,
            voice_answers_validate=_validate_voice_answers,
            sessions=sessions,
        )
    server.assistant_composites = assistant_composites

    def observe_chat_commit(event):
        for composite in assistant_composites.values():
            composite.observe_direct_delivery(event)

    server.chat_commit_observer = observe_chat_commit
    # Primary alias: existing single-composite call sites (notify binding,
    # backend routing-integrity, watch-wake root, handler resolution fallbacks)
    # keep referring to the primary byte-identically.
    assistant_composite = assistant_composites[primary_assistant_name()]
    assistant_config = assistant_configs[primary_assistant_name()]
    server.assistant_composite = assistant_composite
    assistant_composite.thread_ledger = server.thread_ledger
    sessions.assistant.front_desk = assistant_composite

    async def _assistant_ingress_policy(*, target_stream_id, body, msg, verb):
        """Fan routine backend ingress across named assistants.

        Only the router-backed assistant participates in the authority-request
        model; a direct-primary assistant (daff) is a harmless no-op here.
        """
        from outbound_notices import ASSISTANT_AUTHORITY_REQUEST_TOKEN
        authority = msg.get("_assistant_authority_request_token") is ASSISTANT_AUTHORITY_REQUEST_TOKEN
        for _composite in assistant_composites.values():
            if authority and _composite.config.direct_primary:
                continue
            result = await _composite.suppress_routine_backend_ingress(
                target_stream_id=target_stream_id, body=body, msg=msg, verb=verb,
            )
            if result is not None:
                return result
        return None

    from assistant_guidelines import AssistantGuidelines
    guidelines = AssistantGuidelines(store, assistant_composite, server.lane_rulings, comms)
    from assistant_brief import Brief
    guidelines.brief = Brief(store, assistant_composite, server=server)
    assistant_composite.guidelines = guidelines
    comms.guidelines = guidelines
    server.guidelines = guidelines
    comms.assistant_ingress_policy = _assistant_ingress_policy
    comms.front_desk_digest = assistant_composite.front_desk_digest
    outbound.front_desk_digest = assistant_composite.front_desk_digest
    outbound.thread_ledger = server.thread_ledger
    message_summaries.register(outbound, server.thread_ledger, sessions)
    assistant_composite.front_desk_digest.thread_ledger = server.thread_ledger
    # Cosmo reply push: one Expo push to the scoped CosmoPushTokens audience when
    # a DAFF reply commits.  Wired to the Daff composite ONLY — the primary must never
    # push to the Cosmo audience (a primary-scoped token would otherwise receive
    # primary reply text), so the primary's publish never invokes the hook at all.
    from cosmo_push import CosmoPush
    import uiverbs as _uiverbs_mod

    def _cosmo_push_table():
        import boto3
        return (boto3.resource("dynamodb", region_name=_uiverbs_mod.AWS_REGION)
                .Table(_uiverbs_mod.COSMO_PUSH_TOKENS_TABLE))

    _cosmo_push = CosmoPush(
        table_factory=_cosmo_push_table,
        registry=server.operator_credential_registry,
    )
    _wire_cosmo_reply_push(assistant_composites, _cosmo_push.push_reply)
    # A finished thread notifies the operator's own phones. thread.close.notice keeps it off by default.
    from thread_finish_notice import FinishPush

    def _operator_push_table():
        import boto3
        return (boto3.resource("dynamodb", region_name=_uiverbs_mod.AWS_REGION)
                .Table(_uiverbs_mod.PUSH_TOKENS_TABLE))

    server.thread_ledger.finish_push = FinishPush(
        table_factory=_operator_push_table, registry=server.operator_credential_registry)
    window_schedule = WindowSchedule(
        store, sessions, comms, spawnctl,
        local_host=args.local_host, broadcast=server.broadcast,
    )
    spawnctl.window_schedule = window_schedule

    async def _assistant_bound_stream() -> str | None:
        return str((await assistant_composite.binding()).get("stream_id") or "") or None

    window_schedule.review_composite = assistant_composite
    window_schedule.assistant_binding = _assistant_bound_stream
    server.window_schedule = window_schedule
    server.handlers.update(window_schedule.wire_handlers())
    # Every inventory-changing observer shares this one bounded emitter. The
    # existing mirror interval remains the sole cadence setting.
    mcfg = MirrorConfig.from_env()
    inventory_emitter = InventoryEmitter(
        sessions, server.broadcast, min_interval_s=mcfg.inventory_min_interval_s,
    )
    sessions.set_inventory_emitter(inventory_emitter)
    work_lanes = WorkLanesInventory(store, sessions, server.broadcast, specs=specs,
                                   episode_sink=WorkLaneAlertSink(alerts))
    sessions.refresh_work_for_close = work_lanes.observe_for_close
    sessions.refresh_work_items = work_lanes.observe_items
    sessions.refresh_work_for_report = work_lanes.refresh
    sessions.request_lane_reconcile = work_lanes.refresh
    server.work_lanes = work_lanes
    _session_emit = inventory_emitter.emit_if_changed

    async def _emit_sessions_and_lanes(*, immediate: bool = False) -> bool:
        changed = await _session_emit(immediate=immediate)
        work_lanes.sessions_changed()
        return changed
    inventory_emitter.emit_if_changed = _emit_sessions_and_lanes
    server.lifecycle = lifecycle
    # The ledger announces `child_report_ready` on the server's broadcast, so it
    # is built after the server and attached back (design L13, both paths).
    server.ledger = Ledger(
        store,
        sessions=sessions,
        comms=comms,
        broadcast=server.broadcast,
        outbound=outbound,
        alerts=alerts,
    )

    # Lifted CRUD subsystems (v1_code_reuse_map): questions + notifications
    # (their own notifications.db, off-loop store thread) and blob transport
    # (content-addressed, off-loop). Both broadcast/inject through the server +
    # comms, so they too are built after the server and merged into the one
    # dispatch table. Any v1 verb left unregistered answers `unsupported_in_v2`.
    notify = Notify(
        args.notifications_db,
        alerts=alerts,
        outbound=outbound,
        comms=comms,
        broadcast=server.broadcast,
        sessions=sessions,
        notice_store=store,
        assistant_binding=assistant_composite.binding if assistant_composite.enabled else None,
        lane_rulings=server.lane_rulings,
        assistant_stream_id=assistant_composite.config.stream_id if assistant_composite.enabled else "",
        blob_check=blobs.check_blob,
    )
    server.notify = notify
    # One question guards one dependent start: bindings in this Store, answers in notify.
    from question_guard import QuestionGuard
    question_guard = QuestionGuard(store=store, notify=notify)
    notify.question_guard = spawnctl.question_guard = window_schedule.question_guard = question_guard
    server.thread_ledger.questions_path = args.notifications_db
    notify.thread_ledger = server.thread_ledger
    work_lanes.open_questions = notify.open_questions_by_spec
    work_lanes.open_goal_questions = notify.open_goal_questions
    notify.on_questions_changed(work_lanes.request_emit)
    sessions.placement = AgentPlacement(
        store, sessions, rulings=server.lane_rulings, accounts=account_runtime,
        desk=lambda: (assistant_composite.config.direct_primary_stream_id, assistant_composite.config.direct_primary_generation),
        questions=lambda: notify._db.call("list_agent_questions", open_only=True))

    @asynccontextmanager
    async def _goal_tracking_input():
        # Re-read the source before reserving the first possible input.
        # Only scheduled sweeps advance unsettled observation counters.
        await work_lanes.reconcile_index(force_scan=True)
        async with notify.goal_tracking_input() as questions:
            yield questions

    comms.goal_tracking_input = _goal_tracking_input

    async def _work_lanes_changed() -> None:
        work_lanes.refresh()
    for _composite in assistant_composites.values():
        _composite.work_lanes_changed = _work_lanes_changed
        _composite.work_lane_metadata_changed = work_lanes.request_emit
    notify.consent_snapshot = server._consent_notifications_for_msg
    # Secret view cards: an approval key active now, from the consent table and the credential registry.
    from secret_view_keys import active_key_reader
    notify.secret_view_keys = active_key_reader(server.store, server.operator_credential_registry)
    spawnctl.consent_notify = notify
    server.handlers.update(notify.wire_handlers())

    # D3 (daemon_updates_2026_09): a producer's confirmed-dead close or
    # replacement must also expire the open questions it asked, terminalizing the
    # paired notification + agent_question through the shared path so a departed
    # asker cannot leave an actionable question behind. Compose the notify
    # question-expiry with the ledger's existing await resolver on the single
    # session-close hook, invoking BOTH so a failing callback cannot skip the
    # other. The session-lifecycle lock is held by the caller before this fires,
    # keeping the session-lifecycle-before-notification-store order.
    _ledger_close_resolver = server.ledger.resolve_awaiters_on_close

    async def _on_producer_close(
        stream_id: str, *, session_generation: str | None = None,
        reason: str = "confirmed_dead_close",
    ) -> Any:
        results = None
        try:
            results = await _ledger_close_resolver(
                stream_id, session_generation=session_generation, reason=reason,
            )
        except Exception:  # noqa: BLE001 - one failing callback cannot skip the other
            log.exception("close resolver (awaiters) failed stream=%s", stream_id)
        try:
            await notify.expire_questions_for_closed_producer(
                stream_id, generation=session_generation,
            )
        except Exception:  # noqa: BLE001 - close truth is already durable
            log.exception("close resolver (question expiry) failed stream=%s", stream_id)
        for _composite in assistant_composites.values():
            try:
                await _composite.target_closed(stream_id, session_generation)
            except Exception:  # noqa: BLE001 - close truth is already durable
                log.exception("close resolver (assistant route) failed stream=%s", stream_id)
        return results

    sessions.set_awaiter_resolver(_on_producer_close)
    routing_integrity = RoutingIntegrity(
        store,
        sessions,
        notify=notify,
        broadcast=server.broadcast,
        inventory_emitter=inventory_emitter,
        guidelines=guidelines,
        assistant_backend_binding=(
            lambda stream_id, generation: assistant_composite.config.enabled and bool(generation) and stream_id in {
                assistant_composite.config.astra_stream_id,
                assistant_composite.config.luna_stream_id,
            }
        ),
    )
    from codex_guard import CodexGuard
    codex_guard = store.agents.guard = CodexGuard(store, sessions, local_host=args.local_host, claude=routing_integrity)
    codex_guard.thread_ledger = server.thread_ledger
    server.handlers.update(codex_guard.wire_handlers())
    server.handlers.update(blobs.wire_handlers())
    # The blob store owns partial upload state; the server tears a closed
    # connection's in-flight uploads down through this reference.
    server.blobs = blobs
    chat_videos = assemble_chat_videos(server, blobs, Path(args.blob_root).parent / "videos")
    async def _asset_chat_roots(viewer: str) -> list[dict]:
        composite = server._composite_for(viewer)
        if composite is None:
            return []
        if composite.config.direct_primary:
            return [await composite.binding()]
        roots = []
        for sid in (composite.config.astra_stream_id, composite.config.luna_stream_id):
            row = sessions.get(sid)
            if row:
                roots.append({"stream_id": sid, "generation": row.get("session_generation")})
        return roots

    assets = Assets(args.assets_db, sessions=sessions, comms=comms, broadcast=server.broadcast,
                    fleet_hosts={args.local_host, *peers}, catalog_spec_id=args.dashboard_catalog_spec_id,
                    assistant_binding=assistant_composite.binding if assistant_composite.enabled else None,
                    chat_roots=_asset_chat_roots)
    server.handlers.update(assets.wire_handlers())
    server.dashboard_catalog = assets.dashboard_boards
    # Report review cards: questions read report rows, and a report's publish and delete consult its card.
    notify.report_assets = assets
    assets.notify = notify
    # UI-sent verb group (mobile/desktop day-1): models/grant_token/register_push
    # lifted clean; send.interrupt/close.cancel/question.dismiss/enroll/specs.*
    # degrade honestly where their subsystem is not in v2 yet. No store to open.
    uiverbs = UIVerbs(store, sessions, spawnctl, specs=specs)
    server.handlers.update(uiverbs.wire_handlers())
    from capacity_retry import CapacityRetry
    capacity_retry = CapacityRetry(store, sessions, comms, hosts, outbound=outbound)
    uiverbs.capacity_retry = capacity_retry
    from queued_send_now import QueuedSendNow
    queued_send_now = QueuedSendNow(store, sessions, comms, tmux, owner=lifecycle.instance_id)
    uiverbs.queued_send_now = comms.queued_send_now = server.queued_send_now = queued_send_now
    server.chat_commit_wake = queued_send_now.commit_wake
    queued_send_now.start()
    server.handlers["capacity_retry.control"] = capacity_retry.control
    # Presence remains observation-only; the durable reconciler owns the
    # thresholded state transition and the read-only reconcile.status verb.
    presence = None
    account_runtime.cap_monitor.sample_max_age=presence_config.working_active_ttl_s
    if not args.disable_remote_presence:
        presence = RemotePresence(
            sessions, hosts, config=presence_config, broadcast=server.broadcast,
            inventory_emitter=inventory_emitter,
        )
        server.working_state_trackers.append(presence.tracker)
        # A direct-primary composite's working time is its bound seat's turn.
        for _composite in assistant_composites.values():
            _composite.turn_observer = presence
            presence.turn_listeners.append(_composite.bound_turn_observed)
        presence.bound_turn_targets = lambda: {
            (composite.config.direct_primary_stream_id, composite.config.direct_primary_generation)
            for composite in assistant_composites.values()
            if composite.enabled and composite.config.direct_primary
        }
    # Host and session liveness share one projection: every breaker flip emits
    # host.status and applies the same state to UI-visible inventory rows.
    host_status_change_lock = asyncio.Lock()

    async def _on_host_status_change(payload: dict[str, object]) -> None:
        async with host_status_change_lock:
            host = str(payload.get("host") or "")
            current = hosts.snapshot().get(host, {})
            if (
                bool(payload.get("online")) != bool(current.get("online"))
                or str(payload.get("host_status_reason") or "")
                != str(current.get("host_status_reason") or "")
            ):
                return
            await server.broadcast({"type": "host.status", **payload})
            if presence is not None:
                await presence.host_status_changed(payload)

    hosts._on_status_change = _on_host_status_change
    # `event.push`: per-host satellite ingest sink (satellite.py tails remote
    # transcripts and pushes here). Reuses the same append_session_event floor +
    # broadcast-iff-inserted as local ingest.
    # Usage provenance (metadata only): satellites via event.push and local
    # ingest share one sink; Codex rate-limit lines land beside sessions.db.
    provenance_sink = ProvenanceSink(
        store.record_provenance,
        HistoryLog(Path(args.db).with_name(HISTORY_FILENAME)) if args.db != ":memory:" else None,
    )
    event_push = EventPush(
        store, server.broadcast, alerts, recent_limit=RECENT_LIMIT,
        enabled=not args.disable_event_push_ingest,
        routing_integrity=routing_integrity,
        presence=presence,
        sessions=sessions,
        inventory_emitter=inventory_emitter,
        host_stats_handler=server.merge_host_stats,
        provenance=provenance_sink,
    )
    event_push.codex_guard = codex_guard
    attach_event_push_reactions(event_push)
    from usage_child_remote import RemoteChildUsage
    remote_child_usage = RemoteChildUsage(store, sessions, inventory_emitter)
    event_push.hooks.on_child_usage = remote_child_usage.offer
    server.handlers.update(event_push.wire_handlers())
    from watch_wake import WatchWake, run_reconcile_callbacks
    watch_wake = WatchWake(
        store, sessions, outbound,
        root_binding=lambda: (
            (assistant_composite.config.direct_primary_stream_id,
             assistant_composite.config.direct_primary_generation)
            if assistant_composite.config.direct_primary else None
        ),
    )
    server.watch_wake = watch_wake
    server.handlers.update(watch_wake.wire_handlers())
    from external_work import install as install_external_work
    install_external_work(server, store, sessions, outbound, assistant_composite)
    for composite in server.assistant_composites.values():
        composite.owed.server = server
        composite.owed.attach(outbound)
    server.desk_heartbeat.fleet.attach(outbound)
    from thread_delivery_events import SourceJoins
    from thread_filing import ThreadLedgerFiling
    from thread_source_events import inline_subject, outbound_subjects
    outbound.thread_filing = ThreadLedgerFiling(
        server.thread_ledger, delivery_sources=SourceJoins(outbound_subjects, inline_subject),
    )
    from screen_lease import ScreenLease
    screen_lease = ScreenLease(store, [args.local_host, *peers], env_binding=assistant_composite._env_binding)
    server.handlers.update(screen_lease.wire_handlers())

    reconciler = SessionReconciler(
        sessions,
        hosts,
        presence=presence,
        alerts=alerts,
        notify=notify,
        comms=comms,
        config=ReconcileConfig.from_env(),
        outbound=outbound,
        spawnctl=spawnctl,
        # Fleet watches consume the observations from this pass.
        on_reconcile_tick=lambda: run_reconcile_callbacks(watch_wake.tick),
    )
    attach_reconciler_reactions(reconciler)
    server.reconciler = reconciler

    # Daff seat recovery: daemon-owned respawn of the Daff assistant only.  The primary
    # is never recovered (the hook declines non-Daff rows).  Enabled only when
    # the daff composite is configured.
    if assistant_composites.get("daff") is not None and assistant_composites["daff"].config.enabled:
        import uuid as _uuid
        from recovery import DaffRecovery

        async def _tell_primary_degraded(text: str) -> None:
            primary = assistant_composites.get(primary_assistant_name())
            if primary is None:
                return
            tell_id = f"daff-degraded-{_uuid.uuid4().hex}"
            delivered = await server._deliver_composite_tell(
                primary, primary.config.stream_id, "daemon:recovery", text, tell_id, "",
            )
            if delivered is None:
                await store.enqueue_composite_tell(
                    name=primary.config.name, tell_id=tell_id,
                    from_stream_id="daemon:recovery", body=text, request_id="",
                )

        daff_recovery = DaffRecovery(
            sessions=sessions, spawnctl=spawnctl, store=store, local_host=args.local_host,
            composites=lambda: assistant_composites,
            flush_composite_tells=server._flush_composite_tells,
            tell_primary=_tell_primary_degraded,
            startup_prompt=os.environ.get("PENTACLE_ASSISTANT_DAFF_STARTUP_PROMPT", "")
            or "You are Daff, the operator's always-on assistant. Read your startup context and resume.",
        )
        reconciler.on_protected_dead = daff_recovery.on_dead
        server.daff_recovery = daff_recovery

    # Bound-seat restore for the primary direct-primary composite.  The owner
    # always exists so an operator `assistant.restore` works; it creates
    # episodes on its own only when PENTACLE_ASSISTANT_AUTO_RESTORE=1.
    if assistant_composite.config.enabled:
        import assistant_restore as _assistant_restore
        from assistant_authority_restore import AuthorityRestore

        authority_flag = os.environ.get('PENTACLE_AUTHORITY_RESTORE', '1').strip()
        if authority_flag not in ('0', '1'):
            raise ValueError('PENTACLE_AUTHORITY_RESTORE must be 0 or 1')
        server.authority_restore = AuthorityRestore(
            server, enabled=authority_flag == '1',
            inhibit_path=Path(args.db).with_name('authority-restore.inhibit') if args.db != ':memory:' else None,
        )

        async def _deliver_restore_notice(
            composite, text: str, tell_id: str, *, from_stream_id: str = _assistant_restore.NOTICE_FROM,
        ) -> str:
            return await _deliver_composite_notice(
                server, store, composite, text, tell_id, from_stream_id=from_stream_id,
            )

        _restore_fault, _restore_ps = _assistant_restore.test_hooks(os.environ)
        server.assistant_restore = _assistant_restore.AssistantRestore(
            store=store, sessions=sessions, spawnctl=spawnctl, composite=assistant_composite,
            local_host=args.local_host, auto_enabled=auto_restore_enabled,
            inhibit_path=(
                Path(args.db).with_name(_assistant_restore.INHIBIT_FILE_NAME)
                if args.db != ":memory:" else None
            ),
            flush_composite_tells=server._flush_composite_tells,
            deliver_notice=_deliver_restore_notice, broadcast=server.broadcast,
            ps_runner=_restore_ps, fault=_restore_fault,
            notify=notify,
        )
        assistant_composite.input_death_proof = server.assistant_restore.input_death_proof
        server.assistant_model = AssistantModel(server)

    usage_state_path = (
        Path(args.db).with_name("usage_state.json")
        if args.db != ":memory:"
        else None
    )
    limits_publisher = UsageStatePublisher(server.broadcast, state_path=usage_state_path)
    server.limits = limits_publisher

    # Close the spawn gate BEFORE binding: from the instant the port accepts,
    # a spawn could arrive, and it must wait for reconciliation rather than race
    # it (QA #18). Every other verb still serves immediately once bound.
    server.spawn_ready.clear()
    # Same for the inventory: `list_sessions` waits out the boot adoption window
    # (below) rather than serve an empty inventory that would blank the UI of a
    # restarted daemon's live sessions (B10). Set once `refresh()` returns.
    server.inventory_ready.clear()
    # Listen immediately, but do not greet a client with partial boot state.
    server.bootstrap_ready.clear()

    # 1. BIND FIRST. Nothing above this line may block on I/O.
    port = await server.bind(start_serving=False)
    # Install the shutdown handler immediately after bind, BEFORE the blocking
    # init below. A SIGTERM during boot must trigger the graceful path (set the
    # stop future), not the default disposition that kills the process (rc=-15);
    # boot still finishes, then `await stop` returns at once and shutdown runs.
    stop = asyncio.get_running_loop().create_future()
    _request_stop = stop_requester(server, stop)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, _request_stop)
        except NotImplementedError:  # pragma: no cover - non-POSIX
            signal.signal(sig, _request_stop)

    await server.start_serving()
    # Every listener must accept connections before announcing readiness.
    # Flush both generation records before yielding to client handlers.
    _emit_boot_marker(binds[0], port)

    # 2. Init that may block goes after the accept loop is live. The lifted CRUD
    #    stores open their own DBs (PRAGMA integrity_check, WAL) + blob dirs off
    #    the loop; they start CONCURRENTLY with inventory adoption so a tier-0
    #    `prompt.*` verb is ready in ~ms rather than behind the tmux reconcile.
    #    Verbs arriving before their store is up park on a bounded readiness gate
    #    (never error); `hello`'s snapshot tolerates an unopened store.
    watchdog.start(asyncio.get_running_loop())
    startup_phase_started = time.monotonic()
    await open_store(store, stop)
    await server.thread_ledger.initialize()
    # Bind evidence and notice guards while schedule verbs are still gated.
    if store.schedule_schema_health == "ok":
        await window_schedule.initialize_reviews(outbound)
    if server.retro_guidance is not None:
        # Before the outbound queue drains and until it completes, the verbs and the guidance guard fail closed.
        try:
            await server.retro_guidance.initialize()
        except Exception:  # noqa: BLE001 - stay closed rather than stop the daemon
            log.exception("retro guidance tables could not be initialised; its verbs stay unavailable")
    log.info("startup phase=store_start duration_s=%.6f", time.monotonic() - startup_phase_started)
    if server.authority_restore is not None:
        await server.authority_restore.initialize()
    await store.mark_work_index_pending()
    await account_runtime.start()
    startup_phase_started = time.monotonic()
    for _composite in assistant_composites.values():
        if _composite.config.enabled:
            await _composite.load_binding()
    log.info("startup phase=bindings duration_s=%.6f", time.monotonic() - startup_phase_started)
    # Direct-binding mode: the legacy grant becomes policy-only (audited once).
    await store.lifecycle_authority_activate()
    # A refusal that is stored without its stop holds its agent and thread before anything takes up work.
    await routing_integrity.catch_up()
    await server.host_transfer.start()
    if store.schedule_schema_health == "ok":
        window_schedule.mark_store_ready()
    else:
        window_schedule.mark_store_failed()
    startup_phase_started = time.monotonic()
    await lifecycle.start()
    log.info("startup phase=lifecycle duration_s=%.6f", time.monotonic() - startup_phase_started)
    startup_phase_started = time.monotonic()
    for _name, _composite in assistant_composites.items():
        if not _composite.config.enabled:
            continue
        projection = await _composite.ensure_projection()
        recovery = await _composite.recover()
        log.info(
            "assistant composite projection ready name=%s stream=%s generation=%s recovery=%s",
            _name,
            projection.get("stream_id") if projection else "",
            projection.get("session_generation") if projection else "",
            recovery,
        )
    log.info("startup phase=composite_recovery duration_s=%.6f", time.monotonic() - startup_phase_started)
    # B10 re-adoption FIRST and uncontended: the inventory is rebuilt from the
    # persisted open rows before anything else competes for the loop, so a
    # restarted daemon serves `list_sessions` with its live sessions promptly.
    # Panes are never touched here — a restart must cause zero session deaths.
    startup_phase_started = time.monotonic()
    adopted = await sessions.refresh()
    log.info("startup phase=adoption duration_s=%.6f", time.monotonic() - startup_phase_started)
    # Establish the dedup baseline only after boot adoption. Priming when _inv
    # is empty would turn the first periodic no-op into a spurious snapshot.
    inventory_emitter.prime()
    log.info("adopted %d open session(s)", adopted)
    # The recovery job's first pass, before its first sleep, resolves waiters
    # left by a crash. It runs alongside the rest of boot, never ahead of readiness.
    awaiter_task = None
    if not args.disable_awaiter_resolution:
        acfg = AwaiterResolutionConfig.from_env()
        awaiter_task = asyncio.create_task(
            AwaiterResolutionJob(server.ledger, acfg).run_forever(),
            name="awaiter-resolution",
        )
    # Inventory is populated from persisted rows: `list_sessions` may serve.
    server.inventory_ready.set()
    # Keep the bind-first startup rule: git I/O happens only after the accept
    # loop, durable store, and initial inventory are live, so boot-SHA capture
    # cannot widen an existing readiness window. The value is captured once and
    # later compared read-only against the deploy-owned kv target on verdicts
    # and maintenance ticks.
    startup_phase_started = time.monotonic()
    event_push.set_daemon_sha(await asyncio.to_thread(_resolve_runtime_sha))
    server.runtime_sha = event_push.daemon_sha
    assistant_composite.front_desk_digest.served_revision = event_push.daemon_sha
    log.info("startup phase=sha_resolution duration_s=%.6f", time.monotonic() - startup_phase_started)
    server.bootstrap_ready.set()
    work_lanes.start()  # Presentation refresh follows adopted inventory and SHA.
    if event_push.daemon_sha:
        log.info("event.push boot daemon SHA: %s", event_push.daemon_sha)
    else:
        log.warning("event.push could not read boot daemon SHA; pin drift is unavailable")
    # The lifted CRUD stores then open concurrently with the tmux reconcile.
    lifted = asyncio.gather(notify.start(), blobs.start(), assets.start(), chat_videos.start())
    # A spawn interrupted between `tmux new-session` and the row write left a
    # live pane with no row. Settle those intents now that the inventory is
    # loaded: adopt the ones whose pane survived, release the rest, and roll
    # back only an ownership-fenced pane whose session-row registration fails.
    log.info("spawn intents: %s", await spawnctl.reconcile_spawn_intents())
    await run_reconcile_callbacks(watch_wake.missed_wake_alarm)
    await watch_wake.tick()
    # Reconciliation has settled the inventory and every interrupted intent, so
    # a new spawn can no longer race it: open the spawn gate (QA #18).
    open_spawn_gate(server)
    if assistant_config.enabled and server.lane_rulings is not None:
        await server.lane_rulings.start()
    await lifted  # both are fast; ensure done before the background tasks below
    await assets.recover_submits()
    await server.configure_error_alerts(outbound, alerts)
    # The ledger's start ran before the sink existed; announce its outcome now.
    try:
        await server.thread_ledger.announce_initialize(alerts, boot_id=lifecycle.instance_id)
    except Exception:
        log.exception("subsystem=thread_ledger action=init_announce_failed")
    # One restart notice per process: capture the open-seat snapshot now, then
    # probe/compose/deliver in a daemon-owned task so no startup worker waits.
    restart_task = None
    if assistant_composite.config.enabled:
        restart_task = await _start_restart_notice(
            enabled=restart_notice_enabled, store=store, composite=assistant_composite,
            deliver=_deliver_restore_notice,
            probe=lambda host, name: (
                tmux if host == args.local_host else hosts.tmux_for(host)).session_state(name),
            notify=notify, instance_id=lifecycle.instance_id, daemon_sha=event_push.daemon_sha,
        )
    work_lanes.refresh()  # Re-hand any opening persisted before the core was ready.

    # 3. Background tasks start last, each under the loop rules
    #    (cadence, per-pass cap, backoff, kill switch).
    tasks: list[asyncio.Task] = [asyncio.create_task(watchdog.run_consumer(), name="stall-handoff")]
    for composite in assistant_composites.values():
        if composite.enabled:
            tasks.append(asyncio.create_task(composite.run_direct_delivery_reconciliation(),
                                             name="assistant-direct-delivery"))
    tasks.append(asyncio.create_task(server.desk_heartbeat.run_forever(), name="heartbeat-silence"))
    if restart_task is not None:
        tasks.append(restart_task)
    try:
        tasks.append(await server.start_consent())
    except (OSError, ValueError) as exc:
        log.error("consent initialization failed: %s", type(exc).__name__,
                  extra={"subsystem": "consent", "bug_ref": "mobile_faceid_privileged_consent_2026_09"})
    tasks.append(asyncio.create_task(
        _run_machine_stats(server, args.local_host), name="machine-stats"))
    if server.gate_queue.peers is not None:
        # Peer gate rows end and clean up even when no launcher is left to poll.
        tasks.append(asyncio.create_task(server.gate_queue.run_reconciler(), name="gate-peer-reconcile"))
    if not args.disable_window_schedule and window_schedule.schema_health == "ok":
        tasks.append(asyncio.create_task(window_schedule.run_forever(), name="window-schedule"))
    if not args.disable_outbound_notices:
        ocfg = outbound.config
        tasks.append(asyncio.create_task(outbound.run_forever(), name="outbound-notices"))
        log.info(
            "outbound-notices: every %.1fs, cap %d notices/pass, lease %.1fs, max attempts %d",
            NOTICE_INTERVAL_S,
            NOTICE_MAX_PER_PASS,
            ocfg.lease_s,
            ocfg.max_attempts,
        )
    if awaiter_task is not None:
        tasks.append(awaiter_task)
        # The web gate reads this line as "error alerts configured"; keep it here.
        log.info(
            "awaiter-resolution: every %.0fs, cap %d rows/pass",
            acfg.interval_s, acfg.max_per_pass,
        )
    if not args.disable_retention:
        cfg = RetentionConfig.from_env()
        cfg.blob_root = Path(args.blob_root)
        tasks.append(asyncio.create_task(assemble_retention(store, cfg, chat_videos).run_forever(), name="retention"))
        log.info("retention: every %.0fs, cap %d rows/pass", cfg.interval_s, cfg.max_rows_per_pass)
    # Structured transcript ingest owns local transcript event persistence and
    # activity.
    ingest = None
    if not args.disable_ingest:
        icfg = IngestConfig.from_env()
        async def broadcast_ingest(frame):
            digest = assistant_composite.front_desk_digest
            event = frame.get("event") if frame.get("type") == "chat.event" else None
            if (digest.mode == "on" and isinstance(event, dict)
                    and event.get("kind") in {"USER", "TELL"}
                    and digest.matches(event.get("stream_id") or frame.get("stream_id"))):
                digest.signal.wake()
            await server.broadcast(frame)

        ingest = Ingest(store, sessions, tmux, broadcast_ingest,
                        local_host=args.local_host, recent_limit=RECENT_LIMIT, config=icfg,
                        routing_integrity=routing_integrity,
                        inventory_emitter=inventory_emitter,
                        provenance=provenance_sink, alerts=alerts,
                        started_monotonic=daemon_started_monotonic)
        ingest.codex_guard = codex_guard
        attach_ingest_reactions(ingest, presence)
        from usage_child_local import LocalChildUsage
        local_child_usage = LocalChildUsage(store, sessions, ingest, local_host=args.local_host)
        ingest.hooks.on_child_usage_ready = local_child_usage.wake
        tasks.append(asyncio.create_task(local_child_usage.run_forever(), name='usage-child-local'))
        # S2 PR 2: send and tell proof waiters read the queue map, hint the
        # ingest task and wake on its commit signal.
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        send_counter.pending_probe = store.pending_send_receipt_counts
        comms.submission_proof.proof_wake = ingest.proof_wake
        ingest.queue_map.on_unclaimed = comms.promote_queued_send
        comms.broadcast = server.broadcast
        tasks.append(asyncio.create_task(ingest.run_forever(), name="ingest"))
        log.info("ingest: every %.1fs, cap %d events/pass", icfg.interval_s, icfg.max_events_per_pass)

    mirror = None
    if not args.disable_mirror:
        mirror = Mirror(
            store, sessions, tmux, server.broadcast, local_host=args.local_host,
            config=mcfg, inventory_emitter=inventory_emitter,
        )
        tasks.append(asyncio.create_task(mirror.run_forever(), name="mirror"))
        log.info("mirror: every %.1fs, one batched liveness pass", mcfg.interval_s)

    # The host probe pool: bounded workers, per-host timeout + circuit breaker,
    # cadence, backoff, kill switch (`--disable-hosts`). An offline peer never
    # stalls the loop — each probe is a bounded subprocess behind a semaphore.
    if hosts.peers and not args.disable_hosts:
        tasks.append(asyncio.create_task(hosts.run_forever(), name="hosts"))
        log.info("hosts: %d peer(s), probe every %.0fs, breaker after %d fails",
                 len(hosts.peers), hosts.cfg.interval_s, hosts.cfg.breaker_threshold)
    server.ledger.routing_integrity = routing_integrity
    tasks.append(asyncio.create_task(codex_guard.run_forever(), name="codex-guard"))

    # Durable row↔presence reconciliation. The pass includes the remote
    # presence observation, so a reachable peer with no tmux server is distinct
    # from SSH-unreachable and only the former can cross the death threshold.
    if not args.disable_reconciler:
        rcfg = reconciler.cfg

        async def maintenance_loop():
            # A presence pass can take minutes. One task owns these periodic
            # calls, with no overlap or catch-up bursts after a slow tick.
            callbacks = [event_push.check_pin_drift, capacity_retry.tick,
                         account_runtime.tick, queued_send_now.tick]
            if server.assistant_restore is not None:
                callbacks.append(server.assistant_restore.tick)
            if server.assistant_model is not None:
                callbacks.append(server.assistant_model.tick)
            while True:
                await run_reconcile_callbacks(*callbacks)
                await asyncio.sleep(rcfg.interval_s)

        tasks.append(asyncio.create_task(reconciler.run_forever(), name="reconciler"))
        tasks.append(asyncio.create_task(maintenance_loop(), name="maintenance"))
        log.info("reconciler: every %.0fs, cap %d rows/pass, threshold %d checks",
                 rcfg.interval_s, rcfg.max_rows_per_pass, rcfg.threshold_checks)
        tasks.append(asyncio.create_task(watch_wake.run_forever(), name="watch-wake"))
        # Fast working-state refresh: the reconcile sweep is the sole working
        # owner but runs only every ~60s, so a short turn never surfaces. This
        # loop drives that same owner for hot streams (an in-flight turn) on a
        # tight cadence. Kill switch: PENTACLE_WORKING_REFRESH_INTERVAL_S<=0.
        if presence is not None and presence.cfg.working_refresh_interval_s > 0:
            tasks.append(asyncio.create_task(
                presence.working_refresh_loop(), name="working-refresh"))
            log.info("working-refresh: every %.1fs, hot streams only (active<=%.0fs)",
                     presence.cfg.working_refresh_interval_s, presence.cfg.working_active_ttl_s)
    if not args.disable_notification_expiry:
        expiry = NotificationExpiry(notify, interval_s=args.notification_expiry_interval_s)
        tasks.append(asyncio.create_task(expiry.run_forever(), name="notification-expiry"))
    # One bounded nudge cadence: context crossings include hidden children;
    # title/card reminders retain their visible top-level filter. Notify owns
    # the parentless operator route; the existing kill switch disables both.
    if not args.disable_nudges:
        nudge_cfg = NudgeConfig.from_env()
        tasks.append(asyncio.create_task(
            NudgeJob(
                sessions,
                comms,
                store,
                nudge_cfg,
                notify=notify,
                outbound=outbound,
                broadcast=server.broadcast,
            ).run_forever(), name="nudges"))
        log.info("nudges: every %.0fs, cap %d/pass, cooldown %.0fs",
                 nudge_cfg.interval_s, nudge_cfg.max_per_pass, nudge_cfg.cooldown_s)
    # Usage limits: watch the externally collected usage_state.json and publish
    # limits.update on change (no probing, no on-loop fsync — see usage_publisher).
    if not args.disable_usage_state_publisher:
        tasks.append(asyncio.create_task(limits_publisher.run_forever(), name="usage-state-publisher"))

    # One-shot schema work starts after bootstrap and drains with the other tasks.
    tasks.append(asyncio.create_task(store.build_lookup_indexes(), name="lookup-indexes"))
    task_watch = FeatureTaskWatch(alerts, boot_id=lifecycle.instance_id, ledger=server.thread_ledger)
    task_watch.watch(tasks)
    await stop
    task_watch.stop()
    log.info("shutdown requested")
    await shutdown(
        ShutdownBudget(configured_budget_s()),
        server=server, spawnctl=spawnctl, tasks=tasks, composites=list(assistant_composites.values()),
        lane_rulings=server.lane_rulings, notify=notify, assets=assets, lifecycle=lifecycle, store=store,
        watchdog=watchdog,
    )
    return 0


#: How much earlier than its shutdown step Server.close's own waits must end.
SERVER_CLOSE_MARGIN_S = 0.1
#: A cold open of a large store reads for tens of seconds on a busy disk.
STORE_OPEN_TIMEOUT_S = 120.0
STORE_OPEN_TURN_S = 1.0
#: How long shutdown lets admitted input finish before stopping anything else.
SHUTDOWN_INPUT_DRAIN_S = 5.0


async def shutdown(budget: ShutdownBudget, *, server, spawnctl, tasks, composites, lane_rulings,
                   notify, assets, lifecycle, store, watchdog=None) -> None:
    """Bounded, cancellation-aware shutdown (B14) under one absolute deadline:
    every step gets min(its cap, what remains), and an overrunning step is
    abandoned, so the store stops before launchd's SIGKILL. Never touches
    panes (B10)."""
    # The stop transition (normally already made by the signal handler):
    # refuse new input retryably and close spawn admission. Then let input
    # already admitted (its pre-input record may be committed) paste and
    # record its outcome while every dependency below still runs. The wait
    # takes at most a third of the budget, and ends a little before its step
    # does, so stuck input never starves the steps below.
    server.begin_stopping()
    if hasattr(server, "drain_input"):
        drain_s = min(SHUTDOWN_INPUT_DRAIN_S, budget.remaining() / 3)
        await budget.step("input-drain", server.drain_input(max(0.0, drain_s - SERVER_CLOSE_MARGIN_S)),
                          cap=drain_s)
    # Restart continuity: spawn admission closed above; hand every in-flight
    # admitted spawn to durable state while the store still runs.
    if getattr(server, "queued_send_now", None) is not None:
        await budget.step("queued-send-now", server.queued_send_now.close(), cap=2.0)
    if getattr(server, "account_runtime", None) is not None:
        await budget.step("account-runtime", server.account_runtime.stop(), cap=3.0)
    await budget.step("spawn-drain", spawnctl.drain_background_spawns(
        timeout_s=budget.remaining(SHUTDOWN_SPAWN_DRAIN_S)), cap=SHUTDOWN_SPAWN_DRAIN_S)
    if getattr(server, "work_lanes", None) is not None:
        await budget.step("work-index", server.work_lanes.stop(), cap=3.0)
    # Background tasks stop before the store does, so none is mid-submit when
    # the worker thread goes away.
    for task in tasks:
        task.cancel()
    if tasks:
        await budget.step("background-tasks", asyncio.wait(tasks), cap=5.0)
    for composite in composites:
        await budget.step("composite", composite.stop(), cap=2.0)
    if lane_rulings is not None:
        await budget.step("lane-rulings", lane_rulings.stop(), cap=2.0)
    if getattr(server, 'authority_restore', None) and server.authority_restore.task:
        await budget.step('authority-restore', asyncio.gather(server.authority_restore.task, return_exceptions=True), cap=2.0)
    # Server.close's own waits end a little before its step does, so a stalled
    # wait still leaves time to close both listeners rather than be abandoned.
    server_s = budget.remaining(8.0)
    await budget.step("server", server.close(deadline=time.monotonic() + max(0.0, server_s - SERVER_CLOSE_MARGIN_S)),
                      cap=8.0)
    if getattr(server, "chat_videos", None) is not None:
        await budget.step("chat-videos", server.chat_videos.stop(), cap=3.0)
    ledger = getattr(server, "thread_ledger", None)
    shadow = getattr(ledger, "shadow", None)
    if shadow is not None:
        await budget.step("thread-delivery-shadow", shadow.stop(), cap=2.0)
    await budget.step("notify", notify.stop(), cap=2.0)
    await budget.step("assets", assets.stop(), cap=2.0)
    await budget.step("lifecycle", lifecycle.stop(reason="signal"), cap=2.0)
    if watchdog is not None:
        await budget.step("loop-progress", watchdog.stop(), cap=2.5)
    # Store.stop joins a thread, so it runs off the loop under the same
    # absolute deadline and the loop stays schedulable. A wait that expires or
    # is cancelled leaves the worker owning SQLite; Store.stop logs whether its
    # teardown completed (F11).
    store_deadline = time.monotonic() + budget.remaining(5.0, reserved=False)
    stop_task = asyncio.ensure_future(asyncio.to_thread(
        lambda: store.stop(timeout=max(0.0, store_deadline - time.monotonic()))))
    done, _ = await asyncio.wait({stop_task}, timeout=max(0.0, store_deadline - time.monotonic()))
    if not done:
        stop_task.add_done_callback(lambda task: task.cancelled() or task.exception())
        log.warning("shutdown store stop exceeded its deadline; worker may still own the database")
    elif stop_task.exception() is not None:
        log.error("store stop failed", exc_info=stop_task.exception())
    if budget.abandoned:
        log.warning("shutdown abandoned steps after the budget: %s", ", ".join(budget.abandoned))
    send_counter.flush(time.monotonic(), force=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(getattr(logging, str(args.log_level).upper(), logging.INFO), daemon=True)
    return run_bounded(run(args))


#: Loop teardown after shutdown returns. asyncio.run() would wait without bound
#: for leftover tasks, so a task that ignores cancellation could hold the
#: process open past launchd's 20 s window.
LOOP_TEARDOWN_GRACE_S = 0.5


def run_bounded(coro) -> int:
    """asyncio.run(), except loop teardown waits at most LOOP_TEARDOWN_GRACE_S
    for leftover tasks; the shutdown budget has already been spent."""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        result = loop.run_until_complete(coro)
        leftovers = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in leftovers:
            task.cancel()
        if leftovers:
            loop.run_until_complete(asyncio.wait(leftovers, timeout=LOOP_TEARDOWN_GRACE_S))
        return result
    finally:
        asyncio.set_event_loop(None)
        loop.close()


if __name__ == "__main__":
    sys.exit(main())
