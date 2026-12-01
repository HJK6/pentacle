"""The plain release records the live probe verdict."""
import json
from pathlib import Path

import pytest

from .test_plain_release import PREFIX, git, invoke, rig  # noqa: F401


@pytest.mark.parametrize(('fails', 'verdict', 'code'), [(False, 'passed', 0), (True, 'failed', 6)])
def test_probe_verdict_recorded(rig, tmp_path, monkeypatch, fails, verdict, code):
    monkeypatch.chdir(tmp_path)
    env, rt, state, shas = rig
    directory = tmp_path / 'records'
    directory.mkdir()
    env.update({PREFIX + 'RECORD_DIR': str(directory), PREFIX + 'PROBE_TARGET': 'fixture:target', 'FIXTURE_PROBE_FAIL': str(int(fails))})
    result = invoke(env, shas['target'])
    assert result.returncode == code, result
    records = list(directory.glob('*.json'))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record['probe_verdict'] == verdict
    assert Path(record['probe_path']).name == records[0].stem + '.probe.jsonl'
    assert Path(record['probe_path']).read_text() == 'probe evidence\n'
    assert git(rt, 'rev-parse', 'HEAD') == shas['target']
