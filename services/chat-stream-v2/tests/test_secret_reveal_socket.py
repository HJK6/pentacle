"""`secret.reveal` over real sockets: who may call it, and that no other connection's frame carries the value.

A real server with a phone connection holding an approval key, the Web host's connection, a second phone
without a key, a seat and an anonymous loopback client. The store is in memory; no test reads AWS.
"""
import asyncio
import base64
import json
import logging
from contextlib import asynccontextmanager

import pytest

import secret_reveal
from _shared import operator_auth
from _shared import secret_view as sv
from test_advisor_rule_forward import rule_fixture, seat
from test_assistant_composite_addressing import SENDER
from test_secret_cards import canary
from test_secret_put import _files, _forms
from test_secret_reveal import PARAM, VIEW, Phone, ViewStore, _view_ask, stub_approvals

QID = "q-socket-view"
TAILNET = (("100.80.1.2", 50123), ("100.80.0.1", 7791))


@pytest.fixture(autouse=True)
def _switch(monkeypatch):
    stub_approvals(monkeypatch)
    monkeypatch.setenv(sv.SWITCH_ENV, "1")
    monkeypatch.setenv(sv.NETWORKS_ENV, "100.64.0.0/10")


def _windows(value):
    padded = sv.pad(value)
    return [padded[i:i + 16] for i in range(48)]


def _on_tailnet(monkeypatch):
    """Every test socket is loopback; stand each one on the tailnet so only identity decides."""
    monkeypatch.setattr(secret_reveal, "connection_addresses", lambda websocket: TAILNET)


async def _ready(h, phones, value, tmp_path):
    notify = h.server.notify
    store = ViewStore({PARAM: value})
    rows = {}
    for credential_id, phone in phones.items():
        if phone.row:
            rows[credential_id] = dict(phone.row, credential_id=credential_id)

    async def keys(credential_id=None, *, fingerprint=None):
        for row in rows.values():
            if row["credential_id"] == credential_id or row["fingerprint"] == fingerprint:
                return dict(row)
        return None
    notify.secret_view_keys = keys
    notify._secret_view_store = store
    notify._broadcast = h.server.broadcast  # as main.py wires it, so the card and its answer reach every client
    h.server.handlers.update(notify.wire_handlers())
    reply = await notify.prompt(_view_ask(QID, VIEW, producer=SENDER, generation=h.gen[SENDER]))
    assert reply["type"] == "prompt.ask.ok"
    return store


def _phone_for(registry):
    record, envelope = registry.issue("pentacle-mobile")
    credential_id = operator_auth.decode_envelope(envelope)["credential_id"]
    return credential_id, envelope


@asynccontextmanager
async def operator(harness, envelope, *, compression=None):
    from smoke.test_connection_logging_socket import _connection
    async with _connection(harness.server, compression=compression) as socket:
        ready = await socket.hello(envelope=envelope, subscribe={"snapshot": False, "mode": "rpc"})
        assert ready[0]["type"] in {"ready", "hello"}
        yield socket


@asynccontextmanager
async def listener(harness, envelope=None):
    """A connection that receives the ordinary broadcasts, as a Web host or a phone does."""
    from smoke.test_connection_logging_socket import _connection
    async with _connection(harness.server) as socket:
        ready = await socket.hello(envelope=envelope, subscribe={"snapshot": False})
        assert ready[-1]["type"] in {"ready", "snapshot"}, ready
        yield socket


@asynccontextmanager
async def seat_listener(harness, stream):
    """A seat's connection that receives broadcasts, as an agent's does."""
    import hashlib
    from smoke.test_connection_logging_socket import _connection
    from store import STREAM_TOKEN_HASH_VERSION
    host, name = stream.split(":")
    token = "synthetic-listener-token-" + name
    await harness.store.grant_stream_token(host, name, hashlib.sha256(token.encode()).hexdigest(),
                                          STREAM_TOKEN_HASH_VERSION)
    async with _connection(harness.server) as socket:
        ready = await socket.hello(client="agent-orch", subscribe={"snapshot": False}, from_stream_id=stream,
                                   stream_token=token)
        assert ready[-1]["type"] in {"ready", "snapshot"}, ready
        yield socket


async def _drain(*sockets):
    for socket in sockets:
        try:
            while True:
                socket.received.append(await asyncio.wait_for(socket.ws.recv(), 0.3))
        except asyncio.TimeoutError:
            pass


