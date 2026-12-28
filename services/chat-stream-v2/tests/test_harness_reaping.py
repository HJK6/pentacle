"""Fail-first coverage for v2 gate ownership and hermetic soak setup."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.timeout(60)

from tools.run_gate import _process_group_exists


@pytest.mark.parametrize("group_disappears", [True, False])
def test_restart_stop_checks_group_after_denied_kill(tmp_path, monkeypatch, group_disappears):
    from tests.soak import restart_matrix

    pid = 42420
    denied = PermissionError("process group cannot be signaled")
    signaled = []

    def kill_group(group, sig):
        signaled.append((group, sig))
        raise denied

    monkeypatch.setattr(restart_matrix, "os", SimpleNamespace(
        getpgid=lambda child: child, kill=lambda child, sig: None, killpg=kill_group,
    ))
    monkeypatch.setattr(restart_matrix, "_process_group_exists", lambda group: not group_disappears,
                        raising=False)
    monkeypatch.setattr(restart_matrix, "wait_for", lambda predicate, *, timeout: predicate())
    daemon = restart_matrix.RestartDaemon(tmp_path, None, tmp_path / "tmux")
    daemon.proc = SimpleNamespace(pid=pid, wait=lambda timeout: -signal.SIGKILL,
                                  returncode=-signal.SIGKILL)
    if group_disappears:
        assert daemon.stop(signal.SIGKILL)["rc"] == -signal.SIGKILL
        assert daemon.proc is None
    else:
        with pytest.raises(PermissionError) as error:
            daemon.stop(signal.SIGKILL)
        assert error.value is denied
    assert signaled == [(pid, signal.SIGKILL)]


SERVICE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVICE_DIR.parents[1]
TOOLS_DIR = SERVICE_DIR / "tools"
OWNER_SCRIPT = r'''
import json
import os
import signal
import sys
import time
from pathlib import Path

from tests.soak.harness import Daemon, TmuxNamespace
from tools import run_gate as gate_runner
from tools.gate_owner_manifest import (
    initialize_manifest,
    mark_owner_stopping,
    reap_manifest,
)

root, manifest = (Path(value) for value in sys.argv[1:3])
initialize_manifest(manifest)
namespace = TmuxNamespace(root)
namespace.start()
daemon = Daemon(str(root / "sessions.db"), namespace)
daemon.start()
daemon_pgid = os.getpgid(daemon.proc.pid)
prepare_signals = []
if len(sys.argv) > 3 and sys.argv[3] == "dead-leader":
    # PID-only SIGKILL can orphan the real sampler. Prepare an absent group
    # using the existing owned-Popen group shutdown, keeping tmux alive.
    original_signal = gate_runner._signal_process_group
    def observed_signal(proc, signum, **kwargs):
        prepare_signals.append(signal.Signals(signum).name)
        return original_signal(proc, signum, **kwargs)
    gate_runner._signal_process_group = observed_signal
    try:
        daemon.kill()
    finally:
        gate_runner._signal_process_group = original_signal
    if gate_runner._process_group_exists(daemon_pgid):
        import subprocess
        members = subprocess.run(["pgrep", "-g", str(daemon_pgid), "."],
            capture_output=True, text=True, timeout=2).stdout.split()
        rows = subprocess.run(["ps", "-ww", "-p", ",".join(members),
            "-o", "pid=,ppid=,pgid=,lstart=,command="], capture_output=True,
            text=True, timeout=2).stdout if members else ""
        detail = dict(pgid=daemon_pgid, signals=prepare_signals,
                      daemon_returncode=daemon.proc.returncode, members=rows)
        (root / "dead-leader-fixture-failure.json").write_text(json.dumps(detail))
        print(json.dumps(detail), file=sys.stderr, flush=True)
        raise RuntimeError("fixture daemon group is not absent after owned shutdown")
    if not namespace.socket_path.is_socket():
        raise RuntimeError("fixture lost its bound socket before stale reaping")

def stop(_signum, _frame):
    mark_owner_stopping(manifest)
    try:
        daemon.kill()
    finally:
        namespace.kill_server()
        reap_manifest(manifest)
    raise SystemExit(0)

signal.signal(signal.SIGTERM, stop)
print(json.dumps({
    "pid": os.getpid(),
    "daemon": daemon.proc.pid,
    "daemon_pgid": daemon_pgid,
    "socket": namespace.socket,
    "preparation_signals": prepare_signals,
}), flush=True)
while True:
    time.sleep(1)
'''


def _start_owner(manifest: Path, *, dead_leader: bool = False) -> tuple[subprocess.Popen[str], dict]:
    env = dict(
        os.environ,
        PYTHONPATH=str(SERVICE_DIR.parent),
        V2_GATE_OWNER_MANIFEST=str(manifest),
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", OWNER_SCRIPT, str(manifest.parent), str(manifest),
         "dead-leader" if dead_leader else "live-leader"],
        cwd=SERVICE_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    try:
        import select
        deadline = time.monotonic() + 10
        data = b""
        while b"\n" not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                raise AssertionError("owned owner readiness timed out")
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                raise AssertionError("owned owner exited before readiness")
            data += chunk
            if len(data) > 65536:
                raise AssertionError("owned owner readiness exceeded byte limit")
        line = data.split(b"\n", 1)[0].decode("utf-8")
        return proc, json.loads(line)
    except BaseException as first:
        if proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=2)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=2)
        _, stderr = proc.communicate(timeout=2)
        from tools.gate_owner_manifest import reap_manifest
        cleanup = None
        try:
            if manifest.exists(): reap_manifest(manifest)
        except Exception as exc:
            cleanup = f"{type(exc).__name__}: {exc}"
        raise AssertionError(f"{first}; owned stderr={stderr[-6000:]}; cleanup={cleanup}") from first


def _socket_path(socket_name: str) -> Path:
    from tools.gate_owner_manifest import resolve_tmux_socket

    return resolve_tmux_socket(socket_name)


def _descendant_commands(root_pid: int) -> list[str]:
    rows = subprocess.check_output(
        ["ps", "axww", "-o", "pid=,ppid=,command="], text=True, timeout=2,
    ).splitlines()
    children: dict[int, list[tuple[int, str]]] = {}
    for row in rows:
        fields = row.strip().split(None, 2)
        if len(fields) != 3:
            continue
        try:
            pid, ppid = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append((pid, fields[2]))
    commands: list[str] = []
    pending = [root_pid]
    while pending:
        parent = pending.pop()
        for pid, command in children.get(parent, []):
            commands.append(command)
            pending.append(pid)
    return commands


def _observe_no_forbidden_descendants(root_pid: int, *, window_s: float = 60.0,
                                      min_samples: int = 30, now=time.monotonic,
                                      sleep=time.sleep) -> int:
    """Scan the daemon's descendants across the full observation window, asserting no
    ssh or claude child ever appears, and return the count of successful samples.

    A transient ``ps`` TimeoutExpired under host load is skipped rather than fatal: an
    unsuccessful sample is not evidence that no forbidden descendant exists, so it is
    not counted. The window still runs to its deadline and a minimum number of
    successful samples is required, so a genuinely unobservable run (sustained load)
    fails instead of passing on no evidence."""
    deadline = now() + window_s
    samples = 0
    while now() < deadline:
        try:
            descendants = _descendant_commands(root_pid)
        except subprocess.TimeoutExpired:
            continue
        assert not any("ssh " in command for command in descendants)
        assert not any(
            "claude" in command and "stub_cli.py" not in command
            for command in descendants
        )
        samples += 1
        sleep(1.0)
    assert samples >= min_samples, (
        f"only {samples} successful ps observations in a {window_s:.0f}s window "
        f"(need >= {min_samples}); the host was too loaded to observe descendants")
    return samples


def test_observe_tolerates_transient_ps_timeout(monkeypatch):
    """C1: one transient ps TimeoutExpired inside the window is skipped (not fatal),
    the window still runs to its deadline, and a minimum successful-sample count is
    enforced. Without the tolerance this raises TimeoutExpired on the first sample."""
    calls = {"n": 0}

    def flaky(_pid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise subprocess.TimeoutExpired(["ps", "axww"], 2)
        return ["python synthetic-daemon --disable-hosts"]

    monkeypatch.setattr(sys.modules[__name__], "_descendant_commands", flaky)
    clock = {"t": 0.0}

    def now():
        clock["t"] += 1.0
        return clock["t"]

    samples = _observe_no_forbidden_descendants(
        4242, window_s=6.0, min_samples=2, now=now, sleep=lambda _s: None)
    assert samples >= 2 and calls["n"] >= 3  # first call timed out and was skipped


def test_observe_requires_a_minimum_successful_sample_count(monkeypatch):
    """C1: a run that cannot take enough successful samples fails rather than passing
    on no evidence (an unsuccessful ps sample is not evidence of absence)."""
    def always_timeout(_pid):
        raise subprocess.TimeoutExpired(["ps", "axww"], 2)

    monkeypatch.setattr(sys.modules[__name__], "_descendant_commands", always_timeout)
    clock = {"t": 0.0}

    def now():
        clock["t"] += 1.0
        return clock["t"]

    with pytest.raises(AssertionError, match="successful ps observations"):
        _observe_no_forbidden_descendants(
            4242, window_s=6.0, min_samples=2, now=now, sleep=lambda _s: None)


def _process_command(pid: int) -> str:
    """Read the complete argv without ps's default output-width truncation."""
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            return " ".join(
                part.decode(errors="replace")
                for part in proc_cmdline.read_bytes().split(b"\0")
                if part
            )
        except OSError:
            pass
    return subprocess.check_output(
        ["ps", "-ww", "-p", str(pid), "-o", "command="], text=True, timeout=2,
    )


