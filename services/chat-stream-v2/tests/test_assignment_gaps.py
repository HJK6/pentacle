"""Busy agents with no identified item use one durable desk notice per generation."""
from datetime import datetime, timezone
import time

import pytest

from test_lanes_foundation_phase_a import A, B, grant, presence
from test_work_item_tracking import instance, isolated_config
from test_work_lane_episodes import member, seed_observations


async def sweep(s, rows, now):
    s.store.lane_presence_reader = lambda: rows
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
    await s.store.reconcile_work_lane_episodes(None, now_iso=stamp)
    return await gap_notices(s)


async def gap_notices(s):
    return await s.store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_outbound_notices WHERE json_extract(metadata,'$.assignment_gap') IS NOT NULL")])


@pytest.mark.asyncio
async def test_assignment_gap_notifies_once_and_doctor_tracks_resolution(tmp_path, isolated_config):
    async with instance(tmp_path) as s:
        await seed_observations(s.store, [dict(member("in_progress"), spec_id=k) for k in (A, B)])
        seat = await s.store.open_session("fixture", "reader", provider="codex", role="qa",
            pane_status="pane_alive", visibility="hidden", assigned_spec_id="", spec_ids=[A, B],
            spec_binding_provenance=[grant(k, "operator_v2") for k in (A, B)])
        reader = presence("fixture:reader", seat["session_generation"], True)
        now = int(time.time())
        for dt in (0, 60, 120, 179):
            assert not await sweep(s, [reader], now + dt)
        notices = await sweep(s, [reader], now + 180)
        assert len(notices) == 1
        assert notices[0]["recipient_stream_id"] == "fixture:v2-test"
        assert "fixture:reader" in notices[0]["body"]
        assert len(await sweep(s, [reader], now + 240)) == 1
        state = await s.store.work_unattended(now=now + 240)
        assert state["assignment_gaps"]["agents"] == [
            {"stream_id": "fixture:reader", "age_s": 240, "reason": "ambiguous"}]
        await s.store.update_session("fixture", "reader", assigned_spec_id=B)
        await sweep(s, [reader], now + 241)
        assert not (await s.store.work_unattended(now=now + 241))["assignment_gaps"]["agents"]
        await s.store.update_session("fixture", "reader", assigned_spec_id="")
        for dt in (300, 360, 420, 480):
            assert len(await sweep(s, [reader], now + dt)) == 1


@pytest.mark.asyncio
async def test_unattached_busy_agent_unknown_or_idle_interrupts_grace(tmp_path, isolated_config):
    async with instance(tmp_path) as s:
        await seed_observations(s.store, [])
        seat = await s.store.open_session("fixture", "agent", provider="codex", pane_status="pane_alive")
        busy = presence("fixture:agent", seat["session_generation"], True)
        now = int(time.time())
        for dt, rows in [(0, [busy]), (60, []), (120, [busy]), (180, [busy]),
                         (240, [dict(busy, working=False)]), (300, [busy]), (360, [busy]), (420, [busy])]:
            assert not await sweep(s, rows, now + dt)
        assert len(await sweep(s, [busy], now + 480)) == 1


@pytest.mark.asyncio
async def test_default_desk_delivery_survives_restart_and_new_generation(tmp_path, isolated_config):
    start = int(time.time()) - 600
    async with instance(tmp_path) as s:
        await seed_observations(s.store, [])
        seat = await s.store.open_session("fixture", "return", provider="claude", pane_status="pane_alive")
        busy = presence("fixture:return", seat["session_generation"], True)
        for dt in (0, 60):
            assert not await sweep(s, [busy], start + dt)
        gaps = (await s.store.work_unattended(now=start + 90))["assignment_gaps"]
        assert gaps["agents"] == [{"stream_id": "fixture:return", "age_s": 90, "reason": "missing"}]
    async with instance(tmp_path, reuse_session=True) as s:
        for dt in (120, 179):
            assert not await sweep(s, [busy], start + dt)
        assert len(await sweep(s, [busy], start + 180)) == 1
        await s.queue.drain_once(kinds=["assignment_gap"], force=True)
        await s.queue.drain_once(kinds=["assignment_gap"], force=True)
        assert len(s.provider.pastes) == 1
        assert "fixture:return" in str(s.provider.pastes[0])
    async with instance(tmp_path, reuse_session=True) as s:
        for dt in (240, 300, 360):
            assert len(await sweep(s, [busy], start + dt)) == 1
        await s.queue.drain_once(kinds=["assignment_gap"], force=True)
        assert not s.provider.pastes
        await s.store.mark_closed("fixture", "return", closed_at="2026-12-29T11:00:00Z", pane_status="pane_dead")
        new = await s.store.open_session("fixture", "return", provider="claude", pane_status="pane_alive")
        assert new["session_generation"] != busy["session_generation"]
        new_busy = presence("fixture:return", new["session_generation"], True)
        for dt in (370, 430, 490):
            assert len(await sweep(s, [new_busy], start + dt)) == 1
        assert len(await sweep(s, [new_busy], start + 550)) == 2
        await s.queue.drain_once(kinds=["assignment_gap"], force=True)
        assert len(s.provider.pastes) == 1


