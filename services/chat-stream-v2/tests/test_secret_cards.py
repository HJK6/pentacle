"""Secret question cards at the daemon: the ask, the envelope and the answers.

A secret question is a single choice of one option, the decline, with no `allow_custom`.
The only answers a client may send are the decline and the shared skip text; any other
text is refused without being stored, logged or echoed. The setting that allows the card
is off until the clients are out. `secret.put` has its own file.
"""
from __future__ import annotations

import copy
import json
import logging
import random
import string
from pathlib import Path

import pytest

from _shared.question_card import QUESTION_SKIP_TEXT
from _shared.tests.test_question_card_secret import REFUSALS
from notification_answer_fixture import fixture
from notify import Notify
from test_question_contract_d3 import _FakeSessions
from test_typed_question_cards import OPERATOR, _answer_block, _ask, _asked, _deliver, _field

FIXTURE = Path(__file__).parent / "fixtures" / "secret_card_v1.json"
SEAT_RELAY = {"stream_id": "fixture:v2-test", "token_verified": True}


def _cases() -> dict[str, dict]:
    return {c["id"]: copy.deepcopy(c) for c in json.loads(FIXTURE.read_text())["cards"]}


def canary(length: int = 24) -> str:
    return "".join(random.SystemRandom().choice(string.ascii_letters + string.digits) for _ in range(length))


@pytest.fixture(autouse=True)
def _secret_cards_on(monkeypatch):
    monkeypatch.setenv("PENTACLE_SECRET_CARDS", "1")


async def _secret(env, name="secret", qid="q-secret"):
    return await _asked(env, _cases()[name], qid, typed=True)


async def _resolve(notify, nid, auth=OPERATOR, **fields):
    return await notify.notification({"type": "notification.resolve", "request_id": "r", "notification_id": nid,
                                      "_auth_context": auth, **fields})


async def _answer(notify, qid, auth=OPERATOR, **fields):
    return await notify.prompt({"type": "prompt.answer", "request_id": "r", "question_id": qid,
                                "_auth_context": auth, **fields})


# -- the ask ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_secret_card_is_refused_until_the_setting_is_on(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_SECRET_CARDS")
    async with fixture(tmp_path, host="fixture") as env:
        notify, *_ = env
        row = await env[5].fetch_session("fixture", "v2-test")
        reply = await notify.prompt(_ask(_cases()["secret"], "q-off", producer="fixture:v2-test",
                                         generation=row["session_generation"]))
        assert (reply["type"], reply["error_code"], reply["rule"]) == ("prompt.error", "prompt_invalid", "secret_disabled")
        assert await notify._db.call("get_agent_question", "q-off") is None
        for off in ("", "0", "false", "off", "no"):
            monkeypatch.setenv("PENTACLE_SECRET_CARDS", off)
            reply = await notify.prompt(_ask(_cases()["secret"], "q-off2", producer="fixture:v2-test",
                                             generation=row["session_generation"]))
            assert reply["rule"] == "secret_disabled", off


@pytest.mark.asyncio
@pytest.mark.parametrize("on", ["1", "true", "on", "yes", "TRUE"])
async def test_the_setting_spellings_that_turn_it_on(tmp_path, monkeypatch, on):
    monkeypatch.setenv("PENTACLE_SECRET_CARDS", on)
    async with fixture(tmp_path, host="fixture") as env:
        assert await _secret(env)


@pytest.mark.asyncio
async def test_the_setting_can_be_given_to_the_daemon_as_a_function(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_SECRET_CARDS", raising=False)
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        notify._secret_cards_enabled = lambda: True
        assert await _secret(env)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["secret", "secret-login"])