@pytest.mark.requires("tmux usable", "process start identity readable")
@pytest.mark.usefixtures("isolated_tmux_env")
def test_sigterm_reaps_owned_processes(tmp_path: Path) -> None:
    manifest = tmp_path / ".owned.json"
    proc, info = _start_owner(manifest)
    child_pgid = int(info["daemon_pgid"])
    try:
        time.sleep(2)
        os.kill(proc.pid, signal.SIGTERM)
        assert proc.wait(timeout=10) == 0
        assert not manifest.exists()
        assert not _process_group_exists(child_pgid)
        assert not _socket_path(info["socket"]).exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        subprocess.run(["tmux", "-N", "-S", info["socket"], "kill-server"], check=False, timeout=3)


@pytest.mark.requires("tmux usable", "process start identity readable")
@pytest.mark.usefixtures("isolated_tmux_env")
def test_sigkill_then_reap_manifest_cleans(tmp_path: Path) -> None:
    manifest = tmp_path / ".owned.json"
    proc, info = _start_owner(manifest, dead_leader=True)
    child_pgid = int(info["daemon_pgid"])
    try:
        os.kill(proc.pid, signal.SIGKILL)
        assert proc.wait(timeout=10) == -signal.SIGKILL
        assert manifest.exists()
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = status ]; then exit 0; fi\n"
            f"exec {shlex.quote(shutil.which('git') or '/usr/bin/git')} \"$@\"\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o755)
        next_env = dict(
            os.environ,
            PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
            PYTHONPATH=str(SERVICE_DIR.parent),
        )
        outer_evidence = tmp_path / "outer-evidence"
        outer_evidence.mkdir()
        outer_log = outer_evidence / "unit.log"
        outer_log.write_text("outer evidence\n", encoding="utf-8")
        next_env["V2_GATE_EVIDENCE_DIR"] = str(outer_evidence)
        next_env["V2_GATE_OWNER_MANIFEST"] = str(manifest)
        # The nested gate must never write into the outer gate's evidence
        # bundle: that bundle is this program's acceptance instrument.
        next_env.pop("V2_GATE_EVIDENCE_DIR", None)
        next_env.pop("V2_GATE_OWNER_MANIFEST", None)
        assert "V2_GATE_EVIDENCE_DIR" not in next_env
        assert "V2_GATE_OWNER_MANIFEST" not in next_env
        nested_evidence = tmp_path / "nested-evidence"
        next_run = subprocess.Popen(
            [sys.executable, str(TOOLS_DIR / "run_gate.py"), "unit",
             "--basetemp", str(tmp_path), "--evidence-dir", str(nested_evidence),
             "--timeout-seconds", "30"],
            cwd=REPO_ROOT,
            env=next_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        saw_new_owner = False
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pass  # Stale reaping may remove the old owner before takeover.
            else:
                if data["owner_pid"] != info["pid"] and data["owner_state"] == "active":
                    saw_new_owner = True
                    break
            if next_run.poll() is not None:
                break
            time.sleep(0.05)
        if not saw_new_owner:
            output, _ = next_run.communicate(timeout=5)
            raise AssertionError(output)
        assert not _process_group_exists(child_pgid)
        assert not _socket_path(info["socket"]).exists()
        assert outer_log.read_text(encoding="utf-8") == "outer evidence\n"
        assert not (outer_evidence / "v2-unit-evidence.json").exists()
        os.kill(next_run.pid, signal.SIGTERM)
        next_run.communicate(timeout=30)
        assert not manifest.exists()
    finally:
        if "next_run" in locals() and next_run.poll() is None:
            next_run.kill()
            next_run.wait()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.timeout(90)
@pytest.mark.requires("tmux usable", "ps argv readable", "process start identity readable")
@pytest.mark.usefixtures("isolated_tmux_env")
def test_hermetic_soak_child_env_makes_no_remote_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.soak.harness import OWN_SETTINGS, Daemon, TmuxNamespace

    for name, value in {
        "PENTACLE_MACHINES_JSON": "{\"machines\":[{\"name\":\"remote\",\"ssh_target\":\"host\"}]}",
        "PENTACLE_MACHINES_FILE": "/ambient/machines.json",
        "PENTACLE_USAGE_PROBE_HOST": "remote",
        "PENTACLE_SSH_CONTROL_DIR": "/ambient/cm",
        "PENTACLE_SSH_CONTROL_PERSIST": "1",
        "SSH_AUTH_SOCK": "/ambient/agent.sock",
        "PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE": "on",
        "PENTACLE_OPERATOR_TOKEN_PATH": "/ambient/token",
        "AGENT_ORCH_STREAM_ID": "ambient:seat",
        "PENTACLE_FORCE_LIVE_DAEMON": "1",
    }.items():
        monkeypatch.setenv(name, value)
    namespace = TmuxNamespace(tmp_path)
    env = namespace.child_env()
    try:
        assert {name for name in env if name.startswith(("PENTACLE_", "AGENT_ORCH_"))} <= {
            *OWN_SETTINGS, "PENTACLE_MACHINES_FILE"}
        assert env["PENTACLE_FORCE_LIVE_DAEMON"] == "1"
        assert "PENTACLE_MACHINES_JSON" not in env
        assert json.loads(Path(env["PENTACLE_MACHINES_FILE"]).read_text(encoding="utf-8")) == {
            "machines": [{"name": "soakhost"}],
        }
        for name in (
            "PENTACLE_USAGE_PROBE_HOST",
            "PENTACLE_SSH_CONTROL_DIR",
            "PENTACLE_SSH_CONTROL_PERSIST",
            "SSH_AUTH_SOCK",
        ):
            assert name not in env
        daemon = Daemon(str(tmp_path / "sessions.db"), namespace)
        daemon.start()
        try:
            command = _process_command(daemon.proc.pid)
            assert "--disable-hosts" in command
            assert "--disable-usage-state-publisher" in command
            assert str((SERVICE_DIR / "tests" / "smoke" / "stub_cli.py").resolve()) in command
            for path in (
                tmp_path / "notifications.db", tmp_path / "assets.db", tmp_path / "blobs",
            ):
                assert str(path) in command
            assert str(Path.home() / ".local" / "share" / "pentacle-stream") not in command
            _observe_no_forbidden_descendants(daemon.proc.pid)
        finally:
            daemon.kill()
    finally:
        namespace.kill_server()


def _manifest_with_entry(path: Path, entry: dict) -> None:
    """Write a v-current manifest owned by this process holding one entry."""
    from tools.gate_owner_manifest import (
        MANIFEST_SCHEMA,
        MANIFEST_VERSION,
        process_start_identity,
    )

    path.write_text(
        json.dumps({
            "schema": MANIFEST_SCHEMA, "version": MANIFEST_VERSION,
            "owner_pid": os.getpid(),
            "owner_start_identity": process_start_identity(os.getpid()),
            "owner_state": "stopping", "run_id": "run-under-test",
            "entries": [entry],
        }),
        encoding="utf-8",
    )


def _sleeper() -> subprocess.Popen[str]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                            start_new_session=True)


