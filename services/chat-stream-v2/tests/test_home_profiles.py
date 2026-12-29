"""Two full phone logins share the desk and threads, with an optional named Home view."""
import json

import pytest

from smoke.test_connection_logging_socket import _connection
from test_advisor_rule_forward import operator, seat
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, _run
from test_assistant_thread_origins import history
from test_thread_home_route import (classify, desk_answer, desk_line, home, mark,
                                    query, reply, say, switch)
from test_thread_start import START, clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock", "legacy_home_decisions")


def paired(tmp_path, monkeypatch, scenario):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await home(h, monkeypatch)
        await switch(h, "on")
        async with clients(h, tmp_path) as (_, (first_id, first)):
            issue = h.server.operator_credential_registry.issue
            second_id, second = issue("pentacle-mobile")
            _, unnamed = issue("pentacle-mobile")
            monkeypatch.setenv("PENTACLE_HOME_PROFILES", json.dumps({
                "primary": "River", "logins": {first_id: "River", second_id: "Brook"},
            }))
            await scenario(h, first, second, unnamed)

    _run(tmp_path, journey, front_desk=True)


async def profile(h, envelope):
    async with _connection(h.server) as socket:
        frames = await socket.hello(envelope=envelope, subscribe={
            "snapshot": True, "events_mode": "summary", "assistant_composite_v1": True,
        }, capabilities={"assistant_composite_v1": True})
        assert frames[-1]["type"] == "snapshot"
        return frames[-1].get("home_profile")


