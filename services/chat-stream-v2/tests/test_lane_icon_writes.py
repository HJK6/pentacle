"""Every write that sets a lane's or project's symbol, its refusals on the wire, and adoption previews."""
import hashlib
import json

import pytest

from _shared.work_goals import derive_lane_id
from store import STREAM_TOKEN_HASH_VERSION
from test_assistant_prose_mirror import ASSISTANT
from test_work_lanes import FD, run, seed_pending_goal, synthetic_epic
from test_work_lanes_adoption import _admit_routing_lane

SEE_ALL = "See all with: agent-orch work-lane icons"


async def send(env, operation, payload, *, request_id, lane=None, version=None):
    """One operation exactly as given: the shared test helper adds a default symbol to an adopt."""
    msg = {"type": "assistant.operation", "request_id": request_id, "composite_stream_id": ASSISTANT,
           "dispatch_id": "none", "operation": "work_lane." + operation, "payload": payload,
           "_auth_context": {"token_verified": True, "stream_id": FD, "session_generation": env.gen}}
    if lane is not None:
        msg.update(lane_id=lane, expected_lane_version=version)
    return await env.composite.operation(msg, actor_stream_id=FD)


async def adopt_payload(env, key, title, **fields):
    epic = synthetic_epic(key)
    await seed_pending_goal(env.store, epic, fields.get("lane_id") or derive_lane_id(ASSISTANT, key))
    return {"adoption_key": key, "title": title, "owner_kind": "fd", "work_state": "paused",
            "visible_chat": {"stream_id": ASSISTANT}, "goals": [epic], **fields}


async def stored_lane(env, lane_id):
    return (await env.store.get_work_lane(lane_id))["lane"]


async def set_icon_column(env, lane_id, value):
    def write(conn):
        conn.execute("UPDATE v2_assistant_composite_lanes SET icon=? WHERE lane_id=?", (value, lane_id))
        conn.commit()
    await env.store.submit(write)


def test_set_text_refuses_a_null_symbol():
    async def body(env):
        lane = (await env.adopt(state="paused", title="Household budget"))["lane"]
        with pytest.raises(ValueError) as refused:
            await send(env, "set_text", {"icon": None}, request_id="clear", lane=lane["lane_id"], version=1)
        assert (refused.value.code, str(refused.value)) == (
            "work_lane_icon_required",
            f'Choose a symbol for "Household budget". Close matches: home, coins. {SEE_ALL}')
        after = await env.store.get_work_lane(lane["lane_id"])
        assert after["lane"]["version"] == 1 and len(after["events"]) == 1
    run(body)


def test_adopt_refuses_an_entry_without_a_symbol():
    async def body(env):
        payload = await adopt_payload(env, "stream:trips", "Trips")
        with pytest.raises(ValueError) as refused:
            await send(env, "adopt", payload, request_id="adopt")
        assert (refused.value.code, refused.value.suggestions) == ("work_lane_icon_required", ["plane"])
        assert str(refused.value) == f'Choose a symbol for "Trips". Close matches: plane. {SEE_ALL}'
        for icon in ("calender", 7, ["plane"]):
            with pytest.raises(ValueError) as refused:
                await send(env, "adopt", {**payload, "icon": icon}, request_id="adopt")
            assert refused.value.code == "work_lane_icon_invalid" and '"Trips"' in str(refused.value)
        assert await env.store.get_work_lane(derive_lane_id(ASSISTANT, "stream:trips")) is None
    run(body)


def test_set_text_without_an_icon_is_refused_on_a_lane_that_has_none():
    async def body(env):
        lane = (await env.adopt(state="paused", title="Household budget"))["lane"]["lane_id"]
        for stored, code in ((None, "work_lane_icon_required"), ("legacy-value", "work_lane_icon_invalid")):
            await set_icon_column(env, lane, stored)
            with pytest.raises(ValueError) as refused:
                await send(env, "set_text", {"title": "Trips"}, request_id="rename", lane=lane, version=1)
            # The sentence names the title this write would give the lane.
            assert refused.value.code == code and '"Trips"' in str(refused.value)
            assert refused.value.suggestions == ["plane"]
        changed = await send(env, "set_text", {"title": "Trips", "icon": "plane"}, request_id="rename", lane=lane, version=1)
        assert (changed["lane"]["title"], changed["lane"]["icon"]) == ("Trips", "plane")
        kept = await send(env, "set_text", {"summary": "New"}, request_id="summary", lane=lane, version=2)
        assert kept["lane"]["icon"] == "plane" and "icon" not in kept["event"]["payload"]
    run(body)