@pytest.mark.requires("process start identity readable")
def test_recycled_pgid_with_different_start_time_is_not_signalled(tmp_path: Path) -> None:
    """A pgid whose recorded leader is gone must never be signalled.

    The number alone cannot distinguish the original group from an unrelated
    one that inherited it after pid reuse, so reaping must be identity-bound.
    """
    from tools.gate_owner_manifest import reap_manifest

    victim = _sleeper()
    try:
        # The entry claims the victim's pgid but a dead leader with a start
        # identity that can never match the live process now holding it.
        dead_pid = victim.pid
        manifest = tmp_path / ".owned.json"
        _manifest_with_entry(manifest, {
            "pgid": os.getpgid(victim.pid), "socket": None, "socket_path": None,
            "leader_pid": dead_pid, "leader_start_identity": "Thu Jan  1 00:00:00 1970",
            "run_id": "run-under-test",
        })
        from tools.gate_owner_manifest import ManifestError
        with pytest.raises(ManifestError, match="identity"):
            reap_manifest(manifest, "run-under-test")
        assert manifest.exists()
        assert victim.poll() is None, "reaper signalled a group it could not identify"
    finally:
        victim.kill()
        victim.wait()


@pytest.mark.parametrize("identity", [None, ""])
@pytest.mark.requires("process start identity readable")
def test_missing_leader_start_identity_is_not_signalled(
    tmp_path: Path, identity: str | None,
) -> None:
    """An incomplete identity record is never sufficient to signal a group."""
    from tools.gate_owner_manifest import reap_manifest

    victim = _sleeper()
    try:
        manifest = tmp_path / ".owned.json"
        socket = tmp_path / "untrusted.sock"
        socket.touch()
        _manifest_with_entry(manifest, {
            "pgid": os.getpgid(victim.pid), "socket": str(socket), "socket_path": str(socket),
            "leader_pid": victim.pid, "leader_start_identity": identity,
            "run_id": "run-under-test",
        })
        from tools.gate_owner_manifest import ManifestError
        with pytest.raises(ManifestError, match="identity"):
            reap_manifest(manifest, "run-under-test")
        assert manifest.exists()
        assert victim.poll() is None, "reaper signalled an incompletely identified group"
        assert socket.exists(), "reaper removed a socket for an incompletely identified group"
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait()


