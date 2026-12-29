"""Ordering, replay and intent tests using the production store and scans."""
import asyncio
import subprocess
import time
import pytest

from sessions import VerbError
from test_work_lane_completion import build_lane, lane_now, refresh, RecordingSink
from test_work_lane_goals import write_goal, write_item, scanner, reconcile
from test_work_lanes import run, _actual_work_fixture, _lane_activity, _put_actual_packet


def test_empty_reopen_stays_parked_across_sweep_and_restart(tmp_path):
    root, path = tmp_path / "memory", str(tmp_path / "state.db")
    before = {}

    async def setup(env):
        src = await build_lane(env, root, key="stream:source", goal="g")
        dst = await build_lane(env, root, key="stream:target", goal="h")
        lid = src["lane_id"]
        write_goal(root, dst["lane_id"], "g")
        await refresh(env, root, RecordingSink())
        closed = await lane_now(env, lid)
        assert closed["work_state"] == "done" and not closed["members"]
        parked = await env.op("set_state", {"to": "paused", "parked": True, "reason": "Collect work"},
                              lane=lid, version=closed["version"])
        assert parked["lane"]["parked_at"]
        before.update(parked["lane"])
        await refresh(env, root, RecordingSink())
        assert await lane_now(env, lid) == before

    async def restarted(env):
        await refresh(env, root, RecordingSink())
        assert await lane_now(env, before["lane_id"]) == before
    run(setup, path)
    run(restarted, path)


@pytest.mark.parametrize("target", ["done", "park"])
@pytest.mark.parametrize("evidence", ["working", "unknown", "queued", "claim", "idle"])
def test_drain_is_transactional(target, evidence):
    async def body(env):
        from external_work import ExternalWorkConfig
        lane, ids = await _actual_work_fixture(env)
        lid, spec = lane["lane_id"], ids[0]
        if evidence == "claim":
            assert await env.store.reserve_stream_id("fixture", "starting", request_id="pending",
                nonce="unique", ttl_s=30, execution_spec=spec)
        elif evidence == "queued":
            env.store.external_work_config = ExternalWorkConfig("enabled", "dot", "Dot")
            await env.store.submit(lambda c: _put_actual_packet(c, spec, "queued"))
        else:
            seat, gen = await env.seat("attached", role="worker", assigned_spec_id=spec)
            if evidence != "unknown":
                env.store.lane_presence_reader = lambda: [_lane_activity(seat, gen, working=evidence == "working")]
        before = await env.store.get_work_lane(lid)
        payload = ({"to": "done", "outcome": "Work retained"} if target == "done"
                   else {"to": "paused", "parked": True})
        async def commit():
            return await env.op("set_state", dict(payload, reason="Drained"), lane=lid, version=lane["version"])
        if evidence == "idle":
            await commit()
            assert (await env.store.fetch_session(*seat.split(":")))["status"] == "open"
            with pytest.raises(VerbError, match="front desk"):
                await env.store.atomic_claim_or_replay("fixture", "late", idempotency_key="raced",
                    request_payload_hash="hash", ttl_s=30, nonce="unique", execution_spec=spec)
            assert not await env.store.reservations(include_expired=True)
        else:
            with pytest.raises(ValueError, match="activity_unavailable" if evidence == "unknown" else "pause_working"):
                await commit()
            after = await env.store.get_work_lane(lid)
            assert before["lane"] == after["lane"] and before["events"] == after["events"]
    run(body)


