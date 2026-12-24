"""Plain release journeys against Git and owned command fixtures, never launchd."""
import ast
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
PREFIX = "PENTACLE_RELEASE_"
SHA_UNAVAILABLE = "e" * 40


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True, stderr=subprocess.PIPE).strip()


def commit(path, name, value):
    file = path / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(value)
    git(path, "add", name)
    git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", value)
    return git(path, "rev-parse", "HEAD")


def executable(path, body):
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o700)


# Fake agent-orch: `windows` in the fixture state picks the restart-windows reply.
AGENT_ORCH = '''
data.setdefault('orch', []).append(sys.argv[1:])
state.write_text(json.dumps(data))
if '--record-override' in sys.argv:
    records = os.environ.get('PENTACLE_RELEASE_RECORD_DIR')
    data['record_before_fact'] = bool(records) and any(pathlib.Path(records).glob('*.json'))
    state.write_text(json.dumps(data))
    fact = data.get('fact', 'ok')
    if fact == 'starting':
        fact = 'sink' if sum('--record-override' in call for call in data['orch']) < 3 else 'ok'
    if fact == 'interrupt':
        # Ctrl-C reaches the release script (restart_windows.py's parent) mid-fact.
        import signal
        script = int(subprocess.check_output(['/bin/ps', '-o', 'ppid=', '-p', str(os.getppid())]).strip())
        data['interrupted'] = subprocess.check_output(['/bin/ps', '-o', 'command=', '-p', str(script)], text=True)
        state.write_text(json.dumps(data))
        os.kill(script, signal.SIGINT)
        fact = 'ok'
    if fact == 'ok':
        print(json.dumps({'type': 'restart.override_fact.ok', 'notification_id': 'nid-1'}))
        sys.exit(0)
    print(json.dumps({'type': 'restart.override_fact.error', 'error_code': {
        'sink': 'restart_override_sink_unavailable', 'unsupported': 'unsupported_in_v2'}[fact]}))
    sys.exit({'sink': 1, 'unsupported': 4}[fact])
assert sys.argv[1:] == ['restart-windows', '--json', '--timeout', '10'], sys.argv
mode = data.get('windows', 'clear')
reads = sum(call[0] == 'restart-windows' for call in data['orch'])
if mode == 'busy_then_clear' and reads > 2:
    mode = 'clear'
live = {'resource': 'readback:restart', 'owner_stream': 'fixture:desk', 'reason': 'preflight readback',
        'expires_at': '2099-01-01T00:00:00Z'}
owned = {'host': 'host-a', 'held_until': 1797248425.5, 'reason': 'owned hold', 'provider': None}
ok = 'restart.windows.ok'
replies = {
    'owned': (3, {'type': ok, 'live': 1, 'read_at': 1.5, 'admission': [owned], 'holds': [], 'screen': [],
                  'counts': {'admission': 1, 'holds': 0, 'screen': 0}}),
    'owned_plus_lease': (3, {'type': ok, 'live': 2, 'read_at': 1.5, 'admission': [owned], 'holds': [live], 'screen': [],
                             'counts': {'admission': 1, 'holds': 1, 'screen': 0}}),
    'owned_plus_screen': (3, {'type': ok, 'live': 2, 'read_at': 1.5, 'admission': [owned], 'holds': [],
                              'screen': [{'host': 'host-a', 'holder_stream_id': 'fixture:desk', 'expires_at': '2099-01-01T00:00:00Z'}],
                              'counts': {'admission': 1, 'holds': 0, 'screen': 1}}),
    'other_row': (3, {'type': ok, 'live': 1, 'read_at': 1.5, 'admission': [dict(owned, host='host-b')], 'holds': [],
                      'screen': [], 'counts': {'admission': 1, 'holds': 0, 'screen': 0}}),
    'changed_row': (3, {'type': ok, 'live': 1, 'read_at': 1.5, 'admission': [dict(owned, held_until=1797248999.5)], 'holds': [],
                        'screen': [], 'counts': {'admission': 1, 'holds': 0, 'screen': 0}}),
    'two_rows': (3, {'type': ok, 'live': 2, 'read_at': 1.5, 'admission': [owned, dict(owned, host='host-b')], 'holds': [],
                     'screen': [], 'counts': {'admission': 2, 'holds': 0, 'screen': 0}}),
    'clear': (0, {'type': 'restart.windows.ok', 'live': 0, 'read_at': 1.5, 'admission': [], 'holds': [], 'screen': [],
                  'counts': {'admission': 0, 'holds': 0, 'screen': 0}}),
    'live': (3, {'type': 'restart.windows.ok', 'live': 1, 'read_at': 1.5, 'admission': [], 'holds': [live], 'screen': [],
                 'counts': {'admission': 0, 'holds': 1, 'screen': 0}}),
    'unsupported': (4, {'type': 'restart.windows.error', 'error_code': 'unsupported_in_v2'}),
    'busy': (75, {'type': 'restart.windows.error', 'error_code': 'restart_windows_busy'}),
    'busy_then_clear': (75, {'type': 'restart.windows.error', 'error_code': 'restart_windows_busy'}),
    'unreachable': (69, {'type': 'restart.windows.error', 'error_code': 'daemon_unreachable'}),
    'auth': (66, {'type': 'restart.windows.error', 'error_code': 'auth_failed'}),
}
code, reply = replies[mode]
print(json.dumps(reply))
sys.exit(code)
'''


