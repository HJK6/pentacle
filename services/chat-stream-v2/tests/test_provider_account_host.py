"""Real host executor/registry with fake native subscription counterparts."""
from dataclasses import replace
import hashlib
from pathlib import Path
from types import SimpleNamespace
import pytest
from provider_account_host import NativeHost
from provider_accounts import AccountError


@pytest.fixture(autouse=True)
def _removable_tmp_path(tmp_path):
    """Installed release trees are read-only by design; give the owner write
    access back so pytest and the gate can remove the base temp directory."""
    yield
    for path in (tmp_path, *tmp_path.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            path.chmod(path.stat().st_mode | 0o700)

@pytest.mark.parametrize("provider,platform",[("codex","macos"),("claude","macos"),("claude","wsl")])
def test_host_final_home_activation_idempotence_and_wrong_login_isolation(tmp_path,provider,platform):
    private=tmp_path/"private"; private.mkdir(mode=0o700)
    digest=hashlib.sha256(Path('/bin/echo').read_bytes()).hexdigest()
    cells={f"{provider}:{alias}":{"enabled":True,"expected_provider_id":f"id-{alias}","profile_ref":f"google-{alias}.one",
        "executable":"/bin/echo","version":"fixture","executable_sha256":digest,"platform":platform,
        "model":"fixture-model","effort":"high","cwd":str(tmp_path)} for alias in ("primary","spare")}
    config={"host":"host-a","registry":str(private/"registry.json"),"root":str(private/"homes"),"cells":cells}
    calls=[]; wrong=[False]; native=[]
    def login(account,*args):
        calls.append(account.home)
        if account.provider=='codex' or account.platform=='wsl':
            file=Path(account.home)/('auth.json' if account.provider=='codex' else '.credentials.json')
            file.write_text('fake-only'); file.chmod(0o600)
        return 'ok'
    def observation(account):
        return {"provider_id":"foreign" if wrong[0] else f"id-{account.alias}","pool_id":f"pool-{account.alias}","auth_mode":"subscription"}
    def run(argv,**kwargs):
        native.append(argv)
        return SimpleNamespace(returncode=0,stdout='fixture' if argv[-1]=='--version' else 'OK')
    host=NativeHost(config,run=run,login=login,observation=observation)
    def request(alias,op,generation,expected='unenrolled',action='enroll'):
        return host.handle(action,provider=provider,alias=alias,expected_generation=expected,operation_id=op,generation=generation)
    first=request('primary','one','first')
    assert first['outcome']=='ok' and '/primary/first' in first['binding']['home']
    from _shared.spawn_profiles import test_prompt_tuple
    expected_model, expected_effort = test_prompt_tuple(provider, first['test_profile'])
    turn = next(argv for argv in native if 'Reply exactly OK' in argv)
    assert turn[turn.index('--model') + 1] == expected_model
    assert expected_effort == 'low'
    if provider == 'claude': assert turn[turn.index('--effort') + 1] == expected_effort
    else: assert 'model_reasoning_effort="low"' in turn

    assert request('primary','one','first')==first and len(calls)==1
    peer=request('spare','two','peer')
    assert peer['outcome']=='ok'
    wrong[0]=True
    assert request('primary','three','wrong',expected='first')['outcome']=='account_enrollment_failed'
    assert host.registry.active(provider,'primary','host-a').generation=='first'
    assert host.registry.active(provider,'spare','host-a').generation=='peer'
    with pytest.raises(AccountError,match='account_login_generation_stale'):
        request('primary','four','not-started',expected='obsolete')
    assert len(calls)==3


def test_host_crash_receipt_reuses_active_generation_without_another_login(tmp_path):
    private=tmp_path/'private'; private.mkdir(mode=0o700)
    config={'host':'host-a','registry':str(private/'registry.json'),'root':str(private/'homes'),'cells':{
        'codex:primary':{'enabled':True,'expected_provider_id':'id-a','profile_ref':'browser-a','executable':'/bin/echo',
            'version':'fixture','executable_sha256':hashlib.sha256(Path('/bin/echo').read_bytes()).hexdigest()}}}
    host=NativeHost(config)
    draft=host.registry.prepare(provider='codex',alias='primary',host='host-a',generation='new',profile_ref='browser-a',
        executable='/bin/echo',version='fixture',platform='macos')
    path=Path(draft.home)/'auth.json';path.write_text('fake-only');path.chmod(0o600)
    host.registry.activate(draft,{'provider_id':'id-a','pool_id':'pool-a','auth_mode':'subscription','store':'file',
        'minimal_turn':True,'independent_login':True},expected_provider_id='id-a')
    host._save_operation('same',{'provider':'codex','alias':'primary','expected_generation':'old','generation':'new','state':'started'})
    result=host.handle('status',provider='codex',alias='primary',expected_generation='old',operation_id='same',generation='new')
    assert result['state']=='done' and result['outcome']=='ok' and result['binding']['generation']=='new'


def test_operator_pipe_is_one_shot_private_and_non_inheritable(tmp_path):
    import os
    import subprocess
    import sys
    from provider_account_host import OperatorBrowser
    from test_account_rotation import binding
    reader, writer = os.pipe()
    os.set_inheritable(writer, True)
    browser = OperatorBrowser(writer)
    assert os.get_inheritable(writer) is False
    result = subprocess.run([sys.executable, "-c", "import os,sys;os.fstat(int(sys.argv[1]))", str(writer)],
        close_fds=False, capture_output=True)
    assert result.returncode != 0
    url = "https://auth.openai.com/oauth/authorize?state=fixture-only"
    try:
        assert browser(binding(), url) == {"outcome": "ok"}
        assert os.read(reader, 8193) == (url + "\n").encode()
        assert os.read(reader, 1) == b""
        with pytest.raises(AccountError): browser(binding(), url)
    finally:
        browser.close(); os.close(reader)


@pytest.mark.parametrize("kind", ["stdout", "stderr", "regular", "read-pipe", "closed"])
def test_operator_browser_refuses_non_private_write_descriptors(tmp_path, kind):
    import os
    from provider_account_host import OperatorBrowser
    reader, writer = os.pipe()
    file = (tmp_path / "url-must-never-be-written").open("w")
    closed = os.dup(writer); os.close(closed)
    fd = {"stdout":1, "stderr":2, "regular":file.fileno(), "read-pipe":reader, "closed":closed}[kind]
    try:
        with pytest.raises(AccountError, match="account_browser_fd_invalid"): OperatorBrowser(fd)
        assert (tmp_path / "url-must-never-be-written").read_text() == ""
    finally:
        os.close(reader); os.close(writer); file.close()


def test_operator_browser_broken_pipe_is_safe(capsys):
    import os
    from provider_account_host import OperatorBrowser
    from test_account_rotation import binding
    reader, writer = os.pipe(); os.close(reader)
    browser = OperatorBrowser(writer)
    with pytest.raises(AccountError, match="account_browser_delivery_failed"):
        browser(binding(), "https://auth.openai.com/oauth/authorize?state=fixture-secret")
    assert browser.fd is None and capsys.readouterr() == ("", "")


@pytest.mark.parametrize("failure", ["timeout", "native-failure", "invalid-url", "tampered-pin"])
def test_operator_enrollment_failure_keeps_predecessor_and_secret_free_journal(tmp_path, failure):
    import os
    from functools import partial
    from provider_account_host import OperatorBrowser
    from provider_account_native import native_login
    private = tmp_path / "private"; private.mkdir(mode=0o700)
    executable = tmp_path / "provider"; executable.write_text("fixture-native")
    cell = dict(enabled=True, expected_provider_id="fixture-id", profile_ref="fixture-profile", executable=str(executable),
        executable_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(), version="fixture", platform="wsl",
        model="fixture-model", effort="high", cwd=str(tmp_path))
    config = dict(host="host-a", registry=str(private/"registry.json"), root=str(private/"homes"), cells={"codex:primary":cell})
    def login(account, browser):
        path = Path(account.home)/"auth.json"; path.write_text("fake-only"); path.chmod(0o600); return "ok"
    def identity(account): return {"provider_id":"fixture-id", "pool_id":"fixture-pool", "auth_mode":"subscription"}
    def run(argv, **kwargs): return SimpleNamespace(returncode=0, stdout="fixture" if argv[-1] == "--version" else "OK")
    host = NativeHost(config, run=run, login=login, observation=identity)
    assert host.handle("enroll", provider="codex", alias="primary", expected_generation="unenrolled", operation_id="old", generation="old")["outcome"] == "ok"
    closed, turns = [], []
    class RPC:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): closed.append(True)
        def call(self, method, params):
            turns.append(method)
            return {"type":"chatgpt", "authUrl": "https://evil.test/fixture-secret" if failure == "invalid-url" else
                "https://auth.openai.com/oauth/authorize?state=fixture-secret", "loginId":"fixture-login"}
        def read(self, deadline):
            if failure == "timeout": raise AccountError("provider_timeout")
            return {"method":"account/login/completed", "params":{"loginId":"fixture-login", "success":False}}
    reader, writer = os.pipe(); browser = OperatorBrowser(writer)
    host.operator_browser = browser
    host.login = partial(native_login, rpc_factory=RPC)
    if failure == "tampered-pin": executable.write_text("changed")
    try:
        result = host.handle("enroll", provider="codex", alias="primary", expected_generation="old", operation_id="new", generation="new")
        assert result["outcome"] == "account_enrollment_failed"
        assert host.registry.active("codex", "primary", "host-a").generation == "old"
        assert "fixture-secret" not in str(result)
        assert all("fixture-secret" not in p.read_text() for p in host.journal.glob("*.json"))
        if failure == "tampered-pin": assert not turns and not closed
        else: assert turns == ["account/login/start"] and closed == [True]
    finally:
        browser.close(); os.close(reader)
