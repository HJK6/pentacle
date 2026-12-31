"""Focused bootstrap safety, cold process-copy and offline report contracts."""
from __future__ import annotations
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'services/chat-stream-v2'), str(ROOT / 'services/agent-orch'), str(ROOT / 'services')]
spec = importlib.util.spec_from_file_location('own_bootstrap', ROOT / 'tools/bootstrap_assistant.py')
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


def args(tmp_path, *extra):
    credential = tmp_path / 'operator.token'
    credential.write_text('synthetic credential, never used by these unit checks')
    credential.chmod(0o600)
    instructions = tmp_path / 'instructions.md'
    instructions.write_text('Synthetic private instructions.')
    return bootstrap.parser().parse_args(['--url', 'ws://127.0.0.1:1',
        '--credential-file', str(credential), '--physical-host', 'local', '--name', 'Nova',
        '--provider', 'codex', '--model', 'gpt-6-sol', '--effort', 'medium',
        '--private-workspace', str(tmp_path / 'private'), '--instructions-file', str(instructions), *extra])


def test_dry_run_ignores_inherited_endpoint_and_has_no_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_ORCH_WS_URL', 'wss://production.invalid')
    monkeypatch.setenv('AGENT_ORCH_STREAM_TOKEN', 'synthetic inherited secret')
    arguments = args(tmp_path, '--dry-run')
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    result = bootstrap.bootstrap(arguments)
    assert result['url'] == 'ws://127.0.0.1:1' and result['mutated'] is False
    assert not arguments.private_workspace.exists()
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert 'synthetic inherited secret' not in json.dumps(result)


def test_existing_output_refuses_before_network_and_preserves_bytes(tmp_path):
    arguments = args(tmp_path)
    arguments.private_workspace.mkdir()
    existing = arguments.private_workspace / 'assistant.env'
    existing.write_bytes(b'owner config')
    with pytest.raises(bootstrap.SetupError, match='Nothing was changed'):
        bootstrap.bootstrap(arguments)
    assert existing.read_bytes() == b'owner config'


def test_insecure_credential_and_embedded_url_secret_refused(tmp_path):
    arguments = args(tmp_path, '--dry-run')
    arguments.credential_file.chmod(0o644)
    with pytest.raises(ValueError, match='owner-only'):
        bootstrap.bootstrap(arguments)
    arguments.credential_file.chmod(0o600)
    arguments.url = 'ws://user:secret@127.0.0.1:1'
    with pytest.raises(ValueError, match='embedded credentials'):
        bootstrap.bootstrap(arguments)


def test_atomic_private_output_never_follows_or_replaces_symlink(tmp_path):
    target = tmp_path / 'owner-file'
    target.write_text('preserve')
    destination = tmp_path / 'config'
    destination.symlink_to(target)
    with pytest.raises(FileExistsError):
        bootstrap.private_new(destination, 'replacement')
    assert target.read_text() == 'preserve'
    assert destination.is_symlink()
    assert not list(tmp_path.glob('.bootstrap-*'))
    fresh = tmp_path / 'fresh'
    bootstrap.private_new(fresh, 'complete')
    assert fresh.read_text() == 'complete' and fresh.stat().st_mode & 0o777 == 0o600


