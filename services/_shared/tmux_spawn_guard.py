"""Test-session guard: no test process may exec a tmux that can reach a live server.

Loaded as a pytest plugin by every Python test root (chat-stream-v2, agent-orch,
_shared, mic-server), so plain pytest, xdist workers, ``tools/run_gate.py`` tiers,
``scripts/gate_env.py`` targets and CI all arm it through conftest.

A ``sys.addaudithook`` hook sees every in-process spawn before exec
(``subprocess.Popen`` including asyncio, ``os.posix_spawn[p]``, ``os.exec*``,
``os.spawn*``, ``os.system``). A spawn that targets tmux is allowed only when
isolation is proven:

- the executable is an isolation wrapper registered by the fixture that wrote it
  (``register_wrapper``), byte-identical to what was registered; or
- argv names an explicit ``-L``/``-S`` socket that is not the default socket,
  not the ambient ``$TMUX`` socket, and did not exist in a live tmux socket
  directory when the session armed; or
- argv is exactly ``tmux -V`` (no server contact).

Anything else, including a system tmux by absolute path, a bare ``tmux`` that
PATH resolves past the wrapper, an unregistered script named tmux, or an
internal guard error, is refused before exec. A refusal raises
``TmuxIsolationError`` and is also recorded, so the current test phase errors
even when product code swallows the exception. Scope: in-process spawns only;
a child process that runs tmux itself is outside the hook.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sys
import types

import pytest

# One state object per process, even if this file is imported under two names
# (``tmux_spawn_guard`` and ``_shared.tmux_spawn_guard``).
_STATE = sys.modules.setdefault("_pentacle_tmux_spawn_guard_state", types.ModuleType("_pentacle_tmux_spawn_guard_state"))
if not hasattr(_STATE, "armed"):
    _STATE.armed = False
    _STATE.hook_installed = False
    _STATE.pid = None
    _STATE.wrappers = {}          # realpath -> sha256 of the registered bytes
    _STATE.real = set()           # realpaths of system tmux binaries
    _STATE.real_inodes = set()    # (st_dev, st_ino) of the same
    _STATE.live_dirs = set()      # realpaths of tmux socket directories that may hold live servers
    _STATE.protected = set()      # socket paths that existed (or are default/ambient) at arm time
    _STATE.unreadable_dirs = set()
    _STATE.refusals = []

# Captured at import: tests monkeypatch shutil.which and friends.
_realpath = os.path.realpath
_isfile = os.path.isfile
_access = os.access
_stat = os.stat
_get_exec_path = os.get_exec_path
_listdir = os.listdir

_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.exec", "os.spawn", "os.system"})
_EXEC_PREFIXES = frozenset({"env", "timeout", "gtimeout", "nice", "nohup", "stdbuf", "caffeinate", "time", "sudo", "command"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_TMUX_NAME = re.compile(r"(?:[\w.]+-)?tmux(?:-[\w.-]+)?")
_SHELL_TMUX = re.compile(r"(?<![\w.-])(\S*/)?tmux(?![\w.-])")
_SYSTEM_CANDIDATES = (
    "/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux", "/bin/tmux",
    "/opt/local/bin/tmux", "/run/current-system/sw/bin/tmux", "/nix/var/nix/profiles/default/bin/tmux",
)
_BINARY_MAGIC = (b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")
_OPTS_WITH_ARG = frozenset("cfLST")


class TmuxIsolationError(RuntimeError):
    """A test tried to exec tmux without proven isolation."""


def _sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def _is_binary(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(4) in _BINARY_MAGIC
    except OSError:
        return False


def _resolve(name: str, env, cwd) -> str | None:
    """Mirror subprocess/execvp lookup: a name with a slash is used as is, else the child PATH."""
    if os.sep in name:
        candidates = [name]
    else:
        candidates = [os.path.join(entry, name) for entry in _get_exec_path(env)]
    for candidate in candidates:
        if not os.path.isabs(candidate):
            candidate = os.path.join(os.fsdecode(cwd) if cwd else os.getcwd(), candidate)
        if _isfile(candidate) and _access(candidate, os.X_OK):
            return candidate
    return None


def _is_real_tmux(path: str) -> bool:
    real = _realpath(path)
    if real in _STATE.real:
        return True
    try:
        info = _stat(real)
    except OSError:
        return False
    if (info.st_dev, info.st_ino) in _STATE.real_inodes:
        return True
    return bool(_TMUX_NAME.fullmatch(os.path.basename(real))) and _is_binary(real)


def _looks_like_tmux(name: str) -> bool:
    return bool(_TMUX_NAME.fullmatch(os.path.basename(name)))


def _socket_args(argv: list[str]) -> list[tuple[str, str]]:
    """Global ``-L``/``-S`` options before the tmux command, getopt style."""
    found, index = [], 1
    while index < len(argv):
        arg = argv[index]
        if arg == "--" or not arg.startswith("-") or arg == "-":
            break
        position = 1
        while position < len(arg):
            flag = arg[position]
            if flag in _OPTS_WITH_ARG:
                value = arg[position + 1:]
                if not value:
                    index += 1
                    if index >= len(argv):
                        raise TmuxIsolationError(f"tmux option -{flag} has no value")
                    value = argv[index]
                if flag in "LS":
                    found.append((flag, value))
                break
            position += 1
        index += 1
    return found


def _socket_path(flag: str, value: str, env, cwd) -> str:
    if flag == "S":
        return _realpath(os.path.join(os.fsdecode(cwd) if cwd else os.getcwd(), value))
    if os.sep in value:
        raise TmuxIsolationError(f"tmux -L name {value!r} contains a path separator")
    source = os.environ if env is None else env
    base = source.get("TMUX_TMPDIR") or "/tmp"
    return _realpath(os.path.join(base, f"tmux-{os.getuid()}", value))


def _protected(path: str) -> bool:
    folder = os.path.dirname(path)
    return (path in _STATE.protected or folder in _STATE.unreadable_dirs
            or (folder in _STATE.live_dirs and os.path.basename(path) == "default"))


def _check_tmux(target: str, argv: list[str], env, cwd) -> None:
    real = _realpath(target)
    if real in _STATE.wrappers:
        if _is_real_tmux(real):
            raise TmuxIsolationError(f"registered wrapper {real} is a real tmux binary")
        if _sha256(real) != _STATE.wrappers[real]:
            raise TmuxIsolationError(f"isolation wrapper {real} changed after registration")
        return
    if argv[1:] == ["-V"]:
        return
    sockets = _socket_args(argv)
    if not sockets:
        kind = "system tmux" if _is_real_tmux(real) else "unregistered tmux executable"
        raise TmuxIsolationError(
            f"{kind} {real} without -L/-S would reach the default socket or $TMUX: {argv!r}")
    for flag, value in sockets:
        path = _socket_path(flag, value, env, cwd)
        if _protected(path):
            raise TmuxIsolationError(f"tmux -{flag} {value!r} targets a pre-existing or default socket {path}: {argv!r}")


def _check_shell(command: str, env, cwd) -> None:
    for match in _SHELL_TMUX.finditer(command):
        named = match.group(0)
        target = _resolve(named, env, cwd)
        if target is None:
            continue
        if _realpath(target) not in _STATE.wrappers:
            raise TmuxIsolationError(f"shell command runs tmux outside an isolation wrapper ({target}): {command!r}")


def check_spawn(executable, argv, env=None, cwd=None) -> None:
    """Raise TmuxIsolationError if this spawn could reach a non-test tmux server."""
    argv = [os.fsdecode(part) for part in (argv or [])]
    executable = os.fsdecode(executable) if executable is not None else (argv[0] if argv else "")
    if not argv:
        argv = [executable]
    target = _resolve(executable, env, cwd)
    if target is None:
        return  # nothing can be executed, so no server can be reached
    base = os.path.basename(target)
    if _looks_like_tmux(executable) or _looks_like_tmux(target) or _is_real_tmux(target):
        _check_tmux(target, argv, env, cwd)
        return
    if base in _SHELLS and "-c" in argv[1:]:
        position = argv.index("-c", 1)
        if position + 1 < len(argv):
            _check_shell(argv[position + 1], env, cwd)
        return
    if base in _EXEC_PREFIXES:
        for index, part in enumerate(argv[1:], start=1):
            inner = _resolve(part, env, cwd) if not part.startswith("-") and "=" not in part else None
            if inner and (_looks_like_tmux(part) or _is_real_tmux(inner)):
                _check_tmux(inner, argv[index:], env, cwd)
                return


def _refuse(error: TmuxIsolationError, *, forked: bool) -> None:
    _STATE.refusals.append(str(error))
    if forked:
        # A forked Python child (pty.spawn, os.fork + exec) must not resume the test run.
        os.write(2, f"tmux_spawn_guard: {error}\n".encode())
        os._exit(127)
    raise error


def _audit(event: str, args: tuple) -> None:
    if event not in _SPAWN_EVENTS or not _STATE.armed:
        return
    try:
        if event == "subprocess.Popen":
            executable, argv, cwd, env = args
            check_spawn(executable, [argv] if isinstance(argv, (str, bytes, os.PathLike)) else argv, env, cwd)
        elif event == "os.posix_spawn":
            path, argv, env = args
            check_spawn(path, argv, env)
        elif event == "os.exec":
            path, argv, env = args
            check_spawn(path, argv, env)
        elif event == "os.spawn":
            _mode, path, argv, env = args
            check_spawn(path, argv, env)
        else:
            check_spawn("/bin/sh", ["/bin/sh", "-c", os.fsdecode(args[0])])
    except TmuxIsolationError as error:
        _refuse(error, forked=os.getpid() != _STATE.pid)
    except Exception as error:  # fail closed: an unprovable spawn is refused
        _refuse(TmuxIsolationError(f"guard could not prove tmux isolation: {type(error).__name__}: {error}"),
                forked=os.getpid() != _STATE.pid)


def register_wrapper(path) -> str:
    """Record a test-written tmux wrapper that pins its own -L/-S socket."""
    real = _realpath(os.fspath(path))
    if _is_real_tmux(real):
        raise TmuxIsolationError(f"cannot register a real tmux binary as a wrapper: {real}")
    _STATE.wrappers[real] = _sha256(real)
    return real


def arm() -> None:
    """Install the hook (once per process) and snapshot the live tmux state it protects."""
    uid = os.getuid()
    real = set()
    for candidate in (_resolve("tmux", None, None), *_SYSTEM_CANDIDATES):
        if candidate and _isfile(candidate):
            real.add(_realpath(candidate))
    _STATE.real = real
    _STATE.real_inodes = {(info.st_dev, info.st_ino) for info in map(_stat, real)}
    dirs = {_realpath(f"/tmp/tmux-{uid}")}
    if os.environ.get("TMUX_TMPDIR"):
        dirs.add(_realpath(os.path.join(os.environ["TMUX_TMPDIR"], f"tmux-{uid}")))
    protected = set()
    ambient = os.environ.get("TMUX", "").split(",", 1)[0]
    if ambient:
        protected.add(_realpath(ambient))
        dirs.add(os.path.dirname(_realpath(ambient)))
    unreadable = set()
    for folder in dirs:
        protected.add(os.path.join(folder, "default"))
        try:
            protected.update(os.path.join(folder, entry) for entry in _listdir(folder))
        except FileNotFoundError:
            pass
        except OSError:
            unreadable.add(folder)
    _STATE.live_dirs, _STATE.protected, _STATE.unreadable_dirs = dirs, protected, unreadable
    _STATE.pid = os.getpid()
    if not _STATE.hook_installed:
        sys.addaudithook(_audit)
        _STATE.hook_installed = True
    _STATE.armed = True


@contextlib.contextmanager
def expected_refusals():
    """For the guard's own tests: collect (and clear) refusals a test provokes on purpose."""
    before = len(_STATE.refusals)
    seen: list[str] = []
    try:
        yield seen
    finally:
        seen.extend(_STATE.refusals[before:])
        del _STATE.refusals[before:]


def is_armed() -> bool:
    return bool(_STATE.armed and _STATE.hook_installed and _STATE.pid == os.getpid())


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config) -> None:
    arm()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    return (yield from _wrapped(item))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item):
    return (yield from _wrapped(item))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    return (yield from _wrapped(item))


def _wrapped(item):
    before = len(_STATE.refusals)
    try:
        return (yield)
    finally:
        if len(_STATE.refusals) > before:
            raise TmuxIsolationError("tmux spawn refused: " + "; ".join(_STATE.refusals[before:]))


def pytest_sessionfinish(session, exitstatus) -> None:
    if _STATE.refusals and session.exitstatus in (0, 5):
        session.exitstatus = 1
