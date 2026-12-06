from pathlib import Path
import plistlib
import subprocess
from types import SimpleNamespace

import pytest

import activate_web


LABEL = "com.example.web"


@pytest.fixture
def rollout(tmp_path, monkeypatch):
    app = tmp_path / "candidate with spaces"
    app.mkdir()
    previous = tmp_path / "previous"
    original = {
        "Label": LABEL,
        "WorkingDirectory": str(previous),
        "ProgramArguments": ["/path/to/node", str(previous / "server"), "--profile", "/profile with spaces.js"],
        "KeepAlive": True,
        "EnvironmentVariables": {"RELEASE_SETTING": "value"},
    }
    plist = tmp_path / "web.plist"
    preimage = tmp_path / "preimage.plist"
    prior = plistlib.dumps(original, fmt=plistlib.FMT_BINARY)
    for path in (plist, preimage):
        path.write_bytes(prior)
    probes = []

    def parser(argv, *, cwd, env, **kwargs):
        probes.append((argv, cwd, env["RELEASE_SETTING"]))
        if argv[2] != "--profile":
            return subprocess.CompletedProcess([], 1, "", "unknown argument")
        return subprocess.CompletedProcess([], 0, "usage: node server --profile …", "")

    monkeypatch.setattr(activate_web.subprocess, "run", parser)
    return SimpleNamespace(app=app, plist=plist, preimage=preimage, original=original, prior=prior, probes=probes)


class Manager:
    def __init__(self, monkeypatch, rollout):
        self.rollout = rollout
        self.events = []
        self.stopped = False
        self.label_until = 0.5
        self.process_until = 1
        self.elapsed = 0
        self.bad_inspection = False
        self.reject_candidate = False
        monkeypatch.setattr(activate_web, "launchctl", self.launchctl)
        monkeypatch.setattr(activate_web, "process_start", self.process_start)
        monkeypatch.setattr(activate_web, "time", SimpleNamespace(monotonic=lambda: self.elapsed, sleep=self.sleep))

    def sleep(self, duration):
        self.elapsed += duration

    def launchctl(self, command, *args, timeout=10):
        def response(code=0, stdout="", stderr=""):
            return subprocess.CompletedProcess([], code, stdout, stderr)
        self.events.append((command, self.elapsed))
        if command == "print":
            assert args[0].endswith("/" + LABEL)
            if self.stopped and self.bad_inspection:
                return response(1, stderr="unknown launchd state")
            if not self.stopped or self.elapsed < self.label_until:
                return response(stdout="  pid = 1234\n")
            return response(113, stderr="Could not find service")
        if command == "bootout":
            assert args[0].endswith("/" + LABEL)
            self.stopped = True
            return response()
        assert command == "bootstrap"
        assert Path(args[1]) == self.rollout.plist
        if self.elapsed < max(self.label_until, self.process_until):
            return response(5, stderr="Input/output error")
        if self.reject_candidate and self.rollout.plist.read_bytes() != self.rollout.prior:
            return response(5, stderr="candidate descriptor rejected")
        return response()

    def process_start(self, pid, *, timeout=10):
        assert pid == 1234
        self.events.append(("process", self.elapsed))
        return "original start" if not self.stopped or self.elapsed < self.process_until else None


def activate(rollout):
    activate_web.switch_web(LABEL, rollout.plist, rollout.preimage, app=rollout.app)


def test_switch_waits_for_label_and_process_and_replaces_the_server_slot(rollout, monkeypatch):
    manager = Manager(monkeypatch, rollout)
    activate(rollout)
    expected = ["/path/to/node", str(rollout.app / "server"), "--profile", "/profile with spaces.js"]
    assert rollout.probes == [([*expected, "--help"], str(rollout.app), "value")]
    assert plistlib.loads(rollout.plist.read_bytes()) == {
        **rollout.original, "WorkingDirectory": str(rollout.app), "ProgramArguments": expected,
    }
    assert ("print", 0.25) in manager.events
    assert ("process", 0.5) in manager.events
    assert ("bootstrap", 1.0) == manager.events[-1]
    assert rollout.preimage.read_bytes() == rollout.prior


def test_bad_arguments_leave_the_job_and_descriptor_untouched(rollout, monkeypatch):
    original = rollout.original
    original["ProgramArguments"].insert(2, original["ProgramArguments"][1])
    for path in (rollout.plist, rollout.preimage):
        path.write_bytes(plistlib.dumps(original))
    manager = Manager(monkeypatch, rollout)
    with pytest.raises(activate_web.ActivationError, match="failed the server parser"):
        activate(rollout)
    assert manager.events == []
    assert rollout.plist.read_bytes() == rollout.preimage.read_bytes()


