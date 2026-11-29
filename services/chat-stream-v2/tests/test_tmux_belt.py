"""The tmux socket belt (planner ruling T1): bare tmux stays off the live default server."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

import pytest

from _shared import pytest_conftest
from _shared import test_resource_ledger as ledger
from _shared import tmux_belt
from _shared.tmux_belt import TmuxBeltError, belt, belt_socket
from tmux_isolation import isolate_tmux

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DIR = Path(f"/tmp/tmux-{os.getuid()}")


def _default_socket_identity():
    """The live default socket's (st_dev, st_ino), or None when absent; other sockets there are not ours to judge."""
    try:
        info = os.lstat(DEFAULT_DIR / "default")
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def test_every_pytest_root_arms_a_private_belt():
    for conftest in ("services/_shared/tests", "services/agent-orch/tests", "services/chat-stream-v2/tests", "mic-server/test"):
        assert "_shared.tmux_belt" in (REPO_ROOT / conftest / "conftest.py").read_text(), conftest
    folder = belt()
    assert folder and os.path.basename(folder).startswith("ptg-")
    assert os.stat(folder).st_mode & 0o777 == 0o700
    assert os.environ["TMUX_TMPDIR"] == folder and "TMUX" not in os.environ
    assert tmux_belt.AMBIENT_TMUX_ENV in os.environ  # recorded before TMUX was dropped


def test_belt_keeps_the_self_preservation_guard_on_an_ambient_default_socket(monkeypatch):
    """A runner inside a default-socket seat still cannot self-authorize the live_daemon override."""
    assert belt() and "TMUX" not in os.environ
    monkeypatch.setenv(tmux_belt.AMBIENT_TMUX_ENV, f"{pytest_conftest.default_tmux_socket_path()},123,0")
    monkeypatch.setenv("PENTACLE_LIVE_DAEMON_ALLOW_OPERATOR_CHATS", "1")
    monkeypatch.delenv("PENTACLE_LIVE_DAEMON_STRICT_OPERATOR_GUARD", raising=False)
    monkeypatch.setattr(pytest_conftest, "non_fixture_chats_on_default_socket", lambda: ["claude-operator"])

    class Item:
        def iter_markers(self, name=None):
            return iter([name] if name == "live_daemon" else [])

    class Config:
        def getoption(self, name):
            return ""

    with pytest.raises(pytest.exit.Exception, match="itself running inside a tmux session"):
        pytest_conftest.refuse_live_daemon_if_non_fixture_chat_on_default_socket(Config(), [Item()])


def test_real_tmux_without_a_socket_flag_starts_and_kills_a_server_inside_the_belt(monkeypatch):
    tmux = shutil.which("tmux")
    assert tmux, "hosted CI provides tmux"
    tmux = os.path.realpath(tmux)
    # A belt of this test's own (xdist workers share the session belt's default server).
    folder = tempfile.mkdtemp(prefix="ptg-", dir="/tmp")
    monkeypatch.setattr(tmux_belt, "_belt", folder)
    monkeypatch.setenv("TMUX_TMPDIR", folder)
    env = dict(os.environ)
    assert env["TMUX_TMPDIR"] == belt() == folder and "TMUX" not in env  # never exec without the belt
    socket, name, before = Path(belt_socket()), f"belt-{uuid.uuid4().hex[:8]}", _default_socket_identity()
    try:
        subprocess.run([tmux, "-f", "/dev/null", "new-session", "-d", "-s", name, "sleep 60"],
                       env=env, check=True, capture_output=True, timeout=10)
        assert socket.is_socket() and socket.parent == Path(folder) / f"tmux-{os.getuid()}"
        assert subprocess.run([tmux, "has-session", "-t", name], env=env, capture_output=True, timeout=10).returncode == 0
        subprocess.run([tmux, "kill-server"], env=env, check=True, capture_output=True, timeout=10)
        assert subprocess.run([tmux, "has-session", "-t", name], env=env, capture_output=True, timeout=10).returncode != 0
    finally:
        subprocess.run([tmux, "-S", str(socket), "kill-server"], env=env, capture_output=True, timeout=10)
        shutil.rmtree(folder, ignore_errors=True)
    assert _default_socket_identity() == before  # absent stays absent; present keeps its device and inode


