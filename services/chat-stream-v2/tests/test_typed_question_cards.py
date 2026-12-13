"""Typed question cards at the daemon: admission, storage, delivery, answers.

The shared validator has its own refusal tests; this file proves the daemon applies
them, keeps the card and option extras through the store, serves them to clients with
the one computed key, and leaves every answer exactly as it was.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from _shared.tests.test_question_card import REFUSALS
from assistant_lane_rulings import _question_digest
from notification_answer_fixture import fixture
from notify import Notify, QuestionFormatError
from test_question_contract_d3 import _FakeSessions, _actions

FIXTURE = Path(__file__).parent / "fixtures" / "typed_cards_v1.json"
OPERATOR = {"operator_authenticated": True}
LEAD = "fixture:v2-lead"
BLOB_SHA = "b" * 64
EXTRAS = ("group", "chip", "entry", "image")


@pytest.fixture(autouse=True)
def _isolated_design_library(tmp_path, monkeypatch):
    """The host's real Design library must never decide a test's `design.current`."""
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "no-library"))


def _cases() -> dict[str, dict]:
    return {c["id"]: copy.deepcopy(c) for c in json.loads(FIXTURE.read_text())["cards"]}


def _seeded(case: dict, sha: str = BLOB_SHA) -> dict:
    """The fixture's placeholder blobs, replaced by one the harness 'uploaded'."""
    case = copy.deepcopy(case)

    def swap(node):
        if isinstance(node, dict):
            if set(node) == {"sha", "mime", "bytes"}:
                node["sha"] = sha
            for value in node.values():
                swap(value)
        elif isinstance(node, list):
            for value in node:
                swap(value)
    swap(case["card"])
    swap(case["options"])
    return case


def _ask(case: dict, qid: str, *, typed: bool = True, producer: str = LEAD, generation: str | None = None) -> dict:
    options = case["options"]
    plain = [{k: v for k, v in o.items() if k not in EXTRAS} for o in options]
    envelope = {
        "schema_version": 1, "question_id": qid, "title": case["title"], "body": case["body"],
        "dedup_key": f"dk-{qid}", "producer_stream_id": producer,
        "response_mode": case["response_mode"], "options": options if typed else plain,
    }
    if typed:
        envelope["card"] = case["card"]
    auth = {"stream_id": producer, "token_verified": True}
    if generation:
        auth["session_generation"] = generation
    return {"type": "prompt.ask", "request_id": f"r-{qid}", "from_stream_id": producer,
            "_auth_context": auth, "envelope": envelope, "actions": _actions(qid, plain)}


def _notify(tmp_path, *, blobs=None, **kw) -> Notify:
    sessions = _FakeSessions({LEAD: {"visibility": "visible", "status": "open", "session_generation": "g1"}})
    check = (lambda blob: asyncio.sleep(0, result=None)) if blobs is None else blobs
    return Notify(str(tmp_path / "notifications.db"), sessions=sessions, blob_check=check, **kw)


def _validate(notify, case):
    request = _ask(case, "q-validate")
    return notify._validate_prompt_envelope_and_actions(request["envelope"], request["actions"])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_cases()))