class Service:
    """The daemon as the setup sees it. `steps` says how each start ends, `sessions` who runs."""

    def __init__(self, monkeypatch, *steps, sessions=()):
        import tools.live_window
        self.steps, self.spawns, self.sessions, self.ready = list(steps), [], list(sessions), True
        self.cut = self.busy = False
        self.full, self.runs = {'opus': 'claude-opus-5-6'}, None
        self.new_threads, self.unsaved = None, None

        @contextmanager
        def connection(*_):
            # The list of the daemon holds open agents only and names no status.
            self.snapshot = {'sessions': [{**s, 'status': None} for s in self.sessions if s['status'] == 'open']}
            try:
                yield self
            finally:
                self.busy = False  # The daemon gives a start up when its caller leaves.
        monkeypatch.setattr(tools.live_window, 'authenticated_operator_connection', connection)
        monkeypatch.setattr(bootstrap.time, 'sleep', lambda _: None)

    def rpc(self, payload):
        if self.cut:
            raise ConnectionError('connection lost')
        if self.busy:  # Until then the start holds every change to this agent, from any connection.
            raise TimeoutError('timed out')
        if payload['type'] == 'close':
            seat, = [s for s in self.sessions if (s['host'], s['session_name']) == (payload['host'], payload['session_name'])]
            if seat['role'] == 'assistant':
                return {'type': 'close.error', 'error_code': 'close_protected'}
            seat['status'] = 'closed'
            return {'type': 'close.ok'}
        if payload['type'] == 'role.set':
            seat, = [s for s in self.sessions if (s['host'], s['session_name']) == (payload['host'], payload['session_name'])]
            seat['role'] = payload['role']
            return {'type': 'role.set.ok'}
        if payload['type'] == 'assistant.binding':
            return {'type': 'assistant.binding.ok', 'stream_id': '', 'generation': ''}
        if payload['type'] == 'assistant.lifecycle':
            return {'target': {'eligible': True, 'session_generation': 'generation'}}
        if payload['type'] == 'thread_ledger.setting.set':
            assert payload['name'] == 'thread.new_idea.planner' and payload['only_if_unset'] is True
            assert payload['host'] == 'local'
            if self.unsaved == 'refused':
                return {'type': 'thread_ledger.setting.set.error', 'error_code': 'thread_setting_invalid'}
            if self.unsaved == 'lost':
                raise ConnectionError('connection lost')
            self.new_threads = self.new_threads or payload['value']
            return {'type': 'thread_ledger.setting.set.ok', 'name': payload['name'], 'value': self.new_threads}
        if payload['type'] == 'inspect_stream':
            return {'session': next((s for s in self.sessions if s['stream_id'] == payload['stream_id']), None)}
        self.spawns.append(payload)
        step = self.steps.pop(0) if self.steps else 'ok'
        stream = 'local:' + payload['session_name']
        if step not in ('ok', 'lost', 'cut'):
            return {'type': 'spawn.error', 'error_code': step, 'error': 'server words'}
        if not any(s['stream_id'] == stream for s in self.sessions):
            self.sessions.append({'stream_id': stream, 'host': 'local', 'session_name': payload['session_name'],
                'role': 'assistant', 'status': 'open', 'parent_stream_id': None, 'session_generation': 'generation',
                'bootstrap_state': 'ready' if self.ready else 'starting', 'provider': payload['provider'],
                'requested_model': self.full.get(payload['model'], payload['model']), 'requested_effort': payload['effort'],
                'effective_model': self.runs or self.full.get(payload['model'], payload['model']),
                'effective_effort': payload['effort']})
        if step == 'cut':
            self.cut = True
            raise ConnectionError('connection lost')
        if step == 'lost':
            self.busy = True
            raise TimeoutError('timed out in 8.7s')
        return {'type': 'spawn.ok', 'stream_id': stream}


@pytest.mark.parametrize('code', ('claude_folder_trust_required', 'claude_permission_mode_required'))
def test_an_open_claude_question_is_explained_and_leaves_nothing_behind(tmp_path, monkeypatch, code):
    service = Service(monkeypatch, code)
    arguments = args(tmp_path)
    with pytest.raises(bootstrap.SetupError) as refused:
        bootstrap.bootstrap(arguments)
    folder = shlex.quote(str(arguments.private_workspace))
    assert f'cd {folder} && claude --dangerously-skip-permissions' in str(refused.value)
    assert 'lets agents work without asking' in str(refused.value) and 'server words' not in str(refused.value)
    assert list(arguments.private_workspace.iterdir()) == []
    assert bootstrap.bootstrap(arguments)['bootstrap_state'] == 'ready'
    assert len(service.sessions) == 1


def test_a_missing_codex_sign_in_is_named_and_leaves_nothing_behind(tmp_path, monkeypatch):
    service = Service(monkeypatch, 'codex_sign_in_required')
    arguments = args(tmp_path)
    with pytest.raises(bootstrap.SetupError, match='Codex is not signed in on this computer'):
        bootstrap.bootstrap(arguments)
    assert list(arguments.private_workspace.iterdir()) == []
    assert bootstrap.bootstrap(arguments)['bootstrap_state'] == 'ready' and len(service.sessions) == 1


