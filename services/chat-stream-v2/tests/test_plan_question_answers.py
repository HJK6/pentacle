"""S3. Exercise question handlers against their on-disk stores and real answer queue."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from _shared.notifications_store import NotificationStoreError
from _shared.question_card import CardFormatError, QUESTION_SKIP_TEXT
from notification_answer_fixture import fixture
from notify import Notify
from question_guard_support import relay_auth, seed_operator_message, wire_guard
from server import WS_MAX_SIZE, _encode_frame
from test_question_contract_d3 import _actions
from test_typed_question_cards import FUTURE, _deliver

DATA = Path(__file__).resolve().parents[3] / "test/fixtures/plan_fixtures_v1.json"
PIN = "78f4f333c7bf03cb7dc2e8f6d52f8f40d22614f299e4d49164ef2ea8b7a4407d"
PRODUCER = "fixture:v2-test"
OP = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
ASK = "prompt.ask"
ANSWER = "prompt.answer"
RESOLVE = "notification.resolve"
FLAG = "PENTACLE_PLAN_CARDS"
MARKER = "North loop"
MISSING = "plan_revision_required"
STALE = "plan_stale"


@pytest.fixture
def plans(monkeypatch):
    data = DATA.read_bytes()
    assert hashlib.sha256(data).hexdigest() == PIN
    monkeypatch.setenv(FLAG, "1")
    return json.loads(data)


def request(plans, *, which="first", producer=PRODUCER, generation, qid=None,
            example=None, supersedes=None, **changes):
    case = plans[which]
    qid = qid or case["question_id"]
    envelope = copy.deepcopy(case["envelope"])
    if example:
        envelope["card"]["plan"] = copy.deepcopy(plans["examples"][example])
    envelope.update(question_id=qid, producer_stream_id=producer, dedup_key="dk-" + qid, **changes)
    frame = {"type": ASK, "request_id": "ask-" + qid, "from_stream_id": producer,
             "_auth_context": relay_auth(producer, generation),
             "envelope": envelope, "actions": _actions(qid, envelope["options"])}
    if supersedes is not None:
        frame["supersedes_question_id"] = supersedes
    return frame


def live_request(env, plans, **changes):
    return request(plans, generation=env[4].get(PRODUCER)["session_generation"], **changes)


def reduced(value):
    # Inspect the whole frame, including error strings and any envelope copied into it.
    raw = json.dumps(value, ensure_ascii=False)
    assert MARKER not in raw
    assert '"markdown"' not in raw


def identity(question):
    return question["question_id"], question["notification_id"]


async def issue(notify, frame):
    reply = await notify.prompt(copy.deepcopy(frame))
    assert reply["type"] == "prompt.ask.ok", reply
    reduced(reply)
    question, notice = reply["question"], reply["notification"]
    assert identity(question) == (frame["envelope"]["question_id"], notice["notification_id"])
    assert notice["question"]["question_id"] == question["question_id"]
    assert question["state"] == notice["state"] == "open"
    full = frame["envelope"]["card"]
    expected = {**full, "plan": {"revision": full["plan"]["revision"]}}
    assert question["envelope"]["card"] == notice["question"]["card"] == expected
    stored, record = await pair(notify, question)
    assert stored["envelope"]["card"] == full
    assert stored["answer"] is None and record["resolution"] is None
    return question


async def pair(notify, question):
    qid, nid = identity(question)
    stored = await notify._db.call("get_agent_question", qid)
    record = await notify._db.call("get_notification", nid)
    assert identity(stored) == (qid, nid)
    assert record["notification_id"] == nid
    return stored, record


async def status(notify, question, auth=OP):
    return await notify.prompt({"type": "prompt.status", "request_id": "read",
                                "question_id": question["question_id"], "_auth_context": auth})


async def open_plan(notify, question, expected, auth=OP):
    reply = await status(notify, question, auth)
    assert reply["type"] == "prompt.status.ok", reply
    current = reply["question"]
    assert identity(current) == identity(question)
    assert current["state"] == "open"
    assert current["envelope"]["card"]["plan"] == expected
    assert hashlib.sha256(expected["markdown"].encode("utf-8")).hexdigest() == expected["revision"]
    outside = copy.deepcopy(reply)
    del outside["question"]["envelope"]["card"]["plan"]["markdown"]
    reduced(outside)
    return current


def disk_rows(notify):
    # Independent reader sees committed rows only. Include raw JSON and timestamps.
    with closing(sqlite3.connect(notify._db._path)) as conn:
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in ("agent_questions", "notifications", "notification_markers")}


async def evidence(notify):
    rows = disk_rows(notify)
    if notify._notice_store is not None:
        def receipts(conn):
            return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
                    for table in ("v2_outbound_notices", "v2_voice_answer_bindings", "v2_voice_answer_acks")}
        rows.update(await notify._notice_store.submit(receipts))
    return rows


def answer(question, *, route=ANSWER, revision=None, auth=OP, **payload):
    key = "question_id" if route == ANSWER else "notification_id"
    frame = {"type": route, "request_id": "reply-" + question["question_id"],
             key: question[key], "_auth_context": dict(auth), **payload}
    if revision is not None:
        frame["plan_revision"] = revision
    return frame


async def send(notify, frame):
    method = notify.prompt if frame["type"].startswith("prompt.") else notify.notification
    result = await method(copy.deepcopy(frame))
    reduced(result)
    return result


async def refused(notify, frame, code):
    before = await evidence(notify)
    result = await send(notify, frame)
    assert result.get("error_code") == code, result
    assert await evidence(notify) == before
    if code == MISSING:
        hint = result["message"].lower()
        assert "updated" in hint and "pentacle" in hint
    return result


async def committed(notify, question, revision):
    stored, record = await pair(notify, question)
    assert stored["state"] in ("answered", "consumed")
    assert record["state"] != "open"
    assert stored["answer"] == stored["envelope"]["answer"]
    assert stored["answer"]["plan_revision"] == record["resolution"]["plan_revision"] == revision
    assert stored["envelope"]["card"]["plan"]["revision"] == revision
    return stored["answer"], record["resolution"]


@pytest.mark.asyncio
@pytest.mark.parametrize("example", ["all", "changed", "crlf", "maximum", "unicode", "short", "wide"])
async def test_full_bytes_only_in_authorized_open_status(tmp_path, plans, example, caplog):
    caplog.set_level("DEBUG")
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        frames = []

        async def capture(frame):
            frames.append(copy.deepcopy(frame))

        notify._broadcast = capture
        frame = live_request(env, plans, example=example)
        question = await issue(notify, frame)
        qid, nid = identity(question)
        original = plans["examples"][example]
        current = await open_plan(notify, question, original)
        if example == "all":
            assert current["envelope"]["card"] == plans["fresh_status_card"]
        card = {**plans["list_card"], "plan": {"revision": original["revision"]}}
        replay = await send(notify, {**frame, "request_id": "again"})
        assert identity(replay["question"]) == (qid, nid)
        assert replay["question"]["envelope"]["card"] == card
        assert replay["notification"]["question"]["card"] == card
        [pushed] = [f["notification"] for f in frames if f["type"] == "notification"]
        listing = await send(notify, {"type": "prompt.list", "open": True, "_auth_context": OP})
        [listed] = listing["questions"]
        assert identity(listed) == (qid, nid)
        assert listed["envelope"]["card"] == card
        for selector in ({"states": ["open"]}, {"notification_ids": [nid]}):
            response = await send(notify, {"type": "notification.list", **selector, "_auth_context": OP})
            [notice] = response["notifications"]
            assert notice == pushed
        for summary in (False, True):
            snapshot = await notify.snapshot_notifications(auth=OP, summary=summary)
            reduced(snapshot)
            assert snapshot == [pushed]
        assert pushed["notification_id"] == nid and pushed["question"]["question_id"] == qid
        assert pushed["question"]["card"] == card
        envelope = frame["envelope"]
        assert (pushed["title"], pushed["body"], pushed["question"]["options"]) == (
            envelope["title"], envelope["body"], envelope["options"])
        later = await send(notify, {"type": "prompt.snooze", "question_id": qid, "until": FUTURE,
                                    "_auth_context": OP})
        assert later["type"] == "prompt.snooze.ok"
        assert later["question"]["envelope"]["card"] == card
        assert (await open_plan(notify, question, original))["snoozed_until"] == FUTURE
        result = await send(notify, answer(question, revision=original["revision"], text="Proceed."))
        assert result["type"] == ANSWER + ".ok"
        assert result["question"]["envelope"]["card"] == card
        closed = await status(notify, question)
        reduced(closed)
        assert identity(closed["question"]) == (qid, nid)
        assert closed["question"]["state"] == "answered"
        reduced(frames)
        assert MARKER not in caplog.text and original["markdown"] not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [ANSWER, RESOLVE])
@pytest.mark.parametrize("kind", ["approve", "revise", "reject", "custom", "conditional", "skip"])
async def test_old_client_refusal_and_exact_replay(tmp_path, plans, route, kind):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        frame = live_request(env, plans)
        if kind == "reject":
            options = frame["envelope"]["options"] + [{"label": "Reject", "value": "reject"}]
            frame = live_request(env, plans, options=options)
        question = await issue(notify, frame)
        rev = plans["examples"]["all"]["revision"]
        wrong = plans["examples"]["changed"]["revision"]
        selections = [] if kind in ("custom", "skip") else ["approve" if kind == "conditional" else kind]
        words = {"skip": QUESTION_SKIP_TEXT, "custom": "Wait for the next proof.",
                 "conditional": "Only after review."}.get(kind)
        if kind == "conditional":
            original = plans["conditional"][route.replace(".", "_")]
            frame = {**original, "_auth_context": OP, "request_id": "conditional"}
            if route == RESOLVE:
                frame["notification_id"] = question["notification_id"]
        else:
            frame = answer(question, route=route, revision=rev)
            if selections:
                frame["selections"] = selections
            if words:
                frame["text" if route == ANSWER else "custom_text"] = words
        old = {k: v for k, v in frame.items() if k != "plan_revision"}
        await refused(notify, old, MISSING)
        await refused(notify, {**frame, "plan_revision": wrong}, STALE)
        await open_plan(notify, question, plans["examples"]["all"])
        result = await send(notify, frame)
        assert result["type"] == route + ".ok", result
        saved, resolution = await committed(notify, question, rev)
        assert saved["selections"] == selections
        assert saved.get("custom_text") == resolution.get("custom_text") == words
        assert resolution["v2_answer_delivery"]["question_id"] == question["question_id"]
        assert saved["actor_class"] == "direct_operator"
        before = await evidence(notify)
        retry = await send(notify, frame)
        assert retry["type"] == result["type"]
        if route == ANSWER:
            assert retry["already_answered"] and retry["question"] == result["question"]
        else:
            assert retry["replayed"] and retry["notification"] == result["notification"]
        assert await evidence(notify) == before
        await refused(notify, {**frame, "plan_revision": wrong}, STALE)
        await refused(notify, old, MISSING)
        text = await _deliver(env, question["notification_id"])
        if words:
            assert f"custom_text={words}" in text
        if selections:
            assert f"answer={selections[0]}" in text
        assert MARKER not in text
        assert await env[1].drain_once(force=True) == 0
        assert len(env[3].pastes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {}, {"action_kind": "resolved"}, {"action_kind": "ack"},
    {"action_kind": "ack", "action_id": "a0"},
    {"action_kind": "yes_no", "action_id": "a0", "choice": True},
    {"action_kind": "yes_no", "action_id": "a1", "choice": False},
    {"action_kind": "resolved", "note": "Withdrawal is not an answer"},
    {"selections": ["approve"], "note": "Only after review."},
    {"action_kind": "spawn_worker"}, {"action_kind": "run_command"},
    {"action_kind": "unrecognized"},
])
async def test_resolution_kinds_cannot_bypass_revision(tmp_path, plans, payload):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        question = await issue(notify, live_request(env, plans))
        rev = plans["examples"]["all"]["revision"]
        frame = answer(question, route=RESOLVE, **payload)
        await refused(notify, frame, MISSING)
        await refused(notify, dict(frame, plan_revision=plans["examples"]["changed"]["revision"]), STALE)
        current = dict(frame, plan_revision=rev)
        if (payload.get("action_kind") in {"spawn_worker", "run_command", "unrecognized"}
                or payload == {"action_kind": "ack"}):
            await refused(notify, current, "notification_invalid")
        elif "action_id" in payload or "selections" in payload:
            assert (await send(notify, current))["type"] == RESOLVE + ".ok"
            saved, _ = await committed(notify, question, rev)
            assert saved["selections"] == ["approve" if payload.get("choice", True) else "revise"]
            if "note" in payload:
                assert saved["note"] == payload["note"]
                assert "custom_text=Only after review." in await _deliver(env, question["notification_id"])
        else:
            # Preserve generic no-choice resolution without fabricating an approval.
            assert (await send(notify, current))["type"] == RESOLVE + ".ok"
            stored, record = await pair(notify, question)
            assert stored["state"] == "dismissed" and stored["answer"] is None
            assert record["resolution"]["plan_revision"] == rev
            assert await env[1].drain_once(force=True) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [ANSWER, RESOLVE])
async def test_revision_is_not_an_identity_and_is_never_inferred(tmp_path, plans, route):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        first = await issue(notify, live_request(env, plans))
        twin = await issue(notify, live_request(env, plans, qid="q-twin"))
        assert first["notification_id"] != twin["notification_id"]
        rev = plans["examples"]["all"]["revision"]
        frame = answer(first, route=route, selections=["approve"], revision=rev)
        other_key = "notification_id" if route == ANSWER else "question_id"
        await refused(notify, {**frame, other_key: twin[other_key]}, STALE)
        await refused(notify, {**frame, other_key: "unknown"}, STALE)
        nested = {k: v for k, v in frame.items() if k != "plan_revision"}
        await refused(notify, dict(nested, card=plans["list_card"], revision=rev), MISSING)
        frame[other_key] = first[other_key]
        assert (await send(notify, frame))["type"] == route + ".ok"
        await committed(notify, first, rev)
        await refused(notify, {**frame, other_key: twin[other_key]}, STALE)
        await open_plan(notify, twin, plans["examples"]["all"])


@pytest.mark.asyncio
async def test_separate_requests_and_offline_resend(tmp_path, plans):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        original = await issue(notify, live_request(env, plans))
        other = await issue(notify, live_request(env, plans, qid="q-other", example="changed"))
        saved = json.dumps(answer(original, text="Wait for Jo.", revision=plans["examples"]["all"]["revision"]))
        ok = answer(other, route=RESOLVE, selections=["revise"], revision=plans["examples"]["changed"]["revision"])
        before = await pair(notify, original)
        stale, result = await asyncio.gather(
            send(notify, dict(json.loads(saved), plan_revision=ok["plan_revision"])), send(notify, ok))
        assert stale["error_code"] == STALE and result["type"] == RESOLVE + ".ok"
        assert await pair(notify, original) == before
        await committed(notify, other, ok["plan_revision"])
        posted = await send(notify, json.loads(saved))
        replay = await send(notify, json.loads(saved))
        assert posted["type"] == ANSWER + ".ok" and replay["already_answered"]
        assert posted["question"] == replay["question"]
        assert posted["question"]["answer"]["custom_text"] == "Wait for Jo."


@pytest.mark.asyncio
async def test_two_different_answers_have_one_durable_winner(tmp_path, plans):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        question = await issue(notify, live_request(env, plans))
        rev = plans["examples"]["all"]["revision"]
        barrier = asyncio.Barrier(2)

        async def submit(route, value):
            await barrier.wait()
            result = await send(notify, answer(question, route=route, revision=rev, selections=[value]))
            return value, result

        results = await asyncio.wait_for(asyncio.gather(submit(ANSWER, "approve"), submit(RESOLVE, "revise")), 10)
        [winner] = [value for value, r in results if r["type"].endswith(".ok")]
        [loser] = [r for value, r in results if value != winner]
        assert loser["type"].endswith(".error") and loser["error_code"]
        saved, _ = await committed(notify, question, rev)
        assert saved["selections"] == [winner]
        assert len((await evidence(notify))["v2_outbound_notices"]) == 1
        assert f"answer={winner}" in await _deliver(env, question["notification_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [ANSWER, RESOLVE])
async def test_display_validation_cannot_remove_the_stored_guard(tmp_path, monkeypatch, plans, route):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        question = await issue(notify, live_request(env, plans))

        def tightened(card, **kwargs):
            raise CardFormatError(field="card.plan", rule="plan_invalid", message="new display rule")

        monkeypatch.setattr("notify.validate_question_card", tightened)
        frame = answer(question, route=route, selections=["approve"])
        await refused(notify, frame, MISSING)
        await refused(notify, dict(frame, plan_revision=plans["examples"]["changed"]["revision"]), STALE)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{}, {"selections": ["approve"]}, {"custom_text": QUESTION_SKIP_TEXT}])
async def test_default_store_path_is_never_an_implicit_withdrawal(tmp_path, plans, fields):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        question = await issue(notify, live_request(env, plans))
        before = await evidence(notify)
        actor = {"actor_class": "direct_operator", "actor_verified": True}
        with pytest.raises(NotificationStoreError) as refusal:
            await notify._db.call("resolve_notification", question["notification_id"],
                                  action_kind="resolved", by="operator", actor_provenance=actor, **fields)
        assert MISSING in str(refusal.value) or getattr(refusal.value, "code", None) == MISSING
        assert await evidence(notify) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", ["prompt.cancel", "notification.resolve_by_dedup", "expiry"])
async def test_only_authorized_withdrawal_needs_no_revision(tmp_path, plans, withdraw):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        frame = live_request(env, plans, ttl_seconds=600)
        question = await issue(notify, frame)
        _, record = await pair(notify, question)
        if withdraw == "expiry":
            assert record["expires_at"]
            assert await notify._db.call("expire_due", now=record["expires_at"]) == [record["notification_id"]]
        else:
            keys = ({"question_id": question["question_id"]} if withdraw == "prompt.cancel" else
                    {"producer": record["producer"], "dedup_key": record["dedup_key"]})
            command = {"type": withdraw, **keys}
            await refused(notify, {**command, "_auth_context": {}}, "question_unauthorized")
            result = await send(notify, {**command, "_auth_context": frame["_auth_context"]})
            assert result["type"] == withdraw + ".ok", result
        stored, record = await pair(notify, question)
        assert stored["state"] == ("expired" if withdraw == "expiry" else "dismissed")
        assert record["state"] != "open"
        assert stored["answer"] is None and stored["envelope"]["answer"] is None
        assert not record["resolution"].get("v2_answer_delivery")
        assert not (await evidence(notify))["v2_outbound_notices"]
        reduced(await status(notify, question))


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", ["1", "true", "ON", " yes "])
async def test_issuance_switch_never_disables_existing_enforcement(tmp_path, monkeypatch, plans, enabled):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        frame = live_request(env, plans)
        for disabled in (None, "0", "false", "off", "unexpected"):
            if disabled is None:
                monkeypatch.delenv(FLAG)
            else:
                monkeypatch.setenv(FLAG, disabled)
            await refused(notify, frame, "plan_disabled")
        monkeypatch.setenv(FLAG, enabled)
        question = await issue(notify, frame)
        monkeypatch.setenv(FLAG, "off")
        await refused(notify, live_request(env, plans, qid="q-disabled"), "plan_disabled")
        await open_plan(notify, question, plans["examples"]["all"])
        reply = answer(question, selections=["revise"])
        await refused(notify, reply, MISSING)
        await refused(notify, dict(reply, plan_revision=plans["examples"]["changed"]["revision"]), STALE)
        rev = plans["examples"]["all"]["revision"]
        assert (await send(notify, dict(reply, plan_revision=rev)))["type"] == ANSWER + ".ok"
        await committed(notify, question, rev)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [ANSWER, RESOLVE])
async def test_plan_free_decision_still_accepts_the_old_request(tmp_path, monkeypatch, plans, route):
    monkeypatch.delenv(FLAG)
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        frame = live_request(env, plans)
        del frame["envelope"]["card"]["plan"]
        issued = await send(notify, frame)
        assert issued["type"] == ASK + ".ok"
        assert issued["notification"]["question"]["card"] == {"v": 1, "kind": "decision"}
        question = issued["question"]
        original = answer(question, route=route, selections=["approve"])
        assert (await send(notify, original))["type"] == route + ".ok"
        saved, record = await pair(notify, question)
        assert saved["answer"]["selections"] == ["approve"]
        for payload in (saved["answer"], record["resolution"], record["resolution"]["canonical_intent"]):
            assert "plan_revision" not in payload
        assert "answer=approve" in await _deliver(env, question["notification_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["blank", "broken_table", "html", "missing_revision", "nul",
                                  "over_by_one", "wrong_revision"])
async def test_invalid_originals_write_nothing(tmp_path, plans, case):
    async with fixture(tmp_path, host="fixture") as env:
        frame = live_request(env, plans)
        frame["envelope"]["card"]["plan"] = plans["invalid"][case]
        reply = await refused(env[0], frame, "prompt_invalid")
        assert reply["field"].startswith("card.plan") and reply["rule"] and reply["message"]


def wire_bytes(frame):
    return len(_encode_frame({k: v for k, v in frame.items() if k != "_auth_context"}).encode("utf-8"))


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["request", "reply"])
async def test_limit_measures_serialized_request_and_largest_reply(tmp_path, plans, side):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        # dedup_key occurs once on input and in both stored records in prompt.ask.ok.
        # Probe the real reply before using its expansion factor for the second ask.
        probe = live_request(env, plans, qid="q-probe")
        small = await send(notify, probe)
        assert small["type"] == "prompt.ask.ok", small
        assert small["question"]["envelope"]["dedup_key"] == small["notification"]["dedup_key"]
        frame = live_request(env, plans)
        if side == "request":
            # A non-persisted request field isolates request-size enforcement.
            frame["padding"] = ""
            frame["padding"] = "X" * (WS_MAX_SIZE + 1 - wire_bytes(frame))
            assert wire_bytes(frame) == WS_MAX_SIZE + 1
        else:
            frame["envelope"]["dedup_key"] = "X" * (WS_MAX_SIZE // 2 + 1)
            assert wire_bytes(frame) < WS_MAX_SIZE
            small["question"]["envelope"]["dedup_key"] = frame["envelope"]["dedup_key"]
            small["notification"]["dedup_key"] = frame["envelope"]["dedup_key"]
            assert wire_bytes(small) > WS_MAX_SIZE
        before = await evidence(notify)
        reply = await send(notify, frame)
        assert reply["type"] == "prompt.error" and reply["error_code"]
        assert any(word in json.dumps(reply).lower() for word in ("frame", "size", "large", "byte"))
        assert await evidence(notify) == before


@pytest.mark.asyncio
async def test_relay_verifies_source_before_spending_its_marker(tmp_path, plans):
    async with fixture(tmp_path, host="fixture") as env:
        notify, _, _, _, _, store = env
        assert wire_guard(store, notify)
        ask = live_request(env, plans)
        question = await issue(notify, ask)
        twin = await issue(notify, live_request(env, plans, qid="q-relay-other"))
        rev = plans["examples"]["all"]["revision"]
        auth = ask["_auth_context"]
        source = await seed_operator_message(store, "Approve", to_stream_id=PRODUCER,
                                             created_at="2040-01-01T00:00:00.000000Z")
        frame = answer(question, auth=auth, selections=["approve"], source_message_id=source)
        await refused(notify, dict(frame, source_message_id="absent", plan_revision=rev),
                      "answer_source_unverified")
        await refused(notify, dict(frame, selections=["revise"], plan_revision=rev), "answer_source_mismatch")
        await refused(notify, frame, MISSING)
        await refused(notify, dict(frame, plan_revision=plans["examples"]["changed"]["revision"]), STALE)
        result = await send(notify, dict(frame, plan_revision=rev))
        assert result["type"] == ANSWER + ".ok"
        saved, resolution = await committed(notify, question, rev)
        assert saved["actor_class"] == "verified_agent_relay" and saved["actor_verified"]
        assert saved["actor_stream_id"] == PRODUCER
        assert saved["source"] == resolution["source"]
        assert saved["source"]["message_id"] == source and saved["source"]["verified"]
        assert saved["source"]["relay_generation"] == auth["session_generation"]
        markers = disk_rows(notify)["notification_markers"]
        assert [row[0] for row in markers if row[0].startswith("answer_source:")] == [
            f"answer_source:{PRODUCER}:{source}"]
        assert (await send(notify, dict(frame, plan_revision=rev)))["already_answered"]
        await refused(notify, frame, MISSING)
        await refused(notify, dict(frame, plan_revision=plans["examples"]["changed"]["revision"]), STALE)
        other = dict(frame, plan_revision=rev, question_id=twin["question_id"])
        await refused(notify, other, "answer_source_reused")
        fresh_source = await seed_operator_message(store, "Approve", to_stream_id=PRODUCER,
                                                   created_at="2040-01-01T00:00:01.000000Z")
        new = await issue(notify, live_request(env, plans, which="replacement",
                                               supersedes=twin["question_id"]))
        await refused(notify, dict(other, source_message_id=fresh_source), STALE)
        await open_plan(notify, new, plans["examples"]["changed"])


@pytest.mark.asyncio
async def test_relay_never_waits_for_the_desk_and_its_repeat_is_stored_once(tmp_path, monkeypatch, plans):
    async with fixture(tmp_path, host="fixture") as env:
        notify, store = env[0], env[5]
        assert wire_guard(store, notify) and notify._notice_store is store
        ask = live_request(env, plans)
        question = await issue(notify, ask)
        twin = await issue(notify, live_request(env, plans, qid="q-relay-other"))
        rev = plans["examples"]["all"]["revision"]
        source = await seed_operator_message(store, "Approve", to_stream_id=PRODUCER,
                                             created_at="2040-01-01T00:00:00.000000Z")
        frame = answer(question, auth=ask["_auth_context"], revision=rev, selections=["approve"],
                       source_message_id=source)
        before = await evidence(notify)
        review_lock, relaying, reviewing, fenced, go = asyncio.Lock(), *(asyncio.Event() for _ in range(4))
        save = notify._save_answer

        async def paused(*args, **kwargs):
            relaying.set()
            await go.wait()
            return await save(*args, **kwargs)

        async def submit():
            # The lock order of asset.review.submit for a report without a thread.
            async with review_lock:
                reviewing.set()
                await fenced.wait()
                return await notify.check_report_submit({"_auth_context": OP}, twin)

        async def publish():
            # The lock order of asset.publish for a report in a thread.
            await reviewing.wait()
            async with store.front_desk_fence():
                fenced.set()
                async with review_lock:
                    return "published"

        with monkeypatch.context() as patch:
            patch.setattr(notify, "_save_answer", paused)
            relay = asyncio.create_task(send(notify, frame))
            await asyncio.wait_for(relaying.wait(), 5)
            others = [asyncio.create_task(submit()), asyncio.create_task(publish())]
            await asyncio.wait_for(fenced.wait(), 5)
            await asyncio.sleep(0.05)
            go.set()
            _, stuck = await asyncio.wait({relay, *others}, timeout=5)
            for task in stuck:
                task.cancel()
            await asyncio.gather(*stuck, return_exceptions=True)
        assert not stuck, "relay, submit and publish wait for each other"
        assert relay.result()["error_code"] == "plan_answer_busy", relay.result()
        assert relay.result()["message"] == "the operator's answer is not stored yet, run the same command again"
        assert others[1].result() == "published"
        assert await evidence(notify) == before
        assert (await send(notify, frame))["type"] == ANSWER + ".ok"
        await committed(notify, question, rev)
        saved = await evidence(notify)
        assert (await send(notify, frame))["already_answered"]
        assert await evidence(notify) == saved
        assert [r[0] for r in saved["notification_markers"] if r[0].startswith("answer_source:")] == [
            f"answer_source:{PRODUCER}:{source}"]
        assert len(saved["v2_outbound_notices"]) == len(before["v2_outbound_notices"]) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("item_rev", ["missing", "wrong", "padded"])
async def test_voice_ingest_never_supplies_or_corrects_a_revision(tmp_path, plans, item_rev):
    from test_voice_answers import LEAD, _Harness

    async with _Harness(tmp_path) as h:
        ask = request(plans, producer=LEAD, generation=h.sessions.get(LEAD)["session_generation"])
        question = await issue(h.notify, ask)
        qid = question["question_id"]
        h.questions[qid] = question
        before = disk_rows(h.notify)
        item = h.item(qid)
        if item_rev == "wrong":
            item["plan_revision"] = plans["examples"]["changed"]["revision"]
        elif item_rev == "padded":
            item["plan_revision"] = " " + plans["examples"]["all"]["revision"] + " "
        await h.send([item])
        binding = await h.store.get_voice_answer_binding("rec-1")
        assert binding["acks"] == {} and disk_rows(h.notify) == before
        code = MISSING if item_rev == "missing" else STALE
        if binding["state"] == "bound":
            assert binding["items"][0].get("plan_revision") == item.get("plan_revision")
        else:
            assert binding["state"] == "dropped" and binding["reason"] == code
        prior = await evidence(h.notify)
        result = await h.answer(qid, selections=["approve"], plan_revision=plans["examples"]["all"]["revision"])
        expected = code if binding["state"] == "bound" else "voice_answer_binding_dropped"
        assert result["error_code"] == expected
        assert await evidence(h.notify) == prior and not h.outbound.rows


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_item", [None, "missing", "different", "replaced"])
async def test_voice_requires_both_the_recorded_item_and_the_answer(tmp_path, plans, bad_item):
    from test_voice_answers import FRONT_AUTH, LEAD, _Harness

    async with _Harness(tmp_path) as h:
        ask = request(plans, producer=LEAD, generation=h.sessions.get(LEAD)["session_generation"])
        question = await issue(h.notify, ask)
        qid, nid = identity(question)
        h.questions[qid] = question
        rev = plans["examples"]["all"]["revision"]
        wrong = plans["examples"]["changed"]["revision"]
        item = h.item(qid, plan_revision=rev, prompt=ask["envelope"]["body"])
        assert (await h.send([item]))["duplicate"] is False
        binding = await h.store.get_voice_answer_binding("rec-1")
        assert binding["state"] == "bound" and binding["acks"] == {}
        assert binding["items"][0]["plan_revision"] == rev
        assert binding["items"][0]["notification_id"] == nid
        reduced(await h.user_events())

        async def reject(code, **fields):
            before = await evidence(h.notify)
            queue = copy.deepcopy(h.outbound.rows)
            result = await h.answer(qid, selections=["approve"], **fields)
            reduced(result)
            assert result.get("error_code") == code, result
            assert await evidence(h.notify) == before
            assert h.outbound.rows == queue

        await reject("voice_answer_seat_unauthorized", auth={**FRONT_AUTH, "session_generation": "old"})
        await reject(MISSING)
        await reject(STALE, plan_revision=wrong)
        await reject(STALE, plan_revision=rev, notification_id=h.questions["q-other"]["notification_id"])
        if bad_item == "replaced":
            next_ask = request(plans, producer=LEAD, generation=h.sessions.get(LEAD)["session_generation"],
                               which="replacement", supersedes=qid)
            new = await issue(h.notify, next_ask)
            await reject(STALE, plan_revision=rev)
            await reject(STALE)
            await open_plan(h.notify, new, plans["examples"]["changed"])
            assert not h.outbound.rows
            return
        if bad_item:
            # Old or inconsistent persisted binding. A correct request alone cannot repair it.
            def change_item(conn):
                with conn:
                    raw = conn.execute(
                        "SELECT binding_json FROM v2_voice_answer_bindings WHERE recording_id='rec-1'"
                    ).fetchone()[0]
                    take = json.loads(raw)
                    if bad_item == "missing":
                        del take["items"][0]["plan_revision"]
                    else:
                        take["items"][0]["plan_revision"] = wrong
                    conn.execute("UPDATE v2_voice_answer_bindings SET binding_json=? WHERE recording_id='rec-1'",
                                 (json.dumps(take),))

            await h.store.submit(change_item)
            await reject(MISSING if bad_item == "missing" else STALE, plan_revision=rev)
            assert await h.state(qid) == "open" and not h.outbound.rows
            return
        first = await h.answer(qid, selections=["approve"], plan_revision=rev)
        assert first["type"] == "voice_answer.answer.ok" and not first["replayed"]
        reduced(first)
        saved, resolution = await committed(h.notify, question, rev)
        assert saved["actor_class"] == "front_desk_voice_answer"
        assert resolution["actor_stream_id"] == FRONT_AUTH["stream_id"]
        assert saved["selections"] == ["approve"]
        before = await evidence(h.notify)
        replay = await h.answer(qid, selections=["approve"], plan_revision=rev)
        assert replay["replayed"] and replay["ack"] == first["ack"]
        assert (await h.store.get_voice_answer_binding("rec-1"))["acks"] == {qid: first["ack"]}
        assert await evidence(h.notify) == before and len(h.outbound.rows) == 1
        await reject(STALE, plan_revision=wrong)
        await reject(MISSING)


@pytest.mark.asyncio
async def test_a_desk_change_during_a_voice_answer_saves_nothing(tmp_path, monkeypatch, plans):
    from test_voice_answers import LEAD, _Harness

    async with _Harness(tmp_path) as h:
        question = await issue(h.notify, request(plans, producer=LEAD,
                                                 generation=h.sessions.get(LEAD)["session_generation"]))
        qid, _ = identity(question)
        h.questions[qid] = question
        rev = plans["examples"]["all"]["revision"]
        await h.send([h.item(qid, plan_revision=rev)])
        before = await evidence(h.notify)
        current, call = h.notify._producer_is_current, h.notify._db.call
        held = []

        async def moved():
            return {"stream_id": "fixture:next-desk", "generation": "g-next"}

        async def changes(question):
            # The seat passed the first check. Another becomes the desk before the answer is saved.
            monkeypatch.setattr(h.notify, "_assistant_binding", moved)
            return await current(question)

        async def saving(name, *args, **kwargs):
            if name == "resolve_notification":
                held.append(h.store.front_desk_effect_gate.locked())
            return await call(name, *args, **kwargs)

        monkeypatch.setattr(h.notify._db, "call", saving)
        with monkeypatch.context() as patch:
            patch.setattr(h.notify, "_producer_is_current", changes)
            refused = await h.answer(qid, selections=["approve"], plan_revision=rev)
        assert refused["error_code"] == "voice_answer_seat_unauthorized", refused
        assert await evidence(h.notify) == before and not h.outbound.rows and not held
        assert (await h.store.get_voice_answer_binding("rec-1"))["acks"] == {}
        monkeypatch.setattr(h.notify, "_assistant_binding", h._binding)
        assert (await h.answer(qid, selections=["approve"], plan_revision=rev))["type"] == "voice_answer.answer.ok"
        assert held == [True], "no other seat can become the desk while the answer is saved"


@pytest.mark.usefixtures("virtual_submission_clock")
def test_a_chat_reply_never_answers_a_plan(tmp_path, monkeypatch, plans):
    import test_send_semantics
    from store import Store
    from test_advisor_rule_forward import input_row
    from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, _run
    from test_assistant_home_question_recovery import HOME_SEND, protected_home

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        async with protected_home(h, tmp_path, monkeypatch) as (web, notify, home, delivered):
            ask = request(plans, producer=SEAT_A, generation=h.gen[SEAT_A])
            before = await evidence(notify)
            refused = await h.server._assistant_question_operation("question.open", {
                "composite_stream_id": COMPOSITE_CHAT, "request_id": "open-map",
                "_auth_context": ask["_auth_context"],
                "payload": {"thread_id": home, "envelope": ask["envelope"], "actions": ask["actions"]},
            })
            assert refused["type"] == "prompt.error" and refused["rule"] == "plan_asker_refused", refused
            reduced(refused)
            assert await evidence(notify) == before
            # The desk's own ask in the same thread is an ordinary card.
            question = await issue(notify, dict(ask, thread_id=home))
            before = await evidence(notify)
            events = await h.store.fetch_session_event_tail(COMPOSITE_CHAT, limit=50)
            for extra in ({}, {"plan_revision": plans["examples"]["all"]["revision"]}):
                reply = await web.rpc("send", **HOME_SEND, msg_id="chat-decision", message="Only after review.",
                                      reply_to_question_id=question["question_id"], request_id=f"reply-{len(extra)}", **extra)
                assert reply.get("error_code") and not reply.get("receipt_id"), reply
                reduced(reply)
                assert await input_row(h, "chat-decision") is None
                assert await h.store.fetch_session_event_tail(COMPOSITE_CHAT, limit=50) == events
                assert await evidence(notify) == before and delivered == ["opening"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("route", [ANSWER, RESOLVE])
def test_thread_access_precedes_revision_and_is_checked_inside_write(tmp_path, monkeypatch, plans, route):
    import test_send_semantics
    from store import Store
    from test_assistant_composite_addressing import SEAT_B, SENDER, _run
    from test_thread_assets import setup

    # The daemon's store is a file, which the write reads beside itself.
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (thread_id, notify, _):
            ask = request(plans, producer=SENDER, generation=h.gen[SENDER])
            question = await issue(notify, dict(ask, thread_id=thread_id))
            assert question["origin_thread_id"] == thread_id
            rev = plans["examples"]["all"]["revision"]
            outsider = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
            denied = await status(notify, question, outsider)
            assert denied["error_code"] == "question_unauthorized"
            assert rev not in json.dumps(denied)
            reduced(denied)
            for revision in (None, plans["examples"]["changed"]["revision"], rev):
                unauthorized = answer(question, route=route, auth=outsider, selections=["approve"], revision=revision)
                failed = await refused(notify, unauthorized, "question_unauthorized")
                assert rev not in json.dumps(failed) and "plan" not in failed.get("message", "").lower()
            assert await notify.snapshot_notifications(auth=outsider) == []
            assert not (await send(notify, {"type": "notification.list", "_auth_context": outsider}))["notifications"]
            assert not (await send(notify, {"type": "prompt.list", "_auth_context": outsider}))["questions"]
            await open_plan(notify, question, plans["examples"]["all"])
            frame = answer(question, route=route, selections=["approve"], revision=rev)

            # The seat, audience and question stay fixed. Model a revoked caller at
            # SQLite BEGIN, after any checks made solely during request preflight.
            writing = threading.Event()
            checks = []
            original = h.ledger._authorize

            def check(conn, action, auth):
                if action == "thread.show" and auth.get("operator_principal") == OP["operator_principal"]:
                    checks.append(writing.is_set())
                    if writing.is_set():
                        raise ValueError("thread_ledger_unauthorized")
                return original(conn, action, auth)

            def trace(sql):
                verb = sql.lstrip().upper()
                if verb.startswith("BEGIN"):
                    writing.set()
                elif verb.startswith(("COMMIT", "END", "ROLLBACK")):
                    writing.clear()

            db = notify._db
            with monkeypatch.context() as patch:
                patch.setattr(h.ledger, "_authorize", check)
                await db._run(db._store._conn.set_trace_callback, trace)
                try:
                    await refused(notify, frame, "question_unauthorized")
                finally:
                    await db._run(db._store._conn.set_trace_callback, None)
            assert True in checks, "authorization was never evaluated inside the write transaction"
            assert (await open_plan(notify, question, plans["examples"]["all"]))["origin_thread_id"] == thread_id
            assert (await send(notify, frame))["type"] == route + ".ok"
            await committed(notify, question, rev)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_the_desk_relays_an_answer_to_a_thread_plan(tmp_path, monkeypatch, plans):
    import test_send_semantics
    from store import Store
    from test_assistant_composite_addressing import SEAT_A, SENDER, _run
    from test_thread_assets import setup

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (thread_id, notify, _):
            ask = request(plans, producer=SENDER, generation=h.gen[SENDER])
            question = await issue(notify, dict(ask, thread_id=thread_id))
            rev = plans["examples"]["all"]["revision"]
            # The lead that asked reads its own plan but never answers it.
            await refused(notify, answer(question, auth=h.peer(), selections=["approve"], revision=rev),
                          "question_unauthorized")
            desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            await refused(notify, answer(question, auth=desk, selections=["approve"]), MISSING)
            result = await send(notify, answer(question, auth=desk, selections=["approve"], revision=rev))
            assert result["type"] == ANSWER + ".ok", result
            saved, _ = await committed(notify, question, rev)
            assert saved["actor_class"] == "verified_agent_relay" and saved["actor_stream_id"] == SEAT_A

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_private_audience_and_hidden_source_stay_private(tmp_path, monkeypatch, plans):
    import thread_registry
    from _shared.operator_auth import ConnectionTrust
    from test_assistant_composite_addressing import _run
    from test_thread_direct import direct, install_fake_launcher, install_transcript, prepare, start_args

    async def journey(h):
        ledger, _ = await prepare(h)
        install_fake_launcher(h, monkeypatch, [])
        install_transcript(h, monkeypatch)
        # Seed an existing private audience with the old start helper only.
        with monkeypatch.context() as patch:
            patch.setattr(thread_registry, "evolution_writes", lambda: True)
            opened = await direct(h, "start", start_args())
        lead = opened["lead"]
        ledger.questions_path = str(tmp_path / "notifications.db")
        frames = []

        async def capture(frame):
            frames.append(frame)

        notify = Notify(ledger.questions_path, comms=h.comms, sessions=h.sessions, broadcast=capture)
        notify.thread_ledger = ledger
        await notify.start()
        try:
            ask = request(plans, producer=lead["stream_id"], generation=lead["generation"])
            question = await issue(notify, ask)
            assert question["producer_stream_id"] == lead["stream_id"]
            await open_plan(notify, question, plans["examples"]["all"])
            [frame] = frames
            reduced(frame)
            owner, other = object(), object()
            h.server._connection_trust[owner] = ConnectionTrust("v2", "fixture", "pentacle-mobile")
            h.server._connection_trust[other] = ConnectionTrust("v2", "other", "pentacle-mobile")
            assert h.server._frame_for_client(owner, "notification", frame)["notification"]["question"][
                "card"] == plans["list_card"]
            assert h.server._frame_for_client(other, "notification", frame) is None
            outsider = dict(OP, operator_principal="operator:other")
            for auth in (outsider, h.peer(), {}):
                denied = await status(notify, question, auth)
                assert denied["error_code"] == "question_unauthorized"
                assert plans["examples"]["all"]["revision"] not in json.dumps(denied)
                reduced(denied)
                assert not await notify.snapshot_notifications(auth=auth)
                exact = await send(notify, {"type": "notification.list", "_auth_context": auth,
                                            "notification_ids": [question["notification_id"]]})
                assert exact["notifications"] == []
                for route in (ANSWER, RESOLVE):
                    await refused(notify, answer(question, route=route, auth=auth, selections=["approve"]),
                                  "question_unauthorized")
            view = await direct(h, "show", {"thread_id": opened["thread_id"]})
            assert [q["question_id"] for q in view["questions"]] == [question["question_id"]]
            reduced(view)
            await open_plan(notify, question, plans["examples"]["all"])
        finally:
            await notify.stop()

    _run(tmp_path, journey, front_desk=True)
