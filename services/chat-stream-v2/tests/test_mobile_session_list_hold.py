"""A phone gets a new complete list at once when something it acts on changed,
otherwise the newest list after a short wait."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import server
from main import assemble_server
from test_broadcast_delivered_digest_dedupe import SendSpy, _settle, _sub

HOLD = 0.3


def _row(index: int, **fields: object) -> dict:
    return {"stream_id": f"hosta:s{index}", "host": "hosta", "session_name": f"s{index}", "provider": "claude",
            "visibility": "default", "session_kind": "ordinary", "session_generation": f"g{index}",
            "online": True, "working": False, "working_label": "", "last_text": "hello",
            "usage": {"tokens": 1}, "spec_binding_provenance": [{"spec_id": "x"}], "last_activity": "a", **fields}


@pytest.fixture
def fleet(monkeypatch):
    monkeypatch.setattr(server, "MOBILE_LIST_HOLD_S", HOLD)
    daemon = assemble_server()
    rows = [_row(index) for index in range(100)]
    daemon.sessions = SimpleNamespace(list_open=lambda: [dict(row) for row in rows])
    # A client outside the held group, such as the Web server, keeps every list.
    clients = {"phone": SendSpy(), "desktop": SendSpy()}

    def connect(name: str) -> SendSpy:
        ws = clients[name] = SendSpy()
        daemon._register_client(ws)
        _sub(daemon, ws, events_mode="summary" if name == "phone" else "full")
        if name == "phone":
            state = daemon._connection_diagnostics[ws]
            state.client_kind, state.client_metadata_source = "mobile", "verified_credential"
        return ws

    async def change(index: int | None = None, **fields: object) -> None:
        if index is not None:
            rows[index].update(fields)
        await daemon.broadcast({"type": "session.inventory", "sessions": daemon.sessions.list_open()})
        for ws in clients.values():
            await _settle(daemon, ws)

    return daemon, rows, clients, connect, change


def _lists(ws: SendSpy) -> list[list[dict]]:
    return [json.loads(frame)["sessions"] for frame in ws.sent]


def test_quiet_changes_wait_and_the_newest_list_arrives(fleet) -> None:
    daemon, _rows, clients, connect, change = fleet

    async def run() -> None:
        phone, desktop = connect("phone"), connect("desktop")
        await change()
        for step in range(5):
            await change(7, working_label=f"{step}s", last_text=f"step {step}", last_activity=str(step))
        assert len(phone.sent) == 1
        assert len(desktop.sent) == 6
        await asyncio.sleep(HOLD + 0.1)
        assert [rows[7]["last_text"] for rows in _lists(phone)] == ["hello", "step 4"]
        await asyncio.sleep(HOLD + 0.1)
        assert len(phone.sent) == 2, "nothing is sent when nothing changed"
        await daemon.close()

    asyncio.run(run())


@pytest.mark.parametrize("fields", [
    {"working": True, "working_turn_started_ms": 5}, {"bootstrap_state": "ready"}, {"pane_status": "dead"},
    {"host_status": "offline"}, {"display_name": "New"}, {"online": False}, {"question": {"id": "q"}},
    {"pending": True}, {"status_card": {"goal": "g"}}, {"session_generation": "next"}, {"visibility": "visible"},
    {"role": "lead"}, {"capabilities": {"pane": True}}, {"session_kind": "other"},
])
def test_what_the_phone_acts_on_never_waits(fleet, fields) -> None:
    daemon, _rows, _clients, connect, change = fleet

    async def run() -> None:
        phone = connect("phone")
        await change()
        await change(3, last_text="held")
        assert len(phone.sent) == 1
        await change(3, **fields)
        assert len(phone.sent) == 2
        assert _lists(phone)[1][3]["last_text"] == "held"
        await daemon.close()

    asyncio.run(run())


def test_a_chat_that_comes_or_goes_never_waits(fleet) -> None:
    daemon, rows, _clients, connect, change = fleet

    async def run() -> None:
        phone = connect("phone")
        await change()
        rows.append(_row(100))
        await change()
        del rows[0]
        await change()
        assert [len(sessions) for sessions in _lists(phone)] == [100, 101, 100]
        await daemon.close()

    asyncio.run(run())


def test_a_held_list_is_built_when_it_is_sent(fleet) -> None:
    daemon, rows, _clients, connect, change = fleet

    async def run() -> None:
        phone = connect("phone")
        await change()
        await change(1, last_text="held")
        rows[1]["working"] = True  # changed after the list was held, not announced yet
        await asyncio.sleep(HOLD + 0.1)
        assert _lists(phone)[-1][1]["working"] is True
        assert len(phone.sent) == 2
        await daemon.close()

    asyncio.run(run())


def test_a_dropped_phone_leaves_nothing_behind_and_a_new_one_starts_at_once(fleet) -> None:
    daemon, _rows, _clients, connect, change = fleet

    async def run() -> None:
        phone = connect("phone")
        await change()
        await change(1, last_text="held")
        daemon._unregister_client(phone)
        assert not daemon._mobile_list_held and not daemon._mobile_list_sent
        again = connect("phone")
        await change(1, last_text="after")
        assert _lists(again)[0][1]["last_text"] == "after"
        await asyncio.sleep(HOLD + 0.1)
        assert len(phone.sent) == 1
        await daemon.close()

    asyncio.run(run())


@pytest.mark.parametrize("last", [{"last_text": "last"}, {"working": True}])
def test_a_phone_whose_last_list_could_not_be_sent_is_disconnected(fleet, last) -> None:
    daemon, _rows, _clients, connect, change = fleet

    async def run() -> None:
        phone = connect("phone")
        closed = []

        async def close(**kwargs: object) -> None:
            closed.append(kwargs)

        async def fail(_frame: str) -> None:
            raise RuntimeError("injected")

        await change()
        phone.close, phone.send = close, fail
        await change(1, **last)  # nothing changes after this one
        await asyncio.sleep(HOLD + 0.1)
        assert closed == [{"code": 1011, "reason": "send_failed"}]
        again = connect("phone")
        await change()
        assert next(iter(last.items())) in _lists(again)[0][1].items()
        await daemon.close()

    asyncio.run(run())


def test_a_phone_whose_held_list_could_not_be_built_is_disconnected(fleet) -> None:
    daemon, _rows, _clients, connect, change = fleet

    async def run() -> None:
        phone = connect("phone")
        closed = []

        async def close(**kwargs: object) -> None:
            closed.append(kwargs)

        phone.close = close
        await change()
        await change(1, last_text="held")  # nothing changes after this one
        build = daemon.sessions.list_open

        def fail() -> list[dict]:
            raise RuntimeError("injected")

        daemon.sessions.list_open = fail
        await asyncio.sleep(HOLD + 0.1)
        assert closed == [{"code": 1011, "reason": "session_list_failed"}]
        assert phone not in daemon._clients and not daemon._mobile_list_held
        daemon.sessions.list_open = build
        again = connect("phone")
        await change()
        assert _lists(again)[0][1]["last_text"] == "held"
        await daemon.close()

    asyncio.run(run())


def test_the_phone_list_leaves_out_what_the_app_never_reads(fleet) -> None:
    daemon, _rows, clients, connect, change = fleet

    async def run() -> None:
        phone, desktop = connect("phone"), connect("desktop")
        await change()
        row = _lists(phone)[0][0]
        assert not {"usage", "spec_binding_provenance", "last_activity"} & set(row)
        assert row["last_text"] == "hello"
        assert _lists(desktop)[0][0]["usage"]
        await daemon.close()

    asyncio.run(run())