async def test_a_secret_question_is_a_single_choice_with_no_allow_custom_in_any_form_a_client_reads(tmp_path, name):
    async with fixture(tmp_path, host="fixture") as env:
        notify, _queue, _comms, _provider, _sessions, store = env
        row = await store.fetch_session("fixture", "v2-test")
        reply = await notify.prompt(_ask(_cases()[name], "q-env", producer="fixture:v2-test",
                                         generation=row["session_generation"]))
        assert reply["type"] == "prompt.ask.ok", reply
        nid = reply["question"]["notification_id"]
        served = reply["notification"]["question"]
        assert served["response_mode"] == "single_choice"
        assert served["options"] == [{"label": "I don’t have it", "value": "none"}]
        assert "allow_custom" not in served and "allow_custom" not in reply["question"]["envelope"]
        stored = (await notify._db.call("get_agent_question", "q-env"))["envelope"]
        assert "allow_custom" not in stored
        listed = await notify.notification({"type": "notification.list", "request_id": "l", "_auth_context": OPERATOR})
        assert all("allow_custom" not in n["question"] for n in listed["notifications"] if n.get("question"))
        snapshot = await notify.snapshot_notifications()
        assert snapshot and all("allow_custom" not in n["question"] for n in snapshot if n.get("question"))
        status = await notify.prompt({"type": "prompt.status", "request_id": "s", "question_id": "q-env",
                                      "_auth_context": OPERATOR})
        assert "allow_custom" not in status["question"]["envelope"]
        assert nid


