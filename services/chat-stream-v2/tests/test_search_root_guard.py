"""The seat search-root guard refuses whole-disk and home searches, and the Claude seat launch carries it."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import launch
from provider_accounts import Binding

GUARD = Path(__file__).resolve().parents[1] / "tools" / "search_root_guard.py"
REFUSE = ["find / -name x", "rg foo ~", "grep -r x {home}/", "sudo find / -name x -type f", "cd /tmp && ugrep -r x /",
          "find {home} -name x", "rg foo $HOME", 'grep -r x "${{HOME}}/"', "bfs / -name x", "env LC_ALL=C grep -r x /",
          "ls | xargs -0 rg foo {home}", "/usr/bin/find / -maxdepth 0 2>/dev/null", "echo $(find ~ -name x)",
          "rg -g '*.py' foo ~", "grep -rn -e foo /", "bash -c 'true' && rg \"it's\" ~"]
ALLOW = ["rg foo {home}/work/x", "find . -name x", "grep x file", "mdfind -name x", "find {home}/work -name x", "rg foo",
         "cat log | grep /", "grep -r / src", "rg -e / src", "ls /", "git grep foo", 'echo "find / -name x"', "cd / && ls",
         "find {home}x -name y", "xargs rg foo < list"]


def run_guard(stdin, home):
    env = {"PATH": "/usr/bin:/bin", "HOME": home}
    return subprocess.run([sys.executable, str(GUARD)], input=stdin, env=env, text=True, capture_output=True, timeout=10)


def bash_call(command):
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})


@pytest.mark.parametrize("expected,command", [(2, c) for c in REFUSE] + [(0, c) for c in ALLOW])
def test_guard_refuses_only_whole_disk_or_home_roots(tmp_path, expected, command):
    home = str(tmp_path / "fixture-home")
    result = run_guard(bash_call(command.format(home=home)), home)
    assert result.returncode == expected, (command, result.stderr)
    if expected == 2:
        assert "mdfind -name" in result.stderr and "named folder" in result.stderr


@pytest.mark.parametrize("stdin", ["not json", "[]", bash_call("rg 'unterminated ~"), json.dumps({"tool_input": None})])
def test_guard_fails_open_on_bad_input(tmp_path, stdin):
    assert run_guard(stdin, str(tmp_path)).returncode == 0


def test_claude_seat_launch_carries_the_guard_hook(tmp_path):
    account = Binding("claude", "primary", "host-a", str(tmp_path / "named"), "login-a", "browser", "/bin/echo", "fixture", "macos")
    machine = launch.local_machine("host-a", cwd=str(tmp_path), claude_bin="/bin/echo")
    plan = launch.build_launch(machine, provider="claude", tmux_session="guarded", launch_model="fixture-model",
        launch_effort="high", account_binding=account)
    argv = shlex.split(shlex.split(plan.command)[-1])
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["autoMemoryEnabled"] is False and settings["forceLoginMethod"] == "claudeai"
    (entry,) = settings["hooks"]["PreToolUse"]
    (hook,) = entry["hooks"]
    assert entry["matcher"] == "Bash" and hook["type"] == "command" and 0 < hook["timeout"] <= 10
    argv = shlex.split(hook["command"])
    assert all(os.path.isabs(part) for part in argv) and Path(argv[-1]).is_file()
    home = str(tmp_path)
    refused = subprocess.run(argv, input=bash_call("find / -maxdepth 0"), env={"HOME": home}, text=True, capture_output=True, timeout=10)
    allowed = subprocess.run(argv, input=bash_call("find . -name x"), env={"HOME": home}, text=True, capture_output=True, timeout=10)
    assert (refused.returncode, allowed.returncode) == (2, 0)