def test_only_the_approved_phone_gets_the_value_and_no_other_frame_carries_it(tmp_path, caplog, monkeypatch):
    value = canary(32)
    caplog.set_level(logging.DEBUG)
    _on_tailnet(monkeypatch)

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, web_envelope):
            registry = h.server.operator_credential_registry
            phone_id, phone_envelope = _phone_for(registry)
            other_id, other_envelope = _phone_for(registry)
            phone = Phone(phone_id)
            store = await _ready(h, {phone_id: phone, other_id: Phone(other_id, key=False)}, value, tmp_path)
            async with operator(h, phone_envelope) as on_phone, listener(h, other_envelope) as second_phone, \
                    listener(h, web_envelope) as web:
                for socket in (web, second_phone):
                    refused = await socket.rpc("secret.reveal_open", question_id=QID)
                    assert refused["type"] == "secret.reveal_open.error", refused
                async with seat(h, SENDER) as as_seat:
                    for elevated in (False, True):
                        h.server._seat_operator_authority = elevated
                        assert (await as_seat("secret.reveal_open", question_id=QID))["type"].endswith(".error")
                    h.server._seat_operator_authority = False
                opened = await on_phone.rpc("secret.reveal_open", question_id=QID)
                assert opened["type"] == "secret.reveal_open.ok", opened
                challenge = opened["challenge"]
                signature = phone.sign(challenge["challenge_bytes"])
                fields = {"question_id": QID, "challenge_id": challenge["challenge_id"], "signature": signature}
                for socket in (web, second_phone):
                    assert (await socket.rpc("secret.reveal", **fields))["type"] == "secret.reveal.error"
                async with seat(h, SENDER) as as_seat:
                    assert (await as_seat("secret.reveal", **fields))["type"].endswith(".error")
                    assert (await as_seat("secret.reveal", local_admin_token="x", **fields))["type"].endswith(".error")
                async with listener(h) as anonymous, seat_listener(h, SENDER) as agent:
                    assert (await anonymous.rpc("secret.reveal", **fields))["type"] != "secret.reveal.ok"
                    assert store.reads == []
                    reply = await on_phone.rpc("secret.reveal", **fields)
                    assert reply["type"] == "secret.reveal.ok", {k: reply.get(k) for k in ("type", "error_code")}
                    matches = sv.unpad(reply["padded_value"]) == value
                    assert matches
                    await _drain(on_phone, second_phone, web, anonymous, agent)
                    others = "\n".join(str(x) for x in second_phone.received + web.received + anonymous.received
                                        + agent.received)
                    phone_frames = [x for x in on_phone.received if '"secret.reveal.ok"' not in str(x)]
                    other_frames = others + "\n".join(str(x) for x in phone_frames)
                    clean = all(form not in other_frames for form in _forms(value) + _windows(value))
                    assert clean
                    assert QID in "\n".join(str(x) for x in web.received)  # the answer broadcast did reach them
                    assert QID in "\n".join(str(x) for x in anonymous.received)
                    assert QID in "\n".join(str(x) for x in agent.received)
            question = await h.server.notify._db.call("get_agent_question", QID)
            assert question["answer"]["text"] == sv.SHOWN
        evidence = caplog.text.encode() + _files(tmp_path)
        clean = all(form.encode() not in evidence for form in _forms(value) + _windows(value))
        assert clean

    asyncio.run(run())


def test_a_real_loopback_connection_is_refused_before_the_store(tmp_path):
    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, _web):
            registry = h.server.operator_credential_registry
            phone_id, envelope = _phone_for(registry)
            phone = Phone(phone_id)
            store = await _ready(h, {phone_id: phone}, canary(), tmp_path)
            async with operator(h, envelope) as on_phone:
                opened = await on_phone.rpc("secret.reveal_open", question_id=QID)
                assert opened["error_code"] == "secret_view_connection_refused"
                reply = await on_phone.rpc("secret.reveal", question_id=QID, challenge_id="any", signature="x")
                assert reply["error_code"] == "secret_view_connection_refused"
            assert store.reads == []

    asyncio.run(run())