@pytest.mark.parametrize('case', ['no answer', 'not ready'])
def test_a_try_that_hangs_is_ended_so_that_the_next_one_starts_afresh(tmp_path, monkeypatch, case):
    service = Service(monkeypatch, 'lost' if case == 'no answer' else 'ok')
    service.sessions.append({'stream_id': 'other:seat', 'host': 'other', 'session_name': 'seat', 'role': 'assistant', 'status': 'open'})
    service.ready = False
    arguments = args(tmp_path)
    arguments.timeout = .01
    with pytest.raises(bootstrap.SetupError) as late:
        bootstrap.bootstrap(arguments)
    assert 'waits for an answer or is not signed in' in str(late.value) and 'same command again' in str(late.value)
    assert [s['status'] for s in service.sessions] == ['open', 'closed'] and list(arguments.private_workspace.iterdir()) == []
    service.ready = True
    receipt = bootstrap.bootstrap(arguments)
    assert receipt['backend_stream_id'] == service.sessions[2]['stream_id'] != service.sessions[1]['stream_id']
    before = {path: path.read_bytes() for path in arguments.private_workspace.iterdir()}
    with pytest.raises(bootstrap.SetupError, match='already set up'):
        bootstrap.bootstrap(arguments)
    assert {path: path.read_bytes() for path in arguments.private_workspace.iterdir()} == before and len(service.spawns) == 2


def test_after_a_lost_connection_the_same_request_goes_on(tmp_path, monkeypatch):
    service = Service(monkeypatch, 'cut')
    arguments = args(tmp_path)
    with pytest.raises(ConnectionError):
        bootstrap.bootstrap(arguments)
    service.cut = False
    receipt = bootstrap.bootstrap(arguments)
    assert service.spawns[0] == service.spawns[1] and len(service.sessions) == 1
    assert receipt['backend_stream_id'] == service.sessions[0]['stream_id']


@pytest.mark.parametrize('name', ['assistant.env', 'assistant-config.json', 'assistant-receipt.json', 'assistant-client.cjs'])
def test_a_file_that_cannot_be_written_never_blocks_the_next_run(tmp_path, monkeypatch, name):
    service = Service(monkeypatch)
    arguments = args(tmp_path)
    write = bootstrap.private_new

    def full(path, *rest, **options):
        if path.name == name:
            raise OSError(28, 'No space left on device')
        write(path, *rest, **options)
    with monkeypatch.context() as disk:
        disk.setattr(bootstrap, 'private_new', full)
        with pytest.raises(OSError, match='No space left'):
            bootstrap.bootstrap(arguments)
    assert service.new_threads is None
    receipt = bootstrap.bootstrap(arguments)
    assert all(Path(path).is_file() for path in receipt['output_paths'])
    assert receipt['new_threads'] == service.new_threads == 'codex/gpt-6-sol/medium' and len(service.sessions) == 1


def test_another_running_assistant_is_never_touched(tmp_path, monkeypatch):
    service = Service(monkeypatch, sessions=[{'stream_id': 'local:healthy', 'host': 'local', 'session_name': 'healthy',
                                              'role': 'assistant', 'status': 'open', 'bootstrap_state': 'ready'}])
    arguments = args(tmp_path)
    with pytest.raises(bootstrap.SetupError, match='local:healthy. Nothing was changed'):
        bootstrap.bootstrap(arguments)
    assert service.spawns == [] and list(arguments.private_workspace.iterdir()) == []