def test_profile_and_hidden_boards_survive_reconnect_for_only_one_login(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        assert await profile(h, unnamed) is None
        assert await profile(h, first) == {"name": "River", "primary": True, "hidden_boards": []}
        assert await profile(h, second) == {"name": "Brook", "primary": False, "hidden_boards": []}
        async with seat(h, SEAT_A) as desk:
            saved = await desk("dashboard.visibility", person="Brook", hidden_boards=["design", "weather"])
            assert saved.get("type") == "dashboard.visibility.ok", saved
            rejected = await desk("dashboard.visibility", person="Brook", hidden_boards=["invalid\nboard"])
            assert rejected["type"] != "dashboard.visibility.ok"
        assert (await profile(h, second))["hidden_boards"] == ["design", "weather"]
        assert (await profile(h, first))["hidden_boards"] == []
        async with operator(h, unnamed) as legacy:
            denied = await legacy.rpc("home.dashboards", hidden_boards=[])
            assert denied["type"] != "home.dashboards.ok"
        async with seat(h, SEAT_A) as desk:
            await desk("dashboard.visibility", person="Brook", hidden_boards=[])
        assert (await profile(h, second))["hidden_boards"] == []

    paired(tmp_path, monkeypatch, check)


def test_sender_is_verified_before_dispatch_and_retained_for_thread_inputs(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with operator(h, second) as phone:
            row, _ = await say(h, phone, "original", home_sender="River")
            assert row["actor_stream_id"].startswith("operator:")
            assert row["body"] == "Which blue?"
            payload = json.loads(row["route_json"])
            assert "Brook" in payload["direct_envelope"]["wire_body"]
            item = await phone.rpc(START, request_id="new-topic", input="A thread")
            assert item.get("thread_id"), item
            record, = await query(h, "SELECT event_json FROM session_event_tail WHERE stream_id=? AND identity=?",
                                  "thread:" + item["thread_id"], "assistant-input:new-topic")
            assert json.loads(record["event_json"])["raw"]["home_sender"] == "Brook"
        async with operator(h, first) as other:
            events = await history(other)
            original, = [e for e in events if e.get("message_id") == "original"]
            assert original["raw"]["home_sender"] == "Brook"
            overview = await other.rpc("thread_ledger.thread.list", overview=True, include_context=True)
            assert h.thread in {item["thread_id"] for item in overview["threads"]}

    paired(tmp_path, monkeypatch, check)


def test_direct_and_linked_replies_keep_the_sender_even_on_new_history_reads(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with operator(h, first) as a, operator(h, second) as b:
            direct = await desk_line(h, a, "direct")
            # Socket fixtures count requests locally. Real phones send distinct IDs.
            row, own = await say(h, b, "one", request_id="second-phone-one")
            result = await classify(h, row, own, mark(h.thread))
            assert [item["message_id"] for item in result["delegated"]] == ["one"]
            linked = await reply(h, "final")
        async with operator(h, unnamed) as reader:
            rows = {event.get("message_id"): event["raw"]
                    for event in await history(reader, include_thread_origins=True) if event.get("message_id")}
            assert rows["direct"].get("home_sender") == "River"
            assert rows["one"].get("home_sender") == "Brook"
            assert rows[direct]["home_people"] == ["River"]
            linked_row = rows["publication:" + linked["publication_key"]]
            assert linked_row["home_people"] == ["Brook"]
            assert linked_row["thread_origin"]["thread_id"] == h.thread

    paired(tmp_path, monkeypatch, check)


def test_joint_reply_has_two_recipients_and_one_publication(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with operator(h, first) as a, operator(h, second) as b:
            row, own = await say(h, a, "first")
            await say(h, b, "second", request_id="second-phone-two")
            await classify(h, row, own, mark(), second={"tags": ["thread:" + own], **mark()})
            await desk_answer(h, row, reply_to_message_ids=["first", "second"])
            joint, = [event for event in await history(a) if event.get("reply_to_message_ids")]
            assert sorted(joint["raw"].get("home_people", [])) == ["Brook", "River"]

    paired(tmp_path, monkeypatch, check)


def test_unnamed_login_keeps_the_shared_journey(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with operator(h, unnamed) as legacy:
            published = await desk_line(h, legacy, "ordinary")
            rows = {event.get("message_id"): event for event in await history(legacy)}
            assert "home_sender" not in rows["ordinary"]["raw"]
            assert rows[published]["reply_to_message_id"] == "ordinary"
            assert await profile(h, unnamed) is None

    paired(tmp_path, monkeypatch, check)


@pytest.mark.parametrize("surface", ["home", "thread"])
def test_first_input_updates_the_connected_phone_without_rejoining(tmp_path, monkeypatch, surface):
    async def check(h, first, second, unnamed):
        async with _connection(h.server) as brook, _connection(h.server) as river:
            for socket, credential in ((brook, second), (river, first)):
                frames = await socket.hello(envelope=credential, subscribe={
                    "snapshot": True, "events_mode": "summary", "assistant_composite_v1": True,
                }, capabilities={"assistant_composite_v1": True})
                assert "first_seq" not in frames[-1]["home_profile"]

            if surface == "thread":
                result = await brook.rpc("thread_ledger.thread.append.v2", thread_id=h.thread,
                                         request_id="thread-first", input="First message")
                assert result.get("state") == "saved", result
                row, = await query(h, "SELECT event_id FROM v2_assistant_composite_routes "
                                   "WHERE stream_id=? AND dispatch_id=?", "thread:" + h.thread, result["dispatch_id"])
            else:
                row, _ = await say(h, brook, "home-first")
            seq = row["event_id"]
            assert await query(h, "SELECT v FROM kv WHERE k='home.started:Brook'") == [{"v": str(seq)}]

            # A second admission must neither move the floor nor publish it to another name.
            await say(h, brook, "next-input", request_id="next-transport")
            for socket in (brook, river):
                await socket.send({"type": "ping"})
                while (await socket.recv())["type"] != "pong":
                    pass

            def starts(socket):
                return [frame for frame in map(json.loads, socket.received) if frame["type"] == "home.started"]

            assert starts(river) == []
            assert starts(brook) == [{"type": "home.started", "name": "Brook", "first_seq": seq}]

    paired(tmp_path, monkeypatch, check)