def test_closed_explicit_edges_atomic_and_success_replay(tmp_path):
    root = tmp_path / "memory"
    async def body(env):
        lane = await build_lane(env, root, key="stream:membership")
        lid = lane["lane_id"]
        write_item(root, "original", epic=None)
        await reconcile(env.store, scanner(root))
        request = {"members": ["spec_demo__original"]}
        first = await env.op("set_members", request, lane=lid, version=1, request_id="member")
        await env.op("set_state", {"to": "done", "outcome": "Idle", "reason": "Hold"}, lane=lid, version=2)
        before = await env.store.get_work_lane(lid)
        replay = await env.op("set_members", request, lane=lid, version=1, request_id="member")
        assert replay["duplicate"] and replay["event"] == first["event"]
        with pytest.raises(VerbError, match="Closed"):
            await env.op("set_members", {"members": ["spec_demo__other"]}, lane=lid, version=3)
        after = await env.store.get_work_lane(lid)
        assert before["lane"] == after["lane"] and before["events"] == after["events"]
    run(body)


@pytest.mark.parametrize("plan", [True, False])
def test_analysis_assignment_handoff_needs_receiver_or_return(tmp_path, plan):
    root = tmp_path / "memory"
    async def body(env):
        spec = "spec_demo__waiting"
        folder = write_item(root, "waiting", status="analysis", epic=None)
        if plan:
            (folder / "summary.md").write_text("**Status** — Waiting.\n\n**Next action** — When data arrives, front desk will review it.\n")
        await reconcile(env.store, scanner(root))
        prev = await env.seat("prior", role="lead", assigned_spec_id=spec)
        succ = await env.seat("next", role="lead")
        if not plan:
            with pytest.raises(VerbError, match="receiver"):
                await env.store.work_lane_handoff(prev[0], succ[0])
            await env.store.update_session(*succ[0].split(":"), assigned_spec_id=spec)
        assert await env.store.work_lane_handoff(prev[0], succ[0]) == []
    run(body)


def test_unexpected_arrival_and_execution_reach_desk_without_reopening(tmp_path):
    from lane_execution import lane_alerts
    root = tmp_path / "memory"

    async def body(env):
        lane = await build_lane(env, root, key="stream:arrival")
        lid = lane["lane_id"]
        await env.op("set_state", {"to": "done", "reason": "Drained", "outcome": "Retained"}, lane=lid, version=1)
        write_item(root, "bypass", epic="epic_g", status="in_progress")
        await refresh(env, root, RecordingSink())
        seat, gen = await env.seat("late", role="worker", assigned_spec_id="spec_demo__bypass")
        presence = {seat: _lane_activity(seat, gen, working=True)}
        for _ in range(2):
            await refresh(env, root, RecordingSink())
            alerts = await env.store.submit(lambda conn: lane_alerts(conn, presence))
            assert [x["cause"] for x in alerts] == ["closed_arrival", "execution_while_closed"]
            assert (await lane_now(env, lid))["work_state"] == "done"
    run(body)


@pytest.mark.parametrize("keyed", [True, False])
def test_atomic_start_and_close_have_one_winner(keyed):
    async def body(env):
        lane, (spec,) = await _actual_work_fixture(env)
        called = []
        def canary(*args, **kwargs):
            called.append(True)
            return True
        async def claim():
            options = dict(request_id="start", nonce="one", execution_spec=spec, ttl_s=30,
                           refuse_if_held=True, upgrade_canary={"test": True}, upgrade_canary_admits=canary)
            if keyed:
                result = await env.store.atomic_claim_or_replay("fixture", "new", idempotency_key="start",
                    request_payload_hash="payload", **options)
                return result["status"] == "claimed"
            return await env.store.reserve_stream_id("fixture", "new", **options)

        async def close():
            return await env.op("set_state", {"to": "done", "outcome": "Idle", "reason": "Drain"},
                                lane=lane["lane_id"], version=lane["version"])
        claimed, closed = await asyncio.gather(claim(), close(), return_exceptions=True)
        if claimed is True:
            assert isinstance(closed, ValueError) and "pause_working" in str(closed)
            assert await env.store.release_stream_id_fenced("fixture", "new", "start")
            assert not await env.store.submit(lambda c: c.execute("SELECT 1 FROM kv WHERE k GLOB 'lane.claim:*'").fetchone())
            await close()
        else:
            assert isinstance(claimed, VerbError) and closed["lane"]["work_state"] == "done"
        await env.store.set_spawn_admission_hold("fixture", held_until=time.time() + 60, reason="canary test")
        with pytest.raises(VerbError, match="front desk"):
            await claim()
        assert not called
    run(body)


