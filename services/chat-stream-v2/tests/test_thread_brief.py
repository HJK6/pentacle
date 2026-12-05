"""The brief scopes its stored sections to the requested goal or lane."""
import json
from types import SimpleNamespace

from test_assistant_owed import ASSISTANT, run

OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
GOAL = "epic_example"
SIBLING = "epic_sibling"
LANE = "wl-example"
MEMBER = "spec_example__one"
OTHER = "spec_example__two"


class Questions:
    async def call(self, method, **params):
        assert method == "list_agent_questions" and params == {"open_only": True}
        return [{"spec_id": MEMBER, "question_id": "question-one"},
                {"spec_id": OTHER, "question_id": "question-two"}]


def seed_brief(conn):
    with conn:
        conn.execute("""INSERT INTO v2_assistant_composite_lanes
            (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
            VALUES (?,?,'execution','Example lane','active','2026-01-01','2026-01-01')""", (LANE, ASSISTANT))
        goals = {epic: {"quality": "fresh", "facts": {"title": epic, "lane_id": LANE}}
                 for epic in (GOAL, SIBLING)}
        conn.execute("INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)",
                     (json.dumps({"available": True, "goal_observations": goals}),))
        for spec, goal, status in ((MEMBER, GOAL, "completed"), (OTHER, SIBLING, "backlog")):
            row = {"member": {"spec_id": spec, "status": status, "observation": {"quality": "fresh"}},
                   "last_good": {"_epic": goal, "status": status}}
            conn.execute("INSERT INTO v2_work_item_observations VALUES (?,?)", (spec, json.dumps(row)))


def test_goal_brief_isolated_from_other_goal_in_same_lane(tmp_path):
    async def body(h):
        from thread_ledger import Ledger
        await h.store.submit(seed_brief)
        server = SimpleNamespace(notify=SimpleNamespace(_db=Questions()))
        ledger = Ledger(h.store, h.composite, server)
        first = (await ledger.request("brief", {"goal": GOAL}, OPERATOR))["text"]
        second = (await ledger.request("brief", {"goal": SIBLING}, OPERATOR))["text"]
        lane = (await ledger.request("brief", {"lane": LANE}, OPERATOR))["text"]
        assert "question-one" in first and "question-two" not in first
        assert "question-two" in second and "question-one" not in second
        assert "completed 1" in first and "backlog 1" in second
        assert "question-one" in lane and "question-two" in lane
        assert "no live lead" in lane and "no live lead" not in first
        assert "no major decision or milestone in 30 days" in first
    run(tmp_path, body)


def test_brief_sections_stay_bounded_and_use_stored_decision(tmp_path):
    async def body(h):
        from datetime import datetime, timedelta, timezone
        from test_thread_filing import insert_lane_event
        from thread_ledger import Ledger
        import thread_tags as tags
        await h.store.submit(seed_brief)
        when = tags.timestamp(datetime.now(timezone.utc) - timedelta(days=2))
        def seed(conn):
            with conn:
                insert_lane_event(conn, "recent-decision", operation="update",
                                  update_kind="major_decision", happened=when)
                tags.set_setting(conn, tags.FILING, "on")
                for owed_id, spec, lane in (("owed-member", MEMBER, None),
                                            ("owed-lane-only", None, LANE),
                                            ("owed-sibling", OTHER, None),
                                            ("owed-outside", "spec_other__outside", None)):
                    conn.execute("""INSERT INTO v2_assistant_owed
                        (owed_id,stream_id,label,source_kind,source_id,source_ids,actor_stream_id,actor_generation,created_at,source_at,spec_id,lane_id)
                        VALUES (?,?,'Stored work','message','source','["source"]','operator:fixture','fixture-generation',?,?,?,?)""",
                                 (owed_id, ASSISTANT, when, when, spec, lane))
                for index in range(12):
                    stamp = tags.timestamp(datetime.now(timezone.utc) - timedelta(minutes=12 - index))
                    entry = tags.Entry(("publication", ASSISTANT, f"note-{index}"), "publication", stamp,
                                       "desk", "stored words", {"publication_key": f"note-{index}"})
                    tags.add_tags(conn, entry, [("goal", GOAL)], origin="default")
                    # The goal comparison is a target filter, even with one shared lane.
                    if index == 0:
                        sibling = tags.Entry(("publication", ASSISTANT, "note-sibling"), "publication",
                                             stamp, "desk", "sibling only", {"publication_key": "note-sibling"})
                        tags.add_tags(conn, sibling, [("goal", SIBLING)], origin="default")
        await h.store.submit(seed)
        server = SimpleNamespace(notify=SimpleNamespace(_db=Questions()))
        ledger = Ledger(h.store, h.composite, server)
        goal = (await ledger.request("brief", {"goal": GOAL}, OPERATOR))["text"]
        lane = (await ledger.request("brief", {"lane": LANE}, OPERATOR))["text"]
        assert "no major decision or milestone" not in goal
        assert "owed-member" in goal and "owed-lane-only" not in goal and "owed-sibling" not in goal
        assert "owed-member" in lane and "owed-lane-only" in lane and "owed-sibling" in lane and "owed-outside" not in lane
        assert [int(line.split("publication:note-", 1)[1].split()[0])
                for line in goal.splitlines() if "publication:note-" in line] == [11, 10, 9, 8, 7]
        class Failure:
            async def call(self, *_args, **_kwargs):
                raise OSError("test question store interruption")
        server.notify._db = Failure()
        def oversize(conn):
            with conn:
                conn.executemany("""INSERT INTO v2_assistant_owed
                    (owed_id,stream_id,label,source_kind,source_id,source_ids,actor_stream_id,actor_generation,created_at,source_at,spec_id)
                    VALUES (?,?,'large owed item','message','source','["source"]','operator:fixture','fixture-generation',?,?,?)""",
                    ((f"oversize-{index}", ASSISTANT, when, when, MEMBER) for index in range(250)))
        await h.store.submit(oversize)
        bounded = (await ledger.request("brief", {"goal": GOAL}, OPERATOR))["text"]
        assert len(bounded.encode()) <= 6000
        assert "Questions unavailable (OSError)" in bounded and "publication:note-11" in bounded
    run(tmp_path, body)