@pytest.mark.asyncio
async def test_observed_idle_between_sweeps_resets_the_assignment_clock(tmp_path, isolated_config, monkeypatch):
    from work_lanes_projection import lane_input_signature

    async with instance(tmp_path) as s:
        await seed_observations(s.store, [])
        seat = await s.store.open_session("fixture", "gap", provider="codex", pane_status="pane_alive")
        busy = presence("fixture:gap", seat["session_generation"], True)
        clock = [int(time.time())]
        base = clock[0]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        monkeypatch.setattr(s.inventory.sessions, "list_open", lambda: [busy.copy()])
        s.inventory._input_signature = lane_input_signature([busy])

        async def tick(dt):
            busy["capture_observed_at"] = clock[0] = base + dt
            return await sweep(s, [busy], clock[0])

        for dt in (0, 60, 120):
            assert not await tick(dt)
        for dt, value in ((130, False), (170, True)):
            busy["capture_observed_at"] = clock[0] = base + dt
            busy["working"] = value
            s.inventory.sessions_changed()
        await s.inventory._task
        assert not await tick(180)
        assert not await tick(240)
        assert not await tick(300)
        assert len(await tick(360)) == 1


@pytest.mark.asyncio
async def test_idle_during_question_read_restarts_grace_before_notice(tmp_path, isolated_config, monkeypatch):
    import asyncio

    async with instance(tmp_path) as s:
        await seed_observations(s.store, [])
        seat = await s.store.open_session("fixture", "gap", provider="codex", pane_status="pane_alive")
        busy = presence("fixture:gap", seat["session_generation"], True)
        base = int(time.time())
        monkeypatch.setattr(time, "time", lambda: busy["capture_observed_at"])
        monkeypatch.setattr(s.inventory.sessions, "list_open", lambda: [busy.copy()])
        s.inventory.refresh_min_s = 0
        entered, release = asyncio.Event(), asyncio.Event()

        async def questions():
            entered.set()
            await release.wait()
            return {}

        async def tick(dt):
            busy["capture_observed_at"] = base + dt
            return await sweep(s, [busy], base + dt)

        for dt in (0, 60, 120):
            assert not await tick(dt)
        s.inventory.open_questions = questions
        busy["capture_observed_at"] = base + 180
        s.inventory.refresh()
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            for dt, working in ((181, False), (182, True)):
                busy.update(capture_observed_at=base + dt, working=working)
                s.inventory.sessions_changed()
            busy["capture_observed_at"] = base + 183
        finally:
            release.set()
            await s.inventory._task
        assert not await gap_notices(s)
        for dt in (243, 303, 362):
            assert not await tick(dt)
        assert len(await tick(363)) == 1
        assert len(await tick(423)) == 1


@pytest.mark.asyncio
async def test_failed_writer_keeps_interruption_for_retry(tmp_path, isolated_config, monkeypatch):
    import work_unattended

    async with instance(tmp_path) as s:
        await seed_observations(s.store, [])
        seat = await s.store.open_session("fixture", "gap", provider="codex", pane_status="pane_alive")
        busy = presence("fixture:gap", seat["session_generation"], True)
        now = int(time.time())
        for dt in (-180, -120, -60):
            assert not await sweep(s, [busy], now + dt)
        breaks = {seat["session_generation"]}
        original = work_unattended.assignment_gaps

        def fail_after_observation(*args, **kwargs):
            original(*args, **kwargs)
            assert not breaks
            raise RuntimeError("abort episode write")

        with monkeypatch.context() as patch:
            patch.setattr(work_unattended, "assignment_gaps", fail_after_observation)
            with pytest.raises(RuntimeError, match="abort episode write"):
                await s.store.reconcile_work_lane_episodes(None, gap_breaks=breaks)
        assert breaks == {seat["session_generation"]}
        await s.store.reconcile_work_lane_episodes(None, gap_breaks=breaks)
        assert not breaks
        assert not await gap_notices(s)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_new_idea_planner_without_an_item_is_not_an_assignment_gap(tmp_path, isolated_config, monkeypatch):
    from test_home_idea_chat import home, planner, seeded_start

    async def journey(h, desk, dispatch, classify, publish):
        planner(h, tmp_path, monkeypatch)
        open_one = await seeded_start(h, dispatch, classify, publish)
        opened = await open_one("idea")
        chat = opened["chat"]
        idea = presence(chat["stream_id"], chat["generation"], True)
        ordinary = await h.store.open_session("fixture", "unassigned", role="planner", provider="codex",
                                              pane_status="pane_alive")
        other = presence("fixture:unassigned", ordinary["session_generation"], True)
        await seed_observations(h.store, [])
        start = int(time.time())
        for dt in (0, 60, 120):
            assert not await sweep(h, [idea, other], start + dt)
        notices = await sweep(h, [idea, other], start + 180)
        assert len(notices) == 1
        assert other["stream_id"] in notices[0]["body"]
        gaps = (await h.store.work_unattended(now=start + 180))["assignment_gaps"]
        assert gaps["agents"] == [{"stream_id": other["stream_id"], "age_s": 180, "reason": "missing"}]

        # Explicitly attached competing work is a real ambiguity, even for this lead.
        await seed_observations(h.store, [dict(member("in_progress"), spec_id=k) for k in (A, B)])
        target = chat["stream_id"].split(":", 1)
        await h.store.update_session(*target, assigned_spec_id="", spec_ids=[A, B],
                                     spec_binding_provenance=[grant(k, "operator_v2") for k in (A, B)])
        report = await h.store.work_unattended(now=start + 180)
        assert {a["stream_id"]: a["reason"] for a in report["assignment_gaps"]["agents"]} == {
            idea["stream_id"]: "ambiguous", other["stream_id"]: "missing"}
        await h.store.update_session(*target, spec_ids=[], spec_binding_provenance=[])

        # A former lead should start a fresh interval even if the discussion record remains.
        def release(conn):
            from thread_leads import write_lead_clear
            from test_home_idea_chat import SEAT_A
            with conn:
                write_lead_clear(conn, opened["thread_id"], chat, SEAT_A, h.gen[SEAT_A])

        await h.store.submit(release)
        for dt in (181, 241, 301, 360):
            assert len(await sweep(h, [idea, other], start + dt)) == 1
        assert len(await sweep(h, [idea, other], start + 361)) == 2

    home(tmp_path, monkeypatch, journey)