@pytest.mark.asyncio
async def test_other_questions_keep_allow_custom(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify, _q, _c, _p, _s, store = env
        row = await store.fetch_session("fixture", "v2-test")
        case = {"title": "T", "body": "B", "response_mode": "single_choice",
                "options": [{"label": "Yes", "value": "yes"}], "card": None}
        request = _ask(case, "q-plain", typed=False, producer="fixture:v2-test", generation=row["session_generation"])
        reply = await notify.prompt(request)
        assert reply["notification"]["question"]["allow_custom"] is True


@pytest.mark.asyncio
async def test_a_secret_ask_that_names_allow_custom_is_refused(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify, _q, _c, _p, _s, store = env
        row = await store.fetch_session("fixture", "v2-test")
        request = _ask(_cases()["secret"], "q-ac", producer="fixture:v2-test", generation=row["session_generation"])
        request["envelope"]["allow_custom"] = True
        reply = await notify.prompt(request)
        assert reply["rule"] == "secret_allow_custom", reply
        request["envelope"]["allow_custom"] = False
        assert (await notify.prompt(request))["type"] == "prompt.ask.ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(REFUSALS))
async def test_the_daemon_refuses_each_rule_of_the_contract(tmp_path, label):
    case, rule = REFUSALS[label]
    expected = {"no options": "option_min"}.get(label, rule)
    async with fixture(tmp_path, host="fixture") as env:
        notify, _q, _c, _p, _s, store = env
        row = await store.fetch_session("fixture", "v2-test")
        reply = await notify.prompt(_ask(copy.deepcopy(case), "q-bad", producer="fixture:v2-test",
                                         generation=row["session_generation"]))
        assert reply["type"] == "prompt.error" and reply["rule"] == expected, reply
        assert await notify._db.call("get_agent_question", "q-bad") is None


@pytest.mark.asyncio
async def test_the_composite_assistant_cannot_ask_a_secret_card(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify, _q, _c, _p, _s, store = env
        row = await store.fetch_session("fixture", "v2-test")
        generation = row["session_generation"]

        proxied = _ask(_cases()["secret"], "q-proxy", producer="fixture:v2-test", generation=generation)
        proxied["_auth_context"]["assistant_composite_question_proxy"] = True
        proxied["envelope"]["_assistant_composite_question_proxy"] = True
        reply = await notify.prompt(proxied)
        assert reply["rule"] == "secret_asker_refused", reply

        async def binding():
            return {"stream_id": "fixture:v2-test", "generation": generation}

        notify._assistant_stream_id, notify._assistant_binding = "fixture:assistant", binding
        bound = await notify.prompt(_ask(_cases()["secret"], "q-bound", producer="fixture:v2-test", generation=generation))
        assert bound["rule"] == "secret_asker_refused", bound
        assert await notify._db.call("get_agent_question", "q-bound") is None


# -- answers ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [OPERATOR, SEAT_RELAY], ids=["operator", "seat-relay"])
async def test_the_decline_and_the_skip_are_accepted_by_prompt_answer(tmp_path, auth):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        for qid, fields, expect in (("q-d", {"selections": ["none"]}, "answer=none"),
                                    ("q-s", {"text": QUESTION_SKIP_TEXT}, f"custom_text={QUESTION_SKIP_TEXT}")):
            nid = await _secret(env, qid=qid)
            reply = await _answer(notify, qid, auth, **fields)
            assert reply["type"] == "prompt.answer.ok", reply
            assert expect in _answer_block(await _deliver(env, nid))


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [OPERATOR, SEAT_RELAY], ids=["operator", "seat-relay"])
@pytest.mark.parametrize("fields,line", [
    ({"selections": ["none"], "action_kind": "yes_no"}, "answer=none"),
    ({"text": QUESTION_SKIP_TEXT, "action_kind": "resolved"}, f"text={QUESTION_SKIP_TEXT}"),
    ({"custom_text": QUESTION_SKIP_TEXT, "action_kind": "resolved"}, f"custom_text={QUESTION_SKIP_TEXT}"),
])
async def test_the_decline_and_the_skip_are_accepted_by_resolve_as_text_or_custom_text(tmp_path, auth, fields, line):
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        reply = await _resolve(env[0], nid, auth, **fields)
        assert reply["type"] == "notification.resolve.ok", reply
        assert line in _answer_block(await _deliver(env, nid))


def _refused_payloads(value: str) -> dict[str, tuple[str, dict]]:
    return {
        "text only": ("answer", {"text": value}),
        "text with the decline": ("answer", {"selections": ["none"], "text": value}),
        "text beside the skip": ("answer", {"text": QUESTION_SKIP_TEXT + value}),
        "skip text padded": ("answer", {"text": " " + QUESTION_SKIP_TEXT}),
        "skip text with a selection": ("answer", {"selections": ["none"], "text": QUESTION_SKIP_TEXT}),
        "other selection": ("answer", {"selections": [value]}),
        "two selections": ("answer", {"selections": ["none", value]}),
        "empty answer": ("answer", {}),
        "resolve text": ("resolve", {"text": value, "action_kind": "resolved"}),
        "resolve custom_text": ("resolve", {"custom_text": value, "action_kind": "resolved"}),
        "resolve note": ("resolve", {"note": value, "action_kind": "resolved"}),
        "resolve decline with note": ("resolve", {"selections": ["none"], "note": value, "action_kind": "yes_no"}),
        "resolve skip with note": ("resolve", {"custom_text": QUESTION_SKIP_TEXT, "note": value,
                                               "action_kind": "resolved"}),
        "resolve skip in both": ("resolve", {"text": QUESTION_SKIP_TEXT, "custom_text": value,
                                             "action_kind": "resolved"}),
        "resolve decline with text": ("resolve", {"selections": ["none"], "text": value, "action_kind": "yes_no"}),
        "resolve action_kind": ("resolve", {"selections": ["none"], "action_kind": value}),
        "resolve action_id": ("resolve", {"selections": ["none"], "action_id": value, "action_kind": "yes_no"}),
        "resolve number text": ("resolve", {"text": 12345, "action_kind": "resolved"}),
        "resolve list text": ("resolve", {"text": [value], "action_kind": "resolved"}),
        "resolve object text": ("resolve", {"text": {"k": value}, "action_kind": "resolved"}),
        "resolve object note": ("resolve", {"selections": ["none"], "note": {"k": value}, "action_kind": "yes_no"}),
        "resolve other selection": ("resolve", {"selections": [value], "action_kind": "yes_no"}),
        "resolve empty": ("resolve", {"action_kind": "resolved"}),
    }


def _everything_the_daemon_wrote(tmp_path) -> bytes:
    blob = b""
    for path in Path(tmp_path).rglob("*"):
        if path.is_file():
            blob += path.read_bytes()
    return blob


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(_refused_payloads("x")))
async def test_any_other_answer_is_refused_and_found_nowhere(tmp_path, caplog, label):
    value = canary()
    kind, fields = _refused_payloads(value)[label]
    caplog.set_level(logging.DEBUG)
    frames: list[dict] = []
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]

        async def capture(frame):
            frames.append(frame)

        notify._broadcast = capture
        nid = await _secret(env)
        frames.clear()
        for auth in (OPERATOR, SEAT_RELAY):
            if kind == "answer":
                reply = await _answer(notify, "q-secret", auth, **fields)
            else:
                reply = await _resolve(notify, nid, auth, **fields)
            assert reply["error_code"] == "secret_text_refused", reply
            assert "message" in reply and value not in json.dumps(reply)
        question = await notify._db.call("get_agent_question", "q-secret")
        assert question["state"] == "open" and question["answer"] is None
        assert not frames
        assert value not in json.dumps(question) and value not in json.dumps(frames)
        assert not any(value in record.getMessage() or value in str(record.__dict__) for record in caplog.records)
    assert value.encode() not in _everything_the_daemon_wrote(tmp_path)


