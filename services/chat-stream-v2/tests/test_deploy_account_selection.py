"""Deployment captures account intent; synthetic transports, no runtime writes."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

from deploy.coordinated_runtime import Runtime
from .test_deploy_account_admission import history


def test_coordinated_smoke_invocation_selects_account_and_clears_ambient(tmp_path):
    runtime = Runtime.__new__(Runtime)
    runtime.repo = tmp_path
    runtime.service = object()
    runtime.d = SimpleNamespace(_venv_python=lambda *_: '/fixture/python')
    scope = {'included_hosts': ['primary'], 'excluded_hosts': []}
    args = runtime.smoke_argv(tmp_path, scope, tmp_path/'machines',
        accounts=['codex=spare', 'claude=primary'], dry_run=True)
    assert args[-5:] == ('--account', 'codex=spare', '--account', 'claude=primary', '--dry-run')
    assert ('-u', 'PENTACLE_SMOKE_ACCOUNTS') == args[args.index('PENTACLE_SMOKE_ACCOUNTS')-1:args.index('PENTACLE_SMOKE_ACCOUNTS')+1]


def test_real_dry_runner_plan_agrees_with_selected_aliases(tmp_path):
    import sys
    runtime = Runtime.__new__(Runtime)
    runtime.repo = Path(__file__).resolve().parents[3]
    runtime.service = object()
    runtime.d = SimpleNamespace(_venv_python=lambda *_: sys.executable)
    runtime.runner = lambda args, cwd: subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    machines = tmp_path/'machines.json'
    machines.write_text(json.dumps([{'name': 'primary', 'ssh_target': None}]))
    scope = {'included_hosts': ['primary'], 'excluded_hosts': [], 'optional_hosts': []}
    plan = runtime.smoke_plan(runtime.repo, scope, machines, accounts=['codex=spare', 'claude=primary'])
    assert {r['account'] for r in plan['cells'] if r['provider'] == 'codex'} == {'spare'}


def test_explicit_helper_proof_selection_is_independent_of_defaults(history):
    runtime, ledger, database, *_ = history
    snapshot = runtime.account_snapshot(ledger.policy, database,
        accounts=['codex=spare', 'claude=spare'], scope={'included_hosts': ['host-a']})
    assert {r['alias'] for r in snapshot['selected_bindings']} == {'spare'}
    assert {r[2] for r in snapshot['defaults']} == {'primary'}


def test_explicit_snapshot_and_prior_qualification_survive_hash_seed_changes(history, tmp_path):
    runtime, ledger, database, *_ = history
    scope = {'included_hosts': ['host-b', 'host-a']}
    accounts = ['codex=spare', 'claude=primary']
    snapshot = runtime.account_snapshot(ledger.policy, database, accounts=accounts, scope=scope)
    sha = 'a' * 40
    stamp = {
        'sha': sha, 'daemon_runtime_readback': {'sha': sha},
        'daemon_boot_readback': {'outcome': 'observed'},
        'fleet_smoke': {'outcome': 'passed', 'cells': [
            {'host': binding['host'], 'provider': binding['provider'],
             'prompt_mode': mode, 'outcome': 'passed', 'account_binding': binding}
            for binding in snapshot['selected_bindings'] for mode in ('prompted', 'promptless')]},
    }
    inputs = tmp_path / 'snapshot-inputs.json'
    inputs.write_text(json.dumps({'policy': ledger.policy, 'accounts': accounts,
                                 'scope': scope, 'stamp': stamp}))
    program = textwrap.dedent("""\
        import copy, json, sys
        from pathlib import Path
        service = Path(sys.argv[1])
        sys.path[:0] = [str(service), str(service.parent)]
        from deploy.coordinated import Invalid
        from deploy.coordinated_runtime import Runtime
        from deploy.restoration import qualified_prior
        inputs = json.loads(Path(sys.argv[3]).read_text())
        runtime = Runtime.__new__(Runtime)
        snapshot = runtime.account_snapshot(inputs['policy'], sys.argv[2],
            accounts=inputs['accounts'], scope=inputs['scope'])
        selected = snapshot['selected_bindings']
        stamp = inputs['stamp']
        qualification = qualified_prior(stamp, stamp['sha'], selected)
        for field in ('generation', 'executable_sha256'):
            wrong = copy.deepcopy(selected)
            wrong[0][field] = 'different-from-qualified-binding'
            try:
                qualified_prior(stamp, stamp['sha'], wrong)
            except Invalid:
                pass
            else:
                raise AssertionError(field + ' drift must remain refused')
        print(json.dumps({'accounts': snapshot, 'prior_qualification': qualification}))
    """)
    service = Path(__file__).resolve().parents[1]
    results = [json.loads(subprocess.check_output(
        [sys.executable, '-c', program, str(service), str(database), str(inputs)],
        env={**os.environ, 'PYTHONHASHSEED': str(seed)}, text=True, timeout=20))
        for seed in range(4)]
    assert all(result == results[0] for result in results[1:]), (
        'Account snapshots and prior qualification must match across process hash seeds')
