"""An idle capture loop re-sends no session inventory and rebuilds no lane inventory.

The capture clocks stay current on the row for the lane safety check, the cap
monitor and watch-wake; a real change still pushes one frame at once.
"""
from __future__ import annotations

import ast
import asyncio
import json
import types
from pathlib import Path

import pytest

from account_cap_monitor import CapMonitor
from inventory import InventoryEmitter
from presence import PresenceConfig, RemotePresence
from store_work_lanes import _LaneActivitySnapshot
from watch_wake import WatchWake
from work_lanes_projection import WorkLanesInventory
from test_remote_presence import LOCAL, _FakeHosts, _FakeTmux, _observe_and_apply, _sessions_with

N, PASSES, GEN = 20, 30, "g1"
IDLE, WORKING = "ready\n❯\n", "ready\n❯\nWorking (3s · thinking)\n"
SIDS = [f"{LOCAL}:v2-idle{i:02d}" for i in range(N)]


class _Panes(_FakeTmux):
    def __init__(self):
        super().__init__((0, "".join(f"{sid.split(':')[1]}\t{100 + i}\n" for i, sid in enumerate(SIDS))))
        self.panes = {}

    async def capture_checked(self, name, **kwargs):
        return True, self.panes.get(name, IDLE)


class Rig:
    """Presence, the shared emitter, main.py's lane wrapper and a counted lane inventory."""

    def __init__(self, min_interval_s=0.0):
        self.sessions = _sessions_with([{
            "host": LOCAL, "session_name": sid.split(":")[1], "stream_id": sid, "provider": "codex",
            "status": "open", "session_generation": GEN} for sid in SIDS])
        self.tmux, self.inventory, self.rebuilds, self.clock = _Panes(), [], 0, {"ms": 1_000_000}

        async def broadcast(frame):
            if frame["type"] == "session.inventory":
                self.inventory.append(len(json.dumps(frame, separators=(",", ":"))))
        self.emitter = InventoryEmitter(self.sessions, broadcast, min_interval_s=min_interval_s)
        self.presence = RemotePresence(
            self.sessions, _FakeHosts(LOCAL, {LOCAL: self.tmux}, online={LOCAL: True}), broadcast=broadcast,
            inventory_emitter=self.emitter, config=PresenceConfig(preview_cache_ttl_s=0, preview_max_rows_per_pass=N))
        self.presence._now_ms = lambda: self.clock["ms"]
        self.store = self.sessions.store; self.store.start()
        self.lanes = WorkLanesInventory(self.store, self.sessions, broadcast, refresh_min_s=0)
        snapshot = self.store.work_lane_snapshot

        async def counted_snapshot(*args, **kwargs):
            self.rebuilds += 1
            return await snapshot(*args, **kwargs)
        self.store.work_lane_snapshot = counted_snapshot
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text())
        wrapper = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                       and node.name == "_emit_sessions_and_lanes")
        namespace = {"_session_emit": self.emitter.emit_if_changed, "work_lanes": self.lanes}
        exec(compile(ast.Module(body=[wrapper], type_ignores=[]), "main.py", "exec"), namespace)
        self.emitter.emit_if_changed = namespace["_emit_sessions_and_lanes"]

    async def capture_pass(self):
        self.clock["ms"] += 2_000
        await _observe_and_apply(self.presence)
        while self.lanes._task is not None and not self.lanes._task.done():
            await self.lanes._task

    async def primed(self):
        await self.capture_pass()
        self.inventory.clear(); self.rebuilds = 0
        return self


def run(body, **kwargs):
    async def go():
        rig = await Rig(**kwargs).primed()
        try:
            await body(rig)
        finally:
            rig.store.stop()
    asyncio.run(go())


@pytest.mark.timeout(60)
def test_idle_capture_loop_sends_no_inventory_and_rebuilds_no_lanes():
    async def body(rig):
        await _pane(rig, WORKING)  # One seat holds a steady working frame.
        rig.inventory.clear(); rig.rebuilds = 0
        evaluate, handed, stamps = rig.store.evaluate_watch_wake, [], []

        async def watched(observations, **kwargs):
            handed.append(observations[SIDS[0]]["watch_working_at"])
            return await evaluate(observations, **kwargs)
        rig.store.evaluate_watch_wake = watched
        for _ in range(PASSES):
            rig.sessions._inv[SIDS[0]]["watch_working_at"] = 0.0
            await rig.capture_pass()
            await WatchWake(rig.store, rig.sessions).tick()
            stamps.append(rig.sessions.get(SIDS[0])["capture_observed_at"] == rig.clock["ms"] / 1000)
        print(f"B15 measure: sessions={N} passes={PASSES} inventory_broadcasts={len(rig.inventory)} "
              f"bytes_per_full_client={sum(rig.inventory)} work_lane_snapshot_calls={rig.rebuilds}")
        assert (len(rig.inventory), rig.rebuilds) == (0, 0)
        # Every capture still restamps both clocks, and each daemon reader sees the fresh value.
        assert all(stamps) and len(handed) == PASSES and all(at > 0 for at in handed)
        latest = rig.clock["ms"] / 1000
        lane_rows, _now, _age = _LaneActivitySnapshot(None, rig.store.lane_presence_reader, lambda rows: 60)._presence()
        assert {lane_rows[sid]["capture_observed_at"] for sid in SIDS} == {latest}
        monitor = CapMonitor(types.SimpleNamespace(clock=lambda: latest))
        assert all(monitor.fresh(rig.sessions.get(sid)) for sid in SIDS)
    run(body)


async def _pane(rig, text):
    rig.tmux.panes["v2-idle00"] = text
    await rig.capture_pass()


async def _idle(rig):
    await _pane(rig, WORKING)
    rig.inventory.clear()
    await _pane(rig, IDLE)


async def _row_field(rig, **fields):
    rig.sessions._inv[SIDS[0]].update(fields)
    await rig.emitter.emit_if_changed()


@pytest.mark.timeout(60)
@pytest.mark.parametrize("change,min_interval_s", [
    (lambda rig: _pane(rig, WORKING), 3600.0),  # Working edges are urgent: they emit inside
    (_idle, 3600.0),  # a long throttle window.
    (lambda rig: _row_field(rig, title="Renamed fixture"), 0.0),
    (lambda rig: _row_field(rig, status_card={"goal": "fixture goal"}), 0.0),
    (lambda rig: _pane(rig, "ready\nnew reply\n"), 0.0),
], ids=["working", "idle", "title", "status", "pane-content"])
def test_real_change_pushes_one_inventory_frame(change, min_interval_s):
    async def body(rig):
        await change(rig)
        assert len(rig.inventory) == 1
    run(body, min_interval_s=min_interval_s)
