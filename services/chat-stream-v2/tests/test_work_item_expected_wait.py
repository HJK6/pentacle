"""Expected waits on the existing deferral row: registration, renewal, due review and early end."""
import json
import sqlite3

import pytest

from test_release_accountability import _commission

from test_operator_wait_blocked_idle import FD, STALE, timestamp, tracking_clock  # noqa: F401
from test_work_item_deferral import LocalPeer, grant, request
from test_work_item_reminder_routing import LEAD, record_recipient_input, sweep
from test_work_item_tracking import FIRST, dispatch, instance, isolated_config, notices, observed  # noqa: F401
from test_work_lane_alert_sink import adopt
from test_work_lane_episodes import seed_observations

DAY = 86400
REASON = "Thirty-day comparison of wake counts."


async def seed(s, clock, *, next_action="Compare wake counts on the review date.", status="blocked", blocked_by=None):
    row = observed(FIRST, status)
    row["checkpoint_first_observed_at"] = timestamp(clock - STALE - 1)
    row["next_action_text"] = next_action
    await seed_observations(s.store, [row])
    if blocked_by is not None:
        def link(conn):
            record = json.loads(conn.execute("SELECT record_json FROM v2_work_item_observations WHERE spec_id=?",
                                             (FIRST,)).fetchone()[0])
            record["last_good"] = {**(record.get("last_good") or {}), "_blocked_by": blocked_by}
            with conn:
                conn.execute("UPDATE v2_work_item_observations SET record_json=? WHERE spec_id=?",
                             (json.dumps(record), FIRST))
        await s.store.submit(link)


async def wait_row(s):
    return await s.store.submit(lambda conn: (lambda r: dict(r) if r else None)(
        conn.execute("SELECT * FROM v2_work_item_deferrals WHERE spec_id=?", (FIRST,)).fetchone()))


async def register(s, token, until, *, reason=REASON, **extra):
    return await request(s, token=token, until=timestamp(until), reason=reason, expected_wait=True, **extra)


