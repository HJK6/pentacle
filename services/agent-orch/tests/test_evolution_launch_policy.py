import json
from _shared import spawn_profiles as sp


def test_catalog_projects_host_defaults_and_explicit_global_tuple(tmp_path, monkeypatch):
    path = tmp_path / 'spawn_defaults.json'
    path.write_bytes(sp.SPAWN_DEFAULTS_PATH.read_bytes())
    config = json.loads(path.read_text())
    original = config['providers']['claude']
    config['host_overrides'] = {'host-a': {'claude': {'model': 'claude-opus-5-5'}}}
    path.write_text(json.dumps(config))
    monkeypatch.setattr(sp, 'SPAWN_DEFAULTS_PATH', path)
    sp.load_spawn_config.cache_clear()
    cat = sp.catalog()
    assert cat['host_profiles']['host-a']['desktop_manual']['claude'][0] == 'claude-opus-5-5'
    assert cat['profiles']['desktop_manual']['claude'] == (original['model'], original['effort'])
    assert sp.resolve_fresh_spawn(provider='claude', host='host-b')['model'] == original['model']
    selected = sp.resolve_fresh_spawn(provider='claude', host='host-a', model=original['model'], effort=original['effort'], spawn_profile='desktop_manual')
    assert sp.validate_v2(host='host-a', **selected)['resolution_source'] == 'explicit_override'
