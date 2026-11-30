"""Chat core names no feature to tell it about a recorded fact (D5 reactions).

Assembly in `main.py` attaches each reaction as a callback; chat core calls it
at the same stage, keeping the await, the order and the error handling.
"""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

from main import assemble_server

ROOT = Path(__file__).resolve().parents[1]

#: Per chat-core file, the reaction calls that moved to assembly.
MOVED = {
    "server.py": (r"record_scoped_owner\(", r"record_verification\(", r"lane_rulings\.tick\(",
                  r"wake_route_worker\(", r"error_alerts\.emit\(", r"ErrorFact"),
}


def test_chat_core_names_no_moved_reaction():
    found = [f"{name}:{number}: {line.strip()}"
             for name, patterns in MOVED.items()
             for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
             if any(re.search(pattern, line) for pattern in patterns)]
    assert found == []


def test_spawn_unfreeze_reply_waits_for_the_lane_rulings_tick():
    calls = []

    async def clear_spawn_freeze(host):
        calls.append(("clear", host))
        return {"type": "spawn.unfreeze.ok"}

    async def tick():
        calls.append(("tick",))

    async def run():
        server = assemble_server(local_host="fixture-chat")
        server.spawnctl = SimpleNamespace(clear_spawn_freeze=clear_spawn_freeze)
        server.lane_rulings = SimpleNamespace(tick=tick)
        assert await server._on_spawn_unfreeze({"host": "fixture-chat"}) == {"type": "spawn.unfreeze.ok"}
        assert calls == [("clear", "fixture-chat"), ("tick",)]
        server.lane_rulings = None
        assert await server._on_spawn_unfreeze({"host": "fixture-chat"}) == {"type": "spawn.unfreeze.ok"}

    asyncio.run(run())


def test_assistant_rebind_flushes_before_waking_the_route_worker():
    async def run(*, duplicate=False, wake_fails=False):
        calls = []

        async def rebind(msg, *, actor_stream_id):
            calls.append("rebind")
            return {"type": "assistant.rebind.ok", "duplicate": duplicate}

        def wake_route_worker():
            calls.append("wake")
            if wake_fails:
                raise RuntimeError("injected wake fault")

        async def flush(_composite):
            calls.append("flush")

        composite = SimpleNamespace(rebind=rebind, wake_route_worker=wake_route_worker,
                                    config=SimpleNamespace(stream_id="fixture-chat:assistant"))
        server = assemble_server(local_host="fixture-chat")
        server._composite_for_message = lambda _msg: composite
        server._flush_composite_tells = flush
        receipt = await server._on_assistant_rebind(
            {"_auth_context": {"token_verified": True, "stream_id": "fixture-chat:root"}})
        return receipt["duplicate"], calls

    assert asyncio.run(run()) == (False, ["rebind", "flush", "wake"])
    assert asyncio.run(run(wake_fails=True)) == (False, ["rebind", "flush", "wake"])
    assert asyncio.run(run(duplicate=True)) == (True, ["rebind"])
