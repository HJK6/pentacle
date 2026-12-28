"""Nightly uses the deployed release checks and only its standing window."""
from datetime import datetime, timedelta, timezone
import hashlib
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
    assert 'PY=$VENV/bin/python' in wrapper and '.venv' not in wrapper
    assert 'TOOLS=$CHECKOUT/services/chat-stream-v2/tools' in wrapper
    assert 'check-release' not in wrapper
    assert '--wait-within-window' in wrapper
    assert 'TOOLS_ROOT' not in wrapper and 'soak_gate.py' not in wrapper
    assert not (service / 'deploy/com.pentacle.spawn-fleet-smoke.plist').exists()


def test_early_soak_exit_has_no_scratch_to_clean(tmp_path):
    config = tmp_path / 'config.zsh'
    config.write_text('rm() { print -r -- "cleanup: $*" }\nreturn 1\n')
    launcher = Path(__file__).resolve().parents[1] / 'deploy/nightly-soak/run-nightly-soak.sh'
    run = subprocess.run(['zsh', '-f', str(launcher)], cwd=tmp_path, capture_output=True,
                         text=True, timeout=5, env={'NIGHTLY_SOAK_CONFIG': str(config),
                                                   'WORK': 'caller-work', 'HOME': str(tmp_path)})
    assert run.returncode == 70
    assert 'cleanup:' not in run.stdout


def run_soak(tmp_path, soak_result, real_venv=True):
    import os
    import sys

    checkout = tmp_path / 'checkout'
    requirements = checkout / 'services/chat-stream-v2/requirements.txt'
    requirements.parent.mkdir(parents=True)
    requirements.write_text('fixture\n')
    venv = tmp_path / '.pentacle/nightly-soak/venv'
    (venv / 'bin').mkdir(parents=True)
    (venv / ('pyvenv.cfg' if real_venv else 'not-a-venv')).write_text('')
    stamp = hashlib.sha256(requirements.read_bytes()).hexdigest() if real_venv else 'stale'
    (venv / '.requirements.sha256').write_text(stamp + '\n')
    python = venv / 'bin/python'
    python.write_text(f'''#!{sys.executable}
import json, os, pathlib, sys
args = sys.argv[1:]
if args[0] == '-':
    os.execv(sys.executable, [sys.executable, *args])
if args[0].endswith('nightly_journey.py'):
    if args[1] == 'admit':
        print('ADMIT')
    else:
        with pathlib.Path(os.environ['HOME'], 'reports.jsonl').open('a') as output:
            print(json.dumps(args[1:]), file=output)
    sys.exit(0)
if args[0].endswith('scheduled_admission.py'):
    pathlib.Path(os.environ['HOME'], 'soak-cwd').write_text(os.getcwd())
    pathlib.Path(os.environ['HOME'], 'soak-settings').write_text(' '.join(
        sorted(name for name in os.environ if name.startswith(('PENTACLE_', 'AGENT_ORCH_')))))
    receipt = pathlib.Path(args[args.index('--receipt') + 1])
    scenario = os.environ['SOAK_CASE']
    if scenario != 'missing_bound':
        receipt.write_text(json.dumps({{'terminated_at_bound': scenario == 'timeout', 'elapsed_s': 12.5}}))
    if scenario != 'missing_bound':
        failed = int(scenario == 'failed')
        errors = 2 if scenario == 'setup_error' else 0
        (receipt.parent / 'soak.xml').write_text(
            f'<testsuites><testsuite tests="2" failures="{{failed}}" errors="{{errors}}" skipped="0"/></testsuites>')
    sys.exit(0 if scenario == 'passed' else 1)
sys.exit(99)
''')
    python.chmod(0o755)
    git = tmp_path / '.local/bin/git'
    git.parent.mkdir(parents=True)
    git.write_text('#!/bin/sh\necho "$@" >> "$HOME/git.log"\n'
                   'case "$3" in rev-parse) echo serving-sha;; remote) echo fixture-origin;; esac\n'
                   '[ "$1" = clone ] && mkdir -p "$4/services/chat-stream-v2"\n'
                   '[ "$3" = checkout ] && [ "$SOAK_CASE" = checkout_failed ] && exit 1\nexit 0\n')
    git.chmod(0o755)
    config = tmp_path / 'config.zsh'
    config.write_text(f'CHECKOUT={checkout}\nMEMORY_ROOT={tmp_path}\nexport PENTACLE_FROM_CONFIG=1\n')
    window = tmp_path / '.pentacle/nightly-journey/window.json'
    window.parent.mkdir(parents=True)
    window.write_text(json.dumps({'start_utc': '00:00', 'duration_s': 86400}))
    launcher = Path(__file__).resolve().parents[1] / 'deploy/nightly-soak/run-nightly-soak.sh'
    run = subprocess.run(['zsh', str(launcher)], capture_output=True, text=True, timeout=30,
                         env={**os.environ, 'HOME': str(tmp_path), 'NIGHTLY_SOAK_CONFIG': str(config),
                              'SOAK_CASE': soak_result, 'BASE_PYTHON': '/usr/bin/false'})
    return run


