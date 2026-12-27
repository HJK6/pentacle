"""Desk changes one person's dashboard list without editing the shared catalog."""
import asyncio
import json
import os
import threading

import pytest

from smoke.test_connection_logging_socket import _connection
from test_advisor_rule_forward import operator, seat
from test_assistant_composite_addressing import SEAT_A, SEAT_B
from test_home_profiles import paired, profile

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
VERB = "dashboard.visibility"


def test_desk_reads_replaces_and_clears_one_person_live(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with seat(h, SEAT_A) as desk:
            initial = await desk(VERB, person="Brook")
            assert initial["type"] == "dashboard.visibility.ok"
            assert initial["hidden_boards"] == []
            web_id, web = h.server.operator_credential_registry.issue("pentacle")
            config = json.loads(os.environ["PENTACLE_HOME_PROFILES"])
            config["logins"][web_id] = "Brook"
            monkeypatch.setenv("PENTACLE_HOME_PROFILES", json.dumps(config))
            async with _connection(h.server) as phone, _connection(h.server) as browser:
                for client, login in ((phone, second), (browser, web)):
                    frames = await client.hello(envelope=login, subscribe={"snapshot": True, "events_mode": "summary"})
                    assert frames[-1]["type"] == "snapshot"
                    key = "home_profile" if client is phone else "dashboard_visibility"
                    assert frames[-1][key]["hidden_boards"] == []
                ids = ["design", "weather"]
                saved = await desk(VERB, person="Brook", hidden_boards=["weather", "design", "design"])
                assert saved["hidden_boards"] == ids
                for client in (phone, browser):
                    frame = await client.recv()
                    while frame["type"] != "dashboard.visibility.changed":
                        frame = await client.recv()
                    assert frame["hidden_boards"] == ids
                    assert frame["boards_revision"] == saved["boards_revision"]
                    assert "person" not in frame
                assert (await desk(VERB, person="Brook"))["hidden_boards"] == ids
            assert (await profile(h, second))["hidden_boards"] == ids
            async with _connection(h.server) as browser:
                snapshot = (await browser.hello(envelope=web, subscribe={"snapshot": True, "events_mode": "summary"}))[-1]
                assert snapshot["dashboard_visibility"]["hidden_boards"] == ids
                assert "home_profile" not in snapshot
            assert (await profile(h, first))["hidden_boards"] == []
            assert await profile(h, unnamed) is None
            for bad in ({"person": "Unknown"}, {"person": "Brook", "hidden_boards": ["bad\nboard"]}):
                assert (await desk(VERB, **bad))["type"] != "dashboard.visibility.ok"
            assert (await desk(VERB, person="Brook"))["hidden_boards"] == ids
            assert (await desk(VERB, person="Brook", hidden_boards=[]))["hidden_boards"] == []
            assert (await profile(h, second))["hidden_boards"] == []

    paired(tmp_path, monkeypatch, check)


def test_phone_has_no_dashboard_write_command(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with operator(h, second) as phone:
            reply = await phone.rpc("home.dashboards", hidden_boards=["design"])
            assert reply["type"] != "home.dashboards.ok"
            assert (await phone.rpc(VERB, person="Brook", hidden_boards=["design"]))["type"] != "dashboard.visibility.ok"
        assert (await profile(h, second))["hidden_boards"] == []

    paired(tmp_path, monkeypatch, check)


def test_other_seat_cannot_change_a_dashboard_list(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with seat(h, SEAT_B) as other:
            assert (await other(VERB, person="Brook", hidden_boards=["design"]))["type"] != "dashboard.visibility.ok"
        assert (await profile(h, second))["hidden_boards"] == []

    paired(tmp_path, monkeypatch, check)


def test_old_desk_loses_read_and_write_on_rebind(tmp_path, monkeypatch):
    async def check(h, first, second, unnamed):
        async with seat(h, SEAT_A) as old, seat(h, SEAT_B) as current:
            assert (await old(VERB, person="Brook"))["type"] == "dashboard.visibility.ok"
            await h.move_to_b()
            for fields in ({}, {"hidden_boards": ["design"]}):
                assert (await old(VERB, person="Brook", **fields))["type"] != "dashboard.visibility.ok"
            assert (await current(VERB, person="Brook"))["hidden_boards"] == []

    paired(tmp_path, monkeypatch, check)


def test_web_hello_keeps_concurrent_dashboard_change(tmp_path, monkeypatch):
    import home_profiles
    import test_send_semantics
    from store import Store

    # An in-memory store serializes even feature reads on the writer.
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "boards.db")))

    async def check(h, first, second, unnamed):
        web_id, web = h.server.operator_credential_registry.issue("pentacle")
        config = json.loads(os.environ["PENTACLE_HOME_PROFILES"])
        config["logins"][web_id] = "Brook"
        monkeypatch.setenv("PENTACLE_HOME_PROFILES", json.dumps(config))
        async with seat(h, SEAT_A) as desk, _connection(h.server) as browser:
            loop = asyncio.get_running_loop()
            captured = loop.create_future()
            resume = threading.Event()
            boards = home_profiles._boards
            dispatch = h.server._dispatch

            def hold_first_read(conn, name):
                selection = boards(conn, name)
                if name == "Brook" and not captured.done():
                    ordered = threading.current_thread() is h.store._thread
                    loop.call_soon_threadsafe(captured.set_result, ordered)
                    assert resume.wait(5)
                return selection

            async def dispatch_during_hello(raw, **kwargs):
                # The writer cannot commit while its own read is held. Let it
                # proceed once the concurrent request reaches the daemon.
                if json.loads(raw).get("type") == VERB and captured.result():
                    resume.set()
                return await dispatch(raw, **kwargs)

            monkeypatch.setattr(home_profiles, "_boards", hold_first_read)
            monkeypatch.setattr(h.server, "_dispatch", dispatch_during_hello)
            hello = asyncio.create_task(browser.hello(
                envelope=web, subscribe={"snapshot": True, "events_mode": "summary"}))
            try:
                await asyncio.wait_for(captured, 3)
                saved = await desk(VERB, person="Brook", hidden_boards=["design"])
                assert saved["type"] == "dashboard.visibility.ok"
            finally:
                resume.set()
                frames = await hello

            # Like the Web client, ignore frames before the first snapshot.
            assert frames[-1]["type"] == "snapshot"
            visible = frames[-1]["dashboard_visibility"]
            # A second save marks the end of the first change on this socket.
            # Do not count the marker itself as repairing the initial view.
            marker = await desk(VERB, person="Brook", hidden_boards=[])
            assert marker["boards_revision"] == saved["boards_revision"] + 1
            while True:
                update = await browser.recv()
                if update["type"] != "dashboard.visibility.changed":
                    continue
                if update["boards_revision"] == marker["boards_revision"]:
                    break
                visible = update
            assert visible["hidden_boards"] == saved["hidden_boards"] == ["design"], "stale Web dashboard"
            assert visible["boards_revision"] == saved["boards_revision"]
        assert (await profile(h, first))["hidden_boards"] == []

    paired(tmp_path, monkeypatch, check)
