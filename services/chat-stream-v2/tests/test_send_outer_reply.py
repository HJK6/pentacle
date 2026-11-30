"""Timing from the socket read through a completed direct reply write."""

import asyncio
import hashlib
import json
import logging

import pytest
from websockets.exceptions import ConnectionClosedOK

import server as server_module
from _shared.operator_auth import ConnectionTrust
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from main import assemble_server, assemble_sessions
from store import Store
from test_inbound_admission_bounds import Socket, eventually


REQUEST_ID = "outer-reply-fixture"
REQUEST_HASH = hashlib.sha256(REQUEST_ID.encode()).hexdigest()[:16]
OPERATOR_TRUST = ConnectionTrust(
    transport="v2", client_kind="pentacle", operator_trusted=True,
    credential_id="00000000-0000-4000-8000-000000000001",
)


def metric_lines(caplog, name="send_outer_reply"):
    prefix = name + " "
    return [json.loads(line.removeprefix(prefix)) for line in caplog.messages if line.startswith(prefix)]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed_then_retry", "two_successes", "refused"])
async def test_operator_composite_outer_reply(monkeypatch, caplog, outcome):
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")
    now = 100.0
    monkeypatch.setattr(server_module, "_monotonic", lambda: now)
    admission_entered = asyncio.Event()
    admit = asyncio.Event()
    write_entered = asyncio.Event()
    finish_write = asyncio.Event()
    backend_entered = asyncio.Event()
    finish_backend = asyncio.Event()
    backend_finished = asyncio.Event()
    backend_calls = []

    class ControlledSocket(Socket):
        fail_write = False

        async def send(self, payload):
            frame = json.loads(payload)
            if frame.get("request_id") == REQUEST_ID:
                write_entered.set()
                await finish_write.wait()
                if self.fail_write:
                    raise ConnectionClosedOK(None, None)
            await super().send(payload)

    store = Store(":memory:")
    store.start()
    connections = []
    composite = None
    try:
        seat = await store.open_session("local", "backend", provider="codex")
        sessions = assemble_sessions(store, tmux=None, local_host="local")

        async def dispatch(route):
            backend_calls.append(route["input_request_id"])
            backend_entered.set()
            await finish_backend.wait()
            backend_finished.set()
            return {"delivery": "landed"}

        composite = AssistantComposite(store, config=AssistantCompositeConfig(
            enabled=True, stream_id="local:assistant", direct_primary_stream_id="local:backend",
            direct_primary_generation=seat["session_generation"],
        ), dispatch=dispatch)
        await composite.load_binding()
        await composite.ensure_projection()
        await sessions.refresh()
        daemon = assemble_server(store=store, sessions=sessions, local_host="local")
        daemon.assistant_composite = composite
        original_rx = daemon._diag_rx
        original_admit = store.admit_assistant_composite_input

        def observe_read(ws, raw):
            nonlocal now
            original_rx(ws, raw)
            now += 0.125

        async def delayed_admit(**kwargs):
            admission_entered.set()
            await admit.wait()
            return await original_admit(**kwargs)

        monkeypatch.setattr(daemon, "_diag_rx", observe_read)
        monkeypatch.setattr(store, "admit_assistant_composite_input", delayed_admit)

        async def connect():
            peer = ControlledSocket()
            daemon._connection_trust[peer] = OPERATOR_TRUST
            connection = asyncio.create_task(daemon._handle_client(peer))
            connections.append((peer, connection))
            await eventually(lambda: bool(peer.sent))
            return peer

        async def attempt(peer, start, end, *, delay_admission=False):
            nonlocal now
            now = start
            write_entered.clear()
            finish_write.clear()
            before = len(peer.sent)
            previous_metrics = metric_lines(caplog)
            peer.request("send", REQUEST_ID, to_stream_id="local:assistant", msg_id="outer-input",
                         text="" if outcome == "refused" else "test input")
            async with asyncio.timeout(3):
                if delay_admission:
                    await admission_entered.wait()
                    assert not write_entered.is_set()
                    assert not backend_entered.is_set()
                    now = 100.375
                    admit.set()
                    await backend_entered.wait()
                await write_entered.wait()
                assert len(peer.sent) == before
                assert metric_lines(caplog) == previous_metrics
                now = end
                finish_write.set()
                assert await daemon.drain_input(timeout=1) == 0
                await asyncio.sleep(0)
            return peer.sent[before:]

        peer = await connect()
        peer.fail_write = outcome == "failed_then_retry"
        replies = await attempt(peer, 100.0, 100.75, delay_admission=outcome != "refused")
        expected = [{"elapsed_ms": 750.0, "request_hash": REQUEST_HASH, "written": not peer.fail_write}]
        if peer.fail_write:
            assert replies == []
            await peer.close()
            await connections[-1][1]
            peer = await connect()
        if outcome in {"failed_then_retry", "two_successes"}:
            replies += await attempt(peer, 102.0, 102.25)
            expected.append({"elapsed_ms": 250.0, "request_hash": REQUEST_HASH, "written": True})

        after_writes = metric_lines(caplog)
        if outcome == "refused":
            [reply] = replies
            assert reply["type"] == "send.error"
            assert reply["error_code"] == "assistant_input_required"
            assert backend_calls == []
        else:
            assert len(replies) == (2 if outcome == "two_successes" else 1)
            assert all(reply["type"] == "send.result" and reply["action_committed"] for reply in replies)
            assert len({reply["receipt_id"] for reply in replies}) == 1
            assert not backend_finished.is_set()
            finish_backend.set()
            await asyncio.wait_for(backend_finished.wait(), timeout=1)
            await asyncio.wait_for(asyncio.shield(composite._worker), timeout=1)
            assert backend_calls == [REQUEST_ID]
            counts = await store.read_feature(lambda db: tuple(db.execute("""
                SELECT (SELECT COUNT(*) FROM v2_send_receipts), COUNT(*), COUNT(dispatch_id),
                       COUNT(*) FILTER (WHERE delivery_state = 'landed')
                FROM v2_assistant_composite_routes
            """).fetchone()))
            assert counts == (1, 1, 1, 1)

        assert after_writes == expected
        assert metric_lines(caplog) == after_writes
        assert metric_lines(caplog, "send_outer_ingress") == [
            {"request_hash": REQUEST_HASH, "attribution": "operator"}
        ] * len(expected)
    finally:
        admit.set()
        finish_write.set()
        finish_backend.set()
        for peer, connection in connections:
            await peer.close()
            await connection
        if connections:
            await daemon.close()
        if composite is not None:
            await composite.stop()
        store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("loopback", [True, False], ids=["ordinary", "unauthenticated"])