@pytest.mark.parametrize('left', ['open', 'closed'])
def test_other_choices_end_the_own_unfinished_try_and_nothing_else(tmp_path, monkeypatch, left):
    service = Service(monkeypatch, 'cut')
    arguments = args(tmp_path)
    with pytest.raises(ConnectionError):
        bootstrap.bootstrap(arguments)
    service.cut = False
    service.sessions[0]['status'] = left
    service.sessions.append({'stream_id': 'other:seat', 'host': 'other', 'session_name': 'seat', 'role': 'assistant', 'status': 'open'})
    arguments.model = 'gpt-6-luna'
    assert bootstrap.bootstrap(arguments)['effective_tuple']['model'] == 'gpt-6-luna'
    assert [(s['stream_id'], s['status']) for s in service.sessions] == [(service.sessions[0]['stream_id'], 'closed'),
        ('other:seat', 'open'), (service.sessions[2]['stream_id'], 'open')]
    assert service.spawns[-1]['request_id'] != service.spawns[0]['request_id']


def test_a_short_model_name_is_the_model_that_the_service_made_of_it(tmp_path, monkeypatch):
    service = Service(monkeypatch)
    arguments = args(tmp_path)
    arguments.provider, arguments.model = 'claude', 'opus'
    receipt = bootstrap.bootstrap(arguments)
    assert receipt['effective_tuple']['model'] == 'claude-opus-5-6' and receipt['requested_tuple']['model'] == 'opus'
    assert [s['status'] for s in service.sessions] == ['open']


def test_another_model_than_asked_ends_the_try_and_names_both(tmp_path, monkeypatch):
    service = Service(monkeypatch)
    service.runs = 'gpt-6-luna'
    arguments = args(tmp_path)
    with pytest.raises(bootstrap.SetupError, match='runs gpt-6-luna with medium effort instead of gpt-6-sol with medium effort'):
        bootstrap.bootstrap(arguments)
    assert [s['status'] for s in service.sessions] == ['closed'] and list(arguments.private_workspace.iterdir()) == []
    arguments.model = 'gpt-6-luna'
    assert bootstrap.bootstrap(arguments)['bootstrap_state'] == 'ready'


@pytest.mark.parametrize('code,words', [('spawn_model_unsupported', 'does not know the model gpt-6-sol'),
                                        ('spawn_model_retired', 'does not know the model gpt-6-sol'),
                                        ('spawn_effort_unsupported', 'effort medium does not exist for gpt-6-sol'),
                                        ('spawn_pair_unsupported', 'effort medium does not exist for gpt-6-sol')])
def test_a_mistyped_model_or_effort_names_itself(tmp_path, monkeypatch, code, words):
    Service(monkeypatch, code)
    arguments = args(tmp_path)
    with pytest.raises(bootstrap.SetupError, match=words) as refused:
        bootstrap.bootstrap(arguments)
    assert 'agent-orch models' in str(refused.value) and 'signed in' not in str(refused.value)
    assert list(arguments.private_workspace.iterdir()) == []


@pytest.mark.parametrize('provider,model,choice', [('claude', 'opus', 'claude/claude-opus-5-6/medium'),
                                                   ('codex', 'gpt-6-sol', 'codex/gpt-6-sol/medium')])
def test_new_threads_start_with_the_model_of_the_new_assistant(tmp_path, monkeypatch, provider, model, choice):
    service = Service(monkeypatch)
    arguments = args(tmp_path)
    arguments.provider, arguments.model = provider, model
    assert bootstrap.bootstrap(arguments)['new_threads'] == service.new_threads == choice


def test_a_saved_choice_for_new_threads_stays(tmp_path, monkeypatch):
    service = Service(monkeypatch)
    service.new_threads = 'claude/claude-fable-5-2/high'
    assert bootstrap.bootstrap(args(tmp_path))['new_threads'] == service.new_threads == 'claude/claude-fable-5-2/high'


@pytest.mark.parametrize('first', ['spawn_model_unsupported', 'codex_sign_in_required', 'other model', 'lost', 'cut'])
def test_only_the_try_that_succeeds_chooses_for_new_threads(tmp_path, monkeypatch, first):
    service = Service(monkeypatch, *(() if first == 'other model' else (first,)))
    service.runs = 'gpt-6-astra' if first == 'other model' else None
    arguments = args(tmp_path)
    with pytest.raises((bootstrap.SetupError, ConnectionError)):
        bootstrap.bootstrap(arguments)
    assert service.new_threads is None
    service.runs, service.cut, arguments.model = None, False, 'gpt-6-luna'
    assert bootstrap.bootstrap(arguments)['new_threads'] == service.new_threads == 'codex/gpt-6-luna/medium'


