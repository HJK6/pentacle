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


def outer_lines(caplog):
    prefix = "send_outer_reply "
    return [json.loads(line.removeprefix(prefix)) for line in caplog.messages if line.startswith(prefix)]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed_write", "refused"])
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
        async def send(self, payload):
            frame = json.loads(payload)
            if frame.get("request_id") == REQUEST_ID:
                write_entered.set()
                await finish_write.wait()
                if outcome == "failed_write":
                    raise ConnectionClosedOK(None, None)
            await super().send(payload)

    store = Store(":memory:")
    store.start()
    peer = ControlledSocket()
    connection = None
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
        daemon._connection_trust[peer] = ConnectionTrust(
            transport="v2", client_kind="pentacle", operator_trusted=True,
            credential_id="00000000-0000-4000-8000-000000000001",
        )
        original_rx = daemon._diag_rx
        original_admit = store.admit_assistant_composite_input

        def observe_read(ws, raw):
            nonlocal now
            original_rx(ws, raw)
            now = 100.125

        async def delayed_admit(**kwargs):
            admission_entered.set()
            await admit.wait()
            return await original_admit(**kwargs)

        monkeypatch.setattr(daemon, "_diag_rx", observe_read)
        monkeypatch.setattr(store, "admit_assistant_composite_input", delayed_admit)
        connection = asyncio.create_task(daemon._handle_client(peer))
        await eventually(lambda: bool(peer.sent))
        peer.request("send", REQUEST_ID, to_stream_id="local:assistant", msg_id="outer-input",
                     text="" if outcome == "refused" else "test input")
        async with asyncio.timeout(3):
            if outcome != "refused":
                await admission_entered.wait()
                assert not write_entered.is_set()
                assert not backend_entered.is_set()
                now = 100.375
                admit.set()
                await backend_entered.wait()
            await write_entered.wait()
            assert all(frame.get("request_id") != REQUEST_ID for frame in peer.sent)
            assert outer_lines(caplog) == []
            now = 100.75
            finish_write.set()
            assert await daemon.drain_input(timeout=1) == 0
            await asyncio.sleep(0)

        replies = [frame for frame in peer.sent if frame.get("request_id") == REQUEST_ID]
        if outcome == "failed_write":
            assert replies == []
            assert outer_lines(caplog) == []
        elif outcome == "refused":
            [reply] = replies
            assert reply["type"] == "send.error"
            assert reply["error_code"] == "assistant_input_required"
        else:
            [reply] = replies
            assert reply["type"] == "send.result"
            assert reply["action_committed"] is True

        if outcome == "refused":
            assert backend_calls == []
        else:
            assert backend_calls == [REQUEST_ID]
            assert not backend_finished.is_set()

        if outcome != "failed_write":
            assert outer_lines(caplog) == [{
                "elapsed_ms": 750.0,
                "request_hash": hashlib.sha256(REQUEST_ID.encode()).hexdigest()[:16],
            }]
        if outcome != "refused":
            finish_backend.set()
            await asyncio.wait_for(backend_finished.wait(), timeout=1)
    finally:
        admit.set()
        finish_write.set()
        finish_backend.set()
        if connection is not None:
            await peer.close()
            await connection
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
        assert outer_lines(caplog) == []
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