@pytest.mark.asyncio
async def test_an_unauthorised_caller_is_still_unauthorised_not_told_about_the_text_rule(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        reply = await _resolve(env[0], nid, {"stream_id": "x:y"}, text=canary(), action_kind="resolved")
        assert reply["error_code"] == "question_unauthorized"


@pytest.mark.asyncio
async def test_a_voice_answer_cannot_carry_text_to_a_secret_card(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _secret(env)
        question = await notify._db.call("get_agent_question", "q-secret")
        value = canary()
        failed, _q, _c, _already = await notify._apply_answer(
            question, {"text": value}, "r", {"by": "voice", "actor_class": "front_desk_voice_answer"},
            notify._voice_error)
        assert failed["error_code"] == "secret_text_refused" and value not in json.dumps(failed)


@pytest.mark.asyncio
async def test_the_rejection_log_never_quotes_an_action_kind_it_does_not_know(tmp_path, caplog):
    value = canary()
    caplog.set_level(logging.DEBUG)
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _secret(env)
        await _resolve(notify, nid, selections=["none"], action_kind=value)
        await _resolve(notify, nid, action_kind=value, action_id=value)
        Notify._log_notification_rejection("notification.resolve", {"error_code": "notification_invalid"},
                                           {"action_kind": value, "type": "notification.resolve"})
    assert not any(value in record.getMessage() for record in caplog.records)


# -- repair 1: M5 (prompt.answer takes the skip as custom_text) and M6 (the store's own check) ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [OPERATOR, SEAT_RELAY], ids=["operator", "seat-relay"])
async def test_prompt_answer_takes_the_skip_as_custom_text_on_a_secret_question(tmp_path, auth):
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        reply = await _answer(env[0], "q-secret", auth, custom_text=QUESTION_SKIP_TEXT)
        assert reply["type"] == "prompt.answer.ok", reply
        assert f"custom_text={QUESTION_SKIP_TEXT}" in _answer_block(await _deliver(env, nid))


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    lambda v: {"custom_text": v},
    lambda v: {"custom_text": QUESTION_SKIP_TEXT + v},
    lambda v: {"custom_text": QUESTION_SKIP_TEXT, "text": v},
    lambda v: {"custom_text": QUESTION_SKIP_TEXT, "note": v},
    lambda v: {"custom_text": QUESTION_SKIP_TEXT, "selections": ["none"]},
    lambda v: {"custom_text": [v]},
], ids=["other", "skip-plus", "with-text", "with-note", "with-selection", "list"])
async def test_every_other_custom_text_on_prompt_answer_stays_refused(tmp_path, caplog, fields):
    value = canary()
    caplog.set_level(logging.DEBUG)
    async with fixture(tmp_path, host="fixture") as env:
        await _secret(env)
        reply = await _answer(env[0], "q-secret", OPERATOR, **fields(value))
        assert reply["type"] == "prompt.error" and value not in json.dumps(reply), reply
        question = await env[0]._db.call("get_agent_question", "q-secret")
        assert question["state"] == "open" and question["answer"] is None
    assert not any(value in r.getMessage() for r in caplog.records)
    assert value.encode() not in _everything_the_daemon_wrote(tmp_path)