@pytest.mark.parametrize('soak_result', ['passed', 'failed', 'timeout', 'missing_bound', 'setup_error'])
def test_soak_result_is_the_nightly_verdict(tmp_path, soak_result):
    run = run_soak(tmp_path, soak_result)
    assert run.returncode == (0 if soak_result == 'passed' else 1), run.stdout + run.stderr
    receipt_path, = (tmp_path / '.pentacle/soak').glob('*/evidence/receipt.json')
    record = json.loads(receipt_path.read_text())
    no_verdict = soak_result in ('missing_bound', 'setup_error')
    expected = {'passed': ('PASS', ''), 'timeout': ('BLOCKED', 'terminated_at_bound')}
    assert (record['result'], record['primary_error']) == expected.get(
        soak_result, ('BLOCKED', 'no soak verdict') if no_verdict else ('FAIL', 'soak failed'))
    assert record['soak']['result'] == ('no_verdict' if no_verdict else soak_result)
    assert record['soak']['duration_s'] == (None if soak_result == 'missing_bound' else 12.5)
    assert record['soak']['counts'] == (None if soak_result == 'missing_bound' else
        {'tests': 2, 'failures': int(soak_result == 'failed'),
         'errors': 2 if soak_result == 'setup_error' else 0, 'skipped': 0})
    assert (tmp_path / 'reports.jsonl').read_text().count('\n') == 1
    assert run.stdout.count('nightly-soak end ') == 1


def test_soak_runs_from_a_clone_at_the_serving_head(tmp_path):
    run = run_soak(tmp_path, 'passed')
    assert run.returncode == 0, run.stdout + run.stderr
    log = (tmp_path / 'git.log').read_text().splitlines()
    assert f"-C {tmp_path / 'checkout'} rev-parse HEAD" in log
    clone = next(line.split()[-1] for line in log if line.startswith('clone --quiet fixture-origin '))
    assert f'-C {clone} checkout --quiet --detach serving-sha' in log
    assert Path((tmp_path / 'soak-cwd').read_text()) == Path(clone).resolve() / 'services/chat-stream-v2'
    assert not Path(clone).exists()


def test_soak_keeps_only_the_settings_of_its_own_config(tmp_path, monkeypatch):
    # tmux on an installed host carries the live daemon's settings into every new shell.
    monkeypatch.setenv('PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE', 'on')
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'live:seat')
    run = run_soak(tmp_path, 'passed')
    assert run.returncode == 0, run.stdout + run.stderr
    assert (tmp_path / 'soak-settings').read_text() == 'PENTACLE_FROM_CONFIG'


def test_soak_refuses_a_job_venv_that_is_not_a_venv(tmp_path):
    run = run_soak(tmp_path, 'passed', real_venv=False)
    venv = tmp_path / '.pentacle/nightly-soak/venv'
    assert run.returncode == 70, run.stdout + run.stderr
    assert sorted(p.name for p in venv.iterdir()) == ['.requirements.sha256', 'bin', 'not-a-venv']
    assert not (tmp_path / 'soak-cwd').exists()



def test_admitted_checkout_failure_reports_one_outcome(tmp_path):
    run = run_soak(tmp_path, 'checkout_failed')
    assert run.returncode == 70
    [report] = (tmp_path / 'reports.jsonl').read_text().splitlines()
    args = json.loads(report)
    assert args[args.index('--result') + 1] == 'BLOCKED'
    assert args[args.index('--primary-error') + 1] == 'no soak verdict'
    assert run.stdout.count('nightly-soak end ') == 1
    assert not (tmp_path / 'soak-cwd').exists()


def test_owned_soak_socket_shutdown_failure_retains_recovery_root(tmp_path, monkeypatch):
    import socket
    import sys

    root = tmp_path / 'owned'
    root.mkdir()
    monkeypatch.chdir(root)
    path = root / 'owned.sock'
    marker = root / 'recover'
    marker.write_text('retained')
    monkeypatch.setattr(sa.tempfile, 'mkdtemp', lambda **_: str(root))
    monkeypatch.setattr(sa, 'bounded', lambda *_: 0)
    monkeypatch.setattr(sys, 'argv', ['scheduled_admission', '--envelope-s', '1', '--receipt',
                                     str(tmp_path / 'receipt'), '--soak-sockets', '--', 'fake'])
    for name in ('PENTACLE_SOAK_SOCKET_ROOT', 'PENTACLE_TMUX_BELT', 'TMUX_TMPDIR',
                 'PENTACLE_FORCE_LIVE_DAEMON', 'TMUX'):
        # main() writes directly to os.environ. Record even initially absent keys.
        monkeypatch.setenv(name, '')
        monkeypatch.delenv(name)
    attempted = []

    def fail(argv, **_):
        attempted.append(argv)
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(sa.subprocess, 'run', fail)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path.name)
        with pytest.raises(SystemExit) as failure:
            sa.main()
        assert failure.value.code == 70
        assert attempted == [['tmux', '-N', '-S', str(path), 'kill-server']]
        assert path.is_socket() and marker.read_text() == 'retained'