def test_a_send_failing_with_an_error_that_quotes_the_reply_logs_no_part_of_it(tmp_path, caplog, capfd, monkeypatch):
    """The error is injected at the last step, the socket write of the one reply."""
    import gc
    value = canary(32)
    caplog.set_level(logging.DEBUG)
    _on_tailnet(monkeypatch)

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, _web):
            phone_id, envelope = _phone_for(h.server.operator_credential_registry)
            phone = Phone(phone_id)
            await _ready(h, {phone_id: phone}, value, tmp_path)
            send_direct = h.server._send_direct

            async def failing(websocket, frames, *args, **kwargs):
                if isinstance(frames, list) and any(isinstance(f, dict) and f.get("type") == "secret.reveal.ok"
                                                    for f in frames):
                    raise RuntimeError(f"send failed {json.dumps(frames)} {sv.unpad(frames[0]['padded_value'])}")
                return await send_direct(websocket, frames, *args, **kwargs)
            h.server._send_direct = failing
            async with operator(h, envelope) as on_phone:
                opened = await on_phone.rpc("secret.reveal_open", question_id=QID)
                challenge = opened["challenge"]
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(on_phone.rpc("secret.reveal", question_id=QID,
                                                        challenge_id=challenge["challenge_id"],
                                                        signature=phone.sign(challenge["challenge_bytes"])), 2)
            question = await h.server.notify._db.call("get_agent_question", QID)
            assert question["answer"]["text"] == sv.SHOWN, "the card is used up although the reply was lost"

    asyncio.run(run())
    gc.collect()
    out, err = capfd.readouterr()
    clean = all(form not in caplog.text + out + err for form in _forms(value) + _windows(value))
    assert clean


def test_a_library_write_failing_with_an_error_that_quotes_the_reply_logs_no_part_of_it(tmp_path, caplog, capfd,
                                                                                         monkeypatch):
    """Review finding 12: the error is raised by the socket's own write, inside the server's real send path,
    with the frame it could not write in its text, as a library error may be."""
    import gc
    value = canary(32)
    caplog.set_level(logging.DEBUG)
    _on_tailnet(monkeypatch)

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, _web):
            phone_id, envelope = _phone_for(h.server.operator_credential_registry)
            phone = Phone(phone_id)
            await _ready(h, {phone_id: phone}, value, tmp_path)
            send_direct = h.server._send_direct
            refused: list = []  # the reveal replies that reached the socket's write and were refused there

            async def failing_write(websocket, frames, *args, **kwargs):
                if not (isinstance(frames, list) and any(isinstance(f, dict) and f.get("type") == "secret.reveal.ok"
                                                         for f in frames)):
                    return await send_direct(websocket, frames, *args, **kwargs)
                real_send = websocket.send

                async def library_write(payload):
                    if '"secret.reveal.ok"' in str(payload):
                        refused.append(len(str(payload)))
                    raise RuntimeError(f"write failed for {payload}")
                websocket.send = library_write
                try:
                    return await send_direct(websocket, frames, *args, **kwargs)
                finally:
                    websocket.send = real_send
            h.server._send_direct = failing_write
            async with operator(h, envelope) as on_phone:
                opened = await on_phone.rpc("secret.reveal_open", question_id=QID)
                challenge = opened["challenge"]
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(on_phone.rpc("secret.reveal", question_id=QID,
                                                        challenge_id=challenge["challenge_id"],
                                                        signature=phone.sign(challenge["challenge_bytes"])), 2)
            question = await h.server.notify._db.call("get_agent_question", QID)
            assert question["answer"]["text"] == sv.SHOWN, "the card is used up although the reply was lost"
            # Recheck finding m7: the one reply was the one the write refused, and the release has one row.
            assert len(refused) == 1, refused
            rows = await h.server.notify._db.call("secret_view_audit_rows")
            assert [row["outcome"] for row in rows if row["question_id"] == QID].count("shown") == 1

    asyncio.run(run())
    gc.collect()
    out, err = capfd.readouterr()
    evidence = (caplog.text + out + err).encode() + _files(tmp_path)
    clean = all(form.encode() not in evidence for form in _forms(value) + _windows(value))
    assert clean


