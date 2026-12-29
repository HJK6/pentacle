"""Page-local timings on the existing history events, with fictional data only."""
import asyncio
import json
import logging
import threading
from types import SimpleNamespace

import pytest

import main
import server
import store_call_diag as diag
from test_history_delivery_revision import STREAM, db, page, seed, trace, write


def records(caplog, event):
    return [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
            if r.getMessage().startswith(event + ' ')]


def samples(caplog):
    return [r['history_phase_ms'] for r in records(caplog, 'store_call_slow')
            if 'history_phase_ms' in r]


@pytest.fixture(autouse=True)
def capture(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(diag, 'SLOW_LINE_S', 0)


@pytest.mark.asyncio
async def test_page_local_phases_and_both_cpu_clocks(db, monkeypatch, caplog):
    await seed(db)
    builds = await trace(db)
    original = await page(db)
    await write(db, "UPDATE v2_tell_deliveries SET created_at=2 WHERE tell_id='other-1'")
    caplog.clear()
    thread = iter([2, 2.003, 4, 4.001])
    process = iter([3, 3.020, 5, 5.002])
    ticks = iter(range(100))
    monkeypatch.setattr(diag, 'time', SimpleNamespace(monotonic=lambda: next(ticks) / 1000,
                                                      thread_time=lambda: next(thread),
                                                      process_time=lambda: next(process)))
    assert await page(db) == await page(db) == original
    assert int(builds) == 2
    cold, warm = samples(caplog)
    assert cold == dict(thread_cpu=3, process_cpu=20, lifecycle=1, rows=1, lookup=1,
                        projection_inclusive=3, delivery_rebuild=1)
    assert warm == dict(thread_cpu=1, process_cpu=2, lifecycle=1, rows=1, lookup=1,
                        projection_inclusive=1)


@pytest.mark.asyncio
async def test_failed_rebuild_and_unavailable_clock(db, caplog, monkeypatch):
    await seed(db)
    # Valid JSON which the strict lookup rejects. Legacy SQL can still project the page.
    await write(db, "INSERT INTO v2_tell_deliveries VALUES('broken','[]',1)")
    def missing():
        raise OSError('clock unavailable')
    monkeypatch.setattr(diag, 'time', SimpleNamespace(monotonic=diag.time.monotonic,
                                                      thread_time=missing, process_time=lambda: 3))
    assert await page(db) == await page(db)
    first, second = samples(caplog)
    assert 'thread_cpu' not in first and first['process_cpu'] == 0
    assert 0 <= first['delivery_rebuild'] <= first['projection_inclusive']
    assert 'delivery_rebuild' not in second


@pytest.mark.asyncio
async def test_no_fields_for_writer_fallback_or_other_history_jobs(db, caplog):
    assert db._history_binding is None
    assert not await page(db)
    await seed(db)
    for name in ('NudgeJob.event_tail', 'Store.fetch_session_event_tail_for_proof'):
        await db.fetch_session_event_page(STREAM, before_daemon_seq=None, limit=8,
                                          history=True, history_name=name)
    assert any(r['worker'] == 'writer' and r['name'] == diag.WIRE_HISTORY_PAGE
               for r in records(caplog, 'store_call_slow'))
    assert not samples(caplog)
    await page(db)
    assert len(samples(caplog)) == 1


def test_filter_and_slow_threshold(caplog, monkeypatch):
    monkeypatch.setattr(diag, 'SLOW_LINE_S', 0.25)
    worker = diag.StoreCallDiag(worker='history')
    data = dict(rows=1.25, text='private', thread_cpu=True, process_cpu=float('nan'),
                lookup=-1, lifecycle=float('inf'), delivery_rebuild=10**10)
    for name, end in [(diag.WIRE_HISTORY_PAGE, 4.1), ('NudgeJob.event_tail', 4.5),
                      (diag.WIRE_HISTORY_PAGE, 4.5)]:
        worker.record(name, False, None, 0, 4, end, history_phases=data)
    assert len(records(caplog, 'store_call_slow')) == 2
    assert samples(caplog) == [dict(rows=1.25)]
    assert 'private' not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_page_does_not_pass_samples_on(db, caplog):
    await seed(db)
    entered, release = threading.Event(), threading.Event()
    def hold(conn):
        entered.set()
        release.wait(5)
    held = asyncio.create_task(db.read_history(hold))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        waiting = asyncio.create_task(page(db))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    finally:
        release.set()
        await held
    await page(db)
    assert len(samples(caplog)) == 1
    assert 'delivery_rebuild' in samples(caplog)[0]


@pytest.mark.asyncio
async def test_request_elapsed_covers_yields_and_frames_match(db, monkeypatch, caplog):
    await seed(db)
    app = main.assemble_server(store=db, sessions=main.assemble_sessions(db, local_host='host-a'))
    now = 1.0
    monkeypatch.setattr(server, '_monotonic', lambda: now)
    async def read(delay):
        nonlocal now
        payloads = []
        async for frame in app._stream_request_stream_events(
                stream_id=STREAM, request_id='probe', limit=9, page_size=8, before_daemon_seq=None):
            payloads.append(frame.payload)
            now += delay
        return payloads
    baseline = await read(0)
    assert len(baseline) == 3
    assert await read(.5) == baseline
    fast, slow = records(caplog, 'wire_history_timing')
    assert fast['elapsed_ms'] == 0
    assert slow['elapsed_ms'] == 1500 and slow['frame_ms'] == 0
