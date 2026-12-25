"""Execute the real shell envelope against a fake provider, with fake secrets."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest
import launch
from provider_accounts import Binding


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_managed_launch_preserves_tuple_and_clears_all_auth_overrides(tmp_path, provider):
    output = tmp_path / "observed.json"
    fake = tmp_path / "fake provider"
    fake.write_text("#!" + sys.executable + "\nimport json,os,sys\n" +
        "with open(" + repr(str(output)) + ", 'w') as f: json.dump({'argv':sys.argv[1:], 'env':dict(os.environ)},f)\n")
    fake.chmod(0o700)
    home = tmp_path / "named account's home"; home.mkdir(mode=0o700)
    account = Binding(provider, "primary", "host-a", str(home), "login-a", "browser-a", str(fake), "fixture", "macos")
    machine = launch.local_machine("host-a", cwd=str(tmp_path), codex_bin=str(fake), claude_bin=str(fake))
    plan = launch.build_launch(machine, provider=provider, tmux_session="fake-provider", launch_model="fixture-model",
        launch_effort="high", account_binding=account)
    poison = {key: "fake-only" for key in (
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID",
        "CODEX_AUTH_TOKEN", "ACCESS_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_PROFILE",
        "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "BASH_ENV", "ENV")}
    result = subprocess.run(["/bin/sh", "-c", plan.command], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
        "USER": "fixture-user", **poison}, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    observed = json.loads(output.read_text())
    selected_home_key = "CODEX_HOME" if provider == "codex" else "CLAUDE_CONFIG_DIR"
    assert observed["env"][selected_home_key] == str(home)
    assert not (set(poison) - {selected_home_key}).intersection(observed["env"])
    assert observed["env"]["HOME"] == str(tmp_path)
    assert "fixture-model" in observed["argv"] and ("high" in observed["argv"] or "model_reasoning_effort=high" in observed["argv"])
    assert observed["env"]["PENTACLE_STREAM_ID"] == "host-a:fake-provider"
    assert "AGENT_ORCH_STREAM_TOKEN" not in observed["env"]
    if provider == "claude":
        assert observed["argv"][observed["argv"].index("--setting-sources") + 1] == "user"
        assert Path(plan.jsonl_path).is_relative_to(home / "projects")
    else:
        assert 'forced_login_method="chatgpt"' in observed["argv"]


def test_named_resume_rejects_other_home(tmp_path):
    machine = launch.local_machine("host-a", cwd=str(tmp_path), claude_bin="/bin/echo")
    account = Binding("claude", "primary", "host-a", str(tmp_path / "a"), "login-a", "browser", "/bin/echo", "fixture", "macos")
    with pytest.raises(ValueError, match="account_resume_cross_home_forbidden"):
        launch.build_launch(machine, provider="claude", tmux_session="fixture", launch_model="fixture-model", launch_effort="high",
            resume_session_id="fixture-id", resume_jsonl_path=str(tmp_path / "other" / "native.jsonl"), account_binding=account)


def test_named_wrapper_preserves_nonsecret_context_and_pins_native_binary(tmp_path):
    native=tmp_path/'native-provider';output=tmp_path/'wrapper.json'
    native.write_text('#!'+sys.executable+'\nimport json,os\nfrom pathlib import Path\nPath('+repr(str(output))+').write_text(json.dumps({k:os.environ.get(k) for k in ["CLAUDE_CONFIG_DIR","PENTACLE_AUTH_SSM_PARAMETER","PENTACLE_AUTH_LOGIN_KEYCHAIN","PENTACLE_AUTH_CLAUDE_BIN"]}))\n')
    native.chmod(0o700)
    wrapper=tmp_path/'context-wrapper';wrapper.write_text('#!/bin/sh\nexec "$PENTACLE_AUTH_CLAUDE_BIN" "$@"\n');wrapper.chmod(0o700)
    account=Binding('claude','primary','host-a',str(tmp_path/'named'),'login-a','browser',str(wrapper),'fixture','macos',
        observer_executable=str(native))
    machine=launch.local_machine('host-a',cwd=str(tmp_path),claude_bin=str(wrapper))
    plan=launch.build_launch(machine,provider='claude',tmux_session='wrapped',launch_model='fixture-model',launch_effort='high',account_binding=account)
    result=subprocess.run(['/bin/sh','-c',plan.command],env={'PATH':'/usr/bin:/bin','HOME':str(tmp_path),
        'PENTACLE_AUTH_SSM_PARAMETER':'/fixture/nonsecret-reference','PENTACLE_AUTH_LOGIN_KEYCHAIN':'/fixture/login.keychain-db',
        'PENTACLE_AUTH_CLAUDE_BIN':'/invalid/inherited'},capture_output=True,text=True,timeout=5)
    assert result.returncode==0,result.stderr
    data=json.loads(output.read_text())
    assert data['PENTACLE_AUTH_SSM_PARAMETER']=='/fixture/nonsecret-reference'
    assert data['PENTACLE_AUTH_CLAUDE_BIN']==str(native) and data['CLAUDE_CONFIG_DIR']==account.home


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("resume", [False, True])
def test_managed_claude_launch_turns_own_memory_off(tmp_path, provider, resume):
    home = tmp_path / "home"; home.mkdir()
    account = Binding(provider, "primary", "host-a", str(home), "login-a", "browser-a", "/bin/echo", "fixture", "macos")
    machine = launch.local_machine("host-a", cwd=str(tmp_path), codex_bin="/bin/echo", claude_bin="/bin/echo")
    if resume and provider == "codex":
        pytest.skip("codex resume transcripts live elsewhere; the claude switch is the subject")
    extra = dict(resume_session_id="fixture-id", resume_jsonl_path=str(home / "projects" / "x.jsonl")) if resume else {}
    command = launch.build_launch(machine, provider=provider, tmux_session="mem-off", launch_model="fixture-model",
        launch_effort="high", account_binding=account, **extra).command
    env_line = command.split(" /bin/sh -c ", 1)[0]
    if provider == "claude":
        assert " CLAUDE_CODE_DISABLE_AUTO_MEMORY=1" in env_line and env_line.startswith("env -i ")
        assert '"autoMemoryEnabled":false' in command
    else:
        assert "AUTO_MEMORY" not in command and "autoMemoryEnabled" not in command
        assert "--dangerously-bypass-approvals-and-sandbox" in command


FILE_MENTIONS_OFF = " CLAUDE_CODE_DISABLE_FILE_MENTIONS=1"


def _launch_command(tmp_path, machine, provider, *, platform="macos", resume=False, named=True):
    home = tmp_path / "home"
    account = Binding(provider, "primary", machine.name, str(home), "login-a", "browser-a", "/bin/echo", "fixture", platform)
    extra = dict(resume_session_id="fixture-id", resume_jsonl_path=str(home / "projects" / "x.jsonl")) if resume else {}
    return launch.build_launch(machine, provider=provider, tmux_session="mentions", launch_model="fixture-model",
        launch_effort="high", account_binding=account if named else None, **extra).command


@pytest.mark.parametrize("platform", ["macos", "wsl"])
@pytest.mark.parametrize("resume", [False, True])
def test_managed_claude_launch_attaches_no_file_for_a_pasted_path(tmp_path, platform, resume):
    machine = launch.local_machine("host-a", cwd=str(tmp_path), claude_bin="/bin/echo")
    command = _launch_command(tmp_path, machine, "claude", platform=platform, resume=resume)
    assert command.count(FILE_MENTIONS_OFF) == 1
    assert FILE_MENTIONS_OFF in command.split(" /bin/sh -c ", 1)[0]


def test_file_mention_switch_is_for_claude_seats_with_an_account_folder(tmp_path):
    machine = launch.local_machine("host-a", cwd=str(tmp_path), codex_bin="/bin/echo", claude_bin="/bin/echo")
    assert "FILE_MENTIONS" not in _launch_command(tmp_path, machine, "codex")
    assert "FILE_MENTIONS" not in _launch_command(tmp_path, machine, "claude", named=False)


@pytest.mark.parametrize("ssh_target", [None, "peer.example"])
def test_machine_config_can_keep_file_mentions(tmp_path, monkeypatch, ssh_target):
    from machines import _machine_from_dict
    monkeypatch.setattr(launch.uuid, "uuid4", lambda: "fixture-session")
    raw = {"name": "host-a", "ssh_target": ssh_target, "claude_bin": "/bin/echo", "cwd": str(tmp_path),
           "projects_root": str(tmp_path / "projects")}
    build = launch.machine_from_config if ssh_target else launch.local_machine_from_config
    default, kept = (_launch_command(tmp_path, build(_machine_from_dict({**raw, **extra})), "claude")
                     for extra in ({}, {"claude_file_mentions": True}))
    # The variable is the only difference between the two commands.
    assert default.count(FILE_MENTIONS_OFF) == 1 and default.replace(FILE_MENTIONS_OFF, "") == kept
    with pytest.raises(ValueError, match="claude_file_mentions must be a boolean"):
        _machine_from_dict({**raw, "claude_file_mentions": "yes"})
