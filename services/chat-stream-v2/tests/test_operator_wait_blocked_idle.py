"""Exercise stale blocked items through the inventory pass and delivery fence."""
from datetime import datetime, timezone
import json
import time

import pytest

from _shared.work_observations import read_work_candidate
from sessions import VerbError
from test_question_contract_d3 import _ask
from test_work_item_tracking import FIRST, SECOND, dispatch, instance, isolated_config, notices, observed
from test_work_lane_alert_sink import adopt, drain
from test_work_lane_episodes import seed_observations

FD = "fixture:v2-test"
CAUSE = "blocked_idle"
STOPPED = "seats_on_stopped_item"
STALE = 24 * 3600


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


@pytest.fixture
def tracking_clock(monkeypatch, isolated_config):
    clock = [int(time.time())]
    monkeypatch.setenv("WORK_LANE_STALE_H", "24")
    monkeypatch.setenv("PENTACLE_ITEM_TRACKING_RELEASE", "1")
    monkeypatch.setattr("store_work_lanes._now", lambda: timestamp(clock[0]))
    return clock


async def causes(s):
    return await s.store.submit(lambda conn: {
        row["spec_id"]: set(json.loads(row["causes"]))
        for row in conn.execute("SELECT * FROM v2_item_tracking WHERE cleared_at IS NULL")
    })


async def write_fixture(s, root, clock, *, status="blocked", line="Waiting for a delivery.",
                        parked=False, checked=False, previous=None):
    folder = root / "work" / status / "demo__span"
    folder.mkdir(parents=True, exist_ok=True)
    if previous is not None and previous != folder:
        for name in ("spec.md", "summary.md"):
            (previous / name).unlink()
    criterion = "x" if checked else " "
    spec = f"---\nid: {FIRST}\ntitle: The fixture\n---\n## Acceptance Criteria\n- [{criterion}] Review.\n"
    if parked:
        spec += "\n## Tracking\n- parked: 2026-11-25 issue-1 — Keep the recorded criterion.\n"
    (folder / "spec.md").write_text(spec)
    (folder / "summary.md").write_text(f"**Status** — {line}\n\n**Next action** — Follow up.\n")
    candidate = read_work_candidate(folder, status, now=time.time(), quiet_s=0)
    assert candidate["quality"] == "fresh"
    await s.store.reconcile_work_observations(
        dict(available=True, root_configured=True, candidates={FIRST: [candidate]},
             errors={}, scanned_at=clock),
        settle_s=0, sweep=True,
    )
    return folder


async def seed_blocked(s, clock, *, quality="fresh", clock_known=True, available=True):
    row = observed(FIRST, "blocked")
    row["observation"]["quality"] = quality
    if clock_known:
        row["checkpoint_first_observed_at"] = timestamp(clock - STALE - 1)
    await seed_observations(s.store, [row], available=available)


async def ask(s, question, spec, *, ttl=None):
    request = _ask(question, producer=FD)
    request["_auth_context"]["session_generation"] = s.origin["session_generation"]
    request["envelope"]["spec_id"] = spec
    if ttl is not None:
        request["envelope"]["ttl_seconds"] = ttl
    response = await s.notify.prompt(request)
    assert response["type"] == "prompt.ask.ok", response
    return response["question"]


@pytest.mark.asyncio
@pytest.mark.parametrize("parked", [False, True])
async def test_blocked_first_notice_and_hourly_repeat(tmp_path, tracking_clock, parked):
    async with instance(tmp_path) as s:
        s.inventory.open_questions = s.notify.open_questions_by_spec
        await write_fixture(s, tmp_path, tracking_clock[0] - STALE, parked=parked)
        await drain(s)
        assert await causes(s) == {}
        assert await notices(s) == []

        tracking_clock[0] += 1
        await drain(s)
        assert await causes(s) == {FIRST: {CAUSE}}
        first, = await notices(s)
        assert first["meta"]["delivery_type"] == "initial"
        assert (
            "Blocked with no update for over 24 hours. Do one: clear the blocker and move "
            "the item to its real status; if it needs the operator, have the front desk ask him "
            f"with a card for this item; for an outside wait, run agent-orch work defer {FIRST} "
            "--until <time> --reason <text> and name the party; or, if the "
            "operator has set it aside, move it to backlog with the reason."
        ) in first["body"]
        assert await dispatch(s) == 1
        delivered, = await notices(s)
        assert first["notice_id"] in s.provider.pastes[0]
        tracking_clock[0] = datetime.fromisoformat(delivered["delivered_at"]).timestamp() + 3599
        await drain(s)
        assert len(await notices(s)) == 1
        tracking_clock[0] += 1
        await drain(s)
        first, repeat = await notices(s)
        assert repeat["meta"]["delivery_type"] == "repeat"
        assert repeat["meta"]["occurrence"] == first["meta"]["occurrence"]
        assert await dispatch(s) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", ["status_line", "checked", "backlog", "ready_for_dev"])