async def test_every_fixture_card_is_admitted_stored_and_served_equal(tmp_path, name):
    case = _seeded(_cases()[name])
    notify = _notify(tmp_path)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(case, f"q-{name}"))
        assert reply["type"] == "prompt.ask.ok", reply
        stored = (await notify._db.call("get_agent_question", f"q-{name}"))["envelope"]
        assert stored["card"] == case["card"]
        assert stored["options"] == case["options"]
        served = reply["notification"]["question"]
        expected = copy.deepcopy(case["card"])
        if name == "review":
            assert served["card"]["design"].pop("current") is None
        assert served["card"] == expected
        assert served["options"] == case["options"]
        listed = await notify.notification({"type": "notification.list", "request_id": "l",
                                            "_auth_context": OPERATOR})
        row = next(n for n in listed["notifications"] if n["question"]["question_id"] == f"q-{name}")
        assert row["question"]["card"].get("design", {}).pop("current", None) is None
        assert row["question"]["card"] == expected
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_an_envelope_without_card_is_unchanged(tmp_path):
    case = _seeded(_cases()["spend"])
    notify = _notify(tmp_path)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(case, "q-plain", typed=False))
        assert reply["type"] == "prompt.ask.ok"
        stored = (await notify._db.call("get_agent_question", "q-plain"))["envelope"]
        assert "card" not in stored
        assert "card" not in reply["notification"]["question"]
        assert reply["notification"]["question"]["options"] == case["options"]
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_option_extras_without_a_card_are_dropped_as_before(tmp_path):
    case = _seeded(_cases()["permission"])
    request = _ask(case, "q-extras-only", typed=False)
    request["envelope"]["options"] = case["options"]
    notify = _notify(tmp_path)
    await notify.start()
    try:
        assert (await notify.prompt(request))["type"] == "prompt.ask.ok"
        stored = (await notify._db.call("get_agent_question", "q-extras-only"))["envelope"]
        assert all(not (set(o) & set(EXTRAS)) for o in stored["options"])
    finally:
        await notify.stop()


EXISTING_RULE_FIRST = {"input kind with options", "input kind not free_text", "free_text on a decision"}


@pytest.mark.parametrize("label", list(REFUSALS))
def test_the_daemon_applies_every_contract_refusal(tmp_path, label):
    build, rule = REFUSALS[label]
    case = build()
    notify = _notify(tmp_path)
    if label in EXISTING_RULE_FIRST:
        # The daemon's older mode and option-count checks refuse these before the card is read.
        with pytest.raises((QuestionFormatError, ValueError)):
            _validate(notify, case)
        return
    with pytest.raises(QuestionFormatError) as raised:
        _validate(notify, case)
    assert raised.value.rule == rule, str(raised.value)


@pytest.mark.asyncio
async def test_refusal_is_a_prompt_invalid_reply_with_field_and_rule(tmp_path):
    case = _seeded(_cases()["spend"])
    case["card"]["blocks"][0]["value"] = "x" * 25
    notify = _notify(tmp_path)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(case, "q-too-long"))
        assert reply["error_code"] == "prompt_invalid"
        assert (reply["field"], reply["rule"]) == ("card.blocks[0].value", "card_text_cap")
        assert await notify._db.call("get_agent_question", "q-too-long") is None
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_a_replay_with_a_changed_card_conflicts_and_an_identical_one_does_not(tmp_path):
    case = _seeded(_cases()["spend"])
    notify = _notify(tmp_path)
    await notify.start()
    try:
        assert (await notify.prompt(_ask(case, "q-replay")))["type"] == "prompt.ask.ok"
        assert (await notify.prompt(_ask(case, "q-replay")))["type"] == "prompt.ask.ok"
        changed = copy.deepcopy(case)
        changed["card"]["blocks"][0]["caption"] = "a different caption"
        assert (await notify.prompt(_ask(changed, "q-replay")))["error_code"] == "prompt_question_replay_conflict"
        dropped = copy.deepcopy(case)
        del dropped["card"]["recommended"]
        assert (await notify.prompt(_ask(dropped, "q-replay")))["error_code"] == "prompt_question_replay_conflict"
        untyped = _ask(case, "q-replay", typed=False)
        assert (await notify.prompt(untyped))["error_code"] == "prompt_question_replay_conflict"
    finally:
        await notify.stop()


def test_a_held_question_digest_covers_the_card_and_legacy_digests_are_unchanged():
    case = _seeded(_cases()["spend"])
    request = _ask(case, "q-digest")
    intent = {"envelope": request["envelope"], "actions": request["actions"], "severity": "info"}
    changed = copy.deepcopy(intent)
    changed["envelope"]["card"]["blocks"][0]["caption"] = "other"
    assert _question_digest(intent) != _question_digest(changed)
    plain = _ask(case, "q-digest", typed=False)
    legacy = {"envelope": plain["envelope"], "actions": plain["actions"], "severity": "info"}
    material = Notify._prompt_notice_material(legacy["envelope"], legacy["actions"])
    assert "card" not in material["envelope"]


