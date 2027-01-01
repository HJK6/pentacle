"""Exercise question snooze across the wire, durable rows and lane counts."""
import asyncio
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.client import connect

from main import assemble_server
from notification_answer_fixture import fixture
from notify import Notify
from store import STREAM_TOKEN_HASH_VERSION
from test_question_contract_d3 import _FakeSessions, _ask
from test_voice_answers import _Harness as VoiceHarness
from work_lanes_projection import project_lane

LEAD = "fixture:v2-lead"
FD = "fixture:v2-desk"
OTHER = "fixture:v2-other"
RELAY = "fixture:v2-relay"
OPERATOR = {"operator_authenticated": True}
FUTURE = "2040-01-01T00:00:00Z"
SEEN = {"operator": True, "shared": True}  # Who may learn that the item is asked about.
SPEC = "spec_demo__span"


def seat_auth(stream, generation=None):
    return {"stream_id": stream, "token_verified": True, "session_generation": generation or stream}


@asynccontextmanager
async def questions(root):
    sessions = _FakeSessions({
        stream: {"visibility": "visible" if stream != FD else "hidden", "status": "open",
                 "session_generation": stream}
        for stream in (LEAD, FD, OTHER, RELAY)
    })
    binding = AsyncMock(return_value={"stream_id": FD, "generation": FD})
    broadcast = AsyncMock()
    notify = Notify(str(root / "notifications.db"), sessions=sessions, broadcast=broadcast,
                    assistant_binding=binding, assistant_stream_id="fixture:assistant")
    await notify.start()
    try:
        yield notify, broadcast
    finally:
        await notify.stop()


def ask_request(question_id="q-one", *, asker=LEAD, ttl=None):
    request = _ask(question_id, producer=asker)
    request["_auth_context"] = seat_auth(asker)
    request["envelope"]["spec_id"] = SPEC
    if ttl:
        request["envelope"]["ttl_seconds"] = ttl
    return request


async def ask(notify, *args, **kwargs):
    reply = await notify.wire_handlers()["prompt.ask"](ask_request(*args, **kwargs))
    assert reply["type"] == "prompt.ask.ok", reply
    return reply


async def snooze(notify, question_id="q-one", *, until=FUTURE, auth=OPERATOR):
    return await notify.prompt({"type": "prompt.snooze", "request_id": "snooze",
                                "question_id": question_id, "until": until, "_auth_context": auth})


@pytest.mark.asyncio
async def test_existing_database_adds_column_without_losing_rows(tmp_path):
    async with questions(tmp_path) as (notify, _):
        original = (await ask(notify, ttl=600))["question"]
        old_notification = await notify._db.call("get_notification", original["notification_id"])
    with closing(sqlite3.connect(tmp_path / "notifications.db")) as conn, conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_questions)")}
        if "snoozed_until" in columns:
            conn.execute("ALTER TABLE agent_questions DROP COLUMN snoozed_until")
    async with questions(tmp_path) as (notify, _):
        upgraded = await notify._db.call("get_agent_question", "q-one")
        assert upgraded == {**original, "snoozed_until": None}
        assert await notify._db.call("get_notification", original["notification_id"]) == old_notification
        with closing(sqlite3.connect(tmp_path / "notifications.db")) as conn:
            assert "snoozed_until" in {row[1] for row in conn.execute("PRAGMA table_info(agent_questions)")}


@pytest.mark.asyncio
@pytest.mark.parametrize("auth,asker", [
    (OPERATOR, LEAD), (seat_auth(FD), LEAD), (seat_auth(FD), FD),
])
async def test_operator_and_bound_desk_store_snooze_clear_ttl_and_broadcast(tmp_path, auth, asker):
    async with questions(tmp_path) as (notify, broadcast):
        original = await ask(notify, asker=asker, ttl=600)
        notification_id = original["question"]["notification_id"]
        broadcast.reset_mock()
        result = await snooze(notify, auth=auth)
        assert result["type"] == "prompt.snooze.ok", result
        question = await notify._db.call("get_agent_question", "q-one")
        assert (question["state"], question["snoozed_until"]) == ("open", FUTURE)
        notification = await notify._db.call("get_notification", notification_id)
        assert notification["ttl_seconds"] is None and notification["expires_at"] is None
        broadcast.assert_awaited_once()
        frame = broadcast.await_args.args[0]
        assert frame["type"] == "notification"
        assert frame["notification"]["notification_id"] == notification_id
        assert frame["notification"]["question"]["snoozed_until"] == FUTURE


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [
    seat_auth(LEAD), seat_auth(RELAY), seat_auth(OTHER), seat_auth(FD, "old-generation"),
])
async def test_snooze_refuses_asker_relay_other_seat_and_old_binding(tmp_path, auth):
    async with questions(tmp_path) as (notify, broadcast):
        original = await ask(notify, ttl=600)
        broadcast.reset_mock()
        reply = await snooze(notify, auth=auth)
        assert reply["error_code"] == "question_unauthorized", reply
        assert await notify._db.call("get_agent_question", "q-one") == original["question"]
        broadcast.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("elevated", [False, True])
