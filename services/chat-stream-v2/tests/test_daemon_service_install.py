"""Login-service units for the daemon: one rendered command, no accidental activation."""
from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
import plistlib
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .test_client_contract_probe import _process_group_popen_kwargs, terminate_process_group

SERVICE_DIR = Path(__file__).resolve().parents[1]
REPO = SERVICE_DIR.parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "install_daemon_service", SERVICE_DIR / "deploy" / "install_daemon_service.py",
)
installer = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = installer
_SPEC.loader.exec_module(installer)


def _exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture()
def release(tmp_path: Path) -> Path:
    checkout = tmp_path / "release"
    (checkout / installer.DAEMON).parent.mkdir(parents=True)
    (checkout / installer.DAEMON).write_text("")
    (checkout / installer.OBSERVER).parent.mkdir()
    (checkout / installer.OBSERVER).write_text("")
    _exe(checkout / installer.VENV_PYTHON)
    return checkout


@pytest.fixture()
def argv(tmp_path: Path, release: Path) -> list[str]:
    return ["--release-checkout", str(release), "--tmux-bin", str(_exe(tmp_path / "tools/tmux"))]


@pytest.fixture()
def params(argv: list[str], home: Path):
    return _params(argv, home)


def _params(argv: list[str], home: Path):
    parser_args = _parse(argv)
    return installer.build_params(parser_args, home=home)


def _parse(argv: list[str]):
    import argparse

    parser = argparse.ArgumentParser()
    for flag in ("--release-checkout", "--python", "--tmux-bin", "--state-dir", "--spawn-cwd", "--local-host"):
        parser.add_argument(flag)
    parser.add_argument("--port", type=int, default=installer.DEFAULT_PORT)
    return parser.parse_args(argv)


