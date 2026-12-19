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
             "exec('async def go():\\n async with local_barrier(store,claim):\\n  await Tmux(bin_path=exe).run(\\\"send-keys\\\", timeout=3)'); "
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
    receiver = ("import pathlib,sys; line=sys.stdin.readline(); "
                "pathlib.Path(sys.argv[1]).write_text(line)")
    subprocess.run([tmux, "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "target",
                    sys.executable, "-u", "-c", receiver, str(ack)], check=True, capture_output=True)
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


def test_crashed_body_does_not_contaminate_next_submission(tmp_path):
    """A receiver must never read a canceled body's bytes as a later input."""
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("tmux unavailable")
    socket = "threads-draft-" + uuid.uuid4().hex[:12]
    ack = tmp_path / "receiver-ack"
    receiver = ("import pathlib,sys; line=sys.stdin.readline(); "
                "pathlib.Path(sys.argv[1]).write_text(line)")
    subprocess.run([tmux, "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "target",
                    sys.executable, "-u", "-c", receiver, str(ack)], check=True, capture_output=True)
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
        assert ack.read_text() == "control\n", "a later input submitted the abandoned draft"
    finally:
        subprocess.run([tmux, "-L", socket, "kill-server"], capture_output=True)
