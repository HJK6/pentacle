"""Cursor ledger rows leave Claude and Codex snapshots, limits and rollups unchanged."""
from __future__ import annotations

import asyncio
import json

import pytest

from test_usage_rollup import FLEET, Fx, out

S = 'spec_demo__mixed'
CURSOR_SID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
HOST = 'host-a'


def ledger(fx: Fx, *, cursor: bool) -> dict:
    fx.ident('n-fleet', FLEET, host=HOST)
    fx.seat(f'{HOST}:a', created='2026-09-01T00:00:00Z', specs=(S,))
    fx.seat(f'{HOST}:cx', created='2026-09-01T00:00:00Z', specs=(S,), provider='codex')
    fx.rec(f'{HOST}:a', {'uncached_input': 0, 'cache_read': 1_000_000, 'cache_write': 0, 'output': 0}, host=HOST)
    fx.rec(f'{HOST}:a', out(1_000), host=HOST)
    fx.rec(f'{HOST}:cx', {'input_total': 900, 'cached_input': 800, 'output': 50, 'reasoning': 5},
           native='cx-1', host=HOST, provider='codex', row=False)
    if cursor:
        fx.seat(f'{HOST}:cu', created='2026-09-01T00:00:00Z', specs=(S,), provider='cursor')
        for line in (5, 9):
            fx.rec(f'{HOST}:cu', {'input': 11224, 'output': 27, 'cache_read': 3968, 'cache_write': 0},
                   native=CURSOR_SID, host=HOST, provider='cursor', row=False)
    result = fx.run('--spec', S)
    result.pop('generated_at', None)
    return result


def test_rollup_is_identical_with_a_cursor_stream(tmp_path):
    (tmp_path / 'plain').mkdir()
    (tmp_path / 'mixed').mkdir()
    plain = ledger(Fx(tmp_path / 'plain'), cursor=False)
    mixed = ledger(Fx(tmp_path / 'mixed'), cursor=True)
    spec_plain, spec_mixed = plain['specs'][0], mixed['specs'][0]
    assert spec_mixed['claude'] == spec_plain['claude']
    assert spec_mixed['codex'] == spec_plain['codex']
    assert spec_mixed['completeness'] == spec_plain['completeness']
    assert mixed['fleet_totals'] == plain['fleet_totals']


def test_calibration_is_identical_with_a_cursor_stream(tmp_path):
    from test_usage_rollup import _method_a_ledger, entry
    results = []
    for case, cursor in (('plain', False), ('mixed', True)):
        root = tmp_path / case
        root.mkdir()
        fx = Fx(root)
        _method_a_ledger(fx)
        if cursor:
            fx.seat(f'{HOST}:cu', created='2026-09-01T00:00:00Z', provider='cursor')
            fx.rec(f'{HOST}:cu', {'input': 900_000, 'output': 900_000, 'cache_read': 0, 'cache_write': 0},
                   native=CURSOR_SID, host=HOST, provider='cursor')
            # Timed and placed like a Claude row, so only the provider keeps it out of the fit.
            fx.ident(CURSOR_SID, FLEET, host=HOST, provider='cursor')
            fx.conn.execute('INSERT INTO v2_usage_provenance VALUES (?,?,?,?,?,?)',
                            (HOST, 'cursor', CURSOR_SID, f'msg_{fx.n:06d}', '2026-09-19T02:00:00Z', 'auto'))
        fx.config(excluded=('2026-09-02T16:00:00Z',))
        results.append(entry(fx.run('--calibrate'), FLEET))
    plain, mixed = results
    assert plain['coefficient'] == 0.675, 'the control fits a figure'
    assert mixed == plain


def test_store_snapshots_of_claude_and_codex_are_unchanged_by_cursor(tmp_path):
    from store import Store
    from usage_accounting import Observation
    from store_usage import merge_observations_conn, _state_before

    def run(with_cursor):
        store = Store(':memory:'); store.start()
        try:
            def op(conn):
                with conn:
                    for sid, provider, tokens in [
                            ('h:cl', 'claude', {'uncached_input': 3, 'cache_read': 4, 'cache_write': 5, 'output': 6}),
                            ('h:cx', 'codex', {'input_total': 10, 'cached_input': 2, 'output': 3, 'reasoning': 1}),
                            *([('h:cu', 'cursor', {'input': 7, 'output': 8, 'cache_read': 9, 'cache_write': 1})] if with_cursor else [])]:
                        merge_observations_conn(conn, before=_state_before(conn, sid, 'g', provider), collection_host='h',
                                                provider=provider, reasons=set(),
                                                observations=[Observation('n-' + provider, 'k1', tokens)])
                return {r['stream_id']: (r['tokens'], r['reasons']) for r in conn.execute('SELECT * FROM v2_usage_state')}
            return asyncio.run(store.submit(op))
        finally:
            store.stop()

    plain, mixed = run(False), run(True)
    assert {k: v for k, v in mixed.items() if k != 'h:cu'} == plain
    assert json.loads(mixed['h:cu'][0]) == {'input': 7, 'output': 8, 'cache_read': 9, 'cache_write': 1}


def test_test_health_usage_is_identical_with_a_cursor_stream(tmp_path):
    """--attempt-manifest feeds only Claude and Codex records into test_health.usage."""
    from test_test_attempt_metrics import attempt, manifest
    results = []
    for case, cursor in (('plain', False), ('mixed', True)):
        root = tmp_path / case
        root.mkdir()
        fx = Fx(root)
        path = manifest(root, [attempt(root, 'a')])
        original = fx.run

        def run(*args, path=path, original=original):
            return original(*args, '--attempt-manifest', str(path))
        fx.run = run
        results.append(ledger(fx, cursor=cursor)['specs'][0]['test_health']['usage'])
    plain, mixed = results
    assert plain['unknown_records'] + plain['attributed_records'] > 0, 'the control counts Claude and Codex records'
    assert mixed == plain