@pytest.fixture
def rig(tmp_path):
    origin, src, rt = (tmp_path / x for x in ("origin.git", "source", "runtime checkout"))
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(origin))
    git(origin, "config", "maintenance.auto", "false")
    git(tmp_path, "init", "--initial-branch=main", str(src))
    requirements = "services/chat-stream-v2/requirements.txt"
    service = DEPLOY.parent
    tree = ast.parse((service / "provider_cli_artifact.py").read_text())
    identity = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "code_identity")
    names = ast.literal_eval(next(n.value for n in identity.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "files" for t in n.targets)))
    for name in names:
        dst = src / "services/chat-stream-v2" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((service / name).read_bytes())
    shared = src / "services/_shared/provider_cli_release.py"
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_bytes((service.parent / "_shared/provider_cli_release.py").read_bytes())
    for name in ("spawn_defaults.json", "spawn_profiles.py", ".gitignore"):  # the settings a runtime checkout serves
        (shared.parent / name).write_bytes((service.parent / "_shared" / name).read_bytes())
    git(src, "add", "services")
    root = commit(src, requirements, "requirements")
    prior = commit(src, "version", "prior")
    target = commit(src, "version", "target")
    changed_requirements = commit(src, requirements, "changed")
    git(src, "checkout", "-q", "--detach", target)
    helper_change = commit(src, "services/chat-stream-v2/" + names[0], "helper change")
    git(src, "branch", "helper-change", helper_change)
    git(src, "checkout", "-q", "-b", "other", root)
    diverged = commit(src, "version", "diverged")
    git(src, "push", str(origin), "main", "other", "helper-change")
    git(tmp_path, "clone", str(origin), str(rt))
    git(rt, "checkout", "--detach", prior)
    only_local = commit(rt, "version", "not published")
    git(rt, "checkout", "--detach", prior)

    bins = tmp_path / "bin"
    bins.mkdir()
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"pid": 100, "serving": prior, "mode": "normal", "restarts": []}))
    log = tmp_path / "daemon.log"
    log.write_text("")
    clock = tmp_path / "clock"
    clock.write_text("1000")
    common = (
        "import json, os, pathlib, subprocess, sys\n"
        "state = pathlib.Path(os.environ['FIXTURE_STATE'])\n"
        "data = json.loads(state.read_text())\n"
    )
    executable(bins / "launchctl", common + '''
domain = 'gui/' + str(os.getuid())
label = domain + '/demo.daemon'
if sys.argv[1] == 'print':
    assert sys.argv[2:] == [label]
    if data.get('stop_delay', 0):
        data['stop_delay'] -= 1
        if not data['stop_delay']:
            data['loaded'] = False
        state.write_text(json.dumps(data))
    if not data.get('loaded', True):
        print('Bad request.\\nCould not find service "demo.daemon" in fixture domain', file=sys.stderr)
        sys.exit(113)
    if data['pid']:
        print('  pid =', data['pid'])
    print('  stdout path =', os.environ['FIXTURE_LOG'])
    print('  inherited environment = {', '    ' + os.environ.get('FIXTURE_INHERITED_ENV', 'SSH_AUTH_SOCK => /private/agent'), '  }',
          '  default environment = {', '    PATH => /usr/bin:/bin', '  }', sep='\\n')
    if 'job_env' in data or 'FIXTURE_JOB_ENV' in os.environ:
        env = data.get('job_env', os.environ.get('FIXTURE_JOB_ENV', ''))
        print('  environment = {', *['    ' + line for line in env.splitlines()], '  }', sep='\\n')
    sys.exit(0)
data.setdefault('calls', []).append(sys.argv[1:])
if 'FIXTURE_LOCK_RECORDS' in os.environ:
    os.chmod(os.environ['FIXTURE_LOCK_RECORDS'], 0o500)
if sys.argv[1] == 'bootout':
    assert sys.argv[2:] == [label] and data.get('loaded', True)
    # linger: the old process outlives bootout; stays_loaded: bootout fails and the job stays loaded.
    data['loaded'] = data['mode'] in ('stays_loaded', 'delayed_label')
    if data['mode'] == 'delayed_label':
        data['stop_delay'] = 2
    candidate_lingers = 'FIXTURE_CANDIDATE_LINGER' in os.environ and data['restarts']
    if data['mode'] != 'linger' and not candidate_lingers:
        data['pid'] = None
    starts = False
elif sys.argv[1] == 'bootstrap':
    assert sys.argv[2:] == [domain, os.environ['HOME'] + '/Library/LaunchAgents/demo.daemon.plist']
    # bootstrap_failure: the first bootstrap fails and loads nothing.
    starts = not (data['mode'] == 'bootstrap_failure' and [c[0] for c in data['calls']].count('bootstrap') == 1)
    data['loaded'] = starts
else:
    assert sys.argv[1:] == ['kickstart', '-k', label]
    starts = data.get('loaded', True)
if starts:
    sha = subprocess.check_output(
        ['git', '-C', os.environ['PENTACLE_RELEASE_RUNTIME_CHECKOUT'], 'rev-parse', 'HEAD'],
        text=True,
    ).strip()
    data['restarts'].append(sha)
    if 'FIXTURE_TRACK_PLIST' in os.environ:
        import hashlib, plistlib, stat
        plist = pathlib.Path(os.environ['FIXTURE_TRACK_PLIST'])
        payload = plist.read_bytes()
        env = plistlib.loads(payload)['EnvironmentVariables']
        if sys.argv[1] == 'bootstrap':
            data['job_env'] = '\\n'.join(f'{key} => {value}' for key, value in env.items())
        data.setdefault('launch_configs', []).append({
            'sha': sha, 'environment': data.get('job_env'),
            'digest': hashlib.sha256(payload).hexdigest(), 'mode': stat.S_IMODE(plist.stat().st_mode),
        })
    if 'FIXTURE_POLICY' in os.environ:
        policy = pathlib.Path(os.environ['FIXTURE_POLICY'])
        data.setdefault('policies', []).append(policy.read_text())
    data['pid'] = 100 + len(data['restarts'])
    if data['mode'] == 'failure' or (data['mode'] == 'putback' and len(data['restarts']) == 1):
        data['serving'] = 'wrong-sha'
    else:
        data['serving'] = sha
    pathlib.Path(os.environ['FIXTURE_LOG']).write_text('generation=' + json.dumps({'pid': data['pid'], 'start': 'Fri Nov 27 08:00:00 2026', 'boot_uuid': '12345678-1234-4234-8234-123456789abc'}, separators=(',', ':')) + ' chat_streamd_v2 listening on fixture\\n')
state.write_text(json.dumps(data))
sys.exit(0 if starts or (sys.argv[1] == 'bootout' and not data['loaded']) else 5)
''')
    executable(bins / "ps", common + '''
assert sys.argv[1] == '-p'
sys.exit(0 if data['pid'] == int(sys.argv[2]) else 1)
''')
    probe = bins / "probe wrapper"
    executable(probe, common + '''
if sys.argv[1] == '-c':
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
assert pathlib.Path(sys.argv[1]).is_file(), sys.argv[1]
if pathlib.Path(sys.argv[1]).name == 'restart_probe.py':
    if sys.argv[2] == 'run': pathlib.Path(sys.argv[5]).write_text('probe evidence\\n')
    if sys.argv[2] == 'verify' and 'FIXTURE_VERIFY_COUNTS' in os.environ:
        count_file = pathlib.Path(os.environ['FIXTURE_VERIFY_COUNTS'])
        calls = int(count_file.read_text()) + 1
        count_file.write_text(str(calls))
        duplicate = bool(os.environ.get('FIXTURE_DUPLICATE'))
        events = 1 if duplicate else int(calls > 2)
        print(f'1 ok:delivered - delivery_rows={2 if duplicate else 1} target_events={events}')
        sys.exit(int(duplicate or events == 0))
    if sys.argv[2] == 'verify' and os.environ.get('FIXTURE_PROBE_FAIL') == '1':
        print('1 ok:delivered - delivery_rows=2 target_events=1 <-- CHECK')
        sys.exit(1)
    sys.exit(0)
if pathlib.Path(sys.argv[1]).name == 'preimage_clone_pair.py':
    assert data['pid'] is None and not data.get('loaded', True), 'clone while the daemon runs'
    data.setdefault('calls', []).append(['clone', sys.argv[2]])
    data['clone_db'] = sys.argv[3:]
    if 'FIXTURE_HELPER_PARENT' in os.environ:
        pid = os.environ['FIXTURE_HELPER_PARENT']
        held = subprocess.run(['/usr/sbin/lsof', '-t', '-a', '-p', pid, '--', sys.argv[3]],
                              capture_output=True, text=True, timeout=5)
        data['helper_db_readback'] = [int(pid), held.returncode, held.stdout, held.stderr]
    state.write_text(json.dumps(data))
    if 'FIXTURE_HELPER_PARENT' in os.environ:
        assert held.returncode == 1 and held.stdout == held.stderr == ''
    if 'FIXTURE_CLONE_SLEEP' in os.environ:
        import time
        time.sleep(float(os.environ['FIXTURE_CLONE_SLEEP']))
        data = json.loads(state.read_text())
        data['calls'].append(['clone_done'])
        state.write_text(json.dumps(data))
    if 'FIXTURE_CLONE_FAIL' in os.environ:
        sys.exit('STOP: sessions.db-journal present')
    if 'FIXTURE_DRIFT_PLIST' in os.environ:
        pathlib.Path(os.environ['FIXTURE_TRACK_PLIST']).write_text('changed outside this release')
    pathlib.Path(sys.argv[2]).mkdir()
    print(json.dumps({'dest': sys.argv[2], 'files': [{'name': 'sessions.db', 'bytes': 4096}]}))
    sys.exit(0)
if pathlib.Path(sys.argv[1]).name in ('helper_release.py', 'restart_windows.py'):
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
if pathlib.Path(sys.argv[1]).name == 'release_launchd.py':
    if 'FIXTURE_FAST_STOP' not in os.environ:
        os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
    import itertools
    script = pathlib.Path(sys.argv[1])
    sys.path.insert(0, str(script.parent))
    import release_launchd
    ticks = itertools.count()
    release_launchd.monotonic = lambda: next(ticks)
    release_launchd.sleep = lambda _: None
    sys.argv = sys.argv[1:]
    release_launchd.main()
    sys.exit(0)
if pathlib.Path(sys.argv[1]).name == 'event_push_pin.py':
    # The real pin tool on the isolated store; each peer follows the staged pin, and only the canary is faked.
    data.setdefault('pin_calls', []).append({'argv': sys.argv[2:], 'serving': data['serving'],
                                             'machines': os.environ.get('PENTACLE_MACHINES_FILE')})
    state.write_text(json.dumps(data))
    if 'FIXTURE_PIN_INTERRUPT' in os.environ:  # Ctrl-C reaches the release script and the pin tool together
        import signal
        os.kill(os.getppid(), signal.SIGINT)
        sys.exit(130)
    if 'FIXTURE_PIN_RESULT' in os.environ:  # a fixed tool result, to exercise the release's strict parse
        print(os.environ['FIXTURE_PIN_RESULT'])
        sys.exit(int(os.environ['FIXTURE_PIN_RC']))
    service = pathlib.Path(sys.argv[1]).resolve().parents[1]
    sys.path[:0] = [str(service), str(service.parent)]
    import importlib.util, time
    spec = importlib.util.spec_from_file_location('event_push_pin', sys.argv[1])
    pin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pin)
    pin.SATELLITE_READBACK_DEADLINE_SECONDS = float(os.environ.get('FIXTURE_PIN_DEADLINE', '5'))
    pin.SATELLITE_READBACK_INTERVAL_SECONDS = 0.05
    def follow(write):
        async def written(store, *args):
            result = await write(store, *args)
            sha = await store.get('event_push.target_sha')
            for host in os.environ.get('FIXTURE_PIN_FOLLOWERS', '').split(','):
                if host:
                    now = time.time()
                    await store.put('event_push.runtime.' + host, json.dumps({
                        'sha': sha, 'incarnation': 'boot-' + sha[:7], 'admitted': True, 'observed_at': 'fixture',
                        'observed_at_epoch': now, 'useful_events': 1, 'useful_observed_at_epoch': now,
                        'recovery_pending': 0, 'recovery_gaps': []}))
            return result
        return written
    pin.Store.stage_event_push_target_sha = follow(pin.Store.stage_event_push_target_sha)
    pin.Store.rollback_event_push_target_sha = follow(pin.Store.rollback_event_push_target_sha)
    if 'FIXTURE_PIN_DRIFT' in os.environ:  # the real drift check against what the runtime checkout itself resolves
        runtime = pathlib.Path(os.environ['PENTACLE_RELEASE_RUNTIME_CHECKOUT']) / 'services/_shared/spawn_profiles.py'
        rspec = importlib.util.spec_from_file_location('runtime_profiles', runtime)
        rmod = importlib.util.module_from_spec(rspec)
        sys.modules['runtime_profiles'] = rmod
        rspec.loader.exec_module(rmod)
        live = rmod.resolve_test_profile()
        from tools import spawn_fleet_smoke
        class Reached(Exception):
            pass
        def canary(command, **kwargs):
            snapshot = json.loads(pathlib.Path(command[command.index('--test-profile-snapshot') + 1]).read_text())
            def rpc(payload, expected):
                if payload['type'] == 'spawn_catalog_get':
                    return {'type': 'spawn_catalog_get.ok', 'catalog_version': 'fixture', 'test_prompt_profile': live}
                raise Reached('reached spawn')
            try:
                spawn_fleet_smoke.run_cell(command[3], 'codex', 'promptless', rpc=rpc, wait_ready=None,
                    wait_event=None, verify_teardown=None, test_profile_snapshot=snapshot)
            except Exception as exc:
                failure = str(exc)
            ok = 'reached spawn' in failure
            return subprocess.CompletedProcess(command, 0 if ok else 1, json.dumps(
                {'ok': ok, 'status': 'PASS' if ok else 'FAIL', 'failures': [] if ok else [failure], 'untested': []}), failure)
        pin.subprocess.run = canary
        sys.exit(pin.main(sys.argv[2:]))
    quota = [{'class': 'untested', 'reason': 'quota_exhausted'}] if 'FIXTURE_PIN_QUOTA' in os.environ else []
    pin.subprocess.run = lambda command, **kwargs: subprocess.CompletedProcess(command, 2 if quota else 0, json.dumps(
        {'ok': not quota, 'status': 'UNTESTED' if quota else 'PASS', 'failures': [], 'untested': quota}), '')
    sys.exit(pin.main(sys.argv[2:]))
assert pathlib.Path(sys.argv[1]).name == 'welcome_probe.py'
assert sys.argv[2] == 'ws://127.0.0.1:12345'
print(data['serving'])
''')
    executable(bins / "date", '''
import os, pathlib, sys
p = pathlib.Path(os.environ['FIXTURE_CLOCK'])
n = int(p.read_text())
p.write_text(str(n + 31))
print(n if sys.argv[1] == '+%s' else '00:00:00')
''')
    executable(bins / "sleep", "pass\n")
    executable(bins / "agent-orch", common + AGENT_ORCH)
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "PATH": str(bins) + os.pathsep + os.environ["PATH"],
           "FIXTURE_STATE": str(state), "FIXTURE_CLOCK": str(clock), "FIXTURE_LOG": str(log),
           PREFIX + "RUNTIME_CHECKOUT": str(rt), PREFIX + "LAUNCHD_LABEL": "demo.daemon",
           PREFIX + "RUNTIME_PYTHON": str(probe), PREFIX + "DAEMON_URL": "ws://127.0.0.1:12345",
           PREFIX + "AGENT_ORCH": str(bins / "agent-orch"), "AGENT_ORCH_STREAM_ID": "fixture:deployer"}
    for setting in ("PUTBACK_WORK", "RECORD_DIR", "PROBE_TARGET", "PREIMAGE_DIR", "CANDIDATE_PLIST"):
        env.pop(PREFIX + setting, None)
    return env, rt, state, {"prior": prior, "target": target, "diverged": diverged,
                            "changed_requirements": changed_requirements, "only_local": only_local, "helper_change": helper_change}