@pytest.mark.asyncio
async def test_custom_text_on_prompt_answer_is_still_refused_for_an_ordinary_question(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify, _q, _c, _p, _s, store = env
        row = await store.fetch_session("fixture", "v2-test")
        case = {"title": "T", "body": "B", "response_mode": "single_choice",
                "options": [{"label": "Yes", "value": "yes"}], "card": None}
        await notify.prompt(_ask(case, "q-plain", typed=False, producer="fixture:v2-test",
                                 generation=row["session_generation"]))
        reply = await _answer(notify, "q-plain", OPERATOR, custom_text=QUESTION_SKIP_TEXT)
        assert reply["error_code"] == "prompt_invalid"


async def _store_resolve(notify, nid, **fields):
    from _shared.notifications_store import InvalidNotification  # noqa: F401
    provenance = {"by": "operator", "actor_class": "direct_operator", "actor_verified": True}
    return await notify._db.call("resolve_notification", nid, action_kind="resolved", by="operator",
                                 actor_provenance=provenance, **fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    lambda v: {"selections": [], "text": v},
    lambda v: {"selections": [], "text": "Saved as " + v},
    lambda v: {"selections": [], "text": "Saved as cloudflare/api-token " + v},
    lambda v: {"selections": [], "text": "Saved as Bad Name"},
    lambda v: {"selections": [], "text": "Saved as a/b/c/d/e"},
    lambda v: {"selections": [], "text": "saved as cloudflare/api-token"},
    lambda v: {"selections": [], "text": QUESTION_SKIP_TEXT + v},
    lambda v: {"custom_text": v},
    lambda v: {"custom_text": "Saved as cloudflare/api-token"},
    lambda v: {"selections": [], "text": "Saved as a/b-c/d/e0"},
], ids=["text", "saved-as-junk", "saved-as-tail", "saved-as-space", "saved-as-five-parts", "lower-case",
        "skip-plus", "custom-other", "custom-saved-as", "saved-as-another-name"])
async def test_the_store_itself_refuses_any_text_on_a_secret_question_but_the_skip_and_saved_as(tmp_path, fields):
    from _shared.notifications_store import InvalidNotification
    value = canary()
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        with pytest.raises(InvalidNotification) as raised:
            await _store_resolve(env[0], nid, **fields(value))
        assert value not in str(raised.value)
        assert (await env[0]._db.call("get_agent_question", "q-secret"))["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"selections": [], "text": "Saved as cloudflare/api-token"},
    {"selections": [], "text": QUESTION_SKIP_TEXT},
    {"custom_text": QUESTION_SKIP_TEXT},
])
async def test_the_store_takes_the_skip_and_the_daemons_own_saved_as(tmp_path, fields):
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        record = await _store_resolve(env[0], nid, **fields)
        assert record["state"] == "resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Saved as cloudflare/api-token", QUESTION_SKIP_TEXT])
async def test_the_store_keeps_no_extra_keys_on_a_secret_answer(tmp_path, text):
    value = canary()
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        answer = {"text": text, "selections": [], "by": "operator", "at": "2026-12-16T00:00:00Z",
                  "extra": value, "answer_text": value, "spawn": {"k": value}}
        await env[0]._db.call("answer_agent_question_for_notification", nid, answer)
        stored = (await env[0]._db.call("get_agent_question", "q-secret"))["answer"]
        kept = {key: item for key, item in stored.items() if not key.startswith("actor_")}  # added on read
        assert kept == {"text": text, "selections": [], "note": None, "by": "operator", "at": stored["at"]}
        assert value not in json.dumps(stored)


@pytest.mark.asyncio
async def test_a_stored_secret_card_that_no_longer_validates_is_never_served_as_a_plain_question(tmp_path, monkeypatch):
    import notify as notify_module
    from _shared.question_card import CardFormatError

    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _secret(env)
        await _asked(env, _cases()["secret-login"], "q-login", typed=True)

        def refuse(card, **_kwargs):  # the checker now refuses what was stored before it tightened
            raise CardFormatError(field="card.secret.fields[0].id", rule="secret_field_id", message="refused")
        monkeypatch.setattr(notify_module, "validate_question_card", refuse)
        listed = await notify.notification({"type": "notification.list", "request_id": "l", "_auth_context": OPERATOR})
        snapshot = await notify.snapshot_notifications()
        for records in (listed["notifications"], snapshot):
            mine = [record for record in records if record.get("notification_id") == nid]
            assert mine and all("question" not in record for record in mine), mine
            assert not any((record.get("question") or {}).get("question_id") in {"q-secret", "q-login"}
                           for record in records)
        assert (await notify._db.call("get_agent_question", "q-secret"))["state"] == "open"


