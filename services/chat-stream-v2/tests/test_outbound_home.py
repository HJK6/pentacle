"""A committed upload can finish without an online phone after the writer cutoff."""
import asyncio
import hashlib

import pytest

import thread_home
import thread_tags
from error_alerts import MANDATE_VALIDATOR
from thread_ledger import ThreadLedger
from test_outbound_finisher import (
    Gate, TRANSCRIPT, commit, composite_generation, message_intent, message_mandate,
    rpc, settle, upload_blob, upload_voice, user_rows, voice_mandate, voice_meta,
)
from test_voice_upload_resume import voice_harness  # noqa: F401


async def activate(h, protection="on", append="on"):
    async def setting(name, value):
        def update(conn):
            with conn:
                thread_tags.set_setting(conn, name, value)
        await h.store.submit(update)

    # Setting kinds can start filing before this fixture boots its ledger.
    await h.store.submit(thread_tags.initialize)
    await setting(thread_tags.KINDS, "goal,lane,thread")
    await setting(thread_tags.APPEND_V2, append)
    await setting(thread_tags.LEGACY_CUTOFF, "on")
    await setting(thread_tags.PROTECTED_HOME, protection)
    ledger = ThreadLedger(h.store, h.composite, h.server)
    h.server.thread_ledger = h.composite.thread_ledger = ledger
    await ledger.initialize()
    assert ledger.available and ledger.thread_home


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["voice", "web_voice", "photo"])
async def test_home_finish_with_sender_gone(voice_harness, kind):
    h = voice_harness
    await activate(h)
    stream = h.composite.config.stream_id
    calls = []

    async def deliver(route):
        calls.append((route["route_target"], route["input_identity"]))
        return {"delivery": "landed"}

    h.composite.dispatch = deliver
    if kind == "voice":
        m = voice_meta(h, target=stream, generation=await composite_generation(h))
        intent = m["voice_operation"]
        mandate = voice_mandate(intent)
        ack = await upload_voice(h, m, mandate)
        text = TRANSCRIPT
    elif kind == "web_voice":
        audio = b"synthetic web voice"
        intent = dict(await message_intent(h), operation_kind="voice_chat", client_build="web-fixture")
        mandate = voice_mandate(intent, audio={"sha256": hashlib.sha256(audio).hexdigest(),
                                               "mime": "audio/mp4", "bytes": len(audio)})
        async with h.client() as c:
            ack = await commit(h, c, intent, mandate)
        await upload_blob(h, audio)
        text = TRANSCRIPT
    else:
        image = b"\xff\xd8 synthetic photo"
        intent = await message_intent(h)
        text = "with photo"
        mandate = message_mandate(intent["operation_id"], text, [hashlib.sha256(image).hexdigest()])
        async with h.client() as c:
            ack = await commit(h, c, intent, mandate)
        await upload_blob(h, image)
    assert ack["server_send"]
    oid = intent["operation_id"]
    data = (await settle(h, oid))["data"]
    assert data["state"] in ("committed", "proved"), data.get("server_finish_failed_code")
    event, = await user_rows(h, stream)
    assert event["text"] == text
    key = mandate["msg_id"]

    def placement(conn):
        home = thread_home._owner(conn, stream)
        tags = thread_tags.live_tags(conn, ("operator_message", stream, key))
        assert thread_home.publication_home(conn, stream, home, reply_to_ids=[key]) == home
        return home, [k for t, k in tags if t == "thread"]

    home, owners = await h.store.submit(placement)
    assert home and owners == [home]
    async with h.client() as c:
        result = await rpc(c, "send", operation_id=oid, request_id=mandate["request_id"],
                           stream_id=stream, msg_id=key, message=text, meta=mandate["meta"],
                           thread_home_v2=True, protected_home_v1=True,
                           attachments=mandate.get("attachments", []))
    assert result["type"] == "send.result", result
    assert result["assistant_composite"]["duplicate"] is True
    assert len(await user_rows(h, stream)) == 1
    route = await h.store.get_assistant_composite_route(stream_id=stream, input_identity=key)
    assert route["operator_origin"] == thread_home.MANDATE_ORIGIN
    assert await h.store.submit(lambda conn: thread_home.original_receipt(conn, stream, key)) == result["receipt_id"]
    await h.composite._run_worker()
    assert calls == [("fixture:v2-test", key)]