def invoke(env, *args):
    return subprocess.run([str(DEPLOY / "plain_release.sh"), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def clean_prior(rt, state, prior):
    assert git(rt, "rev-parse", "HEAD") == prior
    assert not json.loads(state.read_text())["restarts"]


def change(state, **kwargs):
    state.write_text(json.dumps({**json.loads(state.read_text()), **kwargs}))


@pytest.mark.parametrize("setting", ["RUNTIME_CHECKOUT", "LAUNCHD_LABEL", "RUNTIME_PYTHON", "DAEMON_URL"])
def test_missing_configuration_refuses_before_any_change(rig, setting):
    env, rt, state, shas = rig
    del env[PREFIX + setting]
    result = invoke(env, shas["target"])
    assert result.returncode == 2 and "set PENTACLE_RELEASE_" in result.stdout
    clean_prior(rt, state, shas["prior"])


@pytest.mark.parametrize(("case", "reason"), [
    ("unreadable", "runtime checkout unreadable"), ("dirty", "checkout is not clean"),
    ("prior", "different full sha"), ("absent", "target not in origin"),
    ("only_local", "not contained in an origin ref"), ("diverged", "not an ancestor"),
    ("changed_requirements", "requirements changed"),
    ("wrong_serving", "not serving the checked-out commit"), ("fetch", "fetch failed"),
])
def test_refusals_do_not_check_out_or_restart(rig, case, reason):
    env, rt, state, shas = rig
    target = shas.get(case, SHA_UNAVAILABLE if case == "absent" else shas["target"])
    if case == "unreadable":
        env[PREFIX + "RUNTIME_CHECKOUT"] = str(rt / "missing")
    elif case == "dirty":
        (rt / "version").write_text("unsaved")
    elif case == "wrong_serving":
        change(state, serving=target)
    elif case == "fetch":
        git(rt, "remote", "set-url", "origin", str(rt / "missing.git"))
    result = invoke(env, target)
    assert result.returncode == 2, result
    assert "REFUSED" in result.stdout and reason in result.stdout, result
    clean_prior(rt, state, shas["prior"])


def test_plain_dry_run_then_release(rig):
    env, rt, state, shas = rig
    dry = invoke(env, shas["target"], "--dry-run")
    assert dry.returncode == 0 and "DRY RUN" in dry.stdout, dry
    clean_prior(rt, state, shas["prior"])
    release = invoke(env, shas["target"])
    assert release.returncode == 0 and "RELEASED" in release.stdout, release
    assert git(rt, "rev-parse", "HEAD") == shas["target"]
    observed = json.loads(state.read_text())
    assert observed["restarts"] == [shas["target"]]
    assert observed["pid"] == 101 and observed["serving"] == shas["target"]


@pytest.mark.parametrize(("loaded", "mode", "code", "outcome"), [
    (True, "normal", 0, "PUT BACK"), (False, "normal", 0, "PUT BACK"), (False, "failure", 5, "NEEDS A HUMAN"),
])
def test_no_running_pid_puts_back_the_named_commit(rig, loaded, mode, code, outcome):
    env, rt, state, shas = rig
    git(rt, "checkout", "-q", "--detach", shas["target"])
    change(state, pid=None, serving=None, loaded=loaded, mode=mode)
    dry = invoke(env, shas["prior"], "--dry-run")
    assert dry.returncode == 0 and "DRY RUN" in dry.stdout, dry
    assert git(rt, "rev-parse", "HEAD") == shas["target"] and "calls" not in json.loads(state.read_text())
    result = invoke(env, shas["prior"])
    assert result.returncode == code and outcome in result.stdout, result
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"][0][0] == ("kickstart" if loaded else "bootstrap")
    assert observed["restarts"] == [shas["prior"]] and (observed["serving"] == shas["prior"]) == (code == 0)


@pytest.mark.parametrize(("case", "reason"), [
    ("absent", "target not in the runtime checkout"), ("forward", "start the daemon, then release"),
    ("changed_requirements", "requirements changed"), ("helper", "not serving the checked-out commit"),
])
def test_no_running_pid_refusals_do_not_check_out_or_start(rig, tmp_path, case, reason):
    env, rt, state, shas = rig
    target = {"absent": SHA_UNAVAILABLE, "forward": shas["target"]}.get(case, shas["prior"])
    if case == "changed_requirements":
        git(rt, "checkout", "-q", "--detach", shas["changed_requirements"])
    elif case == "helper":
        # The helper wrapper never takes the put-back branch.
        git(rt, "checkout", "-q", "--detach", shas["target"])
        env[PREFIX + "PUTBACK_WORK"] = str(tmp_path / "work")
    head = git(rt, "rev-parse", "HEAD")
    change(state, pid=None, serving=None)
    result = invoke(env, target)
    assert result.returncode == 2 and "REFUSED" in result.stdout and reason in result.stdout, result
    assert git(rt, "rev-parse", "HEAD") == head
    observed = json.loads(state.read_text())
    assert "calls" not in observed and not observed["restarts"]


@pytest.mark.parametrize(("mode", "code", "outcome"), [
    ("putback", 4, "PRIOR RESTORED"), ("failure", 5, "NEEDS A HUMAN"),
])
def test_plain_putback_and_failed_putback(rig, mode, code, outcome):
    env, rt, state, shas = rig
    change(state, mode=mode)
    result = invoke(env, shas["target"])
    assert result.returncode == code and outcome in result.stdout, result
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["restarts"] == [shas["target"], shas["prior"]]
    assert observed["pid"] == 102
    assert (observed["serving"] == shas["prior"]) == (code == 4)


def test_putback_restores_policy_bytes_and_mode_before_prior_restart(rig, tmp_path):
    from deploy import helper_release as helper

    env, rt, state, shas = rig
    policy = tmp_path / "account policy"
    before, after = b'{"executors": {}}\n', b'{"executors":{"demo":{"script":"candidate"}}}\n'
    policy.write_bytes(after)
    policy.chmod(0o640)
    work = tmp_path / "recovery state"
    work.mkdir()
    (work / "policy.before").write_bytes(before)
    helper.save(work, {"policy": {"path": str(policy), "sha256": helper.digest(before),
                                 "written_sha256": helper.digest(after), "mode": 0o600}})
    env[PREFIX + "PUTBACK_WORK"] = str(work)
    env["FIXTURE_POLICY"] = str(policy)
    change(state, mode="putback")

    result = invoke(env, shas["target"])
    assert result.returncode == 4, result
    assert policy.read_bytes() == before and (policy.stat().st_mode & 0o777) == 0o600
    assert json.loads(state.read_text())["policies"] == [after.decode(), before.decode()]
    assert helper.read(work / "state.json")["phase"] == "policy_restored"
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]


def test_unstage_removes_only_owned_unreferenced_helpers_and_records_removal(tmp_path):
    import io
    import tarfile

    from deploy import helper_release as helper

    installer = helper.cr.load_installer(helper.SERVICE.parents[1])
    sha = "a" * 40
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with tarfile.open(bundle / "pentacle.tar", "w") as archive:
        content = b"fixture"
        entry = tarfile.TarInfo("example.txt")
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    manifest = {"commit": sha, "archive_sha256": helper.digest((bundle / "pentacle.tar").read_bytes())}
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    owned = installer.Target("own", "unused", str(tmp_path / "one" / ".pentacle-account-helpers"), True)
    reused = installer.Target("existing", "unused", str(tmp_path / "two" / ".pentacle-account-helpers"), True)
    installer.stage_helper_source(reused, bundle, sha, manifest)
    installer.stage_helper_source(owned, bundle, sha, manifest)

    def record(target, created):
        script = Path(target.root) / sha / "app" / helper.cr.HELPER
        return {"script": str(script), "target": vars(target), "created": created}

    work = tmp_path / "work"
    work.mkdir()
    policy = tmp_path / "policy.json"
    hosts = {"existing": record(reused, False), "own": record(owned, True)}
    helper.save(work, {"target": sha, "policy": {"path": str(policy)}, "hosts": hosts})
    policy.write_text(json.dumps({"executors": {
        "own": {"script": hosts["own"]["script"]},
        "existing": {"script": hosts["existing"]["script"]},
    }}))
    with pytest.raises(helper.Invalid, match="policy names"):
        helper.unstage(work)
    policy.write_text(json.dumps({"executors": {
        "own": {"script": str(tmp_path / "unrelated")},
        "existing": {"script": hosts["existing"]["script"]},
    }}))
    assert helper.unstage(work) == helper.unstage(work) == 0
    assert not (Path(owned.root) / sha).exists()
    assert (Path(reused.root) / sha).exists()
    state = helper.read(work / "state.json")
    assert state["hosts"]["own"]["removed"] is True
    assert not state["hosts"]["existing"].get("removed")


def test_welcome_probe_ignores_non_welcome_frames(monkeypatch, capsys):
    import asyncio

    from deploy import welcome_probe

    class FixtureSocket:
        async def __aenter__(self):
            self.frames = iter(('{"type":"unrelated"}', '{"type":"welcome","runtime_sha":"sample-sha"}'))
            return self

        async def __aexit__(self, *exc):
            pass

        async def recv(self):
            return next(self.frames)

    def connect(url, open_timeout):
        assert url == "ws://fixture.invalid" and open_timeout == 5.0
        return FixtureSocket()

    monkeypatch.setattr(welcome_probe.websockets, "connect", connect)
    assert asyncio.run(welcome_probe.probe("ws://fixture.invalid")) == 0
    assert capsys.readouterr().out == "sample-sha\n"


def test_release_writes_record(rig, tmp_path):
    env, rt, state, shas = rig
    records_dir = tmp_path / 'records'
    records_dir.mkdir()
    env[PREFIX + 'RECORD_DIR'] = str(records_dir)
    result = invoke(env, shas['target'])
    assert result.returncode == 0, result
    records = list(records_dir.glob('*.json'))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record['target'] == shas['target'] and record['prior'] == shas['prior']
    assert records[0].name == record['preflight'] + '-' + shas['target'][:12] + '.json'
    assert record['outcome'] == 'released' and record['exit_code'] == 0
    assert record['old_pid'] == 100 and record['new_pid'] == 101
    assert record['boot_id'] == '12345678-1234-4234-8234-123456789abc'
    assert record['preflight'].endswith('Z') and record['stop'].endswith('Z') and record['serving'].endswith('Z')


def test_helper_change_refused_for_plain_but_helper_path_proceeds(rig, tmp_path, monkeypatch):
    env, rt, state, shas = rig
    result = invoke(env, shas['helper_change'])
    assert result.returncode == 2 and 'needs the helper release' in result.stdout
    clean_prior(rt, state, shas['prior'])
    from types import SimpleNamespace
    from deploy import helper_release as helper
    work = tmp_path / 'helper-work'
    calls = []
    monkeypatch.setattr(helper, 'plain', lambda args, **kwargs: calls.append(kwargs) or 2)
    assert helper.release(SimpleNamespace(work=work)) == 2
    assert calls == [{'dry_run': True, 'work': work}]
    env[PREFIX + 'PUTBACK_WORK'] = str(work)
    assert invoke(env, shas['helper_change'], '--dry-run').returncode == 0
    assert invoke(env, shas['helper_change']).returncode == 0


POLICY_KEY = "PENTACLE_PROVIDER_ACCOUNT_POLICY"
UNCONFIGURED = {"EnvironmentVariables": {"PATH": "/usr/bin"}}
CONFIGURED = {"EnvironmentVariables": {"PATH": "/usr/bin", POLICY_KEY: "/private/policy.json"}}


@pytest.mark.parametrize(("disk", "job", "inherited", "released"), [
    (UNCONFIGURED, "PATH => /usr/bin", None, True),
    (CONFIGURED, f"PATH => /usr/bin\n{POLICY_KEY} => /private/policy.json", None, False),
    (CONFIGURED, "PATH => /usr/bin", None, False),
    (None, "PATH => /usr/bin", None, False),
    (b"not a plist", "PATH => /usr/bin", None, False),
    ({"ProgramArguments": ["daemon"]}, "PATH => /usr/bin", None, False),
    (UNCONFIGURED, None, None, False),
    (UNCONFIGURED, f"PATH => /usr/bin\n{POLICY_KEY} => /private/policy.json", None, False),
    (UNCONFIGURED, "PATH => /usr/bin", f"{POLICY_KEY} => /private/policy.json", False),
], ids=["unconfigured", "configured", "disk_policy_clean_job", "no_plist", "malformed_plist", "no_plist_environment",
        "no_job_environment", "loaded_job_has_policy", "inherited_policy"])
def test_helper_change_plain_only_without_account_policy(rig, disk, job, inherited, released):
    env, rt, state, shas = rig
    if inherited is not None:
        env["FIXTURE_INHERITED_ENV"] = inherited
    if disk is not None:
        plist = Path(env["HOME"]) / "Library/LaunchAgents/demo.daemon.plist"
        plist.parent.mkdir(parents=True)
        plist.write_bytes(disk if isinstance(disk, bytes) else plistlib.dumps(disk))
    if job is not None:
        env["FIXTURE_JOB_ENV"] = job
    result = invoke(env, shas["helper_change"])
    if released:
        assert result.returncode == 0, result
        assert "helper identity changed; install has no account policy, so a plain release" in result.stdout
        assert json.loads(state.read_text())["restarts"] == [shas["helper_change"]]
    else:
        assert result.returncode == 2 and "needs the helper release" in result.stdout, result
        clean_prior(rt, state, shas["prior"])


@pytest.mark.parametrize(('mode', 'outcome', 'code'), [('putback', 'put_back', 4), ('failure', 'needs_human', 5)])
def test_record_putback_and_needs_human(rig, tmp_path, mode, outcome, code):
    env, rt, state, shas = rig
    directory = tmp_path / 'records'
    directory.mkdir()
    env[PREFIX + 'RECORD_DIR'] = str(directory)
    change(state, mode=mode)
    result = invoke(env, shas['target'])
    assert result.returncode == code, result
    records = list(directory.glob('*.json'))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record['outcome'] == outcome and record['exit_code'] == code
    assert record['target'] == shas['target'] and record['prior'] == shas['prior']


@pytest.mark.parametrize(('duplicate', 'code', 'calls'), [(False, 0, 3), (True, 6, 1)])
def test_probe_waits_for_target_events_or_fails_on_duplicate(rig, tmp_path, duplicate, code, calls):
    env, rt, state, shas = rig
    directory = tmp_path / 'records'
    directory.mkdir()
    counts = tmp_path / 'verify-counts'
    counts.write_text('0')
    env.update({PREFIX + 'RECORD_DIR': str(directory), PREFIX + 'PROBE_TARGET': 'fixture:target',
                'FIXTURE_VERIFY_COUNTS': str(counts)})
    if duplicate:
        env['FIXTURE_DUPLICATE'] = '1'
    result = invoke(env, shas['target'])
    assert result.returncode == code, result
    assert int(counts.read_text()) == calls
    record = json.loads(next(directory.glob('*.json')).read_text())
    assert isinstance(record['probe_wait_s'], int)
    assert f"probe wait: {record['probe_wait_s']} s" in result.stdout


def test_helper_preparation_never_discloses_transport_argv(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from deploy import helper_release as helper

    marker = 'secret-argv-marker'
    target = 'a' * 40
    policy = tmp_path / 'policy.json'
    machines = tmp_path / 'machines.json'
    policy.write_text(json.dumps({'managed_hosts': ['local'], 'executors': {
        'local': {'script': str(tmp_path / '.pentacle-account-helpers' / target / 'app' / helper.cr.HELPER), 'python': '/fixture/python'}}}))
    machines.write_text(json.dumps({'machines': [{'name': 'local'}]}))
    installer = helper.cr.load_installer(helper.SERVICE.parents[1])
    monkeypatch.setattr(helper, 'plain', lambda *a, **k: 0)
    monkeypatch.setattr(helper, 'run', lambda *a, **k: SimpleNamespace(stdout=target))
    monkeypatch.setattr(helper, 'environment', lambda label: (policy, machines, tmp_path / 'db'))
    monkeypatch.setattr(helper.cr.Runtime, 'account_snapshot', lambda *a, **k: {'pin': {}, 'pin_digest': 'b' * 64})
    monkeypatch.setattr(helper.cr, 'code_identity_at', lambda *a: 'c' * 64)
    monkeypatch.setattr(helper.cr, 'load_installer', lambda *a: installer)
    monkeypatch.setattr(installer, '_archive', lambda *a, **k: {'archive_sha256': 'd' * 64})
    monkeypatch.setattr(installer, 'stage_helper_source', lambda *a: str(tmp_path / 'staged'))
    def remote(*args, **kwargs):
        if 'test -e' in args[1] or 'helper_release_path_invalid' in args[1]:
            return ''
        raise subprocess.CalledProcessError(7, ['transport', marker])
    monkeypatch.setattr(installer, '_remote', remote)
    work = tmp_path / 'work'
    args = SimpleNamespace(work=work, target=target, label='fixture', runtime=tmp_path, hosts=None, command='release', dry_run=True)
    assert helper.release(args) == 3
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err
    assert 'CalledProcessError 7' in captured.out
    assert 'FAILED before the policy write' in captured.out
    assert all(marker.encode() not in p.read_bytes() for p in work.rglob('*') if p.is_file())


def test_unstage_reports_restore_instruction(tmp_path, monkeypatch, capsys):
    from deploy import helper_release as helper
    work = tmp_path / 'work'
    work.mkdir()
    policy = tmp_path / 'policy.json'
    script = str(tmp_path / 'release/app/services/helper')
    policy.write_text(json.dumps({'executors': {'local': {'script': script}}}))
    helper.save(work, {'policy': {'path': str(policy)}, 'hosts': {'local': {'script': script, 'created': True}}})
    monkeypatch.setattr(sys, 'argv', ['helper_release', 'unstage', '--work', str(work)])
    assert helper.main() == 5
    assert 'restore the policy first' in capsys.readouterr().out


RECORD_KEYS = ["target", "prior", "outcome", "exit_code", "preflight", "stop", "serving", "old_pid",
               "new_pid", "boot_id", "probe_verdict", "probe_path", "probe_wait_s", "restart_windows", "pin"]


def preimage_rig(rig, tmp_path):
    env, rt, state, shas = rig
    plist = Path(env["HOME"]) / "Library/LaunchAgents/demo.daemon.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(plistlib.dumps({**UNCONFIGURED, "ProgramArguments": ["daemon", "--db", str(tmp_path / "state/sessions.db")]}))
    records = tmp_path / "records"
    records.mkdir()
    env.update({PREFIX + "PREIMAGE_DIR": str(tmp_path / "preimage"), PREFIX + "RECORD_DIR": str(records)})
    domain = f"gui/{os.getuid()}"
    calls = {"bootout": ["bootout", domain + "/demo.daemon"], "clone": ["clone", str(tmp_path / "preimage")],
             "bootstrap": ["bootstrap", domain, str(plist)], "kickstart": ["kickstart", "-k", domain + "/demo.daemon"]}
    return env, rt, state, shas, records, calls


def only_record(directory):
    records = list(directory.glob("*.json"))
    assert len(records) == 1
    return json.loads(records[0].read_text())


@pytest.mark.parametrize("value", [None, ""])
def test_unset_preimage_dir_keeps_the_single_kickstart(rig, tmp_path, value):
    env, rt, state, shas = rig
    records = tmp_path / "records"
    records.mkdir()
    env[PREFIX + "RECORD_DIR"] = str(records)
    if value is not None:
        env[PREFIX + "PREIMAGE_DIR"] = value
    result = invoke(env, shas["target"])
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    observed = json.loads(state.read_text())
    assert observed["calls"] == [["kickstart", "-k", f"gui/{os.getuid()}/demo.daemon"]]
    assert observed["restarts"] == [shas["target"]]
    assert list(only_record(records)) == RECORD_KEYS
    assert "preimage" not in result.stdout


def test_preimage_release_stops_once_clones_then_bootstraps(rig, tmp_path):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    result = invoke(env, shas["target"])
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    observed = json.loads(state.read_text())
    assert observed["calls"] == [calls["bootout"], calls["clone"], calls["bootstrap"]]
    assert observed["restarts"] == [shas["target"]] and observed["serving"] == shas["target"]
    record = only_record(records)
    assert list(record) == RECORD_KEYS + ["preimage_dir", "preimage_rc", "preimage", "preimage_recovery"]
    assert record["preimage_recovery"] is None
    assert record["outcome"] == "released" and record["new_pid"] == 101
    assert record["preimage_dir"] == str(tmp_path / "preimage") and record["preimage_rc"] == 0
    assert record["preimage"]["dest"] == str(tmp_path / "preimage")


def test_preimage_clone_failure_starts_prior_and_refuses(rig, tmp_path):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    env["FIXTURE_CLONE_FAIL"] = "1"
    result = invoke(env, shas["target"])
    assert result.returncode == 2 and "REFUSED: preimage clone failed" in result.stdout, result
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"] == [calls["bootout"], calls["clone"], calls["bootstrap"]]
    assert observed["restarts"] == [shas["prior"]] and observed["serving"] == shas["prior"]
    record = only_record(records)
    assert record["outcome"] == "refused" and record["new_pid"] == 101 and record["serving"]
    assert record["preimage_rc"] == 1 and "journal present" in record["preimage"]


@pytest.mark.parametrize(("mode", "restart"), [("bootstrap_failure", "bootstrap"), ("putback", "kickstart")])
def test_preimage_target_failure_after_clone_puts_prior_back(rig, tmp_path, mode, restart):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    change(state, mode=mode)
    result = invoke(env, shas["target"])
    assert result.returncode == 4 and "PRIOR RESTORED" in result.stdout, result
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"] == [calls["bootout"], calls["clone"], calls["bootstrap"], calls[restart]]
    assert observed["serving"] == shas["prior"]
    assert observed["restarts"] == ([shas["prior"]] if mode == "bootstrap_failure" else [shas["target"], shas["prior"]])
    record = only_record(records)
    assert record["outcome"] == "put_back" and record["preimage_rc"] == 0


def test_preimage_old_pid_outliving_bootout_needs_a_human_without_clone(rig, tmp_path):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    env["FIXTURE_FAST_STOP"] = "1"
    change(state, mode="linger")
    result = invoke(env, shas["target"])
    assert result.returncode == 5 and "still running after bootout" in result.stderr, result
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"] == [calls["bootout"]] and not observed["restarts"]
    assert only_record(records)["preimage_rc"] is None


@pytest.mark.parametrize(("case", "reason"), [
    ("relative", "absolute path that does not exist"), ("exists", "absolute path that does not exist"),
    ("no_plist", "needs the launchd plist"), ("no_db", "names no absolute --db"),
    ("db_name", "ending in sessions.db"), ("log_exists", "nor its .log"),
    ("no_parent", "must be an existing directory"),
])
def test_preimage_preflight_refusals_change_nothing(rig, tmp_path, case, reason):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    if case == "relative":
        env[PREFIX + "PREIMAGE_DIR"] = "preimage"
    elif case == "exists":
        (tmp_path / "preimage").mkdir()
    elif case == "no_db":
        (Path(env["HOME"]) / "Library/LaunchAgents/demo.daemon.plist").write_bytes(plistlib.dumps(UNCONFIGURED))
    elif case == "db_name":
        (Path(env["HOME"]) / "Library/LaunchAgents/demo.daemon.plist").write_bytes(plistlib.dumps(
            {**UNCONFIGURED, "ProgramArguments": ["daemon", "--db", str(tmp_path / "state/other.db")]}))
    elif case == "log_exists":
        (tmp_path / "preimage.log").write_text("earlier attempt\n")
    elif case == "no_parent":
        env[PREFIX + "PREIMAGE_DIR"] = str(tmp_path / "missing/preimage")
    else:
        (Path(env["HOME"]) / "Library/LaunchAgents/demo.daemon.plist").unlink()
    result = invoke(env, shas["target"], "--dry-run")
    assert result.returncode == 2 and reason in result.stdout, result
    clean_prior(rt, state, shas["prior"])


def test_preimage_clone_takes_the_plist_db_directory(rig, tmp_path):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    assert invoke(env, shas["target"]).returncode == 0
    assert json.loads(state.read_text())["clone_db"] == [str(tmp_path / "state/sessions.db")]


def wait_for_call(state, call, proc):
    import time

    deadline = time.monotonic() + 15
    while True:
        try:  # a stub may be mid-rewrite: an empty or partial file means "not yet"
            if call in json.loads(state.read_text()).get("calls", []):
                return
        except json.JSONDecodeError:
            pass
        assert time.monotonic() < deadline and proc.poll() is None
        time.sleep(0.05)


def test_preimage_term_during_clone_lets_it_finish_then_starts_prior(rig, tmp_path):
    import signal

    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    env["FIXTURE_CLONE_SLEEP"] = "3"
    proc = subprocess.Popen([str(DEPLOY / "plain_release.sh"), shas["target"]], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_for_call(state, calls["clone"], proc)
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 4 and "PRIOR RESTORED" in out, (out, err)
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"] == [calls["bootout"], calls["clone"], ["clone_done"], calls["bootstrap"]]
    assert observed["restarts"] == [shas["prior"]] and observed["serving"] == shas["prior"]
    record = only_record(records)
    assert record["outcome"] == "put_back" and record["new_pid"] == 101
    assert record["preimage"]["dest"] == str(tmp_path / "preimage")
    assert record["preimage_recovery"] == "exit 130 after bootout; prior bootstrapped and serving"


def test_preimage_ctrl_c_through_the_helper_waits_for_the_recovery(rig, tmp_path):
    import signal

    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    env.update({"FIXTURE_CLONE_SLEEP": "3", "PYTHONPATH": str(DEPLOY.parent)})
    driver = ("import sys, types\nfrom deploy import helper_release as helper\n"
              "sys.exit(helper.plain(types.SimpleNamespace(target=sys.argv[1])))")
    proc = subprocess.Popen([sys.executable, "-c", driver, shas["target"]], env=env, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_for_call(state, calls["clone"], proc)
    os.killpg(proc.pid, signal.SIGINT)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 4 and "interrupt: waiting for plain release" in out, (out, err)
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"][-1] == calls["bootstrap"] and observed["serving"] == shas["prior"]
    record = only_record(records)
    assert record["outcome"] == "put_back"
    assert record["preimage_recovery"] == "exit 130 after bootout; prior bootstrapped and serving"


def test_preimage_dead_stdout_reader_after_bootout_still_starts_prior(rig, tmp_path):
    import signal

    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    env["FIXTURE_CLONE_SLEEP"] = "3"
    proc = subprocess.Popen([str(DEPLOY / "plain_release.sh"), shas["target"]], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_for_call(state, calls["clone"], proc)
    proc.stdout.close()
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=30)
    proc.stderr.close()
    assert proc.returncode == 4, proc.returncode
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"] == [calls["bootout"], calls["clone"], ["clone_done"], calls["bootstrap"]]
    assert observed["serving"] == shas["prior"]
    record = only_record(records)
    assert record["outcome"] == "put_back"
    assert record["preimage_recovery"] == "exit 130 after bootout; prior bootstrapped and serving"


def test_preimage_dir_trailing_slash_is_normalised(rig, tmp_path):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    env[PREFIX + "PREIMAGE_DIR"] = str(tmp_path / "preimage") + "/"
    result = invoke(env, shas["target"])
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    assert json.loads(state.read_text())["calls"] == [calls["bootout"], calls["clone"], calls["bootstrap"]]
    assert (tmp_path / "preimage.log").is_file()
    assert only_record(records)["preimage_dir"] == str(tmp_path / "preimage")


def test_preimage_signal_while_old_pid_lingers_checks_out_prior(rig, tmp_path):
    import signal

    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    change(state, mode="linger")
    proc = subprocess.Popen([str(DEPLOY / "plain_release.sh"), shas["target"]], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_for_call(state, calls["bootout"], proc)
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 5 and "NEEDS A HUMAN" in out, (out, err)
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    assert json.loads(state.read_text())["calls"] == [calls["bootout"]]
    assert "prior checked out, nothing started" in only_record(records)["preimage_recovery"]


def test_preimage_job_still_loaded_after_bootout_holds_without_a_second_start(rig, tmp_path):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    env["FIXTURE_FAST_STOP"] = "1"
    change(state, mode="stays_loaded")
    result = invoke(env, shas["target"])
    assert result.returncode == 5 and "still loaded after bootout" in result.stderr, result
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"] == [calls["bootout"]] and not observed["restarts"]
    record = only_record(records)
    assert record["preimage_rc"] is None and record["outcome"] == "needs_human"


@pytest.mark.parametrize("failure", ["clone", "target_bootstrap"])
def test_preimage_policy_restore_failure_still_starts_prior(rig, tmp_path, failure):
    from deploy import helper_release as helper

    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    policy = tmp_path / "account policy"
    policy.write_bytes(b"candidate\n")
    work = tmp_path / "recovery state"
    work.mkdir()
    (work / "policy.before").write_bytes(b"damaged\n")
    helper.save(work, {"policy": {"path": str(policy), "sha256": helper.digest(b"prior\n"),
                                 "written_sha256": helper.digest(b"candidate\n"), "mode": 0o600}})
    env[PREFIX + "PUTBACK_WORK"] = str(work)
    if failure == "clone":
        env["FIXTURE_CLONE_FAIL"] = "1"
    else:
        change(state, mode="bootstrap_failure")
    result = invoke(env, shas["target"])
    assert result.returncode == 5 and "pre-putback step failed" in result.stdout, result
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    observed = json.loads(state.read_text())
    assert observed["calls"][-1] == calls["bootstrap"]
    assert observed["restarts"] == [shas["prior"]] and observed["serving"] == shas["prior"]
    assert only_record(records)["outcome"] == "needs_human"


@pytest.mark.skipif(sys.platform != "darwin", reason="clonefile(2) is macOS only")
def test_preimage_clone_pair_guards(tmp_path):
    import sqlite3

    def store(directory, value):
        directory.mkdir(parents=True)
        for name in ("sessions.db", "sessions_archive.db"):
            db = sqlite3.connect(directory / name)
            db.execute("create table t (x)")
            db.execute("insert into t values (?)", (value,))
            db.commit()
            db.close()

    live, stale = tmp_path / "state", tmp_path / "home/.local/share/pentacle-stream"
    store(live, "live")
    store(stale, "stale")
    env = {**os.environ, "HOME": str(tmp_path / "home")}

    def run(dest):
        return subprocess.run([sys.executable, "-I", str(DEPLOY / "preimage_clone_pair.py"), str(dest), str(live / "sessions.db")],
                              env=env, capture_output=True, text=True, timeout=60)

    done = run(tmp_path / "first")
    assert done.returncode == 0, done
    receipt = json.loads(done.stdout)
    assert json.loads((tmp_path / "first/receipt.json").read_text()) == receipt
    assert receipt["live_dir"] == str(live.resolve())
    assert [f["name"] for f in receipt["files"]] == ["sessions.db", "sessions_archive.db"]
    assert receipt["headers"]["sessions.db"]["page_count"] >= 1
    assert (tmp_path / "first/sessions.db").read_bytes() == (live / "sessions.db").read_bytes()

    (tmp_path / "link").symlink_to(live)
    for inside in (tmp_path / "link/inner", tmp_path / "first/../state/inner"):
        refused = run(inside)
        assert refused.returncode == 1 and "inside the live directory" in refused.stderr, refused
    assert not (live / "inner").exists()

    (live / "sessions_archive.db").write_bytes(b"not sqlite" * 20)
    broken = run(tmp_path / "broken")
    assert broken.returncode == 1 and "not SQLite" in broken.stderr
    assert "not SQLite" in (tmp_path / "broken/FAILED").read_text()

    (live / "sessions.db-journal").write_bytes(b"")
    refused = run(tmp_path / "second")
    assert refused.returncode == 1 and "sessions.db-journal present" in refused.stderr
    assert not (tmp_path / "second").exists()


def changing_plist(rig, tmp_path, prior_mode):
    env, rt, state, shas, records, calls = preimage_rig(rig, tmp_path)
    plist = Path(calls["bootstrap"][2])
    config = plistlib.loads(plist.read_bytes())
    config["Label"] = "demo.daemon"
    key = "PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE"
    config["EnvironmentVariables"][key] = prior_mode
    prior = plistlib.dumps(config, fmt=plistlib.FMT_BINARY)
    plist.write_bytes(prior)
    plist.chmod(0o640)
    env["FIXTURE_JOB_ENV"] = f"{key} => {prior_mode}"
    env["FIXTURE_TRACK_PLIST"] = str(plist)
    config["EnvironmentVariables"][key] = "on" if prior_mode == "off" else "off"
    candidate = tmp_path / "candidate.plist"
    candidate.write_bytes(plistlib.dumps(config))
    env[PREFIX + "CANDIDATE_PLIST"] = str(candidate)
    return env, rt, state, shas, records, calls, plist, prior, candidate, key


@pytest.mark.parametrize("prior_mode", ("off", "on"))
@pytest.mark.parametrize("failure", (None, "clone", "timeout"))
def test_changed_launchagent_boots_and_puts_back_exact_bytes(rig, tmp_path, prior_mode, failure):
    from hashlib import sha256

    env, rt, state, shas, records, calls, plist, prior, candidate, key = changing_plist(rig, tmp_path, prior_mode)
    if failure == "clone":
        env["FIXTURE_CLONE_FAIL"] = "1"
    if failure == "timeout":
        change(state, mode="putback")
    result = invoke(env, shas["target"])
    assert result.returncode == {None: 0, "clone": 2, "timeout": 4}[failure], result
    observed = json.loads(state.read_text())
    before = {"sha": shas["prior"], "environment": f"PATH => /usr/bin\n{key} => {prior_mode}",
              "digest": sha256(prior).hexdigest(), "mode": 0o640}
    candidate_env = plistlib.loads(candidate.read_bytes())["EnvironmentVariables"][key]
    after = {"sha": shas["target"], "environment": f"PATH => /usr/bin\n{key} => {candidate_env}",
             "digest": sha256(candidate.read_bytes()).hexdigest(), "mode": 0o640}
    assert observed["launch_configs"] == {None: [after], "clone": [before], "timeout": [after, before]}[failure]
    expected = [calls["bootout"], calls["clone"], calls["bootstrap"]]
    assert observed["calls"] == expected + ([calls["bootout"], calls["bootstrap"]] if failure == "timeout" else [])
    current = "target" if failure is None else "prior"
    assert git(rt, "rev-parse", "HEAD") == observed["serving"] == shas[current]
    assert only_record(records)["new_pid"] == observed["pid"] != 100
    assert plist.read_bytes() == (candidate.read_bytes() if failure is None else prior)
    preimage = tmp_path / "preimage.launchd"
    assert (preimage / "prior.plist").read_bytes() == prior
    assert preimage.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("case", ("no_preimage", "different_program", "loaded_mode_drift", "valid_dry_run"))
def test_changed_launchagent_preflight_does_not_mutate(rig, tmp_path, case):
    env, rt, state, shas, _, _, plist, prior, candidate, _ = changing_plist(rig, tmp_path, "off")
    if case == "no_preimage":
        del env[PREFIX + "PREIMAGE_DIR"]
    if case == "different_program":
        config = plistlib.loads(candidate.read_bytes())
        config["ProgramArguments"][0] = "changed"
        candidate.write_bytes(plistlib.dumps(config))
    if case == "loaded_mode_drift":
        env["FIXTURE_JOB_ENV"] = "PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE => on"
    result = invoke(env, shas["target"], "--dry-run")
    assert result.returncode == (0 if case == "valid_dry_run" else 2), result
    clean_prior(rt, state, shas["prior"])
    assert plist.read_bytes() == prior
    assert not (tmp_path / "preimage.launchd").exists()


def test_preimage_waits_for_delayed_label_before_clone(rig, tmp_path):
    env, _, state, shas, _, calls = preimage_rig(rig, tmp_path)
    change(state, mode="delayed_label")
    result = invoke(env, shas["target"])
    assert result.returncode == 0, result
    assert json.loads(state.read_text())["calls"] == [calls["bootout"], calls["clone"], calls["bootstrap"]]


def test_candidate_pid_that_lingers_prevents_prior_start(rig, tmp_path):
    env, rt, state, shas, records, calls, plist, _, candidate, _ = changing_plist(rig, tmp_path, "off")
    env.update(FIXTURE_CANDIDATE_LINGER="1", FIXTURE_FAST_STOP="1")
    change(state, mode="putback")
    result = invoke(env, shas["target"])
    assert result.returncode == 5 and "still running after bootout" in result.stderr, result
    assert json.loads(state.read_text())["calls"] == [
        calls["bootout"], calls["clone"], calls["bootstrap"], calls["bootout"],
    ]
    assert git(rt, "rev-parse", "HEAD") == shas["target"]
    assert plist.read_bytes() == candidate.read_bytes()
    assert only_record(records)["outcome"] == "needs_human"


def test_drifted_plist_prevents_any_bootstrap(rig, tmp_path):
    env, _, state, shas, records, calls, plist, _, _, _ = changing_plist(rig, tmp_path, "off")
    env["FIXTURE_DRIFT_PLIST"] = "1"
    result = invoke(env, shas["target"])
    assert result.returncode == 5 and "has drifted" in result.stderr, result
    assert json.loads(state.read_text())["calls"] == [calls["bootout"], calls["clone"]]
    assert plist.read_text() == "changed outside this release"
    assert only_record(records)["outcome"] == "needs_human"


def test_changed_launchagent_signal_keeps_original_pid_after_label_disappears(rig, tmp_path):
    import signal

    env, _, state, shas, records, calls, plist, prior, _, _ = changing_plist(rig, tmp_path, "off")
    change(state, mode="linger")
    proc = subprocess.Popen([str(DEPLOY / "plain_release.sh"), shas["target"]], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_for_call(state, calls["bootout"], proc)
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=50)
    assert proc.returncode == 5 and "could not safely start or prove the captured prior" in out, (out, err)
    data = json.loads(state.read_text())
    assert data["calls"] == [calls["bootout"]] and data["pid"] == 100
    assert plist.read_bytes() == prior
    assert only_record(records)["outcome"] == "needs_human"


def orch_calls(state):
    return json.loads(state.read_text()).get("orch", [])


@pytest.mark.parametrize("dry", [True, False])
def test_preflight_refuses_on_live_window_before_checkout(rig, dry):
    env, rt, state, shas = rig
    change(state, windows="live")
    result = invoke(env, shas["target"], *(["--dry-run"] if dry else []))
    assert result.returncode == 2 and "REFUSED: live restart windows" in result.stdout, result
    assert "live hold readback:restart owner fixture:desk" in result.stderr
    clean_prior(rt, state, shas["prior"])
    assert "calls" not in json.loads(state.read_text())


@pytest.mark.parametrize(("mode", "warning", "reads"), [
    ("unsupported", "restart windows unsupported: the serving daemon predates restart.windows", 1),
    ("busy", "restart windows store busy after 3 retries", 4),
    ("unreachable", "restart windows unreachable", 1),
    ("busy_then_clear", "restart windows: none live", 3),
])
def test_preflight_unsupported_busy_unreachable_proceed_with_warning(rig, tmp_path, mode, warning, reads):
    env, rt, state, shas = rig
    records = tmp_path / "records"
    records.mkdir()
    env[PREFIX + "RECORD_DIR"] = str(records)
    change(state, windows=mode)
    result = invoke(env, shas["target"])
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    assert warning in result.stdout
    assert result.stdout.count("store busy; retry") == min(reads - 1, 3)
    assert [c[0] for c in orch_calls(state)] == ["restart-windows"] * reads
    windows = only_record(records)["restart_windows"]
    assert windows["outcome"] == ("clear" if mode == "busy_then_clear" else mode)
    assert windows["deployer"] == "fixture:deployer" and "override_reason" not in windows


def test_preflight_unreadable_reply_refuses(rig):
    env, rt, state, shas = rig
    change(state, windows="auth")
    result = invoke(env, shas["target"])
    assert result.returncode == 2 and "restart windows unreadable (rc=66)" in result.stdout, result
    assert "--override-windows covers only live windows" in result.stdout
    clean_prior(rt, state, shas["prior"])


def override_rig(rig, tmp_path, **state_changes):
    env, rt, state, shas = rig
    records = tmp_path / "records"
    records.mkdir()
    env[PREFIX + "RECORD_DIR"] = str(records)
    change(state, windows="live", **state_changes)
    return env, rt, state, shas, records


def fact_calls(state):
    return [c for c in orch_calls(state) if "--record-override" in c]


def test_override_logs_exactly_one_record_and_fact(rig, tmp_path):
    env, rt, state, shas = rig
    change(state, windows="live")
    refused = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert refused.returncode == 2 and "needs PENTACLE_RELEASE_RECORD_DIR" in refused.stdout, refused
    assert invoke(env, shas["target"], "--override-windows", " ").returncode == 2
    records = tmp_path / "records"
    records.mkdir()
    env[PREFIX + "RECORD_DIR"] = str(records)
    dry = invoke(env, shas["target"], "--dry-run", "--override-windows", "urgent fix")
    assert dry.returncode == 0 and "WARNING: overriding live restart windows: urgent fix" in dry.stdout, dry
    assert not list(records.iterdir()) and [c[0] for c in orch_calls(state)] == ["restart-windows"]
    clean_prior(rt, state, shas["prior"])
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    assert "override evidence incomplete" not in result.stdout
    record = only_record(records)
    assert record["exit_code"] == 0 and record["restart_windows"] == {
        "outcome": "overridden", "read_at": 1.5, "counts": {"admission": 0, "holds": 1, "screen": 0},
        "windows": ["hold readback:restart owner fixture:desk expires 2099-01-01T00:00:00Z: preflight readback"],
        "deployer": "fixture:deployer", "override_reason": "urgent fix", "override_fact": "recorded"}
    assert fact_calls(state) == [["restart-windows", "--record-override", "--target", shas["target"],
                                  "--preflight", record["preflight"], "--reason", "urgent fix", "--timeout", "30"]]
    observed = json.loads(state.read_text())
    assert observed["record_before_fact"] is True and observed["restarts"] == [shas["target"]]


def test_override_reason_over_the_daemon_limit_refuses_before_any_change(rig, tmp_path):
    # The daemon refuses a fact reason over 2000 characters; a release must not
    # restart first and only then fail its override evidence with 7.
    env, rt, state, shas, records = override_rig(rig, tmp_path)
    result = invoke(env, shas["target"], "--override-windows", "x" * 2001)
    assert result.returncode == 2 and "2000 characters" in result.stdout, result
    clean_prior(rt, state, shas["prior"])
    assert orch_calls(state) == [] and not list(records.iterdir())
    assert invoke(env, shas["target"], "--override-windows", "é" * 2000).returncode == 0


def test_override_without_a_restart_records_no_pending_fact(rig, tmp_path):
    # A refusal after the windows check but before the restart owes no fact.
    env, rt, state, shas, records = override_rig(rig, tmp_path)
    (rt / ".git" / "index.lock").write_text("")
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode != 0 and "RELEASED" not in result.stdout, result
    assert "restarts" not in json.loads(state.read_text()) or not json.loads(state.read_text())["restarts"]
    assert fact_calls(state) == []
    windows = only_record(records)["restart_windows"]
    assert windows["outcome"] == "overridden" and windows["override_fact"] == "not_restarted"


def test_interrupt_during_the_override_fact_still_finishes_the_record(rig, tmp_path):
    env, rt, state, shas, records = override_rig(rig, tmp_path, fact="interrupt")
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    record = only_record(records)
    assert record["exit_code"] == 0 and record["restart_windows"]["override_fact"] == "recorded"
    assert len(fact_calls(state)) == 1
    assert "plain_release.sh" in json.loads(state.read_text())["interrupted"]


@pytest.mark.parametrize("case", ["missing", "unwritable"])
def test_override_requires_an_existing_writable_record_dir(rig, tmp_path, case):
    env, rt, state, shas = rig
    records = tmp_path / "records"
    if case == "unwritable":
        records.mkdir(mode=0o500)
    env[PREFIX + "RECORD_DIR"] = str(records)
    change(state, windows="live")
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 2 and "an existing writable directory" in result.stdout, result
    clean_prior(rt, state, shas["prior"])
    assert orch_calls(state) == []


def test_override_fact_failure_exits_7_without_another_restart(rig, tmp_path):
    env, rt, state, shas, records = override_rig(rig, tmp_path, fact="sink")
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 7, result
    assert "RELEASED" in result.stdout and "override evidence incomplete (exit 7)" in result.stdout
    assert "fact not recorded by the serving daemon" in result.stdout
    record = only_record(records)
    assert record["outcome"] == "released" and record["exit_code"] == 7
    assert record["restart_windows"]["override_fact"] == "failed"
    assert json.loads(state.read_text())["restarts"] == [shas["target"]] and len(fact_calls(state)) == 12


def test_override_fact_waits_for_the_alert_store_of_a_starting_daemon(rig, tmp_path):
    env, rt, state, shas, records = override_rig(rig, tmp_path, fact="starting")
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 0 and "asking again" in result.stdout + result.stderr, result
    record = only_record(records)
    assert record["exit_code"] == 0 and record["restart_windows"]["override_fact"] == "recorded"
    assert json.loads(state.read_text())["restarts"] == [shas["target"]] and len(fact_calls(state)) == 3


def test_interrupt_while_waiting_for_the_alert_store_still_finishes_the_record(rig, tmp_path):
    env, rt, state, shas, records = override_rig(rig, tmp_path, fact="starting")
    executable(Path(env["PATH"].split(os.pathsep)[0]) / "sleep", """
import os, signal, subprocess, sys
if sys.argv[1:] == ["5"]:
    script = subprocess.check_output(["/bin/ps", "-o", "ppid=", "-p", str(os.getppid())]).strip()
    os.kill(int(script), signal.SIGINT)
""")
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    assert only_record(records)["restart_windows"]["override_fact"] == "recorded"


def test_override_fact_the_daemon_does_not_know_is_asked_once(rig, tmp_path):
    env, rt, state, shas, records = override_rig(rig, tmp_path, fact="unsupported")
    assert invoke(env, shas["target"], "--override-windows", "urgent fix").returncode == 7
    assert len(fact_calls(state)) == 1


def test_override_record_failure_exits_7_and_still_sends_the_fact(rig, tmp_path):
    env, rt, state, shas, records = override_rig(rig, tmp_path)
    env["FIXTURE_LOCK_RECORDS"] = str(records)
    try:
        result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    finally:
        records.chmod(0o700)
    assert result.returncode == 7, result
    assert "release record could not be written" in result.stdout
    assert "override evidence incomplete (exit 7): release record not written" in result.stdout
    assert not list(records.glob("*.json")) and len(fact_calls(state)) == 1
    assert json.loads(state.read_text())["restarts"] == [shas["target"]]


def test_override_rollback_unaffected(rig, tmp_path):
    # The restored prior may lack the verb: the rollback keeps 4, never 7 or released.
    env, rt, state, shas, records = override_rig(rig, tmp_path, mode="putback", fact="unsupported")
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 4 and "PRIOR RESTORED" in result.stdout, result
    assert "override evidence incomplete (exit 4)" in result.stdout
    assert git(rt, "rev-parse", "HEAD") == shas["prior"]
    record = only_record(records)
    assert record["outcome"] == "put_back" and record["exit_code"] == 4
    assert record["restart_windows"]["outcome"] == "overridden"
    assert record["restart_windows"]["override_fact"] == "failed" and len(fact_calls(state)) == 1


def test_override_probe_failure_keeps_6(rig, tmp_path):
    env, rt, state, shas, records = override_rig(rig, tmp_path, fact="sink")
    env.update({PREFIX + "PROBE_TARGET": "fixture:probe", "FIXTURE_PROBE_FAIL": "1"})
    result = invoke(env, shas["target"], "--override-windows", "urgent fix")
    assert result.returncode == 6, result
    assert "override evidence incomplete (exit 6)" in result.stdout
    assert only_record(records)["exit_code"] == 6


def test_bootstrap_paths_check_before_mutation(rig, tmp_path):
    env, rt, state, shas = rig
    # No running pid: the put-back path would check out and bootstrap.
    git(rt, "checkout", "-q", "--detach", shas["target"])
    change(state, pid=None, serving=None, loaded=False, windows="live")
    result = invoke(env, shas["prior"])
    assert result.returncode == 2 and "live restart windows" in result.stdout, result
    assert git(rt, "rev-parse", "HEAD") == shas["target"] and "calls" not in json.loads(state.read_text())
    git(rt, "checkout", "-q", "--detach", shas["prior"])
    change(state, pid=100, serving=shas["prior"], loaded=True)
    # Preimage path: bootout, clone and bootstrap never start.
    env2, rt2, state2, shas2, records, calls = preimage_rig(rig, tmp_path)
    change(state2, windows="live")
    result = invoke(env2, shas2["target"])
    assert result.returncode == 2 and "live restart windows" in result.stdout, result
    assert "calls" not in json.loads(state2.read_text()) and not (tmp_path / "preimage").exists()
    clean_prior(rt2, state2, shas2["prior"])


def test_preflight_sets_no_spawn_freeze(rig, tmp_path):
    env, rt, state, shas = rig
    result = invoke(env, shas["target"])
    assert result.returncode == 0, result
    assert orch_calls(state) == [["restart-windows", "--json", "--timeout", "10"]]
    assert "--override-windows" not in result.stdout and "override evidence" not in result.stdout
    for script in ("plain_release.sh", "helper_release.py", "restart_windows.py"):
        text = (DEPLOY / script).read_text()
        assert "spawn-freeze" not in text and "spawn_freeze" not in text and "v2_spawn_admission_hold" not in text
    comment = (DEPLOY.parent / "store.py").read_text()
    assert "Only `agent-orch spawn-freeze`" in comment and "the deployer clears it" not in comment


OLD_CLI = """
import argparse
parser = argparse.ArgumentParser(prog="agent-orch")
sub = parser.add_subparsers(dest="command", required=True)
for name in ("tell", "report", "notify", "spawn-freeze"):
    sub.add_parser(name)
parser.parse_args()
"""


@pytest.mark.parametrize("override", [False, True])
def test_old_cli_without_restart_windows_is_unsupported_not_unreadable(rig, tmp_path, override):
    env, rt, state, shas = rig
    old = tmp_path / "old-agent-orch"
    executable(old, OLD_CLI)
    env[PREFIX + "AGENT_ORCH"] = str(old)
    records = tmp_path / "records"
    records.mkdir()
    env[PREFIX + "RECORD_DIR"] = str(records)
    result = invoke(env, shas["target"], *(["--override-windows", "urgent fix"] if override else []))
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    assert "restart windows unsupported" in result.stdout and "predates restart-windows" in result.stderr
    assert only_record(records)["restart_windows"]["outcome"] == "unsupported"


SINK_NOT_READY = json.dumps({"type": "restart.override_fact.error", "error_code": "restart_override_sink_unavailable"})


@pytest.mark.parametrize("code,reply,calls", [
    (1, SINK_NOT_READY, 2),  # each answer takes 25 s: the minute ends the asking, not a count
    (75, '{"error_code": "busy"}', 1),
    (1, '{"error_code": "other", "error": "restart_override_sink_unavailable"}', 1),
    (1, "restart_override_sink_unavailable", 1),
    (1, "", 1),
])
def test_override_fact_asks_again_only_for_the_alert_store_and_within_a_minute(monkeypatch, code, reply, calls):
    from deploy import restart_windows
    now, asked = [0.0], []

    def slow(args, timeout):
        asked.append((int(args[args.index("--timeout") + 1]), timeout))
        now[0] += min(25, timeout)
        return subprocess.CompletedProcess(args, code, reply, "")
    monkeypatch.setattr(restart_windows, "run_cli", slow)
    monkeypatch.setattr(restart_windows.subprocess, "run", lambda *a, **k: now.__setitem__(0, now[0] + 5))
    assert restart_windows.fact("a" * 40, "2026-12-13T05:00:00Z", "why", clock=lambda: now[0]) == code
    assert len(asked) == calls and asked[0] == (30, 60) and now[0] <= 60


def test_default_cli_is_the_tooling_checkouts_own(monkeypatch):
    from deploy import restart_windows
    monkeypatch.delenv(PREFIX + "AGENT_ORCH", raising=False)
    command, env = restart_windows.agent_orch()
    assert command[1:] == ["-m", "agent_orch.cli"]
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(DEPLOY.parents[1] / "agent-orch")
    shown = subprocess.run([*command, "restart-windows", "--help"], env=env, capture_output=True, text=True, timeout=30)
    assert shown.returncode == 0 and "--record-override" in shown.stdout, shown


# Peers follow the release: the daemon's own machines file names remote satellites, so the pin moves last.
PIN_KEYS = ("event_push.target_sha", "event_push.target_sha.previous")


def pin_evidence(sha):
    return {"schema": "pentacle.v2.gate-evidence.v1", "gate": "merge", "sha": sha,
            "source": {"sha_before": sha, "sha_after": sha, "clean_before": True, "clean_after": True},
            "tiers": [{"tier": "unit", "passed": True}, {"tier": "smoke", "passed": True}], "passed": True}


def store_kv(db, writes=()):
    import asyncio
    from store import Store

    async def go():
        store = Store(str(db))
        store.start()
        try:
            for key, value in writes:
                await store.put(key, value)
            return {key: await store.get(key) for key in PIN_KEYS}
        finally:
            store.stop()
    return asyncio.run(go())


def pin_rig(rig, tmp_path, peers=("peer-a",), optional=()):
    import time
    env, rt, state, shas = rig
    machines = tmp_path / "daemon-machines.json"
    machines.write_text(json.dumps({"machines": [{"name": "local"}, *(
        {"name": host, "ssh_target": host, "smoke_optional": host in optional} for host in peers)]}))
    db = tmp_path / "state/sessions.db"
    db.parent.mkdir()
    online = [host for host in peers if host not in optional]
    store_kv(db, [(PIN_KEYS[0], shas["prior"]), *((f"event_push.runtime.{host}", json.dumps({
        "sha": shas["prior"], "incarnation": "boot-prior", "admitted": True, "observed_at": "fixture",
        "observed_at_epoch": time.time(), "recovery_pending": 0, "recovery_gaps": []})) for host in online)])
    plist = Path(env["HOME"]) / "Library/LaunchAgents/demo.daemon.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(plistlib.dumps({"ProgramArguments": ["daemon", "--db", str(db)], "EnvironmentVariables": {
        "PATH": "/usr/bin", "PENTACLE_MACHINES_FILE": str(machines)}}))
    gate = tmp_path / "gate.json"
    gate.write_text(json.dumps(pin_evidence(shas["target"])))
    records = tmp_path / "records"
    records.mkdir()
    for name in ("PENTACLE_MACHINES_FILE", "PENTACLE_MACHINES_JSON", "PENTACLE_SATELLITE_HOSTS"):
        env.pop(name, None)
    import site  # the fixture HOME hides the interpreter's user site; the pin tool imports the store
    env.update({PREFIX + "GATE_EVIDENCE": str(gate), PREFIX + "RECORD_DIR": str(records),
                "FIXTURE_PIN_FOLLOWERS": ",".join(online), "PYTHONUSERBASE": site.getuserbase()})
    return env, rt, state, shas, db, machines, gate, records


def test_release_moves_the_peer_pin_last(rig, tmp_path):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    result = invoke(env, shas["target"])
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    assert store_kv(db) == {PIN_KEYS[0]: shas["target"], PIN_KEYS[1]: shas["prior"]}
    [call] = json.loads(state.read_text())["pin_calls"]
    assert call["serving"] == shas["target"] and call["machines"] == str(machines)
    assert call["argv"][:6] == ["--db", str(db), "--stage", shas["target"], "--gate-evidence", str(gate)]
    record = only_record(records)
    assert record["exit_code"] == 0 and record["pin"]["status"] == "PASS"
    assert record["pin"]["readback"] == shas["target"]


def test_release_pin_resolves_the_test_profile_with_the_runtime_checkout_settings(rig, tmp_path):
    """The runtime checkout the daemon serves from has host-local settings the tooling tree does not share."""
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    local = rt / "services/_shared/spawn_defaults.local.json"
    local.write_text(json.dumps({"schema_version": 1, "max_live_seats_per_commissioner": 5}))
    tooling = DEPLOY.parent.parent / "_shared/spawn_defaults.local.json"  # absent, or this host's own file
    if tooling.exists() and tooling.read_bytes() == local.read_bytes():
        pytest.skip("this checkout's spawn_defaults.local.json equals the runtime fixture's, so no drift to resolve")
    env["FIXTURE_PIN_DRIFT"] = "1"
    result = invoke(env, shas["target"])
    assert result.returncode == 0 and "RELEASED" in result.stdout, result
    assert store_kv(db)[PIN_KEYS[0]] == shas["target"]
    [call] = json.loads(state.read_text())["pin_calls"]
    assert call["argv"][-2:] == ["--runtime-settings-dir", str(rt / "services/_shared")]
    assert only_record(records)["pin"]["status"] == "PASS"
    assert git(rt, "status", "--porcelain") == ""


def test_no_satellites_means_no_pin_and_no_evidence(rig, tmp_path):
    env, rt, state, shas = rig
    assert invoke(env, shas["target"]).returncode == 0
    assert "pin_calls" not in json.loads(state.read_text())


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("bad", ["missing", "other_sha", "failing"])
def test_peer_pin_evidence_refuses_before_any_change(rig, tmp_path, bad, dry):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    if bad == "missing":
        del env[PREFIX + "GATE_EVIDENCE"]
    else:
        gate.write_text(json.dumps({**pin_evidence(shas["prior" if bad == "other_sha" else "target"]),
                                    "passed": bad != "failing"}))
    result = invoke(env, shas["target"], *(["--dry-run"] if dry else []))
    assert result.returncode == 2 and "REFUSED" in result.stdout and "gate evidence" in result.stdout, result
    clean_prior(rt, state, shas["prior"])
    assert store_kv(db)[PIN_KEYS[0]] == shas["prior"]


def test_dry_run_checks_the_pin_inputs_without_moving_the_pin(rig, tmp_path):
    env, rt, state, shas, db, *_ = pin_rig(rig, tmp_path)
    result = invoke(env, shas["target"], "--dry-run")
    assert result.returncode == 0 and "peers: peer-a" in result.stdout, result
    clean_prior(rt, state, shas["prior"])
    assert store_kv(db) == {PIN_KEYS[0]: shas["prior"], PIN_KEYS[1]: None}


def test_offline_optional_peer_never_holds_the_release(rig, tmp_path):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path, peers=("peer-a", "laptop"),
                                                                optional=("laptop",))
    result = invoke(env, shas["target"])
    assert result.returncode == 0 and "pending: laptop" in result.stdout, result
    assert store_kv(db)[PIN_KEYS[0]] == shas["target"]
    pin = only_record(records)["pin"]
    assert pin["status"] == "PARTIAL" and pin["pending"] == ["laptop"]