@pytest.mark.asyncio
async def test_the_open_question_list_withholds_a_stored_secret_card_that_no_longer_validates_but_its_asker_sees_it(
        tmp_path, monkeypatch):
    import notify as notify_module
    from _shared.question_card import CardFormatError

    async with fixture(tmp_path, host="fixture") as env:
        notify, store = env[0], env[5]
        await _secret(env)
        await _asked(env, _cases()["secret-login"], "q-login", typed=True)
        await _asked(env, _cases()["secret"], "q-again", typed=True)

        def refuse(card, **_kwargs):
            if card["secret"]["name"] == "portal/bids":
                return None
            raise CardFormatError(field="card.secret.fields[0].id", rule="secret_field_id", message="refused")
        monkeypatch.setattr(notify_module, "validate_question_card", refuse)
        listed = await notify.prompt({"type": "prompt.list", "request_id": "l", "open": True, "_auth_context": OPERATOR})
        ids = {question["question_id"] for question in listed["questions"]}
        assert "q-login" in ids, "a card that still validates is listed"
        assert not ids & {"q-secret", "q-again"}, ids
        row = await store.fetch_session("fixture", "v2-test")
        asker = {**SEAT_RELAY, "session_generation": row["session_generation"]}
        own = await notify.prompt({"type": "prompt.list", "request_id": "l2", "open": True,
                                   "producer_stream_id": "fixture:v2-test", "_auth_context": asker})
        assert {"q-secret", "q-again"} <= {question["question_id"] for question in own["questions"]}
        cancelled = await notify.prompt({"type": "prompt.cancel", "request_id": "c", "question_id": "q-secret",
                                         "_auth_context": asker})
        assert cancelled.get("ok") is True, cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["decline", "skip as custom_text"])
async def test_the_store_keeps_only_the_canonical_decline_or_skip_and_no_extra_key(tmp_path, shape):
    value = canary()
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        content = {"selections": ["none"]} if shape == "decline" else {"custom_text": QUESTION_SKIP_TEXT}
        answer = {**content, "by": "operator", "at": "2026-12-16T00:00:00Z", "extra": value, "label": "x",
                  "source": {"message_id": "m-1"}, "answer_text": value, "spawn": {"k": value}}
        await env[0]._db.call("answer_agent_question_for_notification", nid, answer)
        stored = (await env[0]._db.call("get_agent_question", "q-secret"))["answer"]
        kept = {key: item for key, item in stored.items() if not key.startswith("actor_")}  # added on read
        assert value not in json.dumps(stored)
        expected_content = ({"selections": ["none"], "note": None, "choice": True,
                             "value": {"schema_version": 1, "question_id": "q-secret", "answer": "none"}}
                            if shape == "decline" else
                            {"selections": [], "note": None, "custom_text": QUESTION_SKIP_TEXT})
        assert kept == {"by": "operator", "at": stored["at"], "label": "x", "source": {"message_id": "m-1"},
                        **expected_content}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    {"selections": ["none"], "note": "example-value-1"},
    {"custom_text": QUESTION_SKIP_TEXT, "note": "example-value-1"},
    {"selections": ["none"], "custom_text": QUESTION_SKIP_TEXT},
    {"selections": ["none"], "value": {"answer": "none", "extra": "example-value-1"}},
], ids=["decline with a note", "skip with a note", "decline and skip", "decline with a value carrying more"])
async def test_the_store_refuses_a_decline_or_skip_that_carries_anything_else(tmp_path, answer):
    from _shared.notifications_store import InvalidNotification
    async with fixture(tmp_path, host="fixture") as env:
        nid = await _secret(env)
        with pytest.raises(InvalidNotification):
            await env[0]._db.call("answer_agent_question_for_notification", nid, dict(answer))
        assert (await env[0]._db.call("get_agent_question", "q-secret"))["state"] == "open"
