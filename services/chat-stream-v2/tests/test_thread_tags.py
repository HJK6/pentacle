"""Episode invariants, source scoping and current-generation authorization."""

from types import SimpleNamespace

import pytest

from test_assistant_owed import ROOT, auth, run
from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR, seed_brief
from test_thread_filing import insert_receipt

OTHER = "fixture-root:other"
ADVISOR = "fixture-root:advisor"


def test_action_table_preserves_setter_and_retirement(tmp_path):
    async def body(h):
        import thread_tags as tags
        from thread_ledger import Ledger
        await h.route("input")
        ledger = Ledger(h.store, h.composite)
        async def change(action, value, caller=None):
            return (await ledger.request("tag." + action, {
                "subject": "operator_message:input", "tag": value}, caller or auth(h)))["episode"]
        first_none = await change("add", "none")
        assert await change("add", "none") == first_none
        first = await change("add", "goal:" + GOAL)
        assert await change("add", "goal:" + GOAL) == first
        await change("add", "goal:epic_second")
        assert await change("remove", "lane:" + LANE) is None
        retired = await change("remove", "goal:" + GOAL, OPERATOR)
        assert retired["retired_by"] == OPERATOR["operator_principal"] and retired["retired_generation"] is None
        second = await change("add", "goal:" + GOAL)
        assert second["id"] != first["id"]
        await change("add", "none")
        await change("add", "lane:" + LANE)
        last_none = await change("remove", "lane:" + LANE)
        assert last_none["target_kind"] == "none"
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await change("remove", "none")
        result = await ledger.request("tags", {"subject": "operator_message:input"}, OPERATOR)
        episodes = result["episodes"]
        assert [row["id"] for row in episodes if row["retired_at"] is None] == [last_none["id"]]
        assert episodes[0]["set_by"] == episodes[0]["retired_by"] == ROOT
        assert episodes[0]["set_generation"] == episodes[0]["retired_generation"] == h.generation
        assert tags.instant(episodes[0]["set_at"]) <= tags.instant(episodes[0]["retired_at"])
        await ledger.request("setting.set", {"name": tags.KINDS, "value": "goal,lane,project"}, OPERATOR)
        assert (await change("add", "project:project.related:123"))["target_kind"] == "project"
    run(tmp_path, body)


def test_ambiguous_direct_receipt_and_own_stream_authority(tmp_path):
    async def body(h):
        from thread_ledger import Ledger
        other = await h.store.open_session("fixture-root", "other", provider="codex", pane_pid="4243")
        advisor = await h.store.open_session("fixture-root", "advisor", provider="codex", pane_pid="4244")
        other_auth = {"token_verified": True, "stream_id": OTHER, "session_generation": other["session_generation"]}
        advisor_auth = {"token_verified": True, "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}
        server = SimpleNamespace(lane_rulings=SimpleNamespace(binding_conn=lambda _conn: {
            "state": "ready", "stream_id": ADVISOR, "generation": advisor_auth["session_generation"]}))
        ledger = Ledger(h.store, h.composite, server)
        def seed(conn):
            with conn:
                insert_receipt(conn, 1, request="shared")
                insert_receipt(conn, 2, request="shared")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id=? WHERE rowid=2", (OTHER,))
        await h.store.submit(seed)
        base = {"subject": "direct_message:shared"}
        for caller in (OPERATOR, auth(h), advisor_auth):
            with pytest.raises(ValueError, match="thread_subject_ambiguous"):
                await ledger.request("tags", base, caller)
        with pytest.raises(ValueError, match="thread_subject_ambiguous"):
            await ledger.request("tag.add", base | {"tag": "none"}, OPERATOR)
        assert (await ledger.request("tag.add", base | {"tag": "none"}, other_auth))["episode"]["subject_stream"] == OTHER
        assert (await ledger.request("tags", base, other_auth))["subject"][1] == OTHER
        assert (await ledger.request("tags", base | {"stream": ROOT}, OPERATOR))["episodes"] == []
        assert (await ledger.request("tags", base | {"stream": OTHER}, OPERATOR))["episodes"][0]["target_kind"] == "none"
        for action, args in (("tags", base | {"stream": ROOT}), ("timeline", {"stream": ROOT}),
                             ("audit", {}), ("setting.get", {"name": "thread.filing.enabled"})):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request(action, args, other_auth)
        derived = other_auth | {"operator_authenticated": True, "operator_principal": "agent:fixture"}
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await ledger.request("rebuild", {}, derived)
        for caller in (auth(h) | {"session_generation": "stale"},
                       advisor_auth | {"session_generation": "stale"},
                       other_auth | {"scoped_principal": True},
                       other_auth | {"dot_principal": True}):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request("timeline", {"stream": OTHER}, caller)
        assert (await ledger.request("timeline", {"stream": OTHER}, advisor_auth))["entries"]
        assert "none" in (await ledger.request("audit", {}, advisor_auth))["categories"]
        for action, args in (("setting.set", {"name": "thread.filing.enabled", "value": "on"}),
                             ("rebuild", {}), ("tag.remove", base | {"stream": OTHER, "tag": "goal:" + GOAL})):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request(action, args, advisor_auth)
    run(tmp_path, body)


def test_spec_and_seat_resolvers(tmp_path):
    async def body(h):
        import thread_tags as tags
        await h.store.submit(seed_brief)
        def check(conn):
            with conn:
                conn.execute("UPDATE sessions SET assigned_spec_id=? WHERE host=? AND session_name=?",
                             (MEMBER, *ROOT.split(":")))
                assert tags.seat_targets(conn, ROOT, front_desk=None) == [("goal", GOAL), ("lane", LANE)]
                assert tags.seat_targets(conn, ROOT, front_desk=ROOT) == [tags.NONE]
                assert tags.spec_targets(conn, "spec_example__unknown") == [tags.NONE]
                conn.execute("""UPDATE v2_work_index_state SET state_json=json_set(state_json,?,NULL)""",
                             (f"$.goal_observations.{GOAL}.facts.lane_id",))
                assert tags.spec_targets(conn, MEMBER) == [("goal", GOAL)]
                conn.execute("UPDATE v2_work_item_observations SET record_json=json_remove(record_json,'$.last_good._epic') WHERE spec_id=?",
                             (MEMBER,))
                conn.execute("UPDATE v2_assistant_composite_lanes SET members_json=? WHERE lane_id=?",
                             ('["' + MEMBER + '"]', LANE))
                assert tags.spec_targets(conn, MEMBER) == [("lane", LANE)]
        await h.store.submit(check)
    run(tmp_path, body)