def test_adopt_stores_the_symbol_on_insert_and_on_promotion():
    async def body(env):
        new = await send(env, "adopt", await adopt_payload(env, "stream:trips", "Trips", icon="plane"), request_id="new")
        assert new["lane"]["icon"] == "plane" == new["event"]["payload"]["icon"]
        await _admit_routing_lane(env, "wl-routing", "Household budget", "request-1")
        def routing_icon(conn):
            return conn.execute("SELECT work_state,icon FROM v2_assistant_composite_lanes WHERE lane_id='wl-routing'").fetchone()
        assert tuple(await env.store.submit(routing_icon)) == (None, None)
        promotion = await adopt_payload(env, "request:request-1:wl-routing", "Household budget", lane_id="wl-routing")
        with pytest.raises(ValueError) as refused:
            await send(env, "adopt", promotion, request_id="promote")
        assert refused.value.code == "work_lane_icon_required" and '"Household budget"' in str(refused.value)
        assert tuple(await env.store.submit(routing_icon)) == (None, None)
        await send(env, "adopt", {**promotion, "icon": "coins"}, request_id="promote")
        assert (await stored_lane(env, "wl-routing"))["icon"] == "coins"
    run(body)


def test_preview_suggests_a_symbol_and_never_chooses_one():
    async def body(env):
        await _admit_routing_lane(env, "wl-budget", "Household budget", "request-1")
        await _admit_routing_lane(env, "wl-plain", "Zzz", "request-2")
        await env.seat("trips", role="lead", parent_stream_id=FD, title="Trips")
        preview = await env.store.work_lane_adopt_preview(composite_stream_id=ASSISTANT,
                                                          env_binding=env.composite._env_binding())
        assert {c["title"]: c["suggested_icon"] for c in preview} == {
            "Household budget": "home", "Zzz": None, "Trips": "plane"}
        assert all("icon" not in candidate for candidate in preview)
    run(body)


def test_refusals_reach_the_wire_with_code_sentence_and_suggestions(tmp_path):
    from main import assemble_server, assemble_sessions
    from test_work_lane_progress_socket import cli_call
    from work_lanes_projection import WorkLanesInventory
    required = f'Choose a symbol for "Household budget". Close matches: home, coins. {SEE_ALL}'
    invalid = f'"calender" is not a lane symbol. Choose one for "Trips". Close matches: calendar, plane. {SEE_ALL}'

    async def body(env):
        token = hashlib.sha256(b"fixture-lane-token").hexdigest()
        assert await env.store.grant_stream_token("fixture-root", "visible", token, STREAM_TOKEN_HASH_VERSION) == "ok"
        lane = (await env.adopt(state="paused", title="Household budget"))["lane"]["lane_id"]
        other = (await env.adopt(key="stream:other", state="paused", title="Trips"))["lane"]["lane_id"]
        entry = await adopt_payload(env, "stream:new", "Household budget 2")
        sessions = assemble_sessions(env.store, tmux=None, local_host="fixture-root")
        await sessions.refresh()
        server = assemble_server(port=0, store=env.store, sessions=sessions, local_host="fixture-root")
        server.assistant_composite = env.composite
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)

        def check(reply, code, sentence, suggestions):
            assert reply["type"] == "assistant.operation.error"
            assert (reply["error_code"], reply["error"], reply["suggestions"]) == (code, sentence, suggestions)

        try:
            port = await server.bind()
            fence = ("--expected-version", "1", "--request-id", "refused")
            check(await cli_call(port, tmp_path, "set-text", other, "--icon", "calender", *fence, expected_status=1),
                  "work_lane_icon_invalid", invalid, ["calendar", "plane"])
            # The raw operation path meets the same check.
            raw = ("operation", "--operation", "work_lane.set_text", "--composite-stream-id", ASSISTANT, "--dispatch-id",
                   "none", "--lane-id", lane, "--expected-lane-version", "1", "--request-id", "raw")
            check(await cli_call(port, tmp_path, *raw, "--payload", '{"icon":null}', command="assistant", expected_status=1),
                  "work_lane_icon_required", required, ["home", "coins"])
            plan = tmp_path / "plan.json"
            plan.write_text(json.dumps([entry]))
            adopted = await cli_call(port, tmp_path, "adopt", "--apply", str(plan), expected_status=1)
            check(adopted["response"], "work_lane_icon_required", required.replace("budget", "budget 2", 1), ["home", "coins"])
            project = ("--title", "Trips", "--icon", "calender", "--lane", lane, "--lane", other)
            check(await cli_call(port, tmp_path, "create", *project, "--request-id", "project", command="work-project", expected_status=1),
                  "work_project_icon_invalid", invalid, ["calendar", "plane"])
            created = await cli_call(port, tmp_path, "create", *project[:3], "plane", *project[4:], "--request-id", "project",
                                     command="work-project")
            pid = created["project"]["project_id"]
            check(await cli_call(port, tmp_path, "set-text", pid, "--icon", "", *fence, command="work-project", expected_status=1),
                  "work_project_icon_invalid", f'Choose a symbol for "Trips". Close matches: plane. {SEE_ALL}', ["plane"])
            few = await cli_call(port, tmp_path, "set-lanes", pid, "--lane", lane, *fence, command="work-project", expected_status=1)
            assert few["error_code"] == "work_project_needs_two_lanes" and few["error"].startswith("A project needs at least two lanes")
        finally:
            await server.close()
    run(body, str(tmp_path / "fixture.db"))
