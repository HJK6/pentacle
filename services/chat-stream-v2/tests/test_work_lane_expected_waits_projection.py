"""Expected waits in the lane projection: parallel view fields, legacy fields unchanged."""
from datetime import datetime, timedelta
import json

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


def project(source, questions=None, now=NOW, **kw):
    return project_lane(source, None, now, all_members=True, sessions_by_stream={},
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
    # The lane also has ready work, so it keeps its ordinary activity.
    assert shown["waiting"] == {"items": 1, "next_check": WIRE, "activity": "idle"}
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


# --- Revision at the clock crossing (QA 2acbc29f defect 1) ---

def _shown(source):
    return {"lane": {"lane_id": source["lane_id"], "version": source["version"],
                     "members_json": json.dumps([m["spec_id"] for m in source["_members"]])},
            "events": [], "updates": [], "_work_index": {"available": True}}


def test_expiry_changes_the_shared_revision_and_a_paged_read_restarts_into_one_clock(monkeypatch):
    """40 members, x00 and x39 wait to one deadline; page 1 is read before it, the rest at it."""
    from types import SimpleNamespace
    from agent_orch import work_lane_cli
    from work_lanes_projection import page_lane_detail
    waits = {0, 39}
    members = [item(f"spec_demo__x{n:02d}", "blocked" if n in waits else "ready_for_dev", "epic_a",
                    wait(until=LATER) if n in waits else None) for n in range(40)]
    source = lane(members, [("epic_a", 1, {})], _detail_revision="a" * 64)
    clock = {"now": NOW}

    def detail(**kw):
        projected = project(source, now=clock["now"])
        return page_lane_detail(_shown(source), projected, members_limit=32, **kw)

    def inventory():
        return project_lane(source, None, clock["now"], sessions_by_stream={}, questions_by_spec={})["detail_revision"]

    first = detail()
    assert first["members_next"] == "spec_demo__x31"
    before = first["detail_revision"]
    assert inventory() == before
    clock["now"] = LATER  # one continuous clock crosses the shared deadline
    assert inventory() == detail()["detail_revision"] != before

    monkeypatch.setattr(work_lane_cli, "_call", lambda _args, request: detail(
        **({"members_after": request["members_after"]} if "members_after" in request else {})))
    result = work_lane_cli._complete_members(SimpleNamespace(), {}, first)
    states = {m["spec_id"]: m["expected_wait"]["state"] for m in result["members"] if "expected_wait" in m}
    assert states == {"spec_demo__x00": "due", "spec_demo__x39": "due"}
    assert result["detail_revision"] != before
    assert "waiting" not in result["projection"]


def test_a_lane_without_waits_keeps_its_stored_revision():
    source = lane([item("spec_demo__next", "ready_for_dev", "epic_a")], [("epic_a", 1, {})], _detail_revision="a" * 64)
    assert project(source)["detail_revision"] == "a" * 64


# --- Validity across statuses and index quality (advisor D1+) ---

def test_future_waits_on_a_stale_or_unknown_index_or_an_in_progress_item_are_not_valid():
    cases = {
        "stale": dict(status="blocked", quality="stale", available=True),
        "unknown_index": dict(status="blocked", quality="fresh", available=False),
        "in_progress": dict(status="in_progress", quality="fresh", available=True),
    }
    for name, case in cases.items():
        found = item("spec_demo__observe", case["status"], "epic_a", wait())
        found["observation"] = {"quality": case["quality"]}
        source = lane([found, item("spec_demo__next", "ready_for_dev", "epic_a")], [("epic_a", 1, {})],
                      _detail_revision="a" * 64)
        source["_work_index_available"] = case["available"]
        shown = project(source)
        assert shown["members"][0]["expected_wait"]["state"] == "unverified", name
        assert "waiting" not in shown and "goal_view_classes" not in shown, name
        assert "waiting" not in shown["visibility_counts"], name
        row = dict(wait(), spec_id="spec_demo__observe")
        assert not expected_waits.deferring(row, found, expected_waits.epoch(NOW), available=case["available"]), name
    fresh = item("spec_demo__observe", "blocked", "epic_a", wait())
    row = dict(wait(), spec_id="spec_demo__observe")
    assert expected_waits.deferring(row, fresh, expected_waits.epoch(NOW), available=True)
    reminder = {"until_at": LATER, "deferred_by": "the operator", "reason": "Snoozed."}
    assert expected_waits.deferring(reminder, {"status": "in_progress", "observation": {"quality": "stale"}},
                                    expected_waits.epoch(NOW), available=False)


def test_brief_summary_counts_only_valid_waits_as_expected():
    def row(spec, status="blocked", quality="fresh", until=LATER, ended=None, next_action="Compare wake counts."):
        found = dict(wait(until=until, ended=ended), spec_id=spec)
        record = {"member": {"spec_id": spec, "status": status, "observation": {"quality": quality},
                             "next_action_text": next_action}}
        return {**found, "record_json": json.dumps(record), "index_state_json": json.dumps({"available": True})}
    rows = [row("spec_demo__valid"), row("spec_demo__stale", quality="stale"), row("spec_demo__busy", status="in_progress"),
            row("spec_demo__due", until=PAST), row("spec_demo__gone", ended=PAST),
            {**row("spec_demo__unindexed"), "index_state_json": json.dumps({"available": False})}]
    facts = expected_waits.summary(rows, NOW)
    assert (facts["waiting"], facts["returned"], facts["unverified"]) == (1, 2, 3)
    assert facts["next_check"] == LATER
    assert [r["spec_id"] for r in facts["returned_rows"]] == ["spec_demo__due", "spec_demo__gone"]


# --- Mixed work keeps its activity (advisor D2+) ---

def test_a_mixed_lane_keeps_its_ordinary_activity_and_an_all_waiting_lane_reads_waiting():
    mixed = project(lane([item("spec_demo__observe", "blocked", "epic_a", wait()),
                          item("spec_demo__next", "ready_for_dev", "epic_b")],
                         [("epic_a", 1, {}), ("epic_b", 2, {})]))
    assert mixed["activity"] == "blocked"  # raw, for older readers
    assert mixed["waiting"] == {"items": 1, "next_check": WIRE, "activity": "idle"}
    alone = project(lane([item("spec_demo__observe", "blocked", "epic_a", wait()),
                          item("spec_demo__done", "completed", "epic_b")],
                         [("epic_a", 1, {}), ("epic_b", 2, {})]))
    assert alone["waiting"]["activity"] == "waiting"


# --- Ordering across both caps (QA defect 3) ---

def _goal_lane(specs):
    """specs: (epic, rank, status, until or None)."""
    members = [item(f"spec_demo__{epic}", status, epic, wait(until=until) if until else None)
               for epic, _, status, until in specs]
    return lane(members, [(epic, rank, {}) for epic, rank, _, _ in specs])


def _later(days):
    return (datetime.fromisoformat(NOW.replace("Z", "+00:00")) + timedelta(days=days)).isoformat()


def test_the_preview_keeps_the_earliest_waits_and_puts_them_before_finished_goals():
    nine = project_lane(_goal_lane([(f"w{n}", n, "blocked", _later(20 - n)) for n in range(9)]), None, NOW,
                        sessions_by_stream={}, questions_by_spec={})
    sent = {goal["goal_id"] for goal in nine["goals"]}
    assert goal_id("w8") in sent and goal_id("w0") not in sent  # earliest review kept, latest dropped
    done = project_lane(_goal_lane([(f"d{n}", n, "completed", None) for n in range(8)]
                                   + [("w9", 9, "blocked", LATER)]), None, NOW, sessions_by_stream={}, questions_by_spec={})
    assert goal_id("w9") in {goal["goal_id"] for goal in done["goals"]}
    assert done["goal_classes"].startswith("dddd")  # legacy letters stay raw for the goals sent


def test_more_than_64_goals_still_order_actionable_work_before_waits():
    specs = [("wait", 0, "blocked", LATER), ("next", 1, "ready_for_dev", None)] + [
        (f"d{n:02d}", n + 2, "completed", None) for n in range(63)]
    shown = project(_goal_lane(specs))
    assert shown["goals_total"] == 65
    assert "goal_road" not in shown and all("pos" not in goal for goal in shown["goals"])  # legacy cap unchanged
    by_id = {goal["goal_id"]: goal for goal in shown["goals"]}
    assert by_id[goal_id("next")]["view_pos"] == 0 and by_id[goal_id("wait")]["view_pos"] == 1
    assert len(shown["goal_view_road"]) == 65 and shown["goal_view_road"][:2] == "qx"
