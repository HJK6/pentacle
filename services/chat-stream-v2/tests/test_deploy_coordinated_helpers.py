"""Release helper contract; private stand-ins, no production endpoints."""
import asyncio
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from deploy import coordinated as c
from test_plain_release import rig  # noqa: F401  (fixture)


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
    helper = {'target': {}}
    proof = ['python', 'provider_account_host.py', 'verify-artifact']
    with pytest.raises(subprocess.CalledProcessError): runtime.remote_json(helper, proof)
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
    helper = {'target': {}}
    proof = ['python', 'provider_account_host.py', 'verify-artifact']
    with pytest.raises((subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        runtime.remote_json(helper, proof)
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
    helper = {'target': {}}
    proof = ['python', 'provider_account_host.py', 'verify-artifact']
    with pytest.raises(subprocess.CalledProcessError) as caught:
        runtime.remote_json(helper, proof)
    waits = runtime.helper_wait_events
    assert observed == waits
    assert len(waits) >= 2 and waits[-1]['elapsed_seconds'] >= .08
    assert waits[-1]['last_outcome'] == 'account_busy'
    assert waits[-1]['attempt_count'] == len(calls)
    assert caught.value.helper_wait == waits[-1]
    before = len(calls)
    # A later proof does not get another deadline or sleep budget.
    with pytest.raises(subprocess.CalledProcessError):
        runtime.remote_json(helper, proof)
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
    helper = {'target': {}}
    proof = ['python', 'provider_account_host.py', 'verify-artifact']
    assert runtime.remote_json(helper, proof) == {'outcome': 'ok'}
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
    helper = {'target': {}}
    proof = ['python', '-c', 'closure']
    with pytest.raises(subprocess.CalledProcessError): runtime.remote_json(helper, proof)
    assert calls == [1]


def test_helper_release_runs_same_preflight(rig, tmp_path, monkeypatch, capsys):
    import json
    from deploy import helper_release as helper
    from test_plain_release import change, clean_prior
    env, rt, state, shas = rig
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    change(state, windows="live")
    args = SimpleNamespace(work=tmp_path / "work", target=shas["helper_change"], dry_run=False, override_windows=None)
    assert helper.release(args) == 2
    assert "no helper was staged" in capsys.readouterr().out
    assert not args.work.exists()
    clean_prior(rt, state, shas["prior"])
    assert [call[0] for call in json.loads(state.read_text())["orch"]] == ["restart-windows"]
    # The override reaches the preflight dry run and the real run alike.
    seen = []
    monkeypatch.setattr(helper.subprocess, "Popen", lambda argv, env: seen.append(argv) or SimpleNamespace(wait=lambda: 2))
    args.override_windows = "urgent fix"
    assert helper.release(args) == 2
    assert seen == [[str(helper.PLAIN), shas["helper_change"], "--dry-run", "--override-windows", "urgent fix"]]


@pytest.mark.parametrize("code,phase", [(7, "released"), (8, "released"), (0, "released"), (6, "released"), (4, None), (130, None)])
def test_helper_release_propagates_incomplete_override_evidence_as_released_7(tmp_path, monkeypatch, capsys, code, phase):
    import json
    from deploy import helper_release as helper
    work = tmp_path / "work"
    codes = iter([0, code])
    monkeypatch.setattr(helper, "plain", lambda args, **kwargs: next(codes))

    def prepare(args, work):
        (work / "state.json").write_text(json.dumps({"hosts": [], "identity": "fixture", "policy": {}}))
        return helper.read(work / "state.json"), None

    monkeypatch.setattr(helper, "prepare", prepare)
    monkeypatch.setattr(helper, "preimage", lambda work, state: None)
    monkeypatch.setattr(helper, "rewrite", lambda work, state, policy: None)
    result = helper.release(SimpleNamespace(work=work, target="a" * 40, dry_run=False, override_windows="urgent"))
    state = json.loads((work / "state.json").read_text())
    out = capsys.readouterr().out
    assert state["plain_release_exit"] == code and state.get("phase") == phase
    if code == 7:
        assert result == 7 and "override-windows record or fact is incomplete" in out and "RELEASED" in out
    elif code == 8:
        assert result == 8 and "peers' pin step failed" in out and "RELEASED" in out
    elif code == 4:
        assert result == 4 and "RELEASED" not in out
    elif code == 130:
        assert result == 5 and "RELEASED" not in out
    else:
        assert result == code