@pytest.mark.asyncio
async def test_registration_bounds_evidence_and_authority(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        now = tracking_clock[0]
        await seed(s, now, next_action="  ")
        desk = await grant(s, FD)
        missing = await register(s, desk, now + 30 * DAY)
        assert missing["error_code"] == "work_deferral_next_action_missing", missing
        await seed(s, now)
        for until in (now, now + 60 * DAY + 1):
            refused = await register(s, desk, until)
            assert refused["error_code"] == "work_deferral_invalid", refused
        naive = await request(s, token=desk, until="2027-01-08T12:00:00", reason=REASON, expected_wait=True)
        assert naive["error_code"] == "work_deferral_invalid", naive
        # The ordinary reminder keeps its 14-day cap.
        ordinary = await request(s, token=desk, until=timestamp(now + 30 * DAY), reason=REASON)
        assert ordinary["error_code"] == "work_deferral_invalid", ordinary
        # An item lead that is not the lane lead or desk stays denied.
        await s.store.open_session("fixture", "item-lead", provider="codex", role="lead", assigned_spec_id=FIRST)
        item_lead = await grant(s, "fixture:item-lead")
        denied = await request(s, stream="fixture:item-lead", token=item_lead, until=timestamp(now + 30 * DAY),
                               reason=REASON, expected_wait=True)
        assert denied["error_code"] == "work_deferral_unauthorized", denied
        accepted = await register(s, desk, now + 60 * DAY)
        assert accepted["type"] == "work.defer.ok" and accepted["expected_wait"] is True, accepted
        row = await wait_row(s)
        assert row["wait_kind"] == "expected" and row["registered_at"] and row["ended_at"] is None
        # Plain defer never overwrites an expected wait, and renew needs an explicit flag.
        plain = await request(s, token=desk, until=timestamp(now + DAY), reason="Snooze.")
        assert plain["error_code"] == "work_deferral_expected_wait", plain
        again = await register(s, desk, now + 40 * DAY)
        assert again["error_code"] == "work_deferral_expected_wait", again
        renewed = await register(s, desk, now + 40 * DAY, reason="Supplier moved the date.", renew=True)
        assert renewed["type"] == "work.defer.ok" and renewed["renewed"] is True, renewed
        assert (await wait_row(s))["reason"] == "Supplier moved the date."
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0


@pytest.mark.asyncio
async def test_renew_requires_a_review_without_an_expected_wait(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        reply = await register(s, desk, tracking_clock[0] + DAY, renew=True)
        assert reply["error_code"] == "work_deferral_invalid", reply
        assert await wait_row(s) is None


@pytest.mark.asyncio
async def test_due_review_is_delivered_once_before_renewal(tmp_path, monkeypatch, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        due = tracking_clock[0] + 30 * DAY
        assert (await register(s, desk, due))["type"] == "work.defer.ok"
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0
        tracking_clock[0] = due - 1
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0
        # Exact expiry, missed tick: the review is due but not yet enqueued, so renewal waits.
        tracking_clock[0] = due
        pending = await register(s, desk, due + 10 * DAY, reason="Comparison moved.", renew=True)
        assert pending["error_code"] == "work_deferral_review_pending", pending
        assert "retry" in pending["error"].lower()
        # Queued, not delivered: still refused, and the original row stays.
        await sweep(s, tracking_clock)
        pending = await register(s, desk, due + 10 * DAY, reason="Comparison moved.", renew=True)
        assert pending["error_code"] == "work_deferral_review_pending", pending
        assert (await wait_row(s))["until_at"] == timestamp(due)
        assert await dispatch(s) == 1
        assert [target for target, _ in inputs] == [LEAD]
        assert f"until {timestamp(due)} is due for review. {REASON}" in inputs[0][1]
        assert "--expected-wait --renew" in inputs[0][1]
        # Delivered: renewal succeeds at once without waiting for repeats.
        renewed = await register(s, desk, due + 10 * DAY, reason="Comparison moved.", renew=True)
        assert renewed["type"] == "work.defer.ok", renewed
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0
        assert len(inputs) == 1
        tracking_clock[0] = due + 10 * DAY
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1
        assert "Comparison moved." in inputs[-1][1]


@pytest.mark.asyncio
async def test_failure_report_ends_wait_early_and_ignores_unrelated_or_stale(tmp_path, monkeypatch, tracking_clock):
    from ledger import Ledger
    from work_expected_waits import end_for_report_conn

    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        assert (await register(s, desk, tracking_clock[0] + 30 * DAY))["type"] == "work.defer.ok"
        registered = (await wait_row(s))["registered_at"]

        def report(rid, status, spec, at):
            return {"report_id": rid, "status": status, "created_at": at,
                    "provenance_qualified_spec_ids": json.dumps([spec])}
        start = tracking_clock[0]
        assert await s.store.submit(lambda c: end_for_report_conn(c, report("old", "error", FIRST, start - 5))) == []
        assert await s.store.submit(lambda c: end_for_report_conn(c, report("other", "error", "spec_demo__other", start + 5))) == []
        assert await s.store.submit(lambda c: end_for_report_conn(c, report("fine", "done", FIRST, start + 5))) == []
        assert (await wait_row(s))["ended_at"] is None
        # A real accepted report from a seat scoped to the waiting item.
        await s.server.sessions.open("fixture", "observer", provider="shell", role="worker", no_watch=True,
                                     parent_stream_id=FD, spec_ids=[FIRST],
                                     spec_binding_provenance=_commission(FIRST, principal=FD))
        snapshot = await Ledger(s.store, sessions=s.server.sessions)._report_routing_snapshot("fixture:observer")
        assert snapshot["qualified_spec_ids"] == [FIRST]
        await s.store.put_report({"report_id": "observer-failed", "from_stream_id": "fixture:observer",
                                  "to_stream_id": FD, "msg_id": 0, "status": "error", "summary": "Comparison input missing.",
                                  "findings": [], "next_action": "none", "ingested_at": registered},
                                 routing_snapshot=snapshot)
        row = await wait_row(s)
        assert row["ended_at"] and row["ended_reason"].startswith("report error observer-failed")
        await sweep(s, tracking_clock)
        await dispatch(s)
        # The report's own notices go to its parent; the review goes to the lane lead once.
        reviews = [target for target, text in inputs if "ended early" in text]
        assert reviews == [LEAD], [x for _, x in inputs]


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["question", "dependency", "next_action"])
async def test_current_evidence_ends_wait_early(tmp_path, monkeypatch, tracking_clock, cause):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        dep = observed("spec_demo__supplier", "ready_for_dev")
        await seed_observations(s.store, [dep])
        await seed(s, tracking_clock[0], blocked_by=["spec_demo__supplier"])
        desk = await grant(s, FD)
        assert (await register(s, desk, tracking_clock[0] + 30 * DAY))["type"] == "work.defer.ok"
        assert json.loads((await wait_row(s))["blocked_by_open"]) == ["spec_demo__supplier"]
        await sweep(s, tracking_clock)
        assert (await wait_row(s))["ended_at"] is None
        tracking_clock[0] += 60
        questions = frozenset()
        if cause == "question":
            questions = frozenset({FIRST})
        elif cause == "dependency":
            await seed_observations(s.store, [observed("spec_demo__supplier", "completed") | {"terminal": "completed"}])
        else:
            await seed(s, tracking_clock[0], next_action="")
        await s.store.reconcile_work_lane_episodes(None, now_iso=timestamp(tracking_clock[0]), question_specs=questions)
        row = await wait_row(s)
        expected = {"question": "operator_question", "dependency": "dependency_finished spec_demo__supplier",
                    "next_action": "next_action_missing"}[cause]
        assert row["ended_reason"] == expected and row["until_at"] == timestamp(tracking_clock[0])
        if cause != "question":
            # A question holds the blocked reminder; the others return the item at once.
            assert await dispatch(s) == 1
            assert inputs[-1][0] == LEAD
            assert "ended early" in inputs[-1][1]


@pytest.mark.asyncio
async def test_leaving_blocked_clears_and_reopen_never_resurrects(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        from test_operator_wait_blocked_idle import write_fixture
        previous = await write_fixture(s, tmp_path, tracking_clock[0] - STALE - 1)
        desk = await grant(s, FD)
        assert (await register(s, desk, tracking_clock[0] + 30 * DAY))["type"] == "work.defer.ok"
        tracking_clock[0] += 1
        previous = await write_fixture(s, tmp_path, tracking_clock[0], status="analysis", previous=previous)
        assert await wait_row(s) is None
        tracking_clock[0] += 1
        await write_fixture(s, tmp_path, tracking_clock[0], previous=previous)
        assert await wait_row(s) is None


@pytest.mark.asyncio
async def test_wait_survives_restart_and_old_rows_stay_ordinary(tmp_path, tracking_clock):
    async with instance(tmp_path):
        pass
    # A database written before expected waits keeps its rows as ordinary deferrals.
    with sqlite3.connect(tmp_path / "sessions.db") as conn:
        conn.execute("DROP TABLE v2_work_item_deferrals")
        conn.execute("CREATE TABLE v2_work_item_deferrals (spec_id TEXT PRIMARY KEY, until_at TEXT NOT NULL,"
                     "deferred_by TEXT NOT NULL, reason TEXT NOT NULL)")
        conn.execute("INSERT INTO v2_work_item_deferrals VALUES (?,?,?,?)",
                     ("spec_demo__old", timestamp(tracking_clock[0] + DAY), "the operator", "Old reminder."))
    async with instance(tmp_path, reuse_session=True) as s:
        old = await s.store.submit(lambda c: dict(c.execute(
            "SELECT * FROM v2_work_item_deferrals WHERE spec_id='spec_demo__old'").fetchone()))
        assert old["wait_kind"] is None and old["reason"] == "Old reminder."
        await adopt(s, kind="stale")
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        assert (await register(s, desk, tracking_clock[0] + 30 * DAY))["type"] == "work.defer.ok"
    async with instance(tmp_path, reuse_session=True) as s:
        row = await wait_row(s)
        assert row["wait_kind"] == "expected"
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0


@pytest.mark.asyncio
async def test_due_review_follows_lead_handoff_and_in_flight_blocks_renewal(tmp_path, monkeypatch, tracking_clock):
    async with instance(tmp_path) as s:
        lane = await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        due = tracking_clock[0] + 30 * DAY
        assert (await register(s, desk, due))["type"] == "work.defer.ok"
        successor = await s.server.sessions.open("fixture", "v2-next", provider="codex", role="lead",
                                                 visibility="visible")
        await s.store.apply_work_lane_operation(
            stream_id="fixture:assistant", request_id="handoff-lead", operation="set_lead", lane_id=lane["lane_id"],
            expected_lane_version=lane["version"],
            payload={"lead": {"stream_id": "fixture:v2-next", "generation": successor["session_generation"]}},
            actor_stream_id=FD, actor_generation=s.origin["session_generation"],
            binding_name=s.composite.config.name, env_binding=s.composite._env_binding())
        tracking_clock[0] = due + 1
        await sweep(s, tracking_clock)
        (pending,) = await notices(s)
        claimed = await s.store.claim_outbound_notice(pending["notice_id"], owner=s.queue.owner,
                                                      lease_s=s.queue.config.lease_s, force=True)
        assert claimed["recipient_stream_id"] == "fixture:v2-next"
        in_flight = await register(s, desk, due + 10 * DAY, reason="Comparison moved.", renew=True)
        assert in_flight["error_code"] == "work_deferral_review_pending", in_flight
        assert await s.queue._deliver_claimed(claimed) != "retry"
        assert [target for target, _ in inputs] == ["fixture:v2-next"]
        assert (await register(s, desk, due + 10 * DAY, reason="Comparison moved.", renew=True))["type"] == "work.defer.ok"


@pytest.mark.asyncio
async def test_offset_deadline_is_stored_in_utc_and_expires_exactly(tmp_path, monkeypatch, tracking_clock):
    from datetime import datetime, timedelta, timezone

    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        due = tracking_clock[0] + 20 * DAY
        local = datetime.fromtimestamp(due, timezone(timedelta(hours=-5))).isoformat()
        reply = await request(s, token=desk, until=local, reason=REASON, expected_wait=True)
        assert reply["until"] == timestamp(due), reply
        tracking_clock[0] = due - 1
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 0
        tracking_clock[0] = due
        await sweep(s, tracking_clock)
        assert await dispatch(s) == 1 and len(inputs) == 1


@pytest.mark.asyncio
async def test_unavailable_index_refuses_registration_and_never_ends_a_wait(tmp_path, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        assert (await register(s, desk, tracking_clock[0] + 30 * DAY))["type"] == "work.defer.ok"
        await seed(s, tracking_clock[0], next_action="")
        await s.store.submit(lambda conn: _index(conn, False))
        await sweep(s, tracking_clock)
        assert (await wait_row(s))["ended_at"] is None
        refused = await register(s, desk, tracking_clock[0] + 31 * DAY, renew=True, reason="Moved.")
        assert refused["error_code"] == "work_deferral_not_blocked", refused


def _index(conn, available):
    from store_work_index import _state_conn
    state = _state_conn(conn)
    state["available"] = available
    with conn:
        conn.execute("INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)", (json.dumps(state),))


@pytest.mark.asyncio
async def test_thirty_day_observation_returns_once_on_the_review_day_then_repeats_as_before(
        tmp_path, monkeypatch, tracking_clock):
    async with instance(tmp_path) as s:
        await adopt(s, kind="stale")
        inputs = record_recipient_input(s, monkeypatch)
        await seed(s, tracking_clock[0])
        desk = await grant(s, FD)
        start = tracking_clock[0]
        assert (await register(s, desk, start + 30 * DAY))["type"] == "work.defer.ok"
        for day in range(1, 30):
            tracking_clock[0] = start + day * DAY
            await sweep(s, tracking_clock)
            await dispatch(s)
            assert inputs == [], day
        tracking_clock[0] = start + 30 * DAY
        await sweep(s, tracking_clock)
        await dispatch(s)
        assert [target for target, text in inputs if "tracking initial" in text and "is due for review" in text] == [LEAD]
        # Later deliveries are the existing unresolved-reminder repeats, never a second initial review.
        tracking_clock[0] += 3600
        await sweep(s, tracking_clock)
        await dispatch(s)
        assert sum("tracking initial" in text for _, text in inputs) == 1
        assert "repeat 1" in inputs[-1][1] and "is due for review" in inputs[-1][1]
