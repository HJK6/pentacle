"""Exercise authenticated item deferrals through dispatch and tracking delivery."""
import hashlib
import json
import sqlite3

import pytest

from _shared.operator_auth import ConnectionTrust
from store import STREAM_TOKEN_HASH_VERSION
from test_operator_wait_blocked_idle import CAUSE, FD, STALE, STOPPED, seed_blocked, timestamp, tracking_clock, write_fixture
from test_work_item_reminder_routing import LEAD, record_recipient_input, sweep
from test_work_item_tracking import FIRST, dispatch, instance, isolated_config, notices
from test_work_lane_alert_sink import adopt
from test_work_lane_progress_socket import cli_call


class LocalPeer:
    remote_address = ("127.0.0.1", 12345)


async def grant(s, stream_id):
    host, name = stream_id.split(":", 1)
    token = "test-deferral-" + name
    assert await s.store.grant_stream_token(host, name, hashlib.sha256(token.encode()).hexdigest(),
                                            STREAM_TOKEN_HASH_VERSION) == "ok"
    return token


async def request(s, *, stream=FD, token=None, **fields):
    msg = {"type": "work.defer", "request_id": "defer-journey", "spec_id": FIRST, "from_stream_id": stream,
           "stream_token": token, **fields}
    return (await s.server._dispatch(json.dumps(msg), websocket=LocalPeer()))[0]


@pytest.mark.asyncio
async def test_deferral_fences_pending_notice_and_resumes_at_due(tmp_path, monkeypatch, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        digest = hashlib.sha256(b"fixture-lane-token").hexdigest()
        assert await s.store.grant_stream_token("fixture", "v2-lead", digest, STREAM_TOKEN_HASH_VERSION) == "ok"
        await seed_blocked(s, tracking_clock[0])
        await sweep(s, tracking_clock)
        first, = await notices(s)
        assert first["meta"]["tracking_causes"][0]["condition"] == CAUSE
        expires = tracking_clock[0] + 600
        s.server.port = 0
        s.server.blobs = None
        port = await s.server.bind()
        try:
            result = await cli_call(port, tmp_path, "defer", FIRST, "--until", timestamp(expires),
                                    "--reason", "Waiting for a supplier.", command="work", stream_id=LEAD)
        finally:
            await s.server.close()
        assert result["type"] == "work.defer.ok", result
        assert await dispatch(s) == 0
        assert inputs == []
        tracking_clock[0] = expires - 1
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0
        tracking_clock[0] = expires
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        old, due = await notices(s)
        assert old["terminal_at"] and not old["delivered_at"]
        assert due["meta"]["occurrence"] != old["meta"]["occurrence"]
        assert f"Deferred by {LEAD} until {timestamp(expires)}. Now due. Waiting for a supplier." in inputs[0][1]


@pytest.mark.asyncio
async def test_deferral_authentication_time_bounds_and_clear(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="behind")
        await seed_blocked(s, tracking_clock[0])
        outsider = "fixture:outside"
        await s.server.sessions.open("fixture", "outside", provider="codex", role="lead")
        outside_token = await grant(s, outsider)
        desk_token = await grant(s, FD)
        now = tracking_clock[0]
        limit = now + 14 * 86400
        args = {"until": timestamp(limit), "reason": "Waiting for a supplier."}
        denied = await request(s, stream=outsider, token=outside_token, **args)
        assert denied["error_code"] == "work_deferral_unauthorized", denied
        denied = await request(s, _auth_context={"operator_authenticated": True}, **args)
        assert denied["error_code"] == "work_deferral_unauthorized", denied
        for invalid in ({"until": timestamp(now)}, {"until": timestamp(limit + 1)}, {"reason": "  "},
                        {"until": "2026-12-09T12:00:00"}):
            reply = await request(s, token=desk_token, **(args | invalid))
            assert reply["error_code"] == "work_deferral_invalid", reply
        assert (await request(s, token=desk_token, **args))["type"] == "work.defer.ok"
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0
        assert (await request(s, token=desk_token, clear=True))["type"] == "work.defer.ok"
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        assert "Deferred by" not in (await notices(s))[-1]["body"]


@pytest.mark.asyncio
async def test_fresh_status_transition_ends_deferral_without_waiting_for_sweep(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="behind")
        previous = await write_fixture(s, tmp_path, tracking_clock[0] - STALE - 1)
        token = await grant(s, FD)
        result = await request(s, token=token, until=timestamp(tracking_clock[0] + 10 * 86400),
                               reason="Waiting for a supplier.")
        assert result["type"] == "work.defer.ok", result
        tracking_clock[0] += 1
        previous = await write_fixture(s, tmp_path, tracking_clock[0], status="analysis", previous=previous)
        tracking_clock[0] += 1
        await write_fixture(s, tmp_path, tracking_clock[0], previous=previous)
        tracking_clock[0] += STALE + 1
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        assert "Deferred by" not in (await notices(s))[-1]["body"]


@pytest.mark.asyncio
async def test_operator_deferral_survives_restart_and_leaves_other_causes(tmp_path, tracking_clock):
    async with instance(tmp_path):
        pass
    # This disposable database has the pre-deferral schema when the next Store opens it.
    with sqlite3.connect(tmp_path / "sessions.db") as conn:
        conn.execute("DROP TABLE v2_work_item_deferrals")

    async with instance(tmp_path, reuse_session=True) as s:
        await adopt(s, kind="behind")
        await write_fixture(s, tmp_path, tracking_clock[0])
        await s.store.open_session("fixture", "still-assigned", provider="shell", role="worker",
                                   assigned_spec_id=FIRST, parent_stream_id=FD, pane_status="pane_alive")
        socket = LocalPeer()
        s.server._connection_trust[socket] = ConnectionTrust(
            transport="v2", client_kind="pentacle", operator_trusted=True, credential_id="fixture-operator",
        )
        due = tracking_clock[0] + 600
        result, = await s.server._dispatch(json.dumps({
            "type": "work.defer", "request_id": "operator-defer", "spec_id": FIRST,
            "until": timestamp(due), "reason": "Waiting for a supplier.",
        }), websocket=socket)
        assert result["type"] == "work.defer.ok", result

    async with instance(tmp_path, reuse_session=True) as s:
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        first, = await notices(s)
        assert {cause["condition"] for cause in first["meta"]["tracking_causes"]} == {STOPPED}
        tracking_clock[0] = due
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        assert f"Deferred by the operator until {timestamp(due)}. Now due." in (await notices(s))[-1]["body"]