@pytest.mark.asyncio
async def test_disabled_ordinary_digest_does_not_cancel_assignment_notice(tmp_path, isolated_config, monkeypatch):
    from watch_wake import WatchWake

    monkeypatch.setenv("PENTACLE_LANE_DIGEST_S", "0")
    async with instance(tmp_path) as s:
        await seed_observations(s.store, [])
        seat = await s.store.open_session("fixture", "gap", provider="claude", pane_status="pane_alive")
        busy = presence("fixture:gap", seat["session_generation"], True)
        now = int(time.time()) - 300
        root = ("fixture:v2-test", s.origin["session_generation"])
        await s.store.update_session("fixture", "v2-test", pane_status="pane_alive")
        s.server.sessions.apply_live(root[0], pane_status="pane_alive", online=True)
        WatchWake(s.store, s.server.sessions, s.queue, root_binding=lambda: root)
        for dt in (0, 60, 120, 180):
            await sweep(s, [busy], now + dt)
        await s.store.evaluate_watch_wake({}, now=now + 181, root_binding=root)
        for _ in range(2):
            await s.queue.drain_once(kinds=["assignment_gap", "lane_digest"], force=True)
        assert len(s.provider.pastes) == 1
        assert "fixture:gap" in str(s.provider.pastes[0])


@pytest.mark.asyncio
async def test_restart_idle_reset_retries_once_through_episode_writer(tmp_path, isolated_config, monkeypatch):
    import work_unattended
    from work_activity import session_edges

    now = int(time.time())
    async with instance(tmp_path) as s:
        await seed_observations(s.store, [])
        seat = await s.store.open_session("fixture", "gap", provider="codex", pane_status="pane_alive")
        generation = seat["session_generation"]
        busy = presence("fixture:gap", generation, True)
        assert not await sweep(s, [busy], now)

    async with instance(tmp_path, reuse_session=True) as s:
        assert not await sweep(s, [busy], now + 1)
        breaks, _ = session_edges(s.store, [dict(busy, working=False)], {})
        assert breaks == {generation}
        attempts, writes = [], []
        original = work_unattended.interrupt_gaps
        reconcile = s.store.reconcile_work_lane_episodes

        async def record(sink, **kwargs):
            attempts.append(kwargs.get("interrupt_only"))
            await reconcile(sink, **kwargs)

        def fail_once(conn, store, generations):
            writes.append(set(generations))
            if len(writes) == 1:
                raise RuntimeError("interrupted writer")
            original(conn, store, generations)

        monkeypatch.setattr(s.store, "reconcile_work_lane_episodes", record)
        monkeypatch.setattr(work_unattended, "interrupt_gaps", fail_once)
        s.inventory.refresh_min_s = 0
        s.inventory._gap_breaks.update(breaks)
        for expected in ({generation}, set(), set()):
            s.inventory.request_emit()
            await s.inventory._task
            assert s.inventory._gap_breaks == expected
        assert attempts == [True, True]
        assert writes == [{generation}, {generation}]
        assert not await s.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM kv WHERE k=?", ("atlas.assignment:" + generation,)).fetchone())
