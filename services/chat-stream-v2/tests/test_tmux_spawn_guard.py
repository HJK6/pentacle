"""The test-session tmux guard refuses unisolated tmux before exec.

None of these tests runs a real tmux. Refusal cases spy on the exec primitives
and make the spy refuse too, so a broken guard still cannot launch anything;
allowed cases run a fake tmux that only records argv.
"""
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from _shared import tmux_spawn_guard as guard
import tmux_isolation as isolation
from tmux_transport import Tmux

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def exec_spy(monkeypatch):
    """Record and block every exec primitive subprocess can reach."""
    calls = []

    def blocked(*args, **kwargs):
        calls.append(args)
        raise AssertionError("exec reached despite the guard")

    monkeypatch.setattr(subprocess, "_fork_exec", blocked)
    monkeypatch.setattr(os, "posix_spawn", blocked)
    monkeypatch.setattr(os, "posix_spawnp", blocked)
    return calls


@pytest.fixture
def recorder(tmp_path):
    """A fake tmux (a Python script) that only appends its argv to a receipt."""
    receipt = tmp_path / "tmux-argv.jsonl"
    folder = tmp_path / "fake-bin"
    folder.mkdir()
    fake = folder / "tmux"
    fake.write_text(f"#!{sys.executable}\nimport json, sys\n"
                    f"open({str(receipt)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
    fake.chmod(0o755)
    return fake, receipt


@pytest.fixture
def system_like_tmux(tmp_path):
    """A real executable binary named tmux: the guard must treat it as a system tmux."""
    folder = tmp_path / "system-bin"
    folder.mkdir()
    binary = folder / "tmux"
    shutil.copyfile("/bin/echo", binary)  # copy2 fails: /bin/echo carries SIP-restricted flags
    binary.chmod(0o755)
    return binary


def _isolate_with(tmp_path, monkeypatch, real):
    monkeypatch.setattr(isolation.shutil, "which", lambda _: str(real))
    return isolation.isolate_tmux(tmp_path, monkeypatch)


def _argv(receipt):
    return [json.loads(line) for line in receipt.read_text().splitlines()]


def test_guard_is_armed_in_this_session():
    assert guard.is_armed()
    assert guard._STATE.real, "the session found at least one system tmux to protect"


def test_bare_tmux_and_transport_use_the_isolation_wrapper(tmp_path, monkeypatch, recorder):
    fake, receipt = recorder
    wrapper, _socket = _isolate_with(tmp_path, monkeypatch, fake)
    subprocess.run(["tmux", "kill-server"], check=True)
    asyncio.run(Tmux().run("kill-server"))
    calls = _argv(receipt)
    assert len(calls) == 2
    for call in calls:
        assert call[0] == "-L" and call[1].startswith("pentacle-test-") and call[-1] == "kill-server"


@pytest.mark.parametrize("path", [p for p in guard._SYSTEM_CANDIDATES if os.path.isfile(p)] or ["/opt/homebrew/bin/tmux"])
def test_system_tmux_kill_server_is_refused_before_exec(path, exec_spy):
    if not os.path.isfile(path):
        pytest.skip(f"{path} absent on this host; system_like_tmux covers the binary case")
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        subprocess.run([path, "kill-server"])
    assert exec_spy == [] and len(refused) == 1 and "kill-server" in refused[0]


@pytest.mark.parametrize("spawn", ["run", "popen_executable", "asyncio", "posix_spawn", "shell", "os_system", "env_prefix"])
def test_every_spawn_api_refuses_a_system_tmux(spawn, system_like_tmux, exec_spy, monkeypatch):
    target = str(system_like_tmux)
    monkeypatch.setenv("PATH", f"{system_like_tmux.parent}{os.pathsep}{os.environ['PATH']}")
    calls = {
        "run": lambda: subprocess.run([target, "kill-server"]),
        "popen_executable": lambda: subprocess.Popen(["anything", "kill-server"], executable=target),
        "asyncio": lambda: asyncio.run(asyncio.create_subprocess_exec("tmux", "kill-server")),
        "posix_spawn": lambda: guard._audit("os.posix_spawn", (target, [target, "kill-server"], dict(os.environ))),
        "shell": lambda: subprocess.run("tmux kill-server", shell=True),
        "os_system": lambda: os.system(f"{target} kill-server"),
        "env_prefix": lambda: subprocess.run(["env", "A=1", "tmux", "kill-server"]),
    }
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        calls[spawn]()
    assert exec_spy == [] and refused


def test_fail_closed_when_the_wrapper_dir_is_gone(tmp_path, monkeypatch, recorder, system_like_tmux, exec_spy):
    fake, _receipt = recorder
    monkeypatch.setenv("PATH", f"{system_like_tmux.parent}{os.pathsep}/usr/bin{os.pathsep}/bin")
    wrapper, _socket = _isolate_with(tmp_path, monkeypatch, fake)
    shutil.rmtree(Path(wrapper).parent)
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        subprocess.run(["tmux", "kill-server"])
    assert exec_spy == [] and "system tmux" in refused[0]


def test_fail_closed_when_the_wrapper_is_missing_from_path(tmp_path, monkeypatch, recorder, system_like_tmux, exec_spy):
    fake, _receipt = recorder
    _isolate_with(tmp_path, monkeypatch, fake)
    env = {**os.environ, "PATH": f"{system_like_tmux.parent}{os.pathsep}/usr/bin{os.pathsep}/bin"}
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        subprocess.run(["tmux", "kill-server"], env=env)
    assert exec_spy == [] and refused


def test_fail_closed_on_an_unregistered_tmux_executable(recorder, exec_spy):
    fake, receipt = recorder
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        subprocess.run([str(fake), "kill-server"])
    assert exec_spy == [] and "unregistered tmux executable" in refused[0]
    assert not receipt.exists()


def test_fail_closed_when_a_registered_wrapper_changes(tmp_path, monkeypatch, recorder, exec_spy):
    fake, _receipt = recorder
    wrapper, _socket = _isolate_with(tmp_path, monkeypatch, fake)
    Path(wrapper).write_text("#!/bin/sh\nexec tmux \"$@\"\n")
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        subprocess.run(["tmux", "kill-server"])
    assert exec_spy == [] and "changed after registration" in refused[0]


def test_a_real_tmux_cannot_be_registered_as_a_wrapper(system_like_tmux):
    with pytest.raises(guard.TmuxIsolationError):
        guard.register_wrapper(system_like_tmux)


def test_default_ambient_and_preexisting_sockets_are_refused(tmp_path, monkeypatch, system_like_tmux):
    live = tmp_path / "tmux-live"
    live.mkdir()
    monkeypatch.setattr(guard._STATE, "live_dirs", {str(live.resolve())})
    monkeypatch.setattr(guard._STATE, "protected", {str((live / "a14probe").resolve()), str((tmp_path / "ambient").resolve())})
    monkeypatch.setattr(guard._STATE, "unreadable_dirs", set())
    monkeypatch.setattr(guard, "_socket_paths", lambda flag, value, env, cwd, wrapper: {
        str((live / value).resolve()) if flag == "L" else os.path.realpath(value)})
    binary = str(system_like_tmux)
    for argv in ([binary, "kill-server"],
                 [binary, "-L", "default", "kill-server"],
                 [binary, "-L", "a14probe", "kill-server"],
                 [binary, "-S", str(live / "default"), "kill-server"],
                 [binary, "-S", str(tmp_path / "ambient"), "kill-server"],
                 [binary, "-NL", "a14probe", "kill-server"],
                 [binary, "-f", "/dev/null", "-La14probe", "kill-server"]):
        with pytest.raises(guard.TmuxIsolationError):
            guard.check_spawn(argv[0], argv)
    guard.check_spawn(binary, [binary, "-L", "pentacle-test-new", "kill-server"])
    guard.check_spawn(binary, [binary, "-N", "-S", str(tmp_path / "owned.sock"), "kill-server"])
    guard.check_spawn(binary, [binary, "-V"])


def test_explicit_owned_socket_runs_a_fake_tmux(tmp_path, recorder):
    fake, receipt = recorder
    socket = str(tmp_path / "owned.sock")
    subprocess.run([str(fake), "-S", socket, "kill-server"], check=True)
    assert _argv(receipt) == [["-S", socket, "kill-server"]]


def test_non_tmux_spawns_are_untouched(tmp_path):
    out = subprocess.run(["/bin/echo", "tmux", "kill-server"], capture_output=True, text=True, check=True)
    assert out.stdout == "tmux kill-server\n"


def _inner_pytest(tmp_path, body, *args):
    """Run a throwaway pytest session (only this plugin) in a subprocess."""
    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / "test_inner.py").write_text(body)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "_shared.tmux_spawn_guard",
         "-W", "ignore::DeprecationWarning", "-o", "addopts=", "--rootdir", str(inner), *args, str(inner)],
        cwd=inner, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "services")})


