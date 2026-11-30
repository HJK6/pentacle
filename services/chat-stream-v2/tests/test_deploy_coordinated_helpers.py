"""Coordinated deployment contract; private stand-ins, no production endpoints."""
import asyncio
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from deploy import coordinated as c


def test_actual_identity_and_account_verifier_accept_only_matching_source_pairs(tmp_path, monkeypatch):
    from account_executor import AccountExecutor
    from provider_accounts import AccountError
    from provider_cli_fixtures import release_pair
    from test_account_rotation import binding
    from dataclasses import replace
    from deploy.coordinated_runtime import code_identity_at
    from provider_cli_artifact import code_identity
    source = Path(code_identity.__code__.co_filename).parent
    modules = []
    for label in ("old", "new"):
        root = tmp_path / label / "services/chat-stream-v2"
        root.mkdir(parents=True)
        shutil.copytree(source.parent / "_shared", root.parent / "_shared", ignore=shutil.ignore_patterns("__pycache__"))
        for path in source.glob("*.py"): shutil.copy2(path, root / path.name)
        if label == "new":
            path = root / "provider_accounts.py"; path.write_text(path.read_text() + "\n# changed identity input\n")
        spec = importlib.util.spec_from_file_location("identity_" + label, root / "provider_cli_artifact.py")
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        modules.append(module)
        repo = root.parents[1]
        for argv in (["git", "init", "-q"], ["git", "add", "."], ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", label]):
            subprocess.run(argv, cwd=repo, check=True, capture_output=True)
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        assert code_identity_at(repo, sha, lambda argv, cwd: subprocess.run(argv, cwd=cwd, text=True, capture_output=True)) == module.code_identity()
    assert modules[0].code_identity() != modules[1].code_identity()
    pin = release_pair()
    account = replace(binding(), executable_sha256=pin["providers"]["codex"]["artifacts"]["darwin-arm64"]["native_sha256"])
    for consumer in modules:
        monkeypatch.setitem(sys.modules, "provider_cli_artifact", consumer)
        for helper in modules:
            async def execute(*args, **kwargs):
                return {"outcome": "ok", "binding_key": account.key, "platform": "darwin-arm64",
                    "artifact": pin["providers"]["codex"]["artifacts"]["darwin-arm64"],
                    "pin_revision": pin["revision"], "pin_digest": consumer.digest(pin), "code_identity": helper.code_identity()}
            executor = AccountExecutor(None, None, execute=execute)
            if helper is consumer:
                assert asyncio.run(executor.verify_artifact(account, pin))["code_identity"] == consumer.code_identity()
            else:
                with pytest.raises(AccountError, match="provider_cli_pin_mismatch"):
                    asyncio.run(executor.verify_artifact(account, pin))


def test_managed_helper_root_is_stable_after_a_coordinated_release(tmp_path):
    from deploy.coordinated_runtime import helper_release_root, HELPER
    root = helper_release_root(tmp_path / "runtime" / HELPER)
    assert root == tmp_path / ".pentacle-account-helpers"
    assert helper_release_root(root / ("a" * 40) / "app" / HELPER) == root
    with pytest.raises(c.Invalid): helper_release_root(root / "malformed" / "app" / HELPER)


@pytest.mark.parametrize('kind', ['exit', 'timeout'])
def test_helper_child_refusal_keeps_bounded_redacted_diagnostics(monkeypatch, kind):
    from deploy.coordinated_runtime import Runtime
    runtime = object.__new__(Runtime)
    secret = 'CanarySecretValue123456789012345'
    stdout = 'x' * 5000 + '\n{"outcome":"account_busy"}\n'
    stderr = ('Authorization: Bearer short-secret\npassword=short-password\ntoken=short-token\n'
              'api_key: "' + secret + '"\n' + secret + '\nhttps://person:short-pass@example.invalid\n'
              '\x1bTraceback: lock unavailable\n')
    failure = (subprocess.CalledProcessError(1, ['ssh', '--private-token=' + secret], output=stdout, stderr=stderr)
               if kind == 'exit' else subprocess.TimeoutExpired(['ssh', secret], 210, output=stdout.encode(), stderr=stderr.encode()))
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(runtime, '_helper_proof', fail)
    with pytest.raises(c.Invalid) as caught:
        runtime.helper_proof({}, {}, 'identity', {}, 'sha')
    detail = str(caught.value)
    assert 'ssh' in detail and 'account_busy' in detail and 'lock unavailable' in detail
    assert kind == 'timeout' and '210' in detail or kind == 'exit' and 'rc=1' in detail
    assert len(detail) < 2600
    assert all(value not in detail for value in [secret, 'short-secret', 'short-password', 'short-token', 'short-pass', '--private-token'])
    assert '\x1b' not in detail


def test_helper_child_refusal_uses_actual_local_subprocess(monkeypatch):
    from deploy.coordinated_runtime import Runtime, load_installer
    runtime = object.__new__(Runtime)
    runtime.installer = load_installer(Path(__file__).resolve().parents[3])
    helper = {'target': {'name': 'fixture', 'ssh': '', 'root': '/unused', 'local': True}}
    def child(*args, **kwargs):
        return runtime.remote_json(helper, [sys.executable, '-c',
            'import sys; print(\'{"outcome":"account_busy"}\'); print("lock unavailable",file=sys.stderr); sys.exit(1)'])
    monkeypatch.setattr(runtime, '_helper_proof', child)
    with pytest.raises(c.Invalid, match='account_busy') as caught:
        runtime.helper_proof({}, {}, '', {}, '')
    assert 'lock unavailable' in str(caught.value) and '"argv0": "sh"' in str(caught.value)


@pytest.mark.parametrize('returncode,output', [(1,'{"outcome":"account_host_failed"}'),
    (255,'{"outcome":"account_busy"}'), (1,'{"outcome":"account_busy","extra":true}'), (1,'not-json')])
def test_helper_nonbusy_child_failures_never_wait(monkeypatch, returncode, output):
    from deploy.coordinated_runtime import Runtime
    runtime = object.__new__(Runtime)
    calls = []
    def remote(*args, **kwargs):
        calls.append(1)
        raise subprocess.CalledProcessError(returncode, ['ssh'], output=output, stderr='')
    runtime.installer = SimpleNamespace(Target=lambda **kwargs:None, _remote=remote)
    monkeypatch.setattr(runtime, '_helper_proof', lambda *args, **kwargs: runtime.remote_json({'target':{}},
        ['python','provider_account_host.py','verify-artifact']))
    with pytest.raises(c.Invalid): runtime.helper_proof({}, {}, '', {}, '')
    assert len(calls) == 1


@pytest.mark.parametrize('failure', ['nonbusy', 'timeout'])
def test_failure_after_busy_is_not_retried(monkeypatch, failure):
    import deploy.coordinated_runtime as module
    runtime = object.__new__(module.Runtime)
    calls = []
    def remote(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, ['ssh'], output='{"outcome":"account_busy"}', stderr='')
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(['ssh'], .01, stderr=b'connection stalled')
        raise subprocess.CalledProcessError(255, ['ssh'], output='', stderr='connection closed')
    runtime.installer = SimpleNamespace(Target=lambda **kwargs:SimpleNamespace(name='fixture'), _remote=remote)
    monkeypatch.setattr(module, 'HELPER_BUSY_BACKOFF_SECONDS', .001)
    monkeypatch.setattr(runtime, '_helper_proof', lambda *args, **kwargs: runtime.remote_json({'target':{}},
        ['python','provider_account_host.py','verify-artifact']))
    with pytest.raises(c.Invalid, match='connection'):
        runtime.helper_proof({}, {}, '', {}, '')
    assert len(calls) == 2
    assert runtime.helper_wait_events[-1]['last_outcome'] == ('child_timeout' if failure == 'timeout' else 'child_failed')


def test_busy_deadline_is_shared_and_exhaustion_records_waits(monkeypatch):
    import deploy.coordinated_runtime as module
    runtime = object.__new__(module.Runtime)
    calls, observed = [], []
    def remote(*args, **kwargs):
        calls.append(1)
        raise subprocess.CalledProcessError(1, ['ssh'], output='{"outcome":"account_busy"}', stderr='')
    runtime.installer = SimpleNamespace(Target=lambda **kwargs:SimpleNamespace(name='fixture'), _remote=remote)
    runtime.helper_wait_observer = observed.append
    monkeypatch.setattr(module, 'HELPER_BUSY_DEADLINE_SECONDS', .08)
    monkeypatch.setattr(module, 'HELPER_BUSY_BACKOFF_SECONDS', .01)
    monkeypatch.setattr(runtime, '_helper_proof', lambda *args, **kwargs: runtime.remote_json({'target':{}},
        ['python','provider_account_host.py','verify-artifact']))
    with pytest.raises(c.Invalid, match='account_busy') as caught:
        runtime.helper_proof({}, {}, '', {}, '')
    waits = runtime.helper_wait_events
    assert observed == waits
    assert len(waits) >= 2 and waits[-1]['elapsed_seconds'] >= .08
    assert waits[-1]['last_outcome'] == 'account_busy'
    assert waits[-1]['attempt_count'] == len(calls)
    assert 'attempt_count' in str(caught.value)
    before = len(calls)
    # A later proof does not get another deadline or sleep budget.
    with pytest.raises(c.Invalid, match='account_busy'):
        runtime.helper_proof({}, {}, '', {}, '')
    assert len(calls) == before + 1


def test_busy_then_ok_returns_the_proof(monkeypatch):
    import deploy.coordinated_runtime as module
    runtime = object.__new__(module.Runtime)
    calls = []
    def remote(*args, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise subprocess.CalledProcessError(1, ['ssh'], output='{"outcome":"account_busy"}', stderr='')
        return '{"outcome":"ok"}'
    runtime.installer = SimpleNamespace(Target=lambda **kwargs:SimpleNamespace(name='fixture'), _remote=remote)
    monkeypatch.setattr(module, 'HELPER_BUSY_BACKOFF_SECONDS', .001)
    monkeypatch.setattr(runtime, '_helper_proof', lambda *args, **kwargs: runtime.remote_json({'target':{}},
        ['python','provider_account_host.py','verify-artifact']))
    assert runtime.helper_proof({}, {}, '', {}, '') == {'outcome': 'ok'}
    assert len(calls) == 3
    assert [row['last_outcome'] for row in runtime.helper_wait_events] == ['account_busy', 'account_busy', 'ok']
    assert runtime.helper_wait_events[-1]['attempt_count'] == 3


def test_busy_outside_artifact_command_is_not_retried(monkeypatch):
    from deploy.coordinated_runtime import Runtime
    runtime = object.__new__(Runtime)
    calls = []
    def remote(*args, **kwargs):
        calls.append(1)
        raise subprocess.CalledProcessError(1, ['sh'], output='{"outcome":"account_busy"}', stderr='')
    runtime.installer = SimpleNamespace(Target=lambda **kwargs:None, _remote=remote)
    monkeypatch.setattr(runtime, '_helper_proof', lambda *args, **kwargs: runtime.remote_json({'target':{}}, ['python','-c','closure']))
    with pytest.raises(c.Invalid): runtime.helper_proof({}, {}, '', {}, '')
    assert calls == [1]
