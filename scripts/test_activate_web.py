import contextlib
import io
from pathlib import Path
import plistlib
import runpy
import subprocess
import sys
import time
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
        self.register_rejected = True
        self.rejected_pid = None
        self.replacement_pid = None
        self.replacement_start = None
        self.initial_pid = 1234
        self.initial_start = "original start"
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
            if self.rejected_pid is not None:
                return response(stdout=f"  pid = {self.rejected_pid}\n")
            if not self.stopped:
                return response(stdout=f"  pid = {self.initial_pid}\n" if self.initial_pid else "")
            if self.elapsed < self.label_until:
                return response(stdout=f"  pid = {self.replacement_pid or 1234}\n")
            return response(113, stderr="Could not find service")
        if command == "bootout":
            assert args[0].endswith("/" + LABEL)
            self.stopped = True
            self.rejected_pid = None
            return response()
        assert command == "bootstrap"
        assert Path(args[1]) == self.rollout.plist
        if self.elapsed < max(self.label_until, self.process_until):
            return response(5, stderr="Input/output error")
        if self.reject_candidate and self.rollout.plist.read_bytes() != self.rollout.prior:
            if self.register_rejected:
                self.rejected_pid = 2345
            return response(5, stderr="candidate descriptor rejected")
        return response()

    def process_start(self, pid, *, timeout=10):
        assert pid in (1234, 2345)
        self.events.append(("process", self.elapsed))
        if pid == 2345:
            return "candidate start" if self.rejected_pid == pid else None
        if self.stopped and self.replacement_start is not None:
            return self.replacement_start
        return self.initial_start if not self.stopped or self.elapsed < self.process_until else None


def activate(rollout):
    activate_web.switch_web(LABEL, rollout.plist, rollout.preimage, app=rollout.app)


@pytest.mark.parametrize("label_until,process_until", [(0.5, 1), (1, 0.5)], ids=["process-last", "label-last"])
def test_switch_waits_for_label_and_process_and_replaces_the_server_slot(
    rollout, monkeypatch, label_until, process_until,
):
    manager = Manager(monkeypatch, rollout)
    manager.label_until = label_until
    manager.process_until = process_until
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


def test_program_override_must_agree_with_the_probed_executable(rollout, monkeypatch):
    rollout.original["Program"] = "/different/node"
    for path in (rollout.plist, rollout.preimage):
        path.write_bytes(plistlib.dumps(rollout.original))
    manager = Manager(monkeypatch, rollout)
    with pytest.raises(activate_web.ActivationError, match="Expected a web LaunchAgent"):
        activate(rollout)
    assert manager.events == []
    assert not rollout.probes
    assert rollout.plist.read_bytes() == rollout.preimage.read_bytes()


@pytest.mark.parametrize(
    "code,stdout", [(1, "usage: node server"), (0, "unrelated output")],
    ids=["bad-exit", "missing-usage"],
)
def test_candidate_probe_requires_success_and_usage(rollout, monkeypatch, code, stdout):
    manager = Manager(monkeypatch, rollout)
    monkeypatch.setattr(
        activate_web.subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], code, stdout, ""),
    )
    with pytest.raises(activate_web.ActivationError, match="failed the server parser"):
        activate(rollout)
    assert manager.events == []
    assert rollout.plist.read_bytes() == rollout.prior


@pytest.mark.parametrize("exit_at", [30.5, 500], ids=["late", "persistent"])
def test_unload_timeout_preserves_preimage_without_bootstrap(rollout, monkeypatch, exit_at):
    manager = Manager(monkeypatch, rollout)
    manager.process_until = exit_at
    with pytest.raises(activate_web.ActivationError, match="Timed out after 30s.*PID 1234 started original start.*label absent"):
        activate(rollout)
    assert rollout.plist.read_bytes() == rollout.prior
    assert not any(command == "bootstrap" for command, _ in manager.events)
    assert manager.elapsed == 30


@pytest.mark.parametrize("change", ["label_pid", "process_start"])
def test_changed_process_identity_refuses_bootstrap(rollout, monkeypatch, change):
    manager = Manager(monkeypatch, rollout)
    if change == "label_pid":
        manager.replacement_pid = 9876
    else:
        manager.replacement_start = "different start"
    with pytest.raises(activate_web.ActivationError, match="changed (PID|process identity) during unload"):
        activate(rollout)
    assert rollout.plist.read_bytes() == rollout.prior
    assert not any(command == "bootstrap" for command, _ in manager.events)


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


def test_rollback_unload_timeout_reports_redacted_candidate_and_preimage_argv(rollout, monkeypatch):
    secret = "synthetic-login-keep-out-of-recovery-output"
    rollout.original["ProgramArguments"].extend(["--allow-login", secret])
    rollout.prior = plistlib.dumps(rollout.original, fmt=plistlib.FMT_BINARY)
    for path in (rollout.plist, rollout.preimage):
        path.write_bytes(rollout.prior)

    manager = Manager(monkeypatch, rollout)
    manager.reject_candidate = True

    def process_start(pid, **kwargs):
        if pid == 2345:
            return "candidate start"
        return manager.process_start(pid, **kwargs)

    monkeypatch.setattr(activate_web, "process_start", process_start)
    with pytest.raises(activate_web.ActivationError, match="Rollback could not bootstrap.*Timed out after 30s") as error:
        activate(rollout)
    message = str(error.value)
    redacted_options = ["--profile", "<redacted>", "--allow-login", "<redacted>"]
    candidate_args = ["/path/to/node", str(rollout.app / "server"), *redacted_options]
    preimage_args = ["/path/to/node", rollout.original["ProgramArguments"][1], *redacted_options]
    assert secret not in message
    assert f"Installed argv {candidate_args!r}" in message
    assert f"Staged argv {preimage_args!r}" in message
    assert rollout.plist.read_bytes() == rollout.preimage.read_bytes() == rollout.prior
    assert [command for command, _ in manager.events].count("bootstrap") == 1