class _Runner:
    """Records commands. `status` is what the service manager answers when asked
    for the service state, as `(exit code, stdout)`; other commands succeed."""

    def __init__(self, status: tuple[int, str] | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.status = status

    def __call__(self, command):
        self.calls.append(tuple(command))
        if command[:2] == ("launchctl", "print") or command[:3] == ("systemctl", "--user", "show"):
            assert self.status is not None, f"unexpected state query: {command}"
            # launchd names the missing service; an unnamed 113 is not proof of absence.
            missing = f'Could not find service "{command[-1].rsplit("/", 1)[-1]}" ' if self.status[0] == 113 else ""
            return subprocess.CompletedProcess(command, self.status[0], self.status[1], missing)
        return subprocess.CompletedProcess(command, 0, "", "")


LAUNCHD_STOPPED = (113, "")
SYSTEMD_QUERY = ("systemctl", "--user", "show", "--property=ActiveState", "--value", "pentacle-chat-streamd-v2.service")


def _unit_lines(unit: bytes, key: str) -> list[str]:
    return [line.split("=", 1)[1] for line in unit.decode().splitlines() if line.startswith(f"{key}=")]


def _unit_environment(unit: bytes) -> dict[str, str]:
    return dict(line.split("=", 1) for line in _unit_lines(unit, "Environment"))


def test_plist_is_a_login_agent_with_explicit_stores_and_logs(params, home: Path, release: Path) -> None:
    rendered = installer.render_launchd(params)["com.pentacle.chat-streamd-v2.plist"]
    plist = plistlib.loads(rendered)

    assert plist["Label"] == "com.pentacle.chat-streamd-v2"
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    state = home / ".local/share/pentacle-stream"
    assert plist["ProgramArguments"] == params.command == [
        str(release / installer.VENV_PYTHON), str(release / installer.DAEMON),
        "--host", "127.0.0.1", "--port", "7791",
        "--db", str(state / "sessions.db"), "--notifications-db", str(state / "notifications.db"),
        "--assets-db", str(state / "assets.db"), "--blob-root", str(state / "blobs"),
        "--spawn-cwd", str(home),
    ]
    logs = home / "Library/Logs/pentacle/chat-streamd-v2"
    assert plist["StandardOutPath"] == str(logs / "daemon.out.log")
    assert plist["StandardErrorPath"] == str(logs / "daemon.err.log")
    assert plist["EnvironmentVariables"]["PATH"].split(":")[0] == str(params.tmux_bin.parent)
    assert b"__PENTACLE_" not in rendered


@pytest.mark.skipif(shutil.which("plutil") is None, reason="plutil is macOS only")
def test_plist_passes_plutil_lint(params, tmp_path: Path) -> None:
    path = tmp_path / "rendered.plist"
    path.write_bytes(installer.render_launchd(params)["com.pentacle.chat-streamd-v2.plist"])
    result = subprocess.run(["plutil", "-lint", str(path)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_systemd_unit_runs_the_same_command_as_the_plist(params) -> None:
    unit = installer.render_systemd(params)["pentacle-chat-streamd-v2.service"]
    plist = plistlib.loads(installer.render_launchd(params)["com.pentacle.chat-streamd-v2.plist"])

    (exec_start,) = _unit_lines(unit, "ExecStart")
    assert shlex.split(exec_start) == plist["ProgramArguments"] == params.command
    assert _unit_environment(unit) == {"PATH": plist["EnvironmentVariables"]["PATH"]}
    assert _unit_lines(unit, "Restart") == ["always"]
    assert _unit_lines(unit, "WantedBy") == ["default.target"]
    assert _unit_lines(unit, "EnvironmentFile") == ["-%h/.config/pentacle/daemon.env"]
    assert b"__PENTACLE_" not in unit


@pytest.mark.parametrize("systemd", [False, True], ids=["launchd", "systemd"])
def test_print_writes_nothing_and_runs_nothing(argv, home: Path, monkeypatch, capsys, systemd) -> None:
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner()
    before = sorted(home.rglob("*"))

    assert installer.main([*argv, "--print"], home=home, runner=runner) == 0

    assert "ExecStart=" in capsys.readouterr().out if systemd else True
    assert sorted(home.rglob("*")) == before
    assert runner.calls == []


@pytest.mark.parametrize("systemd, unit, default_calls", [
    (False, "Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist", []),
    (True, ".config/systemd/user/pentacle-chat-streamd-v2.service", [("systemctl", "--user", "daemon-reload")]),
], ids=["launchd", "systemd"])
def test_default_install_writes_the_unit_and_starts_nothing(
    argv, home: Path, monkeypatch, capsys, systemd, unit, default_calls,
) -> None:
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner()

    assert installer.main(argv, home=home, runner=runner) == 0

    report = json.loads(capsys.readouterr().out)
    names = (["pentacle-desk-heartbeat.service", "pentacle-desk-heartbeat.timer"]
             if systemd else ["com.pentacle.desk-heartbeat.plist"])
    timers = [(home / unit).parent / name for name in names]
    assert report["written"] == sorted(str(path) for path in [home / unit, *timers])
    assert (home / unit).read_bytes() == installer.target_files(_params(argv, home))[home / unit]
    manifest = json.loads((home / ".pentacle/daemon-service-preimage/manifest.json").read_text())
    assert manifest == {str(home / unit): "absent",
                        **{str(p): {"observer": hashlib.sha256(p.read_bytes()).hexdigest()} for p in timers}}
    assert (home / ".local/share/pentacle-stream").is_dir()
    assert (home / "Library/Logs/pentacle/chat-streamd-v2").is_dir() is (not systemd)
    assert runner.calls == default_calls


@pytest.mark.parametrize("systemd", [False, True], ids=["launchd", "systemd"])
def test_login_installer_supplies_one_outside_observer(argv, home, monkeypatch, systemd):
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    params = _params([*argv, "--port", "8877"], home)
    folder = installer.unit_dir(home)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    for _ in range(2):
        installer.install(params, runner)
        installer.enable(home, runner)
    jobs = sorted(folder.glob("*desk-heartbeat*"))
    assert [p.name for p in jobs] == (["pentacle-desk-heartbeat.service", "pentacle-desk-heartbeat.timer"]
                                      if systemd else ["com.pentacle.desk-heartbeat.plist"])
    if systemd:
        assert _unit_lines(jobs[1].read_bytes(), "OnUnitActiveSec") == ["300s"]
        command = shlex.split(_unit_lines(jobs[0].read_bytes(), "ExecStart")[0])
    else:
        job = plistlib.loads(jobs[0].read_bytes())
        assert job["RunAtLoad"] and job["StartInterval"] == 300
        command = job["ProgramArguments"]
    assert command == [str(params.python), "-B", str(params.release_checkout /
                       "services/chat-stream-v2/tools/desk_heartbeat.py"), "--observe-port", "8877"]
    installer.rollback(home, runner)
    assert not list(folder.glob("*desk-heartbeat*"))


@pytest.mark.parametrize("systemd", [False, True])
def test_standalone_timer_is_never_replaced_enabled_or_removed(params, monkeypatch, systemd):
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    existing = installer.observer_files(params)
    for path in existing:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"existing manual timer")
    for replace in (False, True):
        installer.install(params, runner, replace=replace)
        installer.enable(params.home, runner)
    installer.rollback(params.home, runner)
    assert not any("desk-heartbeat" in " ".join(cmd) for cmd in runner.calls)
    assert all(path.read_bytes() == b"existing manual timer" for path in existing)


def _interrupt_after_rename(params, runner, monkeypatch, target, *, replace=False):
    write = installer._write_atomic

    def interrupt(path, data):
        write(path, data)
        if path == target:
            raise KeyboardInterrupt("after rename")

    with monkeypatch.context() as patch:
        patch.setattr(installer, "_write_atomic", interrupt)
        with pytest.raises(KeyboardInterrupt, match="after rename"):
            installer.install(params, runner, replace=replace)
    assert not runner.calls


@pytest.mark.parametrize("systemd, existing, cut", [
    (False, False, 0), (False, False, 1), (False, True, 1),
    (True, False, 0), (True, False, 1), (True, False, 2), (True, True, 1), (True, True, 2),
], ids=["launchd-daemon", "launchd-agent", "launchd-add-agent", "systemd-daemon",
        "systemd-service", "systemd-timer", "systemd-add-service", "systemd-add-timer"])
def test_first_observer_interrupted_after_each_rename(params, monkeypatch, systemd, existing, cut):
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    expected = installer.target_files(params)
    daemon, *jobs = expected
    store = installer.preimage_dir(params.home)
    manifest = store / "manifest.json"
    if existing:
        # A daemon installed before the observer was bundled, with its own rollback copy.
        installer._write_atomic(daemon, expected[daemon])
        installer._write_atomic(store / daemon.name, b"original daemon")
        installer._write_atomic(manifest, json.dumps({str(daemon): daemon.name}).encode())

    _interrupt_after_rename(params, runner, monkeypatch, list(expected)[cut])
    pending = json.loads(manifest.read_text())
    for job in jobs:
        assert pending[str(job)] == {"pending": hashlib.sha256(expected[job]).hexdigest()}
    installer.install(params, runner)
    assert all(path.read_bytes() == data for path, data in expected.items())
    installer.enable(params.home, runner)
    if systemd:
        assert runner.calls.count(("systemctl", "--user", "enable", "--now", installer.SERVICE,
                                   installer.OBSERVER_TIMER)) == 1
    else:
        assert runner.calls.count(("launchctl", "bootstrap", f"gui/{os.getuid()}", str(jobs[0]))) == 1
    installer.rollback(params.home, runner)
    assert not manifest.exists() and not any(job.exists() for job in jobs)
    if existing:
        assert daemon.read_bytes() == b"original daemon"
    else:
        assert not daemon.exists()


@pytest.mark.parametrize("systemd", [False, True], ids=["launchd", "systemd"])
def test_first_observer_write_failure_removes_pending_manifest(params, monkeypatch, systemd):
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner()
    expected = installer.target_files(params)
    daemon, *jobs = expected
    manifest = installer.preimage_dir(params.home) / "manifest.json"
    write = installer._write_atomic

    def fail(path, data):
        if path == jobs[0]:
            assert daemon.exists() and manifest.exists()
            raise OSError("observer write failed")
        write(path, data)

    monkeypatch.setattr(installer, "_write_atomic", fail)
    with pytest.raises(OSError, match="observer write failed"):
        installer.install(params, runner)
    assert not manifest.exists() and not any(path.exists() for path in expected)
    assert not runner.calls


@pytest.mark.parametrize("systemd", [False, True], ids=["launchd", "systemd"])
@pytest.mark.parametrize("original", [None, b"hand-built daemon\n"], ids=["absent", "replace"])
def test_identical_standalone_timer_survives_interrupted_daemon_install(params, monkeypatch, systemd, original):
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    manual = installer.observer_files(params)
    for path, data in manual.items():
        installer._write_atomic(path, data)
    daemon, = installer.target_files(params)
    if original is not None:
        installer._write_atomic(daemon, original)
    _interrupt_after_rename(params, runner, monkeypatch, daemon, replace=original is not None)
    assert daemon.read_bytes() == installer.target_files(params)[daemon]
    installer.install(params, runner, replace=True)
    installer.enable(params.home, runner)
    installer.rollback(params.home, runner)
    assert all(path.read_bytes() == data for path, data in manual.items())
    assert not any("desk-heartbeat" in " ".join(cmd) for cmd in runner.calls)
    if original is None:
        assert not daemon.exists()
    else:
        assert daemon.read_bytes() == original


@pytest.mark.parametrize("systemd", [False, True])
def test_timer_upgrade_and_replacement_after_install(params, monkeypatch, systemd):
    from dataclasses import replace
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    installer.install(params, runner)
    upgraded = replace(params, port=8898)
    installer.install(upgraded, runner, replace=True)
    jobs = installer.observer_files(upgraded)
    assert all(path.read_bytes() == content for path, content in jobs.items())
    assert any(b"8898" in data for data in jobs.values())
    for path in jobs:
        path.write_bytes(b"separately managed")
    installer.rollback(params.home, runner)
    assert all(path.read_bytes() == b"separately managed" for path in jobs)
    assert not any("desk-heartbeat" in " ".join(cmd) for cmd in runner.calls)


@pytest.mark.parametrize("systemd", [False, True], ids=["launchd", "systemd"])
def test_failed_replace_keeps_ownership_through_retry_and_rollback(params, monkeypatch, systemd):
    from dataclasses import replace

    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    installer.install(params, runner)
    original = installer.target_files(params)
    manifest = installer.preimage_dir(params.home) / "manifest.json"
    before = manifest.read_bytes()
    bad_dir = params.home / "bad-dir"
    bad_dir.write_text("ordinary file")
    with pytest.raises(OSError):
        installer.install(replace(params, port=8898, state_dir=bad_dir), runner, replace=True)
    assert all(path.read_bytes() == data for path, data in original.items())
    assert manifest.read_bytes() == before

    corrected = replace(params, port=8898)
    installer.install(corrected, runner, replace=True)
    assert all(path.read_bytes() == data for path, data in installer.observer_files(corrected).items())
    installer.enable(params.home, runner)
    installer.rollback(params.home, runner)
    assert not manifest.exists() and not any(path.exists() for path in original)


def test_linux_port_change_restarts_only_on_enable_of_changed_daemon(params, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(installer, "_systemd", lambda: True)
    runner = _Runner((0, "active"))
    restart = ("systemctl", "--user", "try-restart", installer.SERVICE)
    for _ in range(2):
        installer.install(params, runner)
        installer.enable(params.home, runner)
    changed = replace(params, port=8898)
    installer.install(changed, runner, replace=True)
    installer.install(changed, runner)
    assert restart not in runner.calls
    runner.calls.clear()
    installer.enable(params.home, runner)
    assert runner.calls == [restart, ("systemctl", "--user", "enable", "--now", installer.SERVICE,
                                     installer.OBSERVER_TIMER)]
    for name in (installer.SERVICE, installer.OBSERVER_SERVICE):
        assert b" 8898" in (installer.unit_dir(params.home) / name).read_bytes()
    installer.install(changed, runner)
    installer.enable(params.home, runner)
    assert runner.calls.count(restart) == 1


@pytest.mark.parametrize("systemd", [False, True], ids=["launchd", "systemd"])
def test_unit_write_failure_preserves_previous_install(params, monkeypatch, systemd):
    from dataclasses import replace

    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    installer.install(params, runner)
    original = installer.target_files(params)
    manifest = installer.preimage_dir(params.home) / "manifest.json"
    before = manifest.read_bytes()
    write = installer._write_atomic

    def fail(path, data):
        if path == manifest and data != before and b'"pending"' not in data:
            changed = installer.observer_files(replace(params, port=8898))
            assert all(p.read_bytes() == contents for p, contents in changed.items())
            raise OSError("cannot publish new ownership")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(installer, "_write_atomic", fail)
        with pytest.raises(OSError, match="publish new ownership"):
            installer.install(replace(params, port=8898), runner, replace=True)
    assert manifest.read_bytes() == before
    assert all(path.read_bytes() == data for path, data in original.items())
    installer.rollback(params.home, runner)
    assert not any(path.exists() for path in original)


@pytest.mark.parametrize("systemd", [False, True], ids=["launchd", "systemd"])
def test_interrupt_at_ownership_commit_keeps_only_managed_observers(params, monkeypatch, systemd):
    from dataclasses import replace

    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    runner = _Runner((0, "inactive") if systemd else LAUNCHD_STOPPED)
    updated = replace(params, port=8898)
    manifest = installer.preimage_dir(params.home) / "manifest.json"
    old = installer.observer_files(params)
    new = installer.observer_files(updated)
    write = installer._write_atomic

    def interrupt(path, data):
        if path == manifest and all(p.read_bytes() == contents for p, contents in new.items()):
            raise KeyboardInterrupt
        write(path, data)

    for manual in (False, True):
        installer.install(params, runner)
        with monkeypatch.context() as patch:
            patch.setattr(installer, "_write_atomic", interrupt)
            with pytest.raises(KeyboardInterrupt):
                installer.install(updated, runner, replace=True)
        outstanding = json.loads(manifest.read_bytes())
        for path in new:
            assert installer._owned(path, outstanding)
            assert set(outstanding[str(path)].values()) == {
                hashlib.sha256(content).hexdigest() for content in (old[path], new[path])}
        if manual:
            for path in new:
                path.write_bytes(b"independent job")
                assert not installer._owned(path, outstanding)
        installer.install(updated, runner, replace=True)
        installer.enable(params.home, runner)
        if not manual:
            final = json.loads(manifest.read_bytes())
            for path, data in new.items():
                assert final[str(path)] == {"observer": hashlib.sha256(data).hexdigest()}
        installer.rollback(params.home, runner)
        assert not manifest.exists()
        if manual:
            assert all(p.read_bytes() == b"independent job" for p in new)
        else:
            assert not any(p.exists() for p in new)


def test_failed_linux_restart_is_retried_and_rollback_clears_it(params, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(installer, "_systemd", lambda: True)
    runner = _Runner((0, "inactive"))
    installer.install(params, runner)
    installer.install(replace(params, port=8898), runner, replace=True)

    def refuse(cmd):
        if "try-restart" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "not restarted")
        return runner(cmd)

    with pytest.raises(installer.InstallError, match="not restarted"):
        installer.enable(params.home, refuse)
    installer.enable(params.home, runner)
    assert sum("try-restart" in c for c in runner.calls) == 1
    installer.install(params, runner, replace=True)
    installer.rollback(params.home, runner)
    installer.install(params, runner)
    installer.enable(params.home, runner)
    assert sum("try-restart" in c for c in runner.calls) == 1


def test_partial_timer_does_not_leave_an_unmanaged_job(params, monkeypatch):
    monkeypatch.setattr(installer, "_systemd", lambda: True)
    runner = _Runner((0, "inactive"))
    installer.install(params, runner)
    folder = installer.unit_dir(params.home)
    service = folder / installer.OBSERVER_SERVICE
    timer = folder / installer.OBSERVER_TIMER
    service.unlink()
    with pytest.raises(installer.InstallError, match="incomplete"):
        installer.enable(params.home, runner)
    assert timer.exists()
    installer.install(params, runner)
    assert service.exists()
    installer.rollback(params.home, runner)
    assert not timer.exists() and not service.exists()


def test_missing_observer_tool_prevents_broken_timer(params, monkeypatch):
    monkeypatch.setattr(installer, "_systemd", lambda: True)
    (params.release_checkout / installer.OBSERVER).unlink()
    with pytest.raises(installer.InstallError, match="desk_heartbeat"):
        installer.install(params, _Runner())
    assert not installer.unit_dir(params.home).exists()


def test_observer_stop_failure_preserves_units_and_rollback_manifest(params, monkeypatch):
    monkeypatch.setattr(installer, "_systemd", lambda: True)
    runner = _Runner((0, "inactive"))
    installer.install(params, runner)
    before = installer.target_files(params)
    manifest = installer.preimage_dir(params.home) / "manifest.json"
    saved = manifest.read_bytes()

    def fail(cmd):
        if "disable" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "timer still active")
        return runner(cmd)

    with pytest.raises(installer.InstallError, match="timer still active"):
        installer.rollback(params.home, fail)
    assert saved == manifest.read_bytes()
    assert all(p.read_bytes() == content for p, content in before.items())
    installer.rollback(params.home, runner)
    assert not any(p.exists() for p in before)


def test_enable_and_rollback_issue_only_the_documented_launchctl_commands(argv, home: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(installer, "_systemd", lambda: False)
    plist = home / "Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist"
    domain = f"gui/{os.getuid()}"
    runner = _Runner()
    assert installer.main(["--enable"], home=home, runner=runner) == 2  # nothing installed yet
    assert runner.calls == []
    assert installer.main(argv, home=home, runner=runner) == 0

    runner.status = LAUNCHD_STOPPED  # nothing loaded yet: the stop only confirms it
    assert installer.main(["--enable"], home=home, runner=runner) == 0
    assert runner.calls == [
        ("launchctl", "print", f"{domain}/com.pentacle.chat-streamd-v2"),
        ("launchctl", "print", f"{domain}/com.pentacle.chat-streamd-v2"),
        ("launchctl", "bootstrap", domain, str(plist)),
        ("launchctl", "print", f"{domain}/com.pentacle.desk-heartbeat"),
        ("launchctl", "print", f"{domain}/com.pentacle.desk-heartbeat"),
        ("launchctl", "bootstrap", domain, str(plist.with_name("com.pentacle.desk-heartbeat.plist"))),
    ]

    runner.calls.clear()
    runner.status = LAUNCHD_STOPPED
    assert installer.main(["--rollback"], home=home, runner=runner) == 0
    assert runner.calls == [
        ("launchctl", "print", f"{domain}/com.pentacle.chat-streamd-v2"),
        ("launchctl", "print", f"{domain}/com.pentacle.desk-heartbeat"),
        ("launchctl", "print", f"{domain}/com.pentacle.desk-heartbeat"),
    ]
    assert not plist.exists()  # the preimage was "absent"
    capsys.readouterr()


def test_enable_and_rollback_issue_only_the_documented_systemctl_commands(argv, home: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(installer, "_systemd", lambda: True)
    unit = home / ".config/systemd/user/pentacle-chat-streamd-v2.service"
    runner = _Runner()
    assert installer.main(argv, home=home, runner=runner) == 0
    runner.calls.clear()

    assert installer.main(["--enable"], home=home, runner=runner) == 0
    assert runner.calls == [("systemctl", "--user", "enable", "--now", "pentacle-chat-streamd-v2.service",
                             "pentacle-desk-heartbeat.timer")]

    runner.calls.clear()
    runner.status = (0, "inactive\n")
    assert installer.main(["--rollback"], home=home, runner=runner) == 0
    assert runner.calls == [
        SYSTEMD_QUERY, ("systemctl", "--user", "disable", "--now", "pentacle-desk-heartbeat.timer"),
        ("systemctl", "--user", "stop", "pentacle-desk-heartbeat.service"),
        ("systemctl", "--user", "daemon-reload"),
    ]
    assert not unit.exists()
    capsys.readouterr()


LAUNCHD_UNIT = "Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist"
SYSTEMD_UNIT = ".config/systemd/user/pentacle-chat-streamd-v2.service"


@pytest.mark.parametrize("systemd, unit, status", [
    # launchd: only exit 113 ("could not find service") proves the job is gone.
    (False, LAUNCHD_UNIT, (0, "state = running\n")),      # loaded and running
    (False, LAUNCHD_UNIT, (1, "")),                       # query failed while the daemon lives
    (False, LAUNCHD_UNIT, (5, "")),                       # input/output error
    # systemd: only a successful query answering inactive or failed proves it.
    (True, SYSTEMD_UNIT, (0, "active\n")),
    (True, SYSTEMD_UNIT, (0, "activating\n")),            # restart loop
    (True, SYSTEMD_UNIT, (0, "deactivating\n")),
    (True, SYSTEMD_UNIT, (0, "")),                        # no answer
    (True, SYSTEMD_UNIT, (1, "")),                        # query failed while the daemon lives
    (True, SYSTEMD_UNIT, (1, "inactive\n")),              # an answer from a failed query is not trusted
])
def test_rollback_changes_nothing_unless_the_service_is_explicitly_stopped(
    argv, home: Path, monkeypatch, capsys, systemd, unit, status,
) -> None:
    """A running daemon, or a state that cannot be read, must keep its unit: a
    query error is not evidence that the service stopped."""
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    assert installer.main(argv, home=home, runner=_Runner()) == 0
    installed = (home / unit).read_bytes()
    manifest = home / ".pentacle/daemon-service-preimage/manifest.json"
    saved_manifest = manifest.read_bytes()
    capsys.readouterr()
    runner = _Runner(status)

    assert installer.main(["--rollback"], home=home, runner=runner) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not confirmed stopped, so nothing was restored or removed" in captured.err
    assert ("systemctl --user disable --now" if systemd else "launchctl bootout") in captured.err
    assert (home / unit).read_bytes() == installed
    assert manifest.read_bytes() == saved_manifest
    assert len(runner.calls) == 1  # the state query only: no stop, no reload


@pytest.mark.parametrize("systemd, unit, status", [
    (False, LAUNCHD_UNIT, LAUNCHD_STOPPED),
    (True, SYSTEMD_UNIT, (0, "inactive\n")),
    (True, SYSTEMD_UNIT, (0, "failed\n")),
])
def test_rollback_proceeds_on_an_explicit_stopped_answer_and_never_stops_the_service(
    argv, home: Path, monkeypatch, capsys, systemd, unit, status,
) -> None:
    monkeypatch.setattr(installer, "_systemd", lambda: systemd)
    assert installer.main(argv, home=home, runner=_Runner()) == 0
    runner = _Runner(status)

    assert installer.main(["--rollback"], home=home, runner=runner) == 0

    assert not (home / unit).exists()
    assert not (home / ".pentacle/daemon-service-preimage/manifest.json").exists()
    stops = [call for call in runner.calls if {"bootout", "disable", "stop", "kill"} & set(call)]
    assert stops == ([("systemctl", "--user", "disable", "--now", "pentacle-desk-heartbeat.timer"),
                      ("systemctl", "--user", "stop", "pentacle-desk-heartbeat.service")] if systemd else [])
    capsys.readouterr()


def test_an_existing_different_unit_is_kept_unless_replace_and_rollback_restores_it(
    argv, home: Path, monkeypatch, capsys,
) -> None:
    monkeypatch.setattr(installer, "_systemd", lambda: False)
    plist = home / "Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(b"hand-built unit")
    runner = _Runner()

    assert installer.main(argv, home=home, runner=runner) == 2
    assert "pass --replace" in capsys.readouterr().err
    assert plist.read_bytes() == b"hand-built unit"
    assert not (home / ".pentacle").exists()

    assert installer.main([*argv, "--replace"], home=home, runner=runner) == 0
    assert plistlib.loads(plist.read_bytes())["Label"] == "com.pentacle.chat-streamd-v2"
    assert installer.main(argv, home=home, runner=runner) == 0  # identical content is not a conflict

    runner.status = LAUNCHD_STOPPED
    assert installer.main(["--rollback"], home=home, runner=runner) == 0
    assert plist.read_bytes() == b"hand-built unit"
    capsys.readouterr()


def test_invalid_inputs_are_refused(tmp_path: Path, release: Path, home: Path, argv, capsys) -> None:
    tmux = argv[-1]
    not_executable = tmp_path / "plain-file"
    not_executable.write_text("")
    spaced = tmp_path / "with space"
    spaced.mkdir()
    cases = [
        (["--release-checkout", str(tmp_path / "empty"), "--tmux-bin", tmux], "must contain"),
        ([*argv, "--python", str(not_executable)], "--python must be an absolute path to an executable"),
        ([*argv, "--state-dir", "relative/state"], "--state-dir must be an absolute directory"),
        ([*argv, "--spawn-cwd", str(tmp_path / "missing")], "--spawn-cwd must be an existing absolute directory"),
        ([*argv, "--spawn-cwd", str(spaced)], "are not supported"),
        ([*argv, "--port", "0"], "--port must be between"),
    ]
    for case, message in cases:
        assert installer.main(case, home=home, runner=_Runner()) == 2, case
        assert message in capsys.readouterr().err, case
    assert not (home / "Library").exists() and not (home / ".config").exists()


def test_an_unbound_placeholder_is_refused(params) -> None:
    with pytest.raises(installer.InstallError, match="unbound placeholder"):
        installer.render(b"ExecStart=__PENTACLE_EXEC_START__ __PENTACLE_UNKNOWN__", params)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize("unit_format", ["launchd", "systemd"])
def test_installed_unit_command_starts_the_daemon_and_the_documented_health_check_passes(
    tmp_path: Path, isolated_tmux_env, monkeypatch, capsys, unit_format,
) -> None:
    """Install (without enabling), then run exactly what the installed unit would
    run: its command with its environment."""
    monkeypatch.setattr(installer, "_systemd", lambda: unit_format == "systemd")
    for attempt in range(1, 4):
        attempt_dir = tmp_path / f"attempt-{attempt}"
        home = attempt_dir / "home"
        home.mkdir(parents=True)
        if _installed_unit_responds(attempt_dir, home, isolated_tmux_env, capsys, unit_format):
            return
    startup = (attempt_dir / "daemon.log").read_text()
    pytest.fail(f"Three isolated daemon starts hit a loopback port collision:\n{startup[-2000:]}")


def _installed_unit_responds(attempt_dir, home, isolated_tmux_env, capsys, unit_format) -> bool:
    """Return false when the selected loopback port is occupied at daemon startup."""
    port = _free_port()
    runner = _Runner()
    args = [
        "--release-checkout", str(REPO), "--python", sys.executable, "--tmux-bin", isolated_tmux_env,
        "--state-dir", str(attempt_dir / "state"), "--spawn-cwd", str(home), "--local-host", "testhost",
    ]
    if unit_format == "systemd":
        assert installer.main([*args, "--port", "8877"], home=home, runner=runner) == 0
        capsys.readouterr()
        args.append("--replace")
    assert installer.main([*args, "--port", str(port)], home=home, runner=runner) == 0
    written = json.loads(capsys.readouterr().out)["written"]
    (installed,) = (p for p in written if "chat-streamd-v2" in Path(p).name)
    if unit_format == "launchd":
        plist = plistlib.loads(Path(installed).read_bytes())
        command, environment = plist["ProgramArguments"], plist["EnvironmentVariables"]
    else:
        unit = Path(installed).read_bytes()
        command, environment = shlex.split(_unit_lines(unit, "ExecStart")[0]), _unit_environment(unit)
    assert command[0] == sys.executable and command[1] == str(REPO / installer.DAEMON)
    # Only what the unit provides, plus the login session's HOME (an empty one here).
    env = {**environment, "HOME": str(home), "PYTHONUNBUFFERED": "1"}

    log = attempt_dir / "daemon.log"
    health_env = {
        **env, "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_HOST_ID": "testhost",
        "PYTHONPATH": os.pathsep.join([str(REPO / "services/agent-orch"), str(REPO / "services")]),
    }
    with log.open("w") as output:
        proc = subprocess.Popen(
            command, cwd=str(SERVICE_DIR), env=env, stdout=output, stderr=subprocess.STDOUT,
            **_process_group_popen_kwargs(),
        )
    try:
        boot_line = f"chat_streamd_v2 listening on 127.0.0.1:{port}"
        deadline = time.monotonic() + 30.0
        while boot_line not in log.read_text() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        startup = log.read_text()
        bind_error = (f"[Errno {errno.EADDRINUSE}] error while attempting to bind"
                      f" on address ('127.0.0.1', {port})")
        if boot_line not in startup and proc.poll() is not None and bind_error in startup:
            return False
        assert boot_line in startup, startup[-2000:]

        # The documented health check; the daemon answers once startup finishes.
        while True:
            health = subprocess.run(
                [sys.executable, "-c", "from agent_orch.cli import main; raise SystemExit(main(['list']))"],
                env=health_env, capture_output=True, text=True, timeout=60, check=False,
            )
            if health.returncode == 0 or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        assert health.returncode == 0, health.stdout + health.stderr + log.read_text()[-2000:]
        assert json.loads(health.stdout) == []
        if unit_format == "systemd":
            import sqlite3
            from contextlib import closing

            job = installer.unit_dir(home) / installer.OBSERVER_SERVICE
            observer = shlex.split(_unit_lines(job.read_bytes(), "ExecStart")[0])
            subprocess.run(observer, env=env, capture_output=True, timeout=20, check=True)
            db = attempt_dir / "state" / "sessions.db"
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                receipt = conn.execute("SELECT v FROM kv WHERE k='heartbeat.timer'").fetchone()
            assert receipt and json.loads(receipt[0])["modes"] == ["off", "passive"]
    finally:
        terminate_process_group(proc)
    assert proc.poll() is not None
    return True


def test_helper_fresh_render_refuses_disabled_accounts(params, home, monkeypatch, capsys):
    from deploy import helper_release as helper
    unit = home / 'Library/LaunchAgents' / (installer.LABEL + '.plist')
    unit.parent.mkdir(parents=True)
    unit.write_bytes(installer.render_launchd(params)[unit.name])
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    with pytest.raises(helper.Invalid):
        helper.environment(installer.LABEL)
    message = capsys.readouterr().out
    assert 'PENTACLE_PROVIDER_ACCOUNT_POLICY' in message
    assert 'disabled' in message and 'configure' in message.lower()
    assert 'KeyError' not in message


@pytest.mark.parametrize('source', ['explicit', 'default', 'inline', 'missing'])
def test_helper_machines_resolution_matches_daemon(params, home, monkeypatch, capsys, source):
    from deploy import helper_release as helper
    unit = home / 'Library/LaunchAgents' / (installer.LABEL + '.plist')
    unit.parent.mkdir(parents=True)
    plist = plistlib.loads(installer.render_launchd(params)[unit.name])
    env = plist['EnvironmentVariables']
    env['PENTACLE_PROVIDER_ACCOUNT_POLICY'] = '/fixture/policy'
    default_file = home / '.config/pentacle-stream/machines.json'
    default_file.parent.mkdir(parents=True)
    machine_file = home / 'explicit.json' if source == 'explicit' else default_file
    if source != 'missing':
        default_file.write_text('{"machines": [{"name": "local"}]}')
        if source == 'explicit':
            machine_file.write_text('{"machines": [{"name": "local"}]}')
    if source == 'explicit': env['PENTACLE_MACHINES_FILE'] = str(machine_file)
    if source == 'inline': env['PENTACLE_MACHINES_JSON'] = '{"machines": [{"name": "local"}]}'
    unit.write_bytes(plistlib.dumps(plist))
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    if source in ('explicit', 'default'):
        assert helper.environment(installer.LABEL)[1] == machine_file
    else:
        with pytest.raises(helper.Invalid): helper.environment(installer.LABEL)
        assert 'machines' in capsys.readouterr().out.lower()


@pytest.mark.parametrize('source', ['home', 'relative', 'tilde'])
def test_helper_uses_daemon_environment(params, home, monkeypatch, tmp_path, source):
    from deploy import helper_release as helper
    unit = home / 'Library/LaunchAgents' / (installer.LABEL + '.plist')
    unit.parent.mkdir(parents=True)
    plist = plistlib.loads(installer.render_launchd(params)[unit.name])
    env = plist['EnvironmentVariables']
    env['PENTACLE_PROVIDER_ACCOUNT_POLICY'] = '/fixture/policy'
    other = tmp_path / 'daemon-home'
    machine_file = other / ('.config/pentacle-stream/machines.json' if source == 'home' else 'machines.json')
    machine_file.parent.mkdir(parents=True)
    machine_file.write_text('{"machines": [{"name": "local"}]}')
    if source == 'home':
        env['HOME'] = str(other)
        default = home / '.config/pentacle-stream/machines.json'
        default.parent.mkdir(parents=True)
        default.write_text(machine_file.read_text())
    elif source == 'relative':
        env['PENTACLE_MACHINES_FILE'] = 'machines.json'
        plist['WorkingDirectory'] = str(other)
    else:
        env['HOME'] = str(other)
        env['PENTACLE_MACHINES_FILE'] = '~/machines.json'
    unit.write_bytes(plistlib.dumps(plist))
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    assert helper.environment(installer.LABEL)[1] == machine_file


def test_load_machines_normalizes_repeated_tilde_separator(tmp_path):
    from machines import load_machines
    (tmp_path / 'machines.json').write_text('{"machines": [{"name": "selected"}]}')
    machines = load_machines({'HOME': str(tmp_path), 'PENTACLE_MACHINES_FILE': '~//machines.json'})
    assert machines[0].name == 'selected'


def test_machines_file_dot_is_a_directory_not_an_index_error(tmp_path, monkeypatch):
    from machines import load_machines, machines_source
    env = {'HOME': str(tmp_path), 'PENTACLE_MACHINES_FILE': '.'}
    assert machines_source(env, cwd=tmp_path) == ('file', tmp_path)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(IsADirectoryError):
        load_machines(env)