def _adopt_host(tmp_path, *, foreign=False, link=False):
    private=tmp_path/'private'; private.mkdir(mode=0o700)
    real=tmp_path/'accounts'/'ours'/'codex'; real.mkdir(parents=True,mode=0o700); real.chmod(0o700)
    auth=real/'auth.json'; auth.write_text('fake-only'); auth.chmod(0o600)
    keep=real/'AGENTS.md'; keep.write_text('keep'); keep.chmod(0o600)
    home=real
    if link: home=tmp_path/'linked'; home.symlink_to(real)
    cell={'enabled':True,'expected_provider_id':'id-ours','profile_ref':'google-ours','executable':'/bin/echo','version':'fixture',
        'executable_sha256':hashlib.sha256(Path('/bin/echo').read_bytes()).hexdigest(),'platform':'macos','model':'m','effort':'medium',
        'cwd':str(tmp_path),'adopt_home':str(home),'bootstrap':{'config.toml':'model = "m"\n','AGENTS.md':'replacement'}}
    config={'host':'host-a','registry':str(private/'registry.json'),'root':str(private/'homes'),
        'cells':{'codex:ours':cell,'codex:plain':dict(cell,adopt_home=None)}}
    def login(*_): raise AssertionError('adoption must never log in')
    def observation(account): return {'provider_id':'foreign' if foreign else 'id-ours','pool_id':'pool-ours','auth_mode':'subscription'}
    def run(argv,**kwargs): return SimpleNamespace(returncode=0,stdout='fixture' if argv[-1]=='--version' else 'OK')
    return NativeHost(config,run=run,login=login,observation=observation),real


