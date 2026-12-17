"""Child failures must not block parent delivery or wedge worker startup."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from satellite import Satellite
from test_usage_ac10_journeys import _journey, _now, _reply


def test_child_failures_do_not_interrupt_parent_ack_collect_or_session(tmp_path, monkeypatch):
    async def body(j):
        await j.stats()
        await j.open('v2-probe', 'gen-a')
        j.write('v2-probe', [_reply('parent', _now())])
        panes = j.panes('v2-probe')
        events, high_water, _ = j.sat._collect(panes)
        ack = await j.sat._push(j.ws, events, high_water)
        ack['usage_child'] = {'version': 1, 'token': 'a' * 32, 'activated_at': 'invalid'}
        def fail(*args, **kwargs):
            raise RuntimeError('child failure')
        with monkeypatch.context() as patch:
            patch.setattr(j.sat, '_write_child_coverage', fail)
            j.sat._apply_ack(ack, high_water)
            assert j.sat._tails['v2-probe'].offset == high_water[str(tmp_path / 'v2-probe.jsonl')]
            patch.setattr(j.sat, '_collect_child_usage', fail)
            j.sat._collect(panes)
            patch.setattr(j.sat, '_write_child_coverage', lambda *args: None)
            patch.setattr(j.sat, '_reset_child_reader', fail)
            async def stop_after_start(ws):
                raise EOFError('parent session reached')
            patch.setattr(j.sat, '_send_host_stats', stop_after_start)
            with pytest.raises(EOFError, match='parent session reached'):
                await j.sat._session(j.ws)
        assert j.sat._child_gap_seen
    _journey(tmp_path.resolve(), monkeypatch, body)


@pytest.mark.parametrize("worker", ["marker", "scan"])
def test_failed_thread_start_can_be_retried(tmp_path, monkeypatch, worker):
    import provider_accounts
    monkeypatch.setenv('HOME', str(tmp_path))
    sat = Satellite.__new__(Satellite)
    sat._child_coverage_lock = threading.Lock()
    sat._child_coverage_running = False
    sat._child_coverage_queued = None
    sat._child_coverage_last = None
    sat._child_gap_seen = False
    original = threading.Thread.start
    monkeypatch.setattr(threading.Thread, 'start', lambda self: (_ for _ in ()).throw(RuntimeError('start failed')))
    if worker == 'marker':
        with pytest.raises(RuntimeError, match='start failed'):
            sat._write_child_coverage(None, 'unknown')
        assert not sat._child_coverage_running
        monkeypatch.setattr(threading.Thread, 'start', original)
        sat._write_child_coverage(None, 'unknown')
        return
    sat._child_token = 'token'
    sat._child_pending = None
    sat._child_orphan_job = None
    sat._child_job = None
    sat._clock_within = lambda _: 0
    tail = SimpleNamespace(provider='claude', path=str(tmp_path / 'parent'), provider_session_id='native',
                           binding={'generation': 'g', 'file_digest': 'digest'}, recovery_gap=False,
                           source_pane_pid='1')
    sat._tails = {'seat': tail}
    sat.config = SimpleNamespace(host='host')
    sat._child_frontier = None
    sat._usage_fences = {'host:seat': {'session_generation': 'g', 'provider': 'claude',
                                       'source_pane_pid': '1', 'account_binding': {}}}
    sat._child_marked = set()
    sat._child_reader = SimpleNamespace(parents={})
    sat._child_not_before = 0
    monkeypatch.setattr(provider_accounts, 'transcript_allowed', lambda *args: True)
    with pytest.raises(RuntimeError, match='start failed'):
        sat._collect_child_usage()
    assert sat._child_job is None
    monkeypatch.setattr(threading.Thread, 'start', original)
    sat._write_child_coverage(None, 'unknown')
    for _ in range(100):
        if not sat._child_coverage_running:
            break
        import time; time.sleep(.01)
    assert not sat._child_coverage_running
