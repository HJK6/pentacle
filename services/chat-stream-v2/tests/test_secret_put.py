"""`secret.put`: the one call that saves an entered secret and answers its card.

The canary tests save a random letters-and-digits value and search everything the daemon
wrote and sent for it, in raw, base64, URL-encoded and JSON-escaped forms. It may be found
only in the fake store. The store here is in memory; no test calls AWS.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import urllib.parse
from pathlib import Path

import pytest

import secret_entry
from _shared.secret_entry_store import SecretStoreError
from notification_answer_fixture import fixture
from test_secret_cards import _answer, _cases, _resolve, canary
from test_typed_question_cards import OPERATOR, _ask, _answer_block, _asked, _deliver

OPERATOR_PRINCIPAL = "operator:cred-1"


@pytest.fixture(autouse=True)
def _secret_cards_on(monkeypatch):
    monkeypatch.setenv("PENTACLE_SECRET_CARDS", "1")


class FakeStore:
    """In-memory stand-in for the entered-secrets store."""

    def __init__(self, fail_on=None, fail_with=None, after_write=None, fail_field=None, fail_read=False):
        self.values: dict[tuple[str, str], str] = {}
        self.writes: list[tuple[str, str]] = []
        self.deletes: list[tuple[str, str]] = []
        self.fail_on, self.fail_with, self.after_write = fail_on, fail_with, after_write
        self.fail_field, self.fail_read = fail_field, fail_read

    def put(self, name, field_id, value):
        if self.fail_on is not None and len(self.writes) + 1 == self.fail_on:
            raise self.fail_with(value)
        if field_id == self.fail_field:
            self.fail_field = None
            raise SecretStoreError("the secret store refused the write")
        self.values[(name, field_id)] = value
        self.writes.append((name, field_id))
        if self.after_write:
            self.after_write()

    def get_fields(self, name):
        if self.fail_read:
            raise SecretStoreError("the secret store could not be read")
        return {field_id: value for (held, field_id), value in self.values.items() if held == name}

    def delete(self, name, field_id):
        self.values.pop((name, field_id), None)
        self.deletes.append((name, field_id))


class Trust:
    """What `admit_operator` returns: a callable giving the principal while trust holds."""

    def __init__(self):
        self.held = True

    def admit(self):
        return (lambda: OPERATOR_PRINCIPAL if self.held else None)


def _forms(value: str) -> list[str]:
    """Whole value, its encoded forms, and every 12-character window of the raw value: a library that logs
    only the head or tail of a frame leaks a window, not the whole."""
    raw = value.encode()
    windows = [value[i:i + 12] for i in range(len(value) - 11)]
    return [value, base64.b64encode(raw).decode(), base64.b64encode(raw).decode().rstrip("="),
            urllib.parse.quote(value, safe=""), json.dumps(value)[1:-1], *windows]


def _files(tmp_path) -> bytes:
    return b"".join(path.read_bytes() for path in Path(tmp_path).rglob("*") if path.is_file())


def _handler(notify, store):
    entry = secret_entry.SecretEntry(notify, store=store)
    return entry


_DEFAULT = object()


async def _put(entry, trust, qid="q-secret", values=_DEFAULT, **extra):
    msg = {"type": "secret.put", "request_id": "r-put", "question_id": qid,
           "values": {"token": "x"} if values is _DEFAULT else values,
           "_auth_context": {"operator_authenticated": True, "operator_principal": OPERATOR_PRINCIPAL}, **extra}
    admit = None if trust is None else trust.admit
    return await entry.put(msg, admit_operator=admit)


async def _secret(env, name="secret", qid="q-secret"):
    return await _asked(env, _cases()[name], qid, typed=True)


def test_the_verb_is_registered_and_takes_the_operator_admission():
    assert secret_entry.SecretEntry.put.takes_operator_admission is True


@pytest.mark.asyncio
async def test_notify_registers_secret_put_in_its_handlers(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        handlers = env[0].wire_handlers()
        assert "secret.put" in handlers
        assert getattr(handlers["secret.put"], "takes_operator_admission", False) is True


@pytest.mark.asyncio
async def test_a_save_writes_the_value_then_answers_saved_as_name(tmp_path, caplog):
    value = canary()
    caplog.set_level(logging.DEBUG)
    frames = []
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]

        async def capture(frame):
            frames.append(frame)
        notify._broadcast = capture
        store, trust = FakeStore(), Trust()
        nid = await _secret(env)
        reply = await _put(_handler(notify, store), trust, values={"token": value})
        assert reply == {"type": "secret.put.ok", "request_id": "r-put", "ok": True,
                         "question_id": "q-secret", "name": "cloudflare/api-token"}
        assert store.values == {("cloudflare/api-token", "token"): value}
        question = await notify._db.call("get_agent_question", "q-secret")
        assert question["state"] in {"answered", "consumed"}
        assert question["answer"]["text"] == "Saved as cloudflare/api-token"
        assert question["answer"]["selections"] == []
        line = _answer_block(await _deliver(env, nid))
        assert "text=Saved as cloudflare/api-token" in line
        everything = json.dumps([reply, question, frames, line, [r.getMessage() for r in caplog.records]],
                                default=str)
        for form in _forms(value):
            assert form not in everything
            assert form.encode() not in _files(tmp_path)


@pytest.mark.asyncio
async def test_two_fields_are_both_written_before_the_card_is_answered(tmp_path):
    first, second = canary(), canary()
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        store = FakeStore()
        await _secret(env, "secret-login")
        reply = await _put(_handler(notify, store), Trust(), values={"password": second, "user": first})
        assert reply["type"] == "secret.put.ok"
        assert store.values == {("portal/bids", "user"): first, ("portal/bids", "password"): second}
        assert [w[1] for w in store.writes] == ["user", "password"]  # the card's order


@pytest.mark.asyncio
async def test_the_card_is_answered_only_after_every_write_succeeded(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        state_after_first = []

        def after_write():
            state_after_first.append(asyncio.run_coroutine_threadsafe(
                notify._db.call("get_agent_question", "q-secret"), loop).result()["state"])
        loop = asyncio.get_running_loop()
        store = FakeStore(after_write=after_write)
        reply = await _put(_handler(notify, store), Trust(), values={"user": "someone", "password": "pw-pw-pw-pw"})
        assert reply["type"] == "secret.put.ok"
        assert state_after_first == ["open", "open"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["runtime", "value", "client_error", "param_error"])
async def test_a_failed_write_answers_nothing_replies_a_fixed_message_and_a_retry_overwrites(tmp_path, caplog, kind):
    value = canary()
    caplog.set_level(logging.DEBUG)
    exceptions = pytest.importorskip("botocore.exceptions")
    makers = {
        "runtime": lambda v: RuntimeError(f"AWS said no to {v}"),
        "value": lambda v: SecretStoreError(f"the secret store refused {v}"),
        "client_error": lambda v: exceptions.ClientError(
            {"Error": {"Code": "ValidationException", "Message": f"bad value {v}"}}, "PutParameter"),
        "param_error": lambda v: exceptions.ParamValidationError(report=f"Invalid value {v}"),
    }
    frames = []
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]

        async def capture(frame):
            frames.append(frame)
        notify._broadcast = capture
        await _secret(env)
        store = FakeStore(fail_on=1, fail_with=makers[kind])
        reply = await _put(_handler(notify, store), Trust(), values={"token": value})
        assert reply["type"] == "secret.put.error" and reply["error_code"] == "secret_write_failed"
        assert reply["message"] == secret_entry.MESSAGES["secret_write_failed"]
        question = await notify._db.call("get_agent_question", "q-secret")
        assert question["state"] == "open" and question["answer"] is None
        store.fail_on = None
        again = canary()
        assert (await _put(_handler(notify, store), Trust(), values={"token": again}))["type"] == "secret.put.ok"
        assert store.values[("cloudflare/api-token", "token")] == again
        everything = json.dumps([reply, frames, [r.getMessage() for r in caplog.records],
                                 [str(r.exc_info) for r in caplog.records]], default=str)
        for form in _forms(value):
            assert form not in everything
            assert form.encode() not in _files(tmp_path)


@pytest.mark.asyncio
async def test_a_failure_on_the_second_field_leaves_the_card_open(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        store = FakeStore(fail_on=2, fail_with=lambda v: RuntimeError(v))
        reply = await _put(_handler(notify, store), Trust(), values={"user": "someone", "password": "pw-pw-pw-pw"})
        assert reply["error_code"] == "secret_write_failed"
        assert (await notify._db.call("get_agent_question", "q-secret"))["state"] == "open"


@pytest.mark.asyncio
async def test_unauthorised_callers_are_refused_before_anything_is_read_or_written(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env)
        store = FakeStore()
        entry = _handler(notify, store)
        none_admitted = Trust()
        none_admitted.admit = lambda: None  # admit_operator refuses a seat, service, local-admin, anonymous or scoped caller
        for trust in (None, none_admitted):
            reply = await _put(entry, trust, values={"token": canary()})
            assert reply["error_code"] == "secret_unauthorized"
            assert reply["message"] == secret_entry.MESSAGES["secret_unauthorized"]
        assert not store.writes
        assert (await notify._db.call("get_agent_question", "q-secret"))["state"] == "open"


@pytest.mark.asyncio
async def test_trust_lost_during_the_writes_records_nothing(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env)
        trust = Trust()
        store = FakeStore(after_write=lambda: setattr(trust, "held", False))
        reply = await _put(_handler(notify, store), trust, values={"token": canary()})
        assert reply["error_code"] == "secret_unauthorized"
        question = await notify._db.call("get_agent_question", "q-secret")
        assert question["state"] == "open" and question["answer"] is None


@pytest.mark.asyncio
async def test_while_the_setting_is_off_nothing_is_written(tmp_path, monkeypatch):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env)
        monkeypatch.delenv("PENTACLE_SECRET_CARDS")
        store = FakeStore()
        reply = await _put(_handler(notify, store), Trust(), values={"token": canary()})
        assert reply["error_code"] == "secret_disabled" and not store.writes


def _bad_values():
    value = "abcDEF123456"
    return {
        "missing field": ("secret", {}), "extra field": ("secret", {"token": value, "other": value}),
        "wrong field": ("secret", {"password": value}),
        "empty": ("secret", {"token": ""}), "newline": ("secret", {"token": value + "\n" + value}),
        "carriage return": ("secret", {"token": value + "\r"}),
        "oversize": ("secret", {"token": "a" * 4097}), "multibyte oversize": ("secret", {"token": "é" * 2049}),
        "number": ("secret", {"token": 12345678}), "list": ("secret", {"token": [value]}),
        "object": ("secret", {"token": {"k": value}}), "null": ("secret", {"token": None}),
        "boolean": ("secret", {"token": True}),
        "values a list": ("secret", [value]), "values a string": ("secret", value), "values null": ("secret", None),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(_bad_values()))
async def test_a_bad_values_object_is_refused_with_a_fixed_message_and_nothing_written(tmp_path, caplog, label):
    caplog.set_level(logging.DEBUG)
    name, values = _bad_values()[label]
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env)
        store = FakeStore()
        reply = await _put(_handler(notify, store), Trust(), values=copy.deepcopy(values))
        assert reply["error_code"] == "secret_values_invalid", reply
        assert reply["message"] == secret_entry.MESSAGES["secret_values_invalid"]
        assert not store.writes
        assert "abcDEF123456" not in json.dumps(reply) + " ".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_the_largest_value_is_accepted(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        await _secret(env)
        store = FakeStore()
        assert (await _put(_handler(env[0], store), Trust(), values={"token": "a" * 4096}))["type"] == "secret.put.ok"


@pytest.mark.asyncio
async def test_unknown_non_secret_and_closed_questions_are_refused(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        row = await env[5].fetch_session("fixture", "v2-test")
        plain = {"title": "T", "body": "B", "response_mode": "single_choice",
                 "options": [{"label": "Yes", "value": "yes"}], "card": None}
        await notify.prompt(_ask(plain, "q-plain", typed=False, producer="fixture:v2-test",
                                 generation=row["session_generation"]))
        await _secret(env, qid="q-closed")
        assert (await _answer(notify, "q-closed", OPERATOR, selections=["none"]))["type"] == "prompt.answer.ok"
        store = FakeStore()
        entry = _handler(notify, store)
        for qid, rule in (("q-nope", "secret_question_unknown"), ("q-plain", "secret_not_secret_card"),
                          ("q-closed", "secret_question_closed")):
            reply = await _put(entry, Trust(), qid=qid, values={"token": canary()})
            assert reply["error_code"] == rule and reply["message"] == secret_entry.MESSAGES[rule], reply
        for bad in (None, 5, ["q-closed"], ""):
            reply = await _put(entry, Trust(), qid=bad, values={"token": canary()})
            assert reply["error_code"] == "secret_question_unknown"
        assert not store.writes


@pytest.mark.asyncio
async def test_a_second_save_after_the_card_is_answered_is_refused(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        await _secret(env)
        store = FakeStore()
        entry = _handler(env[0], store)
        assert (await _put(entry, Trust(), values={"token": "first-first-first"}))["type"] == "secret.put.ok"
        again = await _put(entry, Trust(), values={"token": "second-second-second"})
        assert again["error_code"] == "secret_question_closed"
        assert store.values[("cloudflare/api-token", "token")] == "first-first-first"


@pytest.mark.asyncio
async def test_a_request_id_that_holds_the_canary_is_not_logged_or_stored(tmp_path, caplog):
    value = canary()
    caplog.set_level(logging.DEBUG)
    async with fixture(tmp_path, host="fixture") as env:
        await _secret(env)
        entry = _handler(env[0], FakeStore(fail_on=1, fail_with=lambda v: RuntimeError(v)))
        await _put(entry, Trust(), values={"token": canary()}, request_id=value)
        await _put(entry, Trust(), values={"token": "a"}, qid=value, request_id=value)
    assert not any(value in r.getMessage() for r in caplog.records)
    assert value.encode() not in _files(tmp_path)


def test_the_handler_pins_the_aws_loggers_even_when_the_daemon_runs_at_debug(caplog):
    caplog.set_level(logging.DEBUG)  # the daemon's --log-level DEBUG sets the root logger; restored after
    for name in ("botocore", "urllib3"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    entry = secret_entry.SecretEntry(None, store=FakeStore())
    assert entry is not None
    secret_entry.pin_library_loggers()
    for name in ("botocore.endpoint", "botocore.hooks", "urllib3.connectionpool"):
        assert not logging.getLogger(name).isEnabledFor(logging.DEBUG), name


@pytest.mark.asyncio
async def test_the_value_does_not_survive_in_the_message_after_the_call(tmp_path):
    value = canary()
    async with fixture(tmp_path, host="fixture") as env:
        await _secret(env)
        msg = {"type": "secret.put", "request_id": "r", "question_id": "q-secret", "values": {"token": value},
               "_auth_context": {"operator_authenticated": True}}
        await _handler(env[0], FakeStore()).put(msg, admit_operator=Trust().admit)
        assert value not in json.dumps(msg)


@pytest.mark.asyncio
async def test_an_unexpected_error_anywhere_in_the_call_is_a_fixed_message_never_its_text(tmp_path, caplog):
    value = canary()
    caplog.set_level(logging.DEBUG)
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env)

        async def broken(qid):
            raise RuntimeError(f"database said {value}")

        notify.secret_question = broken
        reply = await _put(_handler(notify, FakeStore()), Trust(), values={"token": value})
        assert reply["error_code"] == "secret_failed" and reply["message"] == secret_entry.MESSAGES["secret_failed"]
        assert value not in json.dumps(reply) and not any(value in r.getMessage() for r in caplog.records)


class SlowStore(FakeStore):
    """A store whose writes take a while, so two saves for one card overlap."""

    def put(self, name, field_id, value):
        import time
        time.sleep(0.05)
        super().put(name, field_id, value)


@pytest.mark.asyncio
async def test_two_saves_at_once_for_one_card_store_and_answer_exactly_one(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        store = SlowStore()
        entry = _handler(notify, store)
        first = {"user": "someone-1", "password": "example-value-1"}
        second = {"user": "someone-2", "password": "example-value-2"}
        replies = await asyncio.gather(_put(entry, Trust(), values=dict(first)),
                                       _put(entry, Trust(), values=dict(second)))
        kinds = sorted(reply["type"] for reply in replies)
        assert kinds == ["secret.put.error", "secret.put.ok"], replies
        winner = first if replies[0]["type"] == "secret.put.ok" else second
        loser = next(reply for reply in replies if reply["type"] == "secret.put.error")
        assert loser["error_code"] == "secret_question_closed"
        assert len(store.writes) == 2
        assert store.values == {("portal/bids", "user"): winner["user"],
                                ("portal/bids", "password"): winner["password"]}
        assert entry._locks == {}


@pytest.mark.asyncio
async def test_a_failure_on_the_second_field_puts_the_earlier_pair_back(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        store = FakeStore()
        store.values = {("portal/bids", "user"): "someone-old", ("portal/bids", "password"): "example-value-old"}
        store.fail_field = "password"
        reply = await _put(_handler(notify, store), Trust(),
                           values={"user": "someone-new", "password": "example-value-new"})
        assert reply["error_code"] == "secret_write_failed"
        assert store.values == {("portal/bids", "user"): "someone-old",
                                ("portal/bids", "password"): "example-value-old"}
        assert (await notify._db.call("get_agent_question", "q-secret"))["state"] == "open"


@pytest.mark.asyncio
async def test_a_failure_on_the_second_field_with_nothing_saved_before_leaves_nothing(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        store = FakeStore(fail_field="password")
        reply = await _put(_handler(notify, store), Trust(),
                           values={"user": "someone-new", "password": "example-value-new"})
        assert reply["error_code"] == "secret_write_failed"
        assert store.values == {}
        assert store.deletes == [("portal/bids", "user")]


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_read_first_writes_nothing(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        store = FakeStore(fail_read=True)
        reply = await _put(_handler(notify, store), Trust(),
                           values={"user": "someone-new", "password": "example-value-new"})
        assert reply["error_code"] == "secret_write_failed"
        assert not store.writes and store.values == {}


@pytest.mark.asyncio
async def test_a_failed_put_back_is_logged_by_class_only_and_still_answers_nothing(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        store = FakeStore(fail_field="password")

        def broken_delete(name, field_id):
            raise RuntimeError("store said example-value-new")
        store.delete = broken_delete
        reply = await _put(_handler(notify, store), Trust(),
                           values={"user": "someone-new", "password": "example-value-new"})
        assert reply["error_code"] == "secret_write_failed"
        assert (await notify._db.call("get_agent_question", "q-secret"))["state"] == "open"
        logged = " ".join(r.getMessage() for r in caplog.records)
        assert "RuntimeError" in logged and "example-value-new" not in logged


class GatedStore(FakeStore):
    """A store that holds the write of one chosen value until released, then optionally refuses it."""

    def __init__(self, hold_value, refuse=False):
        super().__init__()
        import threading
        self.hold_value, self.refuse = hold_value, refuse
        self.reached, self.release = threading.Event(), threading.Event()

    def put(self, name, field_id, value):
        if value == self.hold_value:
            self.hold_value = None
            self.reached.set()
            self.release.wait(5)
            if self.refuse:
                raise SecretStoreError("the secret store refused the write")
        super().put(name, field_id, value)


async def _reached(store):
    while not store.reached.is_set():
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_two_cards_for_one_name_save_one_after_the_other_and_a_failed_one_leaves_the_other_whole(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login", qid="q-a")
        await _secret(env, "secret-login", qid="q-b")
        store = GatedStore("example-value-a", refuse=True)
        entry = _handler(notify, store)
        first = asyncio.ensure_future(_put(entry, Trust(), qid="q-a",
                                           values={"user": "someone-a", "password": "example-value-a"}))
        await _reached(store)
        second = asyncio.ensure_future(_put(entry, Trust(), qid="q-b",
                                            values={"user": "someone-b", "password": "example-value-b"}))
        await asyncio.sleep(0.2)
        store.release.set()
        a, b = await asyncio.gather(first, second)
        assert a["error_code"] == "secret_write_failed"
        assert b["type"] == "secret.put.ok", b
        assert store.values == {("portal/bids", "user"): "someone-b", ("portal/bids", "password"): "example-value-b"}
        assert entry._locks == {}


@pytest.mark.asyncio
async def test_saves_for_different_names_do_not_wait_for_each_other(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login", qid="q-a")
        await _secret(env, "secret", qid="q-b")
        store = GatedStore("example-value-a")
        entry = _handler(notify, store)
        first = asyncio.ensure_future(_put(entry, Trust(), qid="q-a",
                                           values={"user": "someone-a", "password": "example-value-a"}))
        await _reached(store)
        other = await asyncio.wait_for(_put(entry, Trust(), qid="q-b", values={"token": "example-value-b"}), 2)
        assert other["type"] == "secret.put.ok"
        store.release.set()
        assert (await first)["type"] == "secret.put.ok"


@pytest.mark.asyncio
async def test_a_disconnect_mid_save_keeps_the_name_until_its_write_ends_so_a_retry_never_mixes(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login")
        store = GatedStore("someone-a")
        entry = _handler(notify, store)
        lost = Trust()
        first = asyncio.ensure_future(_put(entry, lost, values={"user": "someone-a", "password": "example-value-a"}))
        await _reached(store)
        lost.held = False  # the operator's socket closes: the server cancels its request
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        retry = asyncio.ensure_future(_put(entry, Trust(), values={"user": "someone-b", "password": "example-value-b"}))
        await asyncio.sleep(0.2)
        assert not retry.done() and store.writes == [], "the retry waits for the write still running"
        store.release.set()
        reply = await retry
        assert reply["type"] == "secret.put.ok", reply
        assert store.values == {("portal/bids", "user"): "someone-b", ("portal/bids", "password"): "example-value-b"}
        assert store.writes[-2:] == [("portal/bids", "user"), ("portal/bids", "password")]
        question = await notify._db.call("get_agent_question", "q-secret")
        assert question["answer"]["text"] == "Saved as portal/bids"
        assert entry._locks == {}


def _route(kind, notify, nid):
    from _shared.question_card import QUESTION_SKIP_TEXT
    if kind == "skip by resolve":
        return notify.notification({"type": "notification.resolve", "request_id": "r-skip", "notification_id": nid,
                                    "custom_text": QUESTION_SKIP_TEXT, "_auth_context": OPERATOR})
    if kind == "decline by prompt.answer":
        return notify.prompt({"type": "prompt.answer", "request_id": "r-decline", "question_id": "q-secret",
                              "selections": ["none"], "_auth_context": OPERATOR})
    return notify.prompt({"type": "prompt.snooze", "request_id": "r-later", "question_id": "q-secret",
                          "until": "2099-01-01T00:00:00Z", "_auth_context": OPERATOR})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["skip by resolve", "decline by prompt.answer", "later by prompt.snooze"])
async def test_a_skip_decline_or_later_sent_during_a_save_waits_for_it_and_never_answers_over_it(tmp_path, kind):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _secret(env, "secret-login")
        store = GatedStore("example-value-a")
        notify._secret_entry = secret_entry.SecretEntry(notify, store=store)
        saving = asyncio.ensure_future(_put(notify.secret_entry, Trust(),
                                            values={"user": "someone-a", "password": "example-value-a"}))
        await _reached(store)
        other = asyncio.ensure_future(_route(kind, notify, nid))
        await asyncio.sleep(0.2)
        assert not other.done(), f"{kind} waits while the save holds the name"
        store.release.set()
        reply = await saving
        assert reply["type"] == "secret.put.ok", reply
        await other
        question = await notify._db.call("get_agent_question", "q-secret")
        assert question["answer"]["text"] == "Saved as portal/bids"
        assert store.values == {("portal/bids", "user"): "someone-a", ("portal/bids", "password"): "example-value-a"}


@pytest.mark.asyncio
async def test_a_decline_sent_with_a_numeric_question_id_during_a_save_waits_for_it(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env, "secret-login", qid="123")
        store = GatedStore("example-value-a")
        notify._secret_entry = secret_entry.SecretEntry(notify, store=store)
        saving = asyncio.ensure_future(_put(notify.secret_entry, Trust(), qid="123",
                                            values={"user": "someone-a", "password": "example-value-a"}))
        await _reached(store)
        other = asyncio.ensure_future(notify.prompt({"type": "prompt.answer", "request_id": "r-decline",
                                                     "question_id": 123, "selections": ["none"],
                                                     "_auth_context": OPERATOR}))
        await asyncio.sleep(0.2)
        assert not other.done(), "a numeric id routes to the same card, so it waits for the same lock"
        store.release.set()
        assert (await saving)["type"] == "secret.put.ok"
        await other
        question = await notify._db.call("get_agent_question", "123")
        assert question["answer"]["text"] == "Saved as portal/bids"


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["prompt.answer", "notification.resolve"])
async def test_an_answer_whose_card_cannot_be_read_first_is_refused_never_sent_unlocked(tmp_path, verb):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _secret(env, "secret-login")
        store = GatedStore("example-value-a")
        notify._secret_entry = secret_entry.SecretEntry(notify, store=store)
        saving = asyncio.ensure_future(_put(notify.secret_entry, Trust(),
                                            values={"user": "someone-a", "password": "example-value-a"}))
        await _reached(store)
        real_call, failed = notify._db.call, []

        async def flaky(name, *args, **kwargs):
            if name in {"get_agent_question", "get_agent_question_for_notification"} and not failed:
                failed.append(name)
                raise RuntimeError("database busy")
            return await real_call(name, *args, **kwargs)
        notify._db.call = flaky
        if verb == "prompt.answer":
            reply = await notify.prompt({"type": "prompt.answer", "request_id": "r", "question_id": "q-secret",
                                         "selections": ["none"], "_auth_context": OPERATOR})
        else:
            reply = await notify.notification({"type": "notification.resolve", "request_id": "r",
                                               "notification_id": nid, "selections": ["none"],
                                               "_auth_context": OPERATOR})
        notify._db.call = real_call
        assert failed, "the first read failed"
        assert reply.get("ok") is not True and reply["type"].endswith(".error"), reply
        store.release.set()
        assert (await saving)["type"] == "secret.put.ok"
        question = await notify._db.call("get_agent_question", "q-secret")
        assert question["answer"]["text"] == "Saved as portal/bids"
