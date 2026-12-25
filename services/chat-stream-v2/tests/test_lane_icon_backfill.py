"""Old lanes get a symbol at every daemon start and nothing else about them changes."""
import sqlite3

from test_assistant_prose_mirror import ASSISTANT
from test_work_lanes import run
from test_work_lanes_adoption import _admit_routing_lane


async def restart(env):
    env.store.stop()
    env.store.start()


async def table(env, name):
    def read(conn):
        return [dict(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY 1")]
    return await env.store.submit(read)


async def write_icons(env, icons):
    def write(conn):
        conn.executemany("UPDATE v2_assistant_composite_lanes SET icon=? WHERE lane_id=?",
                         [(icon, lane_id) for lane_id, icon in icons.items()])
        conn.commit()
    await env.store.submit(write)


async def icons(env):
    return {row["lane_id"]: row["icon"] for row in await table(env, "v2_assistant_composite_lanes")}


def test_a_closed_lane_without_a_symbol_gets_one_at_start(tmp_path):
    async def body(env):
        lane = (await env.adopt(state="paused", title="Household budget"))["lane"]["lane_id"]
        def close(conn):
            conn.execute("UPDATE v2_assistant_composite_lanes SET icon=NULL,work_state='done',"
                         "done_at='2026-01-01T00:00:00.000Z' WHERE lane_id=?", (lane,))
            conn.commit()
        await env.store.submit(close)
        await restart(env)
        assert await icons(env) == {lane: "home"}
    run(body, str(tmp_path / "lanes.db"))


def test_backfill_covers_every_product_lane_and_changes_only_the_symbol(tmp_path):
    async def body(env):
        names = {"budget": "Household budget", "trips": "Trips", "plain": "Zzz", "chosen": "Garden", "other": "Dentist"}
        ids = {name: (await env.adopt(key="request:" + name, state="paused", title=title))["lane"]["lane_id"]
               for name, title in names.items()}
        await _admit_routing_lane(env, "wl-routing", "Trips again", "request-1")
        await write_icons(env, {ids["budget"]: None, ids["trips"]: "legacy-value", ids["plain"]: None,
                                ids["chosen"]: "rocket", ids["other"]: ""})
        def move(conn):
            conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id='other:assistant' WHERE lane_id=?", (ids["other"],))
            conn.commit()
        await env.store.submit(move)
        lanes, events = await table(env, "v2_assistant_composite_lanes"), await table(env, "v2_work_lane_events")

        await restart(env)
        wanted = {ids["budget"]: "home", ids["trips"]: "plane", ids["plain"]: "flag", ids["chosen"]: "rocket",
                  ids["other"]: "medical", "wl-routing": None}
        after = await table(env, "v2_assistant_composite_lanes")
        # Every other column, versions and timestamps included, and every event stay as they were.
        assert after == [{**row, "icon": wanted[row["lane_id"]]} for row in lanes]
        assert await table(env, "v2_work_lane_events") == events
        await restart(env)
        assert await table(env, "v2_assistant_composite_lanes") == after

        # An older service can write a lane without a symbol again; the next start repairs it.
        await write_icons(env, {ids["trips"]: None})
        await restart(env)
        assert await table(env, "v2_assistant_composite_lanes") == after
        rows, _ = await env.store.work_lane_snapshot(include_done=True)
        assert {row["stream_id"] for row in rows} == {ASSISTANT, "other:assistant"} and all(row["icon"] for row in rows)
    run(body, str(tmp_path / "lanes.db"))


def test_a_clean_table_is_not_written_at_start():
    from store_work_lanes import backfill_lane_icons
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE v2_assistant_composite_lanes(lane_id TEXT,title TEXT,icon TEXT,work_state TEXT)")
    conn.executemany("INSERT INTO v2_assistant_composite_lanes VALUES (?,?,?,?)",
                     [("a", "Trips", "plane", "done"), ("b", None, None, None), ("c", None, None, "paused")])
    before = conn.total_changes
    backfill_lane_icons(conn)
    assert conn.total_changes == before + 1
    assert [row[0] for row in conn.execute("SELECT icon FROM v2_assistant_composite_lanes ORDER BY lane_id")] == ["plane", None, "flag"]
    backfill_lane_icons(conn)
    assert conn.total_changes == before + 1
    conn.close()