def test_unconfigure_kills_belt_servers_but_keeps_the_belt_dir(monkeypatch):
    """A process that outlives the session must not fall back to /tmp/tmux-<uid>/default."""
    folder = tempfile.mkdtemp(prefix="ptg-", dir="/tmp")
    sockets = Path(folder) / f"tmux-{os.getuid()}"
    sockets.mkdir(mode=0o700)
    (sockets / "default").touch()
    (sockets / "planted").symlink_to(DEFAULT_DIR / "default")
    calls = []
    fake = type("FakeSubprocess", (), {"SubprocessError": subprocess.SubprocessError,
                                       "run": staticmethod(lambda argv, **_: calls.append(argv))})
    monkeypatch.setattr(tmux_belt, "subprocess", fake)  # records instead of exec
    monkeypatch.setattr(tmux_belt, "_which", lambda name: "/fake/tmux")
    monkeypatch.setattr(tmux_belt, "_belt", folder)
    monkeypatch.setattr(tmux_belt, "_owner", True)
    monkeypatch.setattr(tmux_belt, "_pid", os.getpid())
    try:
        tmux_belt.pytest_unconfigure(None)
        assert calls == [["/fake/tmux", "-S", str(sockets / "default"), "kill-server"]]  # the symlink is skipped
        assert os.path.isdir(folder) and os.stat(folder).st_mode & 0o777 == 0o700
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def binary_named_tmux(tmp_path):
    """A real executable binary named tmux (a copy of echo): harmless if the check ever let it run."""
    folder = tmp_path / "bin"
    folder.mkdir()
    binary = folder / "tmux"
    shutil.copyfile("/bin/echo", binary)
    binary.chmod(0o755)
    return binary


@pytest.mark.parametrize("change", [{"TMUX": "/tmp/tmux-0/default,1,0"}, {"TMUX_TMPDIR": None}, {"TMUX_TMPDIR": "/tmp"}])
def test_check_refuses_a_bare_tmux_exec_with_tmux_set_or_without_the_belt(binary_named_tmux, change):
    env = {key: value for key, value in {**os.environ, **change}.items() if value is not None}
    for argv in ([str(binary_named_tmux), "kill-server"], ["tmux", "kill-server"]):
        with pytest.raises(TmuxBeltError):
            subprocess.run(argv, env={**env, "PATH": str(binary_named_tmux.parent)}, capture_output=True, timeout=5)


def test_check_allows_tmux_under_the_belt_or_with_a_socket_flag(binary_named_tmux, tmp_path):
    under_belt = subprocess.run([str(binary_named_tmux), "ls"], capture_output=True, text=True, timeout=5)
    flagged = subprocess.run([str(binary_named_tmux), "-L", "owned", "ls"], env={"PATH": os.defpath},
                             capture_output=True, text=True, timeout=5)
    script = tmp_path / "tmux"
    script.write_text("#!/bin/sh\necho wrapper\n")
    script.chmod(0o755)
    wrapper = subprocess.run([str(script)], env={"PATH": os.defpath}, capture_output=True, text=True, timeout=5)
    # Returning without TmuxBeltError is the allow proof. macOS 27 kills a copied system
    # binary at launch (SIGKILL, no output), so compare output only where the copy ran.
    for reply, expected in ((under_belt, "ls\n"), (flagged, "-L owned ls\n")):
        if reply.returncode == 0:
            assert reply.stdout == expected
    assert wrapper.stdout == "wrapper\n"


def test_env_builders_carry_the_belt(tmp_path, monkeypatch):
    from tests.soak.harness import TmuxNamespace
    from tests.soak.restart_matrix import RestartDaemon
    # The contract tier's daemon env is built from scratch and handed to TmuxNamespace.
    namespace = TmuxNamespace(tmp_path, env={"PATH": os.defpath, "TMUX": "/tmp/tmux-0/default,1,0"})
    try:
        daemon = RestartDaemon(tmp_path, namespace, namespace.wrapper)
        daemon.extra_env["TMUX_TMPDIR"] = "/tmp"
        for env in (namespace.child_env(), daemon.env()):
            assert env["TMUX_TMPDIR"] == belt() and "TMUX" not in env
    finally:
        namespace.kill_server()
    wrapper, socket = isolate_tmux(tmp_path, monkeypatch)
    assert "TMUX_TMPDIR" not in Path(wrapper).read_text() and os.environ["TMUX_TMPDIR"] == belt()
    assert socket.parent == Path(belt()) / f"tmux-{os.getuid()}"


def test_resource_ledger_never_names_the_default_socket(monkeypatch):
    calls = []
    monkeypatch.setattr(ledger, "_run", lambda cmd, **_: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "s\n", ""))
    assert ledger._list_local_tmux_sessions() == {"s"}
    assert calls[0][1:3] == ["-S", belt_socket()] and not any(str(DEFAULT_DIR) in part for part in calls[0])
    monkeypatch.setattr(tmux_belt, "_belt", None)  # unarmed: nothing is listed, not the live server
    assert ledger._list_local_tmux_sessions() == set() and len(calls) == 1
