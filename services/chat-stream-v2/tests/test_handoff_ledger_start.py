"""Fail the registry transaction on the real store. Only provider panes are synthetic."""

from contextlib import asynccontextmanager
import asyncio
import sqlite3

import pytest

import handoff
import thread_registry
import thread_tags
from main import assemble_server, assemble_sessions
from sessions import VerbError
from spawnctl import SpawnCtl
from store import Store
from test_handoff_recovery import TARGET, interrupt, request, status
from test_lifecycle_continuity import HOST, SOURCE, Panes


@asynccontextmanager
async def daemon(path, panes, monkeypatch, *, fail=False, kinds=None):
    store = Store(str(path))
    store.start()
    try:
        if kinds is not None:
            await store.put(thread_tags.KINDS, kinds)
        sessions = assemble_sessions(store, tmux=panes, local_host=HOST)
        ctl = SpawnCtl(store, sessions, tmux=panes)
        server = assemble_server(store=store, sessions=sessions, spawnctl=ctl, local_host=HOST)
        ledger = server.thread_ledger

        def broken(conn):
            raise sqlite3.OperationalError("injected registry failure")

        with monkeypatch.context() as patch:
            if fail:
                patch.setattr(thread_registry, "initialize", broken)
            await ledger.initialize()
        if fail:
            assert not ledger.available and "injected registry failure" in ledger.init_error
        else:
            assert ledger.available, ledger.init_error
        await sessions.refresh()

        async def opened(name, **fields):
            panes.live.add(name)
            return await sessions.open(HOST, name, **fields)

        try:
            yield store, sessions, ctl, opened
        finally:
            await ctl.drain_background_spawns()
            await ledger.shadow.stop()
    finally:
        store.stop()


async def prepare(store, sessions, opened):
    source = await opened("source", provider="claude", effective_model="claude-sonnet-5", effective_effort="high")
    await opened("child", parent_stream_id=SOURCE)
    await store.register_watch_wake("wake", SOURCE, source["session_generation"],
                                    {"request_id": "later", "due_at": 200, "note": "later", "urgent": False},
                                    now=100)
    return await request(store, sessions, opened, "self")


async def original_owner(store, panes, generation):
    source = await store.fetch_session(HOST, "source")
    assert source["status"] == "open" and source["session_generation"] == generation
    assert (await store.fetch_session(HOST, "child"))["parent_stream_id"] == SOURCE
    reminder, = await store.list_watch_wake("wake", SOURCE, generation)
    assert reminder["state"] == "active"
    assert not panes.killed


@pytest.mark.asyncio
async def test_failed_start_refuses_before_launch(tmp_path, monkeypatch):
    panes = Panes()
    async with daemon(tmp_path / "db", panes, monkeypatch, fail=True) as (store, sessions, ctl, opened):
        assert not await store.submit(lambda c: c.execute(
            "SELECT 1 FROM sqlite_master WHERE name='v2_threads'").fetchone())
        msg = await prepare(store, sessions, opened)
        try:
            await ctl.spawn(msg, HOST)
        except VerbError as error:
            assert error.code == "thread_ledger_unavailable" and error.extra["retryable"]
        else:
            pytest.fail("failed boot admitted a new handoff")
        assert "next" not in panes.live and not await store.fetch_session(HOST, "next")
        assert not await store.submit(lambda c: c.execute("SELECT 1 FROM v2_handoff_successors").fetchone())
        assert not await store.submit(lambda c: c.execute("SELECT 1 FROM v2_stream_reservations").fetchone())
        await original_owner(store, panes, msg["_auth_context"]["session_generation"])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["reconcile", "replay"])
async def test_interrupted_handoff_waits_for_healthy_restart(tmp_path, monkeypatch, path):
    db, panes = tmp_path / "db", Panes()
    async with daemon(db, panes, monkeypatch) as (store, sessions, ctl, opened):
        msg = await prepare(store, sessions, opened)
        with monkeypatch.context() as patch:
            patch.setattr(handoff.Operation, "move", interrupt)
            with pytest.raises(asyncio.CancelledError):
                await ctl.spawn(msg, HOST)
        prior = await status(ctl)
        assert prior["state"] == "pending" and "next" in panes.live

    # Even with the old tables present, this boot has no working ledger.
    async with daemon(db, panes, monkeypatch, fail=True) as (store, _, ctl, _):
        if path == "replay":
            await ctl.spawn(dict(msg, request_id="replay"), HOST)
        else:
            await ctl.reconcile_spawn_intents()
        assert await status(ctl) == prior, "failed boot changed the handoff receipt"
        await original_owner(store, panes, prior["source_generation"])

    async with daemon(db, panes, monkeypatch) as (store, _, ctl, _):
        await ctl.reconcile_spawn_intents()
        final = await status(ctl)
        assert final["state"] == "complete" and final["successor_generation"] == prior["successor_generation"]
        assert (await store.fetch_session(HOST, "child"))["parent_stream_id"] == TARGET
        reminder, = await store.list_watch_wake("wake", TARGET, final["successor_generation"])
        assert reminder["state"] == "active"
        await ctl.reconcile_spawn_intents()
        assert await status(ctl) == final and panes.killed == ["source"]


@pytest.mark.asyncio
async def test_explicit_non_thread_kinds_allow_handoff(tmp_path, monkeypatch):
    panes = Panes()
    async with daemon(tmp_path / "db", panes, monkeypatch, fail=True, kinds="goal,lane") as env:
        store, sessions, ctl, opened = env
        msg = await prepare(store, sessions, opened)
        assert (await ctl.spawn(msg, HOST))["handoff"]["state"] == "complete"


@pytest.mark.asyncio
async def test_failed_start_does_not_block_ordinary_spawn(tmp_path, monkeypatch):
    panes = Panes()
    async with daemon(tmp_path / "db", panes, monkeypatch, fail=True) as (_, _, ctl, _):
        reply = await ctl.spawn({"command": "run", "session_name": "ordinary", "objective": "Ordinary work",
                                 "request_id": "ordinary", "idempotency_key": "new"}, HOST)
        assert reply["type"] == "spawn.ok" and "ordinary" in panes.live


@pytest.mark.asyncio
async def test_failed_start_keeps_actor_check_first(tmp_path, monkeypatch):
    panes = Panes()
    async with daemon(tmp_path / "db", panes, monkeypatch, fail=True) as (store, sessions, ctl, opened):
        msg = await prepare(store, sessions, opened)
        other = await opened("unrelated")
        msg["_auth_context"] = {"token_verified": True, "stream_id": other["stream_id"],
                                "session_generation": other["session_generation"]}
        with pytest.raises(VerbError) as error:
            await ctl.spawn(msg, HOST)
        assert error.value.code == "seat_mutation_unauthorized"
        assert "next" not in panes.live
