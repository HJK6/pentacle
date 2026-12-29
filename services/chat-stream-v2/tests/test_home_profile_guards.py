"""Profile names select views, never establish authority or change an existing receipt."""
import asyncio
import json
import os

import pytest

import home_profiles
from smoke.test_connection_logging_socket import _connection
from test_advisor_rule_forward import closed_as_revoked, operator, seat
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, _run
from test_home_profiles import paired, profile
from test_question_contract_d3 import _ask
from test_thread_assets import protected_home, setup
from test_thread_home_route import desk_line, history, query, say

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_profile_is_not_a_wire_identity(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with operator(h, second) as writer:
            for field in ("name", "credential_id", "home_profile", "home_sender"):
                refused = await writer.rpc("home.dashboards", hidden_boards=["design"], **{field: "River"})
                assert refused["type"] != "home.dashboards.ok"
            await say(h, writer, "original")
            retry = await writer.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="original",
                                     message="Which blue?", request_id="retry", thread_home_v2=True,
                                     protected_home_v1=True)
            assert retry.get("receipt_id"), retry
        async with operator(h, first) as other:
            denied = await other.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="original",
                                     message="Which blue?", request_id="other", thread_home_v2=True,
                                     protected_home_v1=True)
            assert not denied.get("receipt_id")
            original, = [item for item in await history(other) if item.get("message_id") == "original"]
            assert original["raw"]["home_sender"] == "Brook"
        reconnected = await profile(h, second)
        assert reconnected["first_seq"] == original["daemon_seq"]
        assert reconnected["hidden_boards"] == []
        assert await profile(h, unnamed) is None

    paired(tmp_path, monkeypatch, check)


def test_revocation_stops_queued_and_new_person_updates(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        registry = h.server.operator_credential_registry
        config = json.loads(os.environ["PENTACLE_HOME_PROFILES"])
        retired_id = next(key for key, name in config["logins"].items() if name == "Brook")
        live_id, control = registry.issue("pentacle-mobile")
        config["logins"][live_id] = "Brook"
        monkeypatch.setenv("PENTACLE_HOME_PROFILES", json.dumps(config))

        async with _connection(h.server) as retired, _connection(h.server) as live:
            for client, login in ((retired, second), (live, control)):
                frames = await client.hello(envelope=login, subscribe={
                    "snapshot": True, "events_mode": "summary", "assistant_composite_v1": True,
                }, capabilities={"assistant_composite_v1": True})
                assert frames[-1]["home_profile"]["name"] == "Brook"

            # The first update is already queued when the login is retired.
            async with seat(h, SEAT_A) as desk:
                async with h.server._client_send_locks[retired.peer]:
                    saved = await desk("dashboard.visibility", person="Brook", hidden_boards=["design"])
                    assert saved["type"] == "dashboard.visibility.ok"
                    registry.revoke(retired_id)
            row, _ = await say(h, live, "first-after-retirement")
            await h.server.broadcast({"type": "chat.event", "event": {
                "stream_id": COMPOSITE_CHAT, "kind": "ASSIST_TEXT", "message_id": "personal-reply",
                "raw": {"home_people": ["Brook"]},
            }})
            await h.server.broadcast({"type": "notification", "notification": {
                "notification_id": "personal-card", "home_people": ["Brook"],
            }})
            # Order the barrier behind all broadcasts in this client's writer queue.
            h.server._enqueue(live.peer, "pong", '{"type":"pong"}')
            while (await live.recv())["type"] != "pong":
                pass
            await closed_as_revoked(retired)

            def updates(client):
                return [f for f in map(json.loads, client.received)
                        if f["type"] in ("dashboard.visibility.changed", "home.started")
                        or (f.get("event") or {}).get("message_id") == "personal-reply"
                        or (f.get("notification") or {}).get("notification_id") == "personal-card"]

            boards, start, reply, card = updates(live)
            assert reply["type"] == "chat.event" and card["type"] == "notification"
            assert boards["hidden_boards"] == ["design"]
            assert boards["boards_revision"] == saved["boards_revision"]
            assert start == {"type": "home.started", "name": "Brook", "first_seq": row["event_id"]}
            assert updates(retired) == [], "retired login received personal updates"

    paired(tmp_path, monkeypatch, check)


@pytest.mark.usefixtures("legacy_home_decisions")
def test_retirement_during_live_home_projection(tmp_path, monkeypatch):
    # desk_line seeds the earlier protocol for a stored desk publication.
    _retirement_during_projection(tmp_path, monkeypatch, current=False)


def test_retirement_during_linked_home_projection(tmp_path, monkeypatch):
    _retirement_during_projection(tmp_path, monkeypatch, current=True)


def _retirement_during_projection(tmp_path, monkeypatch, *, current):
    async def check(h, first, second, unnamed):
        async with operator(h, second) as sender:
            if current:
                from test_home_result import deliver, first as lead_reply
                await deliver(h, sender, monkeypatch, ongoing=False)
                await lead_reply(h)
                answer, = [item for item in await history(sender, include_thread_origins=True)
                           if item.get("reply_to_message_id") == "build"]
                assert answer["raw"]["thread_origin"]["handover"] is True
                key = answer["message_id"]
            else:
                key = await desk_line(h, sender, "original", h.thread)
            event, = [item for item in await history(sender) if item.get("message_id") == key]
            assert event["raw"]["home_people"] == ["Brook"]

        registry = h.server.operator_credential_registry
        config = json.loads(os.environ["PENTACLE_HOME_PROFILES"])
        retired_id = next(key for key, name in config["logins"].items() if name == "Brook")
        live_id, control = registry.issue("pentacle-mobile")
        config["logins"][live_id] = "Brook"
        monkeypatch.setenv("PENTACLE_HOME_PROFILES", json.dumps(config))

        projecting, resume = asyncio.Event(), asyncio.Event()
        project = h.server.thread_ledger.live_publication

        async def pause_for_retirement(row, auth):
            if auth["credential_id"] == retired_id and row["message_id"] == key:
                projecting.set()
                await resume.wait()
            return await project(row, auth)

        monkeypatch.setattr(h.server.thread_ledger, "live_publication", pause_for_retirement)
        async with operator(h, second) as retired, operator(h, control) as live:
            await h.server.broadcast({"type": "chat.event", "event": event})
            try:
                await asyncio.wait_for(projecting.wait(), timeout=5)
                registry.revoke(retired_id)
            finally:
                resume.set()

            def replies(client):
                return [frame["event"] for frame in map(json.loads, client.received)
                        if frame["type"] == "chat.event" and frame["event"].get("message_id") == key]

            h.server._enqueue(live.peer, "pong", '{"type":"pong"}')
            while (await live.recv())["type"] != "pong":
                pass
            await closed_as_revoked(retired)
            delivered, = replies(live)
            assert delivered["raw"]["home_people"] == ["Brook"]
            assert replies(retired) == [], "retired login received projected Home reply"
            if current:
                refreshed, = [item for item in await history(live, include_thread_origins=True)
                              if item.get("message_id") == key]
                assert refreshed["raw"]["thread_origin"] == answer["raw"]["thread_origin"]
                async with _connection(h.server) as retry:
                    frames = await retry.hello(envelope=second, subscribe={"snapshot": True},
                                               capabilities={"assistant_composite_v1": True})
                    assert frames[-1]["type"] == "hello.error" and key not in json.dumps(frames)

    paired(tmp_path, monkeypatch, check)


def test_posts_do_not_start_history_and_replies_use_frozen_senders(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        people = ["Brook", "River"]
        assert await h.store.submit(lambda c: home_profiles.started(c, people)) == ["River"]
        async with operator(h, second) as writer:
            await say(h, writer, "original")
        assert await h.store.submit(lambda c: home_profiles.started(c, people)) == people
        config = json.loads(os.environ["PENTACLE_HOME_PROFILES"])
        config["logins"] = {key: "River" for key in config["logins"]}
        monkeypatch.setenv("PENTACLE_HOME_PROFILES", json.dumps(config))
        assert await h.store.submit(lambda c: home_profiles.recipients(c, COMPOSITE_CHAT, ["original"])) == ["Brook"]
        with pytest.raises(ValueError, match="home_source_unavailable"):
            await h.store.submit(lambda c: home_profiles.recipients(c, COMPOSITE_CHAT, ["missing"]))
        assert len(await query(h, "SELECT * FROM kv WHERE k LIKE 'home.started:%'")) == 1

    paired(tmp_path, monkeypatch, check)


def test_desk_card_replays_with_its_source_but_cannot_be_readdressed(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_HOME_PROFILES", json.dumps({
        "primary": "River", "logins": {"example": "River", "another": "Brook"},
    }))

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (_, notify, _):
            home = await protected_home(h, tmp_path, monkeypatch)
            notify._assistant_binding = h.composite.binding
            notify._assistant_stream_id = COMPOSITE_CHAT
            auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            ask = dict(_ask("q-public", producer=SEAT_A), thread_id=home, _auth_context=auth)
            ask["envelope"].update(home_message_ids=["opening"], _home_recipients=["Brook"])
            first = await notify.prompt(ask)
            assert first["type"] == "prompt.ask.ok", first
            assert first["notification"]["home_people"] == ["River"]
            again = await notify.prompt(ask)
            assert again["notification"]["notification_id"] == first["notification"]["notification_id"]
            assert again["notification"]["home_people"] == ["River"]
            changed = dict(ask["envelope"])
            del changed["home_message_ids"]
            changed["home_people"] = ["Brook"]
            result = await notify.prompt(dict(ask, envelope=changed))
            assert result["type"] == "prompt.error"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("address", ["message", "named", "unaddressed"])