SWALLOW = "    try:\n        subprocess.run([{tmux!r}, 'kill-server'])\n    except Exception:\n        pass\n"


@pytest.mark.parametrize("shape", ["plain", "xfail"])
def test_a_swallowed_refusal_still_fails_the_test(tmp_path, system_like_tmux, shape):
    """Product code catching the exception, or a non-strict xfail, cannot hide a refusal."""
    marker = "@pytest.mark.xfail(strict=False)\n" if shape == "xfail" else ""
    result = _inner_pytest(tmp_path, "import subprocess, pytest\n" + marker + "def test_swallow():\n"
                           + SWALLOW.format(tmux=str(system_like_tmux)))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "tmux spawn refused" in result.stdout and "1 failed" in result.stdout


@pytest.mark.parametrize("workers", [[], ["-n", "1"]])
def test_a_refusal_outside_any_test_fails_the_session_and_reaches_the_xdist_controller(tmp_path, system_like_tmux, workers):
    body = ("import subprocess\n" + SWALLOW.format(tmux=str(system_like_tmux)).replace("\n    ", "\n")[4:]
            + "def test_passes():\n    pass\n")
    result = _inner_pytest(tmp_path, body, *workers)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_a_refusal_in_a_forked_child_fails_the_parent_test(tmp_path, system_like_tmux):
    body = ("import os\n"
            "def test_fork():\n"
            "    pid = os.fork()\n"
            "    if pid == 0:\n"
            f"        os.execv({str(system_like_tmux)!r}, ['tmux', 'kill-server'])\n"
            "    _, status = os.waitpid(pid, 0)\n"
            "    assert os.waitstatus_to_exitcode(status) == 127\n")
    result = _inner_pytest(tmp_path, body)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "forked child" in result.stdout and "1 failed" in result.stdout


