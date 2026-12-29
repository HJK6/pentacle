"""A short publisher hold gets one fresh scan between ordinary sweeps."""
import asyncio
import fcntl
import subprocess
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

import lane_publication
import work_lanes_projection as projection
from lane_execution import lane_alerts
from store_work_index import _state_conn
from test_work_lane_completion import build_lane, lane_lifecycle_events, lane_now, RecordingSink
from test_work_lane_goals import scanner
from test_work_lanes import run


def exercise(tmp_path, monkeypatch, scenario, *, publisher=True, interval=60):
    root = tmp_path / "publisher"
    root.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture",
                               "-c", "user.email=fixture@example.com", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    git("init", "-q")

    async def body(env):
        lane = await build_lane(env, root, key="stream:end", goal="end", items=[("last", "completed")])
        git("add", "work", "epics")
        git("commit", "-qm", "original")
        lock = root / ".git/memory_commit.lock"
        if publisher:
            lock.touch()
        specs = scanner(root)
        specs.start = lambda: None  # the real reader, with change notifications under test control
        scans, probes, applies, timers = [], [], [], []
        scan, probe, apply = specs.scan_work_observations, lane_publication.scan_revision, env.store.reconcile_work_observations

        def observed():
            scans.append(1)
            return scan()

        def revision(path):
            result = probe(path)
            probes.append(result)
            return result

        async def record(value, **kwargs):
            result = await apply(value, **kwargs)
            applies.append((kwargs["sweep"], result["stale_scan"]))
            return result

        specs.scan_work_observations = observed
        monkeypatch.setattr(lane_publication, "scan_revision", revision)
        monkeypatch.setattr(env.store, "reconcile_work_observations", record)

        async def broadcast(frame):
            pass

        inv = projection.WorkLanesInventory(env.store, SimpleNamespace(list_open=lambda: []),
            broadcast, specs=specs, settle_s=0, refresh_min_s=0, sweep_interval_s=interval,
            episode_sink=RecordingSink())
        inv._running = True
        loop = asyncio.get_running_loop()
        later = loop.call_later
        delay = min(15, interval / 2)

        def capture(seconds, callback, *args, **kwargs):
            if seconds != delay:
                return later(seconds, callback, *args, **kwargs)
            handle = later(3600, callback, *args, **kwargs)
            timers.append((handle, callback, args))
            return handle

        monkeypatch.setattr(loop, "call_later", capture)
        clock = SimpleNamespace(**vars(time))
        clock.now = 1000
        clock.monotonic = lambda: clock.now
        monkeypatch.setattr(projection, "time", clock)

        async def drain():
            if inv._task is not None:
                await asyncio.wait_for(asyncio.shield(inv._task), 5)

        def wake():
            clock.now += delay
            pending = [entry for entry in timers if not entry[0].cancelled()]
            timers.clear()
            assert len(pending) <= 1
            for timer, callback, args in pending:
                timer.cancel()
                callback(*args)

        async def state():
            return await env.store.submit(_state_conn)

        async def status():
            return (await lane_now(env, lane["lane_id"]))["work_state"]

        with lock.open("rb") if publisher else nullcontext() as writer:
            if publisher:
                fcntl.flock(writer, fcntl.LOCK_EX)
            try:
                await scenario(SimpleNamespace(inv=inv, env=env, git=git, root=root, lid=lane["lane_id"],
                    release=lambda: fcntl.flock(writer, fcntl.LOCK_UN), wake=wake, drain=drain,
                    scans=scans, probes=probes, applies=applies, timers=timers, state=state,
                    status=status, clock=clock, specs=specs))
            finally:
                await inv.stop()
    run(body, path=str(tmp_path / "store.db"))


