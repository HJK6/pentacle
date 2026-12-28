"""Operator documents at the server: Bart's input, the ability and the images-only paths.

Synthetic data only.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import store_attachments as od
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from comms import validate_send_attachments, AttachmentValidationError
from main import assemble_server, assemble_sessions
from sessions import VerbError
from store import Store
from test_assistant_composite_server import COMPOSITE_HOST, COMPOSITE_STREAM, ROUTER_ENDPOINT, _Comms
from test_operator_documents import CREDENTIAL, OPERATOR, PDF, PDF_SHA, SEAT, _doc, _row, _comms
from test_send_semantics import HOST, NAME, PNG, SHA, FakeBlobStore


@pytest.fixture(autouse=True)
def documents_on(monkeypatch):
    monkeypatch.setenv(od.SETTING, "1")


async def _bart():
    return await _assistant_server()


async def _assistant_server():
    store = Store(":memory:")
    store.start()
    sessions = assemble_sessions(store, tmux=None, local_host=COMPOSITE_HOST)
    comms = _Comms()
    comms.blob_store = FakeBlobStore({SHA: PNG, PDF_SHA: PDF})
    composite = AssistantComposite(store, config=AssistantCompositeConfig(
        enabled=True, stream_id=COMPOSITE_STREAM, router_endpoint=ROUTER_ENDPOINT))
    await composite.ensure_projection()
    await sessions.refresh()
    server = assemble_server(store=store, sessions=sessions, comms=comms, local_host=COMPOSITE_HOST)
    server.assistant_composite = composite
    return store, server, comms


async def _copy_route(store, route):
    def op(conn):
        columns = [row[1] for row in conn.execute("PRAGMA table_info(v2_assistant_composite_routes)")]
        row = {key: route[key] for key in columns if key in route}
        conn.execute(f"INSERT INTO v2_assistant_composite_routes({','.join(row)}) VALUES({','.join('?' * len(row))})",
                     list(row.values()))
        conn.commit()
    await store.submit(op)


def _input(identity, attachments, *, auth=OPERATOR, text="Please read"):
    return {"host": COMPOSITE_HOST, "session_name": "assistant", "text": text, "request_id": "rpc-" + identity,
            "optimistic_id": identity, "attachments": attachments, "_auth_context": dict(auth)}


async def _route(store, identity):
    route = await store.get_assistant_composite_route(stream_id=COMPOSITE_STREAM, input_identity=identity)
    return json.loads(route["attachments_json"])


RECORD = {"key": PDF_SHA, "mime": "application/pdf", "filename": "Fixture plan.pdf", "size": len(PDF), "upload_id": "up-pdf"}


def test_bart_input_takes_the_document_from_the_record():
    async def go():
        store, server, _ = await _bart()
        try:
            await _row(store, upload_id="up-pdf")
            accepted = await server._on_send(_input("doc-1", [_doc(mime="text/plain", filename="x.exe", size=1)]))
            assert accepted["delivery"] == "accepted"
            assert await _route(store, "doc-1") == [RECORD]
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("name,attachments,auth,code", [
    ("unknown upload id", [_doc("up-missing")], OPERATOR, "attachment_missing"),
    ("pending upload", [_doc("up-pending")], OPERATOR, "attachment_invalid"),
    ("another credential", [_doc("up-other")], OPERATOR, "attachment_invalid"),
    ("no upload id", [{"key": PDF_SHA, "mime": "application/pdf"}], OPERATOR, "attachment_invalid"),
    ("seat with operator authority", [_doc()], {**OPERATOR, "operator_authority_source": "stream_token"}, "attachment_invalid"),
    ("mandate replay", [_doc()], {**OPERATOR, "outbound_finisher": True}, "attachment_invalid"),
    ("sixth attachment", [_doc()] * 6, OPERATOR, "attachment_invalid"),
])
def test_bart_input_refusals_are_named(name, attachments, auth, code):
    async def go():
        store, server, _ = await _bart()
        try:
            await _row(store, upload_id="up-pdf")
            await _row(store, upload_id="up-pending", state="pending")
            await _row(store, upload_id="up-other", credential="another-operator")
            with pytest.raises(VerbError) as caught:
                await server._on_send(_input("refused", attachments, auth=auth))
            assert caught.value.code == code, name
            assert await store.get_assistant_composite_route(stream_id=COMPOSITE_STREAM, input_identity="refused") is None
        finally:
            store.stop()
    asyncio.run(go())


def test_bart_input_from_a_scoped_credential_is_images_only():
    async def go():
        store, server, _ = await _bart()
        try:
            await _row(store, upload_id="up-pdf")
            scoped = {"scoped_principal": True, "credential_id": "scoped-cred", "scope_stream": COMPOSITE_STREAM}
            with pytest.raises(VerbError) as caught:
                await server._on_send(_input("scoped", [_doc()], auth=scoped))
            assert caught.value.code == "attachment_invalid"
        finally:
            store.stop()
    asyncio.run(go())


def test_repeated_bart_input_returns_the_first_result_before_the_checks():
    async def go():
        store, server, _ = await _bart()
        try:
            await _row(store, upload_id="up-pdf")
            first = await server._on_send(_input("doc-repeat", [_doc()]))
            await store.submit(lambda conn: (conn.execute("DELETE FROM v2_attachment_uploads"), conn.commit()))
            again = await server._on_send(_input("doc-repeat", [_doc()], auth={**OPERATOR}))
            assert again["assistant_composite"]["route_id"] == first["assistant_composite"]["route_id"]
            assert await _route(store, "doc-repeat") == [RECORD]
        finally:
            store.stop()
    asyncio.run(go())


def test_persisted_bart_route_dispatches_after_the_sender_has_gone(tmp_path):
    async def go():
        store, server, _ = await _bart()
        comms, seat_store, tmux, blobs = await _comms(tmp_path)
        try:
            await _row(store, upload_id="up-pdf")
            await server._on_send(_input("doc-gone", [_doc()]))
            route = await store.get_assistant_composite_route(stream_id=COMPOSITE_STREAM, input_identity="doc-gone")
            # The sender's connection and upload record are gone; only the route remains.
            await store.submit(lambda conn: (conn.execute("DELETE FROM v2_attachment_uploads"), conn.commit()))
            # As main._dispatch_assistant_route does: the route's own attachments, no live auth.
            dispatch_id = route.get("dispatch_id") or "dispatch-doc-gone"
            # One store holds the route and the receipts in the service, as the send's sender check reads it.
            await _copy_route(seat_store, {**route, "dispatch_id": dispatch_id})
            result = await comms.send_assistant_backend({
                "host": HOST, "session_name": NAME, "text": "envelope", "request_id": dispatch_id,
                "optimistic_id": dispatch_id, "from_stream_id": COMPOSITE_STREAM,
                "attachments": json.loads(route["attachments_json"])})
            assert result["delivery"] == "landed", result
            path = tmp_path / "attachments" / PDF_SHA / "Fixture_plan.pdf"
            assert blobs.reads == [PDF_SHA] and path.read_bytes() == PDF
            assert len(tmux.pastes) == 1 and str(path) in tmux.pastes[0]
        finally:
            store.stop()
            seat_store.stop()
    asyncio.run(go())


def test_bart_input_with_the_setting_off_is_refused_by_name_and_images_still_go(monkeypatch):
    async def go():
        store, server, _ = await _bart()
        try:
            await _row(store, upload_id="up-pdf")
            monkeypatch.setenv(od.SETTING, "0")
            with pytest.raises(VerbError) as caught:
                await server._on_send(_input("off", [_doc()]))
            assert caught.value.code == od.DISABLED
            image = await server._on_send(_input("image", [{"key": SHA, "mime": "image/png"}]))
            assert image["delivery"] == "accepted"
            assert await _route(store, "image") == [{"key": SHA, "mime": "image/png"}]
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.usefixtures("virtual_submission_clock")
def test_thread_append_refuses_a_document_through_the_real_handler(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import _run
    from test_thread_direct import OPERATOR as THREAD_OPERATOR
    from test_thread_record import APPEND, enable, opened, prepare, rpc
    import test_send_semantics
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        # The thread operator's own ready upload: still images only on a thread.
        await _row(h.store, upload_id="up-thread", credential="fixture")
        document = {"key": PDF_SHA, "upload_id": "up-thread", "mime": "application/pdf", "filename": "Fixture plan.pdf"}
        assert od.plain_operator(THREAD_OPERATOR) == "fixture"
        with pytest.raises(VerbError) as caught:
            await rpc(h, APPEND, thread_id=identity, input="", request_id="doc", attachments=[document])
        assert caught.value.code in ("attachment_invalid", "thread_media_invalid")
        photos = [dict(key=test_send_semantics.SHA, mime="image/png")]
        saved = await rpc(h, APPEND, thread_id=identity, input="", request_id="photo", attachments=photos)
        assert saved.get("ok", True) is not False and "error_code" not in saved, saved

    _run(tmp_path, journey, front_desk=True)


def test_lane_ruled_send_refuses_a_document_through_the_real_send(tmp_path):
    from test_assistant_lane_rulings import _covered_send_msg, _covered_send_rig

    async def go():
        store, root, _advisor, _target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            await _row(store, upload_id="up-pdf")
            with pytest.raises(VerbError) as caught:
                await server._on_send({**_covered_send_msg(root, 41), "attachments": [_doc()]})
            assert caught.value.code == "attachment_invalid"
            count = await store.submit(lambda c: c.execute("SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0])
            assert count == 0 and tmux.pastes == []
            held = await server._on_send({**_covered_send_msg(root, 42), "attachments": [{"key": SHA, "mime": "image/png"}]})
            assert held.get("ruling_request_id"), held
        finally:
            store.stop()
    asyncio.run(go())


def test_agent_picture_post_refuses_a_document(tmp_path):
    with pytest.raises(AttachmentValidationError):
        validate_send_attachments([{"key": PDF_SHA, "mime": "application/pdf", "upload_id": "up-pdf"}])

    async def go():
        comms, store, tmux, _ = await _comms(tmp_path)
        try:
            await _row(store, upload_id="up-pdf")
            with pytest.raises(VerbError) as caught:
                await comms.post_self_image(stream_id=f"{HOST}:{NAME}", raw_attachments=[_doc(mime="application/pdf")],
                                            caption="", request_id="agent-post", broadcast=None, recent_limit=10)
            assert caught.value.code == "attachment_invalid"
        finally:
            store.stop()
    asyncio.run(go())


def test_mandate_stays_images_only():
    from outbound_finisher import OutboundFinisher

    class Server:
        def _composite_for(self, _origin):
            return None
    finisher = OutboundFinisher.__new__(OutboundFinisher)
    finisher.server = Server()
    intent = {"client_build": "fixture-build", "origin_stream_id": f"{HOST}:{NAME}", "operation_kind": "message"}
    image = {"client_build": "fixture-build", "text": "hi", "attachments": [{"key": SHA, "mime": "image/png"}]}
    assert finisher.validate(intent, image) == image
    with pytest.raises(ValueError, match="attachment_invalid"):
        finisher.validate(intent, {**image, "attachments": [{"key": PDF_SHA, "mime": "application/pdf", "upload_id": "u"}]})


@pytest.mark.parametrize("auth,enabled,shown", [
    (OPERATOR, True, True),
    (OPERATOR, False, False),
    (SEAT, True, False),
    ({**OPERATOR, "operator_authority_source": "stream_token"}, True, False),
    ({"scoped_principal": True, "credential_id": "scoped-cred", "scope_stream": COMPOSITE_STREAM}, True, False),
])
def test_snapshot_lists_the_ability_only_for_a_plain_operator_with_the_setting(monkeypatch, auth, enabled, shown):
    if not enabled:
        monkeypatch.setenv(od.SETTING, "0")
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            sessions = assemble_sessions(store, tmux=None, local_host=HOST)
            server = assemble_server(store=store, sessions=sessions, local_host=HOST)
            frames = await server._on_hello({"subscribe": {"snapshot": True}, "_auth_context": dict(auth)})
            snapshot = next(frame for frame in frames if frame.get("type") == "snapshot")
            assert (snapshot["capabilities"].get(od.ABILITY) is True) is shown
        finally:
            store.stop()
    asyncio.run(go())


# A repeated assistant input carries the descriptor stored at its first arrival;
# the setting and the sender are checked anew before it is used.


@pytest.mark.parametrize("name,auth,setting", [
    ("setting off", OPERATOR, "0"),
    ("operator authority from a seat token", {**OPERATOR, "operator_authority_source": "stream_token"}, "1"),
    ("mandate replay", {**OPERATOR, "outbound_finisher": True}, "1"),
])
def test_a_repeated_assistant_document_input_is_checked_anew(monkeypatch, name, auth, setting):
    async def go():
        store, server, _ = await _assistant_server()
        try:
            await _row(store, upload_id="up-pdf")
            first = await server._on_send(_input("doc-again", [_doc()]))
            monkeypatch.setenv(od.SETTING, setting)
            with pytest.raises(VerbError) as stranger:
                await server._on_send(_input("doc-nobody-used", [_doc()], auth=auth))
            with pytest.raises(VerbError) as caught:
                await server._on_send(_input("doc-again", [_doc()], auth=auth))
            assert (caught.value.code, str(caught.value)) == (stranger.value.code, str(stranger.value)), name
            assert caught.value.code in {od.DISABLED, "attachment_invalid"}, name
            assert first["assistant_composite"]["route_id"] and await _route(store, "doc-again") == [RECORD]
        finally:
            store.stop()
    asyncio.run(go())


def test_a_repeated_assistant_picture_input_with_the_setting_off_returns_the_first_result(monkeypatch):
    async def go():
        store, server, _ = await _assistant_server()
        try:
            picture = [{"key": SHA, "mime": "image/png"}]
            first = await server._on_send(_input("picture-again", picture))
            monkeypatch.setenv(od.SETTING, "0")
            again = await server._on_send(_input("picture-again", picture))
            assert again["assistant_composite"]["route_id"] == first["assistant_composite"]["route_id"]
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("first,repeat", [
    ("document", "another document"),
    ("picture", "document"),
])
def test_a_repeated_assistant_input_with_another_list_is_a_request_conflict(first, repeat):
    async def go():
        store, server, _ = await _assistant_server()
        try:
            await _row(store, upload_id="up-pdf")
            await _row(store, upload_id="up-second")
            lists = {"document": [_doc()], "another document": [_doc("up-second")],
                     "picture": [{"key": SHA, "mime": "image/png"}]}
            accepted = await server._on_send(_input("changed-list", lists[first]))
            stored = await _route(store, "changed-list")
            with pytest.raises(VerbError) as caught:
                await server._on_send(_input("changed-list", lists[repeat]))
            assert caught.value.code == "send_request_conflict"
            assert accepted["assistant_composite"]["route_id"] and await _route(store, "changed-list") == stored
        finally:
            store.stop()
    asyncio.run(go())


# A fallback dispatch refused for its document is final: route.resolve cannot
# turn it into a new intent. Any other fallback resolves as before.


@pytest.mark.parametrize("outcome", ["refused, switch", "refused, sender", "delivered", "failed otherwise"])
def test_route_resolve_after_a_fallback_dispatch(outcome):
    from test_assistant_router_fallback_durability import (
        COMPOSITE_STREAM as STREAM, CONVERSATION_STREAM, _config, _open_backend, _seed_lane)

    class RaisingRouter:
        async def classify(self, _route):
            raise RuntimeError("fixture router down")

    results = {"refused, switch": {"delivery": "not_landed", "reason": od.DISABLED},
               "refused, sender": {"delivery": "not_landed", "reason": od.SENDER_UNVERIFIED},
               "delivered": {"delivery": "landed"},
               "failed otherwise": {"delivery": "not_landed", "reason": "attachment_stage_failed"}}

    async def go():
        store = Store(":memory:")
        store.start()
        dispatched = []

        async def dispatch(route):
            dispatched.append(route["routing_state"])
            return results[outcome] if len(dispatched) == 1 else {"delivery": "landed"}

        composite = AssistantComposite(store, config=_config(), router=RaisingRouter(), dispatch=dispatch)
        composite._wake_worker = lambda: None
        try:
            authority = await _open_backend(store, "fixture-host-authority:authority")
            await _open_backend(store, CONVERSATION_STREAM)
            await composite.ensure_projection()
            await _seed_lane(store, authority)
            admitted = await composite.accept_input({"text": "Please read", "optimistic_id": "fallback-documents"})
            route = await store.get_assistant_composite_route(stream_id=STREAM, input_identity=admitted["message_id"])
            await composite._classify_one(route)
            if composite._dispatch_tasks:
                await asyncio.gather(*tuple(composite._dispatch_tasks))
            route = await store.get_assistant_composite_route(stream_id=STREAM, input_identity=admitted["message_id"])
            resolve = {
                "operation": "route.resolve", "request_id": "resolve-" + outcome.replace(", ", "-").replace(" ", "-"),
                "composite_stream_id": STREAM, "dispatch_id": route["dispatch_id"],
                "reply_to_message_id": admitted["message_id"],
                "lane_id": None, "expected_lane_version": None, "evidence_refs": [],
                "payload": {"schema_version": "assistant-router/v1", "disposition": "conversation", "lane_id": None,
                            "depends_on_message_id": None, "reason": "fixture resolution"}}
            if outcome.startswith("refused"):
                with pytest.raises(ValueError, match="assistant_route_resolve_document_refused"):
                    await composite.operation(resolve, actor_stream_id=CONVERSATION_STREAM)
                final = await store.get_assistant_composite_route(stream_id=STREAM, input_identity=admitted["message_id"])
                assert (final["routing_state"], final["delivery_state"], final["error_code"]) == (
                    "fallback_dispatched", "failed", results[outcome]["reason"])
                assert dispatched == ["fallback_dispatched"]
            else:
                resolved = await composite.operation(resolve, actor_stream_id=CONVERSATION_STREAM)
                assert resolved["duplicate"] is False
                if composite._dispatch_tasks:
                    await asyncio.gather(*tuple(composite._dispatch_tasks))
                assert dispatched == ["fallback_dispatched", "resolved"]
        finally:
            await composite.stop()
            store.stop()
    asyncio.run(go())
