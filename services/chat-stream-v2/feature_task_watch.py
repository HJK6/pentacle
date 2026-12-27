"""feature_task_watch.py — one done-callback for the daemon's long-lived tasks.

A watched task must never finish before shutdown. When one raises or returns
early, the watch logs it and records one typed `feature_task_died` fact through
the configured error-alert sink. Shutdown cancellation is silent, and the
heartbeat's deliberate return on an unavailable thread ledger is left to the
ledger's own initialize alert, so one incident is reported once.
"""

from __future__ import annotations

import asyncio
import logging

from error_adapters import ErrorFact

log = logging.getLogger("chat_streamd_v2.feature_task_watch")

FAMILY = "daemon_feature"
CODE = "feature_task_died"
HEARTBEAT = "heartbeat-silence"

#: Task names (main.py) that run until shutdown. One-shot tasks stay off.
WATCHED = frozenset({
    "stall-handoff", HEARTBEAT, "consent-expiry", "machine-stats", "gate-peer-reconcile",
    "window-schedule", "outbound-notices", "awaiter-resolution", "retention", "ingest",
    "mirror", "hosts", "reconciler", "maintenance", "working-refresh", "notification-expiry", "nudges",
    "usage-state-publisher", "watch-wake",
})


class FeatureTaskWatch:
    def __init__(self, alerts, *, boot_id: str, ledger=None) -> None:
        self.alerts = alerts
        self.boot_id = boot_id
        self.ledger = ledger
        self.stopping = False
        self._emits: set[asyncio.Task] = set()

    def watch(self, tasks) -> list[str]:
        """Attach the callback to every listed task; returns the watched names."""
        names = []
        for task in tasks:
            if task.get_name() in WATCHED:
                task.add_done_callback(self._done)
                names.append(task.get_name())
        log.info("subsystem=feature_task_watch action=watching tasks=%s", ",".join(sorted(names)))
        return names

    def stop(self) -> None:
        """Shutdown has begun; anything that ends from here on is expected."""
        self.stopping = True

    def _done(self, task: asyncio.Task) -> None:
        name = task.get_name()
        if task.cancelled() or self.stopping:
            return
        exc = task.exception()
        if exc is not None:
            log.error("subsystem=%s action=task_died", name, exc_info=exc)
        elif name == HEARTBEAT and not getattr(self.ledger, "available", True):
            log.info("subsystem=%s action=task_returned reason=thread_ledger_unavailable", name)
            return
        else:
            log.error("subsystem=%s action=task_returned", name)
        fact = ErrorFact(FAMILY, CODE, f"{self.boot_id}:{name}")
        emit = asyncio.ensure_future(self.alerts.error(fact))
        self._emits.add(emit)
        emit.add_done_callback(self._emitted)

    def _emitted(self, emit: asyncio.Task) -> None:
        self._emits.discard(emit)
        if not emit.cancelled() and emit.exception() is not None:
            log.error("subsystem=feature_task_watch action=alert_failed", exc_info=emit.exception())