def test_view_card_keeps_the_verified_home_on_replay(tmp_path, monkeypatch, address):
    from test_secret_reveal import ViewStore, _view_ask
    from test_thread_assets import services

    async def check(h, first, second, unnamed):
        async with operator(h, second) as writer:
            _, home = await say(h, writer, "second-input")
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        async with services(h, tmp_path) as (notify, _):
            notify._assistant_binding = h.composite.binding
            notify._assistant_stream_id = COMPOSITE_CHAT
            notify._secret_view_enabled = lambda: True
            store = notify._secret_view_store = ViewStore()
            ask = dict(_view_ask(producer=SEAT_A, generation=h.gen[SEAT_A]), thread_id=home, _auth_context=h.desk)
            route = {"message": {"home_message_ids": ["second-input"]},
                     "named": {"home_people": ["Brook"]}, "unaddressed": {}}[address]
            ask["envelope"].update(route, _home_recipients=["River", "Brook"])
            initial = await notify.prompt(ask)
            assert initial["type"] == "prompt.ask.ok", initial.get("error_code")
            expected = ["Brook"] if route else None
            assert initial["notification"].get("home_people") == expected, "wrong Home for view card"
            again = await notify.prompt(ask)
            assert again["type"] == "prompt.ask.ok"
            assert again["notification"]["notification_id"] == initial["notification"]["notification_id"]
            assert again["notification"].get("home_people") == expected
            changed = dict(ask["envelope"], home_people=["River"])
            changed.pop("home_message_ids", None)
            retry = await notify.prompt(dict(ask, envelope=changed))
            assert retry["type"] == "prompt.error", "view card changed audience on retry"
            assert store.reads == []

    paired(tmp_path, monkeypatch, check)