def test_failed_bootstrap_without_a_registered_job_requires_manual_recovery(rollout, monkeypatch):
    manager = Manager(monkeypatch, rollout)
    manager.reject_candidate = True
    manager.register_rejected = False
    with pytest.raises(activate_web.ActivationError, match="bootstrap failed .*already absent.*manual inspection"):
        activate(rollout)
    assert rollout.plist.read_bytes() == rollout.prior
    assert [command for command, _ in manager.events].count("bootstrap") == 1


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
def test_fresh_invocation_requires_a_registered_live_process(rollout, monkeypatch, restore):
    manager = Manager(monkeypatch, rollout)
    manager.stopped = True
    manager.elapsed = manager.label_until
    with pytest.raises(activate_web.ActivationError, match="already absent.*manual inspection"):
        activate_web.switch_web(LABEL, rollout.plist, rollout.preimage, app=None if restore else rollout.app)
    assert [command for command, _ in manager.events] == ["print"]
    assert rollout.plist.read_bytes() == rollout.prior


@pytest.mark.parametrize("missing", ["initial_pid", "initial_start"])
def test_bootout_requires_a_verified_live_process_identity(rollout, monkeypatch, missing):
    manager = Manager(monkeypatch, rollout)
    setattr(manager, missing, None)
    with pytest.raises(activate_web.ActivationError, match="Cannot verify the live process"):
        activate(rollout)
    assert not any(command in ("bootout", "bootstrap") for command, _ in manager.events)
    assert rollout.plist.read_bytes() == rollout.prior


def test_cli_apply_restore_timeout_then_retry_never_bootstraps_beside_candidate(rollout, monkeypatch):
    # Each CLI run loads fresh globals, while launchd, its processes and the
    # plist files retain state. A failed bootstrap still counts as a dispatch.
    pid_before_apply, pid_before_restore = 101, 202
    start_before_apply = "Sun Dec  6 00:00:01 2026"
    start_before_restore = "Sun Dec  6 00:01:02 2026"
    alive = {pid_before_apply: start_before_apply}
    registered = pid_before_apply
    now = 0.0
    bootstrap = []
    observed_pids = []
    candidate = [rollout.original["ProgramArguments"][0], str(rollout.app / "server"),
                 *rollout.original["ProgramArguments"][2:]]

    def sleep(delay):
        nonlocal now
        now += delay

    def run(argv, **kwargs):
        nonlocal registered

        def finished(code=0, stdout="", stderr=""):
            return subprocess.CompletedProcess(argv, code, stdout, stderr)

        if argv == [*candidate, "--help"]:
            assert kwargs["cwd"] == str(rollout.app)
            return finished(stdout="usage: node server [fixture]")
        if argv[0] == "/bin/ps":
            pid = int(argv[2])
            observed_pids.append(pid)
            return finished(stdout=alive[pid] + "\n") if pid in alive else finished(1)
        assert argv[0] == "/bin/launchctl"
        action = argv[1]
        if action == "print":
            if registered is None:
                return finished(113, stderr="Could not find service")
            return finished(stdout=f"pid = {registered}\n")
        if action == "bootout":
            assert registered is not None
            if registered == pid_before_apply:
                del alive[registered]
            registered = None
            return finished()
        assert action == "bootstrap"
        args = plistlib.loads(rollout.plist.read_bytes())["ProgramArguments"]
        bootstrap.append((args, sorted(alive)))
        if alive:
            return finished(5, stderr="fixture refused concurrent bootstrap")
        assert args == candidate
        registered = pid_before_restore
        alive[registered] = start_before_restore
        return finished()

    def cli(*args):
        output = io.StringIO()
        script = Path(activate_web.__file__)
        with (
            monkeypatch.context() as patch,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            patch.setattr(sys, "argv", [str(script), "--label", LABEL, "--plist", str(rollout.plist),
                                       "--preimage", str(rollout.preimage), *args])
            patch.setattr(subprocess, "run", run)
            patch.setattr(time, "monotonic", lambda: now)
            patch.setattr(time, "sleep", sleep)
            try:
                runpy.run_path(str(script), run_name="__main__")
            except SystemExit as error:
                return error.code, output.getvalue()
        return 0, output.getvalue()

    assert cli("--app", str(rollout.app))[0] == 0
    assert bootstrap == [(candidate, [])] and registered == pid_before_restore
    code, message = cli("--restore")
    assert code == 1 and now == 30
    assert registered is None and alive == {pid_before_restore: start_before_restore}
    assert pid_before_restore in observed_pids
    assert rollout.plist.read_bytes() == rollout.prior == rollout.preimage.read_bytes()
    assert len(bootstrap) == 1
    code, _ = cli("--restore", "--previous-process", str(pid_before_apply), start_before_apply)
    assert code != 0 and len(bootstrap) == 1, f"retry dispatched bootstrap with candidate alive: {bootstrap[1:]}"
    assert f"PID {pid_before_restore} started {start_before_restore}" in message
    assert "Last observed label absent, process still running" in message
    assert str(rollout.app / "server") in message
    assert str(rollout.original["ProgramArguments"][1]) in message
    assert "/profile with spaces.js" not in message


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
