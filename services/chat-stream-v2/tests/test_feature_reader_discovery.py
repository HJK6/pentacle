"""Recording-store proofs for periodic discovery and scoped projections."""

import asyncio

import pytest

from assets import Assets
from main import assemble_server, assemble_sessions
from store import FeatureReadTimeout
from store_host_transfer import actor_context
from test_awaiter_resolution import HOST, Ledger, _open_child
from test_codex_capacity_retry import Harness as CapacityHarness
from test_nudges import Harness as NudgeHarness
from test_receipt_route_retention import append as seed_history
from test_store_reader import db, rendezvous  # noqa: F401 (shared fixture)

pytestmark = pytest.mark.asyncio
CLOSED_AT = "2026-08-09T00:00:02Z"


def record(store, monkeypatch, *, fail=None):
    calls = []
    for api in ("submit", "read_feature", "read_history"):
        original = getattr(store, api)

        async def visit(fn, *args, _api=api, _original=original, **kwargs):
            calls.append(_api)
            if _api == fail:
                raise FeatureReadTimeout("fixture deadline")
            return await _original(fn, *args, **kwargs)

        monkeypatch.setattr(store, api, visit)
    return calls


async def closed_awaiter(db):
    sessions = assemble_sessions(db, local_host=HOST)
    child = await _open_child(sessions)
    await db.register_awaiter(child["stream_id"], 9)
    await db.mark_closed(HOST, child["session_name"], closed_at=CLOSED_AT,
                         pane_status="pane_dead", expected_generation=child["session_generation"])
    return sessions, child


async def test_idle_scoped_jobs_visit_readers_without_writer_turns(db, monkeypatch):
    sessions = assemble_sessions(db, local_host=HOST)
    child = await _open_child(sessions)
    sid = child["stream_id"]
    await db.register_awaiter(sid, 9)
    await db.record_nudge(sid, "title", 1)
    await seed_history(db)
    ledger = Ledger(db, sessions=sessions)
    calls = record(db, monkeypatch)
    for _ in range(3):
        assert (await ledger.sweep_awaited_unreported())["checked"] == 0
        assert set(await db.nudge_states(keep_stream_ids={sid})) == {(sid, "title")}
        assert (await db.usage_provenance_summary(sid, child["session_generation"]))[
            "provenance_coverage"] == {"records": 0, "with_provenance": 0}
    assert calls == ["read_feature", "read_feature", "read_history"] * 3


@pytest.mark.parametrize("probe", ["ready", "timeout", "reopen"])
async def test_closed_awaiter_writer_reselects(db, monkeypatch, probe):
    sessions, child = await closed_awaiter(db)
    ledger = Ledger(db, sessions=sessions)
    calls = record(db, monkeypatch, fail="read_feature" if probe == "timeout" else None)
    if probe == "reopen":
        original = db.read_feature

        async def reopen_after_probe(fn, **kwargs):
            answer = await original(fn, **kwargs)
            assert answer is True
            await _open_child(sessions)
            calls.clear()
            calls.append("read_feature")
            return answer

        monkeypatch.setattr(db, "read_feature", reopen_after_probe)

    result = await ledger.sweep_awaited_unreported()
    assert calls == ["read_feature", "submit"]
    reopened = probe == "reopen"
    assert result["closed_without_report"] == int(not reopened)
    outcome = await db.submit(lambda conn: conn.execute(
        "SELECT outcome FROM v2_awaiters WHERE stream_id=? AND session_generation=?",
        (child["stream_id"], child["session_generation"]),
    ).fetchone()[0])
    assert outcome == ("pending" if reopened else "closed_without_report")


@pytest.mark.parametrize("probe", ["ready", "timeout"])
async def test_nudge_hygiene_uses_writer_for_empty_keep_set(db, monkeypatch, probe):
    await db.record_nudge("node:closed", "title", 1)
    calls = record(db, monkeypatch, fail="read_feature" if probe == "timeout" else None)
    assert await db.nudge_states(keep_stream_ids=set()) == {}
    assert calls == ["read_feature", "submit"]
    # Read the durable table on the writer, independently of the gated API.
    assert await db.submit(lambda c: c.execute("SELECT COUNT(*) FROM v2_nudge_state").fetchone()[0]) == 0


@pytest.mark.parametrize("timeout", [False, True])
async def test_capacity_idle_discovery_and_reader_deadline(tmp_path, monkeypatch, timeout):
    harness = CapacityHarness(tmp_path / "capacity.db")
    try:
        await harness.open()
        calls = record(harness.store, monkeypatch, fail="read_feature" if timeout else None)
        for _ in range(3):
            if timeout:
                with pytest.raises(FeatureReadTimeout):
                    await harness.controller.tick()
            else:
                await harness.controller.tick()
        assert calls == ["read_feature"] * 3
        assert harness.tmux.pastes == []
    finally:
        harness.close()


