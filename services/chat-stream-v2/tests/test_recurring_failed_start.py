"""A recurring occurrence whose start failed says so once, with its reason and one alert."""
from __future__ import annotations

import asyncio
import json

import pytest

import launch
import outcome_custody
from outbound_notices import OutboundNoticeQueue
from sessions import VerbError
from store import FeatureReadTimeout, Store
from window_schedule import WindowSchedule

from test_assistant_composite_addressing import SEAT_A, SENDER, _run
from test_recurring_schedule import OCCURRENCE, OCCURRENCE_ISO, create_rule, force_next, occurrence_rows, pass_at
from test_window_schedule_contract import (
    SPEC, FakeComms, FakeSessions, FakeSpawn, RouteProbeSpawnCtl, RouteProbeSpecs, RouteProbeTmux, harness, run,
    schedule_insert,
)
from work_lane_link import link_specs

CLOSED = "spawn_parent_closed"
OWN = "the start's own key"
HOST = FakeSessions().local_host  # the harness binds its stored rows to this host


class Died(BaseException):
    """The process ends here; no handler may settle anything."""


class StoredOutcome(FakeSpawn):
    """Settle like the spawn controller: store the outcome, then answer (or die before answering)."""

    def __init__(self, store, state="failed", *, reason=f"{CLOSED}: not an open parent", host=None, key=OWN,
                 receipt=None, dies=False, **response):
        super().__init__(response or {"type": "spawn.error", "error_code": "TimeoutError"})
        self.store, self.state, self.reason, self.host, self.key = store, state, reason, host, key
        self.receipt, self.dies = receipt, dies

    async def spawn(self, msg, local_host):
        reply = await super().spawn(msg, local_host)
        await self.store.set_spawn_outcome(
            self.host or msg["host"], "refused-child", self.state, request_id=msg["request_id"],
            reason=self.reason, idempotency_key=msg["idempotency_key"] if self.key is OWN else self.key, delivery_receipt=self.receipt)
        if self.dies:
            raise Died
        return reply


def due_occurrence(surface, store, **values) -> tuple[str, str]:
    rid = create_rule(surface, **values)["recurring_id"]
    force_next(store, rid, OCCURRENCE_ISO)
    assert pass_at(surface, OCCURRENCE) == 1
    return rid, occurrence_rows(store)[-1]["schedule_id"]


def fire(surface, schedule_id):
    with pytest.raises(VerbError) as failed:
        run(surface._fire_schedule(schedule_id))
    return failed.value.code


