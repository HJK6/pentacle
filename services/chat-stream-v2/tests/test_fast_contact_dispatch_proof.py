import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest
from server import ASSISTANT_ALIAS, Server, VerbError
from main import assemble_server
from test_system_notification_producer import Peer

DISPATCH = "assistant-direct-" + "a" * 32
INPUT = "test-input-1"
FD = "test:frontdesk"
GEN = "test-generation"


def fixture_row():
    row = {"stream_id": "fixture:assistant", "input_identity": INPUT,
            "routing_state": "resolved", "delivery_state": "landed",
            "route_target": FD, "route_target_generation": GEN,
            "actor_stream_id": "operator:12345678-1234-1234-1234-123456789abc",
            "body": "add Test Person, +12025550123, garden",
            "route_json": json.dumps({"admission_mode": "direct_primary"}), "created_at": "2026-11-20T00:00:00Z"}
    canonical = json.dumps({"body": row["body"], "attachments": [], "reply_to_message_id": None,
                            "reply_to_question_id": None}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    row["payload_digest"] = hashlib.sha256(canonical.encode()).hexdigest()
    return row


def test_proof_requires_current_fd_and_matching_operator_dispatch(monkeypatch):
    import named_contact
    async def run():
        row = fixture_row()
        async def find(dispatch):
            return row if dispatch == DISPATCH else None
        server = assemble_server(store=SimpleNamespace(find_assistant_composite_route_by_dispatch=find))
        config = SimpleNamespace(stream_id="fixture:assistant", direct_primary=True, direct_primary_stream_id=FD, direct_primary_generation=GEN)
        server._composites = lambda: {ASSISTANT_ALIAS: SimpleNamespace(enabled=True, config=config)}
        msg = {"dispatch_id": DISPATCH, "input_id": INPUT,
               "_auth_context": {"token_verified": True, "stream_id": FD, "session_generation": GEN}}
        result = await server._on_contact_dispatch_proof(msg)
        assert result["text_sha256"] == hashlib.sha256(row["body"].encode()).hexdigest()
        assert "body" not in result and "actor_stream_id" not in result
        phone = "+1" + "202555" + "0108"
        lookup = []
        def resolve(name):
            lookup.append(name)
            return "Test Person", phone
        monkeypatch.setattr(named_contact, "resolve", resolve)
        named = await server._on_contact_dispatch_proof(msg | {"resolve_name": "Test"})
        assert named["recipient_binding"] == named_contact.binding(DISPATCH, "Test", "Test Person", phone)
        assert phone not in json.dumps(named) and "Test Person" not in json.dumps(named)
        with pytest.raises(VerbError):
            await server._on_contact_dispatch_proof(msg | {"resolve_name": "Missing"})
        with pytest.raises(VerbError):
            await server._on_contact_dispatch_proof(msg | {"resolve_name": "Test", "_auth_context": {}})
        assert lookup == ["Test"]
        for field, value in [("actor_stream_id", "desk:sms"), ("delivery_state", "uncertain"),
                             ("route_target_generation", "other"), ("route_json", '{"desk_dispatch":true}')]:
            old = row[field]; row[field] = value
            with pytest.raises(VerbError):
                await server._on_contact_dispatch_proof(msg)
            row[field] = old
        with pytest.raises(VerbError):
            await server._on_contact_dispatch_proof(msg | {"_auth_context": {"token_verified": False}})
    asyncio.run(run())


def test_proof_connection_refuses_other_verbs_and_does_not_emit_tokens(caplog):
    async def run():
        server = assemble_server()
        peer = Peer("127.0.0.1")
        server._contact_proof_clients.add(peer)
        for verb in ("send", "report", "hello", "list_sessions", "unknown.verb"):
            frame = {"type": verb, "request_id": "test", "stream_token": "synthetic-contact-token"}
            result = (await server._dispatch(json.dumps(frame), websocket=peer))[0]
            assert result["error_code"] == "contact_proof_only"
            assert "synthetic-contact-token" not in json.dumps(result)
        assert server._frame_for_client(peer, "chat.event", {}) is None
        assert "synthetic-contact-token" not in caplog.text
    asyncio.run(run())


def test_named_proof_fails_closed_and_preserves_directory_errors(monkeypatch):
    import named_contact

    async def run():
        row = fixture_row()
        async def find(_dispatch):
            return row
        store = SimpleNamespace(find_assistant_composite_route_by_dispatch=find)
        config = SimpleNamespace(stream_id="fixture:assistant", direct_primary=True,
                                 direct_primary_stream_id=FD, direct_primary_generation=GEN)
        msg = {"dispatch_id": DISPATCH, "input_id": INPUT, "resolve_name": "Test",
               "_auth_context": {"token_verified": True, "stream_id": FD, "session_generation": GEN}}
        for server in (Server(store=store), assemble_server(store=store)):
            server._composites = lambda: {ASSISTANT_ALIAS: SimpleNamespace(enabled=True, config=config)}
            def unavailable(_name):
                raise named_contact.DirectoryUnavailable()
            monkeypatch.setattr(named_contact, "resolve", unavailable)
            with pytest.raises(VerbError) as error:
                await server._on_contact_dispatch_proof(msg)
            assert error.value.code == "directory_unavailable"
        def unresolved(_name):
            raise named_contact.Unresolved()
        monkeypatch.setattr(named_contact, "resolve", unresolved)
        with pytest.raises(VerbError) as error:
            await server._on_contact_dispatch_proof(msg)
        assert error.value.code == "recipient_unresolved"
        with pytest.raises(VerbError) as error:
            await server._on_contact_dispatch_proof(msg | {"resolve_name": "Absent"})
        assert error.value.code == "recipient_unresolved"

    asyncio.run(run())


def test_proof_connection_uses_seat_token_once_without_logging(tmp_path, caplog):
    from store import Store, STREAM_TOKEN_HASH_VERSION
    async def run():
        store = Store(str(tmp_path / "state.db"))
        store.start()
        server = assemble_server(store=store)
        peer = Peer("127.0.0.1")
        token = "synthetic-proof-seat-token"
        try:
            await store.open_session("test", "frontdesk")
            await store.grant_stream_token("test", "frontdesk", hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION)
            seat = await store.fetch_session("test", "frontdesk")
            generation = seat["session_generation"]
            row = fixture_row() | {"route_target_generation": generation}
            async def find(dispatch):
                return row if dispatch == DISPATCH else None
            store.find_assistant_composite_route_by_dispatch = find
            config = SimpleNamespace(stream_id="fixture:assistant", direct_primary=True, direct_primary_stream_id=FD, direct_primary_generation=generation)
            server._composites = lambda: {ASSISTANT_ALIAS: SimpleNamespace(enabled=True, config=config)}
            server._register_client(peer)
            hello = {"type": "hello", "request_id": "hello", "client": "fast-contact-proof-v1",
                     "from_stream_id": FD, "stream_token": token, "subscribe": {"snapshot": False, "mode": "rpc"}}
            ready = (await server._dispatch(json.dumps(hello), websocket=peer))[0]
            assert ready["type"] == "ready"
            request = {"type": "contact.dispatch.proof", "request_id": "proof", "dispatch_id": DISPATCH, "input_id": INPUT}
            result = (await server._dispatch(json.dumps(request), websocket=peer))[0]
            assert result["type"] == "contact.dispatch.proof.ok", result
            second = (await server._dispatch(json.dumps(request), websocket=peer))[0]
            assert second["error_code"] == "contact_proof_consumed"
            assert token not in json.dumps([ready, result, second]) and token not in caplog.text
        finally:
            server._unregister_client(peer)
            store.stop()
    asyncio.run(run())
