"""Updates go only to connections that completed their sign-in, over every way in."""
import asyncio
import json

import pytest

import satellite
import server as server_module
from event_push import EventPush
from _shared import operator_auth
from test_connection_logging import ScriptedSocket, connected, daemon, issue_seat, signed_hello
from test_server_fanout_auth_boundary import flush, peer, sent_since

UPDATES = [
    {"type": "chat.event", "event": {"stream_id": "fixture:seat", "kind": "ASSIST_TEXT", "text": "made up"}},
    {"type": "thread.updated", "thread_id": "thr-made-up"},
]
LOCAL = {"type": "hello", "client": "native-tool", "subscribe": {"mode": "rpc", "snapshot": False}}


async def updates(daemon, socket):
    start = len(socket.sent)
    for frame in UPDATES:
        await daemon.broadcast(frame)
    await flush(daemon)
    return [frame["type"] for frame in sent_since(socket, start)]


ALL = [frame["type"] for frame in UPDATES]


@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize("transport", ["native", "remote", "origin"])
def test_a_connection_gets_no_update_before_its_sign_in(daemon, transport, tls):
    async def run():
        await issue_seat(daemon)
        async with connected(daemon, peer(transport), tls=tls) as (socket, welcome, _):
            assert await updates(daemon, socket) == []
            assert [json.loads(raw)["type"] for raw in socket.sent] == ["welcome"]
            _, hello = signed_hello(daemon, welcome)
            assert (await socket.rpc(hello, kind="ready"))["type"] == "ready"
            assert await updates(daemon, socket) == ALL
    asyncio.run(run())


def test_health_and_local_requests_without_a_sign_in_get_their_answer_and_nothing_else(daemon):
    async def run():
        await issue_seat(daemon)
        async with connected(daemon) as (socket, _, _):
            assert (await socket.rpc({"type": "ping"}))["type"] == "pong"
            assert (await socket.rpc({"type": "list_sessions"}))["type"] == "list_sessions.ok"
            assert await updates(daemon, socket) == []
            assert [json.loads(raw)["type"] for raw in socket.sent] == ["welcome", "pong", "list_sessions.ok"]
    asyncio.run(run())


@pytest.mark.parametrize("transport", ["native", "remote"])
def test_a_token_on_a_request_is_no_sign_in(daemon, transport):
    async def run():
        token, _ = await issue_seat(daemon)
        async with connected(daemon, peer(transport)) as (socket, _, _):
            reply = await socket.rpc({"type": "list_sessions", "from_stream_id": "fixture:seat", "stream_token": token})
            assert reply["type"] == "list_sessions.ok"
            assert await updates(daemon, socket) == []
            assert (await socket.rpc({**LOCAL, "from_stream_id": "fixture:seat", "stream_token": token},
                                     kind="ready"))["type"] == "ready"
            assert await updates(daemon, socket) == ALL
    asyncio.run(run())


def test_nothing_is_missed_from_the_accepted_sign_in_on(daemon, monkeypatch):
    """What is said while the first list is put together reaches the client, as before."""
    async def run():
        await issue_seat(daemon)
        reading, resume = asyncio.Event(), asyncio.Event()
        original = daemon.store.all_role_sources

        async def slow(*args, **kwargs):
            reading.set()
            await resume.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(daemon.store, "all_role_sources", slow)
        await daemon.sessions.refresh()
        async with connected(daemon) as (socket, _, _):
            socket.feed({"type": "hello", "client": "native-tool"})
            await asyncio.wait_for(reading.wait(), 2)
            try:
                assert await updates(daemon, socket) == ALL
            finally:
                resume.set()
            assert (await socket.receive(kind="snapshot"))["type"] == "snapshot"
    asyncio.run(run())


@pytest.mark.parametrize("transport", ["native", "remote"])
def test_a_seat_that_closed_gets_no_further_update(daemon, transport):
    async def run():
        token, _ = await issue_seat(daemon)
        await daemon.sessions.refresh()
        async with connected(daemon, peer(transport)) as (socket, _, _):
            await socket.rpc({**LOCAL, "from_stream_id": "fixture:seat", "stream_token": token}, kind="ready")
            assert await updates(daemon, socket) == ALL
            await daemon.sessions.mark_closed("fixture", "seat")
            assert await updates(daemon, socket) == []
            assert socket not in daemon._clients
    asyncio.run(run())