def test_the_reply_message_has_one_size_for_ids_of_one_length_and_its_payload_is_padded(tmp_path, monkeypatch):
    """Recheck finding M6: what is measured is the reply message text the phone receives (its UTF-8 bytes), not
    transport frames. The payload is always the base64 of exactly 4096 bytes, so the message has one size for a
    1-byte and a 4096-byte value when its ids have one length; a request id of another length changes the
    message size by exactly its difference in length, and nothing else does."""
    _on_tailnet(monkeypatch)
    short, long_ = "x", "é" * 2048

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, _web):
            phone_id, envelope = _phone_for(h.server.operator_credential_registry)
            phone = Phone(phone_id)
            store = await _ready(h, {phone_id: phone}, short, tmp_path)
            others = [QID[:-1] + "2", QID[:-1] + "3"]
            sizes = []
            tries = ((QID, short, "r-size-0"), (others[0], long_, "r-size-1"), (others[1], short, "r-size-longer-2"))
            async with operator(h, envelope) as on_phone:
                for qid, value, request_id in tries:
                    if qid != QID:
                        asked = await h.server.notify.prompt(_view_ask(qid, VIEW, producer=SENDER,
                                                                       generation=h.gen[SENDER]))
                        assert asked["type"] == "prompt.ask.ok"
                    store.values[PARAM] = value
                    opened = await on_phone.rpc("secret.reveal_open", question_id=qid)
                    challenge = opened["challenge"]
                    reply = await on_phone.rpc("secret.reveal", request_id=request_id, question_id=qid,
                                               challenge_id=challenge["challenge_id"],
                                               signature=phone.sign(challenge["challenge_bytes"]))
                    assert reply["type"] == "secret.reveal.ok"
                    raw = next(r for r in reversed(on_phone.received) if '"secret.reveal.ok"' in r)
                    assert len(base64.b64decode(reply["padded_value"])) == sv.PADDED_BYTES
                    matches = sv.unpad(reply["padded_value"]) == value
                    assert matches
                    sizes.append(len(raw.encode("utf-8")))
            assert len(long_.encode("utf-8")) == sv.PADDED_BYTES
            assert len(QID) == len(others[0]) == len(others[1])
            assert sizes[0] == sizes[1], sizes  # ids of one length: one size, whatever the value
            assert sizes[2] - sizes[0] == len("r-size-longer-2") - len("r-size-0"), sizes

    asyncio.run(run())


def test_a_service_token_connection_is_refused_before_the_store(tmp_path, monkeypatch):
    from smoke.test_connection_logging_socket import _connection
    _on_tailnet(monkeypatch)
    token = tmp_path / "service-private-token"
    token.write_text("synthetic-private-bot-service-token")
    token.chmod(0o600)
    monkeypatch.setenv("PENTACLE_BOT_MESSAGING_STREAM_TOKEN_FILE", str(token))

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, _web):
            phone_id, _envelope = _phone_for(h.server.operator_credential_registry)
            store = await _ready(h, {phone_id: Phone(phone_id)}, canary(), tmp_path)
            async with _connection(h.server) as service:
                ready = await service.hello(from_stream_id="bot-messaging-desk", stream_token=token.read_text(),
                                            subscribe={"snapshot": False, "mode": "rpc"})
                assert ready[0]["type"] == "ready", ready
                for verb, fields in (("secret.reveal_open", {}), ("secret.reveal", {"challenge_id": "any",
                                                                                      "signature": "x"})):
                    reply = await service.rpc(verb, question_id=QID, **fields)
                    assert reply["type"] == f"{verb}.error" and "padded_value" not in reply
            assert store.reads == []

    asyncio.run(run())


def test_compressed_phone_socket_is_refused_before_read(tmp_path, monkeypatch):
    _on_tailnet(monkeypatch)

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, _web):
            phone_id, envelope = _phone_for(h.server.operator_credential_registry)
            store = await _ready(h, {phone_id: Phone(phone_id)}, canary(), tmp_path)
            async with operator(h, envelope, compression="deflate") as on_phone:
                assert on_phone.ws.protocol.extensions
                result = await on_phone.rpc("secret.reveal_open", question_id=QID)
                assert result["error_code"] == "secret_view_connection_refused"
            assert not store.reads

    asyncio.run(run())


@pytest.mark.parametrize("tls", [True, False])
def test_configured_origin_through_dispatch_with_ip_binds(tmp_path, monkeypatch, tls):
    """Use the live dispatch and handshake headers. Stand in only for the endpoint and TLS transport."""
    _on_tailnet(monkeypatch)
    monkeypatch.setenv(secret_reveal.SERVED_NAMES_ENV, "native.invalid,other.invalid")

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, _web):
            phone_id, envelope = _phone_for(h.server.operator_credential_registry)
            store = await _ready(h, {phone_id: Phone(phone_id)}, canary(), tmp_path)
            async with operator(h, envelope) as wire:
                headers = wire.peer.request.headers
                del headers["Host"]
                headers["Host"] = "native.invalid:7791"
                headers["Origin"] = ("https" if tls else "http") + "://native.invalid:7791"
                if tls:
                    h.server._tls_connections.add(wire.peer)
                try:
                    opened = await wire.rpc("secret.reveal_open", question_id=QID)
                    assert opened["type"] == "secret.reveal_open.ok"
                    headers["Host"] = "native.invalid:7791"
                    refused = await wire.rpc("secret.reveal_open", question_id=QID)
                    assert refused["error_code"] == "secret_view_connection_refused"
                finally:
                    h.server._tls_connections.discard(wire.peer)
            assert not store.reads

    asyncio.run(run())
