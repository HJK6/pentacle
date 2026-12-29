"""Read scheduling across concurrent requests on a file-backed store."""
import asyncio

import pytest

from comms import Comms
from test_connection_logging import connected, daemon
from test_store_reader import rendezvous
from test_store_wire_history import TARGET, authenticate, dispatch, event, open_history

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("queue", ["history", "feature", "slow"])
async def test_open_and_send_pass_background_reads_in_order(daemon, monkeypatch, queue):
    store = daemon.store
    await open_history(store)
    await event(store, "message")
    await daemon.sessions.refresh()
    order = []
    reader = getattr(store, "_" + queue)
    read = store.read_history if queue == "history" else store.read_feature
    options = {"slow": True} if queue == "slow" else {}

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

    async def handle(msg, request_id=None):
        await read(lambda conn: None, **options)
        return {"type": msg["type"] + ".ok"}

    async def submit(socket, name, verb):
        if verb == "request_stream_events":
            pages = await dispatch(daemon, socket, request_id=name, limit=1)
            async for _ in pages:
                pass
        else:
            response = await dispatch(daemon, socket, type=verb, request_id=name, to_stream_id=TARGET, text="fixture")
            assert response[0]["type"] == verb + ".ok", response

    async with connected(daemon) as (socket, welcome, _):
        await authenticate(daemon, socket, welcome)
        if queue == "history":
            calls = [("assistant-origins-background", "request_stream_events"),
                     ("open", "request_stream_events"), ("second", "request_stream_events")]
        else:
            calls = [("refresh", "list_sessions"), ("send", "send"),
                     ("open", "thread_ledger.thread.show"), ("timeline", "thread_ledger.timeline")]
            for _, verb in calls:
                if verb == "send":
                    daemon.comms = Comms(store, daemon.sessions, None)
                    monkeypatch.setattr(daemon.comms, "_send", handle)
                else:
                    monkeypatch.setitem(daemon.handlers, verb, handle)

        entered, release, hold = rendezvous()
        tasks = [asyncio.create_task(read(lambda conn: hold(), **options))]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            monkeypatch.setattr(store, "_read", observe)
            for index, (name, verb) in enumerate(calls, 1):
                task = asyncio.create_task(submit(socket, name, verb), name=name)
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
        assert order == [name for name, _ in calls[1:]] + [calls[0][0]]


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
