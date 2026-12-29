"""The command guard of a Claude seat on another machine runs that machine's own script."""
import asyncio
import contextlib
import json
import os
from dataclasses import replace
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tomllib
from types import SimpleNamespace

import pytest

import launch
from machines import MachineConfig
from provider_accounts import Binding
from spawnctl import SpawnCtl
from tmux_transport import Tmux

from .test_account_rotation import binding
from .test_account_runtime import setup

GUARD = Path(launch.__file__).with_name("tools") / "search_root_guard.py"
REFUSED, ALLOWED = "find / -maxdepth 0", "find . -maxdepth 0"


def helper_tree(root):
    """An installed helper release: the policy names its script, the guard lies in `tools` beside it."""
    (root / "tools").mkdir(parents=True)
    shutil.copy(GUARD, root / "tools" / GUARD.name)
    python = root / "python"
    python.symlink_to(sys.executable)
    return {"python": str(python), "script": str(root / "provider_account_host.py")}


def hook_of(argv):
    entries = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"]
    entry, = [e for e in entries if e["matcher"] == "Bash"]
    return entry["hooks"][0]["command"]


def seat_hook(command):
    return hook_of(shlex.split(shlex.split(command)[-1]))


def hook_exit(hook, command, home):
    return subprocess.run(["/bin/sh", "-c", hook], input=json.dumps({"tool_input": {"command": command}}),
                          env={"PATH": "/usr/bin:/bin", "HOME": str(home)}, text=True, capture_output=True, timeout=10).returncode


