"""Test-session tmux socket belt (planner ruling T1). Test infrastructure only.

Loaded as a pytest plugin by every Python test root. Before collection it points
``TMUX_TMPDIR`` at a session-private 0700 directory and drops ``TMUX``, so a tmux
run without ``-L``/``-S`` by this process, or by any child that inherits the
environment, lands on a private server and never on the live default one.
Helpers that build a child environment from scratch call ``carry_belt``.

It also holds the test rule's first refusal: on a host whose live daemon runs from a checkout
named in ``.config/pentacle-stream/runtime-checkout`` under the account's passwd home (gate wrappers replace ``$HOME``), a session
rooted in that checkout, run with its venv, or given no test path without a window stops before collection. No file
(hosted CI, a laptop clone) means no refusal; a file that names no absolute path refuses every session.

One check stays: a direct in-process exec of a tmux binary with no ``-L``/``-S``
whose environment has ``TMUX`` set or lacks the belt is refused before exec.

Residual: an in-process spawn that passes its own environment without the belt
and reaches tmux through a shell is not seen.
"""
from __future__ import annotations

import contextlib
import os
import pwd
import shutil
import subprocess
import sys
import tempfile

import pytest

_BELT_ENV = "PENTACLE_TMUX_BELT"
# The TMUX the session started with, kept for guards that must know the runner's own socket.
AMBIENT_TMUX_ENV = "PENTACLE_TMUX_BELT_AMBIENT_TMUX"
_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn"})
_which = shutil.which  # captured: tests monkeypatch shutil.which
_belt: str | None = None
_owner = False  # this process made the belt and stops its servers
_pid: int | None = None
_hooked = False
RUNTIME_CHECKOUT_CONFIG = os.path.join(".config", "pentacle-stream", "runtime-checkout")
ACCOUNT_HOME_ENV = "PENTACLE_TEST_ACCOUNT_HOME"  # test-only stand-in for the passwd home; closed gate envs never carry it


class TmuxBeltError(RuntimeError):
    """A bare direct tmux exec would leave the belt."""


def belt() -> str | None:
    """This session's TMUX_TMPDIR; None while the belt is unarmed."""
    return _belt


def belt_socket() -> str | None:
    """The default server under the belt, where an inheriting child's bare tmux lands."""
    return os.path.join(_belt, f"tmux-{os.getuid()}", "default") if _belt else None


def carry_belt(env: dict) -> dict:
    """Give a child env built from scratch the belt (and no TMUX); returns env."""
    if _belt:
        env["TMUX_TMPDIR"] = _belt
        env.pop("TMUX", None)
    return env


def runtime_checkout() -> str | None:
    """The live daemon's checkout: the config's first line that is not blank or a comment. No file: None; no absolute path: ValueError."""
    path = os.path.join(os.environ.get(ACCOUNT_HOME_ENV) or pwd.getpwuid(os.getuid()).pw_dir, RUNTIME_CHECKOUT_CONFIG)
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            line = next((text for text in map(str.strip, handle) if text and not text.startswith("#")), "")
    except FileNotFoundError:
        return None
    if not os.path.isabs(line):
        raise ValueError(f"pentacle test rule: {path} must name the runtime checkout as an absolute path")
    return os.path.realpath(line)


def _is_tmux_binary(path: str) -> bool:
    real = os.path.realpath(path)
    if os.path.basename(real) != "tmux":
        return False
    try:
        with open(real, "rb") as handle:
            return handle.read(2) != b"#!"  # a test-written wrapper script is not the binary
    except OSError:
        return False


def check_exec(executable, argv, env) -> None:
    """Raise TmuxBeltError for a bare tmux binary exec outside the belt."""
    argv = [os.fsdecode(part) for part in argv or ()]
    if not _belt or any(part.startswith(("-L", "-S")) for part in argv[1:]):
        return
    env = os.environ if env is None else env
    name = os.fsdecode(executable if executable is not None else argv[0] if argv else "")
    target = name if os.sep in name else _which(name, path=os.pathsep.join(os.get_exec_path(env)))
    if not target or not _is_tmux_binary(target):
        return
    values = {os.fsdecode(key): os.fsdecode(value) for key, value in env.items()}
    if values.get("TMUX") or values.get("TMUX_TMPDIR") != _belt:
        raise TmuxBeltError(f"tmux without -L/-S outside the belt {_belt} (TMUX set or TMUX_TMPDIR differs): {argv!r}")


def _audit(event: str, args: tuple) -> None:
    if event not in _SPAWN_EVENTS or not _belt:
        return
    executable, argv, env = (args[0], args[1], args[3]) if event == "subprocess.Popen" else args[-3:]
    try:
        check_exec(executable, argv, env)
    except TmuxBeltError as error:
        if os.getpid() != _pid:  # a forked Python child must not resume the test run
            os.write(2, f"tmux_belt: {error}\n".encode())
            os._exit(127)
        raise


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config) -> None:
    global _belt, _owner, _pid, _hooked
    try:
        runtime = runtime_checkout()
    except (OSError, ValueError) as error:  # an unreadable config refuses, naming the file
        raise pytest.UsageError(str(error)) from None
    if runtime and not os.environ.get("PENTACLE_GATE_WINDOW") and config.args_source != pytest.Config.ArgsSource.ARGS:
        raise pytest.UsageError("pentacle test rule: on a live-daemon host a pytest with no test path is the whole tier; name the tests, or run the tier on hosted CI or a peer")
    if runtime and any(os.path.commonpath([runtime, os.path.realpath(path)]) == runtime for path in (config.rootpath, sys.prefix)):
        raise pytest.UsageError(f"pentacle test rule: never test from the runtime checkout {runtime} or with its venv; use your own clone and the shared test venv")
    inherited = os.environ.get(_BELT_ENV)
    if inherited and os.environ.get("TMUX_TMPDIR") == inherited and os.path.isdir(inherited):
        _belt, _owner = inherited, False  # an xdist worker or inner pytest shares its parent's belt
    else:
        # Short (sun_path holds 104 bytes) and private: mkdtemp creates it 0700.
        _belt, _owner = tempfile.mkdtemp(prefix="ptg-", dir="/tmp"), True
    os.environ[_BELT_ENV] = os.environ["TMUX_TMPDIR"] = _belt
    # Recorded in the env, so xdist workers and inner sessions (which see no TMUX) keep it.
    os.environ[AMBIENT_TMUX_ENV] = os.environ.pop("TMUX", "") or os.environ.get(AMBIENT_TMUX_ENV, "")
    _pid = os.getpid()
    # A gate this session starts is a test of the gate, not a heavy-tier run (the test rule's second refusal).
    os.environ.setdefault("PENTACLE_GATE_WINDOW", "pytest session")
    if not _hooked:
        sys.addaudithook(_audit)
        _hooked = True


def pytest_unconfigure(config) -> None:
    """Stop any server a child started on the belt; keep the dir.

    A process that outlives the session still has TMUX_TMPDIR naming the belt. Removing it
    would make tmux fall back to /tmp/tmux-<uid>/default, the live server.
    """
    global _belt
    folder, owned = belt(), _owner and _pid == os.getpid()
    _belt = None
    if not folder or not owned:
        return
    tmux, sockets = _which("tmux"), os.path.join(folder, f"tmux-{os.getuid()}")
    for entry in sorted(os.listdir(sockets)) if os.path.isdir(sockets) else ():
        path = os.path.join(sockets, entry)
        if tmux and not os.path.islink(path):
            with contextlib.suppress(subprocess.SubprocessError, OSError):
                subprocess.run([tmux, "-S", path, "kill-server"], capture_output=True, timeout=5, check=False)
