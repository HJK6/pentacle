"""Test-session guard: no test process may exec a tmux that can reach a live server.

Test infrastructure only: product code must never import this module (it
imports pytest and installs a process-wide audit hook).

Loaded as a pytest plugin by every Python test root (chat-stream-v2, agent-orch,
_shared, mic-server), so plain pytest, xdist workers, ``tools/run_gate.py`` tiers,
``scripts/gate_env.py`` targets and CI all arm it through conftest.

Two layers:

1. A ``sys.addaudithook`` hook sees every in-process spawn before exec
   (``subprocess.Popen`` including asyncio, ``os.posix_spawn[p]``, ``os.exec*``,
   ``os.system``). A tmux spawn is allowed only when isolation is proven:

   - every explicit ``-L``/``-S`` socket in argv is test-owned: not ``-L default``,
     not a live directory's ``default``, not the ambient ``$TMUX`` socket, and not
     a socket that already existed in a live tmux socket directory when the
     session armed; and
   - the executable is an isolation wrapper registered by the fixture that wrote
     it (``register_wrapper``, byte-identical to what was registered), or argv
     carries at least one such explicit socket, or argv is exactly ``tmux -V``.

   Shell strings (``sh -c``, ``bash -ec``, ``os.system``, any argv element that
   is itself a command line) are tokenized; each tmux word in them must resolve
   to a registered wrapper and pass the socket check. A login shell (which
   rebuilds PATH) running any tmux word, a ``PATH=`` assignment beside a tmux
   word, an unparsable string, a tmux word that cannot be resolved, and an
   internal guard error are all refused (fail closed). ``env`` is followed with
   the environment it would build, exec prefixes (``timeout``, ``nice``,
   ``script``, ``arch``, ``xargs``, ``setsid``...) are followed to the command they
   run, and interpreter ``-c``/``-e`` code that names tmux is refused. Other
   programs' arguments (``--tmux-bin <path>``) are data for a child process.

2. A belt for what the hook cannot see (child processes): ``arm()`` points
   ``TMUX_TMPDIR`` at a session-private ``/tmp/ptg-*`` directory and drops
   ``TMUX``, so any inheriting child that runs tmux without ``-L``/``-S`` lands on
   a dead private socket instead of the live default server.

A refusal raises ``TmuxIsolationError`` and is recorded; the test phase then
fails (also under non-strict xfail, and from a forked child through a session
log), and xdist workers report refusals to the controller's exit status.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shlex
import shutil
import sys
import tempfile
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
    _STATE.belt = None            # session-private TMUX_TMPDIR
    _STATE.log = None             # refusals written by forked children
    _STATE.worker_refusals = 0

# Captured at import: tests monkeypatch shutil.which and friends.
_realpath = os.path.realpath
_isfile = os.path.isfile
_access = os.access
_stat = os.stat
_get_exec_path = os.get_exec_path
_listdir = os.listdir

_ORIGINAL_TMPDIR_ENV = "PENTACLE_TMUX_GUARD_ORIGINAL_TMUX_TMPDIR"
_ORIGINAL_TMUX_ENV = "PENTACLE_TMUX_GUARD_ORIGINAL_TMUX"
_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.exec", "os.spawn", "os.system"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"})
_EXEC_PREFIXES = frozenset({"timeout", "gtimeout", "nice", "nohup", "stdbuf", "caffeinate", "time", "sudo", "doas",
                            "command", "exec", "builtin", "script", "arch", "xargs", "setsid", "flock", "ionice",
                            "chrt", "taskset", "unbuffer", "watch"})
_INTERPRETER = re.compile(r"(?:python[\d.]*|pypy[\d.]*|perl[\d.]*|ruby[\d.]*|node|osascript)", re.I)
# Interpreter code: a bare ``tmux`` word, or a path ending in /tmux in any case (APFS).
_CODE_TMUX = re.compile(r"(?<![\w.-])tmux(?![\w-])|/(?i:tmux)(?![\w-])")
_TMUX_NAME = re.compile(r"(?:[\w.]+-)?tmux(?:-[\w.-]+)?", re.I)
_TMUX_TEXT = re.compile("tmux", re.I)
_SEPARATOR = re.compile(r"[;&|()<>]+")
_SYSTEM_CANDIDATES = (
    "/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux", "/bin/tmux",
    "/opt/local/bin/tmux", "/run/current-system/sw/bin/tmux", "/nix/var/nix/profiles/default/bin/tmux",
)
_BINARY_MAGIC = (b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")
_OPTS_WITH_ARG = frozenset("cfLST")
_MAX_DEPTH = 8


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


def _cwd(cwd) -> str:
    return os.fsdecode(cwd) if cwd else os.getcwd()


def _resolve(name: str, env, cwd) -> str | None:
    """Mirror subprocess/execvp lookup: a name with a slash is used as is, else the child PATH."""
    if not name:
        return None
    if os.sep in name:
        candidates = [name]
    else:
        candidates = [os.path.join(entry, name) for entry in _get_exec_path(env)]
    for candidate in candidates:
        if not os.path.isabs(candidate):
            candidate = os.path.join(_cwd(cwd), candidate)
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


def _is_tmux(name: str, target: str) -> bool:
    return _looks_like_tmux(name) or _looks_like_tmux(target) or _is_real_tmux(target)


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


def _socket_paths(flag: str, value: str, env, cwd, *, wrapper: bool) -> set[str]:
    if flag == "S":
        return {_realpath(os.path.join(_cwd(cwd), value))}
    if os.sep in value or not value:
        raise TmuxIsolationError(f"tmux -L name {value!r} is not a plain socket name")
    if value == "default":
        raise TmuxIsolationError("tmux -L default names the default server")
    source = os.environ if env is None else env
    bases = {source.get("TMUX_TMPDIR") or "/tmp"}
    if wrapper:
        bases.add("/tmp")  # a wrapper may unset TMUX_TMPDIR before exec
    return {_realpath(os.path.join(base, f"tmux-{os.getuid()}", value)) for base in bases}


def _protected(path: str) -> bool:
    folder = os.path.dirname(path)
    return (path in _STATE.protected or folder in _STATE.unreadable_dirs
            or (folder in _STATE.live_dirs and os.path.basename(path) == "default"))


def _check_tmux(target: str, argv: list[str], env, cwd) -> None:
    real = _realpath(target)
    wrapper = real in _STATE.wrappers
    if wrapper:
        if _is_real_tmux(real):
            raise TmuxIsolationError(f"registered wrapper {real} is a real tmux binary")
        if _sha256(real) != _STATE.wrappers[real]:
            raise TmuxIsolationError(f"isolation wrapper {real} changed after registration")
    sockets = _socket_args(argv)
    for flag, value in sockets:
        for path in _socket_paths(flag, value, env, cwd, wrapper=wrapper):
            if _protected(path):
                raise TmuxIsolationError(
                    f"tmux -{flag} {value!r} targets a pre-existing or default socket {path}: {argv!r}")
    if wrapper or sockets or argv[1:] == ["-V"]:
        return
    kind = "system tmux" if _is_real_tmux(real) else "unregistered tmux executable"
    raise TmuxIsolationError(f"{kind} {real} without -L/-S would reach the default socket or $TMUX: {argv!r}")


def _tmux_word(token: str) -> bool:
    return _looks_like_tmux(token) or (bool(re.search(r"[$`]", token)) and bool(_TMUX_TEXT.search(token)))


def _check_shell(command: str, env, cwd, *, login: bool = False, depth: int = 0) -> None:
    if not _TMUX_TEXT.search(command):
        return
    if login:
        raise TmuxIsolationError(f"login shell rebuilds PATH, so its tmux cannot be proven isolated: {command!r}")
    if depth > _MAX_DEPTH:
        raise TmuxIsolationError(f"shell string nested too deep: {command!r}")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as error:
        raise TmuxIsolationError(f"cannot parse shell string mentioning tmux ({error}): {command!r}") from None
    words = [token for token in tokens if not _SEPARATOR.fullmatch(token)]
    if any("PATH=" in token for token in words) and any(_tmux_word(token) for token in words):
        raise TmuxIsolationError(f"shell string reassigns PATH next to tmux: {command!r}")
    for index, token in enumerate(tokens):
        if _SEPARATOR.fullmatch(token):
            continue
        if any(space in token for space in " \t\n") and _TMUX_TEXT.search(token):
            _check_shell(token, env, cwd, depth=depth + 1)
            continue
        if not _tmux_word(token):
            continue
        target = _resolve(token, env, cwd)
        if target is None or _realpath(target) not in _STATE.wrappers:
            raise TmuxIsolationError(
                f"shell string runs {token!r} outside a registered isolation wrapper ({target}): {command!r}")
        end = next((i for i in range(index + 1, len(tokens)) if _SEPARATOR.fullmatch(tokens[i])), len(tokens))
        _check_tmux(target, [token, *tokens[index + 1:end]], env, cwd)


def _check_shell_argv(argv: list[str], env, cwd) -> None:
    login = command_mode = False
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg in ("--", "-"):
            index += 1
            break
        if arg == "--login":
            login = True
        elif arg.startswith("--"):
            pass
        elif arg[:1] in ("-", "+") and len(arg) > 1:
            cluster = arg[1:]
            login = login or "l" in cluster
            command_mode = command_mode or "c" in cluster
            if any(flag in cluster for flag in "oO"):
                index += 1  # -o/-O take a value
        else:
            break
        index += 1
    if command_mode:
        if index < len(argv):
            _check_shell(argv[index], env, cwd, login=login)
        return
    if login and any(_TMUX_TEXT.search(arg) for arg in argv[index:]):
        raise TmuxIsolationError(f"login shell runs a script that mentions tmux: {argv!r}")


def _check_env(argv: list[str], env, cwd, depth: int) -> None:
    child = dict(os.environ if env is None else env)
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg in ("-i", "-", "--ignore-environment"):
            child = {}
        elif arg in ("-u", "--unset") and index + 1 < len(argv):
            index += 1
            child.pop(argv[index], None)
        elif arg.startswith("-u") and len(arg) > 2:
            child.pop(arg[2:], None)
        elif arg.startswith("--unset="):
            child.pop(arg.split("=", 1)[1], None)
        elif arg in ("-P", "-C", "--chdir") and index + 1 < len(argv):
            index += 1
            if arg == "-P":
                child["PATH"] = argv[index]
            else:
                cwd = os.path.join(_cwd(cwd), argv[index])
        elif arg in ("-0", "-v", "--null", "--debug"):
            pass
        elif arg == "--":
            index += 1
            break
        elif arg.startswith("-"):
            if any(_TMUX_TEXT.search(part) for part in argv[index:]):
                raise TmuxIsolationError(f"env option {arg!r} cannot be proven safe next to tmux: {argv!r}")
            return
        elif "=" in arg:
            name, value = arg.split("=", 1)
            child[name] = value
        else:
            break
        index += 1
    if index < len(argv):
        check_spawn(argv[index], argv[index:], child, cwd, depth=depth + 1)


def check_spawn(executable, argv, env=None, cwd=None, *, lookup_env=None, depth: int = 0) -> None:
    """Raise TmuxIsolationError if this spawn could reach a non-test tmux server.

    ``env`` is the child's environment; ``lookup_env`` (default ``env``) is the
    environment whose PATH finds the executable (``posix_spawnp`` uses the parent's).
    """
    if depth > _MAX_DEPTH:
        raise TmuxIsolationError(f"spawn wrappers nested too deep: {argv!r}")
    argv = [os.fsdecode(part) for part in (argv or [])]
    executable = os.fsdecode(executable) if executable is not None else (argv[0] if argv else "")
    if not argv:
        argv = [executable]
    target = _resolve(executable, env if lookup_env is None else lookup_env, cwd)
    if target is None:
        return  # nothing can be executed, so no server can be reached
    base = os.path.basename(target).lower()
    if _is_tmux(executable, target):
        _check_tmux(target, argv, env, cwd)
        return
    if base in _SHELLS:
        _check_shell_argv(argv, env, cwd)
        return
    if base == "env":
        _check_env(argv, env, cwd, depth)
        return
    if base in _EXEC_PREFIXES:
        # The wrapped command runs: follow it (and any command line handed to it).
        for index, part in enumerate(argv[1:], start=1):
            if any(space in part for space in " \t\n;&|") and _TMUX_TEXT.search(part):
                _check_shell(part, env, cwd)
                continue
            if part.startswith("-") or "=" in part:
                continue
            inner = _resolve(part, env, cwd)
            if inner is not None and (_is_tmux(part, inner) or os.path.basename(inner).lower() in _SHELLS
                                      or os.path.basename(inner).lower() in _EXEC_PREFIXES | {"env"}):
                check_spawn(part, argv[index:], env, cwd, depth=depth + 1)
                return
        return
    if _INTERPRETER.fullmatch(base):
        for index, part in enumerate(argv[1:-1], start=1):
            if part in ("-c", "-e") and _CODE_TMUX.search(argv[index + 1]):
                raise TmuxIsolationError(f"interpreter code runs tmux, which cannot be proven isolated: {argv!r}")
    # Any other program's arguments are data for the child (``--tmux-bin <path>``); the belt covers the child.


def _refusal_count() -> int:
    count = len(_STATE.refusals)
    if _STATE.log:
        try:
            with open(_STATE.log, "rb") as handle:
                count += handle.read().count(b"\n")
        except OSError:
            pass
    return count


def _refusal_messages(start: int) -> list[str]:
    messages = list(_STATE.refusals)
    if _STATE.log:
        try:
            with open(_STATE.log, encoding="utf-8", errors="replace") as handle:
                messages += ["forked child: " + line.rstrip("\n") for line in handle]
        except OSError:
            pass
    return messages[start:] if start < len(messages) else ["refusal recorded"]


def _refuse(error: TmuxIsolationError, *, forked: bool) -> None:
    if forked:
        # A forked Python child (pty.spawn, os.spawn*, os.fork + exec) must not resume
        # the test run; the session log tells the parent's test phase.
        line = f"{error}".replace("\n", " ") + "\n"
        if _STATE.log:
            with contextlib.suppress(OSError):
                fd = os.open(_STATE.log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                os.write(fd, line.encode())
                os.close(fd)
        os.write(2, f"tmux_spawn_guard: {line}".encode())
        os._exit(127)
    _STATE.refusals.append(str(error))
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
            # posix_spawnp searches the parent's PATH, not the child env's.
            check_spawn(path, argv, env, lookup_env=os.environ)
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
    """Snapshot the live tmux state, set the TMUX_TMPDIR belt and install the hook (once per process)."""
    uid = os.getuid()
    # An inner or xdist-worker session inherits the belt; keep protecting the operator's originals.
    original_tmpdir = os.environ.get(_ORIGINAL_TMPDIR_ENV, os.environ.get("TMUX_TMPDIR", ""))
    original_tmux = os.environ.get(_ORIGINAL_TMUX_ENV, os.environ.get("TMUX", ""))
    real = set()
    for candidate in (_resolve("tmux", None, None), *_SYSTEM_CANDIDATES):
        if candidate and _isfile(candidate):
            real.add(_realpath(candidate))
    _STATE.real = real
    _STATE.real_inodes = {(info.st_dev, info.st_ino) for info in map(_stat, real)}
    dirs = {_realpath(f"/tmp/tmux-{uid}")}
    if original_tmpdir:
        dirs.add(_realpath(os.path.join(original_tmpdir, f"tmux-{uid}")))
    protected = set()
    ambient = original_tmux.split(",", 1)[0]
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
    # The belt: a short private dir (sun_path is 104 bytes) that children inherit.
    _STATE.belt = tempfile.mkdtemp(prefix="ptg-", dir="/tmp")
    _STATE.log = os.path.join(_STATE.belt, "refusals.log")
    os.environ[_ORIGINAL_TMPDIR_ENV] = original_tmpdir
    os.environ[_ORIGINAL_TMUX_ENV] = original_tmux
    os.environ["TMUX_TMPDIR"] = _STATE.belt
    os.environ.pop("TMUX", None)
    _STATE.pid = os.getpid()
    if not _STATE.hook_installed:
        sys.addaudithook(_audit)
        _STATE.hook_installed = True
    _STATE.armed = True


def _disarm_belt() -> None:
    """Stop any server a child started on the private belt, then remove it."""
    belt = _STATE.belt
    if not belt or not os.path.basename(belt).startswith("ptg-") or _STATE.pid != os.getpid():
        return
    folder = os.path.join(belt, f"tmux-{os.getuid()}")
    tmux = next(iter(sorted(_STATE.real)), None)
    with contextlib.suppress(OSError):
        for entry in _listdir(folder):
            if tmux:
                with contextlib.suppress(Exception):
                    import subprocess
                    subprocess.run([tmux, "-S", os.path.join(folder, entry), "kill-server"],
                                   capture_output=True, timeout=5, env={**os.environ, "TMUX_TMPDIR": belt})
    shutil.rmtree(belt, ignore_errors=True)


@contextlib.contextmanager
def _expected_refusals():
    """For test_tmux_spawn_guard.py only: collect (and clear) refusals a test provokes on purpose."""
    caller = sys._getframe(2).f_code.co_filename
    if os.path.basename(caller) != "test_tmux_spawn_guard.py":
        raise TmuxIsolationError(f"_expected_refusals is reserved for the guard's own tests, not {caller}")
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


def pytest_unconfigure(config) -> None:
    _disarm_belt()


def _wrapped(item, when):
    before = _refusal_count()
    try:
        return (yield)
    finally:
        if _refusal_count() > before:
            message = "tmux spawn refused: " + "; ".join(_refusal_messages(before))
            item.__dict__.setdefault("_tmux_spawn_refusals", {})[when] = message
            pytest.fail(message, pytrace=False)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    return (yield from _wrapped(item, "setup"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item):
    return (yield from _wrapped(item, "call"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    return (yield from _wrapped(item, "teardown"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    message = item.__dict__.get("_tmux_spawn_refusals", {}).get(call.when)
    if message:
        # A refusal is never an expected failure: undo a non-strict xfail.
        report.outcome = "failed"
        report.longrepr = message
        if hasattr(report, "wasxfail"):
            del report.wasxfail
    return report


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    _STATE.worker_refusals += int(getattr(node, "workeroutput", {}).get("tmux_spawn_refusals", 0))


@pytest.hookimpl(tryfirst=True)  # before xdist's worker sends workeroutput
def pytest_sessionfinish(session, exitstatus) -> None:
    count = _refusal_count()
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["tmux_spawn_refusals"] = count
    if (count or _STATE.worker_refusals) and session.exitstatus in (0, 5):
        session.exitstatus = 1
