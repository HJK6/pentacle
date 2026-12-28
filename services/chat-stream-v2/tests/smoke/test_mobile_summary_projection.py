"""Verify summary row projection through the real WebSocket handshake and fanout."""
import asyncio
import json
from contextlib import AsyncExitStack
from types import SimpleNamespace

from websockets.asyncio.client import connect

from _shared import operator_auth
from server import Server
from main import assemble_server


async def _receive(socket, kind):
    async with asyncio.timeout(5):
        while True:
            raw = await socket.recv()
            frame = json.loads(raw)
            assert frame["type"] != "hello.error", frame
            if frame["type"] == kind:
                return raw


async def _subscribe(socket, registry, kind, mode, verified, *capabilities):
    welcome = json.loads(await _receive(socket, "welcome"))
    hello = {
        "type": "hello", "client": kind,
        "capabilities": {"assistant_composite_v1": True, **dict.fromkeys(capabilities, True)},
        "subscribe": {"events_mode": mode, "exclude_event_types": ["hosts.stats"]},
    }
    if verified:
        credential_id, envelope = registry.issue(kind)
        identity = operator_auth.decode_envelope(envelope)
        hello["auth_v2"] = {
            "scheme": operator_auth.AUTH_SCHEME,
            "credential_id": credential_id,
            "proof": operator_auth.make_proof(
                identity["proof_key"], welcome["auth"]["operator"]["nonce"], credential_id, kind,
            ),
        }
    await socket.send(json.dumps(hello))
    return await _receive(socket, "snapshot")


def _compact_json(frame):
    return json.dumps(frame, separators=(",", ":"), ensure_ascii=False)


def _without_activity(row):
    return {key: value for key, value in row.items() if key != "assistant_activity"}


def _mobile_row(row):
    return {key: value for key, value in row.items()
            if key not in {"assistant_activity", "summary_source_event", "last_tool_activity"}}


def test_only_verified_mobile_summary_omits_assistant_activity(tmp_path):
    async def run():
        stream = "fixture:assistant"
        second_stream = "fixture:secondary-assistant"
        agent_stream = "fixture:agent"
        activity = {"pending_count": 1, "inputs": {
            "input-1": {"response_state": "awaiting_reply", "final_visible_at": None},
            "input-2": {"response_state": "failed", "final_visible_at": None},
            "input-3": {"response_state": "uncertain", "final_visible_at": None},
            "input-4": {"response_state": "failed", "final_visible_at": "2026-11-28T09:59:00Z"},
        }}
        results = {"assistant_input_results": {"input-2": "failed", "input-3": "uncertain"}}
        full_row = {
            "stream_id": stream, "host": "fixture", "session_name": "assistant", "title": "Résumé",
            "provider": "composite",
            "last_tool_activity": {"category": "command", "timestamp": "2026-11-28T10:00:00Z"},
            "working": True, "working_label": "Waiting for assistant",
            "session_generation": "fixture-generation", "assistant_activity": activity,
            "summary_source_event": {"daemon_seq": 12345678},
        }
        summary_row = {key: value for key, value in full_row.items() if key != "title"}
        working = {
            "type": "working.state", "stream_id": stream, "timestamp": "2026-11-28T10:00:00Z",
            "tokens_phase": "down", "tokens_input": 10, "assistant_activity": activity,
        }
        working_states = {
            stream: working, second_stream: {**working, "stream_id": second_stream},
            agent_stream: {**_without_activity(working), "stream_id": agent_stream},
        }
        sessions = SimpleNamespace(
            list_open=lambda: [full_row], get=lambda stream_id: full_row if stream_id == stream else None,
        )
        daemon = assemble_server(port=0, local_host="fixture", sessions=sessions)
        registry = operator_auth.OperatorCredentialRegistry(tmp_path / "credentials.json")
        registry.initialize()
        daemon.operator_credential_registry = registry
        daemon.working_state_trackers.append(SimpleNamespace(snapshot=lambda _now: working_states))
        subscriptions = {
            "mobile": ("pentacle-mobile", "summary", True),
            "results_mobile": ("pentacle-mobile", "summary", True, "assistant_input_results_v1"),
            "desktop": ("pentacle", "summary", True),
            "results_desktop": ("pentacle", "summary", True, "assistant_input_results_v1"),
            "unverified_mobile": ("pentacle-mobile", "summary", False),
            "full_mobile": ("pentacle-mobile", "full", True),
        }
        inventory = {"type": "session.inventory", "sessions": [full_row]}
        frames = {}
        try:
            port = await daemon.bind()
            async with AsyncExitStack() as stack:
                sockets = {}
                for label, subscription in subscriptions.items():
                    socket = await stack.enter_async_context(
                        connect(f"ws://127.0.0.1:{port}", compression=None, proxy=None),
                    )
                    sockets[label] = socket
                    frames[label] = {"snapshot": await _subscribe(socket, registry, *subscription)}
                await daemon.broadcast(inventory)
                await daemon.broadcast(working)
                for label, socket in sockets.items():
                    frames[label]["session.inventory"] = await _receive(socket, "session.inventory")
                    frames[label]["working.state"] = await _receive(socket, "working.state")
        finally:
            await daemon.close()

        # The desktop snapshot supplies ambient header data. Assert the entire
        # session row and both working-state entries against the fixture.
        snapshot = json.loads(frames["desktop"]["snapshot"])
        assert snapshot["capabilities"]["summary_source_event"] is True
        # Documents are offered to a verified operator only; the unverified connection never lists them.
        for label, (_, _, verified, *_) in subscriptions.items():
            assert ("operator_documents_v1" in json.loads(frames[label]["snapshot"])["capabilities"]) is verified, label
        for label, (_, mode, verified, *_) in subscriptions.items():
            row = full_row if mode == "full" else summary_row
            state, states = working, working_states
            capabilities = snapshot["capabilities"]
            if not verified:
                capabilities = {key: value for key, value in capabilities.items() if key != "operator_documents_v1"}
            if label in {"mobile", "results_mobile"}:
                row = _mobile_row(row)
                state = _without_activity(state)
                states = {key: _without_activity(value) for key, value in states.items()}
                capabilities = {key: value for key, value in capabilities.items() if key != "summary_source_event"}
            if label == "results_mobile":
                # The agent's state has no activity, so it gets no results either.
                state = {**state, **results}
                states = {key: value if key == agent_stream else {**value, **results} for key, value in states.items()}
            assert frames[label] == {
                "snapshot": _compact_json({**snapshot, "capabilities": capabilities, "events_mode": mode,
                                           "sessions": [row], "working_states": states}),
                "session.inventory": _compact_json({**inventory, "sessions": [row]}),
                "working.state": json.dumps(state),
            }, label
        assert full_row["assistant_activity"] == working["assistant_activity"] == activity

    asyncio.run(run())