def test_timeout_recovers_only_the_previous_descriptor(rollout, monkeypatch):
    manager = Manager(monkeypatch, rollout)
    manager.process_until = 30.5
    with pytest.raises(activate_web.ActivationError, match="Timed out after 30s.*Rollback bootstrapped the preimage"):
        activate(rollout)
    assert rollout.plist.read_bytes() == rollout.prior
    assert [event for event in manager.events if event[0] == "bootstrap"] == [("bootstrap", 30.5)]


def test_persistent_unload_timeout_does_not_bootstrap_or_retry_indefinitely(rollout, monkeypatch):
    manager = Manager(monkeypatch, rollout)
    manager.process_until = 500
    with pytest.raises(activate_web.ActivationError, match="Timed out after 30s.*Rollback could not bootstrap"):
        activate(rollout)
    assert rollout.plist.read_bytes() == rollout.prior
    assert not any(command == "bootstrap" for command, _ in manager.events)
    assert manager.elapsed == 60


def test_unknown_launchd_state_refuses_bootstrap(rollout, monkeypatch):
    manager = Manager(monkeypatch, rollout)
    manager.bad_inspection = True
    with pytest.raises(activate_web.ActivationError, match="unknown launchd state"):
        activate(rollout)
    assert rollout.plist.read_bytes() == rollout.prior
    assert not any(command == "bootstrap" for command, _ in manager.events)


def test_failed_bootstrap_restores_the_original_plist_bytes(rollout, monkeypatch):
    manager = Manager(monkeypatch, rollout)
    manager.reject_candidate = True
    with pytest.raises(activate_web.ActivationError, match="bootstrap failed \\(5\\).*Rollback bootstrapped"):
        activate(rollout)
    assert rollout.plist.read_bytes() == rollout.prior
    assert [command for command, _ in manager.events].count("bootstrap") == 2


def test_explicit_restore_uses_the_same_fence(rollout, monkeypatch):
    manager = Manager(monkeypatch, rollout)
    rollout.plist.write_bytes(plistlib.dumps({
        **rollout.original, "WorkingDirectory": str(rollout.app),
    }))
    activate_web.switch_web(LABEL, rollout.plist, rollout.preimage)
    assert rollout.plist.read_bytes() == rollout.prior
    assert manager.events[-1] == ("bootstrap", 1.0)
    assert not rollout.probes


@pytest.mark.parametrize("restore", [False, True], ids=["apply", "restore"])
def test_fresh_retry_refuses_absent_label_without_process_identity(rollout, monkeypatch, restore):
    manager = Manager(monkeypatch, rollout)
    manager.process_until = 60.5
    with pytest.raises(activate_web.ActivationError, match="Timed out after 30s"):
        activate(rollout)
    with pytest.raises(activate_web.ActivationError, match="already absent.*process identity"):
        activate_web.switch_web(LABEL, rollout.plist, rollout.preimage, app=None if restore else rollout.app)
    assert not any(command == "bootstrap" for command, _ in manager.events)


@pytest.mark.parametrize("restore", [False, True], ids=["apply", "restore"])
def test_fresh_retry_with_process_identity_waits_for_exit(rollout, monkeypatch, restore):
    manager = Manager(monkeypatch, rollout)
    manager.process_until = 60.5
    with pytest.raises(activate_web.ActivationError, match="Timed out after 30s"):
        activate(rollout)
    activate_web.switch_web(
        LABEL, rollout.plist, rollout.preimage, app=None if restore else rollout.app,
        previous_process=(1234, "original start"),
    )
    assert [event for event in manager.events if event[0] == "bootstrap"] == [("bootstrap", 60.5)]
    assert (rollout.plist.read_bytes() == rollout.prior) == restore


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_only_descriptor_never_stops_the_job(rollout, monkeypatch, flag):
    rollout.original["ProgramArguments"].append(flag)
    for path in (rollout.plist, rollout.preimage):
        path.write_bytes(plistlib.dumps(rollout.original))
    manager = Manager(monkeypatch, rollout)
    with pytest.raises(activate_web.ActivationError, match="request help"):
        activate(rollout)
    assert manager.events == []
    assert rollout.probes == []
    assert rollout.plist.read_bytes() == rollout.preimage.read_bytes()