async def test_real_socket_uses_the_existing_seat_operator_authority_flag(tmp_path, elevated):
    async with fixture(tmp_path, host="fixture") as (notify, _, comms, _, sessions, store):
        server = assemble_server(store=store, sessions=sessions, comms=comms, local_host="fixture",
                                 port=0, seat_operator_authority=elevated)
        server.notify = notify
        server.handlers.update(notify.wire_handlers())
        token = "disposable-snooze-token"
        try:
            await store.grant_stream_token("fixture", "v2-test", hashlib.sha256(token.encode()).hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)
            session = await store.fetch_session("fixture", "v2-test")
            request = ask_request(asker="fixture:v2-test")
            request["_auth_context"] = seat_auth("fixture:v2-test", session["session_generation"])
            assert (await notify.prompt(request))["type"] == "prompt.ask.ok"
            port = await server.bind()
            async with connect(f"ws://127.0.0.1:{port}", close_timeout=0) as ws:
                await ws.send(json.dumps({"type": "hello", "from_stream_id": "fixture:v2-test",
                                          "stream_token": token,
                                          "subscribe": {"snapshot": False, "mode": "rpc"}}))
                await ws.send(json.dumps({"type": "prompt.snooze", "request_id": "snooze",
                                          "question_id": "q-one", "until": FUTURE,
                                          "from_stream_id": "fixture:v2-test", "stream_token": token}))
                async with asyncio.timeout(5):
                    while True:
                        reply = json.loads(await ws.recv())
                        if reply.get("request_id") == "snooze":
                            break
            if elevated:
                assert reply["type"] == "prompt.snooze.ok", reply
            else:
                assert reply["error_code"] == "question_unauthorized", reply
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_past_malformed_closed_and_clear_or_replace(tmp_path):
    async with questions(tmp_path) as (notify, broadcast):
        original = await ask(notify, ttl=600)
        notification_id = original["question"]["notification_id"]
        original_notification = await notify._db.call("get_notification", notification_id)
        broadcast.reset_mock()
        for invalid in ("2020-01-01T00:00:00Z", "not a time", "2040-01-01", "2040-01-01T00:00:00",
                        "2040-01-01T00:00:00+05:00", "2040-01-01T12:30:45.123456xyzZ", 120):
            reply = await snooze(notify, until=invalid)
            assert reply["error_code"] == "prompt_invalid", reply
        assert await notify._db.call("get_agent_question", "q-one") == original["question"]
        assert await notify._db.call("get_notification", notification_id) == original_notification
        broadcast.assert_not_awaited()
        assert (await snooze(notify, until=None))["type"] == "prompt.snooze.ok"
        assert await notify._db.call("get_notification", notification_id) == original_notification
        broadcast.assert_not_awaited()

        fractional_z = "2040-01-01T12:30:45.123456Z"
        fractional = "2041-01-01T00:00:00.123456Z"
        for until, expected in ((FUTURE, FUTURE), (fractional_z, fractional_z),
                                (fractional.replace("Z", "+00:00"), fractional), (None, None)):
            assert (await snooze(notify, until=until))["type"] == "prompt.snooze.ok"
            assert (await notify._db.call("get_agent_question", "q-one"))["snoozed_until"] == expected
        assert [call.args[0]["notification"]["question"]["snoozed_until"]
                for call in broadcast.await_args_list] == [FUTURE, fractional_z, fractional, None]
        assert (await notify._db.call("get_notification", notification_id))["expires_at"] is None
        assert (await snooze(notify))["type"] == "prompt.snooze.ok"
        result = await notify.prompt({"type": "prompt.cancel", "question_id": "q-one",
                                      "_auth_context": OPERATOR})
        assert result["type"] == "prompt.cancel.ok"
        assert (result["question"]["state"], result["question"]["snoozed_until"]) == ("dismissed", None)
        assert result["notification"]["question"]["snoozed_until"] is None
        assert (await snooze(notify))["error_code"] == "question_terminal_state"


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"until": FUTURE},
    {"question_id": None, "until": FUTURE},
    {"question_id": 101, "until": FUTURE},
    {"question_id": "", "until": FUTURE},
    {"question_id": " q-one ", "until": FUTURE},
    {"question_id": "q-one"},
    {"question_id": "q-one", "until": FUTURE, "snoozed_until": None},
])
async def test_snooze_refuses_malformed_payload_without_touching_the_question(tmp_path, fields):
    async with questions(tmp_path) as (notify, broadcast):
        original = (await ask(notify, ttl=600))["question"]
        n_id = original["notification_id"]
        original_notification = await notify._db.call("get_notification", n_id)
        broadcast.reset_mock()
        result = await notify.prompt({"type": "prompt.snooze", "_auth_context": OPERATOR, **fields})
        assert result["error_code"] == "prompt_invalid", result
        assert await notify._db.call("get_agent_question", "q-one") == original
        assert await notify._db.call("get_notification", n_id) == original_notification
        broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_expiry_pass_returns_due_question_once_and_never_restores_ttl(tmp_path, monkeypatch):
    start = datetime.now(timezone.utc).replace(microsecond=0)
    clock = [start]
    stamp = lambda date: date.isoformat().replace("+00:00", "Z")
    monkeypatch.setattr("_shared.notifications_store._iso_now", lambda: stamp(clock[0]))
    async with questions(tmp_path) as (notify, broadcast):
        original = (await ask(notify, ttl=5))["question"]
        await ask(notify, "q-later", ttl=5)
        due = stamp(start + timedelta(minutes=1))
        assert (await snooze(notify, until=due))["type"] == "prompt.snooze.ok"
        assert (await snooze(notify, "q-later"))["type"] == "prompt.snooze.ok"
        broadcast.reset_mock()
        clock[0] = start + timedelta(seconds=6)
        await notify.expire_once()
        assert (await notify._db.call("get_agent_question", "q-one"))["snoozed_until"] == due
        broadcast.assert_not_awaited()
        clock[0] = start + timedelta(minutes=1)
        await notify.expire_once()
        await notify.expire_once()
        broadcast.assert_awaited_once()
        returned = broadcast.await_args.args[0]["notification"]
        assert returned["question"]["question_id"] == "q-one"
        assert returned["question"]["state"] == "open" and returned["question"]["snoozed_until"] is None
        assert (await notify._db.call("get_agent_question", "q-later"))["snoozed_until"] == FUTURE
        clock[0] += timedelta(days=30)
        await notify.expire_once()
        notification = await notify._db.call("get_notification", original["notification_id"])
        assert (notification["state"], notification["ttl_seconds"], notification["expires_at"]) == ("open", None, None)
        broadcast.assert_awaited_once()


