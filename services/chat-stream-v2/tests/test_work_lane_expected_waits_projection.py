"""Expected waits in the lane projection: parallel view fields, legacy fields unchanged."""
from datetime import datetime, timedelta

from _shared.work_goals import goal_id
from test_work_lane_episodes import NOW, member
import work_expected_waits as expected_waits
from work_lanes_projection import build_frame, project_lane

LATER = (datetime.fromisoformat(NOW.replace("Z", "+00:00")) + timedelta(days=30)).isoformat()
SOONER = (datetime.fromisoformat(NOW.replace("Z", "+00:00")) + timedelta(days=5)).isoformat()
PAST = (datetime.fromisoformat(NOW.replace("Z", "+00:00")) - timedelta(seconds=1)).isoformat()
WIRE = expected_waits.wire_time(LATER)


def wait(until=LATER, ended=None):
    return {"until_at": until, "deferred_by": "the operator", "reason": "Thirty-day comparison.",
            "wait_kind": "expected", "registered_at": NOW, "ended_at": ended, "ended_reason": ended and "next_action_missing"}


def item(spec, status, epic=None, row=None, next_action="Compare wake counts.", **extra):
    found = dict(member(status), spec_id=spec, next_action_text=next_action, **extra)
    if epic:
        found["goal_id"] = goal_id(epic)
    if row:
        found["_wait"] = row
    return found


def lane(members, goals, **extra):
    return {"lane_id": "wl-fixture", "stream_id": "fixture:assistant", "version": 1, "work_state": "active",
            "work_state_reason": "fd", "title": "Fixture", "owner_kind": "fd", "_work_index_available": True,
            "_goals": {epic: {"facts": {"title": epic, "rank": rank, **facts}, "quality": "fresh"}
                       for epic, rank, facts in goals},
            "_members": members, **extra}


def project(source, questions=None, **kw):
    return project_lane(source, None, NOW, all_members=True, sessions_by_stream={},
                        questions_by_spec=questions if questions is not None else {}, **kw)


def test_all_waiting_goal_moves_below_actionable_goals_and_legacy_fields_stay_blocked():
    source = lane([item("spec_demo__observe", "blocked", "epic_a", wait()),
                   item("spec_demo__next", "ready_for_dev", "epic_b")],
                  [("epic_a", 1, {}), ("epic_b", 2, {})])
    shown = project(source)
    # Older readers: unchanged raw letters, four counts, blocked activity and counts.
    assert shown["goal_classes"] == "bq-" and shown["goal_road"] == "bq"
    assert shown["goal_counts"] == [0, 1, 1, 0]
    assert shown["activity"] == "blocked"
    assert shown["visibility_counts"]["blocked"] == 1
    # Updated readers.
    assert shown["goal_view_classes"] == "xq-" and shown["goal_view_road"] == "qx"
    assert shown["goal_view_counts"] == [0, 0, 1, 0, 1]
    by_id = {goal["goal_id"]: goal for goal in shown["goals"]}
    waiting, actionable = by_id[goal_id("epic_a")], by_id[goal_id("epic_b")]
    assert (waiting["pos"], waiting["view_pos"], actionable["view_pos"]) == (0, 1, 0)
    assert waiting["wait"] == {"items": 1, "next_check": WIRE}
    assert waiting["blocked"] == 1 and waiting["waiting"] == 1
    assert shown["waiting"] == {"items": 1, "next_check": WIRE, "activity": "waiting"}
    assert shown["visibility_counts"]["waiting"] == 1
    observed = next(m for m in shown["members"] if m["spec_id"] == "spec_demo__observe")
    assert observed["status"] == "blocked"
    assert observed["expected_wait"] == {"state": "waiting", "until": WIRE, "reason": "Thirty-day comparison.",
                                         "by": "the operator", "registered_at": expected_waits.wire_time(NOW)}


def test_mixed_goal_keeps_its_place_and_shows_its_breakdown():
    source = lane([item("spec_demo__observe", "blocked", "epic_a", wait()),
                   item("spec_demo__queued", "ready_for_dev", "epic_a"),
                   item("spec_demo__other", "ready_for_dev", "epic_b")],
                  [("epic_a", 1, {}), ("epic_b", 2, {})])
    shown = project(source)
    assert shown["goal_classes"] == "bq-" and shown["goal_view_classes"] == "qq-"
    mixed = shown["goals"][0]
    assert mixed["view_pos"] == mixed["pos"] == 0
    assert (mixed["blocked"], mixed["waiting"], mixed["wait"]["items"]) == (1, 1, 1)