@pytest.mark.parametrize("transport", ["native", "remote", "origin"])
def test_a_revoked_credential_ends_its_connection_and_no_other(daemon, transport):
    async def run():
        async with connected(daemon, peer(transport)) as (gone, one, _), connected(daemon, peer(transport)) as (stays, two, _):
            revoked, hello = signed_hello(daemon, one)
            await gone.rpc(hello, kind="ready")
            await stays.rpc(signed_hello(daemon, two)[1], kind="ready")
            assert await updates(daemon, gone) == await updates(daemon, stays) == ALL
            daemon.operator_credential_registry.revoke(revoked)
            start = len(stays.sent)
            assert await updates(daemon, gone) == []
            assert [frame["type"] for frame in sent_since(stays, start)] == ALL
            assert gone.close_calls == [(1008, "operator_credential_revoked")] and not stays.close_calls
    asyncio.run(run())


def test_an_update_that_waits_is_dropped_when_the_sign_in_is_lost(daemon):
    async def run():
        token, _ = await issue_seat(daemon)
        await daemon.sessions.refresh()
        async with connected(daemon) as (socket, _, _):
            await socket.rpc({**LOCAL, "from_stream_id": "fixture:seat", "stream_token": token}, kind="ready")
            lock, start = daemon._client_send_locks[socket], len(socket.sent)
            async with lock:
                for frame in UPDATES:
                    await daemon.broadcast(frame)
                context = await daemon._auth_context(socket, {"stream_token": "not-the-token"})
                assert not context["token_verified"]
            await flush(daemon)
            assert sent_since(socket, start) == []
            # The same proof again brings the updates back, without a new connection.
            await socket.rpc({"type": "list_sessions", "stream_token": token})
            assert await updates(daemon, socket) == ALL
    asyncio.run(run())


@pytest.mark.parametrize("ends", ["credential revoked", "seat closed"])
@pytest.mark.parametrize("transport", ["native", "remote"])
def test_an_update_that_waits_is_dropped_when_the_sign_in_ends_elsewhere(daemon, transport, ends):
    async def run():
        async with connected(daemon, peer(transport)) as (gone, one, _), connected(daemon, peer(transport)) as (stays, two, _):
            if ends == "seat closed":
                token, _ = await issue_seat(daemon)
                await daemon.sessions.refresh()
                await gone.rpc({**LOCAL, "from_stream_id": "fixture:seat", "stream_token": token}, kind="ready")
            else:
                revoked, hello = signed_hello(daemon, one)
                await gone.rpc(hello, kind="ready")
            await stays.rpc(signed_hello(daemon, two)[1], kind="ready")
            starts = {socket: len(socket.sent) for socket in (gone, stays)}
            async with daemon._client_send_locks[gone], daemon._client_send_locks[stays]:
                for frame in UPDATES:
                    await daemon.broadcast(frame)
                if ends == "seat closed":
                    await daemon.sessions.mark_closed("fixture", "seat")
                else:
                    daemon.operator_credential_registry.revoke(revoked)
            await flush(daemon)
            assert sent_since(gone, starts[gone]) == []
            assert [frame["type"] for frame in sent_since(stays, starts[stays])] == ALL
            assert gone.close_calls == ([] if ends == "seat closed" else [(1008, "operator_credential_revoked")])
            assert not stays.close_calls
    asyncio.run(run())


def test_another_seats_request_does_not_sign_out_a_local_tool(daemon):
    async def run():
        await issue_seat(daemon)
        async with connected(daemon) as (socket, _, _):
            await socket.rpc(LOCAL, kind="ready")
            await socket.rpc({"type": "list_sessions", "stream_token": "not-a-token"})
            assert await updates(daemon, socket) == ALL
    asyncio.run(run())


def test_a_refused_request_is_answered_before_the_sign_in(daemon, monkeypatch):
    async def run():
        async with connected(daemon) as (socket, _, _):
            monkeypatch.setattr(daemon._admission_pools["ordinary"], "acquire", lambda *args, **kwargs: None)
            assert (await socket.rpc({"type": "list_sessions"}))["error_code"] == "server_overloaded"
    asyncio.run(run())