@pytest.mark.asyncio
async def test_a_voice_reply_keeps_its_line(voice_harness, monkeypatch):
    """The mandate's own reply link reaches the Home route, where a direct reply finds its thread."""
    h = voice_harness
    await activate(h)
    stream, asked = h.composite.config.stream_id, []

    async def deliver(route):
        return {"delivery": "landed"}

    def set_mode(conn):
        with conn:
            conn.execute("INSERT INTO kv(k,v) VALUES (?,'observe')", (thread_tags.HOME_ROUTE,))
    await h.store.submit(set_mode)
    h.composite.dispatch = deliver
    monkeypatch.setattr("thread_home_route.line_thread", lambda conn, stream, message: asked.append(message))
    intent = await message_intent(h)
    first = message_mandate(intent["operation_id"], "First", [])
    async with h.client() as c:
        await commit(h, c, intent, first)
    await settle(h, intent["operation_id"])
    await h.composite._run_worker()
    # A lead chooses its post's key, so a line's id can be this long.
    line = f"publication:thread-post:thr-{'0' * 32}:{'k' * 128}"
    MANDATE_VALIDATOR.validate(message_mandate(intent["operation_id"], "x", []) | {"reply_to_message_id": line})
    m = voice_meta(h, target=stream, generation=await composite_generation(h))
    mandate = {**voice_mandate(m["voice_operation"]), "reply_to_message_id": first["msg_id"]}
    await upload_voice(h, m, mandate)
    data = (await settle(h, m["voice_operation"]["operation_id"]))["data"]
    assert data["state"] in ("committed", "proved"), data.get("server_finish_failed_code")
    await h.composite._run_worker()
    route = await h.store.get_assistant_composite_route(stream_id=stream, input_identity=mandate["msg_id"])
    assert (route["body"], route["delivery_state"]) == (TRANSCRIPT, "landed")
    assert route["reply_to_message_id"] == first["msg_id"] and asked == [first["msg_id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("case, expected", [
    ("paused", "assistant_home_admission_paused"),
    ("append_off", "thread_append_v2_disabled"),
    ("revoked", "credential_revoked"),
    ("changed_id", "thread_writer_upgrade_required"),
    ("changed_request", "thread_writer_upgrade_required"),
    ("map_unknown", "thread_writer_upgrade_required"),
])
async def test_home_finish_refuses_without_current_proof(voice_harness, monkeypatch, case, expected):
    h = voice_harness
    await activate(h, protection="paused" if case == "paused" else "on",
                   append="off" if case == "append_off" else "on")
    stream = h.composite.config.stream_id
    m = voice_meta(h, target=stream, generation=await composite_generation(h))
    intent = m["voice_operation"]
    finisher = h.server.error_alerts.finisher
    send = finisher._send

    async def at_submit(frame):
        if case == "revoked":
            h.server.operator_credential_registry.revoke(h.credential_id)
        elif case == "changed_id":
            frame["msg_id"] += "-other"
        elif case == "changed_request":
            frame["request_id"] += "-other"
        elif case == "map_unknown":
            monkeypatch.setattr("desk_stamp.load_strict", lambda: None)
        return await send(frame)

    # Submission can start before the final upload ACK reaches the client.
    # Revoke only after that ACK so we exercise the submit-time refusal.
    submit = Gate(at_submit) if case == "revoked" else None
    finisher._send = submit or at_submit
    try:
        await upload_voice(h, m, voice_mandate(intent))
    finally:
        if submit is not None:
            submit.release.set()
    data = (await settle(h, intent["operation_id"]))["data"]
    assert data["server_finish_failed_code"] == expected
    assert not await user_rows(h, stream)
    assert not await h.store.submit(lambda conn: thread_home._owner(conn, stream))


@pytest.mark.asyncio
async def test_registered_retry_wins_before_finisher(voice_harness):
    h = voice_harness
    await activate(h)
    stream = h.composite.config.stream_id
    m = voice_meta(h, target=stream, generation=await composite_generation(h))
    intent = m["voice_operation"]
    mandate = voice_mandate(intent)
    finisher = h.server.error_alerts.finisher
    gate = Gate(finisher._send)
    finisher._send = gate
    await upload_voice(h, m, mandate)
    try:
        await asyncio.wait_for(gate.entered.wait(), 5)
        async with h.client() as c:
            sent = await rpc(c, "send", operation_id=intent["operation_id"], request_id=mandate["request_id"],
                             stream_id=stream, msg_id=mandate["msg_id"], message=TRANSCRIPT,
                             meta=mandate["meta"], thread_home_v2=True, protected_home_v1=True)
        assert sent.get("receipt_id"), sent
    finally:
        gate.release.set()
    assert (await settle(h, intent["operation_id"]))["data"]["state"] in ("proved", "committed")
    assert len(await user_rows(h, stream)) == 1
    route = await h.store.get_assistant_composite_route(stream_id=stream, input_identity=mandate["msg_id"])
    assert route["operator_origin"] == thread_home.OPERATOR_ORIGIN


@pytest.mark.asyncio
async def test_voice_uses_existing_typed_home_and_leaves_legacy_input_closed(voice_harness):
    h = voice_harness
    await activate(h)
    await h.composite.ensure_projection()
    stream = h.composite.config.stream_id
    async with h.client() as c:
        plain = dict(stream_id=stream, msg_id="typed-input", message="first")
        stale = await rpc(c, "send", **plain)
        assert stale["error_code"] == "thread_writer_upgrade_required"
        assert (await rpc(c, "send", **plain, thread_home_v2=True)).get("receipt_id")
    home = await h.store.submit(lambda conn: thread_home._owner(conn, stream))
    assert home
    m = voice_meta(h, target=stream, generation=await composite_generation(h))
    intent = m["voice_operation"]
    mandate = voice_mandate(intent)
    await upload_voice(h, m, mandate)
    assert (await settle(h, intent["operation_id"]))["data"]["send_proved"]
    members = [plain["msg_id"], mandate["msg_id"]]
    assert await h.store.submit(lambda conn: thread_home.publication_home(
        conn, stream, home, reply_to_ids=members)) == home
    assert [e["text"] for e in await user_rows(h, stream)] == ["first", TRANSCRIPT]
