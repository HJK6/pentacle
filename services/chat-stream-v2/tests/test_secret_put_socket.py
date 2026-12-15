"""`secret.put` over real sockets: who may call it, and that no frame carries the value.

Uses the advisor-rule harness: a real server, an operator connection, a seat connection and a
second operator connection standing for another browser tab. The store is in memory.
"""
import asyncio
import logging

import pytest

from _shared import operator_auth
from test_advisor_rule_forward import operator, rule_fixture, seat
from test_assistant_composite_addressing import SENDER
from test_secret_cards import _cases, canary
from test_secret_put import FakeStore, _forms, _files
from test_typed_question_cards import _ask

QID = "q-socket-secret"


@pytest.fixture(autouse=True)
def _secret_cards_on(monkeypatch):
    monkeypatch.setenv("PENTACLE_SECRET_CARDS", "1")


async def _ready(h):
    notify = h.server.notify
    store = FakeStore()
    notify.secret_entry._store = store
    h.server.handlers.update(notify.wire_handlers())
    case = _cases()["secret"]
    request = _ask(case, QID, producer=SENDER, generation=h.gen[SENDER])
    reply = await notify.prompt(request)
    assert reply["type"] == "prompt.ask.ok", reply
    return store


def test_only_the_operator_connection_saves_and_no_frame_carries_the_value(tmp_path, caplog):
    value = canary()
    caplog.set_level(logging.DEBUG)

    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, envelope), \
                operator(h, envelope) as first, operator(h, envelope) as second:
            store = await _ready(h)
            fields = {"question_id": QID, "values": {"token": value}}
            async with seat(h, SENDER) as as_seat:
                for elevated in (False, True):
                    h.server._seat_operator_authority = elevated
                    refused = await as_seat("secret.put", **fields)
                    assert refused["error_code"] == "secret_unauthorized", refused
                h.server._seat_operator_authority = False
            _, scoped = h.server.operator_credential_registry.issue("pentacle-mobile", scope={"stream": "x:y"})
            async with operator(h, scoped) as client:
                denied = await client.rpc("secret.put", **fields)
                assert denied["type"].endswith(".error") and denied.get("type") != "secret.put.ok", denied
            assert not store.writes
            reply = await first.rpc("secret.put", **fields)
            assert reply["type"] == "secret.put.ok", reply
            assert store.values == {("cloudflare/api-token", "token"): value}
            for tab in (first, second):  # whatever else was pushed to either tab
                try:
                    while True:
                        tab.received.append(await asyncio.wait_for(tab.ws.recv(), 0.3))
                except asyncio.TimeoutError:
                    pass
            # Every frame either connection received: the reply, the broadcast, the second tab's copy.
            wire = "\n".join(str(x) for x in first.received + second.received)
            assert "secret.put.ok" in wire
            for form in _forms(value):
                assert form not in wire
            question = await h.server.notify._db.call("get_agent_question", QID)
            assert question["answer"]["text"] == "Saved as cloudflare/api-token"
        for form in _forms(value):
            assert form not in caplog.text
            assert form.encode() not in _files(tmp_path)

    asyncio.run(run())


def test_an_anonymous_loopback_connection_cannot_save(tmp_path):
    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, envelope):
            store = await _ready(h)
            from smoke.test_connection_logging_socket import _connection
            async with _connection(h.server) as wire:
                await wire.hello(subscribe={"snapshot": False, "mode": "rpc"})
                reply = await wire.rpc("secret.put", question_id=QID, values={"token": canary()})
                assert reply["type"] != "secret.put.ok", reply
            assert not store.writes

    asyncio.run(run())


def test_the_real_admission_refuses_local_admin_service_and_scoped_callers(tmp_path):
    async def run():
        async with rule_fixture(tmp_path, error_alerts=True) as (h, envelope), operator(h, envelope) as socket:
            credential = operator_auth.decode_envelope(envelope)["credential_id"]
            principal = "operator:" + credential
            context = {"operator_authenticated": True, "operator_principal": principal}
            assert h.server._registered_operator_admission(socket.peer, context)() == principal
            for extra in ({"local_admin_verified": True}, {"service_attempted": True}, {"token_verified": True}):
                assert h.server._registered_operator_admission(socket.peer, {**context, **extra}) is None
            assert h.server._registered_operator_admission(socket.peer, {"operator_authenticated": True}) is None

    asyncio.run(run())
