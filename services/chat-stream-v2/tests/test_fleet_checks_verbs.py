"""The daemon verbs the desk uses: registered, authorized, and reachable on the real socket."""
import asyncio
import json
from uuid import uuid4

import pytest
from websockets.asyncio.client import connect

from sessions import VerbError
from test_desk_heartbeat import OPERATOR
from test_thread_publish_tags import run


async def assembled(h):
    from main import assemble_server

    server = assemble_server(host="127.0.0.1", port=0, store=h.store, sessions=None, local_host="fixture", dot_tls_port=0)
    server.assistant_composite = h.composite
    await server.thread_ledger.initialize()
    await server.desk_heartbeat.initialize()
    return server


def test_the_verbs_are_registered_and_the_read_is_lock_free(tmp_path):
    async def body(h):
        server = await assembled(h)
        try:
            assert {"heartbeat.checks", "heartbeat.check.remove"} <= set(server.handlers)
            assert "heartbeat.checks" in server.lock_free_reads
            assert "heartbeat.check.remove" not in server.lock_free_reads
        finally:
            await server.close()
    run(tmp_path, body)


def test_read_set_through_the_ledger_and_remove_round_trip(tmp_path):
    async def body(h):
        server = await assembled(h)
        try:
            handler = server.handlers["heartbeat.checks"]
            await server.thread_ledger.request("setting.set", {"name": "check.fleet.mode", "value": "observe"}, OPERATOR)
            reply = await handler({"type": "heartbeat.checks", "_auth_context": OPERATOR})
            assert reply["type"] == "heartbeat.checks.ok"
            fleet = next(r for r in reply["checks"] if r["key"] == "fleet")
            assert (fleet["mode"], fleet["source"], fleet["failures"]) == ("observe", "override", 0)
            removed = await server.handlers["heartbeat.check.remove"](
                {"type": "heartbeat.check.remove", "key": "fleet", "_auth_context": OPERATOR})
            assert removed["type"] == "heartbeat.check.remove.ok" and removed["mode"] == "off" and removed["removed"]
            with pytest.raises(VerbError) as error:
                await server.handlers["heartbeat.check.remove"](
                    {"type": "heartbeat.check.remove", "key": "nope", "_auth_context": OPERATOR})
            assert error.value.code == "heartbeat_check_unknown"
            with pytest.raises(VerbError) as error:
                await handler({"type": "heartbeat.checks", "_auth_context": {}})
            assert error.value.code == "heartbeat_unauthorized"
        finally:
            await server.close()
    run(tmp_path, body)


def test_the_socket_refuses_an_unauthenticated_caller(tmp_path):
    async def body(h):
        server = await assembled(h)
        port = await server.bind()
        try:
            async with connect(f"ws://127.0.0.1:{port}") as socket:
                for verb, extra in (("heartbeat.checks", {}), ("heartbeat.check.remove", {"key": "fleet"})):
                    identity = str(uuid4())
                    await socket.send(json.dumps({"type": verb, "request_id": identity, **extra}))
                    async with asyncio.timeout(3):
                        while True:
                            reply = json.loads(await socket.recv())
                            if reply.get("request_id") == identity:
                                break
                    assert reply["type"] == verb + ".error"
        finally:
            await server.close()
    run(tmp_path, body)


def test_a_failing_check_never_stops_the_ping_and_silence_loop(tmp_path, monkeypatch):
    async def body(h):
        from test_fleet_checks_settings import make

        feature = make(h)
        calls = []

        async def broken():
            calls.append("fleet")
            raise RuntimeError("check bug")

        async def silence():
            calls.append("silence")
        monkeypatch.setattr(feature.fleet, "tick", broken)
        monkeypatch.setattr(feature, "tick", silence)

        async def no_wait(_s):
            await asyncio.sleep(0)
        monkeypatch.setattr(feature.wake, "wait", no_wait)
        loop = asyncio.create_task(feature.run_forever())
        try:
            async with asyncio.timeout(3):
                while calls.count("silence") < 3:
                    await asyncio.sleep(0.01)
            assert "fleet" in calls and not loop.done()
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
    run(tmp_path, body)
