"""The shared launchd stop gate orders web apply and rollback."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from subprocess import CompletedProcess
from threading import Thread
from urllib.request import urlopen

import pytest

from deploy import release_launchd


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