async def test_nonoperator_send_has_no_outer_reply_timing(monkeypatch, caplog, loopback):
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")
    monkeypatch.setattr(server_module, "_monotonic", lambda: 200.0)
    daemon = assemble_server()
    peer = Socket()
    monkeypatch.setattr(daemon, "_is_loopback_client", lambda _peer: loopback)
    calls = []

    async def direct(msg):
        assert msg["_auth_context"]["operator_authenticated"] is False
        calls.append(msg["request_id"])
        return {"type": "send.result"}

    daemon.handlers["send"] = direct
    connection = asyncio.create_task(daemon._handle_client(peer))
    try:
        await eventually(lambda: bool(peer.sent))
        peer.request("send", REQUEST_ID, _auth_context={"operator_authenticated": True})
        await eventually(lambda: len(peer.sent) == 2)
        assert await daemon.drain_input(timeout=1) == 0
        assert metric_lines(caplog) == []
        assert metric_lines(caplog, "send_outer_ingress") == []
        if loopback:
            assert peer.sent[-1]["type"] == "send.result"
            assert calls == [REQUEST_ID]
        else:
            assert peer.sent[-1]["error_code"] == "authentication_required"
            assert calls == []
    finally:
        await peer.close()
        await connection
        await daemon.close()


@pytest.mark.asyncio
async def test_operator_send_without_id_counts_unmatched_ingress(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")
    monkeypatch.setattr(server_module, "_monotonic", lambda: 300.0)
    daemon, peer = assemble_server(), Socket()
    daemon._connection_trust[peer] = OPERATOR_TRUST

    async def send(_msg):
        return {"type": "send.result"}

    daemon.handlers["send"] = send
    connection = asyncio.create_task(daemon._handle_client(peer))
    try:
        await eventually(lambda: bool(peer.sent))
        peer.request("send", None)
        await eventually(lambda: len(peer.sent) == 2)
        assert await daemon.drain_input(timeout=1) == 0
        assert peer.sent[-1] == {"type": "send.result"}
        assert metric_lines(caplog) == []
        assert metric_lines(caplog, "send_outer_ingress") == [
            {"request_hash": None, "attribution": "operator"}
        ]
    finally:
        await peer.close()
        await connection
        await daemon.close()


@pytest.mark.asyncio
async def test_operator_disconnect_before_dispatch_still_counts_failed_write(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")
    monkeypatch.setattr(server_module, "_monotonic", lambda: 400.0)
    daemon, peer = assemble_server(), Socket()
    daemon._connection_trust[peer] = OPERATOR_TRUST
    calls = []

    async def send(msg):
        assert not daemon._operator_authenticated(peer)
        calls.append(msg["request_id"])
        return {"type": "send.result"}

    daemon.handlers["send"] = send
    connection = asyncio.create_task(daemon._handle_client(peer))
    try:
        await eventually(lambda: bool(peer.sent))
        peer.request("send", REQUEST_ID)
        await peer.close()
        await asyncio.wait_for(connection, timeout=1)
        assert await daemon.drain_input(timeout=1) == 0
        await asyncio.sleep(0)
        assert calls == [REQUEST_ID]
        assert [frame["type"] for frame in peer.sent] == ["welcome"]
        assert metric_lines(caplog) == [{"elapsed_ms": 0.0, "request_hash": REQUEST_HASH, "written": False}]
        assert metric_lines(caplog, "send_outer_ingress") == [
            {"request_hash": REQUEST_HASH, "attribution": "operator"}
        ]
    finally:
        await peer.close()
        await connection
        await daemon.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("pipelined", [False, True], ids=["authenticated", "pending_hello"])
async def test_operator_ingress_counts_credit_refusal(monkeypatch, caplog, pipelined):
    monkeypatch.setenv("PENTACLE_ADMIT_DURABLE", "1")
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")
    now = 200.0
    monkeypatch.setattr(server_module, "_monotonic", lambda: now)
    daemon, peer = assemble_server(), Socket()
    hello_entered, finish_hello = asyncio.Event(), asyncio.Event()
    send_entered, finish_send = asyncio.Event(), asyncio.Event()
    calls = []

    async def hello(_msg):
        hello_entered.set()
        await finish_hello.wait()
        daemon._connection_trust[peer] = OPERATOR_TRUST
        return {"type": "ready"}

    async def send(msg):
        calls.append(msg["request_id"])
        send_entered.set()
        await finish_send.wait()
        return {"type": "send.result"}

    daemon.handlers.update(hello=hello, send=send)
    if not pipelined:
        daemon._connection_trust[peer] = OPERATOR_TRUST
    connection = asyncio.create_task(daemon._handle_client(peer))
    try:
        await eventually(lambda: bool(peer.sent))
        async with asyncio.timeout(3):
            if pipelined:
                peer.request("hello", "prepare-operator")
                await hello_entered.wait()
            peer.request("send", REQUEST_ID)
            peer.request("send", REQUEST_ID)
            await eventually(lambda: any(frame.get("error_code") == "server_overloaded" for frame in peer.sent))
            assert not pipelined or calls == []
            assert metric_lines(caplog) == []
            finish_hello.set()
            await send_entered.wait()
            now = 200.5
            finish_send.set()
            assert await daemon.drain_input(timeout=1) == 0
            await asyncio.sleep(0)

        assert calls == [REQUEST_ID]
        assert [frame["type"] for frame in peer.sent if frame.get("request_id") == REQUEST_ID] == [
            "send.error", "send.result",
        ]
        assert metric_lines(caplog, "send_outer_ingress") == [
            {"request_hash": REQUEST_HASH, "attribution": "unknown" if pipelined else "operator"}
        ] * 2
        assert metric_lines(caplog) == [{"elapsed_ms": 500.0, "request_hash": REQUEST_HASH, "written": True}]
    finally:
        finish_hello.set()
        finish_send.set()
        await peer.close()
        await connection
        await daemon.close()