@pytest.mark.requires("process start identity readable")
def test_reap_signals_entry_whose_identity_still_matches(tmp_path: Path) -> None:
    """The positive half: a fully-matching entry is still reaped."""
    from tools.gate_owner_manifest import process_start_identity, reap_manifest

    victim = _sleeper()
    try:
        manifest = tmp_path / ".owned.json"
        _manifest_with_entry(manifest, {
            "pgid": os.getpgid(victim.pid), "socket": None, "socket_path": None,
            "leader_pid": victim.pid,
            "leader_start_identity": process_start_identity(victim.pid),
            "run_id": "run-under-test",
        })
        # The fixture owns the child; collect it concurrently so the reaper's
        # final group observation must prove absence before it returns.
        collector = threading.Thread(target=victim.wait, daemon=True)
        collector.start()
        reap_manifest(manifest, "run-under-test")
        collector.join(timeout=10)
        assert victim.poll() is not None
        assert not _process_group_exists(victim.pid)
        assert not manifest.exists()
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait()


@pytest.mark.requires("process start identity readable")
def test_reap_is_scoped_to_the_calling_run(tmp_path: Path) -> None:
    """A foreign run's entry survives, and so does the manifest holding it."""
    from tools.gate_owner_manifest import process_start_identity, reap_manifest

    victim = _sleeper()
    try:
        manifest = tmp_path / ".owned.json"
        _manifest_with_entry(manifest, {
            "pgid": os.getpgid(victim.pid), "socket": None, "socket_path": None,
            "leader_pid": victim.pid,
            "leader_start_identity": process_start_identity(victim.pid),
            "run_id": "some-other-run",
        })
        reap_manifest(manifest, "run-under-test")
        time.sleep(1.5)
        assert victim.poll() is None, "reaped an entry belonging to another run"
        assert manifest.exists(), "removed a manifest still holding foreign entries"
    finally:
        victim.kill()
        victim.wait()