async def test_fresh_progress_or_leaving_blocked_clears_pending_notice(tmp_path, tracking_clock, reset):
    async with instance(tmp_path) as s:
        s.inventory.open_questions = s.notify.open_questions_by_spec
        previous = await write_fixture(s, tmp_path, tracking_clock[0] - STALE - 1)
        await drain(s)
        first, = await notices(s)
        status = reset if reset in {"backlog", "ready_for_dev"} else "blocked"
        line = "The delivery was chased today." if reset == "status_line" else "Waiting for a delivery."
        await write_fixture(s, tmp_path, tracking_clock[0], status=status, line=line,
                            checked=reset == "checked", previous=previous)
        await drain(s)
        assert CAUSE not in (await causes(s)).get(FIRST, ())
        assert await dispatch(s) == 0
        assert s.provider.pastes == []
        cleared, = await notices(s)
        assert cleared["notice_id"] == first["notice_id"]
        assert cleared["terminal_reason"] == "tracking_superseded"
        tracking_clock[0] += STALE
        await drain(s)
        assert CAUSE not in (await causes(s)).get(FIRST, ())
        tracking_clock[0] += 1
        await drain(s)
        assert (CAUSE in (await causes(s)).get(FIRST, ())) is (status == "blocked")


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["none", "parked_lane", "parked_goal", "done_lane"])
@pytest.mark.parametrize("seat", [False, True])
async def test_blocked_condition_is_independent_of_lane_goal_and_seat(
    tmp_path, tracking_clock, placement, seat,
):
    async with instance(tmp_path) as s:
        s.inventory.open_questions = s.notify.open_questions_by_spec
        if placement != "none":
            lane = await adopt(s, members=[FIRST])

            def place(conn):
                with conn:
                    if placement == "parked_lane":
                        conn.execute("UPDATE v2_assistant_composite_lanes SET parked_at=?,parked_reason=? "
                                     "WHERE lane_id=?", (timestamp(tracking_clock[0]), "Later", lane["lane_id"]))
                    elif placement == "done_lane":
                        conn.execute("UPDATE v2_assistant_composite_lanes SET work_state='done' WHERE lane_id=?",
                                     (lane["lane_id"],))
                    else:
                        raw = conn.execute("SELECT state_json FROM v2_work_index_state").fetchone()[0]
                        state = json.loads(raw)
                        goal, = state["goal_observations"].values()
                        goal["facts"].update(parked_at="2026-12-01", parked_reason="Later")
                        conn.execute("UPDATE v2_work_index_state SET state_json=?", (json.dumps(state),))

            await s.store.submit(place)
        await seed_blocked(s, tracking_clock[0])
        if seat:
            await s.store.open_session("fixture", "item-lead", role="lead", provider="shell",
                                       assigned_spec_id=FIRST, parent_stream_id=FD, pane_status="pane_alive")
        await drain(s)
        lanes = await s.store.work_lane_rows(include_done=True)
        if placement == "none":
            assert lanes == []
        else:
            (placed,) = lanes
            assert any(member["spec_id"] == FIRST for member in placed["_members"])
            if placement == "parked_lane":
                assert placed["parked_at"] is not None
            elif placement == "done_lane":
                assert placed["work_state"] == "done"
            else:
                goal, = placed["_goals"].values()
                assert goal["facts"]["parked_at"] == "2026-12-01"
        assert (await causes(s))[FIRST] == ({CAUSE, STOPPED} if seat else {CAUSE})
        notice, = await notices(s)
        assert {c["condition"] for c in notice["meta"]["tracking_causes"]} == (await causes(s))[FIRST]
        if seat:
            await ask(s, "q-hold", FIRST)
            await drain(s)
            assert (await causes(s))[FIRST] == {STOPPED}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["answered", "dismissed", "expired"])
