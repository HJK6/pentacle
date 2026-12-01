"""Spawn and await_spawn wait for boot reconciliation to finish (test #18).

`bind()` serves before init, so a spawn arriving in the boot window could have
its reservation adopted or released underneath it. The server gates spawn on a
`spawn_ready` event that `main.py` clears before bind and sets once
`reconcile_spawn_intents()` returns. `await_spawn` waits on the same gate: a
client reconnecting after a restart must not read an interrupted spawn's
retained `indeterminate` before startup adoption settles it. Every other verb
must keep serving immediately (port-bind-first is spec constraint 1,
non-negotiable).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from server import Server  # noqa: E402
from main import assemble_server
from store import STREAM_TOKEN_HASH_VERSION
from test_agent_requested_compact import LocalPeer
from test_send_semantics import FakeTmux, HOST, NAME, _new_comms, _open


class StubSpawn:
    def __init__(self) -> None:
        self.calls = 0
        self.awaits = 0

    async def await_spawn(self, msg: dict) -> dict:
        self.awaits += 1
        return {"type": "await_spawn.ok", "ok": True, "state": "ready"}

    async def spawn(self, msg: dict, local_host: str) -> dict:
        self.calls += 1
        return {"type": "spawn.ok", "ok": True, "stream_id": "localhost:x"}


def test_spawn_waits_for_the_gate_but_other_verbs_do_not() -> None:
    async def _go() -> None:
        spawn = StubSpawn()
        server = assemble_server(spawnctl=spawn, local_host="localhost")
        server.spawn_ready.clear()  # boot window: gate closed

        task = asyncio.create_task(
            server._dispatch('{"type": "spawn", "request_id": "s1"}')
        )

        # A non-spawn verb serves immediately even while the gate is closed —
        # this is what proves ONLY spawn is gated (port-bind-first is intact).
        pong = await asyncio.wait_for(
            server._dispatch('{"type": "ping", "request_id": "p1"}'), timeout=1
        )
        assert pong[0]["type"] == "pong"

        # The spawn is parked: give it ample loop turns, it must not run. On
        # revert (no `await self.spawn_ready.wait()`) it runs here and fails this.
        await asyncio.sleep(0.05)
        assert spawn.calls == 0, "spawn ran during the boot window"
        assert not task.done()

        # Reconciliation done → open the gate → the spawn proceeds.
        server.spawn_ready.set()
        frames = await asyncio.wait_for(task, timeout=1)
        assert spawn.calls == 1
        assert frames[0]["type"] == "spawn.ok"

    asyncio.run(_go())


def test_await_spawn_waits_for_the_gate() -> None:
    async def _go() -> None:
        spawn = StubSpawn()
        server = assemble_server(spawnctl=spawn, local_host="localhost")
        server.spawn_ready.clear()  # restarted daemon: startup reconcile running

        task = asyncio.create_task(
            server._dispatch('{"type": "await_spawn", "request_id": "a1", "spawn_request_id": "spawn-1"}')
        )
        await asyncio.sleep(0.05)
        assert spawn.awaits == 0, "await_spawn read outcomes before boot reconciliation settled them"
        assert not task.done()

        server.spawn_ready.set()
        frames = await asyncio.wait_for(task, timeout=1)
        assert spawn.awaits == 1
        assert frames[0]["type"] == "await_spawn.ok"

    asyncio.run(_go())


@pytest.mark.parametrize("invalidation", ["none", "generation", "socket"])
def test_authenticated_await_spawn_does_not_block_send(tmp_path, monkeypatch, invalidation):
    async def run():
        transport = FakeTmux()
        comms, store, sessions = _new_comms(transport, tmp_path)
        target = f"{HOST}:{NAME}"
        sender = f"{HOST}:v2-sender"
        token = "synthetic-await-spawn-sender-token"
        peer = LocalPeer()
        try:
            await _open(comms, sessions)
            original = await sessions.open(HOST, "v2-sender", provider="codex")
            assert await store.grant_stream_token(
                HOST, "v2-sender", hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION
            ) == "ok"
            assert await store.set_spawn_outcome(HOST, NAME, "delivered", request_id="previous-spawn",
                                                 delivery_evidence="confirmed")
            server = assemble_server(store=store, sessions=sessions, spawnctl=comms.spawnctl, comms=comms)
            lookup_started, release_lookup = asyncio.Event(), asyncio.Event()
            lookup = store.get_spawn_outcome_by_request_id

            async def held_lookup(request_id):
                outcome = await lookup(request_id)
                lookup_started.set()
                await release_lookup.wait()
                return outcome

            monkeypatch.setattr(store, "get_spawn_outcome_by_request_id", held_lookup)

            async def rpc(verb, request_id, **fields):
                [reply] = await server._dispatch(json.dumps({
                    "type": verb, "request_id": request_id, "from_stream_id": sender,
                    "stream_token": token, **fields,
                }), websocket=peer)
                return reply

            parked = asyncio.create_task(rpc("await_spawn", "await-one", spawn_request_id="previous-spawn"))
            try:
                await asyncio.wait_for(lookup_started.wait(), 2)
                send = {"stream_id": target, "text": "ordinary peer input"}
                first = await asyncio.wait_for(rpc("send", "same-send", **send), 2)
                assert first["type"] == "send.result" and first["submission_confirmed"] is True
                assert first["to_stream_id"] == target
                replay = await asyncio.wait_for(rpc("send", "same-send", **send), 2)
                assert replay["coalesced"] is True
                assert transport.pastes == [f"[from {sender}] [send:same-send]\nordinary peer input"]
                assert not parked.done()

                if invalidation == "generation":
                    reopened = await sessions.open(HOST, "v2-sender", provider="codex")
                    assert reopened["session_generation"] != original["session_generation"]
                elif invalidation == "socket":
                    rejected = await rpc("hello", "reject-socket", auth_v2={})
                    assert rejected["error_code"] == "operator_auth_invalid"
            finally:
                release_lookup.set()
                result = await asyncio.wait_for(parked, 2)

            assert result["request_id"] == "await-one"
            if invalidation == "none":
                assert result["type"] == "await_spawn.ok" and result["state"] == "ready"
                assert result["stream_id"] == target and result["delivery_evidence"] == "confirmed"
            else:
                expected = "actor_generation_changed" if invalidation == "generation" else "authentication_required"
                assert result["type"] == "await_spawn.error" and result["error_code"] == expected
                assert {"state", "stream_id", "session", "delivery_evidence"}.isdisjoint(result)
        finally:
            store.stop()

    asyncio.run(run())
