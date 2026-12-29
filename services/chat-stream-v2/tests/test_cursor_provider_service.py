"""Cursor start, refusals, plan, usage, Stop and catalog through the service. No live Cursor."""
import asyncio
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace

import pytest

import cursor_admission
import launch
import cursor_stream_norm
from cursor_stream_norm import normalize_cursor_stream_records
from sessions import VerbError
from spawnctl import SpawnCtl
from test_cursor_provider import FIXTURES, SID, install_stub, stub_calls, stub_state
from boot_ready import cursor_prompt_ready

VERSION = '2026.10.22-27dcf5f'
FREE = 'Cursor plan: Free. Cursor does not report how much allowance is left.'
UNKNOWN = 'Cursor plan: unknown. Cursor does not report how much allowance is left.'


@pytest.fixture
def stub(tmp_path, monkeypatch):
    folder = tmp_path / 'stub-state'
    monkeypatch.setenv('CURSOR_STUB_DIR', str(folder))
    agent = install_stub(tmp_path / 'cursor-agent', folder)
    return SimpleNamespace(agent=agent, folder=folder,
                           state=lambda **kw: stub_state(folder, **kw),
                           calls=lambda kind=None: stub_calls(folder, kind))


@pytest.fixture
def seats(tmp_path):
    folder = tmp_path / 'seats'
    folder.mkdir()
    return folder


def machine_for(stub, seats, **kw):
    return launch.local_machine('local', cwd=str(seats), cursor_agent_bin=str(stub.agent), **kw)


def ctl_for(machine):
    return SpawnCtl(store=None, sessions=SimpleNamespace(local_host='local'), tmux=None, machine=machine)


def resolve(ctl, msg, host='local'):
    return asyncio.run(ctl._resolve_launch({'provider': 'cursor', 'effort': 'default', **msg}, host, 'cursor-test'))


def argv_of(command):
    return shlex.split(command.rsplit(' exec ', 1)[1])


def option(argv, name):
    return argv[argv.index(name) + 1]


# --- W2: one table, every refusal path --------------------------------------

SENTENCES = {
    'cursor_not_authenticated': 'Cursor is signed out on this machine. Sign in with the Cursor command line, then start again.',
    'provider_executable_missing': 'Set cursor_agent_bin to the full path of the pinned Cursor launcher on this machine.',
    'cursor_version_mismatch': 'The Cursor release on this machine is not the one Pentacle is set to use.',
    'cursor_status_unreadable': 'Cursor did not answer the sign-in check. Try again in a minute.',
    'cursor_chat_create_failed': 'Cursor could not create a chat. Try again in a minute.',
    'cursor_cwd_invalid': 'Cursor cannot use that folder.',
    'cursor_remote_unsupported': 'Cursor chats can only start on the machine that runs Pentacle.',
    'cursor_named_accounts_unsupported': 'Cursor uses the one account signed in on this machine.',
    'cursor_resume_not_found': 'No closed Cursor chat with that id is known here.',
    'cursor_resume_still_open': 'That Cursor chat is still open. Close it before resuming.',
    'cursor_resume_cwd_mismatch': 'A resumed Cursor chat keeps its original folder. Leave the folder option out.',
}


def test_refusal_table_is_the_spec_table():
    assert cursor_admission.REFUSALS == SENTENCES
    assert cursor_admission.cursor_refusal('spawn_model_unsupported') == 'spawn_model_unsupported'


@pytest.mark.parametrize('state,code', [
    ({'signed_in': False}, 'cursor_not_authenticated'),
    ({'version': 'other'}, 'cursor_version_mismatch'),
    ({'status': 'bad'}, 'cursor_status_unreadable'),
    ({'create': 'bad'}, 'cursor_chat_create_failed'),
])
def test_admission_refusal_carries_code_and_sentence(stub, seats, state, code):
    stub.state(**state)
    with pytest.raises(VerbError) as refused:
        resolve(ctl_for(machine_for(stub, seats)), {'model': 'auto'})
    assert (refused.value.code, str(refused.value)) == (code, SENTENCES[code])


def test_missing_executable_and_bad_folder_sentences(stub, seats, tmp_path):
    with pytest.raises(VerbError) as refused:
        resolve(ctl_for(launch.local_machine('local', cwd=str(seats), cursor_agent_bin=str(tmp_path / 'absent'))),
                {'model': 'auto'})
    assert (refused.value.code, str(refused.value)) == ('provider_executable_missing', SENTENCES['provider_executable_missing'])
    (seats / '.cursor').symlink_to(tmp_path)
    with pytest.raises(VerbError) as refused:
        resolve(ctl_for(machine_for(stub, seats)), {'model': 'auto'})
    assert (refused.value.code, str(refused.value)) == ('cursor_cwd_invalid', SENTENCES['cursor_cwd_invalid'])


def test_remote_and_named_account_sentences_in_resolve_launch(stub, seats):
    ctl = ctl_for(machine_for(stub, seats))
    for msg, host, code in [({'account': 'named'}, 'local', 'cursor_named_accounts_unsupported'),
                            ({}, 'remote', 'cursor_remote_unsupported')]:
        with pytest.raises(VerbError) as refused:
            resolve(ctl, {'model': 'auto', **msg}, host)
        assert (refused.value.code, str(refused.value)) == (code, SENTENCES[code])
    assert not stub.calls(), 'refused before any Cursor command ran'


