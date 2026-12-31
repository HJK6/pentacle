"""Atlas activity belongs to real work, independently of the lane's bound lead."""
import asyncio
import time

import pytest

from test_lanes_foundation_phase_a import A, B, C, grant, presence
from test_work_lane_episodes import member, seed_observations
from test_work_lanes import run
from work_lanes_projection import project_lane


async def seat(env, name, *items, assigned="", working=True, **fields):
    stream, generation = await env.seat(
        name, spec_ids=list(items), assigned_spec_id=assigned, pane_status="pane_alive",
        spec_binding_provenance=[grant(key, "operator_v2") for key in items], **fields)
    row = await env.store.fetch_session("host-a", name)
    return {**row, **presence(stream, generation, working)}


async def lane(env, items, *, key="stream:demo", **fields):
    saved = (await env.adopt(key=key, members=list(items), **fields))["lane"]
    await seed_observations(env.store, [dict(member(status), spec_id=spec) for spec, status in items.items()])
    return saved["lane_id"]


async def view(env, lid, *rows, full=True):
    snapshot = (await env.store.get_work_lane(lid))["_projection_row"]
    seats = {s["stream_id"]: s for s in rows}
    return project_lane(snapshot, seats.get(snapshot.get("bound_stream_id")),
                        "2026-12-29T10:26:30Z", all_members=full,
                        sessions_by_stream=seats, questions_by_spec={})


@pytest.mark.parametrize("initial", ["active", "paused"])
def test_animation_attached_preview_survives_other_item_finishing(initial):
    async def body(env):
        lead = await seat(env, "studio", A, role="lead")
        lid = await lane(env, {A: "in_progress", B: "completed"}, state=initial,
                         lead=(lead["stream_id"], lead["session_generation"]))
        env.store.lane_presence_reader = lambda: [lead]
        await env.store.reconcile_lane_lifecycle()
        await env.store.reconcile_lane_lifecycle()
        shown = await env.store.get_work_lane(lid)
        assert shown["lane"]["work_state"] == "active"
        assert len([e for e in shown["events"] if e["operation"] == "set_state"]) == int(initial == "paused")
        assert (await view(env, lid, lead))["activity"] == "working"
    run(body)


@pytest.mark.parametrize("assigned", ["", A])
def test_mobile_builder_outside_preview_with_resting_lead(assigned):
    async def body(env):
        resting = await seat(env, "resting", B, role="lead", working=False, assigned=B)
        builder = await seat(env, "builder", A, role="worker", assigned=assigned)
        items = {f"spec_demo__item_{i:02}": "in_progress" for i in range(39)}
        lid = await lane(env, {**items, A: "in_progress", B: "in_progress"},
                         lead=(resting["stream_id"], resting["session_generation"]))
        short = await view(env, lid, resting, builder, full=False)
        assert len(short["members"]) == 8 and A not in {m["spec_id"] for m in short["members"]}
        assert short["activity"] == "working"
        full = await view(env, lid, resting, builder)
        assert full["lead"]["stream_id"] == resting["stream_id"]
        assert full["visibility_counts"]["working"] == 1
    run(body)


@pytest.mark.parametrize("terminal", ["completed", "deprecated"])
def test_returning_worker_retires_finished_assignment(terminal):
    async def body(env):
        worker = await seat(env, "returning", A, B, role="worker", assigned=A)
        lid = await lane(env, {A: terminal, B: "in_progress"})
        env.store.lane_presence_reader = lambda: [worker]
        await env.store.reconcile_lane_lifecycle()
        assert (await env.store.fetch_session("host-a", "returning"))["assigned_spec_id"] == ""
        shown = await view(env, lid, worker)
        assert shown["activity"] == "working"
        by_id = {m["spec_id"]: m for m in shown["members"]}
        assert by_id[B]["seats"][0]["activity"] == "working"
        assert not any(s["activity"] == "working" for s in by_id[A]["seats"])
    run(body)


def test_one_clear_lane_without_manufacturing_work_on_every_item():
    async def body(env):
        worker = await seat(env, "portfolio", A, B, role="qa")
        lid = await lane(env, {A: "analysis", B: "in_progress"})
        result = await view(env, lid, worker)
        assert result["activity"] == "working"
        assert result["visibility_counts"]["working"] == 0
        assert not any(s["activity"] == "working" for m in result["members"] for s in m["seats"])
    run(body)


def test_hidden_background_helper_counts_without_lighting_parent_lane():
    async def body(env):
        parent = await seat(env, "parent", A, role="lead", assigned=A, working=False)
        child = await seat(env, "child", B, role="qa", visibility="hidden",
                           working=False, parent_stream_id=parent["stream_id"])
        parent.update(busy=True, busy_reasons=["child_seat"])
        child.update(background_busy=True)
        first = await lane(env, {A: "in_progress"}, key="stream:parent")
        second = await lane(env, {B: "in_progress"}, key="stream:child")
        assert (await view(env, second, parent, child))["activity"] == "working"
        result = await view(env, first, parent, child)
        assert result["activity"] == "idle"
        assert result["members"][0]["seats"][0]["activity"] != "working"
    run(body)


