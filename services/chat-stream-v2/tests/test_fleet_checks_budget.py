"""The writer's membership read is timed at the documented ceiling of 500 active lanes."""
import json
import time

from fleet_world import OLD, make, rows
from test_thread_publish_tags import run
from fleet_world import Clock

LANES, ITEMS = 500, 20
CEILING_S = 0.5


def test_the_writer_membership_read_stays_inside_its_budget_at_five_hundred_active_lanes(tmp_path):
    async def body(h):
        feature = make(h, Clock())
        await feature.initialize()

        def seed(conn):
            with conn:
                conn.executemany(
                    """INSERT INTO v2_assistant_composite_lanes(lane_id,stream_id,phase,created_at,updated_at,work_state,
                       members_json,title) VALUES (?,?,'execution',?,?,'active',?,?)""",
                    [(f"wl-{n:03}", "fixture-chat:assistant", OLD, OLD,
                      json.dumps([f"spec_demo__{n:03}_{i:02}" for i in range(ITEMS)]), f"lane {n}") for n in range(LANES)])
                conn.executemany("INSERT INTO v2_work_item_observations VALUES (?,?)",
                                 [(f"spec_demo__{n:03}_{i:02}", json.dumps({"member": {"status": "in_progress"}}))
                                  for n in range(LANES) for i in range(ITEMS)])

        def measure(conn):
            from store_work_index import effective_membership_ids_conn

            conn.execute("BEGIN IMMEDIATE")
            try:
                started = time.perf_counter()
                membership = effective_membership_ids_conn(conn)["membership"]
                return time.perf_counter() - started, len(membership)
            finally:
                conn.rollback()
        await h.store.submit(seed)
        elapsed, lanes = await h.store.submit(measure)
        print(f"effective_membership_ids_conn: {lanes} lanes x {ITEMS} items in {elapsed * 1000:.1f} ms")
        assert lanes >= LANES and elapsed < CEILING_S
    run(tmp_path, body)