def _analysis_item(root, spec_owner, summary_owner):
    folder = write_item(root, "waiting", status="analysis", epic=None)
    for name, owner in (("spec.md", spec_owner), ("summary.md", summary_owner)):
        if owner is not None:
            source = folder / name
            source.write_text(source.read_text().replace("---\n", f"---\nowner: {owner}\n", 1))


@pytest.mark.parametrize("spec_owner,summary_owner,accepted", [
    ("Iris", "Iris", True), ("Iris", "Ash", False), ("Ash", "Ash", False),
    ("Iris", None, False), (None, "Iris", False), (None, None, False),
])
def test_analysis_desk_requires_both_owners(tmp_path, monkeypatch, spec_owner, summary_owner, accepted):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "iris")
    _analysis_item(tmp_path, spec_owner, summary_owner)
    item, = scanner(tmp_path).scan_work_observations()["candidates"]["spec_demo__waiting"]
    assert item["facts"]["_analysis_desk"] is accepted


def test_analysis_desk_change_with_unchanged_files_and_restart(tmp_path, monkeypatch):
    from work_unattended import unattended_work_conn
    root, path = tmp_path / "memory", str(tmp_path / "state.db")
    _analysis_item(root, "Iris", "Iris")

    async def check(env, source, expected):
        await reconcile(env.store, source)
        report = await env.store.submit(unattended_work_conn)
        assert report["quality"] == "fresh"
        assert report.get("analysis_orphans", []) == expected

    async def change_config(env):
        source = scanner(root)
        monkeypatch.delenv("PENTACLE_ASSISTANT_PRIMARY_NAME", raising=False)
        await check(env, source, ["spec_demo__waiting"])
        monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "iris")
        await check(env, source, [])

    async def restarted(env):
        source = scanner(root)
        await check(env, source, ["spec_demo__waiting"])
        monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "iris")
        await check(env, source, [])
        monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "ash")
        await check(env, source, ["spec_demo__waiting"])

    run(change_config, path)
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "ash")
    run(restarted, path)


def test_analysis_orphan_visible_and_cleared_by_accepted_plan(tmp_path):
    from work_unattended import unattended_work_conn
    root = tmp_path / "memory"
    async def body(env):
        folder = write_item(root, "waiting", status="analysis", epic=None)
        await reconcile(env.store, scanner(root))
        assert (await env.store.submit(unattended_work_conn))["analysis_orphans"] == ["spec_demo__waiting"]
        (folder / "summary.md").write_text("**Next action** — When the reply arrives, front desk will resume.\n")
        await reconcile(env.store, scanner(root))
        assert "analysis_orphans" not in await env.store.submit(unattended_work_conn)
    run(body)


def test_close_requires_materialized_publisher_revision_and_lock(tmp_path):
    import fcntl
    from lane_publication import scan_revision
    root = tmp_path / "publisher"
    root.mkdir()
    def git(*args):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.com", *args], check=True, capture_output=True)

    git("init", "-q")
    lock = root / ".git/memory_commit.lock"
    lock.touch()

    async def body(env):
        lane = await build_lane(env, root, key="stream:published")
        lid = lane["lane_id"]
        git("add", "epics")
        git("commit", "-qm", "bootstrap")
        await refresh(env, root, RecordingSink())
        assert scan_revision(root)

        async def close():
            return await env.op("set_state", {"to": "done", "reason": "Drain", "outcome": "Retained"},
                                lane=lid, version=1, request_id="close")
        with lock.open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            with pytest.raises(ValueError, match="publisher_refresh"):
                await close()
        folder = write_item(root, "arrival", epic="epic_g")
        git("add", "work")
        git("commit", "-qm", "accepted")
        # HEAD and index advanced, materialization is incomplete.
        (folder / "summary.md").unlink()
        assert scan_revision(root) is None
        with pytest.raises(ValueError, match="publisher_refresh"):
            await close()
        git("restore", "work")
        with pytest.raises(ValueError, match="publisher_refresh"):
            await close()
        await refresh(env, root, RecordingSink())
        result = await close()
        assert result["lane"]["members"] == ["spec_demo__arrival"]
        with lock.open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            assert (await close())["duplicate"]
    run(body)


