"""Prompt boundaries tested against real builders, with provider execution intercepted."""
import copy
import json
import pytest
from _shared.spawn_profiles import resolve_test_profile, test_prompt_tuple as profile_tuple
from tools import spawn_fleet_smoke as smoke
from tools import busy_seat_send_probe as busy


def test_busy_probe_reads_catalog_instead_of_its_own_model_constants(monkeypatch):
    profile = resolve_test_profile()
    calls = []
    monkeypatch.setattr(busy, 'run', lambda argv: (calls.append(argv) or 0,
        json.dumps({'test_prompt_profile': profile})))
    assert busy.test_profile_from_daemon() == profile
    assert calls == [['agent-orch', 'profiles']]
    monkeypatch.setattr(busy, 'run', lambda argv: (0, '{}'))
    with pytest.raises(ValueError): busy.test_profile_from_daemon()


@pytest.mark.parametrize('change', ['missing', 'digest', 'tuple', 'settings'])
def test_smoke_refuses_bad_or_drifted_profile_before_spawn(change):
    profile = resolve_test_profile()
    current = copy.deepcopy(profile)
    if change == 'missing': current = None
    elif change == 'digest': current['profile_sha256'] = '0' * 64
    elif change == 'tuple': current['providers']['codex']['effort'] = 'invalid'
    else: current['settings_sha256']['spawn_defaults.json'] = '0' * 64
    calls = []
    def rpc(payload, expected):
        calls.append(payload['type'])
        return {'type': 'spawn_catalog_get.ok', 'test_prompt_profile': current}
    with pytest.raises(RuntimeError):
        smoke.run_cell('fixture', 'codex', 'prompted', rpc=rpc, wait_ready=lambda *_: None,
            wait_event=lambda *_: None, verify_teardown=None, test_profile_snapshot=profile)
    assert calls == ['spawn_catalog_get']
