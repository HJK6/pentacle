"""Read-connection contracts on disposable Stores and the real alert pass."""

import asyncio
from collections import defaultdict
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time

import pytest

import store as store_module
import store_call_diag
from helpers.error_alert_clock import advance_error_alert_clock
from store import Store
from test_error_alerts_pass_reads import (
    emit,
    probe_family,  # noqa: F401 (shared fixture)
    subject,  # noqa: F401 (shared fixture)
    test_a_mixed_digest_rejected_mid_pass_still_alerts_the_active_member as mixed_digest,
)

pytestmark = pytest.mark.asyncio
SNAPSHOT = "ErrorAlerts.advisory_snapshot"
NOTICE_ROWS = "ErrorAlerts.notice_rows.locals.read"


@pytest.fixture
def db(tmp_path):
    store = Store(str(tmp_path / "reader #?.db"))
    store.start()
    try:
        yield store
    finally:
        # Teardown headroom over a healthy millisecond stop; the product stop
        # deadline is tested with short configured values in test_store_stop_deadline.
        assert store.stop(timeout=60)


def value(conn, key):
    return conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()["v"]


async def put(store, **pairs):
    def write(conn):
        with conn:
            conn.executemany("INSERT OR REPLACE INTO kv VALUES (?, ?)", pairs.items())

    await store.submit(write)


def rendezvous():
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def pause():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10), "test did not release the Store worker"

    return entered, release, pause


async def queue_read(store, fn, read=None):
    started = asyncio.Event()

    async def run():
        started.set()
        return await (read or store.read)(fn)

    task = asyncio.create_task(run())
    # The task runs through read's admission before yielding to this waiter.
    await asyncio.wait_for(started.wait(), 10)
    return task


async def test_reader_completes_while_writer_is_mid_write(db):
    await put(db, fact="committed")
    read = db.read
    entered, release, pause = rendezvous()

    def write(conn):
        with conn:
            conn.execute("UPDATE kv SET v='uncommitted' WHERE k='fact'")
            pause()

    writer = asyncio.create_task(db.submit(write))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        assert await asyncio.wait_for(read(lambda conn: value(conn, "fact")), 10) == "committed"
    finally:
        release.set()
        await writer


async def test_next_read_sees_awaited_commit(db):
    await put(db, fact="before")
    assert await db.read(lambda conn: value(conn, "fact")) == "before"
    await put(db, fact="after")
    assert await db.read(lambda conn: value(conn, "fact")) == "after"


async def test_read_keeps_fact_and_dependency_in_one_snapshot(db, monkeypatch):
    await put(db, fact="first", dependency="first")
    read = db.read
    entered, release, pause = rendezvous()

    def select(conn):
        fact = value(conn, "fact")
        pause()
        return fact, value(conn, "dependency")

    reader = asyncio.create_task(read(select))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(put(db, fact="second", dependency="second"), 10)
    finally:
        release.set()
        observed = await reader
    assert observed == ("first", "first")
    from work_lane_link import FIXTURE_LANE_ID, link_specs_conn
    import store_work_lanes
    await db.submit(lambda conn: link_specs_conn(conn, "spec_fixture"))
    entered, release, pause = rendezvous()
    events = store_work_lanes.lane_events_conn
    monkeypatch.setattr(store_work_lanes, "lane_events_conn", lambda *args: (pause(), events(*args))[1])
    reader = asyncio.create_task(db.get_work_lane(FIXTURE_LANE_ID, read=True))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await db.submit(lambda conn: (conn.execute("UPDATE v2_assistant_composite_lanes SET title='Changed' WHERE lane_id=?", (FIXTURE_LANE_ID,)), conn.commit()))
    finally:
        release.set()
        lane = await reader
    assert lane["lane"]["title"] == lane["_projection_row"]["title"] == "Fixture lane"
    assert (await db.get_work_lane(FIXTURE_LANE_ID, read=True))["lane"]["title"] == "Changed"


def record_calls(monkeypatch):
    seen = defaultdict(list)
    record = store_call_diag.StoreCallDiag.record

    def counted(diag, name, *args):
        seen[diag].append(name)
        return record(diag, name, *args)

    monkeypatch.setattr(store_call_diag.StoreCallDiag, "record", counted)
    return seen


async def test_r024_mixed_digest_with_reader_delivers_one_replacement(subject, probe_family, monkeypatch):
    seen = record_calls(monkeypatch)
    await mixed_digest(subject, probe_family, monkeypatch, "batched")
    await subject.store.submit(lambda conn: None)
    assert SNAPSHOT not in seen[subject.store.call_diag]
    assert SNAPSHOT in seen[subject.store.read_diag]


