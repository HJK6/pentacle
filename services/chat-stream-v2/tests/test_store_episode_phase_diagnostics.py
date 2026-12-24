"""Bounded phase evidence from the actual lane episode callback."""
import asyncio
import json
import logging

import pytest

from store import Store
import store_call_diag


def test_active_episode_slow_line_has_bounded_numeric_phase_split(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv('PENTACLE_ITEM_TRACKING_RELEASE', '1')
    monkeypatch.setattr(store_call_diag, 'SLOW_LINE_S', 0.0)
    monkeypatch.setattr(store_call_diag, 'ALERT_S', 60.0)
    caplog.set_level(logging.INFO, logger='chat_streamd_v2.store')
    store = Store(str(tmp_path / 'test.db'))
    store.start()
    try:
        async def exercise():
            await store.reconcile_work_lane_episodes(None, now_iso='2030-01-01T00:00:00Z')
            return await store.submit(lambda c: c.execute('SELECT count(*) FROM v2_item_tracking_activation').fetchone()[0])
        active = asyncio.run(exercise())
    finally:
        store.stop()
    assert active == 1
    lines = [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
             if r.getMessage().startswith('store_call_slow ') and
             'reconcile_work_lane_episodes.locals.evaluate' in r.getMessage()]
    assert len(lines) == 1
    phases = lines[0]['episode_phase_ms']
    assert {'begin_wait', 'lane_rows_inclusive', 'lane_query_fetch', 'observation_fetch_decode',
            'item_tracking_inclusive', 'goal_tracking_inclusive'} <= set(phases)
    assert all(isinstance(v, (int, float)) and v >= 0 for v in phases.values())
    assert all(v <= lines[0]['execution_ms'] + 1 for v in phases.values())
    assert phases['lane_query_fetch'] + phases['observation_fetch_decode'] <= phases['lane_rows_inclusive'] + 1


def test_slow_line_filters_untrusted_phase_values_and_fast_line_is_absent(caplog):
    caplog.set_level(logging.INFO, logger='chat_streamd_v2.store')
    diag = store_call_diag.StoreCallDiag()
    phases = {'begin_wait': 12.5, 'lane_query_fetch': float('nan'),
              'observation_fetch_decode': -3, 'SECRET_PAYLOAD': 100}
    diag.record(store_call_diag.EPISODE_CALLBACK, False, None, 0, 0, 0.5,
                episode_phases=phases)
    diag.record(store_call_diag.EPISODE_CALLBACK, False, None, 1, 1, 1.01,
                episode_phases={'begin_wait': 1})
    rows = [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
            if r.getMessage().startswith('store_call_slow ')]
    assert len(rows) == 1
    assert rows[0]['episode_phase_ms'] == {'begin_wait': 12.5}
    assert 'SECRET_PAYLOAD' not in caplog.text


def test_clock_failure_does_not_change_callback_or_emit_untrusted_values(tmp_path, monkeypatch, caplog):
    from types import SimpleNamespace
    def fail_clock():
        raise RuntimeError('diagnostic clock failure')
    monkeypatch.setattr(store_call_diag, 'time', SimpleNamespace(monotonic=fail_clock))
    monkeypatch.setattr(store_call_diag, 'SLOW_LINE_S', 0.0)
    caplog.set_level(logging.INFO, logger='chat_streamd_v2.store')
    store = Store(str(tmp_path / 'clock.db'))
    store.start()
    try:
        asyncio.run(store.reconcile_work_lane_episodes(None, now_iso='2030-01-01T00:00:00Z'))
    finally:
        store.stop()
    lines = [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
             if r.getMessage().startswith('store_call_slow ') and
             'reconcile_work_lane_episodes.locals.evaluate' in r.getMessage()]
    assert len(lines) == 1
    assert 'episode_phase_ms' not in lines[0]


def test_failed_tracking_rolls_back_and_keeps_partial_numeric_phases(tmp_path, monkeypatch, caplog):
    import work_item_tracking
    monkeypatch.setenv('PENTACLE_ITEM_TRACKING_RELEASE', '1')
    monkeypatch.setattr(store_call_diag, 'SLOW_LINE_S', 0.0)
    caplog.set_level(logging.INFO, logger='chat_streamd_v2.store')
    store = Store(str(tmp_path / 'failure.db'))
    store.start()
    try:
        async def exercise():
            await store.reconcile_work_lane_episodes(None, now_iso='2030-01-01T00:00:00Z')
            await store.submit(lambda c: c.execute('CREATE TABLE fixture_marker (value INTEGER)'))
            def fail(conn, *args, **kwargs):
                conn.execute('INSERT INTO fixture_marker VALUES (1)')
                raise ValueError('fixture failure')
            monkeypatch.setattr(work_item_tracking, 'reconcile', fail)
            with pytest.raises(ValueError, match='fixture failure'):
                await store.reconcile_work_lane_episodes(None, now_iso='2030-01-01T00:00:01Z')
            return await store.submit(lambda c: c.execute('SELECT count(*) FROM fixture_marker').fetchone()[0])
        assert asyncio.run(exercise()) == 0
    finally:
        store.stop()
    lines = [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
             if r.getMessage().startswith('store_call_slow ') and
             'reconcile_work_lane_episodes.locals.evaluate' in r.getMessage()]
    assert len(lines) == 2
    assert 'item_tracking_inclusive' in lines[-1]['episode_phase_ms']
    assert 'goal_tracking_inclusive' not in lines[-1]['episode_phase_ms']


def test_real_begin_wait_is_measured_on_the_actual_callback(tmp_path, monkeypatch, caplog):
    import sqlite3
    import threading
    import time
    monkeypatch.setattr(store_call_diag, 'SLOW_LINE_S', 0.05)
    caplog.set_level(logging.INFO, logger='chat_streamd_v2.store')
    path = str(tmp_path / 'busy.db')
    store = Store(path)
    store.start()
    ready = threading.Event()
    def hold():
        conn = sqlite3.connect(path)
        conn.execute('BEGIN IMMEDIATE')
        ready.set()
        time.sleep(0.12)
        conn.rollback()
        conn.close()
    thread = threading.Thread(target=hold)
    try:
        thread.start()
        assert ready.wait(2)
        asyncio.run(store.reconcile_work_lane_episodes(None, now_iso='2030-01-01T00:00:00Z'))
    finally:
        thread.join()
        store.stop()
    [line] = [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
              if r.getMessage().startswith('store_call_slow ') and
              'reconcile_work_lane_episodes.locals.evaluate' in r.getMessage()]
    assert line['episode_phase_ms']['begin_wait'] >= 50
    assert line['episode_phase_ms']['begin_wait'] <= line['execution_ms'] + 1


async def _seed_unnamed(env, count=100):
    """Items outside every lane: the tracking scan decodes only what the lane rows did not."""
    from test_work_lane_episodes import member
    await env.store.submit(lambda c: (c.executemany(
        'INSERT INTO v2_work_item_observations VALUES (?,?)',
        [(spec, json.dumps({'member': {**member(), 'spec_id': spec}}))
         for spec in (f'spec_demo__unnamed{i:03}' for i in range(count))]), c.commit()))


def test_phase_clock_count_stays_constant_as_observations_grow(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from test_lane_read_execution_cost import _seed_lanes
    from test_work_lanes import run

    monkeypatch.setenv('PENTACLE_ITEM_TRACKING_RELEASE', '1')
    original = store_call_diag.episode_phase
    measured = []
    @contextmanager
    def counted(phases, name):
        if phases is not None:
            measured.append(name)
        with original(phases, name):
            yield
    monkeypatch.setattr(store_call_diag, 'episode_phase', counted)

    async def exercise(env):
        await _seed_lanes(env, tmp_path / 'synthetic', target_members=100)
        await _seed_unnamed(env)
        measured.clear()
        await env.store.reconcile_work_lane_episodes(None, now_iso='2030-01-01T00:00:00Z')
        assert len(measured) <= 264
        assert measured.count('lane_observation_sample_fetch') == 64
        assert measured.count('lane_observation_sample_decode') == 64
        assert measured.count('tracking_observation_sample_fetch') == 64
        assert measured.count('tracking_observation_sample_decode') == 64
    run(exercise, path=str(tmp_path / 'count.db'))


def test_nonempty_active_tracking_separates_fetch_and_decode(tmp_path, monkeypatch, caplog):
    from test_lane_read_execution_cost import _seed_lanes
    from test_work_lanes import run
    monkeypatch.setenv('PENTACLE_ITEM_TRACKING_RELEASE', '1')
    monkeypatch.setattr(store_call_diag, 'SLOW_LINE_S', 0.0)
    caplog.set_level(logging.INFO, logger='chat_streamd_v2.store')
    async def exercise(env):
        await _seed_lanes(env, tmp_path / 'synthetic-data', target_members=100)
        await _seed_unnamed(env)
        caplog.clear()
        await env.store.reconcile_work_lane_episodes(None, now_iso='2030-01-01T00:00:00Z')
    run(exercise, path=str(tmp_path / 'nonempty.db'))
    [line] = [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
              if r.getMessage().startswith('store_call_slow ') and
              'reconcile_work_lane_episodes.locals.evaluate' in r.getMessage()]
    phases = line['episode_phase_ms']
    for key in ('lane_observation_query', 'lane_observation_sample_fetch',
                'lane_observation_sample_decode', 'tracking_observation_query',
                'tracking_observation_sample_fetch', 'tracking_observation_sample_decode'):
        assert phases[key] >= 0
    assert 0 < line['episode_sample_rows']['lane'] <= 64
    assert 0 < line['episode_sample_rows']['tracking'] <= 64


@pytest.mark.parametrize('size', [0, 1, 15, 16, 17, 63, 64, 65, 130])
def test_observation_sampling_preserves_order_and_caps_buffer(size):
    import sqlite3
    conn = sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE TABLE observations (id INTEGER, body TEXT)')
        conn.executemany('INSERT INTO observations VALUES (?, ?)',
                         [(i, json.dumps({'value': i})) for i in range(size)])
        phases = {}
        cursor = conn.execute('SELECT id, body FROM observations ORDER BY id')
        actual = [(row[0], obj['value']) for row, obj in
                  store_call_diag.sampled_observation_rows(cursor, phases, 'tracking')]
        assert actual == [(i, i) for i in range(size)]
        assert phases.get('_tracking_sample_rows', 0) == min(size, 64)
    finally:
        conn.close()


def test_sample_timings_separate_fetch_from_json_decode(monkeypatch):
    import time
    from types import SimpleNamespace
    class Cursor:
        def __init__(self):
            self.rows = [(1, '{"value":1}'), (2, '{"value":2}')]
        def __iter__(self):
            return self
        def __next__(self):
            if not self.rows:
                raise StopIteration
            time.sleep(0.02)
            return self.rows.pop(0)
    def decode(value):
        time.sleep(0.01)
        return json.loads(value)
    phases = {}
    rows = list(store_call_diag.sampled_observation_rows(Cursor(), phases, 'tracking', decode))
    assert [record['value'] for _, record in rows] == [1, 2]
    assert phases['tracking_observation_sample_fetch'] >= 20
    assert phases['tracking_observation_sample_decode'] >= 20
    assert phases['_tracking_sample_rows'] == 2


def test_bad_second_row_does_not_prevent_first_row_delivery():
    import sqlite3
    conn = sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE TABLE observations (id INTEGER, body TEXT)')
        conn.executemany('INSERT INTO observations VALUES (?, ?)',
                         [(1, '{"value":1}'), (2, '{bad json')])
        cursor = conn.execute('SELECT id, body FROM observations ORDER BY id')
        records = store_call_diag.sampled_observation_rows(cursor, {}, 'tracking')
        row, record = next(records)
        assert row[0] == 1 and record == {'value': 1}
        with pytest.raises(json.JSONDecodeError):
            next(records)
    finally:
        conn.close()


def test_lane_json_seam_counts_same_decodes_with_and_without_timing(monkeypatch):
    import store_work_index
    from store_work_lanes import work_lane_rows_conn
    from test_store_latency_round3 import _CountingJson, _seed_two_lanes
    from test_work_lanes import run
    async def exercise(env):
        await _seed_two_lanes(env, extra=20)
        counting = _CountingJson()
        monkeypatch.setattr(store_work_index, 'json', counting)
        normal = await env.store.submit(lambda c: work_lane_rows_conn(c, include_done=True))
        normal_count = counting.record_parses
        counting.record_parses = 0
        phases = {}
        timed = await env.store.submit(lambda c: work_lane_rows_conn(c, include_done=True, episode_phases=phases))
        assert normal_count == counting.record_parses == 3
        assert normal == timed
        assert phases['_lane_sample_rows'] == 3
    run(exercise)


def test_tracking_json_seam_counts_same_decodes_with_and_without_timing(monkeypatch):
    from collections import defaultdict
    import work_item_tracking
    from store_work_lanes import work_lane_rows_conn
    from test_store_latency_round3 import _CountingJson, _seed_two_lanes
    from test_work_lanes import run
    async def exercise(env):
        await _seed_two_lanes(env, extra=20)
        lanes = await env.store.submit(lambda c: work_lane_rows_conn(c, include_done=True))
        counting = _CountingJson()
        monkeypatch.setattr(work_item_tracking, 'json', counting)
        def collect(conn, phases):
            causes, uncertain = defaultdict(dict), defaultdict(set)
            work_item_tracking.item_seat_conditions(conn, lanes, '2030-01-01T00:00:00Z',
                                                    causes, uncertain, None, None, phases)
            return dict(causes), dict(uncertain)
        normal = await env.store.submit(lambda c: collect(c, None))
        normal_count = counting.record_parses
        counting.record_parses = 0
        phases = {}
        timed = await env.store.submit(lambda c: collect(c, phases))
        assert normal_count == counting.record_parses == 23
        assert normal == timed
        assert phases['_tracking_sample_rows'] == 23
    run(exercise)
