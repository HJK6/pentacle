"""Single-member writes through a real CLI, socket and file-backed Store."""
from contextlib import asynccontextmanager
import hashlib
import json

from main import assemble_server, assemble_sessions
from store import STREAM_TOKEN_HASH_VERSION
from test_work_lane_goals import reconcile, scanner, write_goal, write_item
from test_work_lane_progress_socket import cli_call
from test_work_lanes import FD, run, synthetic_epic
from work_lanes_projection import WorkLanesInventory


@asynccontextmanager
async def append_server(env, source):
    token_hash = hashlib.sha256(b"fixture-lane-token").hexdigest()
    assert await env.store.grant_stream_token("fixture-root", "visible", token_hash, STREAM_TOKEN_HASH_VERSION) == "ok"
    sessions = assemble_sessions(env.store, tmux=None, local_host="fixture-root")
    await sessions.refresh()
    server = assemble_server(port=0, store=env.store, sessions=sessions, local_host="fixture-root")
    server.assistant_composite = env.composite
    server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast, specs=source)
    try:
        yield await server.bind()
    finally:
        await server.work_lanes.stop()
        await server.close()


def test_append_preserves_placement_across_source_changes(tmp_path, monkeypatch):
    memory = tmp_path / "memory"
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(memory))
    prefix = "spec_demo__"
    placed = [prefix + name for name in ("z", "shadowed", "a")]
    target = prefix + "new"
    tail = [f"n{i:02}" for i in range(35)]

    async def body(env):
        lane = (await env.adopt(state="paused", owner="operator", members=placed))["lane"]
        lid = lane["lane_id"]
        other = (await env.adopt(key="stream:other", state="paused", owner="operator"))["lane"]["lane_id"]
        epic = synthetic_epic("stream:x")
        write_goal(memory, lid, epic.removeprefix("epic_"))
        write_goal(memory, other, "other")
        write_item(memory, "shadowed", epic="epic_other")
        write_item(memory, "a", epic=epic)
        write_item(memory, "new", epic=None)
        for name in tail:
            write_item(memory, name, epic=epic)
        source = scanner(memory)
        await reconcile(env.store, source)
        # Interpose after the socket's catalog preflight and before BEGIN IMMEDIATE.
        apply = env.store.apply_work_lane_operation
        async def interleaved(**kwargs):
            assert kwargs["payload"] == {"append_member": target}
            write_item(memory, tail[0], epic=None)
            write_item(memory, "arrival", epic=epic)
            await reconcile(env.store, source)
            assert (await env.store.get_work_lane(lid))["lane"]["version"] == lane["version"]
            return await apply(**kwargs)
        async with append_server(env, source) as port:
            before = await cli_call(port, tmp_path, "show", lid, "--members", "--json")
            assert before["members_total"] == 37
            with monkeypatch.context() as patch:
                patch.setattr(env.store, "apply_work_lane_operation", interleaved)
                added = await cli_call(port, tmp_path, "add-member", lid, target)
            assert added["event"]["operation"] == "set_members"
            assert added["event"]["actor_stream_id"] == FD
            assert added["lane"]["version"] == lane["version"] + 1
            assert added["lane"]["work_state"] == lane["work_state"]
            expected = [placed[0], placed[-1], target, prefix + "arrival", *(prefix + n for n in tail[1:])]
            assert added["event"]["payload"] == {"members": expected, "no_spec_reason": None}
            assert json.loads(added["lane"]["members_json"]) == [*placed, target]
            assert (await env.store.get_work_lane(other))["lane"]["members"] == [placed[1]]
            after = await cli_call(port, tmp_path, "show", lid, "--members", "--json")
            assert after["events_total"] == before["events_total"] + 1
            assert after["members_total"] == len(expected) == len(set(after["lane"]["members"]))
            assert set(after["lane"]["members"]) == set(expected)
            assert after["lane"]["explicit_members"] == [placed[0], placed[-1], target]
            def goal(detail):
                return next(m["goal_id"] for m in detail["members"] if m["spec_id"] == placed[-1])
            assert goal(after) and goal(after) == goal(before)
            preimage = await env.store.get_work_lane(lid)
            for member in (placed[0], placed[-1], prefix + tail[-1]):
                reply = await cli_call(port, tmp_path, "add-member", lid, member, expected_status=1)
                assert reply["error_code"] == "work_lane_members_unchanged"
                assert await env.store.get_work_lane(lid) == preimage
    run(body, str(tmp_path / "fixture.db"))