def test_expired_capture_cannot_create_new_activity():
    async def body(env):
        worker = await seat(env, "expired", A, role="worker", assigned=A)
        worker["capture_observed_at"] = time.time() - 86400
        lid = await lane(env, {A: "in_progress"}, state="paused")
        env.store.lane_presence_reader = lambda: [worker]
        await env.store.reconcile_lane_lifecycle()
        result = await view(env, lid, worker)
        assert result["state"] == "paused"
        assert result.get("activity") != "working"
        assert not result["visibility_counts"]["working"]
    run(body)


def test_lost_inventory_read_retries_without_another_write(monkeypatch):
    from store import FeatureReadTimeout
    from test_lane_passes_on_inputs import run as run_inventory
    import work_lanes_projection as projection
    monkeypatch.setattr(projection, "BUSY_RETRY_BACKOFF_S", 0.01)

    async def body(rig):
        calls = []
        emit = rig.inv.emit_if_changed

        async def once():
            calls.append(True)
            if len(calls) == 1:
                raise FeatureReadTimeout("inventory")
            return await emit()

        rig.inv.emit_if_changed = once
        rig.inv.request_emit()
        await asyncio.wait_for(rig.settle(), timeout=2)
        assert len(calls) == 2
    run_inventory(body)


def test_two_possible_lanes_hold_until_a_live_commission_names_one():
    async def body(env):
        qa = await seat(env, "reviewer", A, B, role="qa", provider="codex")
        lid = await lane(env, {A: "analysis"}, key="stream:one")
        other = await lane(env, {B: "in_progress"}, key="stream:two", state="paused")
        env.store.lane_presence_reader = lambda: [qa]
        await env.store.reconcile_lane_lifecycle()
        assert (await view(env, lid, qa))["state"] == "active"
        assert (await view(env, lid, qa))["activity"] == "idle"
        assert (await view(env, other, qa))["state"] == "paused"
        assert (await view(env, other, qa))["activity"] == "idle"

        def commission(conn):
            with conn:
                conn.execute("""INSERT INTO v2_qa_commissions
                    (reviewer,generation,msg_id,coordinator,coordinator_generation,spec_id,
                     surface,cycle,payload_hash,created_at)
                    VALUES(?,?,17,'fixture:coordinator','prior',?,'code',1,'fixture',?)""",
                    (qa["stream_id"], qa["session_generation"], B, time.time()))

        await env.store.update_session("host-a", "reviewer", assigned_spec_id=A)
        await env.store.submit(commission)
        assert (await env.store.reconcile_lane_lifecycle())["resumed"] == [other]
        assert (await view(env, lid, qa))["activity"] == "idle"
        assert (await view(env, other, qa))["activity"] == "working"

        def finish(conn):
            with conn:
                conn.execute("UPDATE v2_qa_commissions SET report_id='receipt' WHERE reviewer=?",
                             (qa["stream_id"],))
        await env.store.submit(finish)
        assert (await view(env, lid, qa))["activity"] == "working"
        assert (await view(env, other, qa))["activity"] == "idle"
    run(body)


def test_clearing_finished_assignment_keeps_cleanup_guard_until_verified_idle():
    async def body(env):
        from store_work_lanes import _LaneActivitySnapshot, _lifecycle_lane_rows_conn
        worker = await seat(env, "draining", A, role="worker", assigned=A)
        lid = await lane(env, {A: "completed"})
        env.store.lane_presence_reader = lambda: [worker]

        def draining(conn):
            activity = _LaneActivitySnapshot(conn, env.store.lane_presence_reader)
            row = next(l for l in _lifecycle_lane_rows_conn(conn, activity=activity) if l["lane_id"] == lid)
            return activity.work(row, drain=True)

        for _ in range(2):
            await env.store.reconcile_lane_lifecycle()
            assert (await env.store.fetch_session("host-a", "draining"))["assigned_spec_id"] == ""
            assert (await env.store.submit(draining))[1] == (A,)
        worker["capture_liveness"] = "transport_unknown"
        await env.store.reconcile_lane_lifecycle()
        assert (await env.store.submit(draining))[3] == "presence"
        worker.update(working=False, capture_liveness="idle")
        await env.store.reconcile_lane_lifecycle()
        worker.update(working=True)
        assert (await env.store.submit(draining))[1] == ()
    run(body)