@pytest.mark.asyncio
async def test_a_card_naming_a_missing_blob_is_refused(tmp_path):
    case = _seeded(_cases()["routine"])
    seen = []

    async def present(blob):
        seen.append(blob["sha"])
        return "missing"

    notify = _notify(tmp_path, blobs=present)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(case, "q-missing-blob"))
        assert reply["error_code"] == "prompt_invalid"
        assert reply["rule"] == "card_blob_missing"
        assert seen == [BLOB_SHA]
        assert await notify._db.call("get_agent_question", "q-missing-blob") is None
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_a_review_card_names_every_screen_blob_once_each(tmp_path):
    case = _seeded(_cases()["review"])
    for index, screen in enumerate(case["card"]["design"]["screens"]):
        screen["blob"]["sha"] = f"{index:064x}"
    asked = []

    async def present(blob):
        asked.append(blob["sha"])
        return None

    notify = _notify(tmp_path, blobs=present)
    await notify.start()
    try:
        assert (await notify.prompt(_ask(case, "q-screens")))["type"] == "prompt.ask.ok"
        assert sorted(asked) == sorted(f"{i:064x}" for i in range(len(case["card"]["design"]["screens"])))
    finally:
        await notify.stop()


def _library(root: Path, project: str, revision: str | None) -> None:
    folder = root / "projects" / project
    folder.mkdir(parents=True, exist_ok=True)
    if revision is not None:
        (folder / "current.json").write_text(json.dumps(
            {"schema": "design-current.v1", "project_id": project, "revision_id": revision}))


@pytest.mark.asyncio
async def test_design_current_is_computed_on_delivery_and_never_stored(tmp_path, monkeypatch):
    case = _seeded(_cases()["review"])
    design = case["card"]["design"]
    root = tmp_path / "library"
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(root))
    notify = _notify(tmp_path)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(case, "q-current"))
        assert reply["notification"]["question"]["card"]["design"]["current"] is None  # no library

        async def served():
            record = await notify._db.call("get_notification", reply["question"]["notification_id"])
            return (await notify._serialize(record))["question"]["card"]["design"]["current"]

        _library(root, design["project_id"], design["revision_id"])
        assert await served() is True
        _library(root, design["project_id"], "f" * 64)
        assert await served() is False
        (root / "projects" / design["project_id"] / "current.json").write_text("{not json")
        assert await served() is None
        _library(root, "another-project", design["revision_id"])
        (root / "projects" / design["project_id"] / "current.json").unlink()
        assert await served() is None
        stored = (await notify._db.call("get_agent_question", "q-current"))["envelope"]
        assert "current" not in stored["card"]["design"]
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_design_current_is_the_only_added_key(tmp_path, monkeypatch):
    case = _seeded(_cases()["review"])
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "missing"))
    notify = _notify(tmp_path)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(case, "q-only-key"))
        served = copy.deepcopy(reply["notification"]["question"]["card"])
        del served["design"]["current"]
        assert served == case["card"]
    finally:
        await notify.stop()


# -- answers --------------------------------------------------------------------


def _answer_block(paste: str) -> list[str]:
    lines = paste.split("\n")
    start = lines.index("[notification.answer]")
    return lines[start:]


def _normalised(paste: str) -> list[str]:
    return [re.sub(r"notification_id=\S+", "notification_id=N", line) for line in _answer_block(paste)]


def _field(lines: list[str], key: str):
    for line in lines:
        if line.startswith(key + "_json="):
            return json.loads(line.split("=", 1)[1])
        if line.startswith(key + "="):
            return line.split("=", 1)[1]
    return None


async def _asked(env, case, qid, *, typed):
    notify, queue, comms, provider, sessions, store = env
    row = await store.fetch_session("fixture", "v2-test")
    request = _ask(case, qid, typed=typed, producer="fixture:v2-test", generation=row["session_generation"])
    reply = await notify.prompt(request)
    assert reply["type"] == "prompt.ask.ok", reply
    return reply["question"]["notification_id"]