def test_pin_failure_keeps_the_release_serving_and_exits_8(rig, tmp_path):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    env.update(FIXTURE_PIN_FOLLOWERS="", FIXTURE_PIN_DEADLINE="0.3")
    result = invoke(env, shas["target"])
    assert result.returncode == 8 and "peer pin failed" in result.stdout, result
    observed = json.loads(state.read_text())
    assert observed["serving"] == shas["target"] and observed["restarts"] == [shas["target"]]
    assert git(rt, "rev-parse", "HEAD") == shas["target"]
    record = only_record(records)
    assert record["outcome"] == "released" and record["exit_code"] == 8 and record["pin"]["status"] == "failed"
    assert store_kv(db)[PIN_KEYS[0]] == shas["target"]  # left staged for inspection, never restaged blindly


def test_putback_rolls_the_peer_pin_back_with_the_release(rig, tmp_path):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    assert invoke(env, shas["target"]).returncode == 0
    change(state, pid=None)
    gate.write_text(json.dumps(pin_evidence(shas["prior"])))
    result = invoke(env, shas["prior"])
    assert result.returncode == 0 and "PUT BACK" in result.stdout, result
    assert store_kv(db)[PIN_KEYS[0]] == shas["prior"]
    calls = json.loads(state.read_text())["pin_calls"]
    assert [call["argv"][2] for call in calls] == ["--stage", "--rollback"]
    assert calls[1]["serving"] == shas["prior"]