def test_real_independent_blocker_and_snoozed_outage_stay_blocked():
    source = lane([item("spec_demo__observe", "blocked", "epic_a", wait()),
                   item("spec_demo__outage", "blocked", "epic_b")],  # an ordinary reminder deferral has no _wait
                  [("epic_a", 1, {}), ("epic_b", 2, {})])
    shown = project(source)
    assert shown["goal_view_classes"] == "xb-"
    assert shown["waiting"]["activity"] == "blocked"
    outage = next(m for m in shown["members"] if m["spec_id"] == "spec_demo__outage")
    assert "expected_wait" not in outage
    stored = project(lane([item("spec_demo__observe", "blocked", "epic_a", wait())], [("epic_a", 1, {})],
                          work_state="blocked", blocker="Supplier outage."))
    assert stored["state"] == "blocked" and stored["waiting"]["activity"] == "blocked"


def test_invalid_stale_and_question_waits_never_hide_work():
    cases = {
        "due": (dict(row=wait(until=PAST)), {}, True),
        "ended": (dict(row=wait(ended=PAST)), {}, True),
        "ended_missing": (dict(row=wait(), next_action=" "), {}, True),
        "question": (dict(row=wait()), {"spec_demo__observe": {"count": 1}}, True),
        "unverified": (dict(row=wait()), {}, False),
    }
    for name, (fields, questions, available) in cases.items():
        source = lane([item("spec_demo__observe", "blocked", "epic_a", **fields)], [("epic_a", 1, {})])
        source["_work_index_available"] = available
        shown = project(source, questions)
        state = shown["members"][0]["expected_wait"]["state"]
        assert state == {"ended_missing": "ended"}.get(name, name), name
        assert "goal_view_classes" not in shown and "waiting" not in shown, name
        assert "view_pos" not in shown["goals"][0], name


def test_waits_sort_by_review_before_finished_and_parked_goals_and_count_past_preview():
    members, goals = [], []
    for n in range(10):
        epic = f"epic_g{n}"
        goals.append((epic, n, {"parked_at": "2026-12-01", "parked_reason": "Held."} if n == 0 else {}))
        status, row = ("completed", None) if n == 1 else ("blocked", wait(until=SOONER if n == 5 else LATER))
        if n == 9:
            status, row = "ready_for_dev", None
        members.append(item(f"spec_demo__g{n}", status, epic, row))
    shown = project(lane(members, goals))
    order = sorted(shown["goals"], key=lambda goal: goal["view_pos"])
    epics = {goal_id(f"epic_g{n}"): n for n in range(10)}
    assert [epics[goal["goal_id"]] for goal in order] == [9, 5, 2, 3, 4, 6, 7, 8, 1, 0]
    assert shown["goal_view_counts"] == [0, 0, 1, 1, 8]
    preview = project_lane(lane(members, goals), None, NOW, sessions_by_stream={}, questions_by_spec={})
    assert len(preview["goals"]) == 8 and goal_id("epic_g9") in {goal["goal_id"] for goal in preview["goals"]}
    assert preview["goal_view_counts"] == shown["goal_view_counts"]


def test_shipped_marker_passes_through_a_legitimate_wait_and_unplaced_members_wait():
    shipped = {"report_id": "release-fixture", "verified_at": NOW}
    source = lane([item("spec_demo__observe", "blocked", None, wait(), shipped=shipped)], [])
    shown = project(source)
    observed = shown["members"][0]
    assert observed["shipped"] == shipped and observed["expected_wait"]["state"] == "waiting"
    assert shown["default_goal"]["wait"] == {"items": 1, "next_check": WIRE}
    assert shown["goal_classes"] == "b" and shown["goal_view_classes"] == "x"
    plain = project(lane([item("spec_demo__observe", "blocked")], []))
    assert "shipped" not in plain["members"][0]


def test_inventory_frame_keeps_lane_counts_and_adds_waiting():
    frame = build_frame([lane([item("spec_demo__observe", "blocked", "epic_a", wait())], [("epic_a", 1, {})],
                              updated_at=NOW)], {}, now_iso=NOW, questions_by_spec={})
    assert frame["counts"] == {"open": 1, "active": 1, "paused": 0, "blocked": 0}
    assert frame["lanes"][0]["waiting"]["items"] == 1