def test_activity_edge_requests_one_recheck_when_a_paused_lane_gains_work():
    from test_lane_passes_on_inputs import run as run_inventory

    async def body(rig):
        frames = [{"lane_id": "demo", "state": "paused", "activity": "working"}]

        async def current(**kwargs):
            return {"lanes": frames}

        rig.inv.current = current
        passes = rig.passes()
        for _ in range(3):
            rig.inv.request_emit()
            await asyncio.wait_for(rig.settle(), timeout=2)
        assert rig.passes() == passes + 1
    run_inventory(body)


def test_unobserved_peer_cannot_mask_a_verified_builder_or_trigger_a_pause():
    async def body(env):
        await seat(env, "peer", B, role="lead", assigned=B)
        builder = await seat(env, "verified", A, role="worker")
        lid = await lane(env, {A: "in_progress", B: "in_progress"}, state="paused")
        env.store.lane_presence_reader = lambda: [builder]
        assert (await env.store.reconcile_lane_lifecycle())["resumed"] == [lid]
        assert (await view(env, lid, builder))["activity"] == "working"
        builder.update(working=False)
        await env.store.reconcile_lane_lifecycle()
        assert (await view(env, lid, builder))["state"] == "active"
    run(body)


def test_missing_question_reader_does_not_hide_verified_work():
    async def body(env):
        worker = await seat(env, "writer", A, role="worker")
        lid = await lane(env, {A: "in_progress"})
        snapshot = (await env.store.get_work_lane(lid))["_projection_row"]
        shown = project_lane(snapshot, None, "2026-12-29T10:26:30Z",
                             sessions_by_stream={worker["stream_id"]: worker}, questions_by_spec=None)
        assert shown["activity"] == "working"
    run(body)


def test_assigned_thread_planner_is_owner_only_of_its_own_started_item():
    async def body(env):
        planner = await seat(env, "planner", A, B, assigned=A, role="planner")
        lid = await lane(env, {A: "in_progress", B: "in_progress"})
        shown = await view(env, lid, planner)
        by_id = {member["spec_id"]: member for member in shown["members"]}
        assert shown["activity"] == "working"
        assert by_id[A]["lead_seat"]["stream_id"] == planner["stream_id"]
        assert by_id[B]["lead_seat"] is None
        assert shown["lead"]["stream_id"] != planner["stream_id"]
    run(body)


def test_inventory_preserves_last_frame_until_presence_recovers(monkeypatch):
    from test_lane_passes_on_inputs import run as run_inventory
    import work_lanes_projection as projection
    monkeypatch.setattr(projection, "BUSY_RETRY_BACKOFF_S", 0.01)

    async def body(rig):
        read = rig.seats.list_open
        attempts = []

        def unavailable_once():
            attempts.append(True)
            if len(attempts) == 1:
                raise OSError("observer is restarting")
            return read()

        before = len(rig.frames)
        rig.seats.list_open = unavailable_once
        rig.inv.request_emit()
        await asyncio.wait_for(rig.settle(), timeout=2)
        assert len(attempts) == 2
        assert len(rig.frames) == before
    run_inventory(body)


def test_retired_assignment_cannot_clear_a_new_assignment_or_replacement_generation():
    from sessions import Sessions

    class Registry:
        _inventory_context = Sessions._inventory_context
        retire = Sessions._assignment_retired

    registry = Registry()
    row = {"session_generation": "g", "assigned_spec_id": B}
    registry._inv = {"fixture:agent": row}
    registry.retire("fixture:agent", "g", A)
    registry.retire("fixture:agent", "previous", B)
    assert row["assigned_spec_id"] == B
    registry.retire("fixture:agent", "g", B)
    assert row["assigned_spec_id"] == ""


def test_offline_open_agent_loses_finished_assignment_without_becoming_a_worker():
    async def body(env):
        worker = await seat(env, "offline", A, B, assigned=A, role="worker")
        lid = await lane(env, {A: "completed", B: "in_progress"}, state="paused")
        await env.store.update_session("host-a", "offline", offline_since_ts=time.time())
        env.store.lane_presence_reader = lambda: [worker]
        assert not (await env.store.reconcile_lane_lifecycle())["resumed"]
        row = await env.store.fetch_session("host-a", "offline")
        assert row["offline_since_ts"] is not None
        assert row["assigned_spec_id"] == ""
        assert (await view(env, lid, worker))["activity"] != "working"
    run(body)


def test_question_outage_cannot_light_an_unrelated_busy_lead():
    async def body(env):
        lead = await seat(env, "elsewhere", B, assigned=B, role="lead")
        lid = await lane(env, {A: "in_progress"}, lead=(lead["stream_id"], lead["session_generation"]))
        await seed_observations(env.store, [dict(member("in_progress"), spec_id=B)])
        snapshot = (await env.store.get_work_lane(lid))["_projection_row"]
        projected = project_lane(snapshot, lead, "2026-12-29T10:26:30Z",
                                 sessions_by_stream={lead["stream_id"]: lead}, questions_by_spec=None)
        assert projected["activity"] == "unknown"
        assert lead["working"]
        # Older phone decoders discard an unrecognized value and inspect this field.
        assert not projected["lead"]["presence"]["working"]
    run(body)