def test_host_adopts_configured_signed_in_home_in_place_without_touching_credentials(tmp_path):
    host,real=_adopt_host(tmp_path)
    before=(real/'auth.json').stat()
    result=host.handle('adopt',provider='codex',alias='ours',expected_generation='unenrolled',operation_id='one',generation='adopted-1')
    assert result['outcome']=='ok' and result['binding']['home']==str(real) and result['binding']['provider_id']=='id-ours'
    after=(real/'auth.json').stat()
    assert (real/'auth.json').read_text()=='fake-only' and (after.st_ino,after.st_mtime_ns)==(before.st_ino,before.st_mtime_ns)
    assert (real/'AGENTS.md').read_text()=='keep' and (real/'config.toml').read_text().startswith('model = "m"')
    assert host.registry.active('codex','ours','host-a').home==str(real)
    assert host.handle('adopt',provider='codex',alias='ours',expected_generation='unenrolled',operation_id='one',generation='adopted-1')==result
    assert not (tmp_path/'private'/'homes').exists()


def test_host_adoption_refuses_unconfigured_symlinked_or_foreign_homes(tmp_path):
    (tmp_path/'a').mkdir()
    host,_=_adopt_host(tmp_path/'a')
    with pytest.raises(AccountError,match='account_adopt_unsupported'):
        host.handle('adopt',provider='codex',alias='plain',expected_generation='unenrolled',operation_id='x',generation='g')
    with pytest.raises(AccountError,match='account_home_outside_registry'):
        host.registry.prepare(provider='codex',alias='plain',host='host-a',generation='g',profile_ref='p',
            executable='/bin/echo',version='fixture',platform='macos',home=str(tmp_path/'elsewhere'))
    for kwargs in ({'link':True},{'foreign':True}):
        root=tmp_path/next(iter(kwargs)); root.mkdir()
        host,_=_adopt_host(root,**kwargs)
        result=host.handle('adopt',provider='codex',alias='ours',expected_generation='unenrolled',operation_id='y',generation='g')
        assert result['outcome']=='account_enrollment_failed'
        assert host.registry.active('codex','ours','host-a') is None


