"""Slice edits use the lane writer and the complete, current goal index."""
import asyncio
import sqlite3
from contextlib import closing

import pytest

from _shared.work_goals import goal_id
from test_work_lane_append_socket import append_server
from test_work_lane_goals import adopt_with_goal, projected, reconcile, scanner, write_goal, write_item
from test_work_lane_progress_socket import cli_call
from test_work_lanes import run


async def setup(env, root):
    first = await adopt_with_goal(env, state="paused")
    other = await adopt_with_goal(env, key="stream:other", name="other", state="paused")
    a, b = first["lane_id"], other["lane_id"]
    write_goal(root, a)
    write_goal(root, b, "other")
    write_item(root, "fix")
    await reconcile(env.store, scanner(root))
    return a, b


async def edit(env, lane, action, **fields):
    version = (await env.store.get_work_lane(lane))["lane"]["version"]
    result = await env.op("slice", dict(action=action, **fields), lane=lane, version=version)
    assert result["lane"]["version"] == version + 1
    return result["event"]["payload"]["slice_id"]


async def detail(env, lane):
    return await env.store.get_work_lane(lane, with_slices=True)


def test_slice_authority_cas_replay_validation_and_rollback(tmp_path):
    async def body(env):
        a, b = await setup(env, tmp_path)
        version = (await detail(env, a))["lane"]["version"]
        async def create(name, **options):
            return await env.op("slice", {"action": "create", "name": name}, lane=a, version=version, **options)
        results = await asyncio.gather(create("  Straße ", request_id="first"),
                                       create("Chat", request_id="second"), return_exceptions=True)
        winner, = [r for r in results if isinstance(r, dict)]
        assert any(str(r) == "assistant_lane_version_conflict" for r in results)
        name = "  Straße " if winner is results[0] else "Chat"
        key = winner["event"]["event_id"]
        assert (await create(name, request_id=key))["event"] == winner["event"]
        with pytest.raises(ValueError, match="idempotency_conflict"):
            await create("Changed", request_id=key)
        with pytest.raises(ValueError, match="idempotency_conflict"):
            await env.op("set_text", {"title": "Change"}, lane=a, version=version, request_id=key)
        with pytest.raises(ValueError, match="idempotency_conflict"):
            await create(name, request_id="adopt:stream:x")
        with pytest.raises(ValueError, match="unverified"):
            await create(name, request_id=key, gen="wrong")
        local = winner["event"]["payload"]["slice_id"]
        foreign = await edit(env, b, "create", name=name)
        intruder, gen = await env.seat("other")
        with pytest.raises(ValueError, match="unverified"):
            await create(name, actor=intruder, gen=gen)
        current = await detail(env, a)
        assert current["slices"] == [{"lane_id": a, "slice_id": local, "name": name.strip()}]
        version += 1
        for invalid in ["", " ", "two\nlines", "a\r", "\tX", "a\u2028b", "a\x00", "x"*121, 42]:
            with pytest.raises(ValueError, match="slice_name_invalid"):
                await create(invalid)
        with pytest.raises(ValueError, match="slice_name_conflict"):
            await create(name.upper())
        for action, fields in [
            ("remove", dict(slice_id=foreign)), ("rename", dict(slice_id=foreign, name="Local")),
            ("set", dict(goal_id=goal_id("epic_fixture"), slice_id=foreign)),
            ("set", dict(goal_id=goal_id("epic_other"), slice_id=local)),
            ("set", dict(goal_id="spec_demo__fix", slice_id=local)),
            ("set", dict(goal_id="absent", slice_id=None)),
            ("create", dict(name="Nested", slice_id=local)),
        ]:
            with pytest.raises(ValueError, match="work_lane_(slice|payload)"):
                await edit(env, a, action, **fields)
        assert await detail(env, a) == current
        await edit(env, a, "set", goal_id=goal_id("epic_fixture"), slice_id=local)
        linked = await detail(env, a)
        def fail(_operation):
            raise RuntimeError("rollback")
        env.store._work_lane_fault = fail
        with pytest.raises(RuntimeError, match="rollback"):
            await edit(env, a, "remove", slice_id=local)
        assert await detail(env, a) == linked
    run(body)


