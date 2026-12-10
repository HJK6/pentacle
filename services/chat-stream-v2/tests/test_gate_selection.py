import subprocess
import sys
from pathlib import Path

import pytest

from tools.gate_selection import resolve
from tools.run_gate import MERGE_TIERS


def _run_changed_tests(repo, args, env):
    # Use the fixture's main as its authority, with candidate commits on detached HEAD.
    driver = """
from pathlib import Path
import runpy
import sys

tools = Path.cwd() / "services/chat-stream-v2/tools"
sys.path.insert(0, str(tools.parent))
from tools import gate_base
gate_base.AUTHORITY = str(Path.cwd())
sys.argv = [str(tools / "run_gate.py"), "unit", "--changed-tests", *sys.argv[1:]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    env = {**env, "PENTACLE_GATE_WINDOW": "pytest session"}
    return subprocess.run([sys.executable, "-c", driver, *args], cwd=repo, env=env, text=True,
                          capture_output=True, timeout=45)


def test_resolves_import_chain_changed_test_table_and_unmapped(tmp_path):
    service = tmp_path / 'services/chat-stream-v2'
    (service / 'tests').mkdir(parents=True)
    (service / 'leaf.py').write_text('VALUE = 1\n')
    (service / 'middle.py').write_text('import leaf\n')
    (service / 'top.py').write_text('from middle import VALUE\n')
    (service / 'tests/test_chain.py').write_text('import top\n')
    (service / 'tests/test_changed.py').write_text('pass\n')
    (service / 'tests/test_link.py').write_text('pass\n')
    prefix = 'services/chat-stream-v2/'
    selected, unmapped = resolve(tmp_path, [prefix + 'leaf.py', prefix + 'tests/test_changed.py',
                                          prefix + 'data.json', 'other.txt'],
                                 {prefix + 'data.json': ['tests/test_link.py']})
    assert selected == ['tests/test_chain.py', 'tests/test_changed.py', 'tests/test_link.py']
    assert unmapped == ['other.txt']
    assert MERGE_TIERS == ('contract', 'unit', 'smoke')


def test_bare_helper_package_init_and_conftest_select_tests(tmp_path):
    service = tmp_path / 'services/chat-stream-v2'
    (service / 'tests').mkdir(parents=True)
    (service / 'pkg').mkdir()
    (service / 'tests/extra').mkdir()
    (service / 'pkg/__init__.py').write_text('VALUE = 1\n')
    (service / 'tests/helpers.py').write_text('VALUE = 1\n')
    (service / 'tests/conftest.py').write_text('')
    (service / 'tests/extra/nested.py').write_text('VALUE = 1\n')
    (service / 'tests/extra/bridge.py').write_text('from nested import VALUE\n')
    (service / 'tests/test_nested.py').write_text('from extra import bridge\n')
    (service / 'tests/test_helper.py').write_text('from helpers import VALUE\n')
    (service / 'tests/test_package.py').write_text('import pkg\n')
    prefix = 'services/chat-stream-v2/'
    assert resolve(tmp_path, [prefix + 'tests/helpers.py'])[0] == ['tests/test_helper.py']
    assert resolve(tmp_path, [prefix + 'pkg/__init__.py'])[0] == ['tests/test_package.py']
    assert resolve(tmp_path, [prefix + 'tests/extra/nested.py'])[0] == ['tests/test_nested.py']
    assert resolve(tmp_path, [prefix + 'tests/conftest.py'])[0] == [
        'tests/test_helper.py', 'tests/test_nested.py', 'tests/test_package.py']


def test_selected_empty_shard_passes_through_gate(tmp_path):
    import json
    import os

    source = Path(__file__).resolve().parents[3]
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'clone', '--quiet', '--shared', str(source), str(repo)], check=True)
    subprocess.run(['git', 'update-ref', 'refs/heads/main', 'HEAD'], cwd=repo, check=True)
    subprocess.run(['git', 'checkout', '--detach', '--quiet'], cwd=repo, check=True)
    test = repo / 'services/chat-stream-v2/tests/test_shard_fixture.py'
    test.write_text('def test_only(): pass\n')
    # Keep this the only selected test, so one of the two shards is empty.
    config = repo / 'scripts/test-selection.json'
    config.write_text(json.dumps({**json.loads(config.read_text()), 'service_py_always_selects': []}))
    subprocess.run(['git', 'add', str(test.relative_to(repo)), 'scripts/test-selection.json'], cwd=repo, check=True)
    subprocess.run(['git', '-c', 'user.name=Test Agent', '-c', 'user.email=test@example.invalid',
                    'commit', '-qm', 'Add one selected test'], cwd=repo, check=True)
    env = os.environ.copy()
    env['V2_PYTHON_BIN'] = sys.executable
    empty = 0
    for shard in range(2):
        evidence = tmp_path / f'evidence-{shard}'
        result = _run_changed_tests(repo, ['--shard-index', str(shard), '--shard-count', '2',
                                           '--evidence-dir', str(evidence)], env)
        assert result.returncode == 0, result.stdout + result.stderr
        empty += 'no selected tests for this shard' in result.stdout
        assert json.loads((evidence / 'v2-unit-evidence.json').read_text())['passed'] is True
    assert empty == 1


PIN, HELPED = 'tests/fixtures/pin.json', 'tests/fixtures/helped.txt'


@pytest.mark.parametrize('changed, expected', [
    ([PIN], ['tests/test_pin.py']),
    ([HELPED], ['tests/test_helped.py']),
    ([PIN, 'leaf.py'], ['tests/test_leaf.py', 'tests/test_pin.py']),
])
def test_test_data_file_adds_tests_that_name_it(tmp_path, changed, expected):
    prefix = 'services/chat-stream-v2/'
    service = tmp_path / prefix
    (service / 'tests/fixtures').mkdir(parents=True)
    (service / 'leaf.py').write_text('VALUE = 1\n')
    (service / 'tests/helper.py').write_text('NAME = "helped.txt"\n')
    (service / 'tests/test_pin.py').write_text('PIN = "fixtures/pin.json"\n')
    (service / 'tests/test_helped.py').write_text('import helper\n')
    (service / 'tests/test_leaf.py').write_text('import leaf\n')
    assert resolve(tmp_path, [prefix + path for path in changed]) == (expected, [])


@pytest.mark.parametrize('fixture, test', [
    ('feature_rules.json', 'tests/test_feature_rules.py'),
    ('h2_capabilities/process_rows.txt', 'tests/test_capabilities.py'),
])
def test_real_pinned_fixture_selects_its_test(fixture, test):
    repo = Path(__file__).resolve().parents[3]
    selected, _ = resolve(repo, ['services/chat-stream-v2/tests/fixtures/' + fixture])
    assert test in selected


FIXTURE = 'services/chat-stream-v2/tests/test_shard_fixture.py'
# Built in pieces so no module here names it by basename.
UNNAMED = 'services/chat-stream-v2/tests/fixtures/' + '.'.join(['unnamed', 'json'])


@pytest.mark.parametrize('changes, full', [
    ({'notes.md': '# notes\n'}, 'empty selection'),
    ({'scripts/gate_env.py': '\n', FIXTURE: 'def test_only(): pass\n'}, 'harness change scripts/gate_env.py'),
    ({FIXTURE: 'def test_only(): pass\n'}, None),
    ({FIXTURE: 'def test_only(): pass\n', 'notes.md': '# notes\n'}, None),
    ({FIXTURE: 'def test_only(): pass\n', UNNAMED: '{}\n'}, f'harness change {UNNAMED}'),
])
def test_empty_or_harness_stack_runs_full_unit_tier(tmp_path, changes, full):
    import os

    source = Path(__file__).resolve().parents[3]
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'clone', '--quiet', '--shared', str(source), str(repo)], check=True)
    subprocess.run(['git', 'update-ref', 'refs/heads/main', 'HEAD'], cwd=repo, check=True)
    subprocess.run(['git', 'checkout', '--detach', '--quiet'], cwd=repo, check=True)
    for path, text in changes.items():
        with open(repo / path, 'a') as handle:
            handle.write(text)
    subprocess.run(['git', 'add', *changes], cwd=repo, check=True)
    subprocess.run(['git', '-c', 'user.name=Test Agent', '-c', 'user.email=test@example.invalid',
                    'commit', '-qm', 'Change the stack'], cwd=repo, check=True)
    env = os.environ.copy()
    env['V2_PYTHON_BIN'] = sys.executable
    # Full collection is emptied so the full tier stays fast; an explicit selected path is still collected.
    env['PYTEST_ADDOPTS'] = '--ignore-glob=tests/test_*.py'
    result = _run_changed_tests(repo, ['--evidence-dir', str(tmp_path / 'evidence')], env)
    command = next((line for line in result.stdout.splitlines() if line.startswith('[v2-gate] unit: ')), '').split()
    if full:
        assert f'[v2-gate] full unit tier: {full}' in result.stdout, result.stdout + result.stderr
        assert 'tests' in command and 'tests/test_shard_fixture.py' not in command
    else:
        assert 'full unit tier' not in result.stdout
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'tests/test_shard_fixture.py' in command and 'tests' not in command


def test_unselected_empty_unit_collection_fails(tmp_path):
    import json
    import os

    repo = Path(__file__).resolve().parents[3]
    evidence = tmp_path / 'empty-evidence'
    env = os.environ.copy()
    env['V2_PYTHON_BIN'] = sys.executable
    env['PYTEST_ADDOPTS'] = '--ignore-glob=tests/test_*.py'
    result = subprocess.run([sys.executable, str(repo / 'services/chat-stream-v2/tools/run_gate.py'),
                             'unit', '--evidence-dir', str(evidence)], cwd=repo, env=env, text=True,
                            capture_output=True, timeout=45)
    assert result.returncode != 0, result.stdout + result.stderr
    report = json.loads((evidence / 'v2-unit-evidence.json').read_text())
    assert report['passed'] is False
    assert report['tiers'][0]['reason'] == 'no_tests_collected'


def test_moved_flat_module_keeps_transitive_selection(tmp_path):
    import json

    prefix = 'services/chat-stream-v2/'
    service = tmp_path / prefix
    (service / 'tests').mkdir(parents=True)
    (service / 'features/workflow').mkdir(parents=True)
    (service / 'features/workflow/recurrence.py').write_text('VALUE = 1\n')
    (service / 'scheduler.py').write_text('import recurrence\n')
    (service / 'tests/test_schedule.py').write_text('import scheduler\n')
    (tmp_path / 'scripts').mkdir()
    old, new = prefix + 'recurrence.py', prefix + 'features/workflow/recurrence.py'
    (tmp_path / 'scripts/test-selection.json').write_text(json.dumps({'module_aliases': {new: old}}))
    assert resolve(tmp_path, [old]) == resolve(tmp_path, [new]) == (['tests/test_schedule.py'], [])
    (service / 'features/workflow/recurrence.py').unlink()
    assert resolve(tmp_path, [new]) == (['tests/test_schedule.py'], [])
    assert resolve(tmp_path, [prefix + 'features/workflow/unknown.py'])[1] == [prefix + 'features/workflow/unknown.py']


@pytest.mark.parametrize('changed, expected', [
    (['leaf.py'], (['tests/test_leaf.py', 'tests/test_pins.py'], [])),
    (['tests/test_leaf.py'], (['tests/test_leaf.py', 'tests/test_pins.py'], [])),
    (['README.md', 'scripts/tool.py'], ([], ['README.md', 'scripts/tool.py'])),
    (['tests/fixtures/pin.json'], (['tests/test_leaf.py'], [])),
    (['lone.py'], ([], ['lone.py'])),
])
def test_service_py_change_adds_always_selected_tests(tmp_path, changed, expected):
    import json

    prefix = 'services/chat-stream-v2/'
    service = tmp_path / prefix
    (service / 'tests').mkdir(parents=True)
    (service / 'leaf.py').write_text('VALUE = 1\n')
    (service / 'lone.py').write_text('VALUE = 1\n')
    (service / 'tests/test_leaf.py').write_text('import leaf\nPIN = "pin.json"\n')
    (service / 'tests/test_pins.py').write_text('pass\n')
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/test-selection.json').write_text(
        json.dumps({'service_py_always_selects': ['tests/test_pins.py']}))
    paths = [path if path.startswith(('README', 'scripts/')) else prefix + path for path in changed]
    selected, unmapped = resolve(tmp_path, paths)
    assert (selected, [path.removeprefix(prefix) for path in unmapped]) == expected


def test_real_service_module_selects_feature_rules():
    repo = Path(__file__).resolve().parents[3]
    assert 'tests/test_feature_rules.py' in resolve(repo, ['services/chat-stream-v2/event_push.py'])[0]
