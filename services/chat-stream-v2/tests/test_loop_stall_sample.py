"""Local stall samples use the existing publisher. No daemon, network or real data."""
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

import loop_watchdog as watch


def monitor():
    return watch.LoopWatchdog(SimpleNamespace(progress=watch.StoreProgress()))


@pytest.mark.asyncio
async def test_blocked_loop_has_one_bounded_location_sample(monkeypatch):
    lines = []
    monkeypatch.setattr(watch.log, "warning", lambda fmt, *args: lines.append(fmt % args))
    w = monitor()
    w.start(asyncio.get_running_loop())

    def fictional_wait(argument):
        private_local = "fictional-local"
        threading.Event().wait(1.65)
        return argument, private_local

    try:
        fictional_wait("fictional-argument")
        await asyncio.sleep(.65)
        samples = [line for line in lines if line.startswith("loop_stall_sample ")]
        assert len(samples) == 1
        line, = samples
        assert len(line.encode()) <= 4096
        assert "fictional-" not in line and "private_local" not in line
        record = json.loads(line.split(" ", 1)[1])
        assert record["recovered"] and record["silence_ms"] >= 1600
        assert record["process_cpu_ms"] >= 0
        assert any(frame["function"] == "fictional_wait" for frame in record["stack"])
        for frame in record["stack"]:
            assert set(frame) == {"file", "line", "function"}
            assert "/" not in frame["file"] and isinstance(frame["line"], int)
        assert w.thread.is_alive()
    finally:
        await w.stop()


def test_sampling_threshold_first_recovery_and_cooldown(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(watch, "time", SimpleNamespace(
        monotonic=lambda: clock.now, process_time=lambda: clock.now / 2))
    captured, entries = [], []
    monkeypatch.setattr(watch, "_loop_stack", lambda ident: captured.append(clock.now) or [])
    monkeypatch.setattr(watch, "_diagnostic", lambda fmt, data: entries.append(json.loads(data)))
    w = monitor()
    w._pulse()

    def tick(t):
        clock.now = t
        w._sample_stall()

    tick(1.0)
    assert not captured
    tick(1.1)
    tick(2.0)
    clock.now = 2.5
    w._pulse()
    clock.now = 2.7
    w._pulse()
    tick(2.8)
    assert entries == [dict(silence_ms=2500, process_cpu_ms=1250, recovered=True, stack=[])]
    tick(5.0)
    tick(32.7)
    assert captured == [1.1]
    tick(32.9)
    tick(70.0)
    assert len(entries) == 2 and not entries[-1]["recovered"]
    assert entries[-1]["silence_ms"] == 30200
    assert captured == [1.1, 32.9]
    w._pulse()
    tick(70.2)
    assert len(entries) == 2


def test_sample_discards_pulse_race_and_caps_deep_stack(monkeypatch):
    w = monitor()
    w._pulse()
    w.loop_at -= 2
    original = watch._loop_stack
    monkeypatch.setattr(watch, "_loop_stack", lambda ident: w._pulse() or [])
    w._sample_stall()
    assert w.pending_sample is None
    frame = None
    for i in range(100):
        code = SimpleNamespace(co_filename="/private/" + "a"*56 + ".py", co_name="b"*56)
        frame = SimpleNamespace(f_code=code, f_lineno=123456, f_back=frame)
    monkeypatch.setattr(watch, "sys", SimpleNamespace(_current_frames=lambda: {1: frame}))
    stack = original(1)
    assert len(stack) == 20 and len(json.dumps(stack)) < 3800
    assert all(row["file"] == "a"*56 + ".py" for row in stack)