# --- Upgrade release actions: stage, select and maintenance services --------

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time

import provider_cli_release_host as release_host
from provider_cli_artifact import platform_key
from release_fixtures import Publisher


@pytest.fixture
def publisher(tmp_path, monkeypatch):
    if shutil.which("gpg") is None:
        pytest.skip("gpg is required for the signed manifest fixture")
    value = Publisher(tmp_path, monkeypatch)
    yield value
    value.close()


def release_config(tmp_path):
    private = tmp_path / "private"; private.mkdir(mode=0o700, exist_ok=True)
    root = private / "releases"
    return {"host": "host-a", "registry": str(private / "registry.json"), "root": str(private / "homes"),
            "release_root": str(root), "cells": {}}


def recording_run(calls, team=None):
    def run(argv, **kwargs):
        calls.append(list(argv))
        if argv[0] == "codesign":
            return SimpleNamespace(returncode=0, stdout="", stderr=f"TeamIdentifier={team}\n")
        return subprocess.run(argv, **kwargs)
    return run


OTHER_PLATFORM = "linux-arm64" if platform_key() != "linux-arm64" else "darwin-x64"


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("native", [True, False], ids=["native", "foreign-platform"])
def test_release_stage_installs_read_only_and_repeats_the_same_receipt(tmp_path, publisher, provider, native):
    platform = platform_key() if native else OTHER_PLATFORM
    if provider == "codex":
        publisher.codex("0.180.0", platform)
    else:
        publisher.claude("2.1.400", [platform])
    version = "0.180.0" if provider == "codex" else "2.1.400"
    calls = []
    config = release_config(tmp_path)
    receipt = release_host.stage(config, provider, version, platform,
                                 run=recording_run(calls, release_host.TEAM_IDS[provider]))
    executable = Path(receipt["executable"])
    assert executable.is_relative_to(Path(config["release_root"]) / provider / version / platform)
    assert receipt["artifact"]["native_sha256"] == hashlib.sha256(executable.read_bytes()).hexdigest()
    assert receipt["artifact"]["provenance"].startswith(publisher.base)
    assert not executable.stat().st_mode & 0o222
    ran_version = any(c[-1] == "--version" for c in calls)
    assert ran_version == native
    if provider == "claude":
        assert receipt["artifact"]["resource_sha256"] == receipt["artifact"]["native_sha256"]
    publisher.files.clear()  # A repeat verifies the installed tree without any download.
    again = release_host.stage(config, provider, version, platform, run=recording_run([], "unused"))
    assert again == receipt


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("orphan", ["intact", "tampered"])
def test_release_stage_recovers_a_tree_published_without_its_receipt(tmp_path, publisher, provider, orphan):
    """A stage interrupted after the tree rename but before the receipt write is retried safely."""
    platform = platform_key()
    version = "0.180.0" if provider == "codex" else "2.1.400"
    if provider == "codex":
        publisher.codex(version, platform)
    else:
        publisher.claude(version, [platform])
    config = release_config(tmp_path)
    team = release_host.TEAM_IDS[provider]
    receipt = release_host.stage(config, provider, version, platform, run=recording_run([], team))
    target = Path(config["release_root"]) / provider / version / platform
    (target.parent / (platform + ".receipt.json")).unlink()  # the helper died before the receipt
    if orphan == "tampered":
        executable = Path(receipt["executable"])
        executable.parent.chmod(0o755)
        executable.chmod(0o755)
        executable.write_bytes(executable.read_bytes() + b"tampered")
        executable.chmod(0o555)
    if orphan == "intact":
        again = release_host.stage(config, provider, version, platform, run=recording_run([], team))
        assert again == receipt  # the published tree matched a fresh verified stage and keeps its receipt
        assert not list(target.parent.glob(".stage-*"))
    else:
        with pytest.raises(AccountError, match="release_tree_changed"):
            release_host.stage(config, provider, version, platform, run=recording_run([], team))
        assert not (target.parent / (platform + ".receipt.json")).exists()
        assert not list(target.parent.glob(".stage-*"))


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("case", ["bad-signature", "wrong-checksum", "unsafe-member", "wrong-version-output",
                                  "invalid-version", "missing-verifier", "unknown-key", "wrong-signer"])