async def _deliver(env, nid):
    notify, queue, comms, provider, sessions, store = env
    before = len(provider.pastes)
    await queue.drain_once(kinds=["notification_answer"], force=True)
    assert len(provider.pastes) == before + 1, provider.pastes
    return provider.pastes[-1]


NATURAL = {  # the answer an operator naturally gives each card
    "spend": {"selections": ["approve"]},
    "send": {"selections": ["full"]},
    "limit": {"selections": ["other_cap"], "text": "85%"},
    "permission": {"selections": ["read_once"]},
    "routine": {"selections": ["start"]},
    "decision": {"selections": ["auto"]},
    "decision-pictures": {"selections": ["steps_bars"]},
    "action": {"selections": ["done"]},
    "action-code": {"selections": ["no_code"], "text": "ignored note"},
    "input": {"text": "8 mm"},
    "check": {"selections": ["unsure"]},
    "review": {"selections": ["approve"], "text": "Looks right, ship it."},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["prompt.answer", "notification.resolve"])
@pytest.mark.parametrize("name", list(NATURAL))
async def test_a_typed_card_answers_to_the_same_lines_as_an_untyped_one(tmp_path, name, path):
    case = _seeded(_cases()[name])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        lines = {}
        for typed in (True, False):
            qid = f"q-{name}-{'typed' if typed else 'plain'}"
            nid = await _asked(env, case, qid, typed=typed)
            answer = NATURAL[name]
            if path == "prompt.answer":
                reply = await notify.prompt({"type": "prompt.answer", "request_id": "a", "question_id": qid,
                                             "_auth_context": OPERATOR, **answer})
                assert reply["type"] == "prompt.answer.ok", reply
            else:
                # The web card sends a choice answer's note as custom_text.
                web = {("custom_text" if k == "text" and "selections" in answer else k): v for k, v in answer.items()}
                body = {"type": "notification.resolve", "request_id": "a", "notification_id": nid,
                        "_auth_context": OPERATOR, **web}
                body["action_kind"] = "yes_no" if answer.get("selections") and "text" not in answer else "resolved"
                reply = await notify.notification(body)
                assert reply["type"] == "notification.resolve.ok", reply
            lines[typed] = _normalised(await _deliver(env, nid))
        assert lines[True] == lines[False]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,answer,key", [
    ("input", {"text": "8 mm\nthe nut is a loose fit"}, "text"),
    ("limit", {"selections": ["other_cap"], "text": "85%\nonly until Wednesday"}, "custom_text"),
    ("limit", {"selections": ["other_cap"]}, None),
    ("limit", {"selections": ["other_cap"], "text": "about eighty-five"}, "custom_text"),
    ("spend", {"selections": ["approve"], "text": "go ahead\nbut tell me the receipt"}, "custom_text"),
])
async def test_value_note_and_entry_reach_the_asking_agent_exactly_as_sent(tmp_path, name, answer, key):
    case = _seeded(_cases()[name])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        qid = f"q-exact-{name}-{abs(hash(json.dumps(answer, sort_keys=True))) % 10000}"
        nid = await _asked(env, case, qid, typed=True)
        reply = await notify.prompt({"type": "prompt.answer", "request_id": "a", "question_id": qid,
                                     "_auth_context": OPERATOR, **answer})
        assert reply["type"] == "prompt.answer.ok", reply
        stored = (await notify._db.call("get_agent_question", qid))["answer"]
        lines = _answer_block(await _deliver(env, nid))
        if "selections" in answer:
            assert stored["selections"] == answer["selections"]
            assert _field(lines, "answer") == ", ".join(answer["selections"])
        if key is None:
            assert _field(lines, "text") is None and _field(lines, "custom_text") is None
        else:
            assert _field(lines, key) == answer["text"]
            assert any(line.startswith(f"{key}=") or line.startswith(f"{key}_json=") for line in lines)
            if "\n" in answer["text"]:
                assert any(line.startswith(f"{key}_json=") for line in lines)


