"""The writer survives a caller whose event loop closed while its write ran."""
from __future__ import annotations

import asyncio
import threading

import pytest

from loop_watchdog import RequestTiming, request_timing
from store import Store

WAIT_S = 5.0
SELF_RELEASE_S = 30.0  # only so a broken test cannot hold the writer for ever


def _hold_then_close(store, fn):
    """Submit `fn` from a loop that is closed before the write finishes.

    Returns what the held write saw: whether the test released it, and whether
    the caller's loop was already closed when the write returned its result.
    """
    entered, release = threading.Event(), threading.Event()
    seen = {}

    def held(conn):
        entered.set()
        seen["released"] = release.wait(SELF_RELEASE_S)
        seen["loop_closed"] = seen["loop"].is_closed()
        return fn(conn)

    async def submit_then_close_loop():
        seen["loop"] = asyncio.get_running_loop()
        task = asyncio.ensure_future(store.submit(held))
        assert await asyncio.to_thread(entered.wait, WAIT_S)
        task.cancel()

    try:
        asyncio.run(submit_then_close_loop())  # the caller's loop is now closed
    finally:
        release.set()
    return seen


def _assert_held_until_closed(seen):
    """The write was released by the test, after its caller's loop had closed."""
    assert seen.get("released") is True and seen.get("loop_closed") is True, seen


def _drain(store):
    """Wait until the writer has answered everything before this call."""
    async def go():
        return await asyncio.wait_for(store.submit(lambda conn: store._thread.is_alive()), WAIT_S)
    return asyncio.run(go())


def test_write_from_a_closed_loop_commits_and_the_next_loop_writes():
    store = Store(":memory:")
    store.start()
    worker = store._thread
    try:
        def write(conn):
            conn.execute("CREATE TABLE closed_loop_rows(x TEXT)")
            conn.execute("INSERT INTO closed_loop_rows VALUES ('first')")
            conn.commit()
            return "done"

        seen = _hold_then_close(store, write)

        async def next_loop():
            await asyncio.wait_for(store.put("k", "v"), WAIT_S)
            assert await asyncio.wait_for(store.get("k"), WAIT_S) == "v"
            return await asyncio.wait_for(store.submit(
                lambda conn: [r[0] for r in conn.execute("SELECT x FROM closed_loop_rows")]), WAIT_S)
        assert asyncio.run(next_loop()) == ["first"]
        _assert_held_until_closed(seen)
        assert store._thread is worker and worker.is_alive() and not store._closing
    finally:
        assert store.stop(timeout=WAIT_S) is True


def test_failed_write_from_a_closed_loop_is_still_recorded():
    store = Store(":memory:")
    store.start()
    try:
        def failing_write(conn):
            raise ValueError("write failed")

        seen = _hold_then_close(store, failing_write)
        assert _drain(store) is True
        _assert_held_until_closed(seen)
        recorded = [name for name in store.call_diag.ops if "_hold_then_close" in name]
        assert recorded and store.call_diag.ops[recorded[0]][0] == 1, store.call_diag.ops

        async def failure_still_raises():
            with pytest.raises(ValueError, match="write failed"):
                await asyncio.wait_for(store.submit(failing_write), WAIT_S)
        asyncio.run(failure_still_raises())
    finally:
        assert store.stop(timeout=WAIT_S) is True


def test_timing_for_a_closed_loop_is_dropped_and_the_writer_serves_on():
    store = Store(":memory:")
    store.start()
    try:
        timing = RequestTiming()
        token = request_timing.set(timing)  # asyncio.run copies this context into its task
        try:
            seen = _hold_then_close(store, lambda conn: "done")
        finally:
            request_timing.reset(token)
        assert _drain(store) is True and store._thread.is_alive() and timing.calls == 0
        _assert_held_until_closed(seen)
    finally:
        assert store.stop(timeout=WAIT_S) is True


def test_teardown_fails_live_callers_behind_one_from_a_closed_loop():
    store = Store(":memory:")
    closed = asyncio.new_event_loop()
    dead = closed.create_future()
    closed.close()

    async def go():
        loop = asyncio.get_running_loop()
        live = loop.create_future()
        store._queue.put_nowait((lambda conn: None, dead, closed))
        store._queue.put_nowait((lambda conn: None, live, loop))
        store._fail_pending("store stopped before this callable ran")
        with pytest.raises(RuntimeError, match="store stopped before this callable ran"):
            await asyncio.wait_for(live, WAIT_S)
    asyncio.run(go())
    assert store._queue.empty()