async def test_feature_reads_wait_on_their_own_reader_and_make_no_writer_submit(db, monkeypatch, caplog):
    await put(db, fact="committed")
    seen = record_calls(monkeypatch)
    entered, release, pause = rendezvous()

    def held(conn):
        pause()
        return threading.current_thread().name, conn.execute("PRAGMA query_only").fetchone()[0], value(conn, "fact")

    reader = asyncio.create_task(db.read_feature(held))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        # Twice the advisory reader's busy depth: each caller waits its turn.
        waiting = [await queue_read(db, lambda conn, i=index: i, db.read_feature) for index in range(8)]
    finally:
        release.set()
    assert await reader == ("store-feature", 1, "committed")
    assert await asyncio.gather(*waiting) == list(range(8))

    def flush(conn):
        return None

    await db.submit(flush)
    assert len(seen[db.feature_read_diag]) == 9
    assert set(seen[db.call_diag]) <= {store_call_diag.call_name(flush)}

    # The next completion closes the burst's window onto the hourly line.
    monkeypatch.setattr(store_call_diag, "SUMMARY_INTERVAL_S", 0)
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.store"):
        await db.read_feature(lambda conn: None)
    [line] = [json.loads(record.getMessage().partition(" ")[2]) for record in caplog.records
              if record.getMessage().startswith("store_read_top ")]
    assert (line["worker"], line["queue_depth_max"]) == ("feature", 8)


async def test_admission_reader_is_bounded_and_stops_with_the_store(db):
    entered, release, pause = rendezvous()
    ran = []
    active = asyncio.create_task(db.read_admission(lambda conn: pause()))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        queued = [await queue_read(db, lambda conn: ran.append(1), db.read_admission) for _ in range(4)]
        with pytest.raises(store_module.StoreReadBusy):
            await db.read_admission(lambda conn: ran.append(2))
        assert not db.stop(timeout=0)
        for task in queued:
            with pytest.raises(RuntimeError, match="store stopped before this read ran"):
                await task
    finally:
        release.set()
    await active
    assert not ran
    assert db.stop()
    db.start()
    assert await db.read_admission(lambda conn: conn.execute("PRAGMA query_only").fetchone()[0]) == 1