def test_every_pytest_root_loads_the_guard():
    """Gate targets, run_gate tiers and CI all collect through these conftests."""
    config = json.loads((REPO_ROOT / "scripts/gate-env.json").read_text())
    roots = {"services/chat-stream-v2/tests", "mic-server/test"}
    for target in config["profiles"]["pentacle"]["targets"].values():
        select = target.get("select") or {}
        if target.get("kind") == "pytest_files" and select.get("root"):
            roots.add(f"{select['root']}/tests")
        if target.get("kind") == "run_gate":
            roots.add("services/chat-stream-v2/tests")
    workflow = (REPO_ROOT / ".github/workflows/predeploy-tests.yml").read_text()
    for match in re.findall(r"python3 -m pytest (\S+)", workflow):
        roots.add(match.rstrip("/"))
    assert roots >= {"services/chat-stream-v2/tests", "services/agent-orch/tests", "services/_shared/tests", "mic-server/test"}
    for root in sorted(roots):
        text = (REPO_ROOT / root / "conftest.py").read_text()
        assert re.search(r"pytest_plugins = \[[^\]]*['\"]_shared\.tmux_spawn_guard['\"]", text), root


def test_run_gate_tiers_keep_conftest_loading():
    from tools import run_gate
    for tier in ("unit", "smoke", "soak", "contract"):
        try:
            command = run_gate._tier_command(tier, Path("/x/junit.xml"), Path("/x/basetemp"))
        except (KeyError, ValueError):
            continue
        assert "--noconftest" not in command and "no:_shared.tmux_spawn_guard" not in command