def test_append_rollback_restores_episode_and_empty_lane(tmp_path, monkeypatch):
    memory = tmp_path / "memory"
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(memory))

    async def body(env):
        lane = (await env.adopt(state="paused", owner="operator"))["lane"]
        lid = lane["lane_id"]
        assert lane["no_spec_reason"]
        write_item(memory, "new", epic=None)
        await env.store.submit(lambda conn: conn.execute(
            "INSERT INTO v2_work_lane_episodes (episode_id,lane_id,kind,sequence,opened_at,fact_json) "
            "VALUES ('episode',?,'completed',1,'earlier','{}')", (lid,)))
        async def cleared():
            return await env.store.submit(lambda conn: conn.execute(
                "SELECT cleared_at FROM v2_work_lane_episodes WHERE episode_id='episode'").fetchone()[0])
        refreshes = []
        async def refreshed():
            refreshes.append(lid)
        env.composite.work_lanes_changed = refreshed
        broadcasts = list(env.broadcasts)
        def fail(operation):
            assert operation == "set_members"
            raise ValueError("injected_append_failure")
        async with append_server(env, scanner(memory)) as port:
            args = ("add-member", lid, "spec_demo__new", "--request-id", "rollback-retry")
            before = await env.store.get_work_lane(lid)
            with monkeypatch.context() as patch:
                patch.setattr(env.store, "_work_lane_fault", fail)
                reply = await cli_call(port, tmp_path, *args, expected_status=1)
                assert reply["error_code"] == "injected_append_failure"
            assert before == await env.store.get_work_lane(lid)
            assert await cleared() is None and not refreshes and env.broadcasts == broadcasts
            added = await cli_call(port, tmp_path, *args)
            assert added["lane"]["no_spec_reason"] is None and added["lane"]["version"] == lane["version"] + 1
            assert added["event"]["actor_generation"] == env.gen
            assert await cleared() and refreshes == [lid] and env.broadcasts == broadcasts
    run(body, str(tmp_path / "fixture.db"))


def test_present_at_preflight_cannot_authorize_a_new_unresolved_member(tmp_path, monkeypatch):
    memory = tmp_path / "memory"
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(memory))

    async def body(env):
        lane = (await env.adopt(state="paused", owner="operator"))["lane"]
        lid = lane["lane_id"]
        write_goal(memory, lid)
        folder = write_item(memory, "moving")
        source = scanner(memory)
        await reconcile(env.store, source)
        apply = env.store.apply_work_lane_operation
        async def detach_and_remove(**kwargs):
            assert kwargs["resolved_append"] is None
            write_item(memory, "moving", epic=None)
            await reconcile(env.store, source)
            folder.rename(tmp_path / "removed-work")
            assert source.resolution_for("spec_demo__moving") != "resolved"
            return await apply(**kwargs)
        async with append_server(env, source) as port:
            monkeypatch.setattr(env.store, "apply_work_lane_operation", detach_and_remove)
            reply = await cli_call(port, tmp_path, "add-member", lid, "spec_demo__moving", expected_status=1)
            assert reply["error_code"] == "work_lane_member_unresolved"
            after = await env.store.get_work_lane(lid)
            assert after["lane"]["version"] == lane["version"] and after["lane"]["members"] == []
            assert after["lane"]["members_json"] == lane["members_json"]
            assert all(e["operation"] != "set_members" for e in after["events"])
    run(body, str(tmp_path / "fixture.db"))
