"""Desk changes one person's dashboard list without editing the shared catalog."""
import json
import os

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
