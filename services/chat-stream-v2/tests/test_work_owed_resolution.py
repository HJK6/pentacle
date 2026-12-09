"""Resolve an ended assignment through the authenticated work-tracking path."""
import hashlib
import json

import pytest

from store import STREAM_TOKEN_HASH_VERSION
from test_operator_wait_blocked_idle import FD, timestamp, tracking_clock
from test_work_item_reminder_routing import LEAD, record_recipient_input, sweep
from test_work_item_tracking import FIRST, dispatch, instance, isolated_config, notices
from test_work_lane_alert_sink import adopt
from test_work_lane_progress_socket import cli_call
from test_work_owed import observe


CUSTODIAN = "fixture:coordinator"


class LocalPeer:
    remote_address = ("127.0.0.1", 12345)


async def grant(s, stream, token=None):
    host, name = stream.split(":", 1)
    token = token or f"owed-fixture-token-{name}"
    digest = hashlib.sha256(token.encode()).hexdigest()
    assert await s.store.grant_stream_token(host, name, digest, STREAM_TOKEN_HASH_VERSION) == "ok"
    return token


async def resolve(s, owed_id, actor, token, *, under=LEAD):
    request = {"type": "work.resolve_owed", "request_id": "fixture-resolution", "owed_id": owed_id,
               "under": under, "from_stream_id": actor, "stream_token": token}
    (reply,) = await s.server._dispatch(json.dumps(request), websocket=LocalPeer())
    return reply


async def end_assignment(s, name, clock, *, parent=CUSTODIAN, front_desk_owned=False):
    row = await s.store.open_session("fixture", name, role="lead", provider="codex", assigned_spec_id=FIRST,
                                     parent_stream_id=parent, pane_status="pane_alive")
    if front_desk_owned:
        from work_owed import front_desk_custody_conn

        def transfer(conn):
            with conn:
                front_desk_custody_conn(conn, row["stream_id"], row["session_generation"])

        await s.store.submit(transfer)
    await s.store.mark_closed("fixture", name, closed_at=timestamp(clock), pane_status="pane_dead",
                              expected_generation=row["session_generation"], close_kind="operator_close")
    (debt,) = (await s.store.work_owed())["items"]
    return debt


async def seed(s, clock, *, front_desk_owned=False):
    await adopt(s, kind="stale")
    await s.server.sessions.open("fixture", "coordinator", provider="codex", role="lead")
    await observe(s.store, "in_progress", "accepted", clock, identity=FIRST)
    return await end_assignment(s, "ended", clock, front_desk_owned=front_desk_owned)


async def legacy_debt(s):
    from store_work_index import _state_conn
    from work_owed import _registry, _save

    def unset_id(conn):
        with conn:
            state = _state_conn(conn)
            registry = _registry(state)
            (debt,) = registry["owed"].values()
            del debt["owed_id"]
            _save(conn, state, registry)

    await s.store.submit(unset_id)
    (debt,) = (await s.store.work_owed())["items"]
    return debt


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [LEAD, FD, CUSTODIAN])
async def test_exact_owed_resolution_fences_old_notice_and_preserves_later_debt(
        tmp_path, monkeypatch, tracking_clock, actor):
    async with instance(tmp_path) as s:
        debt = await seed(s, tracking_clock[0])
        if actor == FD:
            debt = await legacy_debt(s)
        token = await grant(s, actor)
        inputs = record_recipient_input(s, monkeypatch)
        await sweep(s, tracking_clock)
        assert any(cause["condition"] == "owed" for row in await notices(s)
                   for cause in row["meta"]["tracking_causes"])

        result = await resolve(s, debt.get("owed_id", "0" * 32), actor, token)
        assert result["type"] == "work.resolve_owed.ok", result
        owed_id = debt["owed_id"]
        receipt = result["resolution"]
        assert (receipt["owed_id"], receipt["spec_id"], receipt["closing_stream_id"]) == (
            owed_id, FIRST, debt["closing_stream_id"])
        assert receipt["continuing_stream_id"] == LEAD and receipt["resolved_by"] == actor
        assert receipt["status"] == "in_progress"
        assert (await s.store.work_owed())["items"] == []
        assert await dispatch(s) == 0
        assert inputs == []

        await sweep(s, tracking_clock)
        await dispatch(s)
        assert all("owed (assignment_ended" not in body for _, body in inputs)

        later = await end_assignment(s, "ended", tracking_clock[0] + 1)
        assert later["owed_id"] != owed_id
        replay = await resolve(s, owed_id, actor, token)
        assert replay["resolution"] == receipt and replay["duplicate"] is True
        assert [row["owed_id"] for row in (await s.store.work_owed())["items"]] == [later["owed_id"]]
        conflict = await resolve(s, owed_id, actor, token, under=CUSTODIAN)
        assert conflict["error_code"] == "work_owed_resolution_conflict", conflict