def test_release_stage_refusals_install_nothing_and_never_run_version_early(tmp_path, publisher, monkeypatch, provider, case):
    if case == "unsafe-member" and provider == "claude":
        pytest.skip("a Claude release is one binary, not an archive")
    platform = platform_key()
    version = "0.180.0" if provider == "codex" else "2.1.400"
    options = {"bad_signature": case == "bad-signature", "bad_checksum": case == "wrong-checksum"}
    if case == "wrong-version-output":
        options["version_output"] = "something else"
    if provider == "codex":
        publisher.codex(version, platform, unsafe=case == "unsafe-member", **options)
    else:
        publisher.claude(version, [platform], **options)
    expected = {"bad-signature": "release_signature_invalid", "wrong-checksum": "release_checksum_invalid",
                "unsafe-member": "release_unsafe_member", "wrong-version-output": "release_version_mismatch",
                "invalid-version": "release_request_invalid", "missing-verifier": "release_verifier_unavailable",
                "unknown-key": "release_verifier_key_unknown", "wrong-signer": "release_signer_invalid"}[case]
    if case == "invalid-version":
        version = "0.180"
    if case == "missing-verifier":
        if provider == "codex":
            monkeypatch.setitem(sys.modules, "cryptography.exceptions", None)
        else:
            monkeypatch.setattr(release_host.shutil, "which", lambda name: None)
            monkeypatch.setattr(release_host.os.path, "exists", lambda path: False)
    if case == "unknown-key":
        if provider == "codex":
            monkeypatch.setattr(release_host, "NPM_KEY_ID", "SHA256:another")
        else:
            from release_fixtures import foreign_signature
            data = publisher.files[f"claude-code-releases/{version}/manifest.json"]
            publisher.files[f"claude-code-releases/{version}/manifest.json.sig"] = foreign_signature(data)
    calls = []
    team = "WRONGTEAM" if case == "wrong-signer" else release_host.TEAM_IDS[provider]
    if case == "wrong-signer" and sys.platform != "darwin":
        pytest.skip("code signatures are checked on macOS only")
    config = release_config(tmp_path)
    with pytest.raises(AccountError) as refused:
        release_host.stage(config, provider, version, platform, run=recording_run(calls, team))
    assert str(refused.value) == expected
    if case != "wrong-version-output":
        assert not any(c[-1] == "--version" for c in calls)
    target = Path(config["release_root"]) / provider / version
    assert not (target / platform).exists() and not (target / (platform + ".receipt.json")).exists()