def test_putback_leaves_a_pin_it_did_not_move(rig, tmp_path):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    git(rt, "checkout", "-q", "--detach", shas["target"])
    change(state, pid=None, serving=shas["target"])
    del env[PREFIX + "GATE_EVIDENCE"]
    result = invoke(env, shas["prior"])
    assert result.returncode == 0 and "PUT BACK" in result.stdout, result
    assert "pin_calls" not in json.loads(state.read_text())
    assert store_kv(db)[PIN_KEYS[0]] == shas["prior"]


def test_interrupt_during_the_pin_still_records_the_release(rig, tmp_path):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    env["FIXTURE_PIN_INTERRUPT"] = "1"
    result = invoke(env, shas["target"])
    assert result.returncode == 8 and "peer pin failed" in result.stdout, result
    assert json.loads(state.read_text())["serving"] == shas["target"]
    record = only_record(records)
    assert record["outcome"] == "released" and record["pin"]["status"] == "failed"
    assert store_kv(db)[PIN_KEYS[0]] == shas["prior"]


def test_a_peer_with_recovery_gaps_keeps_the_old_pin(rig, tmp_path):
    """A gapped satellite never self-updates; moving the pin would only make it deaf."""
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    import time
    store_kv(db, [("event_push.runtime.peer-a", json.dumps({
        "sha": shas["prior"], "incarnation": "boot-prior", "admitted": True, "observed_at": "fixture",
        "observed_at_epoch": time.time(), "recovery_pending": 0, "recovery_gaps": [{"reason": "checkpoint_corrupt"}]}))])
    result = invoke(env, shas["target"])
    assert result.returncode == 8 and "recovery gaps" in result.stderr, result
    assert json.loads(state.read_text())["serving"] == shas["target"]
    assert store_kv(db) == {PIN_KEYS[0]: shas["prior"], PIN_KEYS[1]: None}