@pytest.mark.asyncio
async def test_wrong_caller_or_unqualified_continuing_seat_keeps_owed(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        debt = await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        await s.server.sessions.open("fixture", "other", provider="codex", role="worker")
        other = await grant(s, "fixture:other")
        owed_id = debt.get("owed_id", "0" * 32)
        denied = await resolve(s, owed_id, "fixture:other", other)
        assert denied["error_code"] == "work_owed_unauthorized", denied
        denied = await resolve(s, owed_id, FD, desk, under="fixture:other")
        assert denied["error_code"] == "work_owed_continuation_invalid", denied
        await observe(s.store, "in_progress", "accepted", tracking_clock[0] + 1, available=False, identity=FIRST)
        denied = await resolve(s, owed_id, FD, desk)
        assert denied["error_code"] == "work_owed_source_unready", denied
        assert (await s.store.work_owed())["total"] == 1


@pytest.mark.asyncio
async def test_front_desk_owned_debt_does_not_follow_the_old_parent(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        debt = await seed(s, tracking_clock[0], front_desk_owned=True)
        token = await grant(s, CUSTODIAN)
        denied = await resolve(s, debt["owed_id"], CUSTODIAN, token)
        assert denied["error_code"] == "work_owed_unauthorized", denied
        resolved = await resolve(s, debt["owed_id"], FD, await grant(s, FD))
        assert resolved["type"] == "work.resolve_owed.ok", resolved


@pytest.mark.asyncio
async def test_a_second_end_in_the_same_seat_generation_gets_its_own_id(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        await observe(s.store, "in_progress", "accepted", tracking_clock[0], identity=FIRST)
        await s.store.open_session("fixture", "rotating", provider="codex", role="lead", assigned_spec_id=FIRST)
        await s.store.update_session("fixture", "rotating", assigned_spec_id="")
        (first,) = (await s.store.work_owed())["items"]
        token = await grant(s, LEAD)
        result = await resolve(s, first["owed_id"], LEAD, token)
        assert result["type"] == "work.resolve_owed.ok", result

        await s.store.update_session("fixture", "rotating", assigned_spec_id=FIRST)
        await s.store.update_session("fixture", "rotating", assigned_spec_id="")
        (later,) = (await s.store.work_owed())["items"]
        assert first["session_generation"] == later["session_generation"]
        assert first["owed_id"] != later["owed_id"]
        replay = await resolve(s, first["owed_id"], LEAD, token)
        assert replay["duplicate"] is True
        assert [row["owed_id"] for row in (await s.store.work_owed())["items"]] == [later["owed_id"]]


@pytest.mark.asyncio
async def test_cli_resolves_the_listed_occurrence_over_a_real_socket(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await seed(s, tracking_clock[0])
        await grant(s, LEAD, "fixture-lane-token")
        s.server.port = 0
        s.server.blobs = None
        port = await s.server.bind()
        try:
            listed = await cli_call(port, tmp_path, "owed", "--json", command="work", stream_id=LEAD)
            (debt,) = listed["owed_dispositions"]["items"]
            receipt = await cli_call(port, tmp_path, "resolve-owed", debt.get("owed_id", "0" * 32),
                                     "--under", LEAD, command="work", stream_id=LEAD)
            assert receipt["resolution"]["owed_id"] == debt["owed_id"]
            listed_after = await cli_call(port, tmp_path, "owed", "--json", command="work", stream_id=LEAD)
            assert listed_after["owed_dispositions"]["items"] == []
        finally:
            await s.server.close()