def test_confirmed_placement_and_uncertain_sources(tmp_path):
    async def body(env):
        a, b = await setup(env, tmp_path)
        sid = await edit(env, a, "create", name="Design")
        wire = goal_id("epic_fixture")
        async def link():
            await edit(env, a, "set", goal_id=wire, slice_id=sid)
        async def check(expected):
            await reconcile(env.store, scanner(tmp_path))
            assert (await detail(env, a))["slice_links"] == ({wire: sid} if expected else {})
            assert not (await detail(env, b))["slice_links"]
        await link()
        path = tmp_path / "epics/fixture.md"
        duplicate = path.with_name("duplicate.md")
        duplicate.write_bytes(path.read_bytes())
        await check(True)
        with pytest.raises(ValueError, match="slice_goal"):
            await link()
        duplicate.unlink()
        path.rename(path.with_name("moved.md")).write_text("broken")
        await check(True)
        with pytest.raises(ValueError, match="slice_goal"):
            await link()
        path.with_name("moved.md").unlink()
        write_goal(tmp_path, a)
        await check(True)
        (tmp_path / "epics").rename(tmp_path / "offline")
        await check(True)
        with pytest.raises(ValueError, match="slice_goal"):
            await link()
        (tmp_path / "offline").rename(tmp_path / "epics")
        await check(True)
        write_goal(tmp_path, b)
        await check(False)
        write_goal(tmp_path, a)
        await check(False)
        await link()
        # A valid, uniquely identified charter may move before its new lane is adopted.
        write_goal(tmp_path, "wl-new")
        await check(False)
        write_goal(tmp_path, a)
        await check(False)
        await link()
        path.unlink()
        await check(False)
        write_goal(tmp_path, a)
        await check(False)
    run(body)


def test_completed_charter_keeps_slice_and_lane_closes_only_on_reconcile(tmp_path):
    from test_work_lane_completion import build_lane, lifecycle
    async def body(env):
        lane = await build_lane(env, tmp_path, key="stream:finished", items=[("fix", "completed")])
        lid = lane["lane_id"]
        sid = await edit(env, lid, "create", name="Stabilization")
        await edit(env, lid, "set", goal_id=goal_id("epic_g"), slice_id=sid)
        assert (await detail(env, lid))["lane"]["work_state"] == "paused"
        await reconcile(env.store, scanner(tmp_path))
        assert lid in (await lifecycle(env))["completed"]
        with pytest.raises(ValueError, match="work_lane_closed"):
            await edit(env, lid, "remove", slice_id=sid)
        shown = await detail(env, lid)
        assert shown["lane"]["work_state"] == "done"
        assert shown["slice_links"] == {goal_id("epic_g"): sid}
    run(body)


def test_slices_read_in_creation_order(tmp_path):
    async def body(env):
        a, _ = await setup(env, tmp_path)
        # Created out of name order; a rename keeps its place and a later slice comes last.
        first = await edit(env, a, "create", name="Zinc")
        middle = await edit(env, a, "create", name="Moss")
        third = await edit(env, a, "create", name="Amber")
        await edit(env, a, "rename", slice_id=first, name="Basalt")
        await edit(env, a, "remove", slice_id=middle)
        fourth = await edit(env, a, "create", name="Coral")
        shown = (await detail(env, a))["slices"]
        assert [(s["slice_id"], s["name"]) for s in shown] == [
            (first, "Basalt"), (third, "Amber"), (fourth, "Coral")]
    run(body)


def test_index_writes_during_rollback_cannot_restore_a_link(tmp_path):
    db = str(tmp_path / "fixture.db")
    identity = []
    async def seed(env):
        a, _ = await setup(env, tmp_path)
        sid = await edit(env, a, "create", name="Chat")
        await edit(env, a, "set", goal_id=goal_id("epic_fixture"), slice_id=sid)
        identity.extend((a, sid))
    run(seed, db)
    a, sid = identity
    async def restart(env):
        assert (await detail(env, a))["slice_links"] == {goal_id("epic_fixture"): sid}
        await env.store.mark_work_index_pending()
        await reconcile(env.store, scanner(tmp_path))
        assert (await detail(env, a))["slice_links"]
    run(restart, db)
    # Even an identical final snapshot cannot prove an uninterrupted placement.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE v2_work_index_state SET state_json=state_json")
    async def upgrade(env):
        assert not (await detail(env, a))["slice_links"]
        await reconcile(env.store, scanner(tmp_path))
        assert not (await detail(env, a))["slice_links"]
        assert (await detail(env, a))["slices"][0]["slice_id"] == sid
        await edit(env, a, "set", goal_id=goal_id("epic_fixture"), slice_id=sid)
        assert (await detail(env, a))["slice_links"]
    run(upgrade, db)


