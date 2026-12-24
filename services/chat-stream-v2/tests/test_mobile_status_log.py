"""A phone that can expand a chat's update log gets its newest entries in the
list and reads the rest on request. An older phone keeps getting all of them."""

from __future__ import annotations

import asyncio
import json

import pytest

from main import assemble_server, assemble_sessions
from store import Store
from test_client_feed_volume import LocalSocket, _attach

TEXTS = [f"update {index}" for index in range(12)]


def _texts(row: dict) -> list[str]:
    return [entry["text"] for entry in row["status_card"]["updates"]]


@pytest.mark.parametrize("surface", ["hello", "inventory"])
@pytest.mark.parametrize("count", [5, 12])
def test_only_a_phone_that_can_expand_the_log_gets_a_short_one(surface, count) -> None:
    async def run() -> None:
        store = Store(":memory:")
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="alpha")
            await sessions.open("alpha", "seat", visibility="visible", role="worker")
            for text in TEXTS[:count]:
                await sessions.set_status_card("alpha", "seat", {"update": text})
            server = assemble_server(store=store, sessions=sessions)
            server.inventory_ready.set()
            able, older, cli = clients = LocalSocket(), LocalSocket(), LocalSocket()
            server._uses_mobile_summary = lambda ws: ws in (able, older)
            rows = {}
            for ws in clients:
                _attach(server, ws)
                hello = await server._dispatch(json.dumps({
                    "type": "hello", "subscribe": {"events_mode": "summary"},
                    "capabilities": {"status_log_v1": ws is not older},
                }), websocket=ws)
                rows[ws] = next(frame for frame in hello if frame["type"] == "snapshot")["sessions"][0]
            if surface == "inventory":
                server._enqueue = lambda ws, _type, encoded: rows.update({ws: json.loads(encoded)["sessions"][0]})
                rows.clear()
                await server.broadcast({"type": "session.inventory", "sessions": sessions.list_open()})

            assert _texts(rows[able]) == TEXTS[:count][-5:]
            assert rows[able]["status_card"].get("updates_total") == (12 if count == 12 else None)
            assert rows[able]["status_card"]["update"] == TEXTS[count - 1]
            for ws in (older, cli):
                assert _texts(rows[ws]) == TEXTS[:count]
                assert "updates_total" not in rows[ws]["status_card"]

            full = await server._dispatch(json.dumps({
                "type": "inspect_stream", "stream_id": "alpha:seat", "event_tail": 0}), websocket=able)
            assert _texts((full[0] if isinstance(full, list) else full)["session"]) == TEXTS[:count]

            server._unregister_client(able)
            assert able not in server._client_status_log_v1
        finally:
            store.stop()

    asyncio.run(run())