@pytest.mark.parametrize("aged", [False, True])
async def test_open_question_holds_only_its_item_and_last_terminal_releases(
    tmp_path, tracking_clock, terminal, aged,
):
    async with instance(tmp_path) as s:
        s.inventory.open_questions = s.notify.open_questions_by_spec
        await ask(s, "q-unrelated", SECOND)
        await write_fixture(s, tmp_path, tracking_clock[0] - STALE - 1)
        await drain(s)
        assert (await causes(s))[FIRST] == {CAUSE}
        q = await ask(s, "q-last", FIRST, ttl=60 if terminal == "expired" else None)
        await drain(s)
        assert await causes(s) == {}

        # A held key remains a hold even when there is no question needing an answer now.
        async def snoozed_group():
            return {FIRST: [{"question_id": "q-held", "now": False, "reader": None}]}
        s.inventory.open_questions = snoozed_group
        await drain(s)
        assert await causes(s) == {}
        s.inventory.open_questions = s.notify.open_questions_by_spec

        if not aged:
            await write_fixture(s, tmp_path, tracking_clock[0], line="Today the delivery was chased.")
        if terminal == "answered":
            response = await s.notify.prompt({
                "type": "prompt.answer", "question_id": "q-last", "selections": ["yes"],
                "_auth_context": {"operator_authenticated": True},
            })
            assert response["type"] == "prompt.answer.ok", response
        elif terminal == "dismissed":
            response = await s.notify.prompt({
                "type": "prompt.cancel", "question_id": "q-last",
                "_auth_context": {"stream_id": FD, "token_verified": True,
                                  "session_generation": s.origin["session_generation"]},
            })
            assert response["type"] == "prompt.cancel.ok", response
        else:
            assert q["notification_id"] in await s.notify._db.call("expire_due", timestamp(time.time() + 120))
        persisted = await s.notify._db.call("get_agent_question", "q-last")
        assert persisted["state"] == terminal
        await drain(s)
        assert (CAUSE in (await causes(s)).get(FIRST, ())) is aged


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", ["no_questions_source", "question_read", "index", "observation", "clock"])
async def test_uncertain_input_neither_opens_nor_clears(tmp_path, tracking_clock, uncertain):
    async def failed_read():
        raise OSError("question source unavailable")

    async with instance(tmp_path) as s:
        async def observe_uncertainty():
            s.inventory.open_questions = {
                "no_questions_source": None, "question_read": failed_read,
            }.get(uncertain, s.notify.open_questions_by_spec)
            await seed_blocked(
                s, tracking_clock[0], available=uncertain != "index",
                quality="stale" if uncertain == "observation" else "fresh",
                clock_known=uncertain != "clock",
            )
            await drain(s)

        await observe_uncertainty()
        assert await causes(s) == {}
        s.inventory.open_questions = s.notify.open_questions_by_spec
        await seed_blocked(s, tracking_clock[0])
        await drain(s)
        assert (await causes(s))[FIRST] == {CAUSE}
        await observe_uncertainty()
        assert (await causes(s))[FIRST] == {CAUSE}
        assert await dispatch(s) == 0
        assert s.provider.pastes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fence", ["restart", "failed_read", "held_item"])