def test_grouped_socket_read_and_mutations_preserve_work(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(root))
    async def body(env):
        a, b = await setup(env, root)
        for i in range(10):
            path = write_goal(root, a, f"extra{i}", rank=i)
        path.write_text(path.read_text().replace("rank: 9", 'rank: 9\nparked_at: "2026-01-01"\nparked_reason: Later'))
        for i in range(34):
            write_item(root, f"more{i}", epic="epic_extra0")
        observed = write_item(root, "observed", status="blocked", epic="epic_extra1")
        with (observed / "summary.md").open("a") as out:
            out.write("\n**Next action** — Check the sample.\n")
        source = scanner(root)
        await reconcile(env.store, source)
        def waiting(conn):
            with conn:
                conn.execute("INSERT INTO v2_work_item_deferrals "
                             "(spec_id,until_at,deferred_by,reason,wait_kind,registered_at) VALUES "
                             "('spec_demo__observed','2026-11-30T12:00:00Z','desk','Sample','expected',"
                             "'2026-11-01T12:00:00Z')")
        await env.store.submit(waiting)
        monkeypatch.setattr("work_lanes_projection._iso_now", lambda: "2026-11-08T12:00:00Z")
        def inputs():
            return {p: p.read_bytes() for p in root.rglob("*.md")}
        files = inputs()
        before = await env.store.get_work_lane(a)
        other = await env.store.get_work_lane(b)
        wire = goal_id("epic_extra9")
        emits = []
        env.composite.work_lane_metadata_changed = lambda: emits.append(a)
        async def unexpected_refresh():
            pytest.fail("slice edit requested lifecycle reconciliation")
        env.composite.work_lanes_changed = unexpected_refresh
        async with append_server(env, source) as port:
            async def read():
                return await cli_call(port, tmp_path, "slices", a, "--json")
            async def change(command, *args):
                groups = await read()
                version = str(groups["version"])
                return (await cli_call(port, tmp_path, command, a, *args, "--expected-version", version,
                                       "--request-id", "edit-" + version))["event"]["payload"]["slice_id"]
            regular = await cli_call(port, tmp_path, "show", a, "--json")
            assert regular["members_next"] and "slices" not in regular
            original = regular["projection"]["goals"]
            assert regular["projection"]["waiting"]["items"] == 1
            assert original[1]["wait"]["items"] == 1
            assert len(original) == 11 and original[-1]["goal_id"] == wire and original[-1]["parked_at"]
            assert (await read())["direct"] == original
            chat = await change("slice-create", "Chat")
            empty = await change("slice-create", "Build")
            await change("set-slice", wire, "--slice-id", chat)
            grouped = await read()
            assert grouped["direct"] == original[:-1]
            # Slices come in creation order: Chat before Build, and a rename keeps the place.
            assert [(s["slice_id"], s["name"]) for s in grouped["slices"]] == [(chat, "Chat"), (empty, "Build")]
            assert [s["goals"] for s in grouped["slices"]] == [original[-1:], []]
            assert await change("slice-rename", chat, "Design") == chat
            await change("set-slice", wire, "--slice-id", empty)
            renamed = (await read())["slices"]
            assert [(s["slice_id"], s["name"]) for s in renamed] == [(chat, "Design"), (empty, "Build")]
            assert [s["goals"] for s in renamed] == [[], original[-1:]]
            await change("set-slice", wire, "--clear")
            assert (await read())["direct"] == original
            await change("set-slice", wire, "--slice-id", chat)
            await change("slice-remove", chat)
            again = await change("slice-create", "Design")
            assert again != chat
            final = await read()
            assert final["direct"] == original and not any(s["goals"] for s in final["slices"])
            assert [(s["slice_id"], s["name"]) for s in final["slices"]] == [(empty, "Build"), (again, "Design")]
            deep = await cli_call(port, tmp_path, "show", a, "--goal-id", wire, "--json")
            assert deep["projection"]["selected_goal"]["goal_id"] == wire
        after = await env.store.get_work_lane(a)
        assert emits == [a] * 9
        assert inputs() == files and await env.store.get_work_lane(b) == other
        assert before["members"] == after["members"] and before["events"] == after["events"]
        assert before["updates"] == after["updates"]
        # Same clock, same freshness, stale flags, progress, state and order.
        expected = projected(before)
        actual = projected(after)
        assert actual.pop("version") == expected.pop("version") + 9
        assert actual == expected
    run(body, str(tmp_path / "fixture.db"))
