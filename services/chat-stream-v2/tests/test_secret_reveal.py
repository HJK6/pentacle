"""Exercise real question transactions with an in-memory store. No signer or AWS access."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import sqlite3
import threading
from types import SimpleNamespace

import pytest
import pytest_asyncio

import secret_reveal
from _shared import secret_view as sv
from _shared.secret_entry_store import SecretStoreError
from notify import Notify
from test_question_contract_d3 import _FakeSessions, _actions
from test_secret_cards import canary
from test_secret_put import _forms

LEAD, GEN = "fixture:v2-lead", "g1"
PARAM = "/example/demo/wifi-password"
VIEW = {"store": "ssm", "name": PARAM}
QID = "q-fixture-view"
CREDENTIAL = "00000000-0000-4000-8000-0000000000a1"


class ViewStore:
    """In-memory stand-in for the store: one value per parameter path."""

    def __init__(self, values=None, *, fail_with=None, gate=None):
        self.values = dict(values or {})
        self.reads: list[str] = []
        self.fail_with = fail_with
        self.gate = gate

    def get_parameter(self, path):
        self.reads.append(path)
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail_with is not None:
            raise self.fail_with
        if path not in self.values:
            raise SecretStoreError("the secret store could not be read")
        return self.values[path]


def stub_approvals(monkeypatch):
    """Dynamic race and socket tests use per-test receipts. No receipt is a valid signature."""
    receipts = {}

    def matches(spki, receipt, message):
        return isinstance(receipt, str) and receipts.get(receipt) == (spki, message)

    monkeypatch.setattr(Phone, "receipts", receipts)
    monkeypatch.setattr(secret_reveal, "verify_signature", matches)


class Phone:
    """An identity for a test phone. Even two phones with the same credential are distinct."""

    receipts = None

    def __init__(self, credential_id="cred-phone", *, key=True):
        self.credential_id = credential_id
        self.principal = "operator:" + credential_id
        self.identity = "stub-phone-" + os.urandom(16).hex()
        self.row = {"key_id": "key-" + credential_id, "credential_id": credential_id,
                    "spki": self.identity, "fingerprint": hashlib.sha256(self.identity.encode()).hexdigest(),
                    "state": "active"} if key else None
        self.held = True

    def receipt(self, message):
        receipt = "stub-approval-" + os.urandom(16).hex()
        self.receipts[receipt] = (self.identity, message)
        return receipt

    def sign(self, challenge_b64):
        return self.receipt(base64.b64decode(challenge_b64))

    def admit(self):
        return lambda: self.principal if self.held else None


def _view_ask(qid=QID, view=VIEW, *, producer=LEAD, generation=GEN):
    envelope = {"schema_version": 1, "question_id": qid, "title": sv.TITLE, "body": sv.BODY,
                "dedup_key": "dk-" + qid, "producer_stream_id": producer, "response_mode": "single_choice",
                "options": [dict(sv.DECLINE)], "card": {"v": 1, "kind": "input", "subkind": sv.SUBKIND, "secret_view": view}}
    return {"type": "prompt.ask", "request_id": "r-" + qid, "from_stream_id": producer,
            "_auth_context": {"stream_id": producer, "token_verified": True, "session_generation": generation},
            "envelope": envelope, "actions": _actions(qid, envelope["options"])}


class TestConnection(SimpleNamespace):
    __test__ = False


def socket():
    return TestConnection(extensions=[], remote_address=("192.0.2.130", 50123), local_address=("192.0.2.1", 7791),
                           request=SimpleNamespace(headers={}))


class Journey:
    def __init__(self, tmp_path):
        self.path = tmp_path / "cards.db"
        self.sessions = _FakeSessions({LEAD: {"visibility": "visible", "status": "open", "session_generation": GEN}})
        self.value = canary(32)
        self.store = ViewStore({PARAM: self.value})
        self.now = 1798054020
        self.phone = Phone(CREDENTIAL)
        self.ws = socket()
        self.frames = []

    async def start(self):
        self.notify = Notify(str(self.path), sessions=self.sessions)
        self.notify._secret_view_clock = lambda: self.now
        self.notify._secret_view_store = self.store

        async def key(credential):
            if credential == self.phone.credential_id:
                return self.phone.row

        self.notify.secret_view_keys = key
        await self.notify.start()

        async def capture(frame):
            self.frames.append(json.dumps(frame, default=str))

        self.notify._broadcast = capture
        self.reveal = self.notify.secret_reveal

    async def ask(self, **kwargs):
        return await self.notify.prompt(_view_ask(**kwargs))

    async def question(self):
        return await self.notify._db.call("get_agent_question", QID)

    def message(self, ws=None, **args):
        return {"request_id": "rpc-id", "question_id": QID, "_client_websocket": ws or self.ws,
                "_auth_context": {"operator_authenticated": True, "credential_id": CREDENTIAL,
                                  "operator_principal": self.phone.principal, "connection_client": "pentacle-mobile"},
                **args}

    async def open(self, ws=None):
        return await self.reveal.open(self.message(ws), admit_operator=self.phone.admit)

    async def redeem(self, challenge, ws=None, signature=None):
        sig = signature or self.phone.sign(challenge["challenge_bytes"])
        msg = self.message(ws, challenge_id=challenge["challenge_id"], signature=sig)
        return await self.reveal.reveal(msg, admit_operator=self.phone.admit)


@pytest_asyncio.fixture
async def journey(tmp_path, monkeypatch):
    monkeypatch.setenv(sv.SWITCH_ENV, "1")
    monkeypatch.setenv(sv.NETWORKS_ENV, "192.0.2.0/24")
    j = Journey(tmp_path)
    await j.start()
    try:
        yield j
    finally:
        await j.notify.stop()


@pytest.fixture
def simulated(journey, monkeypatch):
    stub_approvals(monkeypatch)
    return journey


@pytest.mark.asyncio
async def test_any_current_agent_may_ask_without_store_access(journey, monkeypatch):
    j = journey
    monkeypatch.delenv(sv.SWITCH_ENV)
    assert (await j.ask())["error_code"] == "secret_view_disabled"
    monkeypatch.setenv(sv.SWITCH_ENV, "1")
    j.sessions._rows[LEAD]["visibility"] = "hidden"
    assert (await j.ask())["error_code"] == "ask_parent"
    j.sessions._rows[LEAD]["visibility"] = "visible"
    first = await j.ask()
    assert first["type"] == "prompt.ask.ok"
    question = await j.question()
    card = question["envelope"]["card"]["secret_view"]
    assert card["name"] == PARAM and card["expires_at"] == j.now + 600
    assert question["envelope"]["options"] == [sv.DECLINE] and "allow_custom" not in question["envelope"]
    j.now += 30
    assert (await j.ask())["type"] == "prompt.ask.ok"
    assert (await j.question())["envelope"]["card"]["secret_view"] == card
    assert (await j.ask(view={**VIEW, "name": "/elsewhere"}))["type"] == "prompt.error"
    assert j.store.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"selections": ["ack"]}, {"text": "Custom"}, {"text": "Shown"},
                                     {"note": "note"}, {"selections": ["not_shown"], "note": "extra"},
                                     {"custom_text": "Skip"}, {"selections": []}])
async def test_no_client_can_answer_the_card(journey, payload):
    j = journey
    assert (await j.ask())["type"] == "prompt.ask.ok"
    for verb in ("prompt.answer", "prompt.snooze"):
        assert (await j.notify.prompt(j.message(type=verb, **payload)))["type"].endswith(".error")
    nid = (await j.question())["notification_id"]
    reply = await j.notify.notification(j.message(type="notification.resolve", notification_id=nid, **payload))
    assert reply["type"] == "notification.error"
    assert (await j.question())["state"] == "open"
    assert j.store.reads == []


@pytest.mark.asyncio
async def test_same_tap_on_original_socket_and_one_read(simulated, caplog, tmp_path):
    j = simulated
    caplog.set_level(logging.DEBUG)
    await j.ask()
    old = (await j.open())["challenge"]
    challenge = (await j.open())["challenge"]
    assert old == challenge
    assert not (await j.redeem(challenge, socket()))["ok"]
    assert not j.store.reads
    tries = await asyncio.gather(j.redeem(challenge), j.redeem(challenge))
    assert sum(t["ok"] for t in tries) == 1
    ok = next(t for t in tries if t["ok"])
    matches = sv.unpad(ok["padded_value"]) == j.value
    assert matches
    assert (await j.question())["answer"]["text"] == "Shown"
    assert not (await j.open())["ok"]
    assert j.store.reads == [PARAM]
    audit = await j.notify._db.call("secret_view_audit_rows")
    assert [r["outcome"] for r in audit] == ["asked", "shown"]
    with sqlite3.connect(j.path) as source, sqlite3.connect(tmp_path / "backup.db") as copy:
        source.backup(copy)
    evidence = (caplog.text + "".join(j.frames) + json.dumps(audit)).encode()
    evidence += b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    clean = all(x.encode() not in evidence for x in _forms(j.value) + [ok["padded_value"]])
    assert clean


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["oversize", "exception", "empty"])
async def test_read_failure_is_terminal_and_generic(simulated, failure, caplog):
    j = simulated
    await j.ask()
    if failure == "oversize":
        j.store.values[PARAM] = "é" * 2049
    elif failure == "exception":
        j.store.fail_with = RuntimeError(j.value)
    else:
        j.store.values[PARAM] = ""
    reply = await j.redeem((await j.open())["challenge"])
    assert not reply["ok"] and "padded_value" not in reply
    assert (await j.question())["answer"]["text"] == "Failed"
    assert not (await j.open())["ok"] and j.store.reads == [PARAM]
    clean = j.value not in caplog.text + str(reply)
    assert clean
    assert (await j.ask(qid="q-fresh"))["type"] == "prompt.ask.ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["credential", "revoked", "expired", "asker", "off", "signature"])
async def test_no_read_without_current_approval(simulated, monkeypatch, change):
    j = simulated
    await j.ask()
    challenge = (await j.open())["challenge"]
    if change == "credential":
        j.phone.held = False
    if change == "revoked":
        j.phone.row["state"] = "revoked"
    if change == "expired":
        j.now = challenge["expires_at"]
    if change == "asker":
        j.sessions._rows[LEAD]["session_generation"] = "replaced"
    if change == "off":
        monkeypatch.delenv(sv.SWITCH_ENV)
    reply = await j.redeem(challenge, signature="bad" if change == "signature" else None)
    assert not reply["ok"] and "padded_value" not in reply
    assert not j.store.reads


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True])
async def test_crash_cannot_restore_a_spent_challenge(journey, claimed):
    j = journey
    await j.ask()
    challenge = (await j.open())["challenge"]
    cid = challenge["challenge_id"]
    await j.notify._db.call("secret_view_begin_try", cid, QID, CREDENTIAL, j.now)
    if claimed:
        await j.notify._db.call("secret_view_claim_read", cid, j.now)
    await j.notify.stop()
    await j.start()
    from _shared.secret_view_store import ChallengeUsed
    with pytest.raises(ChallengeUsed):
        await j.notify._db.call("secret_view_begin_try", cid, QID, CREDENTIAL, j.now)
    await j.notify.secret_view_expire_when_off()
    if claimed:
        assert not (await j.open())["ok"]
        assert (await j.question())["answer"]["text"] == "Failed"
    else:
        assert (await j.open())["challenge"]["challenge_id"] != cid
    assert not j.store.reads


@pytest.mark.asyncio
async def test_no_voice_binding_entry_or_store_answer(journey, monkeypatch):
    from _shared.notifications_store import InvalidNotification
    j = journey
    await j.ask()
    nid = (await j.question())["notification_id"]
    j.notify._assistant_stream_id = LEAD
    item = dict(question_id=QID, notification_id=nid, producer_stream_id=LEAD, surface_stream_id=LEAD, key="1")
    status, _ = await j.notify.validate_voice_answers({"items": [item]}, stream_id=LEAD)
    assert status["state"] == "dropped" and status["reason"] == "secret_view_answer_refused"
    monkeypatch.setenv("PENTACLE_SECRET_CARDS", "1")
    result = await j.notify.secret_entry.put(j.message(values={}), admit_operator=j.phone.admit)
    assert result["error_code"] == "secret_not_secret_card"
    for fields in ({}, {"text": "Shown"}, {"custom_text": "Skipped by operator"}, {"note": "note"},
                   {"text": "Failed"}, {"selections": ["ack"]}):
        with pytest.raises(InvalidNotification):
            await j.notify._db.call("resolve_notification", nid, action_kind="resolved", by="operator", **fields)
    assert (await j.question())["state"] == "open"
    assert not j.store.reads


@pytest.mark.asyncio
async def test_only_current_bound_desk_can_ask_from_hidden_seat(journey):
    j = journey
    j.sessions._rows[LEAD]["visibility"] = "hidden"

    async def binding():
        return {"stream_id": LEAD, "generation": GEN}

    j.notify._assistant_binding = binding
    assert (await j.ask())["type"] == "prompt.ask.ok"
    assert not j.store.reads


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["off", "revoked", "expired", "lost", "replaced"])
async def test_recheck_before_display_even_when_store_returned(simulated, monkeypatch, change):
    j = simulated
    await j.ask()
    challenge = (await j.open())["challenge"]
    read = j.store.get_parameter

    def change_during_read(name):
        value = read(name)
        if change == "off":
            monkeypatch.delenv(sv.SWITCH_ENV)
        if change == "revoked":
            j.phone.row["state"] = "revoked"
        if change == "expired":
            j.now = challenge["expires_at"]
        if change == "lost":
            j.phone.held = False
        if change == "replaced":
            j.sessions._rows[LEAD]["session_generation"] = "replaced"
        return value

    j.store.get_parameter = change_during_read
    reply = await j.redeem(challenge)
    assert not reply["ok"] and "padded_value" not in reply
    assert not (await j.open())["ok"] and j.store.reads == [PARAM]
    assert (await j.question())["state"] in ("answered", "expired")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["validation", "transaction", "padding"])
async def test_internal_failure_never_exposes_value(simulated, monkeypatch, caplog, failure):
    j = simulated
    await j.ask()
    challenge = (await j.open())["challenge"]

    def fail(*args):
        raise RuntimeError(j.value)

    with monkeypatch.context() as patch:
        if failure == "transaction":
            patch.setattr(secret_reveal.secret_view_store, "audit", fail)
        else:
            patch.setattr(sv, "valid_value" if failure == "validation" else "pad", fail)
        reply = await j.redeem(challenge)
    assert not reply["ok"] and "padded_value" not in reply
    await j.notify.secret_view_expire_when_off()
    clean = j.value not in str(reply) + caplog.text + "".join(j.frames)
    assert clean
    assert not (await j.open())["ok"] and j.store.reads == [PARAM]
    audit = await j.notify._db.call("secret_view_audit_rows")
    assert [r["outcome"] for r in audit] == ["asked", "shown" if failure == "padding" else "could_not_read"]


@pytest.mark.asyncio
async def test_rejected_signature_consumes_challenge_and_audits_once(simulated):
    j = simulated
    await j.ask()
    challenge = (await j.open())["challenge"]
    for signature in ("invalid", j.phone.sign(challenge["challenge_bytes"])):
        assert not (await j.redeem(challenge, signature=signature))["ok"]
    assert not j.store.reads
    assert (await j.redeem((await j.open())["challenge"]))["ok"]
    audit = await j.notify._db.call("secret_view_audit_rows")
    assert [r["outcome"] for r in audit] == ["asked", "approval_refused", "shown"]
    assert audit[0]["credential_id"] is None and audit[0]["key_fingerprint"] is None
    assert audit[1]["credential_id"] == CREDENTIAL and audit[1]["key_fingerprint"] == j.phone.row["fingerprint"]
    assert len({r["attempt_id"] for r in audit}) == len(audit)


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [599, 600, 601])
async def test_card_deadline_even_without_sweep(simulated, seconds):
    j = simulated
    await j.ask()
    start = j.now
    j.now += 590
    challenge = (await j.open())["challenge"]
    assert challenge["expires_at"] == start + 600
    j.now = start + seconds
    reply = await j.redeem(challenge)
    assert reply["ok"] is (seconds < 600)
    assert j.store.reads == ([PARAM] if seconds < 600 else [])
    await j.notify.secret_view_expire_when_off()
    assert (await j.question())["state"] == ("answered" if seconds < 600 else "expired")


@pytest.mark.asyncio
async def test_held_past_deadline_never_broadcasts_an_open_card(journey):
    j = journey
    msg = _view_ask()
    raw = {**msg["envelope"], "producer_session_generation": GEN}
    envelope, refused = await j.notify.secret_view_ask_card(msg, raw, "r-held")
    assert refused is None
    j.now += 600
    frozen = {"envelope": envelope, "actions": msg["actions"], "severity": "info"}
    await j.notify._prompt_publish(frozen, request_id="r-held", spec_omitted=True)
    assert (await j.question())["state"] == "expired"
    assert not any(QID in frame and '"open"' in frame for frame in j.frames)
    assert [r["outcome"] for r in await j.notify._db.call("secret_view_audit_rows")] == ["asked", "expired"]


@pytest.mark.asyncio
async def test_restart_while_waiting_for_a_signature(simulated):
    j = simulated
    await j.ask()
    original = (await j.open())["challenge"]
    await j.notify.stop()
    await j.start()
    assert not (await j.redeem(original))["ok"]
    assert not j.store.reads
    assert (await j.redeem((await j.open())["challenge"]))["ok"]
    assert j.store.reads == [PARAM]


@pytest.mark.asyncio
@pytest.mark.parametrize("network", ["", "bad", "192.0.2.0/25", "192.0.2.128/25", "192.0.2.130"])
async def test_both_connection_addresses_must_be_vouched_for(journey, monkeypatch, network):
    j = journey
    await j.ask()
    monkeypatch.setenv(sv.NETWORKS_ENV, network)
    assert (await j.open())["error_code"] == "secret_view_connection_refused"
    auth = {**j.message()["_auth_context"], "transport_tls": True}
    assert secret_reveal.connection_vouched(j.ws, auth)
    j.ws.request.headers = {"Origin": "https://example.invalid"}
    assert not secret_reveal.connection_vouched(j.ws, auth)
    assert not j.store.reads


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["prompt.answer", "notification.resolve"])
async def test_one_card_per_asker_and_close_prevents_read(simulated, verb):
    j = simulated
    await j.ask()
    assert (await j.ask(qid="q-second"))["type"] == "prompt.error"
    challenge = (await j.open())["challenge"]
    nid = (await j.question())["notification_id"]
    msg = j.message(type=verb, notification_id=nid, selections=["not_shown"], credential_id="ignored-client-label")
    response = await (j.notify.prompt(msg) if verb == "prompt.answer" else j.notify.notification(msg))
    assert response["type"] == verb + ".ok"
    assert (await j.question())["answer"]["selections"] == ["not_shown"]
    assert not (await j.redeem(challenge))["ok"] and not j.store.reads
    assert [r["outcome"] for r in await j.notify._db.call("secret_view_audit_rows")] == ["asked", "declined"]
    row = (await j.notify._db.call("secret_view_audit_rows"))[-1]
    assert row["credential_id"] == CREDENTIAL and row["key_fingerprint"] is None
    assert CREDENTIAL not in json.dumps(response)
    assert (await j.ask(qid="q-second"))["type"] == "prompt.ask.ok"


@pytest.mark.asyncio
async def test_new_card_after_deadline_without_sweep(journey):
    j = journey
    await j.ask()
    j.now += 599
    assert (await j.ask(qid="q-next"))["type"] == "prompt.error"
    j.now += 1
    assert (await j.ask(qid="q-next"))["type"] == "prompt.ask.ok"
    assert (await j.question())["state"] == "expired"
    assert [r["outcome"] for r in await j.notify._db.call("secret_view_audit_rows")] == [
        "asked", "expired", "asked"]
    assert not j.store.reads


@pytest.mark.asyncio
async def test_late_store_result_cannot_release_or_retry(simulated, monkeypatch):
    j = simulated
    await j.ask()
    monkeypatch.setattr(secret_reveal, "READ_TIMEOUT_SECONDS", 0.05, raising=False)
    done = threading.Event()
    def slow_read(path):
        j.store.reads.append(path)
        threading.Event().wait(0.35)
        done.set()
        return j.value

    j.store.get_parameter = slow_read
    reply = await j.redeem((await j.open())["challenge"])
    released = reply["ok"] or "padded_value" in reply
    assert not released
    assert (await j.question())["answer"]["text"] == "Failed"
    assert await asyncio.to_thread(done.wait, 2)
    assert not (await j.open())["ok"] and j.store.reads == [PARAM]
    assert [r["outcome"] for r in await j.notify._db.call("secret_view_audit_rows")] == [
        "asked", "could_not_read"]


@pytest.mark.asyncio
async def test_two_enrolled_phones_only_one_release(simulated):
    j = simulated
    await j.ask()
    other, ws = Phone("second"), socket()

    async def key(credential):
        return other.row if credential == other.credential_id else j.phone.row

    j.notify.secret_view_keys = key
    first = (await j.open())["challenge"]
    auth = {**j.message()["_auth_context"], "credential_id": other.credential_id,
            "operator_principal": other.principal}
    msg = j.message(ws, _auth_context=auth)
    second = (await j.reveal.open(msg, admit_operator=other.admit))["challenge"]
    assert first["challenge_id"] != second["challenge_id"]
    msg.update(challenge_id=second["challenge_id"], signature=other.sign(second["challenge_bytes"]))
    replies = await asyncio.gather(j.redeem(first), j.reveal.reveal(msg, admit_operator=other.admit))
    assert sum(reply["ok"] for reply in replies) == 1
    assert j.store.reads == [PARAM]


@pytest.mark.asyncio
@pytest.mark.parametrize(("origin", "host", "tls", "allowed"), [
    ("http://192.0.2.1:7791", "192.0.2.1:7791", False, True),
    ("http://192.0.2.2:7791", "192.0.2.2:7791", False, False),
    ("https://other.invalid", "192.0.2.1:7791", False, False),
    ("http://same.invalid:7791", "same.invalid:7791", False, False),
    ("null", "192.0.2.1:7791", False, False),
    ("data:opaque", "192.0.2.1:7791", False, False),
    ("http://192.0.2.1:7792", "192.0.2.1:7792", False, False),
    ("https://192.0.2.1:7791", "192.0.2.1:7791", False, False),
    ("http://user@192.0.2.1:7791", "192.0.2.1:7791", False, False),
    ("http://192.0.2.1:7791/", "192.0.2.1:7791", False, False),
    ("https://native.invalid:7791", "native.invalid:7791", True, True),
    ("https://native.invalid:7791", "other.invalid:7791", True, False),
    ("https://other.invalid:7791", "other.invalid:7791", True, False),
    ("http://native.invalid:7791", "native.invalid:7791", True, False),
])
async def test_native_origin_checks_before_approval(journey, monkeypatch, origin, host, tls, allowed):
    from websockets.datastructures import Headers
    monkeypatch.setenv(secret_reveal.SERVED_NAMES_ENV, "native.invalid")
    j = journey
    await j.ask()
    j.ws.request.headers = Headers([("Origin", origin), ("Host", host)])
    msg = j.message()
    msg["_auth_context"].update(transport_tls=tls)
    reply = await j.reveal.open(msg, admit_operator=j.phone.admit)
    assert reply["ok"] is allowed
    if not allowed:
        assert reply["error_code"] == "secret_view_connection_refused"
    assert not j.store.reads


@pytest.mark.asyncio
async def test_mobile_origin_without_key_is_audited_without_read(journey):
    j = journey
    await j.ask()
    j.phone.row = None
    j.ws.request.headers = {"Origin": "http://192.0.2.1:7791", "Host": "192.0.2.1:7791"}
    for _ in range(5):
        assert (await j.open())["error_code"] == "secret_view_no_key"
    audit = await j.notify._db.call("secret_view_audit_rows")
    assert [r["outcome"] for r in audit] == ["asked", "approval_refused"]
    assert audit[1]["credential_id"] == CREDENTIAL and audit[1]["key_fingerprint"] is None
    assert not j.store.reads


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["Origin", "Host", "missing", "wildcard", "unicode", "unset", "literal"])
async def test_bad_native_headers_or_configuration_refused(journey, monkeypatch, bad):
    from websockets.datastructures import Headers
    monkeypatch.setenv(secret_reveal.SERVED_NAMES_ENV, {
        "wildcard": "native.invalid,*.invalid", "unicode": "native.invalid,é.invalid",
        "unset": "", "literal": "native.invalid,192.0.2.1",
    }.get(bad, "native.invalid"))
    j = journey
    await j.ask()
    headers = Headers([("Origin", "https://native.invalid:7791"), ("Host", "native.invalid:7791")])
    if bad in ("Origin", "Host"):
        headers[bad] = headers[bad]
    j.ws.request.headers = None if bad == "missing" else headers
    msg = j.message()
    msg["_auth_context"]["transport_tls"] = True
    reply = await j.reveal.open(msg, admit_operator=j.phone.admit)
    assert reply["error_code"] == "secret_view_connection_refused"
    assert not j.store.reads


@pytest.mark.asyncio
async def test_notification_push_uses_only_daemon_copy_and_one_fixed_action(journey):
    j = journey
    marker = "untrusted-action-copy"
    j.sessions._rows[LEAD].update(display_name=marker, title=marker)
    msg = _view_ask()
    msg["severity"] = "critical"
    msg["actions"][0].update(label=marker, action_id=marker, extra=marker)
    msg["actions"][0]["value"]["extra"] = marker
    assert (await j.notify.prompt(msg))["type"] == "prompt.ask.ok"
    notice = json.loads(j.frames[-1])["notification"]
    assert (notice["title"], notice["body"], notice["severity"]) == (sv.TITLE, sv.BODY, "info")
    assert marker not in j.frames[-1]
    assert notice["question"]["card"]["secret_view"]["asker_display_name"] == LEAD
    assert notice["actions"] == _actions(QID, [sv.DECLINE])
    assert PARAM not in json.dumps([notice[k] for k in ("title", "body", "actions")])
    assert (await j.ask())["type"] == "prompt.ask.ok"
    assert not j.store.reads


def _challenge_count(j):
    with sqlite3.connect(j.path) as conn:
        return conn.execute("SELECT count(*) FROM secret_view_challenges WHERE request_id=?", (QID,)).fetchone()[0]


@pytest.mark.asyncio
async def test_bad_signatures_leave_audit_but_no_spent_challenge_rows(simulated):
    j = simulated
    await j.ask()
    for _ in range(4):
        challenge = (await j.open())["challenge"]
        assert not (await j.redeem(challenge, signature="invalid"))["ok"]
        assert _challenge_count(j) == 0
    assert not j.store.reads
    assert (await j.redeem((await j.open())["challenge"]))["ok"]
    assert _challenge_count(j) == 0
    audit = await j.notify._db.call("secret_view_audit_rows")
    assert [r["outcome"] for r in audit] == ["asked"] + ["approval_refused"] * 4 + ["shown"]


@pytest.mark.asyncio
async def test_restart_after_commit_before_send_never_restores_read(simulated, monkeypatch):
    j = simulated
    await j.ask()
    challenge = (await j.open())["challenge"]
    original = j.notify.secret_view_finish

    async def stop_after_commit(*args):
        await original(*args)
        raise asyncio.CancelledError

    monkeypatch.setattr(j.notify, "secret_view_finish", stop_after_commit)
    with pytest.raises(asyncio.CancelledError):
        await j.redeem(challenge)
    await j.notify.stop()
    await j.start()
    await j.notify.secret_view_expire_when_off()
    assert (await j.question())["answer"]["text"] == sv.SHOWN
    assert not (await j.redeem(challenge))["ok"] and not (await j.open())["ok"]
    assert j.store.reads == [PARAM]
    assert _challenge_count(j) == 0
    assert [r["outcome"] for r in await j.notify._db.call("secret_view_audit_rows")] == ["asked", "shown"]
    assert j.value not in "".join(j.frames)


@pytest.mark.asyncio
async def test_revocation_after_claim_reports_no_read(simulated, monkeypatch):
    j = simulated
    await j.ask()
    challenge = (await j.open())["challenge"]
    original = j.reveal._release

    async def revoke_then_release(*args):
        j.phone.row = None
        return await original(*args)

    monkeypatch.setattr(j.reveal, "_release", revoke_then_release)
    assert not (await j.redeem(challenge))["ok"]
    assert not j.store.reads
    assert (await j.question())["answer"]["text"] == sv.FAILED
    audit = await j.notify._db.call("secret_view_audit_rows")
    assert [r["outcome"] for r in audit] == ["asked", "read_not_started"]


@pytest.mark.asyncio
async def test_decline_rolls_back_on_audit_failure(simulated, monkeypatch):
    j = simulated
    await j.ask()
    nid = (await j.question())["notification_id"]

    def refuse(*args):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(secret_reveal.secret_view_store, "audit", refuse)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await j.notify._db.call("resolve_notification", nid, action_kind="resolved", by="operator",
                                selections=[sv.DECLINE_VALUE])
    assert (await j.question())["state"] == "open"
    assert not j.store.reads


@pytest.mark.asyncio
async def test_decline_during_store_read_wins_without_releasing(simulated):
    j = simulated
    await j.ask()
    nid = (await j.question())["notification_id"]
    challenge = (await j.open())["challenge"]
    gate, entered = threading.Event(), threading.Event()
    read = j.store.get_parameter

    def wait(name):
        entered.set()
        gate.wait(5)
        return read(name)

    j.store.get_parameter = wait
    attempt = asyncio.create_task(j.redeem(challenge))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        closed = await j.notify.prompt(j.message(type="prompt.answer", notification_id=nid,
                                                 selections=[sv.DECLINE_VALUE]))
        assert closed["type"] == "prompt.answer.ok"
    finally:
        gate.set()
        reply = await attempt
    assert not reply["ok"] and "padded_value" not in reply
    assert (await j.question())["answer"]["selections"] == [sv.DECLINE_VALUE]
    assert [r["outcome"] for r in await j.notify._db.call("secret_view_audit_rows")] == ["asked", "declined"]
    assert _challenge_count(j) == 0


@pytest.mark.asyncio
async def test_failed_read_receipt_cannot_commit_without_audit(simulated, monkeypatch):
    j = simulated
    await j.ask()
    j.store.fail_with = RuntimeError(j.value)
    challenge = (await j.open())["challenge"]

    def refuse(*args):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(secret_reveal.secret_view_store, "audit", refuse)
        reply = await j.redeem(challenge)
        assert not reply["ok"] and "padded_value" not in reply
        assert (await j.question())["state"] == "open"
        assert not (await j.open())["ok"]
    await j.notify.secret_view_expire_when_off()
    assert (await j.question())["answer"]["text"] == sv.FAILED
    assert j.store.reads == [PARAM]
    assert [r["outcome"] for r in await j.notify._db.call("secret_view_audit_rows")] == ["asked", "could_not_read"]


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [
    "", "[]", "null", "{}", "not-json", json.dumps(PARAM), json.dumps([PARAM, ""]),
    json.dumps([PARAM + "-next"]), json.dumps([PARAM.upper()]), json.dumps([PARAM + "/child"]),
    json.dumps([PARAM.rsplit("/", 1)[0]]), json.dumps([PARAM + " "]), json.dumps([PARAM + "/../other"]),
])
async def test_view_allowlist_refuses_before_creating_a_card(journey, monkeypatch, names):
    monkeypatch.setenv("PENTACLE_SECRET_VIEW_ALLOWED_NAMES", names)
    reply = await journey.ask()
    assert reply.get("error_code") == "secret_view_name_not_allowed"
    assert await journey.question() is None and not journey.store.reads


@pytest.mark.asyncio
async def test_view_allowlist_exact_match_and_old_card(journey, monkeypatch):
    monkeypatch.setenv("PENTACLE_SECRET_VIEW_ALLOWED_NAMES", json.dumps(["/example/other", PARAM]))
    assert (await journey.ask())["type"] == "prompt.ask.ok"
    assert (await journey.open())["ok"]
    monkeypatch.setenv("PENTACLE_SECRET_VIEW_ALLOWED_NAMES", "[]")
    assert (await journey.open()).get("error_code") == "secret_view_name_not_allowed"
    assert not journey.store.reads


@pytest.mark.asyncio
async def test_view_allowlist_permits_one_read_of_the_listed_entry(simulated, monkeypatch):
    monkeypatch.setenv("PENTACLE_SECRET_VIEW_ALLOWED_NAMES", json.dumps([PARAM]))
    await simulated.ask()
    challenge = (await simulated.open())["challenge"]
    assert (await simulated.redeem(challenge))["ok"]
    assert simulated.store.reads == [PARAM]


@pytest.mark.asyncio
async def test_view_allowlist_tightened_after_claim(simulated, monkeypatch):
    await simulated.ask()
    challenge = (await simulated.open())["challenge"]
    release = simulated.reveal._release

    async def restrict_then_release(*args):
        monkeypatch.setenv("PENTACLE_SECRET_VIEW_ALLOWED_NAMES", "[]")
        return await release(*args)

    monkeypatch.setattr(simulated.reveal, "_release", restrict_then_release)
    assert not (await simulated.redeem(challenge))["ok"]
    assert not simulated.store.reads