def alerts(store) -> list[dict]:
    return run(store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_outbound_notices ORDER BY rowid")]))


def listed(surface) -> dict:
    [rule] = run(surface.recurring_inventory())
    return rule


def dispatches(store) -> list[dict]:
    return run(store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_schedule_dispatches")]))


def restart(store, spawn) -> tuple[Store, WindowSchedule]:
    path = store.path
    store.stop()
    reopened = Store(path)
    reopened.start()
    surface = WindowSchedule(reopened, FakeSessions(), FakeComms(), spawn, local_host=HOST)
    surface.mark_store_ready()
    return reopened, surface


def test_the_real_spawn_refusal_for_a_closed_parent_is_a_failure(tmp_path) -> None:
    store = Store(str(tmp_path / "refused.db"))
    store.start()
    sessions = FakeSessions()
    sessions._lifecycle_lock = lambda _host, _name: asyncio.Lock()
    tmux = RouteProbeTmux("local")
    spawnctl = RouteProbeSpawnCtl(
        store, sessions, tmux=tmux, specs=RouteProbeSpecs.rooted(tmp_path, SPEC),
        machine=launch.local_machine(HOST, cwd="/tmp/public-local/workspace", claude_bin="/tmp/bin/claude",
                                     projects_root="/tmp/public-local/projects", agent_orch_bin_dir="/tmp/bin"))
    surface = WindowSchedule(store, sessions, FakeComms(), spawnctl, local_host=HOST)
    surface.mark_store_ready()
    try:
        for name in ("requester", "participant"):
            run(store.open_session(HOST, name))
        run(link_specs(store, SPEC))
        _, sid = due_occurrence(surface, store, parent=f"{HOST}:participant", provider="claude",
                                model="claude-opus-4-8")
        run(store.mark_closed(HOST, "participant", closed_at="2026-10-20T00:00:00Z", pane_status="pane_dead"))
        assert fire(surface, sid) == "failed"
        rule = listed(surface)
        assert (rule["last_schedule_state"], rule["last_schedule_reason"]) == ("failed", CLOSED)
        assert spawnctl.fenced == []
        assert len(alerts(store)) == 1
    finally:
        store.stop()


def test_settling_a_refused_start_never_waits_on_the_feature_reader(tmp_path, monkeypatch) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store)

    async def stalled(*_args, **_kwargs):
        raise FeatureReadTimeout("fixture reader stall")
    try:
        _, sid = due_occurrence(surface, store)
        monkeypatch.setattr(store, "read_feature", stalled)
        assert fire(surface, sid) == "failed"
        assert [row["phase"] for row in dispatches(store)] == ["failed"]
    finally:
        store.stop()


def test_refused_start_is_listed_with_its_reason_and_alerts_once(tmp_path) -> None:
    pushed: list[dict] = []

    async def broadcast(frame):
        pushed.append(frame)

    store, _sessions, _comms, _spawn, surface = harness(tmp_path, broadcast=broadcast)
    surface.spawnctl = StoredOutcome(store)
    try:
        rid, sid = due_occurrence(surface, store)
        assert fire(surface, sid) == "failed"
        rule = listed(surface)
        assert (rule["last_schedule_state"], rule["last_schedule_reason"]) == ("failed", CLOSED)
        # Older clients read an unknown value here as "never run".
        assert (rule["last_result"], rule["last_result_reason"]) == ("fired", None)
        [frame] = [f["recurring"] for f in pushed if f["event"] == "recurring_updated"]
        assert frame["last_schedule_reason"] == CLOSED
        [alert] = alerts(store)
        assert alert["notice_id"] == f"schedule-failed:{sid}"
        assert alert["recipient_stream_id"] == f"{HOST}:requester"
        assert all(part in alert["body"] for part in ("Nightly retro", CLOSED, OCCURRENCE_ISO, rid))
        # A failed start is not proof that nothing was admitted: the claim stays spent.
        assert [row["phase"] for row in dispatches(store)] == ["failed"]
        run(surface.recover())
        assert len(alerts(store)) == 1 and len(surface.spawnctl.calls) == 1
    finally:
        store.stop()


@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize("state, receipt, expected, reason", [
    ("failed", None, "failed", CLOSED),
    ("delivered", {"state": "delivered"}, "fired", None),
    ("indeterminate", {"state": "delivered"}, "fired", None),
    ("delivered", {"state": "not_requested"}, "indeterminate", None),  # the prompt is not proven
    ("indeterminate", {"state": "unproven"}, "indeterminate", None),
    ("failed", {"state": "delivered"}, "indeterminate", None),  # the evidence contradicts itself
])
def test_live_and_recovery_read_the_same_evidence_the_same_way(
    tmp_path, recovered, state, receipt, expected, reason,
) -> None:
    """The reply is a transport error; only the stored outcome says what happened."""
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store, state, receipt=receipt, dies=recovered)
    try:
        _, sid = due_occurrence(surface, store)
        if recovered:
            with pytest.raises(Died):
                run(surface._fire_schedule(sid))
            run(surface.recover())
        elif expected == "fired":
            assert run(surface._fire_schedule(sid))["type"] == "schedule.run.ok"
        else:
            assert fire(surface, sid) == expected
        rule = listed(surface)
        assert (rule["last_schedule_state"], rule["last_schedule_reason"]) == (expected, reason)
        assert rule["last_child_stream_id"] == (f"{HOST}:refused-child" if expected == "fired" else None)
        assert len(alerts(store)) == (expected == "failed")
    finally:
        store.stop()


@pytest.mark.parametrize("error_code", ["boot_not_ready", "work_lane_closed", "model_routing_unavailable"])
def test_failure_after_admission_is_never_released_for_another_try(tmp_path, error_code) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store, reason=f"{error_code}: after admission", type="spawn.error",
                                     error_code=error_code)
    try:
        _, sid = due_occurrence(surface, store)
        assert fire(surface, sid) == "failed"
        [dispatch] = dispatches(store)
        assert (dispatch["phase"], dispatch["error_code"]) == ("failed", error_code)
        assert json.loads(dispatch["evidence_json"])["measured_admitted_sessions"] == ["refused-child"]
        assert listed(surface)["state"] == "active"  # only a proven refusal pauses a routed rule
        with pytest.raises(VerbError) as claimed:
            run(surface._fire_schedule(sid))
        assert claimed.value.code == "invalid_transition" and len(surface.spawnctl.calls) == 1
    finally:
        store.stop()