def test_a_finished_setup_never_chooses_again(tmp_path, monkeypatch):
    service = Service(monkeypatch)
    arguments = args(tmp_path)
    bootstrap.bootstrap(arguments)
    service.new_threads = None
    with pytest.raises(bootstrap.SetupError, match='already set up'):
        bootstrap.bootstrap(arguments)
    assert service.new_threads is None


@pytest.mark.parametrize('why', ['refused', 'lost'])
def test_an_unsaved_choice_for_new_threads_never_undoes_the_setup(tmp_path, monkeypatch, capsys, why):
    service = Service(monkeypatch)
    service.unsaved = why
    arguments = args(tmp_path)
    receipt = bootstrap.bootstrap(arguments)
    assert receipt['bootstrap_state'] == 'ready' and receipt['new_threads'] is None
    assert (arguments.private_workspace / 'assistant-receipt.json').is_file() and service.sessions[0]['status'] == 'open'
    assert 'setting set thread.new_idea.planner codex/gpt-6-sol/medium' in capsys.readouterr().err


def test_configured_name_is_shell_data_not_a_command(tmp_path):
    name = "Nova $(touch unwanted); 'quoted' `false`"
    env = tmp_path / 'assistant.env'
    bootstrap.private_new(env, 'export PENTACLE_ASSISTANT_COMPOSITE_TITLE=' + shlex.quote(name) + '\n')
    result = subprocess.run(['/bin/sh', '-c', '. "$1"; printf %s "$PENTACLE_ASSISTANT_COMPOSITE_TITLE"', 'sh', str(env)],
                            cwd=tmp_path, capture_output=True, text=True, check=True)
    assert result.stdout == name and not (tmp_path / 'unwanted').exists()


@pytest.mark.parametrize('defect', ['effective_tuple', 'role_protection'])
def test_backend_mismatch_refuses_activation_and_preserves_recovery_intent(tmp_path, monkeypatch, defect):
    import tools.live_window
    class Operator:
        snapshot = {'sessions': []}
        def rpc(self, payload):
            if payload['type'] == 'assistant.binding':
                return {'type': 'assistant.binding.ok', 'stream_id': ''}
            if payload['type'] == 'spawn':
                self.stream = 'local:' + payload['session_name']
                return {'type': 'spawn.ok', 'stream_id': self.stream}
            if payload['type'] == 'assistant.lifecycle':
                return {'target': {'eligible': defect != 'role_protection', 'session_generation': 'fixture-generation'}}
            return {'session': {'bootstrap_state': 'ready', 'session_generation': 'fixture-generation',
                'role': 'assistant', 'status': 'open', 'parent_stream_id': None, 'provider': 'codex',
                'effective_model': 'gpt-6-sol', 'effective_effort': 'high' if defect == 'effective_tuple' else 'medium'}}
    @contextmanager
    def connection(*_):
        yield Operator()
    monkeypatch.setattr(tools.live_window, 'authenticated_operator_connection', connection)
    arguments = args(tmp_path)
    words = 'high effort instead of gpt-6-sol with medium' if defect == 'effective_tuple' else 'protected top-level tuple'
    with pytest.raises(RuntimeError, match=words):
        bootstrap.bootstrap(arguments)
    assert (arguments.private_workspace / 'assistant-bootstrap-intent.json').exists()
    assert not (arguments.private_workspace / 'assistant.env').exists()
    assert not (arguments.private_workspace / 'assistant-client.cjs').exists()