def select_host(tmp_path, *, claude_roots=True):
    config = release_config(tmp_path)
    Path(config["release_root"]).mkdir(mode=0o700)
    old = tmp_path / "old"; old.mkdir(); (old / "bin").mkdir()
    (old / "bin" / "codex").write_text("old")
    cells = {}
    for key in ("codex:primary", "codex:spare", "claude:primary"):
        cells[key] = {"enabled": True, "expected_provider_id": "id", "profile_ref": "p", "cwd": str(tmp_path),
                      "executable": str(old / "bin" / "codex"), "version": "codex-cli 0.177.3",
                      "executable_sha256": "a" * 64, "resource_root": str(old)}
    if not claude_roots:
        cells["claude:primary"].pop("resource_roots", None)
    config["cells"] = cells
    path = tmp_path / "private" / "host.json"
    path.write_text(json.dumps(config)); path.chmod(0o600)
    return NativeHost(config, config_path=path), path


def staged_release(host, provider, version="0.180.0"):
    root = Path(host.config["release_root"]) / provider / version / "darwin-arm64"
    root.mkdir(parents=True)
    executable = root / ("bin" if provider == "codex" else "")
    executable.mkdir(exist_ok=True)
    binary = executable / provider
    binary.write_text("new " + version)
    return {"provider": provider, "version": version, "platform": "darwin-arm64", "executable": str(binary),
            "resource_root": str(root), "artifact": {"native_sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}}


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_release_select_compare_and_set_restore_and_other_cells_preserved(tmp_path, provider):
    host, path = select_host(tmp_path, claude_roots=False)
    before = json.loads(path.read_text())
    release = staged_release(host, provider)
    result = host.handle_release("release-select", provider=provider, alias="primary", operation_id="op-1", release=release)
    after = json.loads(path.read_text())
    cell = after["cells"][provider + ":primary"]
    assert cell["executable"] == release["executable"] and cell["executable_sha256"] == release["artifact"]["native_sha256"]
    assert cell["version"] == ("codex-cli 0.180.0" if provider == "codex" else "0.180.0 (Claude Code)")
    old = before["cells"][provider + ":primary"]
    assert cell["resource_roots"] == {old["executable"]: old["resource_root"], release["executable"]: release["resource_root"]}
    assert {k: v for k, v in after["cells"].items() if k != provider + ":primary"} == \
        {k: v for k, v in before["cells"].items() if k != provider + ":primary"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # The same call repeats with the same receipt.
    assert host.handle_release("release-select", provider=provider, alias="primary", operation_id="op-1", release=release) == result
    restored = host.handle_release("release-select", provider=provider, alias="primary", operation_id="op-1", restore=True)
    final = json.loads(path.read_text())["cells"][provider + ":primary"]
    assert restored["restored"] and {k: final[k] for k in release_host.FIELDS} == {k: old[k] for k in release_host.FIELDS}
    assert release["executable"] in final["resource_roots"]  # entries stay in place
    assert host.handle_release("release-select", provider=provider, alias="primary", operation_id="op-1", restore=True)["restored"]


def test_release_select_refuses_a_concurrent_write_and_an_unrelated_cell_edit(tmp_path, monkeypatch):
    host, path = select_host(tmp_path)
    release = staged_release(host, "codex")
    real = release_host.tempfile.mkstemp
    def racing(*args, **kwargs):
        value = json.loads(path.read_text()); value["cells"]["codex:spare"]["version"] = "edited elsewhere"
        path.write_text(json.dumps(value))
        return real(*args, **kwargs)
    monkeypatch.setattr(release_host.tempfile, "mkstemp", racing)
    with pytest.raises(AccountError, match="release_select_conflict"):
        host.handle_release("release-select", provider="codex", alias="primary", operation_id="op-2", release=release)
    assert json.loads(path.read_text())["cells"]["codex:spare"]["version"] == "edited elsewhere"
    monkeypatch.setattr(release_host.tempfile, "mkstemp", real)
    host.config = json.loads(path.read_text())
    host.handle_release("release-select", provider="codex", alias="primary", operation_id="op-3", release=release)
    value = json.loads(path.read_text()); value["cells"]["codex:primary"]["executable_sha256"] = "f" * 64
    path.write_text(json.dumps(value))
    with pytest.raises(AccountError, match="release_select_conflict"):
        host.handle_release("release-select", provider="codex", alias="primary", operation_id="op-3", restore=True)


def service_host(tmp_path, roots, *, stop=(), start=(), verify=None):
    host, path = select_host(tmp_path)
    host.config["maintenance_services"] = [{"name": "fixture-service", "providers": ["codex"], "stop": list(stop),
                                            "start": list(start), **({"verify": verify} if verify else {}),
                                            "process_roots": [str(r) for r in roots]}]
    return host


@pytest.mark.parametrize("case", ["release-root", "bound-executable", "contains-resource", "relative"])
def test_maintenance_services_refuse_roots_covering_releases_or_bound_executables(tmp_path, case):
    host, _ = select_host(tmp_path)
    old = Path(host.config["cells"]["codex:primary"]["executable"]).parent
    root = {"release-root": host.config["release_root"], "bound-executable": str(old),
            "contains-resource": str(tmp_path), "relative": "relative/dir"}[case]
    host.config["maintenance_services"] = [{"name": "s", "providers": ["codex"], "stop": [], "start": [],
                                            "process_roots": [root]}]
    with pytest.raises(AccountError, match="maintenance_services_invalid"):
        host.handle_release("services-stop", provider="codex", operation_id="op-s", reconcile={"managed_launchers": []})


FIXTURE_C = b"""#include <signal.h>
#include <string.h>
#include <unistd.h>
int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ignore") == 0) signal(SIGTERM, SIG_IGN);
    for (int i = 0; i < 600; i++) usleep(100000);
    return 0;
}
"""


def _spawn_copy(directory, name, *args):
    """A freshly built fixture process whose executed path lies in `directory`."""
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("a C compiler is required for the process fixture")
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / (name + ".c")
    source.write_bytes(FIXTURE_C)
    target = directory / name
    subprocess.run([compiler, "-o", str(target), str(source)], check=True, capture_output=True)
    return subprocess.Popen([str(target), *args])


def test_services_stop_signals_only_declared_unmanaged_processes_and_start_repeats(tmp_path):
    service_root = tmp_path / "service-root"
    marker = tmp_path / "started"
    host = service_host(tmp_path, [service_root], start=[["/usr/bin/touch", str(marker)]],
                        verify=["/bin/test", "-f", str(marker)])
    service = _spawn_copy(service_root, "service")
    managed = _spawn_copy(service_root / "managed", "seat")
    decoy = _spawn_copy(tmp_path / "elsewhere", "decoy")
    try:
        time.sleep(0.3)
        result = release_host.services_stop(host, "codex", "op-s", {managed.pid})
        assert [row["pid"] for row in result["signalled"]] == [service.pid]
        assert service.wait(timeout=5) == -signal.SIGTERM
        assert managed.poll() is None and decoy.poll() is None
        assert release_host.services_start(host, "codex", "op-s")["started"] == ["fixture-service"]
        marker.unlink()
        assert release_host.services_start(host, "codex", "op-s")["repeat"] is True
        assert not marker.exists()
    finally:
        for process in (service, managed, decoy):
            if process.poll() is None:
                process.kill()


def test_services_stop_fails_busy_on_a_process_that_ignores_sigterm(tmp_path):
    service_root = tmp_path / "service-root"
    host = service_host(tmp_path, [service_root])
    stubborn = _spawn_copy(service_root, "stubborn", "ignore")
    try:
        time.sleep(0.3)
        with pytest.raises(AccountError, match="maintenance_service_busy") as busy:
            release_host.services_stop(host, "codex", "op-b", set(), wait=1)
        assert busy.value.context["processes"][0]["pid"] == stubborn.pid
        assert busy.value.context["processes"][0]["path"].endswith("service-root/stubborn")
        assert stubborn.poll() is None  # never SIGKILL
    finally:
        stubborn.kill()
