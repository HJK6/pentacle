"""Pin-drift alert episodes for the event.push sink.

The sink reports each version verdict; this raises an episode on an
authenticated rejection and clears it on convergence. Moved from
`event_push.py` (D5 reactions P7); the observation is not durable.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from typing import Any

#: Minimum seconds between repeated alerts for one host.
STALE_ALERT_MIN_INTERVAL_S = 300.0


class PinDrift:
    """One sink's pin-drift episodes; `alerts` and `daemon_sha` are read from the sink."""

    def __init__(self, event_push: Any) -> None:
        self.event_push = event_push
        self._last_alert: dict[tuple[str, str], float] = {}
        self._pin_drift_lock = asyncio.Lock()

    @property
    def alerts(self) -> Any:
        return self.event_push.alerts

    @property
    def daemon_sha(self) -> str:
        return self.event_push.daemon_sha

    async def record(self, host: str | None, target: str | None, mismatch: bool) -> None:
        if self.alerts is None:
            return
        prefix = "pin_drift:" + (hashlib.sha256(host.encode()).hexdigest()[:16] + ":" if host else "")
        sink = getattr(self.alerts, "sink", None)
        async with self._pin_drift_lock:
            rows = await sink._error_rows() if sink is not None else []
            active = [row["error_context"] for row in rows
                      if row["error_context"]["family"] == "integrity"
                      and row["error_context"]["code"] == "pin_drift"
                      and row["error_context"]["condition"] == "active"
                      and row["error_context"]["principal"] == "daemon:" + str(sink.server.local_host)
                      and row["error_context"]["episode_id"].startswith(prefix)]
            fields = {"pinned_sha": target, "daemon_sha": self.daemon_sha}
            if mismatch:
                identity = hashlib.sha256(f"{target}\0{self.daemon_sha}".encode()).hexdigest()[:40]
                episode = active[0]["episode_id"] if active else prefix + identity + ":" + uuid.uuid4().hex
                await self._maybe_alert("pin_drift", host, episode_id=episode, **fields)
            else:
                for ctx in active:
                    # Equality clears a changed pin, not a still-rejected peer at that pin.
                    if host is None and ":" + hashlib.sha256(f"{target}\0{self.daemon_sha}".encode()).hexdigest()[:40] + ":" in ctx["episode_id"]:
                        continue
                    await self.alerts.record("pin_drift", host=host or "daemon", condition="recovered",
                                             episode_id=ctx["episode_id"], **fields)
                    self._last_alert.pop(("pin_drift", ctx["episode_id"]), None)

    async def _maybe_alert(self, kind: str, host: str, **fields: object) -> None:
        now = time.time()
        key = (kind, str(fields.get("episode_id") or host or "?"))
        last = self._last_alert.get(key, 0.0)
        if now - last < STALE_ALERT_MIN_INTERVAL_S:
            return
        self._last_alert[key] = now
        if self.alerts is not None:
            await self.alerts.record(kind, host=host, **fields)