@pytest.mark.asyncio
async def test_a_free_text_answer_with_a_note_decodes_on_the_text_json_path(tmp_path):
    case = _seeded(_cases()["input"])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _asked(env, case, "q-text-json", typed=True)
        text = "8 mm\nmeasured with calipers"
        await notify.prompt({"type": "prompt.answer", "request_id": "a", "question_id": "q-text-json",
                             "text": text, "_auth_context": OPERATOR})
        paste = await _deliver(env, nid)
        assert json.dumps(text, ensure_ascii=False) in paste
        assert _field(_answer_block(paste), "text") == text


@pytest.mark.asyncio
async def test_a_choice_answer_with_a_note_decodes_on_the_custom_text_json_path(tmp_path):
    case = _seeded(_cases()["limit"])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _asked(env, case, "q-custom-json", typed=True)
        text = "85%\nuntil Wednesday"
        await notify.prompt({"type": "prompt.answer", "request_id": "a", "question_id": "q-custom-json",
                             "selections": ["other_cap"], "text": text, "_auth_context": OPERATOR})
        paste = await _deliver(env, nid)
        assert "custom_text_json=" in paste
        assert _field(_answer_block(paste), "custom_text") == text
        assert _field(_answer_block(paste), "answer") == "other_cap"


# -- snooze notice ---------------------------------------------------------------

FUTURE = "2040-01-01T00:00:00Z"
LATER = "2040-01-02T00:00:00Z"


def _snooze(qid, until, auth=None):
    return {"type": "prompt.snooze", "request_id": f"s-{until}", "question_id": qid, "until": until,
            "_auth_context": auth or OPERATOR}


async def _snoozed_notices(env):
    notify, queue, comms, provider, sessions, store = env
    await queue.drain_once(kinds=["notification_snoozed"], force=True)
    return [p for p in provider.pastes if "[notification.snoozed]" in p]


@pytest.mark.asyncio
async def test_a_first_snooze_and_a_reschedule_each_tell_the_asking_seat_once(tmp_path):
    case = _seeded(_cases()["spend"])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _asked(env, case, "q-snooze", typed=True)
        assert (await notify.prompt(_snooze("q-snooze", FUTURE)))["type"] == "prompt.snooze.ok"
        notices = await _snoozed_notices(env)
        assert len(notices) == 1
        assert f"notification_id={nid}" in notices[0]
        assert f"until={FUTURE}" in notices[0]
        assert "by=operator" in notices[0]
        # An identical retry queues nothing.
        assert (await notify.prompt(_snooze("q-snooze", FUTURE)))["type"] == "prompt.snooze.ok"
        assert len(await _snoozed_notices(env)) == 1
        # A reschedule tells once more.
        assert (await notify.prompt(_snooze("q-snooze", LATER)))["type"] == "prompt.snooze.ok"
        notices = await _snoozed_notices(env)
        assert len(notices) == 2 and f"until={LATER}" in notices[1]
        # A clear queues nothing.
        assert (await notify.prompt(_snooze("q-snooze", None)))["type"] == "prompt.snooze.ok"
        assert len(await _snoozed_notices(env)) == 2


@pytest.mark.asyncio
async def test_a_snooze_by_the_front_desk_names_that_seat(tmp_path):
    case = _seeded(_cases()["spend"])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        nid = await _asked(env, case, "q-fd-snooze", typed=True)
        desk = "fixture:v2-desk"
        await env[4].open("fixture", "v2-desk", provider="codex", visibility="hidden")
        generation = (await env[5].fetch_session("fixture", "v2-desk"))["session_generation"]

        async def binding():
            return {"stream_id": desk, "generation": generation}
        notify._assistant_binding = binding
        reply = await notify.prompt(_snooze("q-fd-snooze", FUTURE,
                                            {"stream_id": desk, "token_verified": True,
                                             "session_generation": generation}))
        assert reply["type"] == "prompt.snooze.ok", reply
        notices = await _snoozed_notices(env)
        assert len(notices) == 1 and f"by=agent_relay:{desk}" in notices[0]


