"""Local transport fences retain ownership across a dead parent process."""

import asyncio
import fcntl
import hashlib
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time
import uuid

import pytest

from thread_public_transport import local_barrier


_RECEIVER_ACK = """import os
import pathlib
import sys

def publish_ack(path, text):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.replace(temporary, path)

out = pathlib.Path(sys.argv[1])
"""
_LINE_RECEIVER = _RECEIVER_ACK + "publish_ack(out, sys.stdin.readline())\n"
_STREAM_RECEIVER = _RECEIVER_ACK + """text = ""
for line in sys.stdin:
    text += line
    publish_ack(out, text)
"""


@pytest.mark.parametrize("local_first", [True, False])
def test_child_retains_both_nested_barriers(tmp_path, local_first):
    from contextlib import AsyncExitStack
    from thread_public_transport import ACTIVE_FDS, dispatch_barrier

    store = tmp_path / "sessions.db"
    claim = {"stream_id": "localhost:lead", "request_id": "nested"}
    guard = Path(__file__).resolve().parents[1] / "thread_public_send_guard.py"

    async def prove():
        initial = ACTIVE_FDS.get()
        async with AsyncExitStack() as outer:
            if local_first:
                local = await outer.enter_async_context(local_barrier(store, claim))
            else:
                directory = outer.enter_context(dispatch_barrier(store))
            inherited = ACTIVE_FDS.get()
            async with AsyncExitStack() as inner:
                if local_first:
                    directory = inner.enter_context(dispatch_barrier(store))
                else:
                    local = await inner.enter_async_context(local_barrier(store, claim))
                stat = os.fstat(local)
                identity = stat.st_dev, stat.st_ino
                fds = ACTIVE_FDS.get()
                child = subprocess.Popen(
                    [sys.executable, guard, ",".join(map(str, fds)), "10",
                     sys.executable, "-c", "import sys; sys.stdin.read()"],
                    pass_fds=fds, stdin=subprocess.PIPE)
            restored = ACTIVE_FDS.get()
        try:
            assert restored == inherited and ACTIVE_FDS.get() == initial
            with pytest.raises(BlockingIOError):
                with dispatch_barrier(store, exclusive=True):
                    pytest.fail("child lost the directory lock")
            with pytest.raises(ValueError, match="thread_public_append_fence_busy"):
                async with local_barrier(store, claim, create=False, expected=identity, timeout=0):
                    pytest.fail("child lost the request lock")
        finally:
            child.stdin.close()
            assert child.wait(timeout=15) == 0
        with dispatch_barrier(store, exclusive=True) as released:
            assert released == directory
        async with local_barrier(store, claim, create=False, expected=identity, timeout=0):
            pass

    asyncio.run(prove())