@pytest.mark.asyncio
async def test_wire_lists_replay_and_needs_you_counts(tmp_path, monkeypatch):
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr("_shared.notifications_store._iso_now", lambda: clock[0].isoformat())
    async with questions(tmp_path) as (notify, broadcast):
        original = await ask(notify)
        assert original["question"]["snoozed_until"] is None
        assert original["notification"]["question"]["snoozed_until"] is None
        assert broadcast.await_args.args[0]["notification"]["question"]["snoozed_until"] is None
        clock[0] += timedelta(seconds=1)
        await ask(notify, "q-second")
        assert await notify.open_questions_by_spec() == {SPEC: {**SEEN, "count": 2, "first_question_id": "q-one"}}
        assert (await snooze(notify))["type"] == "prompt.snooze.ok"
        assert (await ask(notify))["question"]["snoozed_until"] == FUTURE
        duplicate = ask_request("q-duplicate")
        duplicate["envelope"]["dedup_key"] = original["question"]["dedup_key"]
        assert (await notify.prompt(duplicate))["error_code"] == "prompt_invalid"
        assert await notify.open_questions_by_spec() == {SPEC: {**SEEN, "count": 1, "first_question_id": "q-second"}}
        assert (await snooze(notify, "q-second"))["type"] == "prompt.snooze.ok"
        grouped = await notify.open_questions_by_spec()
        assert grouped == {SPEC: {**SEEN, "count": 0, "first_question_id": None}}
        lane = {"lane_id": "wl-1", "work_state": "paused", "version": 1, "_work_index_available": True,
                "_members": [{"spec_id": SPEC, "status": "blocked", "observation": {"quality": "fresh"}}]}
        projected = project_lane(lane, None, clock[0].isoformat(), all_members=True,
                                 sessions_by_stream={}, questions_by_spec=grouped)
        assert projected["activity"] == "blocked"
        assert projected["visibility_counts"]["needs_answer"] == 0
        assert projected["members"][0]["open_questions"] == {"count": 0, "first_question_id": None}

        listed = await notify.prompt({"type": "prompt.list", "open": True})
        assert {q["question_id"]: q["snoozed_until"] for q in listed["questions"]} == {
            "q-one": FUTURE, "q-second": FUTURE,
        }
        listed = await notify.notification({"type": "notification.list"})
        for cards in (listed["notifications"], await notify.snapshot_notifications()):
            assert {card["question"]["question_id"]: card["question"]["snoozed_until"]
                    for card in cards} == {"q-one": FUTURE, "q-second": FUTURE}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["prompt.answer", "notification.resolve", "voice_answer.answer"])
