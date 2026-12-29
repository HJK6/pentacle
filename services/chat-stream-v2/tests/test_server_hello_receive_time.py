"""Receive-time auth through the real application read/dispatch/send path."""
from __future__ import annotations

import asyncio
import json

import pytest

from _shared import operator_auth
import server as server_module
from test_connection_logging import (
    ScriptedSocket, connected, daemon, one, signed_hello,
)


def test_timely_hello_survives_eleven_second_dispatch_delay(daemon, monkeypatch):
    async def run():
        async with connected(daemon, ScriptedSocket("192.0.2.20")) as (socket, welcome, _):
            _, hello = signed_hello(daemon, welcome)
            # Advance the clock between receipt and authentication.
            expires = welcome["auth"]["operator"]["expires_at"]
            now = [expires - 9]
            monkeypatch.setattr(server_module.time, "time", lambda: now[0])
            original = daemon._dispatch

            async def delayed(raw, *, websocket):
                now[0] = expires + 2
                return await original(raw, websocket=websocket)

            monkeypatch.setattr(daemon, "_dispatch", delayed)
            socket.feed(hello)
            reply = await socket.receive()
            assert reply["type"] == "ready", reply
            assert daemon._operator_authenticated(socket)
    asyncio.run(run())


@pytest.mark.parametrize("case", ["late", "client_time", "replay", "cross_socket", "wrong", "revoked"])
def test_receive_time_preserves_nonce_and_credential_rejections(daemon, monkeypatch, case):
    async def run():
        async with connected(daemon, ScriptedSocket("192.0.2.20")) as (socket, welcome, _):
            cid, hello = signed_hello(daemon, welcome)
            assert operator_auth.AUTH_NONCE_TTL_SECONDS == 10.0
            if case in {"late", "client_time"}:
                expires = welcome["auth"]["operator"]["expires_at"]
                monkeypatch.setattr(server_module.time, "time", lambda: expires + 1)
                if case == "client_time":
                    hello.update(received_at=expires - 9, _hello_received_at=expires - 9, timestamp=expires - 9)
            elif case == "wrong":
                hello["auth_v2"]["proof"] = operator_auth.encode_b64url(b"x" * operator_auth.AUTH_PROOF_BYTES)
            elif case == "revoked":
                daemon.operator_credential_registry.revoke(cid)
            elif case == "replay":
                assert (await socket.rpc(hello))["type"] == "ready"
            elif case == "cross_socket":
                async with connected(daemon, ScriptedSocket("192.0.2.21")) as (other, _, _):
                    reply = await other.rpc(hello)
                    assert reply["error_code"] == "operator_auth_invalid"
                    assert not daemon._operator_authenticated(other)
                return
            reply = await socket.rpc(hello)
            assert reply["error_code"] == "operator_auth_invalid"
            # The first attempt consumes the challenge, including late or bad proof.
            assert socket not in daemon._operator_challenges
            again = await socket.rpc(hello)
            assert again["error_code"] == "operator_auth_invalid"
    asyncio.run(run())


@pytest.mark.parametrize("delivery", ["handshake", "direct", "broadcast", "before_rejection"])
def test_non_handshake_count_covers_the_whole_connection(daemon, caplog, delivery):
    async def run():
        async with connected(daemon) as (socket, welcome, _):
            if delivery == "direct":
                await daemon._send_direct(socket, [{"type": "counter.fixture"}])
                await socket.receive(kind="counter.fixture")
            elif delivery in {"broadcast", "before_rejection"}:
                daemon._clients.add(socket)  # as after an accepted hello
                await daemon.broadcast({"type": "counter.fixture"})
                await socket.receive(kind="counter.fixture")
            if delivery in {"handshake", "before_rejection"}:
                _, hello = signed_hello(daemon, welcome)
                hello["auth_v2"]["proof"] = operator_auth.encode_b64url(b"x" * operator_auth.AUTH_PROOF_BYTES)
                assert (await socket.rpc(hello))["type"] == "hello.error"
        close = one(caplog, "close")
        assert close["non_handshake_tx"] == (0 if delivery == "handshake" else 1)
    asyncio.run(run())


def test_mobile_hello_records_support_during_protected_spawn(daemon):
    async def run():
        async with connected(daemon, ScriptedSocket("192.0.2.20")) as (socket, welcome, _):
            cid, hello = signed_hello(daemon, welcome, client="pentacle-mobile")
            hello["capabilities"]["consent_open_v1"] = True
            # A protected scheduled handoff owns this lock through launch.
            async with daemon.sessions.assistant.authority_lock:
                reply = asyncio.create_task(socket.rpc(hello))
                done, _ = await asyncio.wait([reply], timeout=1)
            assert (await reply)["type"] == "ready"
            assert done, "mobile hello waited for launch authority"

            support = await daemon.store.submit(lambda c: c.execute(
                "SELECT data FROM v2_consent_clients WHERE credential_id=?", (cid,)).fetchone())
            assert json.loads(support["data"])["consent_open_v1"]

    asyncio.run(run())


def test_consent_devices_still_waits_for_authority(daemon, monkeypatch):
    async def run():
        async with connected(daemon, ScriptedSocket("192.0.2.20")) as (socket, welcome, _):
            _, hello = signed_hello(daemon, welcome)
            assert (await socket.rpc(hello))["type"] == "ready"
            auth = await daemon._auth_context(socket, {})
            entered = asyncio.Event()
            operation = daemon.store.consent_operation

            async def observe(*args):
                entered.set()
                return await operation(*args)

            monkeypatch.setattr(daemon.store, "consent_operation", observe)
            async with daemon.sessions.assistant.authority_lock:
                request = asyncio.create_task(daemon._on_consent({
                    "type": "consent_key.devices", "_auth_context": auth}))
                done, _ = await asyncio.wait([request], timeout=0.1)
                assert not entered.is_set() and not done
            assert (await request)["type"] == "consent_key.devices.ok"
            assert entered.is_set()

    asyncio.run(run())


def test_revoked_mobile_hello_cannot_register_capabilities(daemon):
    async def run():
        async with connected(daemon, ScriptedSocket("192.0.2.20")) as (socket, welcome, _):
            cid, hello = signed_hello(daemon, welcome, client="pentacle-mobile")
            hello["capabilities"]["consent_open_v1"] = True
            daemon.operator_credential_registry.revoke(cid)
            assert (await socket.rpc(hello))["type"] == "hello.error"
            assert not await daemon.store.submit(lambda c: c.execute(
                "SELECT 1 FROM v2_consent_clients WHERE credential_id=?", (cid,)).fetchone())

    asyncio.run(run())