ISOLATED_SOCKET_ESCAPES = [["-L", "default"], ["-S", f"/tmp/tmux-{os.getuid()}/default"]] + (
    [["-S", f"/private/tmp/tmux-{os.getuid()}/default"]] if sys.platform == "darwin" else [])


@pytest.mark.parametrize("escape", ISOLATED_SOCKET_ESCAPES, ids=lambda e: " ".join(e))
def test_h1_a_registered_wrapper_still_gets_the_socket_check(tmp_path, monkeypatch, recorder, exec_spy, escape):
    fake, receipt = recorder
    wrapper, _socket = _isolate_with(tmp_path, monkeypatch, fake)
    with pytest.raises(guard.TmuxIsolationError):
        guard.check_spawn("tmux", ["tmux", *escape, "kill-server"])
    with pytest.raises(guard.TmuxIsolationError):
        guard.check_spawn(wrapper, [wrapper, *escape, "kill-server"], None)
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        subprocess.run(["tmux", *escape, "kill-server"])
    assert exec_spy == [] and refused and not receipt.exists()
    guard.check_spawn("tmux", ["tmux", "-L", "pentacle-test-owned", "kill-server"])


def _h2_cases(t, variant):
    return {
        "bash -lc": ["bash", "-lc", "tmux kill-server"],
        "bash --login -c": ["bash", "--login", "-c", f"{t} -L pentacle-test-x kill-server"],
        "sh -ec": ["sh", "-ec", "tmux kill-server"],
        "sh -euc": ["sh", "-euc", f"{t} kill-server"],
        "single-quoted path": ["sh", "-c", f"'{t}' kill-server"],
        "double-quoted path": ["sh", "-c", f'"{t}" kill-server'],
        "command substitution": ["sh", "-c", f"x=$({t} kill-server)"],
        "semicolon joined": ["sh", "-c", f"true;{t} kill-server"],
        "variable": ["sh", "-c", '"$TMUX_BIN" kill-server'],
        "unparsable": ["sh", "-c", "tmux kill-server 'unterminated"],
        "PATH assigned": ["sh", "-c", f"PATH={os.path.dirname(t)} tmux kill-server"],
        "real tmux with -L in sh -c": ["sh", "-c", f"{t} -L pentacle-test-fresh new -d"],
        "env sh -c": ["env", "sh", "-c", "tmux kill-server"],
        "nice bash -c": ["nice", "bash", "-c", "tmux kill-server"],
        "env PATH= tmux": ["env", f"PATH={os.path.dirname(t)}", "tmux", "kill-server"],
        "env -i path": ["env", "-i", t, "kill-server"],
        "script": ["script", "-q", "/dev/null", t, "kill-server"],
        "arch": ["arch", "-arm64", t, "kill-server"],
        "xargs": ["xargs", t, "kill-server"],
        "timeout": ["timeout", "5", t, "kill-server"],
        "python -c": [sys.executable, "-c", f"import os; os.system('{t} kill-server')"],
        "case variant name": [variant, "kill-server"],
    }


