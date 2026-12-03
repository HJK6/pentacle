"""Goal parking changes order and detail fields while preserving goal and lane facts."""
import json

import pytest
import yaml

from _shared.work_goals import goal_id, project_goals
from test_operator_wait_blocked_idle import CAUSE, FIRST, STALE, causes, instance, tracking_clock
from test_work_item_tracking import isolated_config
from test_work_lane_alert_sink import adopt, drain
from test_work_lane_goals import _goal_row, adopt_with_goal, projected, reconcile, scanner, write_goal, write_item
from test_work_lanes import run
from work_lanes_projection import page_lane_detail

PARK = {"parked_at": "2026-12-01", "parked_reason": "Wait for a future delivery."}
MIXED_STATUSES = ("backlog", "completed", "in_progress", "blocked", "backlog",
                 "completed", "backlog", "in_progress", "blocked")


def identities(projection):
    return [goal["goal_id"] for goal in projection["goals"]]


def full_letters(projection):
    return dict(zip(identities(projection), projection["goal_road"], strict=True))


def assert_preview(preview, detail, no_park_letters):
    assert preview["goal_counts"] == detail["goal_counts"]
    for index, goal in enumerate(preview["goals"]):
        assert "parked_at" not in goal and "parked" not in goal
        letter = no_park_letters[goal["goal_id"]]
        assert preview["goal_classes"][index] == letter
        assert preview["goal_road"][goal["pos"]] == letter
        assert identities(detail)[goal["pos"]] == goal["goal_id"]


def test_parked_goals_sort_last_and_keep_positions_road_letters_progress_and_counts():
    lane = _goal_row({f"goal_{i}": [(status, {})] for i, status in enumerate(MIXED_STATUSES)})
    first_id = goal_id("epic_goal_0")
    initial = project_goals(lane, all_goals=True)
    order = identities(initial)
    letters = full_letters(initial)
    assert order[0] == first_id and len(order) == 9
    first = lane["_goals"]["epic_goal_0"]["facts"]
    first.update(PARK)
    parked = project_goals(lane, all_goals=True)
    assert identities(parked) == [*order[1:], first_id]
    assert [goal["pos"] for goal in parked["goals"]] == list(range(9))
    assert parked["goals"][-1]["parked_at"] == PARK["parked_at"]
    assert all("parked_at" not in goal for goal in parked["goals"][:-1])
    assert full_letters(parked) == letters
    assert parked["goal_counts"] == initial["goal_counts"]
    for goal in parked["goals"]:
        prior = initial["goals"][order.index(goal["goal_id"])]
        assert {key: value for key, value in goal.items() if key not in {"pos", "parked_at"}} == {
            key: value for key, value in prior.items() if key != "pos"
        }
    assert_preview(project_goals(lane), parked, letters)

    third = lane["_goals"]["epic_goal_2"]["facts"]
    third.update(PARK)
    assert identities(project_goals(lane, all_goals=True)) == [
        order[1], *order[3:], order[0], order[2],
    ]
    for fields in (first, third):
        for field in PARK:
            del fields[field]
    assert project_goals(lane, all_goals=True) == initial


def test_parked_working_goal_never_displaces_an_unparked_queued_goal():
    lane = _goal_row({f"goal_{i}": [("backlog", {})] for i in range(9)})
    lane["_working_specs"] = {"spec_demo__goal_00"}
    initial = project_goals(lane, all_goals=True)
    working = initial["goals"][0]["goal_id"]
    letters = full_letters(initial)
    assert letters[working] == "w"
    assert list(letters.values()).count("q") == 8
    assert working in identities(project_goals(lane))

    lane["_goals"]["epic_goal_0"]["facts"].update(PARK)
    parked = project_goals(lane, all_goals=True)
    preview = project_goals(lane)
    assert identities(preview) == identities(initial)[1:]
    assert identities(parked)[-1] == working
    assert full_letters(parked) == letters
    assert parked["goal_counts"] == initial["goal_counts"]
    assert_preview(preview, parked, letters)


def test_all_parked_preview_keeps_existing_goal_envelope_budget():
    lane = _goal_row({f"goal_{i:02}": [("completed" if i < 56 else "in_progress", {})] for i in range(64)})
    for record in lane["_goals"].values():
        record["facts"].update(PARK, title='😀\\\"\n' * 100, target_date="9999-12-31", icon="briefcase")
    lane["_detail_revision"] = "f" * 64
    initial_full = project_goals(lane, all_goals=True)
    assert all(goal["parked_at"] == PARK["parked_at"] for goal in initial_full["goals"])
    preview = project_goals(lane)
    assert len(preview["goals"]) == 8
    assert all(goal["pos"] >= 56 for goal in preview["goals"])
    assert_preview(preview, initial_full, full_letters(initial_full))
    envelope_keys = ("goals", "goals_total", "detail_revision")
    envelope = {key: preview[key] for key in envelope_keys}
    assert len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()) <= 2624


def with_metadata(text, values):
    block = yaml.safe_dump(values, allow_unicode=True, sort_keys=False, width=2000).rstrip("\n")
    return text.replace("\n---\n", f"\n{block}\n---\n", 1)


@pytest.mark.parametrize("reason", ["Wait. " + "é" * 274, "Wait until the next review ---", "Wait --- for the review"],
                         ids=["280-characters", "dash-suffix", "dash-infix"])