@pytest.mark.parametrize("interval", [60, 8])
def test_release_between_sweeps_recovers_with_one_new_scan(tmp_path, monkeypatch, interval):
    async def scenario(s):
        await s.inv.refresh_for_close()
        assert (await s.state())["publisher_missed_sweeps"] == 1 and await s.status() == "paused"
        assert not s.inv._index_dirty
        s.release()
        s.git("commit", "--allow-empty", "-qm", "next")
        head = s.git("rev-parse", "HEAD")
        s.wake()
        await s.drain()
        assert await s.status() == "done"
        assert s.probes == [None, head, head] and len(s.scans) == 2
        assert s.applies == [(True, False), (False, False)]
        assert s.inv._last_sweep == 1000 and not s.timers
        state = await s.state()
        assert state["publisher_revision"] == head and "publisher_missed_sweeps" not in state
        assert len(await lane_lifecycle_events(s.env, s.lid)) == 1
    exercise(tmp_path, monkeypatch, scenario, interval=interval)


@pytest.mark.parametrize("cause", ["lock", "dirty", "git"])
def test_failed_probes_never_apply_and_warning_still_counts_full_sweeps(tmp_path, monkeypatch, cause):
    async def scenario(s):
        if cause != "lock":
            s.release()
            if cause == "dirty":
                (s.root / "epics/draft.txt").write_text("not published")
            else:
                def failed(*args):
                    raise subprocess.CalledProcessError(1, "git")
                monkeypatch.setattr(lane_publication, "_git", failed)
        for count in (1, 2, 3, 4):
            s.clock.now = 1000 + 60 * (count - 1)
            await s.inv.refresh_for_close()
            before = await s.state()
            assert before["publisher_missed_sweeps"] == min(3, count)
            assert len(s.timers) == 1
            s.wake()
            await s.drain()
            assert not s.timers and before == await s.state()
            assert len(s.scans) == count and len(s.probes) == 2 * count
            assert await s.status() == "paused"
            assert await s.env.store.submit(lambda c: lane_alerts(c, {})) == (
                [{"cause": "publisher_revision_unavailable"}] if count >= 3 else [])
    exercise(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("case", ["head_changed", "exception", "stale"])
def test_unusable_retry_never_completes_or_rearms(tmp_path, monkeypatch, case):
    async def scenario(s):
        await s.inv.refresh_for_close()
        before = await s.state()
        scan = s.specs.scan_work_observations

        def altered():
            value = scan()
            if case == "head_changed":
                s.git("commit", "--allow-empty", "-qm", "changed during scan")
            elif case == "exception":
                raise OSError("injected scan failure")
            else:
                value["scanned_at"] = before["_last_scan_at"]
            return value

        s.release()
        s.specs.scan_work_observations = altered
        s.wake()
        await s.drain()
        assert await s.state() == before and await s.status() == "paused"
        assert not s.timers and not s.inv._index_dirty and len(s.scans) == 2
        assert s.applies == [(True, False)] + ([(False, True)] if case == "stale" else [])
        if case == "head_changed":
            assert s.probes[-2] and s.probes[-2] != s.probes[-1]
    exercise(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("mode", ["refresh", "observe", "stale", "change", "sweep"])
def test_retry_coalesces_with_real_scans(tmp_path, monkeypatch, mode):
    async def scenario(s):
        if mode == "change":
            s.inv.start()
            await s.drain()
        else:
            await s.inv.refresh_for_close()
        s.release()
        if mode == "stale":
            before = await s.state()
            scan = s.specs.scan_work_observations
            with monkeypatch.context() as patch:
                patch.setattr(s.specs, "scan_work_observations",
                              lambda: dict(scan(), scanned_at=before["_last_scan_at"]))
                await s.inv.reconcile_index(force_scan=True)
            assert s.applies[-1] == (False, True)
        elif mode == "refresh":
            await s.inv.refresh_for_close()
        elif mode == "observe":
            await s.inv.observe_for_close()
            await s.drain()
        elif mode == "change":
            for _ in range(4):
                s.specs.changed_callback(["spec_demo__last"])
            await asyncio.sleep(0)
        else:
            s.clock.now = 1060
        s.wake()
        await s.drain()
        assert await s.status() == "done"
        assert s.applies == [(True, False)] + ([(False, True)] if mode == "stale" else []) + [
            (mode == "sweep", False)]
        assert len(s.scans) == len(s.applies)
        assert not s.inv._index_dirty and not s.timers
    exercise(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("case", ["stop", "store", "worker", "specs", "epoch"])
def test_obsolete_wake_never_probes(tmp_path, monkeypatch, case):
    async def scenario(s):
        await s.inv.refresh_for_close()
        s.release()
        inv = s.inv
        if case == "stop":
            await inv.stop()
            assert s.timers[0][0].cancelled()
        elif case == "store":
            inv.store = SimpleNamespace(_thread=s.env.store._thread)
        elif case == "worker":
            assert inv.store.stop()
            inv.store.start()
        elif case == "specs":
            inv.specs = scanner(s.root)
        if case == "epoch":
            async with inv._index_lock:
                s.wake()
                await asyncio.sleep(0)
                inv._epoch += 1
        else:
            s.wake()
        await s.drain()
        assert s.probes == [None] and len(s.scans) == 1
    exercise(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("case", ["stop", "specs", "worker", "refresh", "observe"])
def test_running_retry_is_fenced_and_does_not_own_close_marks(tmp_path, monkeypatch, case):
    async def scenario(s):
        await s.inv.refresh_for_close()
        s.release()
        entered, release = threading.Event(), threading.Event()
        scan = s.specs.scan_work_observations

        def hold_once():
            value = scan()
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
            return value

        s.specs.scan_work_observations = hold_once
        s.wake()
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert not s.inv._index_dirty
            if case == "stop":
                await s.inv.stop()
            elif case == "specs":
                s.inv.specs = scanner(s.root)
            elif case == "worker":
                assert s.inv.store.stop()
                s.inv.store.start()
            else:
                call = s.inv.refresh_for_close if case == "refresh" else s.inv.observe_for_close
                close = asyncio.create_task(call())
                await asyncio.sleep(0)
                assert s.inv._index_dirty
        finally:
            release.set()
        if case in ("refresh", "observe"):
            await asyncio.wait_for(close, 5)
            await s.drain()
            assert len(s.scans) == 3 and await s.status() == "done"
            assert not s.inv._index_dirty
        else:
            await s.drain()
            assert s.applies == [(True, False)] and await s.status() == "paused"
            if case == "stop":
                s.inv.start()
                await s.inv.refresh_for_close()
                assert await s.status() == "done"
    exercise(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("case", ["no_root", "force", "change", "stale"])
def test_only_applied_publisher_sweeps_can_arm(tmp_path, monkeypatch, case):
    async def scenario(s):
        if case == "change":
            s.inv._last_sweep = s.clock.now
        if case == "stale":
            scan = s.specs.scan_work_observations
            s.specs.scan_work_observations = lambda: dict(scan(), scanned_at=0)
        accepted = await s.inv.reconcile_index(force_scan=case == "force")
        assert s.applies == [(case != "change", case == "stale")]
        # A rejected ordinary scan retains its mark for the next caller.
        # It must neither arm the publisher retry nor publish a fresh memo.
        assert not s.timers and accepted is (case != "stale")
        assert s.inv._index_dirty is (case == "stale")
        if case == "stale":
            assert s.inv._item_memo is None
        if case == "no_root":
            assert not s.probes and "publisher_missed_sweeps" not in await s.state()
    exercise(tmp_path, monkeypatch, scenario, publisher=case != "no_root")


def test_close_observation_and_verified_retry_share_the_latest_memo(tmp_path, monkeypatch):
    async def scenario(s):
        await s.inv.observe_for_close()
        await s.drain()
        first = s.inv._item_memo
        assert first.order == s.env.store._full_read and not s.inv._index_dirty
        s.release()
        s.wake()
        await s.drain()
        latest = s.inv._item_memo
        assert latest.order == s.env.store._full_read > first.order
        assert s.applies == [(True, False), (False, False)]
        assert not s.inv._index_dirty and not s.timers
    exercise(tmp_path, monkeypatch, scenario)