# -- the time limit ------------------------------------------------------------


@pytest.mark.parametrize("does", ["nothing", "pings", "is refused", "fails its proof"])
@pytest.mark.parametrize("transport", ["native", "remote"])
def test_a_connection_that_never_signs_in_is_closed(daemon, monkeypatch, transport, does):
    monkeypatch.setattr(server_module, "SIGN_IN_LIMIT_S", 0.05)

    async def run():
        async with connected(daemon, peer(transport)) as (socket, welcome, _):
            if does == "pings":
                assert (await socket.rpc({"type": "ping"}))["type"] == "pong"
            elif does == "is refused":
                assert (await socket.rpc({"type": "no.such.verb"}))["type"].endswith(".error")
            elif does == "fails its proof":
                _, hello = signed_hello(daemon, welcome)
                hello["auth_v2"]["proof"] = operator_auth.encode_b64url(b"x" * operator_auth.AUTH_PROOF_BYTES)
                assert (await socket.rpc(hello))["type"] == "hello.error"
            async with asyncio.timeout(2):
                while not socket.close_calls:
                    await asyncio.sleep(0.01)
            assert socket.close_calls == [(1008, "sign_in_timeout")]
    asyncio.run(run())


@pytest.mark.parametrize("does", ["signs in", "asks", "waits for an answer"])
def test_a_connection_in_use_is_not_closed(daemon, monkeypatch, does):
    monkeypatch.setattr(server_module, "SIGN_IN_LIMIT_S", 0.05)

    async def run():
        async with connected(daemon) as (socket, _, _):
            release = asyncio.Event()
            if does == "signs in":
                await socket.rpc(LOCAL, kind="ready")
            elif does == "asks":
                assert (await socket.rpc({"type": "list_sessions"}))["type"] == "list_sessions.ok"
            else:
                async def parked(_msg):
                    await release.wait()
                    return {"type": "list_sessions.ok", "active": []}
                monkeypatch.setitem(daemon.handlers, "list_sessions", parked)
                socket.feed({"type": "list_sessions", "request_id": "parked"})
            await asyncio.sleep(0.2)
            assert not socket.close_calls
            release.set()
            if does == "waits for an answer":
                assert (await socket.receive(request_id="parked"))["type"] == "list_sessions.ok"
                await asyncio.sleep(0.15)
                assert not socket.close_calls
    asyncio.run(run())


@pytest.mark.parametrize("secret,sha,stays", [("shared", "right", True), ("shared", "old", True), ("wrong", "right", False)])
def test_a_satellite_stays_connected_without_a_hello(daemon, monkeypatch, secret, sha, stays):
    """Also one that is told to update first. The real first message of the satellite against the real check of its secret."""
    monkeypatch.setattr(server_module, "SIGN_IN_LIMIT_S", 1.5)  # the satellite measures its machine first

    async def run():
        push = EventPush(daemon.store, daemon.broadcast, None, recent_limit=10, sessions=daemon.sessions)
        monkeypatch.setenv("PENTACLE_EVENT_PUSH_SECRET", "shared")

        async def verdict(host, version):
            return {"status": "ok" if version == "right" else "mismatch", "target_sha": "right"}

        monkeypatch.setattr(push, "_version_verdict", verdict)
        push.host_stats_handler = daemon.merge_host_stats
        monkeypatch.setitem(daemon.handlers, "host.stats", push.handle_host_stats)
        async with connected(daemon, peer("remote")) as (socket, _, _):
            class Wire:
                async def send(self, raw):
                    socket.feed(raw)

                async def recv(self):
                    return json.dumps(await socket.receive())

            worker = satellite.Satellite(satellite.SatelliteConfig(host="worker", push_secret=secret))
            worker.sha = sha
            ack = await worker._send_host_stats(Wire())
            assert ack["type"] == ("host.stats.ok" if (secret, sha) == ("shared", "right") else "host.stats.error")
            assert await updates(daemon, socket) == []
            await asyncio.sleep(1.8)
            assert socket.close_calls == ([] if stays else [(1008, "sign_in_timeout")])
    asyncio.run(run())