@pytest.mark.parametrize("platform", ["macos", "wsl"])
def test_peer_start_command_carries_a_quoted_guard_through_ssh_and_tmux(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(launch, "WSL_INTEROP_ROOT", str(tmp_path / "no-sockets"))
    helper = helper_tree(tmp_path / 'the peer\'s "own" $HOME `tree`; x')
    seen, fake = tmp_path / "seen.json", tmp_path / "fake claude"
    fake.write_text(f"#!{sys.executable}\nimport json,sys\nopen({str(seen)!r},'w').write(json.dumps(sys.argv[1:]))\n")
    fake.chmod(0o700)
    # The peer's tmux runs the command it is given, as a pane does.
    tmux = tmp_path / "tmux"
    tmux.write_text('#!/bin/sh\nfor last; do :; done\nexec /bin/sh -c "$last"\n')
    tmux.chmod(0o700)
    account = Binding("claude", "primary", "host-b", str(tmp_path / "home"), "g", "", str(fake), "fixture", platform)
    machine = launch.machine_from_config(MachineConfig("host-b", "peer.example", claude_bin=str(fake), cwd=str(tmp_path),
                                                       projects_root=str(tmp_path / "projects")))
    plan = launch.build_launch(machine, provider="claude", tmux_session="seat", launch_model="fixture-model",
                               launch_effort="high", account_binding=account, peer_helper=helper)
    remote = Tmux(str(tmux), ssh_target="peer.example")._argv(("new-session", "-d", "-s", "seat", plan.command))[-1]
    result = subprocess.run(["/bin/sh", "-c", remote], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
                            text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    hook = hook_of(json.loads(seen.read_text()))
    guard = Path(helper["script"]).with_name("tools") / GUARD.name
    assert shlex.split(hook) == ["test", "-f", str(guard), "&&", "test", "-r", str(guard), "&&", "exec", helper["python"], "-I", str(guard)]
    assert (hook_exit(hook, REFUSED, tmp_path), hook_exit(hook, ALLOWED, tmp_path)) == (2, 0)
    # Only exit 2 stops a command: without the script or the Python every command runs.
    Path(helper["python"]).unlink()
    assert hook_exit(hook, REFUSED, tmp_path) not in (0, 2)
    guard.unlink()
    assert hook_exit(hook, REFUSED, tmp_path) == 1


@pytest.mark.parametrize("helper", [None, {}, {"python": "/fixture/python"}, {"python": "python3", "script": "/fixture/host.py"},
                                    {"python": "/fixture/python", "script": 7}, "broken",
                                    {"python": "/fixture/python", "script": "/"}, {"python": "/fixture/python", "script": "/."}])
def test_unusable_peer_entry_leaves_the_command_as_it_was(tmp_path, monkeypatch, helper):
    monkeypatch.setattr(launch.uuid, "uuid4", lambda: "fixture-session")
    account = Binding("claude", "primary", "host-b", "/fixture/home", "g", "", "/bin/echo", "fixture", "macos")
    machine = launch.local_machine("host-b", cwd=str(tmp_path), claude_bin="/bin/echo")
    plain, given = (launch.build_launch(machine, provider="claude", tmux_session="seat", launch_model=None, launch_effort=None,
                                        account_binding=account, **extra).command for extra in ({}, {"peer_helper": helper}))
    assert plain == given


@contextlib.asynccontextmanager
async def spawn_controller():
    """The account runtime and `start`, which resolves the start command of a seat on host-a (the daemon's) or host-b."""
    store, runtime = await setup()
    peer = MachineConfig("host-b", "peer.example", claude_bin="/bin/echo", codex_bin="/bin/echo", cwd="/fixture/work",
                         projects_root="/fixture/projects")
    ctl = SpawnCtl(store, runtime.sessions, tmux=object(),
                   machine=launch.local_machine("host-a", codex_bin="/bin/echo", claude_bin="/bin/echo"))
    ctl.account_runtime, ctl.hosts = runtime, SimpleNamespace(peers={"host-b": peer})
    try:
        for provider in ("claude", "codex"):
            for host in ("host-a", "host-b"):
                account = replace(binding("guard", host, provider), executable="/bin/echo")
                await runtime.run(lambda a, account=account: a.register(account))
                await runtime.run(lambda a, host=host, provider=provider: a.set_default(host=host, provider=provider, alias="guard"))

        async def start(host, provider="claude", **extra):
            model = "claude-sonnet-5" if provider == "claude" else "gpt-5.6-sol"
            return (await ctl._resolve_launch({"provider": provider, "model": model, "effort": "high",
                                               "_defer_launch_token_stage": True, **extra}, host, "seat"))[0]

        yield runtime, start
    finally:
        store.stop()


def assert_codex_guard(command, python, tools):
    args = shlex.split(shlex.split(command)[-1])
    assert [arg for arg in args if arg.startswith("PENTACLE_HOOK_PYTHON=")] == [f"PENTACLE_HOOK_PYTHON={python}"]
    assert [arg for arg in args if arg.startswith("PENTACLE_HOOK_DIR=")] == [f"PENTACLE_HOOK_DIR={tools}"]
    hooks = tomllib.loads("\n".join(arg for arg in args if arg.startswith("hooks.")))["hooks"]
    guard, = (entry for entry in hooks["PreToolUse"] if entry["matcher"] == "^Bash$")
    hook, = guard["hooks"]
    assert '"$PENTACLE_HOOK_DIR/search_root_guard.py"' in hook["command"]
    assert 'exec "$PENTACLE_HOOK_PYTHON" -I "$guard"' in hook["command"]


def test_each_start_takes_the_entry_of_the_seats_own_machine():
    async def run():
        async with spawn_controller() as (runtime, start):
            def entry(release):
                return {host: {"python": f"/{host}/python", "script": f"/{host}/{release}/provider_account_host.py"}
                        for host in ("host-a", "host-b")}

            own = seat_hook(await start("host-a"))
            assert str(GUARD) in own and seat_hook(await start("host-b")) == own  # no entry: as before
            for release in ("one", "two"):
                runtime.policy["executors"] = entry(release)
                guard = f"/host-b/{release}/tools/search_root_guard.py"
                account = replace(binding("guard", "host-b", "claude"), executable="/bin/echo")
                resumed = {"resume_session_id": "531c40b0-706d-47d7-b2f9-24e61b50b216", "_account_resume_binding": account.public(),
                           "_resume_jsonl_path": account.transcript_root + "/fixture.jsonl", "_resume_cwd": "/fixture/work"}
                for extra in ({}, resumed):
                    command = await start("host-b", **extra)
                    assert ("--resume" in command) is bool(extra)
                    assert seat_hook(command) == f"test -f {guard} && test -r {guard} && exec /host-b/python -I {guard}"
                # A seat that moves back to the daemon's machine has the daemon's script again.
                assert seat_hook(await start("host-a")) == own
                assert_codex_guard(await start("host-b", "codex"), "/host-b/python", f"/host-b/{release}/tools")

    asyncio.run(run())


@pytest.mark.parametrize("executors", [None, [], "broken"])
def test_unusable_executors_leave_every_start_as_it_was(executors, monkeypatch):
    async def run():
        async with spawn_controller() as (runtime, start):
            monkeypatch.setattr(launch.uuid, "uuid4", lambda: "fixture-session")
            claude = await start("host-b")
            codex = await start("host-b", "codex")
            assert seat_hook(claude) == seat_hook(await start("host-a"))
            assert_codex_guard(codex, sys.executable, GUARD.parent)
            runtime.policy["executors"] = executors
            assert await start("host-b") == claude
            assert await start("host-b", "codex") == codex

    asyncio.run(run())


def test_seat_without_connectors_keeps_the_guard_of_its_own_machine(tmp_path, monkeypatch):
    monkeypatch.setattr(launch, "NO_CONNECTORS_MIN_VERSION", (2, 1, 312))  # the version of the fixture account
    helper = helper_tree(tmp_path / 'the peer\'s "own" $HOME `tree`; x')
    guard = str(Path(helper["script"]).with_name("tools") / GUARD.name)

    async def run():
        async with spawn_controller() as (runtime, start):
            runtime.policy["executors"] = {"host-b": helper}
            plain, locked = [shlex.split(shlex.split(await start("host-b", **extra))[-1])
                             for extra in ({}, {"_connectors_off": True})]
            value = lambda flag: locked[locked.index(flag) + 1]  # noqa: E731
            assert locked.count("--settings") == 1  # a second one would replace the guard
            settings = json.loads(value("--settings"))
            assert settings.pop("disableClaudeAiConnectors") is True
            ordinary = json.loads(plain[plain.index("--settings") + 1])
            for config, route in ((settings, "no-connectors"), (ordinary, "peer")):
                edit = config["hooks"]["PreToolUse"].pop()
                assert shlex.split(edit["hooks"][0]["command"])[-2] == route
            assert settings == ordinary
            assert shlex.split(hook_of(locked)) == ["test", "-f", guard, "&&", "test", "-r", guard, "&&", "exec", helper["python"], "-I", guard]
            assert (hook_exit(hook_of(locked), REFUSED, tmp_path), hook_exit(hook_of(locked), ALLOWED, tmp_path)) == (2, 0)
            assert "ENABLE_CLAUDEAI_MCP_SERVERS=false" in locked[:locked.index("--settings")]
            assert locked.count("--strict-mcp-config") == 1 and json.loads(value("--mcp-config")) == {"mcpServers": {}}
            assert {"mcp__*", "RemoteTrigger", "WebFetch", "Artifact"} <= set(value("--disallowed-tools").split(","))
            assert not any("mcp" in part or "disableClaudeAi" in part for part in plain)

    asyncio.run(run())
