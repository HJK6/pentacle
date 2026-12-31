"""Display-only worked time: one background ledger pass per thirty-minute TTL."""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)


def worked_from_time(metrics: dict | None, as_of: str) -> dict | None:
    if metrics is None:
        return None
    elapsed = metrics["elapsed_delivery_h"]
    active = [metrics.get(key, {}).get("value") for key in ("activity_proxy_h", "codex_activity_proxy_h")]
    values = [value for value in active if value is not None]
    return {"elapsed_h": elapsed.get("elapsed_so_far_h") if elapsed["censored"] else elapsed.get("value_h"),
            "censored": elapsed["censored"], "active_h": sum(values) if values else None,
            "seats": metrics["seats"], "qa_rounds": metrics["qa_rounds"], "as_of": as_of}


def read_worked(spec_ids: set[str], data_dir: Path, work_root: Path, now: float) -> dict:
    # Lazy import stays in the worker, including the CLI rollup's module setup.
    from tools.usage_rollup import batched_time_metrics
    from _shared.usage_time import iso
    return {spec: worked_from_time(metrics, iso(now)) for spec, metrics in
            batched_time_metrics(spec_ids, data_dir=data_dir, work_root=work_root, now=now).items()}


async def _read_in_process(spec_ids, data_dir, work_root, now):
    # Building and releasing the ledger can hold the interpreter for seconds.
    # Only the requested ids and the final display values cross the pipes.
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).resolve()), str(data_dir), str(work_root), str(now),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await child.communicate(json.dumps(list(spec_ids)).encode())
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
            await child.communicate()
    if child.returncode:
        raise RuntimeError(f"worked-time worker exited with {child.returncode}")
    return json.loads(output)


class WorkedCache:
    def __init__(self, data_dir: Path | None, work_root: Path | None, *,
                 changed: Callable[[], None], reader=None, clock=time.monotonic,
                 wall_clock=time.time, ttl_s=1800.0, timeout_s=None, initial_delay_s=120.0):
        self.data_dir, self.work_root = data_dir, work_root
        self.changed, self.reader, self.clock, self.wall_clock = changed, reader, clock, wall_clock
        self.ttl_s = ttl_s
        # A large ledger can take more than a minute. Bound it by the next pass.
        self.timeout_s = ttl_s if timeout_s is None else timeout_s
        self.values: dict[str, dict | None] = {}
        self._due = self.clock() + initial_delay_s
        self._task: asyncio.Task | None = None
        self._worker: asyncio.Task | None = None

    def needs_refresh(self) -> bool:
        """Keep the complete lane census on the same TTL as the ledger read."""
        return (self.data_dir is not None and self.work_root is not None and self.clock() >= self._due
                and (self._task is None or self._task.done())
                and (self._worker is None or self._worker.done()))

    def refresh(self, spec_ids: set[str]) -> None:
        """Schedule from the inventory drain; reads only ever see the cached pass."""
        if not self.needs_refresh():
            return
        self._due = self.clock() + self.ttl_s
        if not spec_ids:
            self.values = {}
            return
        self._task = asyncio.create_task(self._refresh(spec_ids))

    async def _refresh(self, spec_ids: set[str]) -> None:
        args = spec_ids, self.data_dir, self.work_root, self.wall_clock()
        try:
            if self.reader is None:
                work = _read_in_process(*args)
            else:
                # Injected synchronous readers cannot be cancelled. Prevent overlap.
                self._worker = asyncio.create_task(asyncio.to_thread(self.reader, *args))
                self._worker.add_done_callback(lambda task: None if task.cancelled() else task.exception())
                work = asyncio.shield(self._worker)
            values = await asyncio.wait_for(work, self.timeout_s)
        except Exception:
            log.warning("work lane worked-time pass unavailable", exc_info=True)
            values = {spec: self.values.get(spec) for spec in spec_ids}
        self.values = values
        self.changed()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    data, root, now = sys.argv[1:]
    json.dump(read_worked(set(json.load(sys.stdin)), Path(data), Path(root), float(now)), sys.stdout)
