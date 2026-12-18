from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

from websockets.exceptions import ConnectionClosedError

import server as server_module
from main import assemble_server


def _sample(load: float) -> dict:
    return {
        "host": "test-node", "cpu_load_1m": load, "memory_used_bytes": 20, "memory_total_bytes": 100,
        "disk_used_bytes": 200, "disk_total_bytes": 1000, "uptime_seconds": 42,
    }


class Socket:
    remote_address = ("127.0.0.1", 11111)

    def __init__(self, name: str, *, stall: str | None = None, fail: bool = False) -> None:
        self.name, self.stall, self.fail = name, stall, fail
        self.sent: list[dict] = []
        self.began, self.resume = asyncio.Event(), asyncio.Event()

    async def send(self, raw: str) -> None:
        frame = json.loads(raw)
        if frame.get("type") == self.stall:
            self.began.set()
            if self.fail:
                raise ConnectionClosedError(None, None)
            await self.resume.wait()
        self.sent.append(frame)


def _setup(*sockets: Socket):
    server = assemble_server(local_host="test-node")
    calls: list[tuple[str, str]] = []

    async def dispatch(raw: str, *, websocket: Socket) -> list[dict]:
        verb = json.loads(raw)["type"]
        calls.append((websocket.name, verb))
        if verb == "hello":
            return [{"type": "hello"}, {"type": "snapshot"}, server.hosts_stats_frame()]
        return [{"type": verb + ".ok"}]

    server._dispatch = dispatch  # type: ignore[method-assign]
    for websocket in sockets:
        server._register_client(websocket)
    return server, calls


HELLO = json.dumps({"type": "hello"})
WINDOWS = json.dumps({"type": "restart.windows"})


def _loads(websocket: Socket) -> list[float]:
    return [f["hosts"].get("test-node", {}).get("cpu_load_1m", 0.0)
            for f in websocket.sent if f.get("type") == "hosts.stats"]


def test_paused_mobile_snapshot_does_not_hold_other_greetings_rpc_or_stats() -> None:
    async def run() -> None:
        mobile, new = Socket("mobile", stall="snapshot"), Socket("new")
        server, calls = _setup(mobile, new)
        mobile_hello = asyncio.create_task(server._serve(mobile, HELLO))
        await mobile.began.wait()

        hello = asyncio.create_task(server._serve(new, HELLO))
        rpc = asyncio.create_task(server._serve_after_hello(
            new, WINDOWS, hello, SimpleNamespace(principal=("seat", "dummy"))))
        merge = asyncio.create_task(server.merge_host_stats("test-node", _sample(2.0)))
        await asyncio.wait_for(asyncio.gather(hello, rpc, merge), 1.0)
        assert not mobile_hello.done()
        # Greeting still precedes the new connection's RPC.
        assert calls == [("mobile", "hello"), ("new", "hello"), ("new", "restart.windows")]
        assert [f["type"] for f in new.sent[:3]] == ["hello", "snapshot", "hosts.stats"]
        assert new.sent[3]["type"] == "restart.windows.ok"
        await asyncio.wait_for(_until(lambda: _loads(new)[-1:] == [2.0]), 1.0)
        assert _loads(new) == sorted(_loads(new))

        mobile.resume.set()
        await asyncio.wait_for(mobile_hello, 1.0)
        await asyncio.wait_for(_until(lambda: 2.0 in _loads(mobile)), 1.0)
        # Mobile's replay was taken before the merge; the newer frame follows it.
        assert _loads(mobile)[-1] == 2.0 and [f["type"] for f in mobile.sent[:3]] == [
            "hello", "snapshot", "hosts.stats"]
        assert not server._host_stats_order_lock.locked()
        assert not server._client_send_locks[mobile].locked()
        for websocket in (mobile, new):
            server._unregister_client(websocket)

    asyncio.run(asyncio.wait_for(run(), 5))


async def _until(predicate) -> None:
    while not predicate():
        await asyncio.sleep(0.005)


def test_failed_mobile_snapshot_releases_and_cleans_up() -> None:
    async def run() -> None:
        mobile, new = Socket("mobile", stall="snapshot", fail=True), Socket("new")
        server, _calls = _setup(mobile, new)
        mobile_lock = server._client_send_locks[mobile]
        await asyncio.wait_for(server._serve(mobile, HELLO), 1.0)
        assert mobile not in server._clients and mobile not in server._host_stats_clients
        assert mobile not in server._client_send_locks and not mobile_lock.locked()
        await asyncio.wait_for(asyncio.gather(
            server._serve(new, HELLO), server.merge_host_stats("test-node", _sample(3.0))), 1.0)
        assert not server._host_stats_order_lock.locked()
        server._unregister_client(new)

    asyncio.run(asyncio.wait_for(run(), 5))