def test_capture_age_excludes_composites_on_inventory_and_detail():
    from types import SimpleNamespace
    from presence import PresenceConfig
    from work_lanes_projection import WorkLanesInventory, session_presence

    async def body(env):
        worker = await seat(env, "worker", A, role="worker", assigned=A)
        worker["capture_observed_at"] = time.time() - 90
        lid = await lane(env, {A: "in_progress"}, state="paused")
        others = [dict(worker, stream_id=f"host-a:filler{i}") for i in range(49)]
        rows = [worker, *others, {"stream_id": "host-a:assistant", "provider": "composite"}]
        config = PresenceConfig(max_rows_per_pass=50, preview_max_rows_per_pass=50, preview_cache_ttl_s=0)
        env.store.lane_capture_age_reader = lambda rs: config.capture_rotation_age_s(
            sum(r.get("provider") != "composite" for r in rs), 60)
        env.store.lane_presence_reader = lambda: rows
        sessions = SimpleNamespace(list_open=lambda: rows, store=env.store)
        inv = WorkLanesInventory(env.store, sessions, None)
        async def questions():
            return {}
        inv.open_questions = questions
        for count, expected in ((50, False), (51, True)):
            assert len(rows) == count+1
            inventory = await inv.current()
            shown = (await env.store.get_work_lane(lid))["_projection_row"]
            detail = project_lane(shown, None, "2026-12-29T10:26:30Z", all_members=True,
                                  sessions_by_stream=session_presence(sessions), questions_by_spec={})
            assert (inventory["lanes"][0]["activity"] == "working") == expected
            assert detail["visibility_counts"]["working"] == int(expected)
            assert bool((await env.store.reconcile_lane_lifecycle())["resumed"]) == expected
            rows.append(dict(worker, stream_id="host-a:another"))
    run(body)


def test_waking_worker_beyond_the_inventory_cap_starts_one_recheck():
    from test_lane_passes_on_inputs import run as run_inventory

    async def body(env):
        worker = await seat(env, "last", A, role="worker")
        lid = await lane(env, {A: "in_progress"}, state="paused")
        rows, index = await env.store.work_lane_snapshot()
        return worker, rows, index, lid

    async def check(rig):
        worker, rows, index, lid = data
        before = [dict(rows[0], lane_id=f"active-{i}", work_state="active") for i in range(64)]

        async def snapshot(**kw):
            return [*before, *rows], index
        async def questions():
            return {}
        rig.inv._source_snapshot = snapshot
        rig.inv.open_questions = questions
        rig.seats.rows = [worker]
        passes = rig.passes()
        for _ in range(3):
            rig.inv.request_emit()
            await rig.settle()
        assert all(row["lane_id"] != lid for row in rig.frames[-1]["lanes"])
        assert rig.frames[-1]["truncated"]
        assert rig.passes() == passes + 1
        worker.update(working=False, capture_observed_at=time.time())
        rig.inv.sessions_changed()
        await rig.settle()
        passes = rig.passes()
        # The entire next turn fits between two coalesced frames.
        for busy in (True, True, False):
            worker.update(working=busy, capture_observed_at=time.time())
            rig.inv.sessions_changed()
        await rig.settle()
        assert rig.passes() == passes + 1

    data = []
    async def setup(env):
        data.extend(await body(env))
    run(setup)
    run_inventory(check)


@pytest.mark.asyncio
async def test_a_question_store_that_is_still_starting_is_no_error(caplog):
    from _shared.notifications_store import NotificationStoreError, NotificationStoreNotStarted
    from work_lanes_projection import WorkLanesInventory

    inventory = WorkLanesInventory.__new__(WorkLanesInventory)
    async def fail():
        raise error
    inventory.open_questions = inventory.open_goal_questions = fail
    for error, lines in ((NotificationStoreNotStarted("notification store not started"), 0), (NotificationStoreError("broken"), 2)):
        caplog.clear()
        assert await inventory.questions_by_spec() is None and await inventory.goal_questions() is None
        assert len([r for r in caplog.records if r.levelname == "ERROR"]) == lines


@pytest.mark.asyncio
async def test_the_notification_reader_says_that_it_has_not_started(tmp_path):
    import notify
    from _shared.notifications_store import NotificationStoreNotStarted

    with pytest.raises(NotificationStoreNotStarted):
        await notify._StoreThread(str(tmp_path / "n.db")).call("anything")