@pytest.mark.requires("process start identity readable")
def test_record_refuses_unavailable_leader_start_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorder must not persist an entry when it cannot bind process identity."""
    from tools import gate_owner_manifest as owner

    victim = _sleeper()
    try:
        manifest = tmp_path / ".owned.json"
        owner.initialize_manifest(manifest)
        monkeypatch.setattr(owner, "process_start_identity", lambda _pid: None)
        with pytest.raises(owner.ManifestError, match="requires a group leader and start identity"):
            owner.record(manifest, os.getpgid(victim.pid), None, leader_pid=victim.pid)
    finally:
        victim.kill()
        victim.wait()


@pytest.mark.requires("process start identity readable")
def test_record_refuses_the_recorders_own_process_group(tmp_path: Path) -> None:
    """Closes the getpgid/setsid race that could record the test session."""
    from tools.gate_owner_manifest import ManifestError, initialize_manifest, record

    manifest = tmp_path / ".owned.json"
    initialize_manifest(manifest)
    with pytest.raises(ManifestError, match="own process group"):
        record(manifest, os.getpgrp(), None, leader_pid=os.getpid())


def _server_exit_watch(pid: int):
    """Independent test-side kernel witness; never the reaper's return value."""
    import contextlib
    import select
    @contextlib.contextmanager
    def watch():
        if sys.platform == "darwin":
            queue = select.kqueue()
            queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                fflags=select.KQ_NOTE_EXIT)], 0, 0)
            try:
                yield lambda: any(e.ident == pid and e.fflags & select.KQ_NOTE_EXIT
                                  for e in queue.control(None, 1, 0))
            finally:
                queue.close()
        elif sys.platform.startswith("linux"):
            descriptor = os.pidfd_open(pid, 0)
            try:
                yield lambda: bool(select.select([descriptor], [], [], 0)[0])
            finally:
                os.close(descriptor)
        else:
            pytest.fail("native finite exit events are required")
    return watch()


@pytest.mark.requires("tmux usable", "process start identity readable")
def test_reap_cleans_socket_of_an_entry_whose_leader_already_died(tmp_path: Path) -> None:
    from tests.soak.harness import TmuxNamespace
    from tools import gate_owner_manifest as owner
    namespace = TmuxNamespace(tmp_path)
    victim = _sleeper()
    try:
        namespace.start()
        identity = owner.process_start_identity(victim.pid)
        victim.kill()
        victim.wait(timeout=5)
        manifest = tmp_path / "dead-leader.json"
        _manifest_with_entry(manifest, dict(pgid=victim.pid, leader_pid=victim.pid,
            leader_start_identity=identity, run_id="run-under-test", socket=namespace.socket,
            socket_path=namespace.socket, socket_owner=namespace.socket_owner))
        with _server_exit_watch(namespace.socket_owner["server_pid"]) as exited:
            assert not exited() and namespace.socket_path.is_socket()
            owner.reap_manifest(manifest, "run-under-test")
            assert exited(), "reaper returned before the original tmux server exited"
        assert not namespace.socket_path.exists()
        assert not namespace.root.exists()
        assert not manifest.exists()
        assert not owner._group_exists(victim.pid)
    finally:
        if victim.poll() is None:
            victim.kill(); victim.wait(timeout=5)
        namespace.kill_server()