# -- hello snapshot and blob reads --------------------------------------------------


@pytest.mark.asyncio
async def test_the_hello_snapshot_carries_the_card(tmp_path):
    case = _seeded(_cases()["limit"])
    notify = _notify(tmp_path)
    await notify.start()
    try:
        assert (await notify.prompt(_ask(case, "q-hello")))["type"] == "prompt.ask.ok"
        for summary in (False, True):
            snapshot = await notify.snapshot_notifications(summary=summary)
            served = next(n for n in snapshot if n["question"]["question_id"] == "q-hello")["question"]
            assert served["card"] == case["card"]
            assert served["options"] == case["options"]
    finally:
        await notify.stop()


PNG = b"\x89PNG\r\n\x1a\n" + b"typed-card-test"


def test_question_blobs_are_readable_by_the_operator_and_not_by_an_unrelated_scoped_credential(tmp_path):
    import base64
    from _shared import operator_auth
    from test_managed_attachment_fetch_scope import fetch, scoped_peer
    from test_managed_attachment_publish import publication_fixture, ASSISTANT
    from test_managed_attachment_upload import upload
    from test_scoped_credential import Peer

    async def run():
        async with publication_fixture(tmp_path) as (blobs, store, server, msg):
            server.handlers.update(blobs.wire_handlers())
            registry = operator_auth.OperatorCredentialRegistry(tmp_path / "registry.json")
            server.operator_credential_registry = registry
            uploaded = await upload(blobs, PNG, rid="card-blob", purpose="generic", filename=None)
            sha = uploaded["blob_sha"]
            claim = {"sha": sha, "mime": "image/png", "bytes": len(PNG)}
            assert await blobs.check_blob(claim) is None
            assert await blobs.check_blob({**claim, "bytes": len(PNG) + 1}) == "mismatch"
            assert await blobs.check_blob({**claim, "mime": "image/jpeg"}) == "mismatch"
            assert await blobs.check_blob({**claim, "sha": "c" * 64}) == "missing"
            assert await blobs.check_blob({**claim, "sha": "not-a-sha"}) == "missing"
            credential, _ = registry.issue("pentacle-mobile", label="phone")
            phone = Peer()
            server._connection_trust[phone] = operator_auth.ConnectionTrust(
                transport="v2", credential_id=credential, client_kind="pentacle-mobile", operator_trusted=True)
            frames = await fetch(server, phone, sha)
            assert base64.b64decode(frames[0]["content_b64"]) == PNG
            stranger, _ = scoped_peer(server, registry, "fixture-other:assistant")
            assert (await fetch(server, stranger, sha))[0]["error_code"] == "blob_forbidden"
            own, _ = scoped_peer(server, registry, ASSISTANT)
            assert (await fetch(server, own, sha))[0]["error_code"] == "blob_forbidden"
    asyncio.run(run())


@pytest.mark.asyncio
async def test_two_simultaneous_identical_snoozes_tell_the_asking_seat_once(tmp_path):
    case = _seeded(_cases()["spend"])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _asked(env, case, "q-double-snooze", typed=True)
        replies = await asyncio.gather(*(notify.prompt(_snooze("q-double-snooze", FUTURE)) for _ in range(2)))
        assert [r["type"] for r in replies] == ["prompt.snooze.ok"] * 2
        assert len(await _snoozed_notices(env)) == 1


# -- review repairs: blob claims, stale snooze notices, stored cards, design lookup -------

