"""The shared launchd stop gate orders web apply and rollback."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import importlib.util
import itertools
from pathlib import Path
from subprocess import CompletedProcess
import sys
from threading import Thread
from urllib.request import urlopen

import pytest

from deploy import release_launchd

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def test_web_apply_and_restore_wait_for_disappearance(monkeypatch):
    label = "gui/501/com.pentacle.web"
    state = {"loaded": "prior", "polls": 0, "calls": []}

    class Web(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(state["loaded"].encode())

        def log_message(self, *_):
            pass

    def launchctl(args, **kwargs):
        command = args[1]
        state["calls"].append(command)
        if command == "bootout":
            state["polls"] = 2
        elif command == "bootstrap":
            assert not state["loaded"] and state["polls"] == 0
            state["loaded"] = args[3]
        elif state["polls"]:
            state["polls"] -= 1
            if state["polls"] == 0:
                state["loaded"] = ""
        if command == "print" and not state["loaded"]:
            return CompletedProcess(args, 113, "", 'Could not find service "com.pentacle.web" in domain')
        return CompletedProcess(args, 0, "state = running", "")

    monkeypatch.setattr(release_launchd.subprocess, "run", launchctl)
    monkeypatch.setattr(release_launchd, "sleep", lambda _: None)
    with HTTPServer(("127.0.0.1", 0), Web) as server:
        web = Thread(target=server.serve_forever, daemon=True)
        web.start()
        try:
            for version in ("candidate", "prior"):
                release_launchd.stop(label)
                launchctl(("launchctl", "bootstrap", "gui/501", version))
                with closing(urlopen(f"http://127.0.0.1:{server.server_port}", timeout=2)) as response:
                    assert response.read() == version.encode()
        finally:
            server.shutdown()
            web.join(timeout=2)
    assert state["calls"] == ["print", "bootout", "print", "print", "bootstrap"] * 2


def test_unknown_launchd_result_never_claims_absence(monkeypatch):
    def launchctl(args, **kwargs):
        assert args[1] == "print"
        return CompletedProcess(args, 113, "", "Could not find domain for gui/501")

    monkeypatch.setattr(release_launchd.subprocess, "run", launchctl)
    with pytest.raises(release_launchd.RestartError, match="indeterminate launchd status"):
        release_launchd.stop("gui/501/com.pentacle.web")


def test_web_label_that_never_disappears_fails_at_bound(monkeypatch):
    calls = []
    now = 0

    def launchctl(args, **kwargs):
        calls.append(args[1])
        return CompletedProcess(args, 0, "state = running", "")

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(release_launchd.subprocess, "run", launchctl)
    monkeypatch.setattr(release_launchd, "monotonic", lambda: now)
    monkeypatch.setattr(release_launchd, "sleep", sleep)
    with pytest.raises(release_launchd.RestartError, match="still loaded"):
        release_launchd.stop("gui/501/com.pentacle.web")
    assert now == 15
    assert calls == ["print", "bootout"] + ["print"] * 60


def _installer(name):
    spec = importlib.util.spec_from_file_location(name, DEPLOY / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _SlowLaunchd:
    """One loaded job whose label, then process, linger after bootout."""

    def __init__(self, unloads):
        self.unloads, self.label_polls, self.alive_polls = unloads, None, 2
        self.loaded, self.alive, self.started = True, True, False

    def run(self, argv, **_):
        argv = list(argv)
        if argv[0] == "ps":
            if not self.loaded and self.alive:
                self.alive_polls -= 1
                self.alive = self.alive_polls >= 0
            return CompletedProcess(argv, 0 if self.alive else 1, "", "")
        verb = argv[1]
        if verb == "bootout" and self.unloads:
            self.label_polls = 3
        if verb == "bootstrap":
            if self.loaded or self.alive:
                return CompletedProcess(argv, 5, "", "Bootstrap failed: 5: Input/output error")
            self.started = True
        if verb == "print":
            if self.label_polls is not None:
                self.label_polls -= 1
                self.loaded = self.label_polls > 0
            if not self.loaded:
                unit = argv[2].rsplit("/", 1)[-1]
                return CompletedProcess(argv, 113, "", f'Could not find service "{unit}" in domain for user gui')
            return CompletedProcess(argv, 0, "\tpid = 4242\n", "")
        return CompletedProcess(argv, 0, "", "")


def _restart_daemon(home, monkeypatch):
    installer = _installer("install_daemon_service")
    monkeypatch.setattr(installer, "_systemd", lambda: False)
    plist = installer.unit_dir(home) / f"{installer.LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(b"unit")
    installer.enable(home)


def _restart_usage_collector(home, monkeypatch):
    installer = _installer("install_usage_collector")
    monkeypatch.setattr(installer, "_systemd", lambda: False)
    installer.enable(installer.Params("host", home, home, home, home, home, home, home))


def _restart_desk_heartbeat(home, _):
    installer = _installer("install_desk_heartbeat")
    plist = home / "heartbeat.plist"
    plist.write_bytes(b"old")
    installer.switch_job(plist, b"new")


def _restart_orphan_reaper(home, monkeypatch):
    installer = _installer("install_orphan_reaper")
    monkeypatch.setattr(Path, "home", lambda: home)
    installer.main(["--release-checkout", str(home)])


INSTALLER_RESTARTS = [_restart_daemon, _restart_usage_collector, _restart_desk_heartbeat, _restart_orphan_reaper]


@pytest.fixture
def launchd(monkeypatch):
    # The installers import the stop as a sibling module, so fake its clock there.
    monkeypatch.syspath_prepend(str(DEPLOY))
    stop_module = importlib.import_module("release_launchd")
    ticks = itertools.count()
    monkeypatch.setattr(stop_module, "monotonic", lambda: next(ticks) * 0.5)
    monkeypatch.setattr(stop_module, "sleep", lambda _: None)

    def install(*, unloads=True):
        fake = _SlowLaunchd(unloads)
        monkeypatch.setattr(release_launchd.subprocess, "run", fake.run)
        return fake
    return install


@pytest.mark.parametrize("restart", INSTALLER_RESTARTS)
def test_installer_starts_only_after_the_old_job_and_process_are_gone(restart, launchd, tmp_path, monkeypatch):
    fake = launchd()
    restart(tmp_path, monkeypatch)
    assert fake.started and not fake.loaded and not fake.alive


@pytest.mark.parametrize("restart", INSTALLER_RESTARTS)
def test_installer_does_not_start_when_the_old_job_stays(restart, launchd, tmp_path, monkeypatch):
    fake = launchd(unloads=False)
    verbs = []
    run = fake.run
    fake.run = lambda argv, **kwargs: verbs.append(list(argv)[1]) or run(argv, **kwargs)
    monkeypatch.setattr(release_launchd.subprocess, "run", fake.run)
    with pytest.raises((Exception, SystemExit), match="still loaded"):
        restart(tmp_path, monkeypatch)
    assert "bootstrap" not in verbs


def test_heartbeat_installer_does_not_treat_an_unknown_state_as_absent(launchd, tmp_path, monkeypatch):
    fake = launchd()
    verbs = []

    def unknown(argv, **kwargs):
        verbs.append(list(argv)[1])
        if list(argv)[1] == "print":
            return CompletedProcess(argv, 5, "", "Input/output error")
        return fake.run(argv, **kwargs)

    monkeypatch.setattr(release_launchd.subprocess, "run", unknown)
    with pytest.raises(RuntimeError, match="was not started: indeterminate launchd status"):
        _restart_desk_heartbeat(tmp_path, monkeypatch)
    assert "bootstrap" not in verbs
    assert (tmp_path / "heartbeat.plist").read_bytes() == b"old"


@pytest.mark.parametrize("restart", INSTALLER_RESTARTS)
def test_installer_names_a_process_that_outlives_its_job(restart, launchd, tmp_path, monkeypatch):
    fake = launchd()
    fake.alive_polls = 10**9
    with pytest.raises((Exception, SystemExit), match="PID 4242 still running after bootout; end it before running this again"):
        restart(tmp_path, monkeypatch)
    assert not fake.started