def test_recovery_waits_for_orphan_before_no_late_input(tmp_path):
    claim = {"stream_id": "localhost:lead", "request_id": "guard-test"}
    root = tmp_path / "thread-public-transport-locks"
    root.mkdir(mode=0o700)
    key = hashlib.sha256((claim["stream_id"] + "\0" + claim["request_id"]).encode()).hexdigest()
    lock = root / key
    ready, gate, enter = (tmp_path / name for name in ("ready", "gate", "enter"))
    guard = Path(__file__).resolve().parents[1] / "thread_public_send_guard.py"
    sender = ("import pathlib,sys,time; ready,gate,enter=map(pathlib.Path,sys.argv[1:]); "
              "ready.write_text('ready'); "
              "exec('while not gate.exists():\\n time.sleep(0.01)'); enter.write_text('enter')")
    owner = ("import fcntl,os,pathlib,subprocess,sys,time; "
             "lock,guard,ready,gate,enter,sender=sys.argv[1:]; "
             "fd=os.open(lock,os.O_RDWR|os.O_CREAT,0o600); fcntl.flock(fd,fcntl.LOCK_EX); "
             "subprocess.Popen([sys.executable,guard,str(fd),'3',sys.executable,'-c',sender,ready,gate,enter],pass_fds=(fd,)); "
             "exec('while not pathlib.Path(ready).exists():\\n time.sleep(0.01)'); "
             "print('ready',flush=True); time.sleep(30)")
    proc = subprocess.Popen([sys.executable, "-c", owner, str(lock), str(guard), str(ready), str(gate), str(enter), sender],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([proc.stdout], [], [], 3)[0], "owner failed to start guarded child"
        assert proc.stdout.readline().strip() == "ready"
        info = lock.stat()
        proc.kill()
        proc.wait(timeout=3)

        async def prove():
            with pytest.raises(ValueError, match="thread_public_append_fence_busy"):
                async with local_barrier(tmp_path / "sessions.db", claim, create=False,
                                         expected=(info.st_dev, info.st_ino), timeout=0.15):
                    pass
            gate.write_text("go")
            async with local_barrier(tmp_path / "sessions.db", claim, create=False,
                                     expected=(info.st_dev, info.st_ino), timeout=3):
                assert enter.read_text() == "enter"
                await asyncio.sleep(0.15)
                assert enter.read_text() == "enter"

        asyncio.run(prove())
    finally:
        gate.touch(exist_ok=True)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        proc.stdout.close()
        proc.stderr.close()


def test_guard_times_out_child_and_releases_inherited_lock(tmp_path):
    lock = tmp_path / "guard.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    guard = Path(__file__).resolve().parents[1] / "thread_public_send_guard.py"
    started = time.monotonic()
    proc = subprocess.Popen([sys.executable, str(guard), str(fd), "0.2", sys.executable, "-c", "import time; time.sleep(30)"],
                            pass_fds=(fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(fd)
    assert proc.wait(timeout=3) == 124
    assert time.monotonic() - started < 3
    check = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(check)


def test_replaced_lock_inode_does_not_prove_quiescence(tmp_path):
    claim = {"stream_id": "localhost:lead", "request_id": "replace-test"}

    async def prove():
        async with local_barrier(tmp_path / "sessions.db", claim) as fd:
            original = os.fstat(fd)
            root = tmp_path / "thread-public-transport-locks"
            name = hashlib.sha256((claim["stream_id"] + "\0" + claim["request_id"]).encode()).hexdigest()
            path = root / name
            path.rename(root / "old-inode")
            path.touch(mode=0o600)
            with pytest.raises(ValueError, match="thread_public_append_fence_invalid"):
                async with local_barrier(tmp_path / "sessions.db", claim, create=False,
                                         expected=(original.st_dev, original.st_ino), timeout=0.1):
                    pass

    asyncio.run(prove())


def test_actual_tmux_run_wrapper_keeps_barrier_after_owner_is_killed(tmp_path):
    claim = {"stream_id": "localhost:lead", "request_id": "tmux-wrapper"}
    ready, gate, enter = (tmp_path / name for name in ("ready", "gate", "enter"))
    fake = tmp_path / "fake-tmux"
    fake.write_text(f"#!{sys.executable}\n" +
                    "import pathlib,time\n" +
                    f"ready=pathlib.Path({str(ready)!r}); gate=pathlib.Path({str(gate)!r}); enter=pathlib.Path({str(enter)!r})\n" +
                    "ready.write_text('ready')\nwhile not gate.exists(): time.sleep(0.01)\nenter.write_text('enter')\n")
    fake.chmod(0o700)
    service = Path(__file__).resolve().parents[1]
    owner = ("import asyncio,json,sys; from thread_public_transport import local_barrier; from tmux_transport import Tmux; "
             "store,claim,exe=sys.argv[1:]; claim=json.loads(claim); "
             "exec('async def go():\\n async with local_barrier(store,claim):\\n  await Tmux(bin_path=exe).run(\\\"send-keys\\\", \\\"-t\\\", \\\"=lead:\\\", timeout=3)'); "
             "asyncio.run(go())")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join((str(service), str(service.parent), env.get("PYTHONPATH", "")))
    proc = subprocess.Popen([sys.executable, "-c", owner, str(tmp_path / "sessions.db"),
                             __import__("json").dumps(claim), str(fake)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
    try:
        deadline = time.monotonic() + 3
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "actual Tmux.run wrapper did not start its guarded child"
        name = hashlib.sha256((claim["stream_id"] + "\0" + claim["request_id"]).encode()).hexdigest()
        lock = tmp_path / "thread-public-transport-locks" / name
        info = lock.stat()
        proc.kill()
        proc.wait(timeout=3)

        async def prove():
            with pytest.raises(ValueError, match="thread_public_append_fence_busy"):
                async with local_barrier(tmp_path / "sessions.db", claim, create=False,
                                         expected=(info.st_dev, info.st_ino), timeout=0.15):
                    pass
            gate.write_text("go")
            async with local_barrier(tmp_path / "sessions.db", claim, create=False,
                                     expected=(info.st_dev, info.st_ino), timeout=3):
                assert enter.read_text() == "enter"
                await asyncio.sleep(0.15)
                assert enter.read_text() == "enter"

        asyncio.run(prove())
    finally:
        gate.touch(exist_ok=True)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        proc.stderr.close()


def test_real_isolated_tmux_enter_finishes_before_recovery_barrier(tmp_path):
    import json

    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("tmux unavailable")
    socket = "threads-guard-" + uuid.uuid4().hex[:12]
    claim = {"stream_id": "localhost:lead", "request_id": "real-tmux"}
    ready, gate = tmp_path / "ready", tmp_path / "gate"
    fake = tmp_path / "guarded-tmux"
    fake.write_text(f"#!{sys.executable}\n" +
                    "import os,pathlib,sys,time\n" +
                    f"ready=pathlib.Path({str(ready)!r}); gate=pathlib.Path({str(gate)!r})\n" +
                    "if sys.argv[-1]=='Enter':\n ready.write_text('ready')\n while not gate.exists(): time.sleep(0.01)\n" +
                    f"os.execv({tmux!r},[{tmux!r},'-L',{socket!r},*sys.argv[1:]])\n")
    fake.chmod(0o700)
    subprocess.run([tmux, "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "target", "/bin/cat"],
                   check=True, capture_output=True)
    service = Path(__file__).resolve().parents[1]
    owner = ("import asyncio,json,sys; from thread_public_transport import local_barrier; from tmux_transport import Tmux; "
             "store,claim,exe=sys.argv[1:]; claim=json.loads(claim); "
             "exec('async def go():\\n async with local_barrier(store,claim):\\n  t=Tmux(bin_path=exe)\\n  await t.run(\\\"send-keys\\\",\\\"-t\\\",\\\"=target:\\\",\\\"-l\\\",\\\"unique-test-input\\\",timeout=3)\\n  await t.run(\\\"send-keys\\\",\\\"-t\\\",\\\"=target:\\\",\\\"Enter\\\",timeout=3)'); "
             "asyncio.run(go())")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join((str(service), str(service.parent), env.get("PYTHONPATH", "")))
    proc = subprocess.Popen([sys.executable, "-c", owner, str(tmp_path / "sessions.db"), json.dumps(claim), str(fake)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
    try:
        deadline = time.monotonic() + 3
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "guarded Enter did not reach its controlled pause"
        name = hashlib.sha256((claim["stream_id"] + "\0" + claim["request_id"]).encode()).hexdigest()
        lock = tmp_path / "thread-public-transport-locks" / name
        info = lock.stat()
        proc.kill()
        proc.wait(timeout=3)

        async def prove():
            with pytest.raises(ValueError, match="thread_public_append_fence_busy"):
                async with local_barrier(tmp_path / "sessions.db", claim, create=False,
                                         expected=(info.st_dev, info.st_ino), timeout=0.15):
                    pass
            gate.write_text("go")
            async with local_barrier(tmp_path / "sessions.db", claim, create=False,
                                     expected=(info.st_dev, info.st_ino), timeout=3):
                capture = [tmux, "-L", socket, "capture-pane", "-p", "-t", "=target:"]
                before = subprocess.run(capture, check=True, capture_output=True, text=True).stdout
                assert "unique-test-input" in before
                await asyncio.sleep(0.2)
                after = subprocess.run(capture, check=True, capture_output=True, text=True).stdout
                assert after == before

        asyncio.run(prove())
    finally:
        gate.touch(exist_ok=True)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        proc.stderr.close()
        subprocess.run([tmux, "-L", socket, "kill-server"], capture_output=True)


def test_unlinked_witness_does_not_imply_original_holder_is_gone(tmp_path):
    claim = {"stream_id": "localhost:lead", "request_id": "unlinked-inode"}
    name = hashlib.sha256((claim["stream_id"] + "\0" + claim["request_id"]).encode()).hexdigest()
    path = tmp_path / "thread-public-transport-locks" / name

    async def prove():
        async with local_barrier(tmp_path / "sessions.db", claim) as original:
            before = os.fstat(original)
            path.unlink()
            assert os.fstat(original).st_nlink == 0
            async with local_barrier(tmp_path / "sessions.db", claim) as replacement:
                after = os.fstat(replacement)
                assert (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)

    asyncio.run(prove())


def test_queued_tmux_input_does_not_arrive_after_guarded_client_dies(tmp_path):
    """The receiver, not terminal echo, decides whether Enter arrived."""
    import shlex

    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("tmux unavailable")
    socket = "threads-queue-" + uuid.uuid4().hex[:12]
    signal_name = "threads-gate-" + uuid.uuid4().hex[:12]
    ready, ack = tmp_path / "queued", tmp_path / "receiver-ack"
    subprocess.run([tmux, "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "target",
                    sys.executable, "-u", "-c", _LINE_RECEIVER, str(ack)], check=True, capture_output=True)
    guard = Path(__file__).resolve().parents[1] / "thread_public_send_guard.py"
    claim = {"stream_id": "localhost:lead", "request_id": "server-queue"}
    proc = None
    try:
        async def prove():
            nonlocal proc
            async with local_barrier(tmp_path / "sessions.db", claim) as fd:
                args = [sys.executable, str(guard), str(fd), "0.8", tmux, "-L", socket,
                        "run-shell", "touch " + shlex.quote(str(ready)), ";",
                        "wait-for", signal_name, ";", "send-keys", "-t", "=target:", "-l", "late-input", ";",
                        "send-keys", "-t", "=target:", "Enter"]
                proc = subprocess.Popen(args, pass_fds=(fd,), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 3
                while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                assert ready.exists(), "tmux never queued the controlled server command"
            await asyncio.to_thread(proc.wait, 3)
            assert proc.returncode == 124, "guard did not terminate the blocked client"
            async with local_barrier(tmp_path / "sessions.db", claim, create=False, timeout=3):
                subprocess.run([tmux, "-L", socket, "wait-for", "-S", signal_name], check=True, capture_output=True)
                await asyncio.sleep(0.3)
                assert not ack.exists(), "tmux server delivered input after the lock was released"
                subprocess.run([tmux, "-L", socket, "send-keys", "-t", "=target:", "-l", "control"], check=True, capture_output=True)
                subprocess.run([tmux, "-L", socket, "send-keys", "-t", "=target:", "Enter"], check=True, capture_output=True)
                deadline = time.monotonic() + 3
                while not ack.exists() and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                assert ack.read_text() == "control\n", "receiver did not acknowledge the control input"
        asyncio.run(prove())
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            proc.stderr.close()
        subprocess.run([tmux, "-L", socket, "kill-server"], capture_output=True)


def test_unguarded_receiver_retains_abandoned_draft(tmp_path):
    """Negative control for the service test below. Raw line input is unsafe."""
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("tmux unavailable")
    socket = "threads-draft-" + uuid.uuid4().hex[:12]
    ack = tmp_path / "receiver-ack"
    subprocess.run([tmux, "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "target",
                    sys.executable, "-u", "-c", _LINE_RECEIVER, str(ack)], check=True, capture_output=True)
    try:
        # Model a successful physical body write followed by sender death before
        # Enter. The app's line discipline may retain the body after quiescence.
        subprocess.run([tmux, "-L", socket, "set-buffer", "-b", "draft", "abandoned"], check=True, capture_output=True)
        subprocess.run([tmux, "-L", socket, "paste-buffer", "-b", "draft", "-t", "=target:", "-d", "-p"],
                       check=True, capture_output=True)
        subprocess.run([tmux, "-L", socket, "send-keys", "-t", "=target:", "-l", "control"], check=True, capture_output=True)
        subprocess.run([tmux, "-L", socket, "send-keys", "-t", "=target:", "Enter"], check=True, capture_output=True)
        deadline = time.monotonic() + 3
        while not ack.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ack.read_text() == "abandonedcontrol\n", "fixture did not reproduce the unguarded draft hazard"
    finally:
        subprocess.run([tmux, "-L", socket, "kill-server"], capture_output=True)


@pytest.mark.parametrize("interrupted", [True, False])
def test_public_service_isolates_draft_at_real_receiver(tmp_path, monkeypatch, interrupted):
    """Exercise the service's real transport against a disposable line reader."""
    from test_assistant_composite_addressing import _run, SEAT_A, SEAT_B
    from test_thread_direct import native_event, OPERATOR, prepare
    from test_thread_registry import command
    from tmux_transport import Tmux

    executable = shutil.which("tmux")
    if not executable:
        pytest.skip("tmux unavailable")
    monkeypatch.chdir(tmp_path)
    socket = "test-thread-receiver-" + uuid.uuid4().hex
    lead_name = SEAT_B.split(":", 1)[1]
    ack = tmp_path / "ack"
    base = [executable, "-L", socket, "-f", "/dev/null"]
    class TestTransport(Tmux):
        def _argv(self, args):
            return [*base, *args]

        async def run(self, *args, **kwargs):
            result = await super().run(*args, **kwargs)
            if interrupted and not written and args[0] == "paste-buffer" and result[0] == 0:
                written.append(True)
                raise asyncio.CancelledError()
            return result

    written = []
    transport = TestTransport()
    submitted = []
    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        thread = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", thread, stream=SEAT_B)
        args = {"thread_id": thread, "request_id": "interrupted-real", "expected_lead": view["lead"], "input": "abandoned"}

        async def paste(name, text, **kwargs):
            assert name == lead_name
            submitted.append(text)
            await transport.paste(name, text, **kwargs)
            async with asyncio.timeout(4):
                while not ack.exists() or not ack.read_text().endswith("\n"):
                    await asyncio.sleep(0.01)
            line = ack.read_text().splitlines()[-1]
            await native_event(h, SEAT_B, line, "user", f"input-{len(submitted)}")

        monkeypatch.setattr(h.tmux, "paste", paste)
        if interrupted:
            with pytest.raises(asyncio.CancelledError):
                await ledger.request("thread.append", args, OPERATOR)
            assert written == [True]
            await ledger.initialize()
            result = await h.comms.send({"stream_id": SEAT_B, "request_id": "ordinary-control",
                                         "text": "control", "_auth_context": OPERATOR})
            assert not ack.exists(), ack.read_bytes()
            assert result["reason"] == "thread_receiver_pending"
            assert submitted == ["abandoned"]
            assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        else:
            assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
            assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
            assert ack.read_text() == "abandoned\n"
            assert submitted == ["abandoned"]

    subprocess.run([*base, "new-session", "-d", "-s", lead_name, sys.executable, "-u", "-c", _STREAM_RECEIVER, str(ack)],
                   check=True, capture_output=True)
    try:
        _run(tmp_path, journey, front_desk=True)
    finally:
        subprocess.run([*base, "kill-server"], capture_output=True)