@pytest.mark.parametrize("journey", ["steady", "reopen", "reader_error"])
async def test_nudger_tail_uses_history_and_matches_live_birth(db, monkeypatch, journey):
    harness = NudgeHarness(db)
    await seed_history(db)
    await harness.open("worker", pane_status="pane_alive", user_event_count=0)
    sid = f"{HOST}:worker"
    old = harness.sessions.get(sid)
    harness.sessions.apply_live(sid, working=False, capture_liveness="idle",
                                capture_generation=old["session_generation"])
    history = db.read_history
    calls = []

    async def read_tail(fn, **kwargs):
        calls.append("history")
        if journey == "reader_error":
            raise RuntimeError("history fixture failure")
        page = await history(fn, **kwargs)
        if journey == "reopen":
            await db.mark_closed(HOST, "worker", closed_at=CLOSED_AT, pane_status="pane_dead")
            await harness.open("worker", created_at=CLOSED_AT, user_event_count=0)
        return page

    def restore(_sid, events):
        assert journey == "steady"
        assert events.session_created_at == old["created_at"]
        assert events.session_generation == old["session_generation"]
        calls.append("restore")

    monkeypatch.setattr(db, "read_history", read_tail)
    monkeypatch.setattr(harness.sessions, "restore_genuine_activity", restore)
    if journey == "reader_error":
        with pytest.raises(RuntimeError, match="history fixture failure"):
            await harness.job.run_pass()
    else:
        assert (await harness.job.run_pass()).sent == 0
    assert calls == (["history", "restore"] if journey == "steady" else ["history"])


async def test_inspect_remains_available_on_usage_history_reader_failure(db, monkeypatch):
    sessions = assemble_sessions(db, local_host=HOST)
    child = await _open_child(sessions)
    server = assemble_server(store=db, sessions=sessions)

    async def failed_summary(_fn):
        raise RuntimeError("history fixture failure")

    monkeypatch.setattr(db, "read_history", failed_summary)
    reply = await server._on_inspect_stream({"stream_id": child["stream_id"], "event_tail": 0})
    assert reply["type"] == "inspect_stream.ok"
    assert reply["usage_provenance"] is None


async def test_asset_lineage_fails_closed_on_reader_deadline(db, tmp_path, monkeypatch):
    sessions = assemble_sessions(db, local_host=HOST)
    child = await _open_child(sessions)
    assets = Assets(str(tmp_path / "assets.db"), sessions=sessions)
    await assets.start()
    try:
        request = {"type": "asset.list", "stream_id": child["parent_stream_id"]}
        assert child["stream_id"] in (await assets.asset(request))["scope_stream_ids"]
        calls = record(db, monkeypatch, fail="read_feature")
        reply = await assets.asset(request)
        assert reply["type"] == "asset.error"
        assert reply["error_code"] == "asset_store_not_ready"
        assert calls == ["read_feature"]
    finally:
        await assets.stop()


async def test_actor_scoped_lineage_and_usage_stay_on_the_writer(db, monkeypatch):
    sessions = assemble_sessions(db, local_host=HOST)
    child = await _open_child(sessions)
    sid, generation = child["stream_id"], child["session_generation"]
    assets = Assets(sessions=sessions)
    calls = record(db, monkeypatch)
    token = actor_context.set((sid, generation))
    try:
        assert sid in await assets._chat_scope(child["parent_stream_id"])
        assert (await db.usage_provenance_summary(sid, generation))["native_sessions"] == []
        assert calls == ["submit", "submit"]
    finally:
        actor_context.reset(token)
        await assets.stop()


async def test_asset_lineage_snapshot_survives_a_mid_read_commit_and_restart(db, monkeypatch):
    sessions = assemble_sessions(db, local_host=HOST)
    child = await _open_child(sessions)
    sid, parent = child["stream_id"], child["parent_stream_id"]
    assets = Assets(sessions=sessions)
    entered, release, pause = rendezvous()
    try:
        assert sid in await assets._chat_scope(parent)
        await db.update_session(HOST, child["session_name"], visibility="subagent")
        original = db.read_feature

        async def pause_at_rows(fn, **kwargs):
            def read(conn):
                def trace(sql):
                    if "LEFT JOIN v2_session_generations g" in sql:
                        pause()

                conn.set_trace_callback(trace)
                try:
                    return fn(conn)
                finally:
                    conn.set_trace_callback(None)

            return await original(read, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(db, "read_feature", pause_at_rows)
            task = asyncio.create_task(assets._chat_scope(parent))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await db.update_session(HOST, child["session_name"], parent_stream_id="node:successor")
            finally:
                release.set()
                snapshot = await task
            assert sid in snapshot

        calls = record(db, monkeypatch)
        assert sid not in await assets._chat_scope(parent)
        assert sid in await assets._chat_scope("node:successor")
        assert calls == ["read_feature"] * 2
        db.stop()
        db.start()
        assert sid in await assets._chat_scope("node:successor")
    finally:
        release.set()
        await assets.stop()