def test_goal_detail_exposes_full_park_reason_and_keeps_lane_state_and_completion(tmp_path, reason):
    root = tmp_path / "memory"

    async def body(env):
        lane = await adopt_with_goal(env, state="paused", owner="operator")
        charter = write_goal(root, lane["lane_id"], rank=0)
        original_charter = charter.read_text()
        write_goal(root, lane["lane_id"], "second", rank=1)
        write_item(root, "first", status="completed")
        write_item(root, "second", status="completed", epic="epic_second")
        source = scanner(root)

        async def show():
            await reconcile(env.store, source)
            shown = await env.store.get_work_lane(lane["lane_id"])
            return shown, projected(shown)

        shown, initial = await show()
        assert initial["completion_pending"] is True
        assert initial["goals"][0]["goal_id"] == goal_id("epic_fixture")
        parked_charter = with_metadata(original_charter, {**PARK, "parked_reason": reason})
        assert f"parked_reason: {reason}\n" in parked_charter
        charter.write_text(parked_charter)
        parked_shown, parked = await show()
        assert parked["detail_revision"] != initial["detail_revision"]
        assert identities(parked) == list(reversed(identities(initial)))
        assert parked["goals"][-1]["parked_at"] == PARK["parked_at"]
        assert "parked_at" not in parked["goals"][0]
        assert parked_shown["lane"]["work_state"] == shown["lane"]["work_state"]
        assert parked["completion_pending"] == initial["completion_pending"]
        goal = page_lane_detail(parked_shown, parked, goal_filter=goal_id("epic_fixture"))
        selected = goal["projection"]["selected_goal"]
        assert selected["parked"] == {"at": PARK["parked_at"], "reason": reason}
        assert "parked_at" not in selected
        other = page_lane_detail(parked_shown, parked, goal_filter=goal_id("epic_second"))
        assert "parked" not in other["projection"]["selected_goal"]
        assert [(r["spec_id"], r["status"]) for r in goal["members"]] == [("spec_demo__first", "completed")]

        charter.write_text(original_charter)
        _, restored = await show()
        assert identities(restored) == identities(initial)
        assert all("parked_at" not in goal for goal in restored["goals"])

    run(body)


@pytest.mark.asyncio
async def test_source_parked_goal_keeps_its_overdue_blocked_item_flagged(tmp_path, tracking_clock):
    root = tmp_path / "memory"
    async with instance(tmp_path) as subject:
        subject.inventory.open_questions = subject.notify.open_questions_by_spec
        lane = await adopt(subject, members=[FIRST])
        charter = write_goal(root, lane["lane_id"])
        charter.write_text(with_metadata(charter.read_text(), PARK))
        write_item(root, "span", status="blocked")
        scan = scanner(root).scan_work_observations()
        observed, = scan["candidates"][FIRST]
        assert observed["quality"] == "fresh"
        scan["scanned_at"] = tracking_clock[0] - STALE - 10
        await subject.store.reconcile_work_observations(scan, settle_s=0, sweep=True)
        await drain(subject)
        assert await causes(subject) == {FIRST: {CAUSE}}

        shown = await subject.store.get_work_lane(lane["lane_id"])
        goal = page_lane_detail(shown, projected(shown), goal_filter=goal_id("epic_fixture"))
        assert goal["projection"]["selected_goal"]["parked"] == {
            "at": PARK["parked_at"], "reason": PARK["parked_reason"],
        }
        assert [member["spec_id"] for member in goal["members"]] == [FIRST]


@pytest.mark.parametrize("invalid", [
    {"target_date": "2026-02-30"},
    {"parked_at": "2026-02-30", "parked_reason": "Wait."},
    {"parked_at": "2026-12-01"},
    {"parked_reason": "Wait."},
    {**PARK, "parked_reason": ""},
    {**PARK, "parked_reason": " "},
    {**PARK, "parked_reason": "x" * 281},
    {**PARK, "parked_reason": "First line.\nSecond line."},
    {**PARK, "parked_reason": "Trailing line break.\n"},
])
def test_invalid_park_pair_uses_the_same_scan_and_last_good_path_as_target_date(tmp_path, invalid):
    root = tmp_path / "memory"

    async def body(env):
        lane = await adopt_with_goal(env, state="paused", owner="operator")
        source = scanner(root)
        accepted = write_goal(root, lane["lane_id"], title="Accepted before edit")
        accepted_text = accepted.read_text()
        write_item(root, "fixture")
        await reconcile(env.store, source)
        first_seen = write_goal(root, lane["lane_id"], "another")
        first_seen_text = first_seen.read_text()
        accepted.write_text(with_metadata(
            accepted_text.replace("Accepted before edit", "Invalid edit"), invalid,
        ))
        first_seen.write_text(with_metadata(first_seen_text, invalid))

        scan = source.scan_work_observations()
        assert scan["goal_errors"] == {
            str(path): {"quality": "error", "error": "work_goal_source_invalid"}
            for path in (accepted, first_seen)
        }
        await env.store.reconcile_work_observations(scan, settle_s=0, sweep=True)
        shown = await env.store.get_work_lane(lane["lane_id"])
        assert shown["_work_index"]["error"] == "work_goal_source_uncertain"
        retained, = projected(shown)["goals"]
        assert retained["goal_id"] == goal_id("epic_fixture")
        assert retained["title"] == "Accepted before edit"

        accepted.write_text(accepted_text.replace("Accepted before edit", "Repaired charter"))
        first_seen.write_text(first_seen_text)
        await reconcile(env.store, source)
        repaired = await env.store.get_work_lane(lane["lane_id"])
        assert repaired["_work_index"]["error"] is None
        goals = {goal["goal_id"]: goal["title"] for goal in projected(repaired)["goals"]}
        assert goals == {goal_id("epic_fixture"): "Repaired charter",
                         goal_id("epic_another"): "Finish the fixture"}

    run(body)
