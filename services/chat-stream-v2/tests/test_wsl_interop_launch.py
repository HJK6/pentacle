"""WSL seats and account helpers resolve a live Windows-interop socket at launch."""
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import launch
import provider_accounts
from provider_accounts import Binding, environment, live_wsl_interop


@contextlib.contextmanager
def interop_root():
    # AF_UNIX paths are short; pytest's tmp_path can exceed the limit on macOS.
    root = Path(tempfile.mkdtemp(prefix="wsl", dir="/tmp"))
    listeners = []
    def live(name):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(root / name)); server.listen(8); listeners.append(server)
        return str(root / name)
    def dead(name):
        # A socket file whose listener is gone accepts nothing, like a stale session.
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(root / name)); server.close()
        return str(root / name)
    try:
        yield root, live, dead
    finally:
        for server in listeners: server.close()
        shutil.rmtree(root)


def test_resolver_keeps_a_live_current_socket_and_replaces_a_dead_one():
    with interop_root() as (root, live, dead):
        boot = dead("2_interop")
        (root / "1_interop").symlink_to(boot)
        donor = live("446_interop")
        later = live("9000_interop")
        assert live_wsl_interop(later, str(root)) == later
        assert live_wsl_interop(boot, str(root)) == donor
        assert live_wsl_interop(None, str(root)) == donor
        assert live_wsl_interop("/missing/socket", str(root)) == donor


def test_resolver_returns_none_when_no_socket_is_live():
    with interop_root() as (root, live, dead):
        dead("2_interop")
        assert live_wsl_interop(None, str(root)) is None
    assert live_wsl_interop(None, "/nonexistent-wsl-root") is None


def test_wsl_account_helpers_hand_their_children_a_live_socket(monkeypatch):
    with interop_root() as (root, live, dead):
        boot, donor = dead("2_interop"), live("446_interop")
        real = provider_accounts.live_wsl_interop
        monkeypatch.setattr(provider_accounts, "live_wsl_interop", lambda current: real(current, str(root)))
        monkeypatch.setenv("WSL_INTEROP", boot)
        wsl = Binding("claude", "primary", "host-a", "/fixture/home", "login-a", "browser", "/fixture/claude", "fixture", "wsl")
        assert environment(wsl)["WSL_INTEROP"] == donor
        monkeypatch.delenv("WSL_INTEROP")
        assert environment(wsl)["WSL_INTEROP"] == donor
        mac = Binding("claude", "primary", "host-a", "/fixture/home", "login-a", "browser", "/fixture/claude", "fixture", "macos")
        assert "WSL_INTEROP" not in environment(mac)


def seat(tmp_path, root, platform):
    output = tmp_path / "observed.json"
    fake = tmp_path / "fake-claude"
    fake.write_text("#!" + sys.executable + "\nimport json,os\n" +
        "with open(" + repr(str(output)) + ", 'w') as f: json.dump({'pid':os.getpid(),'env':dict(os.environ)},f)\n")
    fake.chmod(0o700)
    home = tmp_path / "home"; home.mkdir(mode=0o700)
    account = Binding("claude", "primary", "host-a", str(home), "login-a", "browser", str(fake), "fixture", platform)
    machine = launch.local_machine("host-a", cwd=str(tmp_path), claude_bin=str(fake))
    plan = launch.build_launch(machine, provider="claude", tmux_session="wsl-seat", launch_model="fixture-model",
        launch_effort="high", account_binding=account)
    return plan, output


@pytest.mark.parametrize("inherited", [None, "dead"])
def test_wsl_seat_launch_resolves_a_live_socket_and_keeps_the_pane_process(tmp_path, monkeypatch, inherited):
    with interop_root() as (root, live, dead):
        boot, donor = dead("2_interop"), live("446_interop")
        monkeypatch.setattr(launch, "WSL_INTEROP_ROOT", str(root), raising=False)
        plan, output = seat(tmp_path, root, "wsl")
        # tmux panes inherit the server environment: no live socket.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), **({"WSL_INTEROP": boot} if inherited else {})}
        pane = subprocess.Popen(["/bin/sh", "-c", plan.command], env=env, stderr=subprocess.PIPE, text=True)
        _, stderr = pane.communicate(timeout=10)
        assert pane.returncode == 0, stderr
        observed = json.loads(output.read_text())
        assert observed["env"]["WSL_INTEROP"] == donor
        # The provider is still the pane's own process, as launcher proofs expect.
        assert observed["pid"] == pane.pid


def test_wsl_seat_launch_without_a_live_socket_still_starts(tmp_path, monkeypatch):
    with interop_root() as (root, live, dead):
        dead("2_interop")
        monkeypatch.setattr(launch, "WSL_INTEROP_ROOT", str(root), raising=False)
        plan, output = seat(tmp_path, root, "wsl")
        pane = subprocess.Popen(["/bin/sh", "-c", plan.command], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
            stderr=subprocess.PIPE, text=True)
        _, stderr = pane.communicate(timeout=10)
        assert pane.returncode == 0, stderr
        observed = json.loads(output.read_text())
        assert not observed["env"].get("WSL_INTEROP") and observed["pid"] == pane.pid


def test_macos_seat_launch_has_no_interop_step(tmp_path):
    plan, _ = seat(tmp_path, None, "macos")
    assert plan.command.startswith("env -i ") and "python3" not in plan.command