async def test_stop_fails_queued_feature_reads_while_a_stuck_read_is_held(db):
    entered, release, pause = rendezvous()
    ran = []
    stuck = asyncio.create_task(db.read_feature(lambda conn: pause() or "held"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        queued = [await queue_read(db, lambda conn: ran.append(1), db.read_feature) for _ in range(2)]
        assert not db.stop(timeout=0)
        for task in queued:
            with pytest.raises(RuntimeError, match="store stopped before this read ran"):
                await asyncio.wait_for(task, 10)
        assert not stuck.done()
    finally:
        release.set()
    assert await stuck == "held"
    assert not ran


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
async def test_feature_admission_replaces_a_dead_reader_loop(db):
    assert await db.read_feature(lambda conn: 1) == 1
    dead = db._feature.thread
    with db._read_ready:
        # Unpacking this item kills the loop outside its per-job catch.
        db._feature.queue.append(None)
        db._read_ready.notify_all()
    await asyncio.to_thread(dead.join, 10)
    assert not dead.is_alive()
    assert await asyncio.wait_for(db.read_feature(lambda conn: 2), 10) == 2


async def test_cancelled_queued_feature_read_never_runs(db):
    entered, release, pause = rendezvous()
    ran = []
    stuck = asyncio.create_task(db.read_feature(lambda conn: pause()))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        cancelled = await queue_read(db, lambda conn: ran.append(1), db.read_feature)
        after = await queue_read(db, lambda conn: "after", db.read_feature)
        cancelled.cancel()
    finally:
        release.set()
    await stuck
    assert await after == "after"
    assert cancelled.cancelled() and not ran


async def test_feature_read_from_its_own_reader_thread_raises(db):
    def nested(conn):
        with pytest.raises(RuntimeError, match="own reader thread"):
            asyncio.run(db.read_feature(lambda conn: "inner"))
        return "outer"

    assert await asyncio.wait_for(db.read_feature(nested), 10) == "outer"


async def test_feature_read_bridged_from_its_reader_callback_raises(db):
    loop = asyncio.get_running_loop()

    def bridged(conn):
        with pytest.raises(RuntimeError, match="own reader thread"):
            asyncio.run_coroutine_threadsafe(db.read_feature(lambda conn: "inner"), loop).result(10)
        return "outer"

    assert await asyncio.wait_for(db.read_feature(bridged), 20) == "outer"


async def test_feature_read_never_runs_on_the_writer(db, monkeypatch):
    seen = record_calls(monkeypatch)
    fenced = []

    def require_active(conn, *actor):
        fenced.append((threading.current_thread().name, actor))
        if actor[1] == "retired-generation":
            raise store_module.host_transfer.TransferError("authority_retired")

    monkeypatch.setattr(store_module.host_transfer, "require_active", require_active)

    def feature_read(conn):
        return threading.current_thread().name

    for generation in ("fixture-generation", "retired-generation"):
        token = store_module.host_transfer.actor_context.set(("fixture-stream", generation))
        try:
            if generation == "retired-generation":
                with pytest.raises(store_module.host_transfer.TransferError, match="authority_retired"):
                    await db.read_feature(lambda conn: pytest.fail("feature read ran past the fence"))
            else:
                assert await db.read_feature(feature_read) == "store-feature"
        finally:
            store_module.host_transfer.actor_context.reset(token)
    assert fenced == [("store-feature", ("fixture-stream", "fixture-generation")),
                      ("store-feature", ("fixture-stream", "retired-generation"))]
    assert seen[db.feature_read_diag][0] == store_call_diag.call_name(feature_read)

    assert not seen[db.call_diag]

    # An in-memory test Store has one connection, so its feature reads run there.
    memory = Store(":memory:")
    memory.start()
    assert await memory.read_feature(feature_read) == "store"
    assert memory.stop()
    assert seen[memory.call_diag] == [store_call_diag.call_name(feature_read)]


async def test_reader_error_is_local_and_stop_joins_in_flight_read(db):
    def invalid_select(conn):
        conn.execute("SELECT * FROM nonexistent_table").fetchall()

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        await db.read(invalid_select)
    assert await db.read(lambda conn: conn.execute("PRAGMA query_only").fetchone()[0]) == 1

    entered, release, pause = rendezvous()
    threads = []

    def held(conn):
        threads.append(threading.current_thread())
        pause()
        return 42

    reader = asyncio.create_task(db.read(held))
    pending = None
    try:
        await asyncio.wait_for(entered.wait(), 10)
        pending = await queue_read(db, lambda conn: pytest.fail("queued read ran during shutdown"))
        assert not db.stop(timeout=0)
        with pytest.raises(RuntimeError, match="store is not running"):
            await db.read(lambda conn: None)
        assert threads[0].is_alive()
    finally:
        release.set()
        assert await reader == 42
        if pending is not None:
            with pytest.raises(RuntimeError, match="store stopped"):
                await pending
    assert await asyncio.to_thread(db.stop)
    assert not threads[0].is_alive()


async def test_reader_releases_wal_snapshot_between_calls(db):
    await put(db, fact="one")
    boundaries = []

    def traced_read(conn):
        def trace(sql):
            if sql.upper().split()[0] in {"BEGIN", "COMMIT"}:
                boundaries.append((sql.upper().split()[0], conn.in_transaction))

        conn.set_trace_callback(trace)
        assert conn.in_transaction
        return value(conn, "fact")

    for expected in ("one", "two"):
        await put(db, fact=expected)
        assert await db.read(traced_read) == expected
        wal = Path(db.path + "-wal")
        assert wal.stat().st_size > 0

        def truncate(conn):
            return tuple(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())

        assert await asyncio.wait_for(db.submit(truncate), 10) == (0, 0, 0)
        assert wal.stat().st_size == 0

    assert boundaries == [("COMMIT", True), ("BEGIN", False), ("COMMIT", True)]


async def test_file_backed_alert_pass_reads_notices_on_the_feature_reader(
    subject, probe_family, monkeypatch, caplog,
):
    store = subject.store
    seen = record_calls(monkeypatch)
    await emit(subject, "first")
    await subject.service.reconcile()
    await store.submit(lambda conn: None)
    # The rebind's pending read agrees with the binding lock, so it alone stays on the writer.
    assert NOTICE_ROWS not in seen[store.call_diag]
    assert seen[store.call_diag].count("ErrorAlerts.notice_rows_binding_lock") == 1
    assert seen[store.feature_read_diag].count(NOTICE_ROWS) == 2  # link repair, prune
    assert SNAPSHOT not in seen[store.call_diag]
    assert seen[store.read_diag] == [SNAPSHOT]

    monkeypatch.setattr(store_call_diag, "SUMMARY_INTERVAL_S", 0)
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.store"):
        await subject.service.reconcile()
        await store.submit(lambda conn: None)
        await store.read_feature(lambda conn: None)  # closes the feature reader's window
    summaries = defaultdict(list)
    for record in caplog.records:
        label, _, body = record.getMessage().partition(" ")
        if label in {"store_call_top", "store_read_top"}:
            line = json.loads(body)
            summaries[line.get("worker") if label == "store_read_top" else label].append(line["groups"])
    [advisory] = summaries["advisory"]
    assert advisory["alert_snapshot"]["calls"] == 1
    assert advisory["alert_notice_reads"]["calls"] == 0
    assert sum(groups["alert_notice_reads"]["calls"] for groups in summaries["feature"]) == 4
    assert summaries["store_call_top"]
    assert all(groups["alert_snapshot"]["calls"] == 0 for groups in summaries["store_call_top"])
    assert sum(groups["alert_notice_reads"]["calls"] for groups in summaries["store_call_top"]) == 2


async def test_fifth_waiting_read_is_refused_and_next_alert_pass_runs(
    subject, probe_family, caplog,
):
    store = subject.store
    read = store.read
    entered, release, pause = rendezvous()

    def held(conn):
        pause()
        return "running"

    reader = asyncio.create_task(read(held))
    waiting = []
    try:
        await asyncio.wait_for(entered.wait(), 10)
        for index in range(4):
            waiting.append(await queue_read(store, lambda conn, i=index: i))
        with pytest.raises(store_module.StoreReadBusy):
            await asyncio.wait_for(read(lambda conn: None), 10)

        await emit(subject, "during-full-reader")
        advance_error_alert_clock(subject.queue)
        await asyncio.wait_for(subject.queue.drain_once(), 10)
        assert sum("action=reconcile_failed" in record.getMessage() for record in caplog.records) == 1
        assert not await subject.service.notice_rows()
    finally:
        release.set()
        assert await reader == "running"
        assert await asyncio.gather(*waiting) == list(range(len(waiting)))

    advance_error_alert_clock(subject.queue)
    await subject.queue.drain_once()
    assert len(await subject.service.notice_rows()) == 1


@pytest.mark.parametrize("path", [":memory:", ""])
async def test_unshareable_store_reads_on_writer(path):
    store = Store(path)
    store.start()
    try:
        await put(store, fact="writer")

        def read_back(conn):
            return threading.get_ident(), value(conn, "fact")

        assert await store.read(read_back) == await store.submit(read_back)
    finally:
        assert store.stop()


def hourly_feature_line(caplog):
    [line] = [json.loads(record.getMessage().partition(" ")[2]) for record in caplog.records
              if record.getMessage().startswith("store_read_top ")]
    return line


def timeout_warnings(caplog):
    return [record.getMessage() for record in caplog.records
            if record.levelno == logging.WARNING and "feature read timed out" in record.getMessage()]


async def test_queued_feature_read_past_its_deadline_is_dropped_at_dequeue(db, monkeypatch, caplog):
    entered, release, pause = rendezvous()
    drained = asyncio.Event()
    loop = asyncio.get_running_loop()
    wait_for_work = db._read_ready.wait_for
    ran = []

    def wait_after_drain(predicate):
        if (threading.current_thread() is db._feature.thread
                and not db._feature.queue and db.feature_read_diag.expired == 2):
            loop.call_soon_threadsafe(drained.set)
        return wait_for_work(predicate)

    monkeypatch.setattr(db._read_ready, "wait_for", wait_after_drain)

    def stuck_fixture(conn):
        pause()
        return "held"

    stuck = asyncio.create_task(db.read_feature(stuck_fixture))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.store"):
            for _ in range(2):
                with pytest.raises(store_module.FeatureReadTimeout):
                    await db.read_feature(lambda conn: ran.append(1), deadline_s=0.05)
    finally:
        release.set()
    assert await stuck == "held"
    # The held result can arrive before the worker dequeues either expired read.
    await asyncio.wait_for(drained.wait(), 10)
    monkeypatch.setattr(store_call_diag, "SUMMARY_INTERVAL_S", 0)
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.store"):
        assert await db.read_feature(lambda conn: "next") == "next"
    assert not ran
    [warning] = timeout_warnings(caplog)
    assert " queued " in warning and "reader running " in warning and "stuck_fixture" in warning
    line = hourly_feature_line(caplog)
    assert (line["timeouts"], line["expired"], line["queue_depth_max"]) == ({"queued": 2, "running": 0}, 2, 2)


async def test_running_feature_read_past_its_deadline_is_discarded(db, monkeypatch, caplog):
    entered, release, pause = rendezvous()

    def slow_fixture(conn):
        pause()
        return "late"

    assert await db.read_feature(lambda conn: "first") == "first"
    thread = db._feature.thread
    with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.store"):
        task = asyncio.create_task(db.read_feature(slow_fixture, deadline_s=0.5))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            with pytest.raises(store_module.FeatureReadTimeout):
                await task
        finally:
            release.set()
    # The worker runs reads in order, so this returns only after it recorded slow_fixture.
    assert await db.read_feature(lambda conn: "after") == "after"
    monkeypatch.setattr(store_call_diag, "SUMMARY_INTERVAL_S", 0)
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.store"):
        assert await db.read_feature(lambda conn: "next") == "next"
    assert db._feature.thread is thread
    [warning] = timeout_warnings(caplog)
    assert " running " in warning and warning.count("slow_fixture") == 2
    assert hourly_feature_line(caplog)["timeouts"] == {"queued": 0, "running": 1}
    # That hourly line opened a new window, so its first timeout logs again.
    entered, release, pause = rendezvous()
    with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.store"):
        try:
            with pytest.raises(store_module.FeatureReadTimeout):
                await db.read_feature(lambda conn: pause(), deadline_s=0.05)
        finally:
            release.set()
    assert len(timeout_warnings(caplog)) == 2


async def test_feature_read_deadline_defaults_to_five_seconds_and_cannot_be_loosened(db, monkeypatch):
    assert store_module.FEATURE_READ_DEADLINE_S == 5
    assert issubclass(store_module.FeatureReadTimeout, Exception)
    assert not issubclass(store_module.FeatureReadTimeout, asyncio.CancelledError)
    for loosened in (5.01, float("nan")):
        with pytest.raises(ValueError, match="feature read deadline"):
            await db.read_feature(lambda conn: pytest.fail("loosened read ran"), deadline_s=loosened)

    def own_timeout(conn):
        raise TimeoutError("fixture timeout")

    with pytest.raises(TimeoutError, match="fixture timeout") as raised:
        await db.read_feature(own_timeout)
    assert type(raised.value) is TimeoutError
    entered, release, pause = rendezvous()
    monkeypatch.setattr(store_module, "FEATURE_READ_DEADLINE_S", 0.05)
    try:
        with pytest.raises(store_module.FeatureReadTimeout):
            await db.read_feature(lambda conn: pause())
    finally:
        release.set()
    assert await db.read_feature(lambda conn: "next") == "next"


@pytest.mark.parametrize("ends_after_deadline", [True, False])
async def test_feature_timeout_reports_the_reader_state_at_the_deadline(db, ends_after_deadline):
    """The loop is held past both moments, so the caller always looks after the callback ended."""
    ended = threading.Event()

    def probe(conn):
        time.sleep(0.4 if ends_after_deadline else 0.05)
        ended.set()

    task = asyncio.create_task(db.read_feature(probe, deadline_s=0.2))
    await asyncio.sleep(0)
    assert ended.wait(10)
    time.sleep(0.05 if ends_after_deadline else 0.4)
    with pytest.raises(store_module.FeatureReadTimeout) as raised:
        await task
    assert raised.value.running is ends_after_deadline


async def test_queued_feature_timeout_is_not_running(db):
    entered, release, pause = rendezvous()
    blocker = asyncio.create_task(db.read_feature(lambda conn: pause()))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with pytest.raises(store_module.FeatureReadTimeout) as raised:
            await db.read_feature(lambda conn: pytest.fail("expired read ran"), deadline_s=0.05)
        assert raised.value.running is False
    finally:
        release.set()
    await blocker


async def test_stop_after_a_running_feature_read_timed_out(db):
    entered, release, pause = rendezvous()
    ran = []
    task = asyncio.create_task(db.read_feature(lambda conn: pause() or "late", deadline_s=0.5))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with pytest.raises(store_module.FeatureReadTimeout):
            await task
        queued = await queue_read(db, lambda conn: ran.append(1), db.read_feature)
        assert not db.stop(timeout=0)
        with pytest.raises(RuntimeError, match="store stopped before this read ran"):
            await asyncio.wait_for(queued, 10)
    finally:
        release.set()
    assert not ran


async def test_filing_reader_stays_separate_before_and_after_archive_pairing(db):
    from test_receipt_route_retention import append

    def reading(conn):
        return threading.current_thread().name, conn.history_reader, conn.execute("PRAGMA query_only").fetchone()[0]

    assert await db.read_filing(reading) == ("store-filing", False, 1)
    assert await db.read_feature(reading, slow=True) == ("store-feature", False, 1)
    await append(db)
    assert await db.read_filing(reading) == ("store-filing", True, 1)
    assert await db.read_feature(reading, slow=True) == ("store-slow", True, 1)