def test_restart_readback_refuses_a_changed_generation_without_writing(tmp_path, monkeypatch):
    import tools.live_window
    arguments = args(tmp_path, '--readback')
    workspace, _, _, _, paths = bootstrap.prepare(arguments)
    workspace.mkdir()
    plan = bootstrap.bootstrap(args(tmp_path, '--dry-run'))
    receipt = {**plan, 'backend_stream_id': 'local:assistant-backend-fixture',
               'backend_generation': 'accepted-generation',
               'effective_tuple': plan['requested_tuple']}
    paths[2].write_text(json.dumps(receipt))
    before = paths[2].read_bytes()
    class Operator:
        def rpc(self, payload):
            if payload['type'] == 'assistant.binding':
                return {'type': 'assistant.binding.ok', 'stream_id': receipt['backend_stream_id'], 'generation': 'stale-generation'}
            return {}
    @contextmanager
    def connection(*_):
        yield Operator()
    monkeypatch.setattr(tools.live_window, 'authenticated_operator_connection', connection)
    with pytest.raises(RuntimeError, match='restart readback failed'):
        bootstrap.bootstrap(arguments)
    assert paths[2].read_bytes() == before and not paths[0].exists()


def test_public_process_copy_creation_validation_and_discovery(tmp_path):
    kit = tmp_path / 'process'
    shutil.copytree(ROOT / 'process', kit, ignore=shutil.ignore_patterns('__pycache__', '.venv'))
    def run(script, *arguments):
        return subprocess.run([sys.executable, str(kit / 'scripts' / script), *arguments], cwd=kit,
                              capture_output=True, text=True, check=True).stdout
    # Pristine kit is independently valid after generated catalog publication.
    run('generate_catalog.py')
    run('validate_memory_v2.py')
    run('validate_memory_v2.py', '--source-only')
    run('new_work_item.py', 'example-app', 'explicit_change', '--title', 'Explicit change', '--summary',
        'Synthetic explicit work.', '--status', 'analysis', '--machine', 'local', '--owner', 'maintainer')
    run('new_work_item.py', 'example-app', 'default_change', '--title', 'Default change', '--summary', 'Synthetic default work.')
    personal = kit / 'docs/personal'
    personal.mkdir()
    shutil.copyfile(kit / 'templates/document.md', personal / 'example_note.md')
    run('generate_catalog.py')
    run('validate_memory_v2.py')
    run('validate_memory_v2.py', '--source-only')
    assert 'note_example' in run('search_memory_v2.py', 'Example note')
    assert 'explicit_change' in run('search_memory_v2.py', 'Explicit change')
    assert 'default_change' in run('search_memory_v2.py', 'Default change')
    assert 'meta_memory' in run('search_memory_v2.py', 'Memory discovery')
    assert (kit / 'schema/document.schema.json').read_bytes() == (ROOT / 'process/schema/document.schema.json').read_bytes()
    assert (kit / 'work/statuses.json').read_bytes() == (ROOT / 'process/work/statuses.json').read_bytes()


def test_documented_report_examples_parse_and_validate_offline():
    from agent_orch.cli import build_parser, _report_payload_from_args
    text = (ROOT / 'process/docs/config/agent_orchestration.md').read_text()
    examples = [block for block in re.findall(r'```sh\n(.*?)\n```', text, re.S) if block.startswith('agent-orch report')]
    assert len(examples) == 3
    replacements = {'$CANDIDATE_SHA': 'a' * 40, '$REVIEWED_SCOPE': 'tools/bootstrap_assistant.py and focused checks',
                    '$GATE_DIGEST': 'b' * 64, '$INDEPENDENT_QA_STREAM': 'local:independent-qa',
                    '$INDEPENDENT_QA_REPORT': '00000000-0000-4000-8000-000000000001'}
    payloads = []
    for example in examples:
        for key, value in replacements.items():
            example = example.replace(key, value)
        parsed = build_parser().parse_args(shlex.split(example.replace('\\\n', ' '))[1:])
        payload, blob = _report_payload_from_args(parsed)
        assert blob is None
        payloads.append(payload)
    assert 'qa_verdict' not in payloads[0] and 'completion_kind' not in payloads[0]
    assert payloads[1]['qa_verdict'] == 'accept'
    assert payloads[1]['extras']['qa_review']['candidate_identity'] == 'a' * 40
    assert payloads[1]['extras']['qa_review']['gate_evidence_digest'] == 'b' * 64
    assert payloads[2]['completion_kind'] == 'implementation_ready'
    assert payloads[2]['qa_attestation']['stream_id'] == 'local:independent-qa'