def test_only_confirmed_loss_of_the_current_worker_pauses_an_active_lane():
    from test_work_lane_completion import lane_lifecycle_events

    async def body(env):
        lane, ids = await _actual_work_fixture(env)
        lid = lane["lane_id"]
        worker, gen = await env.seat("worker", role="worker", assigned_spec_id=ids[0])
        for rows in ([], [_lane_activity(worker, "other", dead=True)],
                     [_lane_activity(worker, gen, age=3600)]):
            env.store.lane_presence_reader = lambda: rows
            await env.store.reconcile_lane_lifecycle()
            assert (await lane_now(env, lid))["work_state"] == "active"

        env.store.lane_presence_reader = lambda: [_lane_activity(worker, gen, dead=True, working=True)]
        for _ in range(2):
            await env.store.reconcile_lane_lifecycle()
            assert (await lane_now(env, lid))["work_state"] == "paused"
        events = await lane_lifecycle_events(env, lid)
        assert [event["payload"]["auto"] for event in events] == ["work_stopped"]
    run(body)


@pytest.mark.parametrize("blocked_by", ["lock", "dirty"])
def test_publisher_stall_blocks_only_completion_and_alerts_after_three_sweeps(tmp_path, blocked_by):
    import fcntl
    from lane_execution import lane_alerts
    from test_work_lane_completion import lane_lifecycle_events
    root = tmp_path / "publisher"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.com", *args], check=True, capture_output=True)

    git("init", "-q")
    lock = root / ".git/memory_commit.lock"
    lock.touch()

    async def body(env):
        live = await build_lane(env, root, key="stream:live", goal="live", items=[("busy", "in_progress")])
        finished = await build_lane(env, root, key="stream:end", goal="end", items=[("end", "completed")])
        git("add", "work", "epics")
        git("commit", "-qm", "materialized")
        row = await env.store.open_session("host-a", "worker", role="worker", assigned_spec_id="spec_demo__busy")
        target = ("host-a:worker", row["session_generation"])
        env.store.lane_presence_reader = lambda: [_lane_activity(*target, working=True)]
        draft = root / "epics/stray.txt"

        async def alerts():
            return await env.store.submit(lambda c: lane_alerts(c, {}))

        with lock.open("rb") as writer:
            if blocked_by == "lock":
                fcntl.flock(writer, fcntl.LOCK_EX)
            else:
                draft.write_text("unpublished")
            for sweep in range(1, 5):
                await refresh(env, root, RecordingSink())
                assert (await lane_now(env, live["lane_id"]))["work_state"] == "active"
                assert (await lane_now(env, finished["lane_id"]))["work_state"] == "paused"
                assert await alerts() == ([{"cause": "publisher_revision_unavailable"}] if sweep >= 3 else [])
            events = await lane_lifecycle_events(env, live["lane_id"])
            assert [event["payload"]["auto"] for event in events] == ["work_started"]
            env.store.lane_presence_reader = lambda: [_lane_activity(*target, dead=True)]
            await refresh(env, root, RecordingSink())
            assert (await lane_now(env, live["lane_id"]))["work_state"] == "paused"
        draft.unlink(missing_ok=True)
        await refresh(env, root, RecordingSink())
        assert (await lane_now(env, finished["lane_id"]))["work_state"] == "done"
        assert await alerts() == []
    run(body)