async def test_answers_use_existing_routes_while_snoozed(tmp_path, route):
    if route == "voice_answer.answer":
        async with VoiceHarness(tmp_path) as h:
            assert (await snooze(h.notify, "q-lead"))["type"] == "prompt.snooze.ok"
            await h.send([h.item("q-lead")])
            reply = await h.answer("q-lead")
            assert reply["type"] == "voice_answer.answer.ok", reply
            assert await h.state("q-lead") == "answered"
            assert (await h.notify._db.call("get_agent_question", "q-lead"))["snoozed_until"] is None
        return
    async with questions(tmp_path) as (notify, _):
        original = (await ask(notify))["question"]
        assert (await snooze(notify))["type"] == "prompt.snooze.ok"
        request = {"type": route, "selections": ["yes"], "_auth_context": OPERATOR}
        if route == "prompt.answer":
            request["question_id"] = "q-one"
        else:
            request.update(notification_id=original["notification_id"], action_kind="yes_no")
        reply = await notify.wire_handlers()[route](request)
        assert reply["type"] == f"{route}.ok", reply
        question = await notify._db.call("get_agent_question", "q-one")
        assert (question["state"], question["snoozed_until"]) == ("answered", None)
        assert reply["notification"]["question"]["snoozed_until"] is None


@pytest.mark.asyncio
async def test_composite_chat_answer_uses_existing_proxy_while_snoozed(tmp_path):
    async with questions(tmp_path) as (notify, _):
        request = ask_request()
        request["_auth_context"]["assistant_composite_question_proxy"] = True
        request["envelope"]["_assistant_composite_question_proxy"] = True
        assert (await notify.prompt(request))["type"] == "prompt.ask.ok"
        assert (await snooze(notify))["type"] == "prompt.snooze.ok"
        server = assemble_server(local_host="fixture")
        server.notify = notify
        reply = await server._assistant_question_answer("q-one", "Yes", {"_auth_context": OPERATOR})
        assert reply["ok"], reply
        question = await notify._db.call("get_agent_question", "q-one")
        assert (question["state"], question["snoozed_until"]) == ("answered", None)


@pytest.mark.asyncio
async def test_close_expires_snooze_and_handoff_moves_only_ordinary_questions(tmp_path):
    async with questions(tmp_path) as (notify, broadcast):
        await ask(notify)
        await ask(notify, "q-moves", asker=FD)
        # The handoff subsystem creates approvals directly through the notification store.
        approval = ask_request("q-stays", asker=FD)
        approval["envelope"].update(
            context=json.dumps({"schema": "HandoffModelChangeApprovalV1"}),
            dedup_key=None,
            producer_session_generation=FD,
        )
        await notify._db.call("create_agent_question", envelope=approval["envelope"], actions=approval["actions"])
        for qid in ("q-one", "q-moves", "q-stays"):
            assert (await snooze(notify, qid))["type"] == "prompt.snooze.ok"
        assert await notify.expire_questions_for_closed_producer(LEAD, generation=LEAD)
        expired = await notify._db.call("get_agent_question", "q-one")
        assert (expired["state"], expired["snoozed_until"]) == ("expired", None)
        expired_card = broadcast.await_args.args[0]["notification"]["question"]
        assert (expired_card["state"], expired_card["snoozed_until"]) == ("expired", None)
        listed = await notify.prompt({"type": "prompt.list"})
        assert next(q for q in listed["questions"] if q["question_id"] == "q-one")["snoozed_until"] is None
        assert await notify.transfer_questions_for_handoff(
            {"stream_id": FD, "session_generation": FD},
            {"stream_id": OTHER, "session_generation": OTHER},
        ) == 1
        moved = await notify._db.call("get_agent_question", "q-moves")
        stayed = await notify._db.call("get_agent_question", "q-stays")
        assert (moved["producer_stream_id"], moved["snoozed_until"], moved["state"]) == (OTHER, FUTURE, "open")
        assert stayed["producer_stream_id"] == FD
