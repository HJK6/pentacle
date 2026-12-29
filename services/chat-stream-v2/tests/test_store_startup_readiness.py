"""Start timeout, initialization failure and stopping retain one worker owner."""
import asyncio
import sqlite3
import threading

import pytest

from store import Store
import store_exchange


def test_timeout_retry_waits_for_same_owner(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    initialize = store_exchange.initialize
    calls = []
    def blocked(conn):
        calls.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        initialize(conn)
    monkeypatch.setattr(store_exchange, "initialize", blocked)
    store = Store()
    try:
        with pytest.raises(TimeoutError, match="initializ"):
            store.start(timeout=0.02)
        assert entered.wait(5) and not store._ready.is_set()
        owner = store._thread
        with pytest.raises(TimeoutError, match="initializ"):
            store.start(timeout=0.02)
        assert store._thread is owner and calls == [owner]
        release.set()
        store.start(timeout=2)
        assert store._thread is owner
        asyncio.run(store.put("usable", "yes"))
        assert asyncio.run(store.get("usable")) == "yes"
    finally:
        release.set()
        assert store.stop()


def test_stop_during_initialization_refuses_replacement(monkeypatch):
    release = threading.Event()
    initialize = store_exchange.initialize
    def blocked(conn):
        assert release.wait(5)
        initialize(conn)
    monkeypatch.setattr(store_exchange, "initialize", blocked)
    store = Store()
    try:
        with pytest.raises(TimeoutError):
            store.start(timeout=0.02)
        owner = store._thread
        assert store.stop(timeout=0.02) is False
        with pytest.raises(RuntimeError, match="stopping"):
            store.start(timeout=0.02)
        assert store._thread is owner and owner.is_alive()
        release.set()
        assert store.stop(timeout=2)
        store.start(timeout=2)
        assert store._thread is not owner
        asyncio.run(store.put("restart", "usable"))
    finally:
        release.set()
        assert store.stop()


def test_initialization_error_is_distinct_and_retry_is_usable(monkeypatch):
    initialize = store_exchange.initialize
    def fail(conn):
        raise ValueError("initialization fixture error")
    monkeypatch.setattr(store_exchange, "initialize", fail)
    store = Store()
    try:
        with pytest.raises(ValueError, match="fixture error"):
            store.start(timeout=2)
        assert store.stop(timeout=2)
        monkeypatch.setattr(store_exchange, "initialize", initialize)
        store.start(timeout=2)
        asyncio.run(store.put("retry", "usable"))
    finally:
        assert store.stop()


def test_start_waits_for_another_connections_write(tmp_path):
    path = tmp_path / "sessions.db"
    first = Store(str(path))
    first.start()
    assert first.stop()
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    store = Store(str(path))
    release = threading.Timer(0.3, other.execute, ("COMMIT",))
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("INSERT INTO kv VALUES('other', 'written')")
        release.start()
        # The opening reads before it writes, so a deferred transaction is refused at once.
        store.start()
        assert asyncio.run(store.get("other")) == "written"
    finally:
        release.join()
        other.close()
        assert store.stop()


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), -float("inf"), -1])
def test_invalid_start_timeout_never_creates_worker(timeout):
    store = Store()
    try:
        with pytest.raises(ValueError):
            store.start(timeout=timeout)
        assert store._thread is None
    finally:
        assert store.stop()


def test_stop_after_ready_signal_cannot_return_success(monkeypatch):
    store = Store()
    wait = store._ready.wait
    def stop_before_return(timeout=None):
        result = wait(timeout)
        assert result
        assert store.stop(timeout=2)
        return result
    monkeypatch.setattr(store._ready, "wait", stop_before_return)
    try:
        with pytest.raises(RuntimeError, match="stop|owner|initializ"):
            store.start(timeout=2)
    finally:
        assert store.stop()


def test_new_owner_cannot_satisfy_an_old_start_wait(monkeypatch):
    store = Store()
    wait = store._ready.wait
    old_signaled, release_old = threading.Event(), threading.Event()
    failures = []
    def delayed_wait(timeout=None):
        result = wait(timeout)
        if threading.current_thread().name == "old-start":
            old_signaled.set()
            assert release_old.wait(5)
        return result
    monkeypatch.setattr(store._ready, "wait", delayed_wait)
    def old_start():
        try:
            store.start(timeout=2)
        except BaseException as exc:
            failures.append(exc)
    starter = threading.Thread(target=old_start, name="old-start")
    try:
        starter.start()
        assert old_signaled.wait(2)
        old_owner = store._thread
        assert store.stop(timeout=2)
        store.start(timeout=2)
        assert store._thread is not old_owner
        release_old.set()
        starter.join(2)
        assert not starter.is_alive()
        assert len(failures) == 1 and isinstance(failures[0], RuntimeError)
        asyncio.run(store.put("new-owner", "usable"))
    finally:
        release_old.set()
        starter.join(2)
        assert store.stop()


def test_lookup_indexes_build_after_ready_and_retry_on_restart(tmp_path, caplog):
    store = Store(str(tmp_path / "store.db"), daemon_start=True)
    optional = {"v2_watch_facts_notice", "v2_watch_facts_by_trigger", "idx_v2_outbound_active_routing",
                "v2_usage_record_message_lookup", "v2_usage_class_message_lookup", "idx_tell_retention"}
    denied = "v2_watch_facts_by_trigger"

    def indexes(conn):
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
        assert "v2_usage_codex_thread_proof_seq" in names  # Integrity stays in startup.
        return names & optional

    def authorize(action, name, *_):
        if action == sqlite3.SQLITE_CREATE_INDEX and name == denied:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    async def first():
        assert await store.submit(indexes) == set()
        await store.put("usable", "yes")
        await store.submit(lambda c: c.set_authorizer(authorize))
        await store.build_lookup_indexes()
        assert denied in caplog.text
        assert await store.submit(indexes) == optional - {denied}
        assert await store.get("usable") == "yes"

    async def retry():
        assert await store.submit(indexes) == optional - {denied}
        await store.build_lookup_indexes()
        assert await store.submit(indexes) == optional
        assert await store.get("usable") == "yes"

    for step in (first, retry):
        store.start()
        try:
            asyncio.run(step())
        finally:
            assert store.stop()


def test_restart_reads_only_cancelled_spawn_outcomes(tmp_path, monkeypatch):
    path = str(tmp_path / "sessions.db")
    first = Store(path)
    first.start()

    def seed(conn):
        with conn:
            conn.executemany("INSERT INTO v2_spawn_outcomes(host,session_name,request_id,state,updated_at) "
                             "VALUES('h',?,?,?,1)", [(f"s{n}", f"r{n}", "cancelled" if n == 7 else "delivered")
                                                     for n in range(50)])
    asyncio.run(first.submit(seed))
    assert first.stop()

    statements = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn
    monkeypatch.setattr(sqlite3, "connect", traced)
    store = Store(path)
    store.start()
    monkeypatch.undo()
    try:
        backfill, = [sql for sql in statements if sql.startswith("INSERT OR IGNORE INTO v2_spawn_cancellations")]

        def check(conn):
            plan = [row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + backfill)]
            return plan, [tuple(row) for row in conn.execute(
                "SELECT session_name,request_id,nonce FROM v2_spawn_cancellations")]
        plan, tombstones = asyncio.run(store.submit(check))
        # A full read of every past spawn made a cold start outlast the start limit.
        assert plan and all("USING INDEX v2_spawn_outcomes_cancelled" in step for step in plan), plan
        assert tombstones == [("s7", "r7", None)]
    finally:
        assert store.stop()