@pytest.mark.asyncio
async def test_a_card_whose_blob_claim_differs_from_the_stored_blob_is_refused(tmp_path):
    async def wrong(blob):
        return "mismatch"

    notify = _notify(tmp_path, blobs=wrong)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(_seeded(_cases()["routine"]), "q-claim"))
        assert reply["error_code"] == "prompt_invalid" and reply["rule"] == "card_blob_mismatch"
        assert await notify._db.call("get_agent_question", "q-claim") is None
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_a_snooze_notice_is_not_delivered_once_the_question_has_moved_on(tmp_path):
    case = _seeded(_cases()["spend"])
    async with fixture(tmp_path, host="fixture") as env:
        notify, queue, comms, provider = env[:4]
        await _asked(env, case, "q-stale", typed=True)
        await notify.prompt(_snooze("q-stale", FUTURE))
        await notify.prompt(_snooze("q-stale", LATER))  # the first notice is now out of date
        notices = await _snoozed_notices(env)
        assert len(notices) == 1 and f"until={LATER}" in notices[0]
        await notify.prompt(_snooze("q-stale", FUTURE))
        await notify.prompt(_snooze("q-stale", None))  # cleared before delivery
        assert len(await _snoozed_notices(env)) == 1


@pytest.mark.asyncio
async def test_a_snooze_notice_is_queued_even_when_the_broadcast_fails(tmp_path):
    case = _seeded(_cases()["spend"])
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        await _asked(env, case, "q-fanout", typed=True)
        notify._broadcast_notification_by_id = AsyncMock(side_effect=RuntimeError("fan-out down"))
        with pytest.raises(RuntimeError):
            await notify.prompt(_snooze("q-fanout", FUTURE))
        assert len(await _snoozed_notices(env)) == 1


@pytest.mark.asyncio
async def test_a_stored_card_that_breaks_the_contract_is_not_served(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "library"))
    notify = _notify(tmp_path)
    await notify.start()
    try:
        await notify.prompt(_ask(_seeded(_cases()["spend"]), "q-legacy"))
        question = await notify._db.call("get_agent_question", "q-legacy")
        assert "card" in Notify._question_client_payload(question)
        question["envelope"]["card"]["kind"] = "bogus"  # as a card kept unread would be
        assert "card" not in Notify._question_client_payload(question)
        question["envelope"]["card"] = {"kind": "review", "design": {"project_id": "../x"}}
        assert "card" not in Notify._question_client_payload(question)
    finally:
        await notify.stop()


@pytest.mark.parametrize("project", ["../../outside", "a/../../../outside", "..", "", "A", "x" * 81, 7, None])
def test_the_design_pointer_is_never_read_outside_the_library_root(tmp_path, monkeypatch, project):
    from notify import _design_revision_current

    root = tmp_path / "library"
    (root / "projects").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    # Reachable by the path join, and a pointer that would answer True if it were read.
    (tmp_path / "outside" / "current.json").write_text(json.dumps(
        {"schema": "design-current.v1", "project_id": project, "revision_id": "a" * 64}))
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(root))
    assert _design_revision_current({"project_id": project, "revision_id": "a" * 64}) is None


def test_an_oversized_design_pointer_is_not_read(tmp_path, monkeypatch):
    from notify import _design_revision_current

    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path))
    folder = tmp_path / "projects" / "big"
    folder.mkdir(parents=True)
    (folder / "current.json").write_text(json.dumps(
        {"schema": "design-current.v1", "project_id": "big", "revision_id": "a" * 64, "pad": "x" * 10000}))
    assert _design_revision_current({"project_id": "big", "revision_id": "a" * 64}) is None


@pytest.mark.asyncio
async def test_every_claim_on_one_blob_is_checked(tmp_path):
    case = _seeded(_cases()["review"])
    screens = case["card"]["design"]["screens"]
    sha = screens[0]["blob"]["sha"]
    for screen in screens:
        screen["blob"]["sha"] = sha
    screens[1]["blob"]["bytes"] = screens[0]["blob"]["bytes"] + 1  # same picture, a second and wrong claim
    seen = []

    async def only_the_first_claim_is_right(blob):
        seen.append(blob["bytes"])
        return None if blob["bytes"] == screens[0]["blob"]["bytes"] else "mismatch"

    notify = _notify(tmp_path, blobs=only_the_first_claim_is_right)
    await notify.start()
    try:
        reply = await notify.prompt(_ask(case, "q-two-claims"))
        assert reply["error_code"] == "prompt_invalid" and reply["rule"] == "card_blob_mismatch"
        assert len(set(seen)) == 2
    finally:
        await notify.stop()