@pytest.mark.parametrize('provider,choice', [('claude', 'claude/claude-opus-5-6/high'), ('codex', 'codex/gpt-6.3-astra/medium')])
def test_setup_without_a_model_takes_the_default_and_says_so(tmp_path, monkeypatch, capsys, provider, choice):
    Service(monkeypatch)
    arguments = args(tmp_path)
    arguments.provider, arguments.model, arguments.effort = provider, None, None
    assert '/'.join(bootstrap.bootstrap(arguments)['effective_tuple'].values()) == choice
    assert capsys.readouterr().err == (f'Nova will run {choice}. To choose another model, add --model and --effort. '
                                       'The command agent-orch models lists the names.\n')


def test_setup_defaults_are_models_that_pentacle_knows():
    from _shared.spawn_profiles import resolve_fresh_spawn
    for provider, (model, effort) in bootstrap.DEFAULTS.items():
        resolved = resolve_fresh_spawn(provider=provider, model=model, effort=effort)
        assert (resolved['model'], resolved['effort']) == (model, effort)


@pytest.mark.parametrize('model,effort,choice', [('gpt-6-luna', None, 'gpt-6-luna medium'), (None, 'high', 'gpt-6.3-astra high'),
                                                 ('gpt-6-sol', 'low', 'gpt-6-sol low')])
def test_what_the_person_names_wins_over_the_default(tmp_path, monkeypatch, model, effort, choice):
    Service(monkeypatch)
    arguments = args(tmp_path)
    arguments.model, arguments.effort = model, effort
    assert ' '.join(list(bootstrap.bootstrap(arguments)['effective_tuple'].values())[1:]) == choice


def test_a_provider_without_a_default_asks_for_the_model_before_anything_starts(tmp_path, monkeypatch):
    service = Service(monkeypatch)
    arguments = args(tmp_path)
    arguments.provider, arguments.model, arguments.effort = 'gemini', None, None
    with pytest.raises(bootstrap.SetupError, match='with --model and --effort'):
        bootstrap.bootstrap(arguments)
    assert service.spawns == [] and not arguments.private_workspace.exists()


@pytest.mark.parametrize('case', ['changed', 'first', 'not proven', 'not ready'])
def test_readback_accepts_only_a_change_that_the_service_recorded(tmp_path, monkeypatch, case):
    service = Service(monkeypatch)
    arguments = args(tmp_path)
    arguments.provider, arguments.model, arguments.effort = 'claude', None, None
    first = bootstrap.bootstrap(arguments)
    new = dict(service.sessions[0], stream_id='local:new', session_name='new', session_generation='second',
               effective_model='claude-sonnet-5-6', effective_effort='low', bootstrap_state='ready')
    if case == 'not ready':
        new['bootstrap_state'] = 'starting'
    service.sessions += [new, dict(stream_id='local:assistant', title='Nova', status='open')]
    bound = service.sessions[0] if case == 'first' else new
    binding = dict(type='assistant.binding.ok', stream_id=bound['stream_id'], generation=bound['session_generation'],
                   source='durable' if case in ('changed', 'not ready') else 'env')
    rpc = service.rpc
    monkeypatch.setattr(service, 'rpc', lambda payload: binding if payload['type'] == 'assistant.binding' else rpc(payload))
    monkeypatch.setitem(bootstrap.DEFAULTS, 'claude', ('claude-of-a-later-release', 'high'))
    arguments = args(tmp_path, '--readback')
    arguments.provider, arguments.model, arguments.effort = 'claude', None, None
    if case in ('not proven', 'not ready'):
        with pytest.raises(RuntimeError, match='restart readback failed'):
            bootstrap.bootstrap(arguments)
        return
    checked = bootstrap.bootstrap(arguments)
    assert checked['backend_stream_id'] == bound['stream_id'] and checked['activation'] == 'restart_binding_verified'
    assert checked['effective_tuple']['model'] == ('claude-sonnet-5-6' if case == 'changed' else first['effective_tuple']['model'])
