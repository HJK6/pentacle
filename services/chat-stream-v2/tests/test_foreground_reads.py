"""Read scheduling across concurrent requests on a file-backed store."""
import asyncio

import pytest

from comms import Comms
from test_connection_logging import connected, daemon
from test_store_reader import rendezvous
from test_store_wire_history import TARGET, authenticate, dispatch, event, open_history

pytestmark = pytest.mark.asyncio


async def test_open_and_send_pass_background_reads_in_order(daemon, monkeypatch):
    store = daemon.store
    await open_history(store)
    await event(store, "message")
    await daemon.sessions.refresh()
    order = []
    reader = store._history

    # A send can read registration before it reaches the transport. Observe the
    # first callback of each request on the selected worker, including that read.
    original = store._read

    async def observe(worker, fn, **kwargs):
        name = asyncio.current_task().get_name()

        def record(conn):
            if name not in order:
                order.append(name)
            return fn(conn)

        return await original(worker, record if worker is reader else fn, **kwargs)

    async def submit(socket, name):
        pages = await dispatch(daemon, socket, request_id=name, limit=1)
        async for _ in pages:
            pass

    async with connected(daemon) as (socket, welcome, _):
        await authenticate(daemon, socket, welcome)
        calls = ["assistant-origins-background", "open", "second"]
        entered, release, hold = rendezvous()
        tasks = [asyncio.create_task(store.read_history(lambda conn: hold()))]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            monkeypatch.setattr(store, "_read", observe)
            for index, name in enumerate(calls, 1):
                task = asyncio.create_task(submit(socket, name), name=name)
                tasks.append(task)
                async with asyncio.timeout(2):
                    while len(reader.queue) < index:
                        if task.done():
                            await task
                            pytest.fail("read never queued")
                        await asyncio.sleep(0)
        finally:
            release.set()
            await asyncio.gather(*tasks)
        assert order == calls[1:] + calls[:1]


@pytest.mark.parametrize("slow", [False, True])
async def test_operator_requests_do_not_wait_for_background_feature_reads(daemon, monkeypatch, slow):
    """A lane, digest or receipt pass can hold its reader for seconds. An agent's read waits for it, a person's does not."""
    store = daemon.store
    await open_history(store)
    await event(store, "message")
    await daemon.sessions.refresh()
    waiting = []

    async def handle(msg, request_id=None):
        waiting.append(msg["type"])
        await store.read_feature(lambda conn: None, slow=slow)
        return {"type": msg["type"] + ".ok"}

    async def submit(socket, verb):
        response = await dispatch(daemon, socket, type=verb, request_id=verb, to_stream_id=TARGET, text="fixture")
        assert response[0]["type"] == verb + ".ok", response

    threads = ["thread_ledger." + verb for verb in ("thread.show", "thread.status", "thread.list", "timeline")]
    async with connected(daemon) as (socket, welcome, _):
        await authenticate(daemon, socket, welcome)
        daemon.comms = Comms(store, daemon.sessions, None)
        monkeypatch.setattr(daemon.comms, "_send", handle)
        for verb in (*threads, "asset.list", "list_sessions"):
            monkeypatch.setitem(daemon.handlers, verb, handle)
        entered, release, hold = rendezvous()
        blocker = asyncio.create_task(store.read_feature(lambda conn: hold(), slow=slow))
        refresh = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            refresh = asyncio.create_task(submit(socket, "list_sessions"))
            async with asyncio.timeout(2):
                while "list_sessions" not in waiting:
                    await asyncio.sleep(0)
            for verb in (*threads, "asset.list", "send"):
                await asyncio.wait_for(submit(socket, verb), 2)
            assert not refresh.done() and not blocker.done()
        finally:
            release.set()
            await asyncio.gather(blocker, *([refresh] if refresh else []))


async def test_scoped_history_and_continuations_do_not_get_open_priority(daemon, monkeypatch):
    from loop_watchdog import request_timing
    from test_connection_logging import signed_hello

    await open_history(daemon.store)
    await event(daemon.store, "message")
    await daemon.sessions.refresh()
    original = daemon.store.fetch_session_event_page
    priorities = []

    async def page(*args, **kwargs):
        priorities.append(getattr(request_timing.get(), "foreground_reads", False))
        return await original(*args, **kwargs)

    monkeypatch.setattr(daemon.store, "fetch_session_event_page", page)
    for scope, options in (({"stream": TARGET}, {}), (None, {"before_daemon_seq": 100}), (None, {})):
        async with connected(daemon) as (socket, welcome, _):
            _, hello = signed_hello(daemon, welcome, client="pentacle-mobile", scope=scope)
            assert (await socket.rpc(hello))["type"] in {"hello", "ready"}
            pages = await dispatch(daemon, socket, limit=1, foreground=True, **options)
            async for _ in pages:
                pass
    assert priorities == [False, False, True]