def test_cancelled_stalled_greeting_releases_its_send_lock() -> None:
    async def run() -> None:
        mobile = Socket("mobile", stall="snapshot")
        server, _calls = _setup(mobile)
        lock = server._client_send_locks[mobile]
        task = asyncio.create_task(server._serve(mobile, HELLO))
        await mobile.began.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not lock.locked() and not server._host_stats_order_lock.locked()
        await asyncio.wait_for(server.merge_host_stats("test-node", _sample(4.0)), 1.0)
        server._unregister_client(mobile)

    asyncio.run(asyncio.wait_for(run(), 5))


def test_busy_client_writer_cannot_stall_others_or_reorder_its_replay() -> None:
    async def run() -> None:
        # The new client's own writer is stuck in an ordinary broadcast when
        # its hello arrives, so its greeting must wait outside the shared lock.
        busy, other = Socket("busy", stall="session.inventory"), Socket("other")
        server, _calls = _setup(busy, other)
        server._host_stats["test-node"] = {**_sample(1.0), "sampled_at": "2026-12-15T00:00:00Z"}
        server._clients.add(busy)
        server._enqueue(busy, "session.inventory", json.dumps({"type": "session.inventory"}))
        await busy.began.wait()

        hello = asyncio.create_task(server._serve(busy, HELLO))
        await asyncio.sleep(0.01)
        await asyncio.wait_for(asyncio.gather(
            server.merge_host_stats("test-node", _sample(2.0)), server._serve(other, HELLO)), 1.0)
        assert not hello.done()

        busy.resume.set()
        await asyncio.wait_for(hello, 1.0)
        await asyncio.sleep(0.02)
        loads = _loads(busy)
        assert loads and loads == sorted(loads) and loads[-1] == 2.0
        types = [f["type"] for f in busy.sent]
        assert types.index("hello") < types.index("hosts.stats")
        for websocket in (busy, other):
            server._unregister_client(websocket)

    asyncio.run(asyncio.wait_for(run(), 5))


def test_stall_alert_names_holder_only_when_the_order_lock_is_stalled(caplog, monkeypatch) -> None:
    monkeypatch.setattr(server_module, "HOST_STATS_ORDER_STALL_ALERT_S", 0.05)

    async def run() -> None:
        mobile, new = Socket("mobile"), Socket("new")
        server, _calls = _setup(mobile, new)
        # Normal case: greetings and stats without a stall raise no alert.
        await server._serve(mobile, HELLO)
        await server.merge_host_stats("test-node", _sample(1.0))
        await asyncio.sleep(0.1)
        assert "host_stats_order_stall" not in caplog.text

        # A stalled stats broadcast still has a real holder to diagnose.
        entered, release = asyncio.Event(), asyncio.Event()
        plain = server.broadcast

        async def stalled(frame):
            entered.set()
            await release.wait()
            await plain(frame)

        server.broadcast = stalled
        merge = asyncio.create_task(server.merge_host_stats("test-node", _sample(2.0)))
        await asyncio.wait_for(entered.wait(), 1)
        later = asyncio.create_task(server.merge_host_stats("test-node", _sample(3.0)))
        try:
            await asyncio.wait_for(_until(lambda: "host_stats_order_stall" in caplog.text), 1)
        finally:
            release.set()
            await asyncio.gather(later, merge)
            for websocket in (mobile, new):
                server._unregister_client(websocket)

    with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.server"):
        asyncio.run(run())
    lines = [r.getMessage() for r in caplog.records if "host_stats_order_stall" in r.getMessage()]
    assert len(lines) == 1, lines
    payload = json.loads(lines[0].split(" ", 1)[1])
    assert payload["waiter"] == "merge_host_stats" and payload["waited_ms"] >= 50
    assert payload["holder"]["operation"] == "merge_host_stats"
    assert payload["holder"]["conn_id"] is None
    assert payload["holder"]["phase"] == "broadcast"
    assert payload["holder"]["held_ms"] >= 50
    assert set(payload) == {"waiter", "waited_ms", "holder"}
    assert set(payload["holder"]) == {"operation", "conn_id", "phase", "held_ms"}


def test_repeated_greetings_on_one_socket_replay_in_order() -> None:
    async def run() -> None:
        busy = Socket("busy", stall="session.inventory")
        server, _calls = _setup(busy)
        server._clients.add(busy)
        server._enqueue(busy, "session.inventory", json.dumps({"type": "session.inventory"}))
        await busy.began.wait()
        first = asyncio.create_task(server._serve(busy, HELLO))
        await asyncio.sleep(0.01)
        await server.merge_host_stats("test-node", _sample(1.0))
        second = asyncio.create_task(server._serve(busy, HELLO))
        await asyncio.sleep(0.01)
        await server.merge_host_stats("test-node", _sample(2.0))
        busy.resume.set()
        await asyncio.wait_for(asyncio.gather(first, second), 1.0)
        await asyncio.wait_for(_until(lambda: _loads(busy)[-1:] == [2.0]), 1.0)
        loads = _loads(busy)
        assert loads == sorted(loads) and loads[0] == 0.0 and 1.0 in loads, loads
        assert [f["type"] for f in busy.sent].count("hello") == 2
        server._unregister_client(busy)

    asyncio.run(asyncio.wait_for(run(), 5))