def test_quota_only_partial_is_a_pin_failure_without_the_zero_gaps_proof(rig, tmp_path):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path)
    env["FIXTURE_PIN_QUOTA"] = "1"
    result = invoke(env, shas["target"])
    assert result.returncode == 8 and "peer pin failed" in result.stdout, result
    pin = only_record(records)["pin"]
    assert pin["status"] == "failed" and pin["quota_exhausted"]


def obligation(db, host):
    import sqlite3
    row = sqlite3.connect(db).execute("SELECT v FROM kv WHERE k=?", ("event_push.obligation." + host,)).fetchone()
    return json.loads(row[0]) if row else None


@pytest.mark.parametrize("dry", [False, True])
def test_awake_gapped_optional_peer_never_vetoes_and_its_gaps_are_carried(rig, tmp_path, dry):
    import time
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path, peers=("peer-a", "laptop"),
                                                                optional=("laptop",))
    gaps = [{"stream_id": "laptop:placeholder", "reason": "source_file_replaced"}]
    store_kv(db, [("event_push.runtime.laptop", json.dumps({
        "sha": shas["prior"], "target_sha": shas["prior"], "incarnation": "laptop-boot", "admitted": True,
        "observation_generation": "g1", "observed_at": "fixture", "observed_at_epoch": time.time(),
        "useful_events": 0, "recovery_pending": 0, "recovery_gaps": gaps}))])
    result = invoke(env, shas["target"], *(["--dry-run"] if dry else []))
    if dry:  # the dry run stays read-only
        assert result.returncode == 0 and obligation(db, "laptop") is None, result
        assert store_kv(db)[PIN_KEYS[0]] == shas["prior"]
        return
    assert result.returncode == 0 and "laptop=open_obligation" in result.stdout, result
    assert store_kv(db)[PIN_KEYS[0]] == shas["target"]
    pin = only_record(records)["pin"]
    assert pin["status"] == "PARTIAL" and pin["reasons"] == {"laptop": "open_obligation"}
    assert pin["recovery_required"] == ["laptop"] and pin["obligations"]["laptop"]["gaps"] == 1
    assert (obligation(db, "laptop") or {}).get("gaps") == gaps


