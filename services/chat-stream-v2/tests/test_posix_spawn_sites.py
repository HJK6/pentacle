"""Daemon spawn sites resolve their executable at call time and take posix_spawn.

Every executable here is a recording fake on a temporary PATH (or /bin/ls for the
descriptor probe). No test executes a real tmux, ssh or ps.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pytest

import hosts
import machines
import prockill
import tmux_transport
from sessions import VerbError
from tmux_isolation import isolate_tmux
from tmux_transport import Tmux

FORBIDDEN_POPEN_OPTIONS = ("cwd", "start_new_session", "process_group", "pass_fds", "preexec_fn")


def fake_bin(directory: Path, name: str, output: str = "") -> Path:
    """A recording executable: appends its argv and stdin to `<name>.calls`."""
    directory.mkdir(parents=True, exist_ok=True)
    receipt = directory / f"{name}.calls"
    fake = directory / name
    fake.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "data = sys.stdin.buffer.read().decode('utf-8', 'replace')\n"
        f"with open({str(receipt)!r}, 'a') as f: f.write(json.dumps({{'argv': sys.argv[1:], 'stdin': data}}) + '\\n')\n"
        f"sys.stdout.write({output!r})\n")
    fake.chmod(0o755)
    return fake


def calls(fake: Path) -> list[dict]:
    receipt = fake.with_name(fake.name + ".calls")
    return [json.loads(line) for line in receipt.read_text().splitlines()] if receipt.exists() else []


@pytest.fixture
def spawns(monkeypatch):
    """Spy on every create_subprocess_exec, os.posix_spawn and fork_exec, delegating to the real one."""
    seen: dict[str, list] = {"exec": [], "posix_spawn": [], "fork_exec": []}
    real_exec, real_spawn, real_fork = asyncio.create_subprocess_exec, os.posix_spawn, subprocess._fork_exec

    async def create(*args, **kwargs):
        seen["exec"].append((list(args), dict(kwargs)))
        return await real_exec(*args, **kwargs)

    def posix_spawn(path, argv, env, **kwargs):
        seen["posix_spawn"].append((os.fsdecode(path), [os.fsdecode(arg) for arg in argv]))
        return real_spawn(path, argv, env, **kwargs)

    def fork_exec(*args):
        seen["fork_exec"].append(args)
        return real_fork(*args)

    assert subprocess._USE_POSIX_SPAWN, "this interpreter never uses posix_spawn"
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(os, "posix_spawn", posix_spawn)
    monkeypatch.setattr(subprocess, "_fork_exec", fork_exec)
    return seen


@pytest.fixture
def fake_path(tmp_path, monkeypatch):
    """A temp bin directory first on PATH; the short ssh control dir keeps multiplexing on."""
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    control = tempfile.mkdtemp(prefix="v2ps-", dir="/tmp")
    monkeypatch.setenv(machines.SSH_CONTROL_DIR_ENV, control)
    yield bindir
    shutil.rmtree(control, ignore_errors=True)


def assert_posix_spawned(spawns, fake: Path, argv: list[str]) -> None:
    """One spawn: posix_spawn of the resolved fake, argv byte-for-byte, no fork."""
    assert spawns["fork_exec"] == []
    assert spawns["posix_spawn"] == [(str(fake), argv)]
    (exec_argv, kwargs), = spawns["exec"]
    assert exec_argv == argv
    assert kwargs["executable"] == str(fake)
    assert kwargs["close_fds"] is False
    assert not set(FORBIDDEN_POPEN_OPTIONS) & set(kwargs)
    assert [call["argv"] for call in calls(fake)] == [argv[1:]]


# -- each site takes posix_spawn with an unchanged argv --------------------------------------

TMUX_COMMANDS = [
    ("list-panes", "-t", "=seat:", "-F", "#{pane_pid}"),
    ("capture-pane", "-p", "-J", "-t", "=seat:", "-S", "-200"),
    ("load-buffer", "-b", "pentacle-buf", "/tmp/paste file"),
    ("paste-buffer", "-b", "pentacle-buf", "-t", "=seat:", "-d", "-p"),
    ("send-keys", "-t", "=seat:", "Enter"),
]


@pytest.mark.parametrize("command", TMUX_COMMANDS, ids=lambda command: command[0])
def test_local_tmux_run_posix_spawns_resolved_tmux(command, fake_path, spawns):
    fake = fake_bin(fake_path, "tmux", "out\n")
    assert asyncio.run(Tmux().run(*command)) == (0, "out\n")
    assert_posix_spawned(spawns, fake, ["tmux", *command])


def test_local_tmux_run_with_stdin_keeps_payload(fake_path, spawns):
    fake = fake_bin(fake_path, "tmux")
    assert asyncio.run(Tmux().run("load-buffer", "-b", "buf", "-", stdin=b"payload \xe2\x9c\x93")) == (0, "")
    assert_posix_spawned(spawns, fake, ["tmux", "load-buffer", "-b", "buf", "-"])
    assert calls(fake)[0]["stdin"] == "payload \u2713"


@pytest.mark.parametrize("command", TMUX_COMMANDS, ids=lambda command: command[0])
def test_remote_tmux_run_keeps_the_ssh_wrapped_vector(command, fake_path, spawns):
    fake = fake_bin(fake_path, "ssh")
    expected = machines.ssh_tmux_command("fixture@peer", "tmux", command, ssh_bin="ssh", connect_timeout=5.0)
    assert asyncio.run(Tmux(ssh_target="fixture@peer").run(*command)) == (0, "")
    assert_posix_spawned(spawns, fake, expected)
    assert expected[0] == "ssh" and expected[-1].split()[0] == "tmux"


@pytest.mark.parametrize("argv", [("ps", "-eo", "pid=,ppid="), ("ssh", "-o", "BatchMode=yes", "peer", "true")],
                         ids=["ps", "ssh"])
def test_exec_posix_spawns_resolved_executable(argv, fake_path, spawns):
    fake = fake_bin(fake_path, argv[0], "row\n")
    assert asyncio.run(tmux_transport._exec(*argv)) == (0, "row\n")
    assert_posix_spawned(spawns, fake, list(argv))


def test_process_record_posix_spawns_resolved_ps(fake_path, spawns):
    pid = os.getpid()
    fake = fake_bin(fake_path, "ps", f"{pid} {os.getuid()} Mon Oct  5 12:00:00 2026 /fixture/provider --flag\n")
    record = asyncio.run(prockill.process_record(str(pid)))
    assert record["pid"] == pid and record["command"] == "/fixture/provider --flag"
    assert record["start_id"] == "Mon Oct 5 12:00:00 2026"
    assert_posix_spawned(spawns, fake, ["ps", "-ww", "-p", str(pid), "-o", "pid=,uid=,lstart=,command="])


def test_bounded_exec_posix_spawns_resolved_ssh(fake_path, spawns):
    fake = fake_bin(fake_path, "ssh", "Master running (pid=4242)\n")
    argv = ["ssh", "-S", "/tmp/cm-fixture.sock", "-O", "check", "fixture@peer"]
    assert asyncio.run(hosts._bounded_exec(*argv, timeout=10.0)) == (0, "Master running (pid=4242)\n", False)
    assert_posix_spawned(spawns, fake, argv)


# -- the lookup happens at call time ----------------------------------------------------------

def test_path_change_between_calls_is_honoured(tmp_path, monkeypatch, spawns):
    first, second = fake_bin(tmp_path / "first", "tmux"), fake_bin(tmp_path / "second", "tmux")
    tmux = Tmux()
    monkeypatch.setenv("PATH", str(first.parent) + os.pathsep + os.environ["PATH"])
    asyncio.run(tmux.run("list-sessions"))
    monkeypatch.setenv("PATH", str(second.parent) + os.pathsep + os.environ["PATH"])
    asyncio.run(tmux.run("list-sessions"))
    assert [path for path, _ in spawns["posix_spawn"]] == [str(first), str(second)]
    assert len(calls(first)) == len(calls(second)) == 1


def test_isolate_tmux_wrapper_wins_and_keeps_its_socket(tmp_path, monkeypatch, spawns):
    # The fake stands in for the system tmux behind the isolation wrapper.
    fake = fake_bin(tmp_path / "system-bin", "tmux")
    monkeypatch.setenv("PATH", str(fake.parent) + os.pathsep + os.environ["PATH"])
    wrapper, _socket = isolate_tmux(tmp_path, monkeypatch)
    asyncio.run(Tmux().run("list-panes", "-a"))
    assert spawns["posix_spawn"] == [(wrapper, ["tmux", "list-panes", "-a"])]
    (argv,) = [call["argv"] for call in calls(fake)]
    assert argv[0] == "-L" and argv[1].startswith("pentacle-test-")
    assert argv[2:] == ["-f", "/dev/null", "list-panes", "-a"]


# -- an unresolved name keeps today's call ----------------------------------------------------

def test_unresolved_name_keeps_the_bare_call_at_every_site(tmp_path, monkeypatch, spawns):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert prockill.spawn_options(["tmux", "list-panes"]) == {}
    with pytest.raises(VerbError) as failed:
        asyncio.run(Tmux().run("list-panes"))
    assert failed.value.code == "tmux_failed"
    assert asyncio.run(tmux_transport._exec("ps", "-eo", "pid=")) == (127, "executable not found: ps")
    assert asyncio.run(prockill.process_record("1")) is None
    assert asyncio.run(hosts._bounded_exec("ssh", "-O", "check", "peer", timeout=5.0)) == (127, "", False)
    assert [argv for argv, _ in spawns["exec"]] == [
        ["tmux", "list-panes"], ["ps", "-eo", "pid="],
        ["ps", "-ww", "-p", "1", "-o", "pid=,uid=,lstart=,command="], ["ssh", "-O", "check", "peer"]]
    assert all("executable" not in kwargs and "close_fds" not in kwargs for _, kwargs in spawns["exec"])
    assert spawns["posix_spawn"] == []


# -- descriptors a posix_spawned child inherits -----------------------------------------------

@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_child_sees_only_its_stdio_inside_the_fixture_daemon(tmp_path, spawns, host):
    from main import assemble_server, assemble_sessions
    from store import Store

    probe = ["/bin/ls", "/dev/fd"]
    real_exec = asyncio.create_subprocess_exec  # the spy; it delegates to the real one

    async def today_default_listing() -> set[str]:
        proc = await real_exec(*probe, stdin=asyncio.subprocess.DEVNULL,
                               stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
        assert proc.returncode == 0
        return set(out.decode().split())

    async def new_path_listing() -> set[str]:
        before = len(spawns["posix_spawn"])
        rc, out = await tmux_transport._exec(*probe)
        assert rc == 0
        assert spawns["posix_spawn"][before:] == [(probe[0], probe)]
        assert spawns["exec"][-1][1]["close_fds"] is False
        return set(out.split())

    store = Store(str(tmp_path / "fixture.sqlite3"))
    store.start()
    socket_dir = tempfile.mkdtemp(prefix="v2fd-", dir="/tmp")
    journal = tmp_path / "reader.log"
    journal.write_text("fixture\n")

    async def scenario():
        server = assemble_server(store=store, sessions=assemble_sessions(store, local_host="fixture"),
                                 local_host="fixture", host=host, port=0)
        accepted: list[asyncio.StreamWriter] = []
        listener = await asyncio.start_unix_server(lambda _reader, writer: accepted.append(writer),
                                                   path=f"{socket_dir}/d.sock")
        reader, writer = await asyncio.open_unix_connection(f"{socket_dir}/d.sock")
        file_reader = open(journal, "rb")
        try:
            await server.bind(start_serving=False)
            while not accepted:
                await asyncio.sleep(0.01)
            assert not reader.at_eof()
            baseline = await today_default_listing()
            inherited = await new_path_listing()
            # Positive control: a descriptor marked inheritable does reach the child.
            os.set_inheritable(file_reader.fileno(), True)
            leaked = await new_path_listing()
            return baseline, inherited, leaked, str(file_reader.fileno())
        finally:
            file_reader.close()
            writer.close()
            for peer in accepted:
                peer.close()
            listener.close()
            await listener.wait_closed()
            await server.close()

    try:
        baseline, inherited, leaked, control = asyncio.run(scenario())
    finally:
        store.stop()
        shutil.rmtree(socket_dir, ignore_errors=True)
    assert {"0", "1", "2"} <= inherited
    assert inherited == baseline
    assert control in leaked and control not in inherited