def test_a_second_seat_under_the_key_keeps_the_start_uncertain(tmp_path) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store)
    try:
        _, sid = due_occurrence(surface, store)
        run(store.set_spawn_outcome(HOST, "other-child", "indeterminate", request_id="other",
                                    idempotency_key=f"schedule:{sid}:1"))
        assert fire(surface, sid) == "indeterminate"
        assert alerts(store) == []
    finally:
        store.stop()


@pytest.mark.parametrize("elsewhere", [{"host": "beta"}, {"key": "schedule:another:1"}, {"key": None}])
@pytest.mark.parametrize("state, receipt", [("failed", None), ("delivered", {"state": "delivered"})])
def test_an_outcome_without_this_starts_host_and_key_does_not_answer(tmp_path, elsewhere, state, receipt) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store, state, receipt=receipt, dies=True, **elsewhere)
    try:
        due_occurrence(surface, store)
        [row] = occurrence_rows(store)
        with pytest.raises(Died):
            run(surface._fire_schedule(row["schedule_id"]))
        run(surface.recover())
        rule = listed(surface)
        assert rule["last_schedule_state"] == "indeterminate" and rule["last_child_stream_id"] is None
        assert alerts(store) == []
    finally:
        store.stop()


def test_recovery_settles_a_failure_once_with_its_stored_reason(tmp_path) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store, dies=True)
    try:
        _, sid = due_occurrence(surface, store)
        with pytest.raises(Died):
            run(surface._fire_schedule(sid))
        assert occurrence_rows(store)[0]["state"] == "firing" and alerts(store) == []
        store, surface = restart(store, surface.spawnctl)
        run(surface.recover())
        rule = listed(surface)
        assert (rule["last_schedule_state"], rule["last_schedule_reason"]) == ("failed", CLOSED)
        settled = alerts(store)
        assert [row["notice_id"] for row in settled] == [f"schedule-failed:{sid}"]
        for _ in range(2):
            store, surface = restart(store, surface.spawnctl)
            run(surface.recover())
        assert alerts(store) == settled and len(occurrence_rows(store)) == 1
    finally:
        store.stop()


@pytest.mark.parametrize("recovered", [False, True])
def test_settling_and_alerting_commit_together(tmp_path, monkeypatch, recovered) -> None:
    """A crash inside the settlement leaves neither; the next pass writes both."""
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store, dies=recovered)
    try:
        _, sid = due_occurrence(surface, store)
        if recovered:
            with pytest.raises(Died):
                run(surface._fire_schedule(sid))
        original = WindowSchedule._alert_failed_occurrence_tx

        def crash(self, conn, schedule):
            original(self, conn, schedule)
            raise RuntimeError("crash before commit")

        with monkeypatch.context() as patch:
            patch.setattr(WindowSchedule, "_alert_failed_occurrence_tx", crash)
            with pytest.raises(RuntimeError):
                run(surface.recover() if recovered else surface._fire_schedule(sid))
        assert occurrence_rows(store)[0]["state"] == "firing" and alerts(store) == []
        store, surface = restart(store, surface.spawnctl)
        run(surface.recover())
        assert listed(surface)["last_schedule_reason"] == CLOSED and len(alerts(store)) == 1
    finally:
        store.stop()


@pytest.mark.parametrize("winner", ["recovery", "live", "live_gives_back"])
def test_the_side_that_settles_second_writes_nothing(tmp_path, monkeypatch, winner) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)

    def rows(conn):
        return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in (
            "v2_schedules", "v2_schedule_dispatches", "v2_operation_receipts", "v2_outbound_notices")}

    async def journey(sid):
        reached, resume = asyncio.Event(), asyncio.Event()

        async def pause():
            reached.set()
            await resume.wait()

        if winner == "recovery":
            answer = surface.spawnctl.spawn

            async def spawn(msg, local_host):
                reply = await answer(msg, local_host)
                await pause()
                return reply
            surface.spawnctl.spawn = spawn
            late = asyncio.create_task(surface._fire_schedule(sid))
            await reached.wait()
            await surface.recover()
        else:
            # The live run stops before it settles; recovery stops after its scan.
            live_reached, live_resume = asyncio.Event(), asyncio.Event()
            answer, outcome = surface.spawnctl.spawn, store.get_spawn_outcome_by_request_id

            async def spawn(msg, local_host):
                reply = await answer(msg, local_host)
                live_reached.set()
                await live_resume.wait()
                return reply

            async def recovering(*args, **kwargs):
                await pause()
                return await outcome(*args, **kwargs)
            surface.spawnctl.spawn = spawn
            live = asyncio.create_task(surface._fire_schedule(sid))
            await live_reached.wait()
            monkeypatch.setattr(store, "get_spawn_outcome_by_request_id", recovering)
            late = asyncio.create_task(surface.recover())
            await reached.wait()
            monkeypatch.setattr(store, "get_spawn_outcome_by_request_id", outcome)
            live_resume.set()
            if winner == "live_gives_back":
                assert (await live)["type"] == "schedule.run.deferred"
            else:
                with pytest.raises(VerbError, match="dispatch failed"):
                    await live
        settled = await store.submit(rows)
        resume.set()
        if winner == "recovery":
            with pytest.raises(VerbError) as told:
                await late
            assert told.value.code == "failed" and told.value.extra["schedule"]["last_error_code"] == CLOSED
        else:
            await late
        assert await store.submit(rows) == settled

    given_back = winner == "live_gives_back"
    surface.spawnctl = (FakeSpawn({"type": "spawn.error", "error_code": "work_lane_closed"}) if given_back
                        else StoredOutcome(store))
    try:
        _, sid = due_occurrence(surface, store)
        run(journey(sid))
        assert listed(surface)["last_schedule_state"] == ("pending" if given_back else "failed")
        assert len(alerts(store)) == (0 if given_back else 1)
    finally:
        store.stop()