def test_late_setup_keeps_what_each_phone_announced(tmp_path, monkeypatch):
    async def start():
        return None

    # Only the snapshot refresh that ends the late setup matters here.
    monkeypatch.setattr("error_alerts.ErrorAlerts", lambda *_: SimpleNamespace(
        start=start, request=None, transcribe=None, send=None))
    monkeypatch.setattr("outbound_finisher.OutboundFinisher", lambda *_: SimpleNamespace(start=start))

    async def run():
        stream = "fixture:assistant"
        working = {
            "type": "working.state", "stream_id": stream, "timestamp": "2026-11-28T10:00:00Z",
            "tokens_phase": "idle", "assistant_activity": {"pending_count": 0, "inputs": {
                "input-1": {"response_state": "failed", "final_visible_at": None},
            }},
        }
        updates = [{"text": f"update {index}"} for index in range(12)]
        row = {
            "stream_id": stream, "host": "fixture", "session_name": "assistant", "provider": "composite",
            "session_generation": "fixture-generation", "status_card": {"update": "update 11", "updates": updates},
        }
        sessions = SimpleNamespace(list_open=lambda: [row], get=lambda stream_id: row if stream_id == stream else None)
        daemon = assemble_server(port=0, local_host="fixture", sessions=sessions)
        daemon.blobs = SimpleNamespace(abort_connection=lambda _socket: start())
        registry = operator_auth.OperatorCredentialRegistry(tmp_path / "credentials.json")
        registry.initialize()
        daemon.operator_credential_registry = registry
        daemon.working_state_trackers.append(SimpleNamespace(snapshot=lambda _now: {stream: working}))
        try:
            port = await daemon.bind()
            url = f"ws://127.0.0.1:{port}"
            async with (connect(url, compression=None, proxy=None) as phone,
                        connect(url, compression=None, proxy=None) as older_phone):
                await _subscribe(phone, registry, "pentacle-mobile", "summary", True,
                                 "assistant_input_results_v1", "status_log_v1")
                await _subscribe(older_phone, registry, "pentacle-mobile", "summary", True)
                await daemon.configure_error_alerts(None)
                refreshed, older = [json.loads(await _receive(socket, "snapshot")) for socket in (phone, older_phone)]
                await daemon.broadcast({"type": "session.inventory", "sessions": [row]})
                await daemon.broadcast(working)
                rows, older_rows = [json.loads(await _receive(socket, "session.inventory"))["sessions"]
                                    for socket in (phone, older_phone)]
                state, older_state = [json.loads(await _receive(socket, "working.state")) for socket in (phone, older_phone)]
        finally:
            await daemon.close()

        slim = _without_activity(working)
        with_results = {**slim, "assistant_input_results": {"input-1": "failed"}}
        short = {**row, "status_card": {**row["status_card"], "updates": updates[-5:], "updates_total": 12}}
        # In the refreshed snapshot and in every frame after it.
        assert (refreshed["working_states"], refreshed["sessions"]) == ({stream: with_results}, [short])
        assert (state, rows) == (with_results, [short])
        assert (older["working_states"], older["sessions"]) == ({stream: slim}, [row])
        assert (older_state, older_rows) == (slim, [row])

    asyncio.run(run())