@pytest.mark.requires("tmux usable", "process start identity readable")
def test_stale_reap_live_group_requires_terminal_absence(tmp_path: Path) -> None:
    from tests.soak.harness import TmuxNamespace
    from tools import gate_owner_manifest as owner
    namespace = TmuxNamespace(tmp_path)
    stale_owner, victim = _sleeper(), _sleeper()
    collector = threading.Thread(target=victim.wait, daemon=True)
    try:
        namespace.start()
        stale_identity = owner.process_start_identity(stale_owner.pid)
        stale_owner.kill(); stale_owner.wait(timeout=5)
        manifest = tmp_path / "stale-live-group.json"
        _manifest_with_entry(manifest, dict(pgid=victim.pid, leader_pid=victim.pid,
            leader_start_identity=owner.process_start_identity(victim.pid), run_id="run-under-test",
            socket=namespace.socket, socket_path=namespace.socket, socket_owner=namespace.socket_owner))
        data = json.loads(manifest.read_text())
        data.update(owner_pid=stale_owner.pid, owner_start_identity=stale_identity, owner_state="active")
        manifest.write_text(json.dumps(data))
        collector.start()
        with _server_exit_watch(namespace.socket_owner["server_pid"]) as exited:
            owner.reap_manifest(manifest)
            assert exited()
            assert not owner._group_exists(victim.pid), "leader exit alone is insufficient"
            assert not manifest.exists()
            assert not namespace.socket_path.exists() and not namespace.root.exists()
        collector.join(timeout=5)
        assert victim.poll() is not None
    finally:
        for child in [stale_owner, victim]:
            if child.poll() is None:
                child.kill(); child.wait(timeout=5)
        namespace.kill_server()


