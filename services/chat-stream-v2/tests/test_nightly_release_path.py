"""Nightly uses the deployed release checks and only its standing window."""
from datetime import datetime, timedelta, timezone
import json
import subprocess
from pathlib import Path

import pytest
import nightly_journey as nj
import scheduled_admission as sa


def test_held_admission_retries_inside_same_window(tmp_path, monkeypatch):
    now = datetime(2026, 11, 15, 9, tzinfo=timezone.utc)
    window = tmp_path / 'window.json'
    window.write_text(json.dumps(dict(host='test-host', start_utc='05:30', duration_s=21600,
        valid_until='2026-11-30', held_until='2026-11-15T09:01:00Z', issued_by='test')))
    monkeypatch.setattr(sa.platform, 'node', lambda: 'test-host')
    monkeypatch.setattr(nj, 'fire_guard', lambda: 'ADMIT')
    sleeps = []
    def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += timedelta(seconds=seconds)
    assert nj.wait_for_admission(window, 'nightly-soak', now=lambda: now, sleep=sleep) == 'ADMIT'
    assert sleeps == [60]


def test_gate_wait_does_not_escape_the_existing_window(tmp_path, monkeypatch):
    now = datetime(2026, 11, 15, 10, 39, 59, tzinfo=timezone.utc)
    window = tmp_path / 'window.json'
    window.write_text(json.dumps(dict(host='test-host', start_utc='05:30', duration_s=21600,
        valid_until='2026-11-30', held_until=None, issued_by='test')))
    monkeypatch.setattr(sa.platform, 'node', lambda: 'test-host')
    monkeypatch.setattr(nj, 'fire_guard', lambda: 'BLOCKED:active_gate_or_deploy')
    def sleep(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)
    assert nj.wait_for_admission(window, 'nightly-soak', now=lambda: now, sleep=sleep) == 'BLOCKED:insufficient_remaining'
    assert now.date().isoformat() == '2026-11-15'


def test_held_window_that_never_fits_becomes_blocked(tmp_path, monkeypatch):
    window = tmp_path / 'window.json'
    window.write_text(json.dumps(dict(host='test-host', start_utc='05:30', duration_s=21600,
        valid_until='2026-11-30', held_until='2026-11-16T09:00:00Z', issued_by='test')))
    monkeypatch.setattr(sa.platform, 'node', lambda: 'test-host')
    assert sa.admit(window, 'nightly-soak', 2400, '2026-11-15T11:00:00Z') == 'BLOCKED:insufficient_remaining'


def test_missing_window_never_sleeps(tmp_path):
    assert nj.wait_for_admission(tmp_path/'absent', 'nightly-soak',
        sleep=lambda _: pytest.fail('must not wait on invalid authorization')) == 'BLOCKED:missing'


def test_wrapper_uses_deployed_checkout_and_existing_schedule():
    service = Path(__file__).resolve().parents[1]
    wrapper = (service / 'deploy/nightly-soak/run-nightly-soak.sh').read_text()
    assert 'PY=$CHECKOUT/services/chat-stream-v2/.venv/bin/python' in wrapper
    assert 'TOOLS=$CHECKOUT/services/chat-stream-v2/tools' in wrapper
    assert 'check-release' not in wrapper
    assert '--wait-within-window' in wrapper
    assert 'TOOLS_ROOT' not in wrapper and 'soak_gate.py' not in wrapper
    assert not (service / 'deploy/com.pentacle.spawn-fleet-smoke.plist').exists()

@pytest.mark.parametrize('soak_result', ['passed', 'failed', 'timeout', 'missing_bound'])
def test_soak_result_is_the_nightly_verdict(tmp_path, soak_result):
    import os
    import sys

    checkout = tmp_path / 'checkout'
    python = checkout / 'services/chat-stream-v2/.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.write_text(f'''#!{sys.executable}
import json, os, pathlib, sys
args = sys.argv[1:]
if args[0] == '-':
    os.execv(sys.executable, [sys.executable, *args])
if args[0].endswith('nightly_journey.py'):
    if args[1] == 'admit': print('ADMIT')
    sys.exit(0)
if args[0].endswith('scheduled_admission.py'):
    receipt = pathlib.Path(args[args.index('--receipt') + 1])
    scenario = os.environ['SOAK_CASE']
    if scenario != 'missing_bound':
        receipt.write_text(json.dumps({{'terminated_at_bound': scenario == 'timeout', 'elapsed_s': 12.5}}))
    if scenario != 'missing_bound':
        (receipt.parent / 'soak.xml').write_text('<testsuites><testsuite tests="2" failures="1" errors="0" skipped="0"/></testsuites>')
    sys.exit(0 if scenario == 'passed' else 1)
sys.exit(99)
''')
    python.chmod(0o755)
    config = tmp_path / 'config.zsh'
    config.write_text(f'CHECKOUT={checkout}\nMEMORY_ROOT={tmp_path}\n')
    window = tmp_path / '.pentacle/nightly-journey/window.json'
    window.parent.mkdir(parents=True)
    window.write_text(json.dumps({'start_utc': '00:00', 'duration_s': 86400}))
    launcher = Path(__file__).resolve().parents[1] / 'deploy/nightly-soak/run-nightly-soak.sh'
    run = subprocess.run(['zsh', str(launcher)], capture_output=True, text=True, timeout=30,
                         env={**os.environ, 'HOME': str(tmp_path), 'NIGHTLY_SOAK_CONFIG': str(config),
                              'SOAK_CASE': soak_result})
    assert run.returncode == (0 if soak_result == 'passed' else 1), run.stdout + run.stderr
    receipt_path, = (tmp_path / '.pentacle/soak').glob('*/evidence/receipt.json')
    record = json.loads(receipt_path.read_text())
    assert (record['result'], record['primary_error']) == {'passed': ('PASS', ''), 'timeout': ('BLOCKED', 'terminated_at_bound')}.get(
        soak_result, ('FAIL', 'soak failed'))
    assert record['soak']['result'] == ('failed' if soak_result == 'missing_bound' else soak_result)
    assert record['soak']['duration_s'] == (None if soak_result == 'missing_bound' else 12.5)
    assert record['soak']['counts'] == (None if soak_result == 'missing_bound' else
        {'tests': 2, 'failures': 1, 'errors': 0, 'skipped': 0})