@pytest.mark.parametrize("case", list(_h2_cases("/x/tmux", "/x/Tmux")))
def test_h2_shell_and_prefix_forms_fail_closed(case, tmp_path, monkeypatch, recorder, system_like_tmux):
    fake, _receipt = recorder
    variant = tmp_path / "case-bin" / "Tmux"  # own dir: APFS is case-insensitive
    variant.parent.mkdir()
    shutil.copyfile(system_like_tmux, variant)
    variant.chmod(0o755)
    argv = _h2_cases(str(system_like_tmux), str(variant))[case]
    if shutil.which(argv[0]) is None:  # before isolate_tmux patches shutil.which
        pytest.skip(f"{argv[0]} is not installed here")
    _isolate_with(tmp_path, monkeypatch, fake)  # the wrapper is first on PATH, as in a daemon test
    if case in {"sh -ec", "env sh -c", "nice bash -c"}:
        monkeypatch.setenv("PATH", f"{system_like_tmux.parent}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(guard.TmuxIsolationError):
        guard.check_spawn(argv[0], argv)


def test_h2_a_shell_that_runs_the_wrapper_is_allowed(tmp_path, monkeypatch, recorder):
    fake, receipt = recorder
    _isolate_with(tmp_path, monkeypatch, fake)
    subprocess.run(["sh", "-ec", "tmux kill-server; tmux -L pentacle-test-owned ls"], check=True)
    assert [call[-1] for call in _argv(receipt)] == ["kill-server", "ls"]


def test_l2_posix_spawn_resolves_a_bare_name_on_the_parent_path(tmp_path, monkeypatch, recorder, system_like_tmux):
    fake, _receipt = recorder
    _isolate_with(tmp_path, monkeypatch, fake)
    child_env = dict(os.environ)
    monkeypatch.setenv("PATH", f"{system_like_tmux.parent}{os.pathsep}/usr/bin{os.pathsep}/bin")
    with guard._expected_refusals() as refused, pytest.raises(guard.TmuxIsolationError):
        guard._audit("os.posix_spawn", ("tmux", ["tmux", "kill-server"], child_env))
    assert refused


def test_l3_expected_refusals_is_reserved_for_the_guard_tests():
    namespace = {"guard": guard}
    exec(compile("def use():\n    with guard._expected_refusals():\n        pass\n", "test_other.py", "exec"), namespace)
    with pytest.raises(guard.TmuxIsolationError):
        namespace["use"]()


def test_m1_harness_wrappers_are_registered_where_they_are_written(tmp_path):
    from tests.soak import harness, restart_matrix
    namespace = harness.TmuxNamespace(tmp_path)
    try:
        assert os.path.realpath(namespace.wrapper) in guard._STATE.wrappers
        blocking = restart_matrix.tmux_blocking_wrapper(tmp_path, namespace.socket, namespace.real_tmux, tmp_path)
        assert os.path.realpath(blocking) in guard._STATE.wrappers
        guard.check_spawn(str(blocking), [str(blocking), "display-message", "-p", "#{pane_pid}"])
    finally:
        shutil.rmtree(namespace.root, ignore_errors=True)


def test_belt_points_every_child_at_a_private_socket_dir(tmp_path, monkeypatch, recorder):
    belt = os.environ["TMUX_TMPDIR"]
    assert belt == guard._STATE.belt and os.path.basename(belt).startswith("ptg-") and "TMUX" not in os.environ
    fake, _receipt = recorder
    _wrapper, socket = _isolate_with(tmp_path, monkeypatch, fake)
    assert str(socket).startswith(belt) and len(str(socket)) < 104
    printer = tmp_path / "printer-bin" / "tmux"
    printer.parent.mkdir()
    printer.write_text(f"#!{sys.executable}\nimport os\n"
                       "print(f\"{os.environ.get('TMUX_TMPDIR') or '/tmp'}/tmux-{os.getuid()}/default\")\n")
    printer.chmod(0o755)
    child = tmp_path / "child.py"
    child.write_text("import subprocess, sys\nsys.stdout.write(subprocess.run(['tmux'], capture_output=True, text=True).stdout)\n")
    out = subprocess.run([sys.executable, str(child)], env={**os.environ, "PATH": str(printer.parent)},
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == f"{belt}/tmux-{os.getuid()}/default" and len(out) < 104
