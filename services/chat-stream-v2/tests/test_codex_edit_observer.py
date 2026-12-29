"""Managed Codex hooks, without a provider login or an operator account."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import tomllib

import pytest

import launch
from provider_accounts import Binding
from test_edit_gate import repo, request
from test_no_connectors import HOST, RESUME_ID, _claude
from test_work_attendance import accept
from test_work_lane_assignment import env, item
from tools.edit_gate import repositories
from work_edit_gate import EditGate


def launched(tmp_path, route):
    # As in the Claude launch test, capture the actual executable's argv and environment.
    executable = str(_claude(tmp_path))
    machine = launch.local_machine(HOST, cwd=str(tmp_path), codex_bin=executable,
                                   agent_orch_bin_dir=str(tmp_path))
    home = tmp_path / 'login'
    home.mkdir()
    account = Binding('codex', 'example', HOST, str(home), 'login-a', 'profile-a', executable,
                      '0.171.0', 'macos') if route != 'bare' else None
    memory = tmp_path / 'memory'
    memory.mkdir()
    extra = {'memory_root': memory}
    if route == 'peer':
        helper = tmp_path / 'helper release'
        (helper / 'tools').mkdir(parents=True)
        shutil.copy(Path(launch.__file__).parent / 'tools/edit_gate.py', helper / 'tools')
        shutil.copy(Path(launch.__file__).parent / 'tools/search_root_guard.py', helper / 'tools')
        extra = {'peer_helper': {'python': sys.executable, 'script': str(helper / 'remote.py')}}
    if route == 'resume':
        extra.update(resume_session_id=RESUME_ID,
                     resume_jsonl_path=str(Path(account.transcript_root) / f'rollout-{RESUME_ID}.jsonl'))
    plan = launch.build_launch(machine, provider='codex', tmux_session='seat', launch_model=None,
                               launch_effort=None, account_binding=account, **extra)
    subprocess.run(['/bin/sh', '-c', plan.command], check=True, env={'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin'})
    argv, environ = json.loads((tmp_path / 'seen.json').read_text())
    assert '--dangerously-bypass-hook-trust' not in argv
    settings = tomllib.loads('\n'.join(a for a in argv if a.startswith('hooks.')))
    assert 'hooks' in settings
    hooks = settings['hooks']
    assert len(hooks['state']) == len(hooks['PreToolUse'])
    assert all(k.startswith('/<session-flags>/config.toml:pre_tool_use:') for k in hooks['state'])
    return hooks['PreToolUse'], environ


def call(command, environ, event):
    return subprocess.run(['/bin/sh', '-c', command], input=json.dumps(event), text=True, env=environ,
                          capture_output=True, timeout=6)


def event(root, tool, command):
    return dict(hook_event_name='PreToolUse', cwd=str(root), tool_name=tool, tool_input=dict(command=command))


@pytest.mark.parametrize('route', ['account', 'bare', 'peer', 'resume'])
def test_observer_reaches_cli_and_cannot_refuse(tmp_path, route):
    hooks, environ = launched(tmp_path, route)
    tree = repo(tmp_path / 'code')
    cli = tmp_path / 'agent-orch'
    log = tmp_path / 'seen'
    cli.write_text(f'''#!{sys.executable}
import sys
if '--memory-root' in sys.argv:
    print({str(tmp_path / 'memory')!r})
else:
    with open({str(log)!r}, 'a') as f: print(sys.stdin.read(), file=f)
    print('{{"type":"work.edit.check.ok","decision":"refuse","mode":"enforce","message":"No"}}')
''')
    cli.chmod(0o700)
    observer, = [entry for entry in hooks if re.fullmatch(entry['matcher'], 'apply_patch')]
    command = observer['hooks'][0]['command']
    assert re.fullmatch(observer['matcher'], 'Bash')
    for data in (event(tree, 'apply_patch', '*** Begin Patch\n*** Add File: a\n+private text\n*** End Patch\n'),
                 event(tree, 'Bash', 'printf private > b'), event(tree, 'Bash', 'cat a'),
                 event(tmp_path / 'memory', 'Bash', 'printf private > c')):
        result = call(command, environ, data)
        assert (result.returncode, result.stdout, result.stderr) == (0, '', '')
    assert [json.loads(s) for s in log.read_text().splitlines()] == [
        dict(route='codex', trees=[['example.org/team/code']], cause=None)] * 2
    for key in ('PENTACLE_HOOK_DIR', 'PENTACLE_HOOK_PYTHON'):
        result = call(command, environ | {key: str(tmp_path / 'missing')}, data)
        assert (result.returncode, result.stdout, result.stderr) == (0, '', '')


@pytest.mark.parametrize('cmd', ['printf text > "some file"', 'cat >> a', 'echo x | tee a',
                                 'sed -i s/a/b/ file', 'touch a', 'cp ../file a', 'rm a', 'mv a b'])
def test_explicit_write_paths(tmp_path, cmd):
    tree = repo(tmp_path / 'code')
    assert list(repositories(event(tree, 'Bash', cmd), tmp_path / 'memory', time.monotonic()+4)) == [tree]


@pytest.mark.parametrize('cmd', ['cat a', 'git status', 'echo "a > b"', 'echo x 2>/dev/null',
                                 'rg word .', 'printf ok > "$UNKNOWN"', 'echo ok >&2'])
def test_reads_or_unknown_targets_are_not_edits(tmp_path, cmd):
    tree = repo(tmp_path / 'code')
    assert not repositories(event(tree, 'Bash', cmd), tmp_path / 'memory', time.monotonic()+4)


def test_patch_counts_destinations_once_and_excludes_memory(tmp_path):
    a, b = repo(tmp_path / 'a'), repo(tmp_path / 'b')
    memory = repo(tmp_path / 'memory')
    patch = ('*** Begin Patch\n*** Update File: a/old\n*** Move to: b/new\n@@\n-x\n+y\n'
             '*** Delete File: a/extra\n*** Add File: memory/spec.md\n+entry\n*** End Patch\n')
    assert list(repositories(event(tmp_path, 'apply_patch', patch), memory, time.monotonic()+4)) == [a, b]


@pytest.mark.asyncio
@pytest.mark.parametrize('role', [None, 'qa', 'planner', 'lead'])
async def test_codex_flag_is_observation_only(env, tmp_path, caplog, role):
    spec = item(env.root, 'example__change')
    await accept(env.store, env.root / 'work/in_progress/example__change', spec)
    gate = EditGate(env.store, env.root)
    gate.path = tmp_path / 'edit-gate.mode'
    gate.path.write_text('enforce')
    caplog.set_level('INFO', logger='chat_streamd_v2.edit_gate')
    row = await env.store.open_session(HOST, 'writer', provider='codex', role=role)
    seat = (HOST + ':writer', row['session_generation'])
    answer = await gate.check(request(seat, route='codex'))
    assert answer == dict(type='work.edit.check.ok', mode='observe', reason='no_item', decision='allow')
    assert gate.counts['codex.would_refuse'] == 1
    first = json.loads(caplog.records[-1].getMessage().split('edit_gate ')[1])
    assert first['receipt'] and first['outcome'] == 'would_refuse'
    for actor, fields in [(seat, dict(cause='repository_unknown')), ((seat[0], 'old'), {}),
                          (seat, dict(trees=[[]]))]:
        assert (await gate.check(request(actor, route='codex', **fields)))['decision'] == 'allow'
    assert gate.counts['codex.would_refuse'] == 1
    assert (await gate.check(request(seat)))['decision'] == 'allow'


def test_review_counts_distinct_confirmed_receipts_only():
    from tools.count_codex_edits import counts
    def line(key, route='codex'):
        return 'INFO chat_streamd_v2.edit_gate edit_gate ' + json.dumps(dict(route=route, outcome='would_refuse', receipt=key))
    assert counts([line('a'), line('b'), line('a'), line('c', 'bare'), 'noise'],
                  ['a', 'a', 'c']) == dict(flagged=2, legitimate=1, unmatched=1)


@pytest.mark.asyncio
async def test_codex_counts_only_until_the_item_starts(env):
    from test_lanes_foundation_phase_b import at_stage
    spec = at_stage(env.root, 'example__assigned', 'analysis')
    folder = env.root / 'work/analysis/example__assigned'
    gate = EditGate(env.store, env.root)
    row = await env.store.open_session(HOST, 'assigned', provider='codex', role='lead', assigned_spec_id=spec)
    msg = request((HOST + ':assigned', row['session_generation']), route='codex')
    assert (await gate.check(msg))['reason'] == 'index_unavailable'
    await accept(env.store, folder, spec)
    assert (await gate.check(msg))['reason'] == 'not_started'
    dest = env.root / 'work/in_progress/example__assigned'
    dest.parent.mkdir(exist_ok=True)
    folder.rename(dest)
    await accept(env.store, dest, spec)
    assert (await gate.check(msg))['reason'] == 'in_progress'
    assert gate.counts['codex.would_refuse'] == 1


@pytest.mark.parametrize('cmd', ['cat <<EOF >file\ntext\nEOF', 'cd code && printf ok >file',
                                 'echo ok >file; cat <file', 'echo ok | tee -a file'])
def test_shell_redirects_and_directory(tmp_path, cmd):
    tree = repo(tmp_path / 'code')
    cwd = tmp_path if cmd.startswith('cd ') else tree
    assert list(repositories(event(cwd, 'Bash', cmd), tmp_path / 'memory', time.monotonic()+4)) == [tree]


@pytest.mark.parametrize('route', ['account', 'bare', 'peer', 'resume'])
def test_same_command_protections_as_claude(tmp_path, route):
    from test_search_root_guard import run_guard
    hooks, environ = launched(tmp_path, route)
    guard, = [row for row in hooks if re.fullmatch(row['matcher'], 'Bash')
              and not re.fullmatch(row['matcher'], 'apply_patch')]
    command = guard['hooks'][0]['command']
    for text, expected in [('find / -name target', 2), ('rg --files /', 2), ('find . -name target', 0),
                           ('plutil -extract key json file.plist', 2), ('plutil -extract key json -o - file.plist', 0)]:
        data = event(tmp_path, 'Bash', text)
        actual = call(command, environ, data)
        reference = run_guard(json.dumps(data), str(tmp_path))
        assert actual.returncode == reference.returncode == expected
        assert actual.stderr == reference.stderr
    missing = call(command, environ | {'PENTACLE_HOOK_DIR': str(tmp_path / 'gone')}, data)
    assert missing.returncode != 2


@pytest.mark.parametrize('provider', ['codex', 'claude'])
def test_account_seat_protects_default_server_without_tmux(tmp_path, provider):
    executable = str(_claude(tmp_path))
    machine = launch.local_machine(HOST, cwd=str(tmp_path), codex_bin=executable, claude_bin=executable,
                                   agent_orch_bin_dir=str(tmp_path))
    home = tmp_path / 'account'
    home.mkdir()
    account = Binding(provider, 'example', HOST, str(home), 'login-a', 'profile-a', executable,
                      '0.171.0' if provider == 'codex' else '2.1.321', 'macos')
    plan = launch.build_launch(machine, provider=provider, tmux_session='seat', launch_model=None,
                               launch_effort=None, account_binding=account)
    subprocess.run(['/bin/sh', '-c', plan.command], check=True,
                   env={'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin', 'TMUX': 'discarded'})
    _, environ = json.loads((tmp_path / 'seen.json').read_text())
    assert environ['AGENT_ORCH_STREAM_ID'] == 'localhost:seat'
    assert 'TMUX' not in environ
    guard = tmp_path / 'tmux'
    shutil.copy(Path(launch.__file__).resolve().parents[1] / 'agent-orch/deploy/bin/tmux', guard)
    assert shutil.which('tmux', path=environ['PATH']) == str(guard)
    fake = tmp_path / 'real-tmux'
    fake.write_text('#!/bin/sh\necho called > "$MARK"\nexit 42\n')
    fake.chmod(0o700)
    mark = tmp_path / 'called'
    environ.update(PENTACLE_REAL_TMUX=str(fake), MARK=str(mark))
    assert subprocess.run([guard, 'kill-server'], env=environ).returncode == 64
    assert not mark.exists()
    for option, value in [('-L', 'fixture'), ('-S', str(tmp_path / 'sock'))]:
        assert subprocess.run([guard, option, value, 'kill-server'], env=environ).returncode == 42
    assert subprocess.run([fake, 'list-sessions'], env=environ).returncode == 42