async def test_pending_mixed_notice_is_fenced_and_verified_stop_notice_is_delivered(
    tmp_path, tracking_clock, fence,
):
    async with instance(tmp_path) as s:
        s.inventory.open_questions = s.notify.open_questions_by_spec
        await seed_blocked(s, tracking_clock[0])
        await s.store.open_session("fixture", "item-lead", role="lead", provider="shell",
                                   assigned_spec_id=FIRST, parent_stream_id=FD, pane_status="pane_alive")
        await drain(s)
        mixed, = await notices(s)
        assert {c["condition"] for c in mixed["meta"]["tracking_causes"]} == {CAUSE, STOPPED}
        if fence != "restart":
            async def read():
                if fence == "failed_read":
                    raise OSError("question source unavailable")
                return await s.notify.open_questions_by_spec()
            if fence == "held_item":
                await ask(s, "q-hold", FIRST)
                # Exercise the input fence even with a previously built notice
                # still selected. The real next pass rebuilds it below.
                held = frozenset(await s.notify.open_questions_by_spec())
                await s.store.submit(lambda _: setattr(s.store, "_tracking_question_specs", held))
                with pytest.raises(VerbError) as refused:
                    await s.store.put_tell_delivery(
                        mixed["notice_id"], {}, tracking_target=(FD, s.origin["session_generation"]),
                    )
                assert refused.value.code == "tracking_changed"
                assert await dispatch(s) == 0
                assert s.provider.pastes == []
            s.inventory.open_questions = read
            await drain(s)
            with pytest.raises(VerbError) as refused:
                await s.store.put_tell_delivery(mixed["notice_id"], {},
                                                tracking_target=(FD, s.origin["session_generation"]))
            assert refused.value.code == "tracking_changed"
            assert await dispatch(s) == 1
            assert len(s.provider.pastes) == 1 and CAUSE not in s.provider.pastes[0]
            reduced = (await notices(s))[-1]
            assert {c["condition"] for c in reduced["meta"]["tracking_causes"]} == {STOPPED}
            return

    async with instance(tmp_path) as restarted:
        with pytest.raises(VerbError) as refused:
            await restarted.store.put_tell_delivery(
                mixed["notice_id"], {}, tracking_target=(FD, restarted.origin["session_generation"]),
            )
        assert refused.value.code == "tracking_changed"
        assert await dispatch(restarted) == 0
        assert restarted.provider.pastes == []
        await drain(restarted)
        assert await dispatch(restarted) == 1
        assert CAUSE not in restarted.provider.pastes[0]
        restarted.inventory.open_questions = restarted.notify.open_questions_by_spec
        await drain(restarted)
        assert await dispatch(restarted) == 1
        assert CAUSE in restarted.provider.pastes[-1]


@pytest.mark.asyncio
async def test_snoozed_question_holds_blocked_item_until_returned_question_is_answered(
    tmp_path, tracking_clock, monkeypatch,
):
    notification_clock = [time.time()]
    monkeypatch.setattr("_shared.notifications_store._iso_now", lambda: timestamp(notification_clock[0]))
    async with instance(tmp_path) as s:
        s.inventory.open_questions = s.notify.open_questions_by_spec
        await adopt(s, members=[FIRST])
        await seed_blocked(s, tracking_clock[0])
        await ask(s, "q-later", FIRST, ttl=20)

        async def activity():
            await drain(s)
            frame = await s.inventory.current()
            (lane,) = frame["lanes"]
            return lane["activity"]

        assert await activity() == "waiting_on_you"
        assert await notices(s) == []
        returned_at = notification_clock[0] + 600
        result = await s.notify.prompt({
            "type": "prompt.snooze", "question_id": "q-later", "until": timestamp(returned_at),
            "_auth_context": {"operator_authenticated": True},
        })
        assert result["type"] == "prompt.snooze.ok", result
        assert await activity() == "blocked"
        assert await s.notify.open_questions_by_spec() == {
            FIRST: [{"question_id": "q-later", "now": False, "reader": None}]}
        assert await notices(s) == []

        notification_clock[0] = returned_at + 1
        await s.notify.expire_once()
        assert await activity() == "waiting_on_you"
        assert await notices(s) == []
        result = await s.notify.prompt({
            "type": "prompt.answer", "question_id": "q-later", "selections": ["yes"],
            "_auth_context": {"operator_authenticated": True},
        })
        assert result["type"] == "prompt.answer.ok", result
        assert await activity() == "blocked"
        assert await causes(s) == {FIRST: {CAUSE}}
        assert await dispatch(s) == 1