def _partial(target, **change):
    result = {"action": "stage", "status": "PARTIAL", "readback": target, "target_sha": target,
              "pending": ["laptop"], "quota_exhausted": [], "recovery_required": [], "obligations": {"laptop": None},
              "optional": {"pending": [], "failed": {"laptop": "contradictory"}, "delivered": []},
              "reasons": {"laptop": "contradictory"}}
    return {**result, **change}


RECORD_ENTRY = {"sha256": "0" * 64, "gaps": 0, "undrained": 0, "unparsed": 0, "pins": 1, "pending": None}


def _open(target, entry):
    return _partial(target, reasons={"laptop": "open_obligation"}, recovery_required=["laptop"],
                    optional={"pending": ["laptop"], "failed": {}, "delivered": []}, obligations=entry)


def _delivered(target, entry):
    return _partial(target, status="PASS", pending=[], reasons={"laptop": "delivered"}, obligations=entry,
                    optional={"pending": [], "failed": {}, "delivered": ["laptop"]})


@pytest.mark.parametrize("case, rc, expect", [
    ("optional_failure_is_explicit", 2, "PARTIAL"),
    ("no_optional_block", 2, "failed"),
    ("unknown_reason", 2, "failed"),
    ("recovery_required_mismatch", 2, "failed"),
    ("pending_mismatch", 2, "failed"),
    ("quota", 2, "failed"),
    ("pass_with_pending", 0, "failed"),
    ("partial_status_pass", 2, "failed"),
    ("open_obligation_before_any_record", 2, "PARTIAL"),  # e.g. undrained rows that appeared after the move
    ("open_obligation_missing_entry", 2, "failed"),
    ("delivered_without_record", 0, "PASS"),
    ("delivered_with_record", 0, "failed"),
    ("delivered_missing_entry", 0, "failed"),
])
def test_pin_result_parse_is_strict_and_optional_failures_stay_visible(rig, tmp_path, case, rc, expect):
    env, rt, state, shas, db, machines, gate, records = pin_rig(rig, tmp_path, peers=("peer-a", "laptop"),
                                                                optional=("laptop",))
    target = shas["target"]
    result = {
        "optional_failure_is_explicit": _partial(target),
        "no_optional_block": {k: v for k, v in _partial(target).items() if k != "optional"},
        "unknown_reason": _partial(target, reasons={"laptop": "asleep"},
                                   optional={"pending": [], "failed": {"laptop": "asleep"}, "delivered": []}),
        "recovery_required_mismatch": _partial(target, recovery_required=["laptop"]),
        "pending_mismatch": _partial(target, pending=[]),
        "quota": _partial(target, quota_exhausted=[{"class": "untested", "reason": "quota_exhausted"}]),
        "pass_with_pending": _partial(target, status="PASS"),
        "partial_status_pass": _partial(target, status="PASS"),
        "open_obligation_before_any_record": _open(target, {"laptop": None}),
        "open_obligation_missing_entry": _open(target, {}),
        "delivered_without_record": _delivered(target, {"laptop": None}),
        "delivered_with_record": _delivered(target, {"laptop": RECORD_ENTRY}),
        "delivered_missing_entry": _delivered(target, {}),
    }[case]
    env.update(FIXTURE_PIN_RESULT=json.dumps(result), FIXTURE_PIN_RC=str(rc))
    run = invoke(env, target)
    pin = only_record(records)["pin"]
    if expect != "failed":
        assert run.returncode == 0 and f"laptop={result['reasons']['laptop']}" in run.stdout, run
        assert pin["status"] == expect and pin["optional"] == result["optional"]
    else:
        assert run.returncode == 8 and "peer pin failed" in run.stdout, run
        assert pin["status"] == "failed"