@pytest.mark.requires("tmux usable", "process start identity readable")
@pytest.mark.parametrize("already_exited", [False, True])
def test_bound_socket_reentry_after_exit_before_parent_reap(tmp_path: Path, already_exited: bool) -> None:
    """An exited but uncollected original server is not a live resource."""
    from tests.soak.harness import TmuxNamespace
    from tools import gate_owner_manifest as owner

    namespace = TmuxNamespace(tmp_path)
    with (tmp_path / "foreground-tmux.log").open("wb") as log:
        server = subprocess.Popen(
            [namespace.real_tmux, "-D", "-f", "/dev/null", "-S", namespace.socket],
            env=namespace.child_env(), stdout=subprocess.DEVNULL, stderr=log,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not namespace.socket_path.is_socket():
                assert server.poll() is None, "owned foreground tmux exited before binding"
                assert time.monotonic() < deadline, "owned foreground tmux did not bind"
                time.sleep(.01)
            result = namespace.run("set-option", "-g", "@v2_gate_nonce", namespace.nonce)
            assert result.returncode == 0, result.stderr
            result = namespace.run("display-message", "-p", "#{pid}")
            assert result.returncode == 0, result.stderr
            assert int(result.stdout.strip()) == server.pid
            identity = owner.process_start_identity(server.pid)
            assert identity
            rs, ss = namespace.root.stat(), namespace.socket_path.lstat()
            namespace.socket_owner = dict(
                nonce=namespace.nonce, server_pid=server.pid,
                server_start_identity=identity, root_dev=rs.st_dev, root_ino=rs.st_ino,
                socket_dev=ss.st_dev, socket_ino=ss.st_ino,
            )
            with _server_exit_watch(server.pid) as exited:
                assert not exited()
                if already_exited:
                    server.kill()  # leave the bound socket and uncollected child in place
                    deadline = time.monotonic() + 5
                    while not exited():
                        assert time.monotonic() < deadline, "owned server exit not observed"
                        time.sleep(.01)
                    assert namespace.socket_path.is_socket() and namespace.root.exists()
                owner._reap_socket(namespace.socket, namespace.socket_owner,
                                   time.monotonic() + 5, namespace.real_tmux)
                # The already-exited branch consumed the one-shot kqueue event.
                assert already_exited or exited(), "first cleanup returned before kernel exit"
            assert not namespace.socket_path.exists()
            assert not namespace.root.exists()
            # poll()/wait() would collect the child and hide the Linux ordering.
            state = None
            if sys.platform.startswith("linux"):
                state = Path(f"/proc/{server.pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
                assert state == "Z"
                assert owner._exists(server.pid)
                assert owner.process_start_identity(server.pid) == identity
            print(json.dumps(dict(fixture="foreground-tmux-before-reap",
                kernel_exit=True, pid=server.pid, linux_state=state,
                pid_exists=owner._exists(server.pid), socket_absent=True,
                root_absent=True)), flush=True)
            owner._reap_socket(namespace.socket, namespace.socket_owner,
                               time.monotonic() + 5, namespace.real_tmux)
            assert not namespace.root.exists()
        finally:
            if server.poll() is None:
                server.terminate()  # only this Popen child, never an ambient server
            server.wait(timeout=5)
            if namespace.socket_path.exists() or namespace.root.exists():
                namespace.kill_server()


@pytest.mark.requires("process start identity readable")
def test_owned_group_exit_between_identity_check_and_registration(tmp_path: Path, monkeypatch) -> None:
    """Schedule the native race without replacing the kernel witness or reaper."""
    from tools import gate_owner_manifest as owner
    victim = _sleeper()
    original_event = owner._ExitEvent
    manifest = tmp_path / "registration-race.json"
    try:
        pgid = owner.leader_pgid(victim.pid)
        owner.initialize_manifest(manifest, "run-under-test")
        owner.record(manifest, pgid, None, leader_pid=victim.pid)
        owner.mark_owner_stopping(manifest)
        def exit_before_registration(pid):
            assert pid == victim.pid
            with _server_exit_watch(pid) as exited:
                victim.kill()
                deadline = time.monotonic() + 5
                while not exited():
                    assert time.monotonic() < deadline
                    time.sleep(.01)
            victim.wait(timeout=5)
            return original_event(pid)
        monkeypatch.setattr(owner, "_ExitEvent", exit_before_registration)
        owner.reap_manifest(manifest, "run-under-test")
        assert not manifest.exists()
        assert not owner._group_exists(pgid)
    finally:
        if victim.poll() is None: victim.kill()
        victim.wait(timeout=5)


@pytest.mark.requires("tmux usable", "process start identity readable")
@pytest.mark.parametrize("boundary", ["initial"] +
    (["registered-absent-root"] if sys.platform.startswith("linux") else []))
def test_socket_exit_during_identity_read_is_terminal(tmp_path: Path, monkeypatch, boundary):
    """Real exit/reap between the old exists probe and identity observation."""
    from tests.soak.harness import TmuxNamespace
    from tools import gate_owner_manifest as owner

    namespace = TmuxNamespace(tmp_path)
    server = subprocess.Popen(
        [namespace.real_tmux, "-D", "-f", "/dev/null", "-S", namespace.socket],
        env=namespace.child_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not namespace.socket_path.is_socket():
            assert server.poll() is None and time.monotonic() < deadline
            time.sleep(.01)
        assert namespace.run("set-option", "-g", "@v2_gate_nonce", namespace.nonce).returncode == 0
        assert int(namespace.run("display-message", "-p", "#{pid}").stdout.strip()) == server.pid
        root, sock = namespace.root.stat(), namespace.socket_path.lstat()
        binding = dict(nonce=namespace.nonce, server_pid=server.pid,
            server_start_identity=owner.process_start_identity(server.pid),
            root_dev=root.st_dev, root_ino=root.st_ino,
            socket_dev=sock.st_dev, socket_ino=sock.st_ino)
        original_identity, original_objects = owner.process_start_identity, owner._socket_objects
        observations = 0

        def identity_after_exit(pid):
            nonlocal observations
            assert pid == server.pid
            observations += 1
            if observations == (1 if boundary == "initial" else 2):
                server.terminate()  # Only this Popen fixture, no ambient process/group.
                server.wait(timeout=5)
            return original_identity(pid)

        def remove_own_root(socket, recorded):
            namespace.socket_path.unlink()
            namespace.root.rmdir()
            return original_objects(socket, recorded)

        monkeypatch.setattr(owner, "process_start_identity", identity_after_exit)
        if boundary == "registered-absent-root":
            monkeypatch.setattr(owner, "_socket_objects", remove_own_root)
        with _server_exit_watch(server.pid) as exited:
            owner._reap_socket(namespace.socket, binding, time.monotonic() + 5, namespace.real_tmux)
            assert exited(), "actual kernel exit is required, never identity absence alone"
        assert server.poll() is not None
        assert not namespace.socket_path.exists() and not namespace.root.exists()
    finally:
        if server.poll() is None:
            server.terminate()
        server.wait(timeout=5)
        # Only the fixture's private filesystem objects; no unchecked tmux transport.
        if namespace.socket_path.exists():
            namespace.socket_path.unlink()
        if namespace.root.exists():
            namespace.root.rmdir()


@pytest.mark.requires("process start identity readable")
@pytest.mark.parametrize("case", ["unreadable", "unreadable-absent-root", "recycled", "replaced-root"])
def test_socket_reap_refuses_unverified_live_fixture(tmp_path: Path, monkeypatch, case):
    import socket
    from tests.soak.harness import TmuxNamespace
    from tools import gate_owner_manifest as owner

    namespace, victim = TmuxNamespace(tmp_path), _sleeper()
    endpoint = socket.socket(socket.AF_UNIX)
    replacement = None
    moved = namespace.root.with_name(namespace.root.name + "-retained")
    try:
        endpoint.bind(namespace.socket)
        root, sock = namespace.root.stat(), namespace.socket_path.lstat()
        binding = dict(nonce=namespace.nonce, server_pid=victim.pid,
            server_start_identity=owner.process_start_identity(victim.pid),
            root_dev=root.st_dev, root_ino=root.st_ino,
            socket_dev=sock.st_dev, socket_ino=sock.st_ino)
        if case == "unreadable-absent-root":
            namespace.socket_path.unlink()
            namespace.root.rmdir()
        elif case == "replaced-root":
            namespace.root.rename(moved)
            namespace.root.mkdir(mode=0o700)
            replacement = socket.socket(socket.AF_UNIX)
            replacement.bind(namespace.socket)
        if case.startswith("unreadable"):
            monkeypatch.setattr(owner, "process_start_identity", lambda pid: None)
        elif case == "recycled":
            monkeypatch.setattr(owner, "process_start_identity", lambda pid: "different-instance")
        real_popen = owner._REAL_POPEN

        def no_foreign_transport(argv, *args, **kwargs):
            assert argv[0] != namespace.real_tmux, "must refuse before a tmux connection"
            return real_popen(argv, *args, **kwargs)

        monkeypatch.setattr(owner, "_REAL_POPEN", no_foreign_transport)
        with pytest.raises(owner.ManifestError, match="identity|root"):
            owner._reap_socket(namespace.socket, binding, time.monotonic() + 5, namespace.real_tmux)
        assert victim.poll() is None
        if case != "unreadable-absent-root":
            assert namespace.socket_path.is_socket() and namespace.root.exists()
    finally:
        victim.kill()
        victim.wait(timeout=5)
        endpoint.close()
        if replacement is not None:
            replacement.close()
        for root in [namespace.root, moved]:
            if (root / "s").exists():
                (root / "s").unlink()
            if root.exists():
                root.rmdir()


CELL_SCRIPT = r'''
import json, subprocess, sys, time
from pathlib import Path
from tests.soak import restart_matrix as rm

root, end = Path(sys.argv[1]), sys.argv[2]
if end == "teardown_error":
    def kill_quiet(daemon):
        raise RuntimeError("induced teardown failure")
    rm.RestartDaemon.kill_quiet = kill_quiet
with rm.cell_env(root / "env", root / "evidence") as cell:
    for n in range(2):
        cell.namespace.run("new-session", "-d", "-s", f"stub{n}",
                           f"exec {sys.executable} {rm.STUB} --session-id stub{n}")
    panes = cell.namespace.run("list-panes", "-a", "-F", "#{session_name} #{pane_pid}").stdout
    stubs = [int(pid) for name, pid in (row.split() for row in panes.splitlines()) if name.startswith("stub")]
    ps = ["ps", "-ww", "-o", "command=", "-p", ",".join(map(str, stubs))]
    assert rm.wait_for(lambda: subprocess.run(ps, capture_output=True, text=True).stdout.count(
        "restart_stub_claude.py") == len(stubs), timeout=10)
    print(json.dumps({"socket": cell.namespace.socket, "stubs": stubs}), flush=True)
    if end == "fail":
        raise RuntimeError("induced cell failure")
    while end.startswith("SIG"):
        time.sleep(1)
'''


def _running_stubs(pids: list[int]) -> list[int]:
    return [pid for pid in pids if "restart_stub_claude.py" in subprocess.run(
        ["ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout]


@pytest.mark.requires("tmux usable", "ps argv readable")
@pytest.mark.usefixtures("isolated_tmux_env")
@pytest.mark.parametrize("end", ["return", "fail", "teardown_error", "SIGTERM", "SIGKILL"])
def test_restart_cell_leaves_no_stub_behind(tmp_path: Path, end: str) -> None:
    """However a restart-matrix cell ends, including a failed teardown step or a
    TERM or KILL to the harness's process group (a command timeout), its stub
    Claude panes exit. Short of SIGKILL, its tmux server is reaped too."""
    proc = subprocess.Popen(
        [sys.executable, "-c", CELL_SCRIPT, str(tmp_path), end], cwd=SERVICE_DIR,
        env=dict(os.environ, PYTHONPATH=str(SERVICE_DIR.parent)), start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    info: dict = {}
    try:
        info = json.loads(proc.stdout.readline() or "{}")
        assert len(info.get("stubs", [])) == 2, proc.stderr.read() if proc.poll() is not None else info
        if end.startswith("SIG"):
            os.killpg(proc.pid, getattr(signal, end))
        proc.wait(timeout=30)
        assert (proc.returncode == 0) == (end == "return")
        deadline = time.monotonic() + 5
        while _running_stubs(info["stubs"]) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert _running_stubs(info["stubs"]) == []
        assert Path(info["socket"]).exists() == (end == "SIGKILL")
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        for pid in _running_stubs(info.get("stubs", [])):
            os.kill(pid, signal.SIGKILL)
        if info.get("socket"):
            subprocess.run(["tmux", "-N", "-S", info["socket"], "kill-server"], check=False,
                           capture_output=True, timeout=5)
