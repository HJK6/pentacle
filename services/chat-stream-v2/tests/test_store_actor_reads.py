"""Reads from a transferred-host actor run on their readers and check the actor there."""
import asyncio
import sqlite3
import threading
from contextlib import closing, contextmanager

import pytest

import store as store_module
import store_host_transfer
from test_receipt_route_retention import TARGET, append
from test_store_reader import db, put, rendezvous, value  # noqa: F401  db is a fixture

pytestmark = pytest.mark.asyncio
ACTOR = ("fixture-stream", "fixture-generation")


@contextmanager
def acting(actor=ACTOR):
    token = store_host_transfer.actor_context.set(actor)
    try:
        yield
    finally:
        store_host_transfer.actor_context.reset(token)


def retire_sql(conn, actor=ACTOR):
    with conn:
        conn.execute("INSERT INTO v2_host_transfer_retirements VALUES (?, ?, 'fixture', 0)", actor)


async def retire(db, actor=ACTOR):
    await db.submit(lambda conn: retire_sql(conn, actor))


def checks(monkeypatch):
    """Record the thread every actor check runs on, keeping the real check."""
    seen, original = [], store_host_transfer.require_active

    def require_active(conn, *actor):
        seen.append((threading.current_thread().name, actor))
        return original(conn, *actor)
    monkeypatch.setattr(store_host_transfer, "require_active", require_active)
    return seen


async def history_page(db):
    return await db.fetch_session_event_page(TARGET, before_daemon_seq=None, limit=10, history=True)


async def paired(db):
    await append(db)
    assert db._history_binding is not None


async def test_actor_reads_run_on_their_readers(db, monkeypatch):
    await paired(db)
    expected = await history_page(db)
    seen = checks(monkeypatch)
    with acting():
        assert await db.get_work_lane("missing-lane", read=True) is None
        assert await history_page(db) == expected
    writer = db._thread.name
    assert [name for name, _ in seen] == ["store-advisory", "store-history"] and writer not in {"store-advisory", "store-history"}
    assert all(actor == ACTOR for _, actor in seen)


@pytest.mark.parametrize("verb", ["read", "read_history"])
async def test_read_queued_before_retirement_commits_is_refused(db, verb):
    await paired(db)
    entered, release, pause = rendezvous()
    reader = db._advisory if verb == "read" else db._history
    held = asyncio.create_task(getattr(db, verb)(lambda conn: pause()))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with acting():
            queued = asyncio.create_task(getattr(db, verb)(lambda conn: "unauthorized"))
            await asyncio.sleep(0)
        async def admitted():
            while not reader.queue and not queued.done():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(admitted(), 10)
        await retire(db)
    finally:
        release.set()
        await held
    with pytest.raises(store_host_transfer.TransferError, match="authority_retired"):
        await queued


@pytest.mark.parametrize("verb", ["read", "read_history"])
async def test_retirement_after_the_snapshot_may_finish_that_read(db, verb):
    await paired(db)
    await put(db, k="before")

    def read(conn):
        with closing(sqlite3.connect(db.path)) as other:
            retire_sql(other)
        return value(conn, "k")

    with acting():
        assert await getattr(db, verb)(read) == "before"
        with pytest.raises(store_host_transfer.TransferError, match="authority_retired"):
            await getattr(db, verb)(lambda conn: value(conn, "k"))


async def test_revoked_actor_is_refused_in_both(db):
    await paired(db)
    await retire(db)
    with acting():
        with pytest.raises(store_host_transfer.TransferError, match="authority_retired"):
            await db.get_work_lane("missing-lane", read=True)
        with pytest.raises(store_host_transfer.TransferError, match="authority_retired"):
            await history_page(db)


async def test_awaited_write_is_visible_to_the_next_actor_read(db):
    await paired(db)
    with acting():
        for n in range(5):
            await put(db, k=str(n))
            assert await db.read(lambda conn: value(conn, "k")) == str(n)
            assert await db.read_history(lambda conn: value(conn, "k")) == str(n)


async def test_no_actor_is_unchanged(db, monkeypatch):
    await paired(db)
    seen = checks(monkeypatch)
    await retire(db)  # A retirement of some other actor changes nothing without an actor.
    assert await db.read(lambda conn: threading.current_thread().name) == "store-advisory"
    assert await db.read_history(lambda conn: threading.current_thread().name) == "store-history"
    assert seen == []


async def test_store_without_history_binding_keeps_the_writer(db, monkeypatch):
    seen = checks(monkeypatch)
    assert db._history_binding is None
    with acting():
        assert await db.read_history(lambda conn: "ran") == "ran"
    assert [name for name, _ in seen] == [db._thread.name]
