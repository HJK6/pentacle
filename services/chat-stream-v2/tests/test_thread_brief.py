"""The brief scopes its stored sections to the requested goal or lane."""
import json
from types import SimpleNamespace

from test_assistant_owed import ASSISTANT
from test_thread_publish_tags import run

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
        await h.store.submit(seed_brief)
        server = SimpleNamespace(notify=SimpleNamespace(_db=Questions()))
        ledger = h.ledger
        ledger.server = server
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
        ledger = h.ledger
        ledger.server = server
        goal = (await ledger.request("brief", {"goal": GOAL}, OPERATOR))["text"]
        sibling = (await ledger.request("brief", {"goal": SIBLING}, OPERATOR))["text"]
        lane = (await ledger.request("brief", {"lane": LANE}, OPERATOR))["text"]
        assert "owed-sibling" in sibling and "owed-member" not in sibling and "owed-lane-only" not in sibling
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


def test_each_goal_group_is_exact_and_gaps_follow_source_state(tmp_path):
    from datetime import datetime, timedelta, timezone

    async def body(h):
        import thread_tags as tags
        await h.store.submit(seed_brief)
        now = datetime.now(timezone.utc)
        rows_by_kind = {"publication": "Messages", "lane_update": "Lane updates", "spec_completion": "Completions"}
        def seed(conn):
            with conn:
                for epic in (GOAL, SIBLING):
                    for entry_kind in rows_by_kind:
                        for index in range(6):
                            name = f"{epic}-{entry_kind}-{index}"
                            when = tags.timestamp(now - timedelta(minutes=10 - index))
                            kind = "publication" if entry_kind == "lane_update" else entry_kind
                            entry = tags.Entry((kind, ASSISTANT, name), entry_kind, when, "daemon", "Stored",
                                               {"fixture": name}, "milestone" if entry_kind == "lane_update" else "")
                            tags.add_tags(conn, entry, [("goal", epic)], origin="default")
                outside = tags.Entry(("publication", ASSISTANT, "outside"), "publication", tags.timestamp(now),
                                     "daemon", "Foreign goal", {"fixture": "outside"})
                tags.add_tags(conn, outside, [("goal", "epic_foreign")], origin="default")
                conn.execute("UPDATE v2_work_index_state SET state_json=json_set(state_json,?,json(?),?,json(?))",
                             ("$.goal_observations.epic_foreign", '{"quality":"fresh","facts":{"lane_id":"wl-foreign"}}',
                              "$.goal_observations.epic_no_lane", '{"quality":"fresh","facts":{"title":"Empty goal"}}'))
        await h.store.submit(seed)
        server = SimpleNamespace(notify=SimpleNamespace(_db=Questions()))
        ledger = h.ledger
        ledger.server = server
        for epic in (GOAL, SIBLING):
            brief_text = (await ledger.request("brief", {"goal": epic}, OPERATOR))["text"]
            for kind in rows_by_kind:
                expected = [f"{epic}-{kind}-{index}" for index in reversed(range(1, 6))]
                observed = [token for line in brief_text.splitlines() for token in line.split()
                            if token.split(":", 1)[-1].startswith(f"{epic}-{kind}-")]
                assert [token.split(":", 1)[-1] for token in observed] == expected
            assert ("question-one" in brief_text) == (epic == GOAL)
            assert ("question-two" in brief_text) == (epic == SIBLING)
        lane_text = (await ledger.request("brief", {"lane": LANE}, OPERATOR))["text"]
        for kind in rows_by_kind:
            expected = [f"{epic}-{kind}-{index}" for index in reversed(range(6))
                        for epic in (GOAL, SIBLING)][:5]
            observed = [token.split(":", 1)[-1] for line in lane_text.splitlines() for token in line.split()
                        if token.split(":", 1)[-1].startswith((f"{GOAL}-{kind}-", f"{SIBLING}-{kind}-"))]
            assert observed == expected
        assert "completed 1" in lane_text and "backlog 1" in lane_text
        timeline = (await ledger.request("timeline", {"lane": LANE, "kind": "lane_update"}, OPERATOR))["entries"]
        assert len(timeline) == 12 and all(row["detail"] == "milestone" for row in timeline)
        assert "outside" not in {row["subject_id"] for row in (await ledger.request(
            "timeline", {"lane": LANE}, OPERATOR))["entries"]}
        empty = (await ledger.request("brief", {"goal": "epic_no_lane"}, OPERATOR))["text"]
        assert "Gap no lane" in empty and "Gap no members" in empty
        assert "have observations that are not fresh" not in empty
        def stale(conn):
            with conn:
                conn.execute("UPDATE v2_work_item_observations "
                             "SET record_json=json_set(record_json,'$.member.observation.quality','stale') WHERE spec_id=?",
                             (MEMBER,))
        await h.store.submit(stale)
        stale_brief = (await ledger.request("brief", {"goal": GOAL}, OPERATOR))["text"]
        assert "Gap 1 members have observations that are not fresh" in stale_brief
        assert "Gap no lane" not in stale_brief and "Gap no members" not in stale_brief
        lead = await h.store.open_session("fixture-root", "lane-lead", provider="codex", role="lead",
                                          visibility="visible", pane_status="pane_alive")
        def live_lead(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET bound_stream_id=?,bound_generation=? WHERE lane_id=?",
                             ("fixture-root:lane-lead", lead["session_generation"], LANE))
        await h.store.submit(live_lead)
        lane_brief = (await ledger.request("brief", {"lane": LANE}, OPERATOR))["text"]
        assert "lead fixture-root:lane-lead" in lane_brief and "Gap no live lead" not in lane_brief
    run(tmp_path, body)


def test_brief_lists_five_recent_question_answers_and_rulings(tmp_path):
    import re
    import thread_tags as tags

    async def body(h):
        await h.store.submit(seed_brief)

        def seed(conn):
            with conn:
                for index in range(7):
                    stamp = f"2026-01-02T00:00:{index:02d}Z"
                    q_kind = "answer" if index % 2 else "question"
                    for kind in (q_kind, "ruling"):
                        entry = tags.Entry((kind, "", f"current-{index}"), kind, stamp, "author", "Stored words", {})
                        tags.add_tags(conn, entry, [("goal", GOAL)], origin="event")
                for kind in ("answer", "ruling"):
                    for identity, target in (("sibling", SIBLING), ("outside", "epic_unrelated")):
                        entry = tags.Entry((kind, "", identity), kind, "2026-01-03T00:00:00Z",
                                           "author", "Stored words", {})
                        tags.add_tags(conn, entry, [("goal", target)], origin="event")

        await h.store.submit(seed)
        h.ledger.server = SimpleNamespace(notify=SimpleNamespace(_db=Questions()))
        for target, expected in (({"goal": GOAL}, [f"current-{i}" for i in range(6, 1, -1)]),
                                 ({"lane": LANE}, ["sibling", *[f"current-{i}" for i in range(6, 2, -1)]])):
            result = await h.ledger.request("brief", target, OPERATOR)
            text = result["text"]
            assert "Questions and answers\n" in text and "Rulings\n" in text
            assert re.findall(r"\b(?:question|answer):([\w-]+)", text) == expected
            assert re.findall(r"\bruling:([\w-]+)", text) == expected
            assert "outside" not in text
    run(tmp_path, body)
