"""Optional portable hosts skip only proven offline cells; required cells gate."""
import json

import pytest
from tools import spawn_fleet_smoke as smoke


def _rows(host, outcome='passed', reason=None):
    return [{'host': host, 'provider': provider, 'prompt_mode': mode, 'outcome': outcome, **({'reason': reason} if reason else {})}
            for provider in ('claude', 'codex') for mode in ('prompted', 'promptless')]


def config(tmp_path):
    path = tmp_path / 'machines.json'
    path.write_text(json.dumps([
        {'name': 'primary', 'ssh_target': None},
        {'name': 'required', 'ssh_target': 'required.example.com'},
        {'name': 'portable', 'ssh_target': 'portable.example.com', 'smoke_optional': True},
    ]))
    return path


def test_scheduled_smoke_optional_offline_is_pass(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('PENTACLE_MACHINES_FILE', str(config(tmp_path)))
    monkeypatch.delenv('PENTACLE_MACHINES_JSON', raising=False)
    monkeypatch.delenv('PENTACLE_SMOKE_HOSTS', raising=False)
    monkeypatch.delenv('PENTACLE_SMOKE_EXCLUDED_HOSTS', raising=False)
    offline = _rows('portable', 'UNTESTED', 'host_unavailable')
    def complete_matrix(*args, evidence, **kwargs):
        evidence.extend(_rows('primary') + _rows('required') + offline)
        return [{**row, 'class': 'untested'} for row in offline]
    monkeypatch.setattr(smoke, 'run_matrix', complete_matrix)
    assert smoke.main([]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['status'] == 'PASS' and payload['ok']
    assert payload['skipped'][0]['outcome'] == 'SKIPPED_OFFLINE'
    assert not payload['untested']


@pytest.mark.parametrize('missing_host', [None, 'required', 'portable'])
def test_scheduled_missing_cell_evidence_stays_untested(tmp_path, monkeypatch, capsys, missing_host):
    monkeypatch.setenv('PENTACLE_MACHINES_FILE', str(config(tmp_path)))
    for key in ('PENTACLE_MACHINES_JSON', 'PENTACLE_SMOKE_HOSTS', 'PENTACLE_SMOKE_EXCLUDED_HOSTS'):
        monkeypatch.delenv(key, raising=False)
    rows = _rows('primary') + _rows('required') + _rows('portable')
    def incomplete_matrix(*args, evidence, **kwargs):
        if missing_host is None:
            return [dict(host='portable', provider='codex', prompt_mode='promptless',
                         **{'class': 'untested', 'reason': 'host_unavailable'})]
        evidence.extend(row for row in rows if not (row['host'] == missing_host
                        and row['provider'] == 'codex' and row['prompt_mode'] == 'promptless'))
        return []
    monkeypatch.setattr(smoke, 'run_matrix', incomplete_matrix)
    assert smoke.main([]) == smoke.EXIT_UNTESTED
    payload = json.loads(capsys.readouterr().out)
    assert payload['status'] == 'UNTESTED' and not payload['ok']
    assert any(row['reason'] == 'missing_evidence' for row in payload['untested'])


@pytest.mark.parametrize('value', ['true', 1, None])
def test_optional_flag_requires_boolean(tmp_path, value):
    from machines import load_machines
    path = config(tmp_path)
    rows = json.loads(path.read_text())
    rows[-1]['smoke_optional'] = value
    path.write_text(json.dumps(rows))
    with pytest.raises(ValueError, match='smoke_optional'):
        load_machines({'PENTACLE_MACHINES_FILE': str(path)})