@pytest.mark.parametrize("case", ["still_open", "name_reused", "unrecorded"])
def test_the_alert_belongs_to_the_generation_that_made_the_rule(tmp_path, case) -> None:
    store, sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store)
    try:
        maker = run(store.open_session(HOST, "requester"))["session_generation"]
        if case != "unrecorded":
            sessions.rows[f"{HOST}:requester"]["session_generation"] = maker
        _, sid = due_occurrence(surface, store)
        if case == "name_reused":
            run(store.mark_closed(HOST, "requester", closed_at="2026-10-20T00:00:00Z", pane_status="pane_dead"))
            assert run(store.open_session(HOST, "requester"))["session_generation"] != maker
        assert fire(surface, sid) == "failed"
        [alert] = alerts(store)
        meta = json.loads(alert["metadata"])
        assert meta["original_generation"] == (None if case == "unrecorded" else maker)
        # No desk is bound here, so None means that the alert waits for one.
        assert run(store.submit(lambda conn: outcome_custody.destination(conn, meta))) == (
            (f"{HOST}:requester", maker) if case == "still_open" else None)
    finally:
        store.stop()


def test_a_newer_missed_run_still_wins(tmp_path) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store)
    try:
        rid, sid = due_occurrence(surface, store)
        assert fire(surface, sid) == "failed"
        force_next(store, rid, "2026-10-22T07:00:00.000000Z")
        assert pass_at(surface, OCCURRENCE.replace(day=22, hour=12)) == 1
        rule = listed(surface)
        assert (rule["last_result"], rule["last_result_reason"]) == ("missed", "late")
    finally:
        store.stop()


def test_a_failed_one_shot_schedule_writes_no_recurring_alert(tmp_path) -> None:
    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = StoredOutcome(store)
    try:
        assert fire(surface, schedule_insert(surface)["schedule"]["schedule_id"]) == "failed"
        assert alerts(store) == []
    finally:
        store.stop()


@pytest.mark.usefixtures("virtual_submission_clock")
def test_the_alert_survives_a_restart_and_reaches_the_desk_after_the_creator_closed(tmp_path) -> None:
    async def journey(h):
        surface = WindowSchedule(h.store, FakeSessions(), h.comms, StoredOutcome(h.store), local_host=HOST)

        def settled(conn):
            conn.execute("BEGIN IMMEDIATE")
            result = surface._alert_failed_occurrence_tx(conn, {
                "schedule_id": "sched-x", "request_id": "absent", "state": "failed",
                "owner_service_actor": "recurring", "created_by_stream_id": SENDER,
                "fires_at_utc": OCCURRENCE_ISO, "last_error_code": CLOSED})
            conn.commit()
            return result

        assert await h.store.submit(settled) is None  # the rule itself is gone; the alert still stands
        await h.store.mark_closed(*SENDER.split(":"), closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead",
                                  expected_generation=None)
        await h.sessions.refresh()
        for _ in range(2):  # a fresh queue finds only the durable row
            await OutboundNoticeQueue(h.store, h.comms).deliver_now("schedule-failed:sched-x")
        assert h.inputs_at(SEAT_A) == len(h.tmux.inputs) == 1
        assert CLOSED in str(h.tmux.inputs[0])
    _run(tmp_path, journey, front_desk=True)