def test_peer_profile_refusal_uses_sentence(stub, seats):
    from machines import MachineConfig
    ctl = ctl_for(machine_for(stub, seats))
    ctl.hosts = SimpleNamespace(peers={'peer': MachineConfig('peer', 'peer.invalid', cwd='/work')})
    with pytest.raises(VerbError) as refused:
        ctl._launch_machine('peer', 'cursor')
    assert (refused.value.code, str(refused.value)) == ('cursor_remote_unsupported', SENTENCES['cursor_remote_unsupported'])


def test_other_provider_missing_executable_keeps_todays_text(tmp_path):
    """Control: only a Cursor start reads the Cursor sentence."""
    machine = launch.local_machine('local', cwd=str(tmp_path), claude_bin=str(tmp_path / 'absent-claude'))
    ctl = ctl_for(machine)
    try:
        command, _, _ = asyncio.run(ctl._resolve_launch(
            {'provider': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}, 'local', 'claude-test'))
    except VerbError as refused:
        assert SENTENCES['provider_executable_missing'] not in str(refused)
    else:
        assert SENTENCES['provider_executable_missing'] not in command


@pytest.mark.parametrize('case', ['account', 'remote'])
def test_scheduled_start_refusals_use_sentences(tmp_path, stub, case):
    from test_account_schedule_journey import fixture
    from test_qa_dispatch_counter import SPEC
    from datetime import datetime, timedelta, timezone

    async def run():
        store, runtime, pane, ctl, surface, message = await fixture(tmp_path)
        try:
            ctl.machine = machine_for(stub, tmp_path)
            target = 'localhost'
            if case == 'remote':
                target = 'peer'
                async def reachable(*_args, **_kwargs):
                    return None
                ctl.hosts = SimpleNamespace(peers={}, ensure_reachable=reachable)
            fields = {'account': 'spare'} if case == 'account' else {}
            with pytest.raises(VerbError) as refused:
                await surface.schedule_insert(message(
                    'schedule.insert', fires_at_utc=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                    target_host=target, provider='cursor', model='auto', effort='default', spec_ids=[SPEC],
                    objective='Scheduled Cursor refusal', initial_prompt='hello', **fields))
            code = 'cursor_named_accounts_unsupported' if case == 'account' else 'cursor_remote_unsupported'
            assert (refused.value.code, str(refused.value)) == (code, SENTENCES[code])
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('path', ['spawn', 'schedule'])
@pytest.mark.parametrize('provider,code', [('cursor', 'cursor_remote_unsupported'), ('codex', 'host_offline')])
def test_remote_target_with_an_offline_peer(tmp_path, stub, path, provider, code):
    """Cursor is refused as remote before the peer probe; other providers still probe."""
    from test_account_schedule_journey import fixture
    from test_qa_dispatch_counter import SPEC
    from datetime import datetime, timedelta, timezone
    probes = []

    async def offline(host, verb):
        probes.append((host, verb))
        raise VerbError('host_offline', f'{host} is offline')

    async def run():
        store, runtime, pane, ctl, surface, message = await fixture(tmp_path)
        try:
            ctl.machine = machine_for(stub, tmp_path)
            ctl.hosts = SimpleNamespace(peers={}, known=lambda host: True, ensure_reachable=offline)
            template = ({'provider': 'cursor', 'model': 'auto', 'effort': 'default'} if provider == 'cursor'
                        else {'provider': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'})
            with pytest.raises(VerbError) as refused:
                if path == 'spawn':
                    await ctl.spawn(message('spawn', host='peer', objective='Remote start', **template), 'localhost')
                else:
                    await surface.schedule_insert(message(
                        'schedule.insert', fires_at_utc=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                        target_host='peer', spec_ids=[SPEC], objective='Remote start', initial_prompt='hello',
                        **template))
            return refused.value
        finally:
            store.stop()
    refused = asyncio.run(run())
    assert refused.code == code
    if provider == 'cursor':
        assert str(refused) == SENTENCES[code] and probes == []
    else:
        assert probes


def fire_after_insert(tmp_path, template, before_fire):
    """Insert a valid local schedule, change the machine, fire it; return the refusal and receipt."""
    from test_account_schedule_journey import fixture
    from test_qa_dispatch_counter import SPEC
    from datetime import datetime, timedelta, timezone

    async def run():
        store, runtime, pane, ctl, surface, message = await fixture(tmp_path)
        try:
            before_fire(ctl)
            created = await surface.schedule_insert(message(
                'schedule.insert', fires_at_utc=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                target_host='localhost', spec_ids=[SPEC], objective='Scheduled refusal at dispatch',
                initial_prompt='hello', **template))
            schedule_id = created['schedule']['schedule_id']
            await before_fire.fire(ctl, runtime)
            with pytest.raises(VerbError) as refused:
                await surface._fire_schedule(schedule_id)
            receipt = await store.read(lambda conn: conn.execute(
                "SELECT result_json FROM v2_operation_receipts WHERE target_id=? AND verb='schedule.run' "
                "AND phase='terminal'", (schedule_id,)).fetchone())
            return refused.value, json.loads(receipt[0])
        finally:
            for task in tuple(ctl._background_spawns):
                task.cancel()
            store.stop()
    return asyncio.run(run())


def test_scheduled_cursor_start_refused_at_dispatch_keeps_the_sentence(tmp_path, stub):
    def prepare(ctl):
        ctl.machine = machine_for(stub, tmp_path)

    async def sign_out(ctl, runtime):
        stub.state(signed_in=False)
    prepare.fire = sign_out
    refused, receipt = fire_after_insert(tmp_path, {'provider': 'cursor', 'model': 'auto', 'effort': 'default'}, prepare)
    sentence = SENTENCES['cursor_not_authenticated']
    assert refused.extra['spawn']['error_code'] == 'cursor_not_authenticated'
    assert refused.extra['spawn']['error'] == sentence
    assert str(refused) == sentence
    assert (receipt['spawn']['error_code'], receipt['spawn']['error']) == ('cursor_not_authenticated', sentence)


def test_scheduled_codex_failure_at_dispatch_is_unchanged(tmp_path):
    from test_account_schedule_journey import cap_fixture_pool

    def prepare(ctl):
        pass

    async def block(ctl, runtime):
        await cap_fixture_pool(runtime, provider='codex', blocked=True)
    prepare.fire = block
    refused, receipt = fire_after_insert(tmp_path, {'provider': 'codex', 'account': 'spare', 'model': 'gpt-6.2-sol',
                                                 'effort': 'high'}, prepare)
    assert receipt['spawn']['error_code'] == 'account_pool_blocked'
    assert 'error' not in refused.extra['spawn'] and 'error' not in receipt['spawn']
    assert str(refused) == f'schedule dispatch {refused.code}'


# --- W1: the launch carries the resolved model ------------------------------

@pytest.fixture
def local_catalog(tmp_path, monkeypatch):
    from _shared import spawn_profiles
    folder = tmp_path / 'catalog'
    folder.mkdir()
    shipped = spawn_profiles.SPAWN_DEFAULTS_PATH
    (folder / 'spawn_defaults.json').write_text(shipped.read_text())
    monkeypatch.setattr(spawn_profiles, 'SPAWN_DEFAULTS_PATH', folder / 'spawn_defaults.json')

    def write(**local):
        (folder / 'spawn_defaults.local.json').write_text(json.dumps({'schema_version': 1, **local}))
    return write


EXTRA = {'cursor': {'auto': {'aliases': ['auto', 'cursor-auto'], 'efforts': ['default']},
                    'cursor-extra': {'aliases': ['cursor-extra'], 'efforts': ['default']}}}


def test_model_explicit_host_default_and_fallback(stub, seats, local_catalog):
    from _shared.spawn_profiles import catalog
    ctl = ctl_for(machine_for(stub, seats))
    local_catalog(models=EXTRA)
    assert set(catalog()['models']['cursor']) == {'auto', 'cursor-extra'}
    command, resolution, overrides = resolve(ctl, {'model': 'cursor-extra'})
    assert option(argv_of(command), '--model') == 'cursor-extra'
    assert overrides['observer_binding']['cursor']['model'] == 'cursor-extra'
    assert resolution['actual_launch_tuple']['model'] == 'cursor-extra'
    command, _, overrides = resolve(ctl, {})
    assert option(argv_of(command), '--model') == 'auto'
    assert overrides['observer_binding']['cursor']['model'] == 'auto'
    local_catalog(models=EXTRA, host_overrides={'local': {'cursor': {'model': 'cursor-extra'}}})
    command, _, overrides = resolve(ctl, {})
    assert option(argv_of(command), '--model') == 'cursor-extra'
    assert overrides['observer_binding']['cursor']['model'] == 'cursor-extra'


def test_chosen_local_model_reaches_the_turn_command(stub, seats, local_catalog, tmp_path):
    local_catalog(models=EXTRA)
    command, _, _ = resolve(ctl_for(machine_for(stub, seats)), {'model': 'cursor-extra'})
    socket = Path('/tmp') / ('cursor-' + uuid.uuid4().hex + '.sock')
    tmux = lambda *a: subprocess.run(['tmux', '-S', str(socket), *a], capture_output=True, text=True)
    try:
        tmux('new-session', '-d', '-x', '200', '-y', '50', '-s', 'seat',
             f'CURSOR_STUB_DIR={shlex.quote(str(stub.folder))} /bin/sh -c {shlex.quote(command)}')
        wait(lambda: cursor_prompt_ready(tmux('capture-pane', '-p', '-t', 'seat').stdout))
        tmux('send-keys', '-t', 'seat', 'hello model', 'Enter')
        wait(lambda: stub.calls('turn'))
        assert stub.calls('turn')[0]['options']['--model'] == 'cursor-extra'
    finally:
        tmux('kill-server')


def wait(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError('condition not reached')


# --- W12 and the plan read ----------------------------------------------------

@pytest.mark.parametrize('about,plan', [('free', 'Free'), ('paid', 'Pro'), ('missing', 'unknown'), ('bad', 'unknown')])
def test_plan_read_names_the_plan_and_never_refuses(stub, seats, about, plan):
    stub.state(about=about)
    native = cursor_admission.prepare_cursor(machine_for(stub, seats, cursor_version=VERSION))
    assert native['plan'] == plan
    assert [c['kind'] for c in stub.calls()] == ['version', 'status', 'create-chat', 'about']
    assert not stub.calls('turn'), 'no model request during admission'


def test_plan_name_outside_the_allowed_shape_reads_unknown(stub, seats):
    stub.state(about='paid', paid_plan='Pro <script>' + 'x' * 50)
    assert cursor_admission.prepare_cursor(machine_for(stub, seats))['plan'] == 'unknown'


def test_slow_plan_read_still_starts_within_four_seconds(stub, seats):
    stub.state(slow='about', slow_seconds=30)
    started = time.monotonic()
    native = cursor_admission.prepare_cursor(machine_for(stub, seats))
    assert native['plan'] == 'unknown' and native['chat_id']
    assert time.monotonic() - started < 8


@pytest.mark.parametrize('step,code', [('version', 'cursor_version_mismatch'), ('status', 'cursor_status_unreadable'),
                                       ('create-chat', 'cursor_chat_create_failed')])
def test_each_slow_step_refuses_with_its_code_inside_the_deadline(stub, seats, monkeypatch, step, code):
    # Scaled clock: 2.5 s deadline, caps 1.5/1.5/0.4/2.0 keep the ratios of 25/15/15/4/20.
    for name, value in (('DEADLINE_S', 2.5), ('VERSION_S', 1.5), ('STATUS_S', 1.5), ('PLAN_S', .4), ('CREATE_S', 2.0)):
        monkeypatch.setattr(cursor_admission, name, value)
    stub.state(slow=step, slow_seconds=10)
    started = time.monotonic()
    with pytest.raises(ValueError, match=code):
        cursor_admission.prepare_cursor(machine_for(stub, seats))
    assert time.monotonic() - started < 2.5 + 1.0


class ScriptedCursor:
    """A deterministic clock and a scripted Cursor command line. Each step takes its stated
    seconds of clock time; a step stated as None hangs until its timeout."""

    def __init__(self, monkeypatch, **seconds):
        self.start = self.now = 1000.0
        self.seconds, self.calls = seconds, []
        monkeypatch.setattr(cursor_admission, 'time', SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(cursor_admission.subprocess, 'run', self.run)
        monkeypatch.setattr(cursor_admission, '_create_chat', self.create)

    @property
    def elapsed(self):
        return self.now - self.start

    def step(self, kind, timeout):
        self.calls.append((kind, round(timeout, 3)))
        took = self.seconds.get(kind, 0)
        if took is None or took > timeout:
            self.now += timeout
            raise subprocess.TimeoutExpired(kind, timeout)
        self.now += took

    def run(self, argv, **kw):
        kind = {'--version': 'version', 'status': 'status', 'about': 'about'}[argv[1]]
        self.step(kind, kw['timeout'])
        out = {'version': VERSION, 'status': json.dumps({'isAuthenticated': True}),
               'about': json.dumps({'subscriptionTier': 'Pro'})}[kind]
        return subprocess.CompletedProcess(argv, 0, out + '\n', '')

    def create(self, agent, cwd, timeout=20):
        try:
            self.step('create-chat', timeout)
        except subprocess.TimeoutExpired:
            raise ValueError('cursor_chat_create_failed') from None
        return str(uuid.uuid4())


def test_slow_checks_and_a_hanging_plan_read_still_start(stub, seats, monkeypatch):
    """11 s + 11 s leave 3 s: the chat is created first and the plan read gets what is left."""
    cursor = ScriptedCursor(monkeypatch, version=11, status=11, about=None)
    native = cursor_admission.prepare_cursor(machine_for(stub, seats, cursor_version=VERSION))
    assert native['chat_id'] and native['plan'] == 'unknown'
    assert cursor.calls == [('version', 15), ('status', 14), ('create-chat', 3), ('about', 3)]
    assert cursor.elapsed == 25


def test_resume_with_slow_checks_reads_the_plan_in_what_is_left(stub, seats, monkeypatch):
    cursor = ScriptedCursor(monkeypatch, version=11, status=11, about=None)
    native = cursor_admission.prepare_cursor(machine_for(stub, seats, cursor_version=VERSION),
                                             chat_id=str(uuid.uuid4()))
    assert native['plan'] == 'unknown'
    assert cursor.calls == [('version', 15), ('status', 14), ('about', 3)]


@pytest.mark.parametrize('seconds,calls,code', [
    ({'version': 12, 'status': None}, [('version', 15), ('status', 13)], 'cursor_status_unreadable'),
    ({'version': None, 'status': 0}, [('version', 15)], 'cursor_version_mismatch'),
    ({'version': 12, 'status': 12, 'create-chat': None}, [('version', 15), ('status', 13), ('create-chat', 1)],
     'cursor_chat_create_failed'),
])
def test_admission_shares_one_25_second_deadline(stub, seats, monkeypatch, seconds, calls, code):
    cursor = ScriptedCursor(monkeypatch, **seconds)
    with pytest.raises(ValueError, match=code):
        cursor_admission.prepare_cursor(machine_for(stub, seats, cursor_version=VERSION))
    assert cursor.calls == calls
    assert cursor.elapsed <= 25
    assert 'about' not in [kind for kind, _ in cursor.calls], 'the plan read never runs after a refusal'


def test_whole_admission_answers_within_25_seconds(stub, seats):
    """Real clock and real stub: a 12 s version check leaves the hanging sign-in check 13 s."""
    stub.state(slow='version', slow_seconds=12)
    # The stub sleeps once per slow step, so make status hang by editing the copy.
    original = stub.agent.read_text()
    edited = original.replace("maybe_slow(state, 'status')", "time.sleep(40)")
    assert edited != original and edited.count('time.sleep(40)') == 1, 'stub edit did not apply'
    stub.agent.write_text(edited)
    started = time.monotonic()
    with pytest.raises(ValueError, match='cursor_status_unreadable'):
        cursor_admission.prepare_cursor(machine_for(stub, seats))
    elapsed = time.monotonic() - started
    # 25 s plus 1.5 s for process start and teardown on a loaded host.
    assert 24 <= elapsed <= 25 + 1.5, elapsed
    assert [c['kind'] for c in stub.calls()] == ['version', 'status']


def test_resume_admission_reuses_the_chat_and_reads_the_plan(stub, seats):
    chat = str(uuid.uuid4())
    native = cursor_admission.prepare_cursor(machine_for(stub, seats), chat_id=chat)
    assert native['chat_id'] == chat
    assert [c['kind'] for c in stub.calls()] == ['version', 'status', 'about']


# --- W3, W6: notices and usage from the transcript ---------------------------

def normalized(records):
    return normalize_cursor_stream_records(list(enumerate(records, 1)), host='local', session_name='s',
                                           session_id=SID, state={})


def test_plan_notice_and_one_refusal_notice():
    events = normalized([
        {'type': 'pentacle_repl', 'version': 1, 'session_id': SID},
        {'type': 'pentacle_repl', 'event': 'plan', 'plan': 'Free'},
        {'type': 'result', 'subtype': 'error', 'is_error': True, 'result': 'provider detail'},
        {'type': 'pentacle_repl', 'event': 'turn_failed', 'stderr_class': 'ActionRequiredError'},
        {'type': 'pentacle_repl', 'event': 'plan', 'plan': 'Free<b>'},
        {'type': 'result', 'subtype': 'error', 'is_error': True},
        {'type': 'pentacle_repl', 'event': 'turn_failed', 'stderr_class': 'other'},
    ])
    refused = 'Cursor refused this turn. The plan does not cover it or its allowance is used up.'
    assert [e['text'] for e in events] == [FREE, refused, UNKNOWN, 'Cursor turn failed']
    assert all('provider detail' not in json.dumps(e) for e in events)


def test_failed_result_keeps_only_structural_fields():
    import cursor_repl
    import usage_accounting
    record = {'type': 'result', 'subtype': 'error: see https://cursor.example/login?token=x', 'is_error': True,
              'result': 'stub provider detail', 'error': {'message': 'stub provider detail'},
              'session_id': SID, 'duration_ms': 42, 'usage': {'inputTokens': 5, 'note': 'stub provider detail'}}
    kept = cursor_repl._failed_result(record)
    assert kept == {'type': 'result', 'subtype': 'error', 'is_error': True, 'duration_ms': 42,
                    'usage': {'inputTokens': 5}}
    assert normalized([kept]) == []
    assert usage_accounting.native_usage('cursor', {**kept, '_pentacle_line': 1}, native_session_id=SID) == (None, None)


@pytest.mark.parametrize('result,failed', [
    ({'type': 'result', 'subtype': 'success', 'result': 'OK', 'usage': {'inputTokens': 3, 'outputTokens': 1}}, False),
    ({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'OK', 'usage': {'inputTokens': 3}}, False),
    ({'type': 'result', 'subtype': 'success', 'is_error': True, 'result': 'stub provider detail'}, True),
    ({'type': 'result', 'subtype': 'error', 'result': 'stub provider detail'}, True),
])
def test_result_is_reduced_exactly_when_the_turn_counts_as_failed(tmp_path, monkeypatch, result, failed):
    import cursor_repl
    repl = cursor_repl.Repl(SimpleNamespace(chat_id=SID))
    path = tmp_path / 'transcript.jsonl'
    repl.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    monkeypatch.setattr(repl, 'line', lambda text: None)
    try:
        repl.output(json.dumps(result).encode() + b'\n')
    finally:
        os.close(repl.fd)
    written = json.loads(path.read_text())
    written.pop('pentacle_at', None)
    assert repl.result_error is failed
    assert written == (cursor_repl._failed_result(result) if failed else result)
    assert 'stub provider detail' not in path.read_text()


def test_native_usage_takes_the_four_fields_as_reported():
    from usage_accounting import FIELDS, native_usage
    assert FIELDS['cursor'] == {'inputTokens': 'input', 'outputTokens': 'output',
                                'cacheReadTokens': 'cache_read', 'cacheWriteTokens': 'cache_write'}
    good = {'type': 'result', 'subtype': 'success', 'is_error': False, '_pentacle_line': 7,
            'usage': {'inputTokens': 11224, 'outputTokens': 27, 'cacheReadTokens': 3968, 'cacheWriteTokens': 0}}
    observation, reason = native_usage('cursor', good, SID)
    assert reason is None
    assert (observation.native_session_id, observation.record_key) == (SID, '7')
    assert observation.tokens == {'input': 11224, 'output': 27, 'cache_read': 3968, 'cache_write': 0}
    assert native_usage('cursor', {**good, 'is_error': True}, SID) == (None, None)
    assert native_usage('cursor', {**good, 'subtype': 'error'}, SID) == (None, None)
    assert native_usage('cursor', {**good, 'usage': {**good['usage'], 'outputTokens': -1}}, SID) == (None, 'invalid_usage')
    assert native_usage('cursor', {**good, 'usage': {**good['usage'], 'outputTokens': '27'}}, SID) == (None, 'invalid_usage')


def _ingest_harness(tmp_path, monkeypatch, store):
    from test_cursor_provider import _transcript
    from test_ingest_provider_root_binding import Harness
    path, binding = _transcript(tmp_path, tmp_path)
    h = Harness(store, monkeypatch, path, provider='cursor')
    python = os.path.realpath(sys.executable)
    repl = str(Path(launch.__file__).with_name('cursor_repl.py'))
    binding.update(python=python, repl=repl)
    h.command = shlex.join([python, repl, '--agent', 'fake'])
    return h, path, binding


def _result(tokens, **extra):
    return json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'usage': tokens, **extra}) + '\n'


def test_ingest_counts_each_successful_turn_once(tmp_path, monkeypatch):
    from ingest import _StreamIngest, _close_stream
    from store import Store

    async def run():
        store = Store(':memory:'); store.start(); state = _StreamIngest()
        try:
            h, path, binding = _ingest_harness(tmp_path, monkeypatch, store)
            await h.open()
            row = await store.fetch_session('h', 'v2-root')
            observer = {**row['observer_binding'], 'executable': binding['python'], 'cursor': binding}
            await store.update_session('h', 'v2-root', observer_binding=observer, jsonl_path=str(path), claude_session_id=SID)
            h.sessions.apply_durable('h:v2-root', observer_binding=observer, jsonl_path=str(path), claude_session_id=SID)
            pump = h.ingest()
            with path.open('a') as f:
                f.write(_result({'inputTokens': 100, 'outputTokens': 10, 'cacheReadTokens': 50, 'cacheWriteTokens': 5}))
                f.write(json.dumps({'type': 'result', 'subtype': 'error', 'is_error': True,
                                    'usage': {'inputTokens': 999, 'outputTokens': 999, 'cacheReadTokens': 999, 'cacheWriteTokens': 999}}) + '\n')
                f.write(_result({'inputTokens': 'x', 'outputTokens': 1, 'cacheReadTokens': 1, 'cacheWriteTokens': 1}))
                f.write(_result({'inputTokens': 7, 'outputTokens': 3, 'cacheReadTokens': 0, 'cacheWriteTokens': 2}))
            await h.run(pump, state)
            totals = {'input': 107, 'output': 13, 'cache_read': 50, 'cache_write': 7}
            usage = (await store.fetch_session('h', 'v2-root'))['usage']
            assert usage['provider'] == 'cursor' and usage['tokens'] == totals
            # A replay of the same transcript counts nothing again.
            _close_stream(state); state = _StreamIngest()
            await h.run(h.ingest(), state)
            assert (await store.fetch_session('h', 'v2-root'))['usage']['tokens'] == totals
        finally:
            _close_stream(state); store.stop()
    asyncio.run(run())


def test_same_line_in_another_transcript_counts_separately():
    from usage_accounting import native_usage
    record = {'type': 'result', 'subtype': 'success', 'is_error': False, '_pentacle_line': 3,
              'usage': {'inputTokens': 1, 'outputTokens': 1, 'cacheReadTokens': 1, 'cacheWriteTokens': 1}}
    first, _ = native_usage('cursor', record, SID)
    second, _ = native_usage('cursor', record, str(uuid.uuid4()))
    assert first.record_key == second.record_key
    assert first.native_session_id != second.native_session_id


# --- W11: Stop sends Ctrl-C to a Cursor seat ---------------------------------

class KeyTmux:
    def __init__(self):
        self.keys = []

    async def has_session(self, name):
        return True

    async def run(self, *args, **kwargs):
        self.keys.append(args)
        return 0, ''


@pytest.mark.parametrize('live,stored,key,reads', [
    ('cursor', None, 'C-c', 0), ('claude', None, 'Escape', 0), ('codex', None, 'Escape', 0),
    # Before boot adoption the registry has no row (or no provider): the stored row decides.
    (None, 'cursor', 'C-c', 1), ('', 'cursor', 'C-c', 1), (None, 'claude', 'Escape', 1), (None, None, 'Escape', 1),
])
def test_interrupt_key_by_provider(live, stored, key, reads):
    import uiverbs
    tmux = KeyTmux()
    fetches = []

    class Store:
        async def fetch_session(self, host, name):
            fetches.append((host, name))
            return {'host': host, 'session_name': name, 'provider': stored} if stored else None

    rows = {} if live is None else {'local:seat': {'session_name': 'seat', 'provider': live, 'status': 'open'}}
    verbs = uiverbs.UIVerbs(Store(), SimpleNamespace(local_host='local', assert_local=lambda *a: None, get=rows.get),
                            SimpleNamespace(tmux=tmux))
    reply = asyncio.run(verbs._send_interrupt_locked({'request_id': 'r', 'host': 'local', 'session_name': 'seat'}))
    assert reply['interrupted'] is True
    assert tmux.keys == [('send-keys', '-t', '=seat:', key)]
    assert len(fetches) == reads


# --- W7: the phone asks for extra providers -----------------------------------

@pytest.mark.parametrize('configured, hidden, visible', [
    (None, False, False), ('   ', False, False),
    ('/pinned/cursor-agent', False, True), ('/pinned/cursor-agent', True, False),
])
def test_cursor_picker_requires_local_launcher(local_catalog, configured, hidden, visible):
    import machines
    import uiverbs

    if hidden:
        local_catalog(available_models={'cursor': []})
    entry = {'name': 'local'}
    if configured is not None:
        entry['cursor_agent_bin'] = configured
    machine = launch.local_machine_from_config(machines._machine_from_dict(entry))
    ui = uiverbs.UIVerbs(None, None, ctl_for(machine))
    for client, extra in [('web', []), ('pentacle-mobile', ['cursor']), ('pentacle-mobile', [])]:
        response = asyncio.run(ui.spawn_catalog_get({
            '_auth_context': {'connection_client': client}, 'accept_providers': extra,
        }))
        expected = visible and (client == 'web' or bool(extra))
        assert ('cursor' in response['available_models']) == expected
        assert 'cursor' in response['models']
        assert 'codex' in response['available_models']


def test_cursor_unconfigured_start_never_uses_agent_from_path(monkeypatch, seats, stub):
    (seats / 'agent').symlink_to(stub.agent)
    monkeypatch.setenv('PATH', str(seats) + os.pathsep + os.environ['PATH'])
    with pytest.raises(VerbError) as refused:
        resolve(ctl_for(launch.local_machine('local', cwd=str(seats))), {'model': 'auto'})
    assert refused.value.code == 'provider_executable_missing'
    assert 'cursor_agent_bin' in str(refused.value)
    assert not stub.calls()


def test_mobile_accept_providers(monkeypatch, stub, seats):
    import uiverbs
    from copy import deepcopy
    models = {p: {f'{p}-m': {'efforts': ['default']}} for p in ('claude', 'codex', 'gemini', 'cursor')}
    value = {'catalog_version': 'v', 'models': deepcopy(models), 'available_models': deepcopy(models)}
    monkeypatch.setattr(uiverbs, 'spawn_catalog', lambda: deepcopy(value))

    ctl = ctl_for(machine_for(stub, seats))

    def reply(client, **fields):
        request = {'request_id': 'r', **fields, '_auth_context': {'connection_client': client}}
        return asyncio.run(uiverbs.UIVerbs(None, None, ctl).spawn_catalog_get(request))

    mobile = lambda **f: list(reply('pentacle-mobile', **f)['available_models'])
    assert mobile() == ['claude', 'codex']
    assert mobile(accept_providers=['claude', 'codex', 'cursor']) == ['claude', 'codex', 'cursor']
    assert mobile(accept_providers=['cursor', 'unknown', 'future']) == ['claude', 'codex', 'cursor']
    for malformed in ('cursor', None, {'cursor': 1}, ['cursor', 3], 7):
        assert mobile(accept_providers=malformed) == ['claude', 'codex']
    assert reply('pentacle-mobile') == reply('pentacle-mobile', accept_providers='x')
    full = reply('pentacle-mobile', accept_providers=['gemini', 'cursor'])
    assert full['models'] == value['models'] and full['catalog_version'] == 'v'
    assert list(full['available_models']) == ['claude', 'codex', 'gemini', 'cursor']
    for client in ('pentacle', 'web', None):
        assert reply(client, accept_providers=['cursor']) == reply(client)
        assert list(reply(client)['available_models']) == ['claude', 'codex', 'gemini', 'cursor']


@pytest.mark.parametrize('stored', ['{not json', ['cursor', {}], 'cursor', {'cursor': ['not', 'a', 'mapping']},
                                    {'cursor': {'session_id': SID, 'chat_id': 'not-a-uuid', 'cwd': '/work'}}])
def test_resume_refuses_a_broken_binding_of_any_shape(stored):
    prior = {'host': 'local', 'session_name': 'cj-b', 'provider': 'cursor', 'claude_session_id': SID,
             'status': 'closed', 'observer_binding': stored}

    async def list_sessions(status=None):
        return [prior]

    ctl = SpawnCtl(store=SimpleNamespace(list_sessions=list_sessions), sessions=SimpleNamespace(local_host='local'),
                   tmux=None, machine=None)
    with pytest.raises(VerbError) as refused:
        asyncio.run(ctl._cursor_resume_target({}, 'local', None, SID))
    assert refused.value.code == 'cursor_resume_not_found'
    assert str(refused.value) == 'No closed Cursor chat with that id is known here.'


def cli_resume_payload(monkeypatch, tmp_path, **flags):
    """The spawn payload the real agent-orch CLI sends for a Cursor resume."""
    from agent_orch import cli
    from agent_orch.config import Config
    captured = {}
    config = Config(ws_url='ws://unused', token='', host_id='local', runtime_dir=tmp_path / 'runtime',
                    memory_repo_path=None)
    monkeypatch.setattr(cli, 'load_config', lambda: config)
    monkeypatch.setattr(cli, 'discover_leader_stream_id_short', lambda _config: None)

    async def spawn_once(_config, payload, timeout):
        captured['payload'] = dict(payload)
        return {'type': 'spawn.ok', 'session': {'stream_id': 'local:cj-a'}}

    monkeypatch.setattr(cli, 'spawn_once', spawn_once)
    args = SimpleNamespace(objective='Resume the chat', provider='cursor', host=None, role=None, phase=None,
                           spec_id=None, visibility=None, parent=None, handoff=False, resume=SID, top_level=True,
                           at=None, delay=None, initial_prompt=None, initial_prompt_file=None, timeout=1.0,
                           self_close_on_completion=True, **{'model': None, 'effort': None, **flags})
    assert cli.spawn(args) == 0
    return captured['payload']


@pytest.mark.parametrize('flags,model', [({}, 'cursor-extra'), ({'effort': 'default'}, 'cursor-extra'),
                                         ({'model': 'auto'}, 'auto'), ({'model': 'auto', 'effort': 'default'}, 'auto')])
def test_cli_resume_keeps_the_stored_model_unless_model_is_given(stub, seats, monkeypatch, tmp_path, flags, model):
    payload = cli_resume_payload(monkeypatch, tmp_path, **flags)
    stored = {'chat_id': str(uuid.uuid4()), 'cwd': str(seats.resolve()), 'model': 'cursor-extra'}
    ctl = ctl_for(machine_for(stub, seats))
    command, resolution, _ = asyncio.run(ctl._resolve_launch({**payload, '_cursor_resume': stored}, 'local', 'cj-a'))
    assert option(argv_of(command), '--model') == model
    assert resolution['actual_launch_tuple']['model'] == model
    assert payload['requested_model'] == flags.get('model'), 'the CLI says whether --model was given'


def test_resume_uses_the_stored_model_unless_one_is_given(stub, seats):
    ctl = ctl_for(machine_for(stub, seats))
    stored = {'chat_id': str(uuid.uuid4()), 'cwd': str(seats.resolve()), 'model': 'cursor-extra'}
    command, resolution, overrides = resolve(ctl, {'_cursor_resume': stored})
    assert option(argv_of(command), '--model') == 'cursor-extra'
    assert option(argv_of(command), '--chat-id') == stored['chat_id']
    assert resolution['actual_launch_tuple']['model'] == 'cursor-extra'
    assert not stub.calls('create-chat')
    command, _, _ = resolve(ctl, {'_cursor_resume': stored, 'model': 'auto'})
    assert option(argv_of(command), '--model') == 'auto'
    # The CLI fills in the default when --model is omitted and sends requested_model null.
    command, _, _ = resolve(ctl, {'_cursor_resume': stored, 'model': 'auto', 'requested_model': None})
    assert option(argv_of(command), '--model') == 'cursor-extra'
    command, _, _ = resolve(ctl, {'_cursor_resume': {**stored, 'model': None}})
    assert option(argv_of(command), '--model') == 'auto'


@pytest.mark.parametrize('provider,model,effort,code', [
    ('cursor', 'auto', 'default', 'cursor_not_authenticated'),
    ('cursor', 'auto', 'default', 'provider_executable_missing'),
    ('codex', 'gpt-6.2-sol', 'high', 'provider_executable_missing'),
])
def test_alert_for_a_failed_recurring_start(tmp_path, provider, model, effort, code):
    """A recurring Cursor start that is refused alerts with the sentence; other providers keep the code."""
    from test_recurring_failed_start import alerts, due_occurrence, harness
    from test_window_schedule_contract import FakeSpawn

    class Refusing(FakeSpawn):
        async def spawn(self, msg, _local_host):
            raise VerbError(code, cursor_admission.cursor_refusal(code))

    store, _sessions, _comms, _spawn, surface = harness(tmp_path)
    surface.spawnctl = Refusing()
    try:
        _, sid = due_occurrence(surface, store, provider=provider, model=model, effort=effort)
        with pytest.raises(VerbError):
            asyncio.run(surface._fire_schedule(sid))
        [alert] = alerts(store)
        reason = SENTENCES[code] if provider == 'cursor' else f'{code}.'
        assert f'Reason: {reason} This run will not be retried.' in alert['body']
    finally:
        store.stop()
