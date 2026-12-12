"""The checkout's fleet CLI against the real WebSocket dispatch and store."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import signal
import sys
import time

from gate_queue import _descends, snapshot_processes
from main import assemble_server, assemble_sessions
from store import STREAM_TOKEN_HASH_VERSION, Store


STREAM = "fixture:worker"
TOKEN = "disposable-gate-smoke-token"
ROOT = Path(__file__).resolve().parents[4]
CHILD = """import os, pathlib, sys, time
prefix, duration, code = sys.argv[1:]
pathlib.Path(prefix + ".started").write_text(os.environ["PENTACLE_GATE_WINDOW"])
if duration == "wait":
    while not pathlib.Path(prefix + ".continue").exists():
        time.sleep(0.03)
else:
    time.sleep(float(duration))
pathlib.Path(prefix + ".ended").touch()
sys.exit(int(code))
"""


async def until(read, *, timeout=10):
    async with asyncio.timeout(timeout):
        while not (value := await read()):
            await asyncio.sleep(0.04)
        return value


class SocketHarness:
    def __init__(self, root):
        self.root = root
        self.store = Store(str(root / "sessions.db"))
        self.port = 0
        self.launchers = []
        self.offset = 0
        self.server = None
        self.cli = root / "agent-orch"
        self.cli.write_text(f"#!{sys.executable}\nfrom agent_orch.cli import main\nraise SystemExit(main())\n")
        self.cli.chmod(0o700)

    def clock(self):
        return time.time() + self.offset

    def processes(self):
        table = snapshot_processes()
        # The canonical gate under test may itself match the reserved process
        # list. Observe only the subprocesses this smoke test owns.
        return {pid: proc for pid, proc in table.items() if _descends(table, pid, os.getpid())}

    async def restart(self):
        await self.server.close()
        self.server = None
        assert self.store.stop()
        self.store = Store(str(self.root / "sessions.db"))
        self.store.start()
        await self.bind()

    async def bind(self):
        sessions = assemble_sessions(self.store, local_host="fixture")
        await sessions.refresh()
        self.server = assemble_server(host="127.0.0.1", port=self.port, store=self.store,
                                      sessions=sessions, local_host="fixture")
        self.server.gate_queue.snapshot = self.processes
        self.server.gate_queue.clock = self.clock
        self.server.gate_queue.started_at = self.clock()
        self.server.gate_queue.host_sample = lambda: {
            "fixture": {"cpu_load_1m": 0, "sampled_at": self.stamp()},
        }
        self.port = await self.server.bind()

    def stamp(self):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()

    async def __aenter__(self):
        self.store.start()
        try:
            await self.store.open_session("fixture", "worker", provider="codex")
            await self.store.grant_stream_token(
                "fixture", "worker", hashlib.sha256(TOKEN.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION,
            )
            await self.bind()
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, *exc):
        for launcher in self.launchers:
            if launcher.returncode is None:
                with suppress(ProcessLookupError):
                    os.kill(launcher.pid, signal.SIGCONT)
                    launcher.terminate()
            try:
                await asyncio.wait_for(launcher.communicate(), timeout=2)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    launcher.kill()
                await launcher.communicate()
        if self.server is not None:
            await self.server.close()
        assert self.store.stop()

    async def cli_command(self, *args):
        # No inherited provider, seat, operator, or home configuration.
        env = {
            "HOME": str(self.root), "PATH": os.defpath,
            "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "services", ROOT / "services/agent-orch"))),
            "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{self.port}",
            "AGENT_ORCH_HOST_ID": "fixture", "AGENT_ORCH_STREAM_ID": STREAM,
            "AGENT_ORCH_STREAM_TOKEN": TOKEN,
            "PENTACLE_GATE_TEST_POLL_SECONDS": "0.1", "PENTACLE_GATE_TEST_GRACE_SECONDS": "0.12",
        }
        return await asyncio.create_subprocess_exec(
            str(self.cli), *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )

    async def launch(self, name, *, duration=0.3, code=0):
        proc = await self.cli_command(
            "gate", "run", "--spec", name, "--commit", "a" * 40,
            "--expect-seconds", "20", "--max-seconds", "20", "--",
            sys.executable, "-c", CHILD, str(self.root / name), str(duration), str(code),
        )
        self.launchers.append(proc)
        return proc

    async def rows(self):
        return await self.store.submit(lambda conn: [
            dict(row) for row in conn.execute("SELECT * FROM gate_requests ORDER BY asked_at")
        ])

    async def row(self, name):
        return next((row for row in await self.rows() if row["spec"] == name), None)

    async def started(self, name):
        started = self.root / f"{name}.started"
        return started.read_text() if started.exists() else None

    async def wait_for_start(self, name, launcher):
        async def check():
            if started := await self.started(name):
                return started
            if launcher.returncode is not None:
                _, stderr = await launcher.communicate()
                raise AssertionError(f"{name} exited {launcher.returncode}: {stderr.decode()}")
            return None
        return await until(check)

    def finish(self, name):
        (self.root / f"{name}.continue").touch()

    async def exit(self, launcher, expected):
        _, stderr = await asyncio.wait_for(launcher.communicate(), timeout=10)
        assert launcher.returncode == expected, stderr.decode()


def test_feature_read_timeout_recovers_on_same_request(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from store import FeatureReadTimeout

    monkeypatch.setenv("HOME", str(tmp_path))

    async def run():
        async with SocketHarness(tmp_path) as h:
            # Only the queue's routing read stalls. Other server reads stay live.
            store = Mock(wraps=h.store)

            async def stall_once(*args, **kwargs):
                store.read_feature = h.store.read_feature
                raise FeatureReadTimeout("read deadline")

            store.read_feature = stall_once
            monkeypatch.setattr(h.server.gate_queue, "store", store)
            launcher = await h.launch("contention", duration="wait", code=17)
            hold = await h.wait_for_start("contention", launcher)
            assert store.read_feature == h.store.read_feature
            h.finish("contention")
            await h.exit(launcher, 17)
            row, = await h.rows()
            assert row["hold_id"] == hold and row["exit_code"] == 17
    asyncio.run(run())


def test_two_launchers_one_hold_each_and_token_retirement(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def run():
        async with SocketHarness(tmp_path) as h:
            a = await h.launch("first", duration="wait", code=19)
            hold_a = await h.wait_for_start("first", a)
            b = await h.launch("second", duration=0.7)
            await until(lambda: h.row("second"))
            status = await h.cli_command("gate", "status", "--json")
            stdout, stderr = await status.communicate()
            assert status.returncode == 0, stderr
            assert hold_a.encode() in stdout
            assert not await h.started("second")
            await h.store.mark_closed("fixture", "worker", closed_at=h.stamp(), pane_status="pane_dead")
            h.finish("first")
            await h.exit(a, 19)
            hold_b = await h.wait_for_start("second", b)
            assert hold_a != hold_b
            assert (tmp_path / "first.ended").exists()
            await h.exit(b, 0)
            rows = await h.rows()
            assert [row["exit_code"] for row in rows] == [19, 0]
            assert rows[0]["ended_at"] <= rows[1]["started_at"]
            assert [row["hold_id"] for row in rows] == [hold_a, hold_b]
            holds = await h.store.submit(lambda conn: [
                dict(row) for row in conn.execute("SELECT * FROM holds ORDER BY acquired_at")
            ])
            assert [row["id"] for row in holds] == [hold_a, hold_b]
            assert all(row["owner_stream"] == STREAM and row["released_at"] for row in holds)
    asyncio.run(run())


def test_killed_launcher_yields_to_next_poll(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def run():
        async with SocketHarness(tmp_path) as h:
            a = await h.launch("killed", duration=2)
            await h.wait_for_start("killed", a)
            b = await h.launch("successor")
            await until(lambda: h.row("successor"))
            a.kill()
            assert await asyncio.wait_for(a.wait(), timeout=3) == -signal.SIGKILL
            await h.wait_for_start("successor", b)
            assert (await h.row("killed"))["end_cause"] == "process_exit"
            assert (await h.row("killed"))["exit_code"] is None
            await h.exit(b, 0)
            # Reap the owned orphan's short command before leaving the smoke.
            async def orphan_done():
                return (tmp_path / "killed.ended").exists()
            await until(orphan_done)
    asyncio.run(run())


def test_stopped_waiter_yields_and_resumes_in_place(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def run():
        async with SocketHarness(tmp_path) as h:
            current = await h.launch("current", duration="wait")
            await h.wait_for_start("current", current)
            stopped = await h.launch("stopped")
            await until(lambda: h.row("stopped"))
            os.kill(stopped.pid, signal.SIGSTOP)
            waiting = await h.launch("waiting")
            await until(lambda: h.row("waiting"))
            h.offset = 50
            observed_after = h.clock()

            async def current_poll_received():
                return (await h.row("waiting"))["last_poll"] >= observed_after

            await until(current_poll_received)
            h.offset = 95
            h.finish("current")
            await h.exit(current, 0)
            await h.wait_for_start("waiting", waiting)
            assert not await h.started("stopped")
            os.kill(stopped.pid, signal.SIGCONT)
            await h.exit(waiting, 0)
            await h.exit(stopped, 0)
            assert (await h.row("waiting"))["ended_at"] <= (await h.row("stopped"))["started_at"]
    asyncio.run(run())



def test_restart_restores_existing_lease_and_line(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def run():
        async with SocketHarness(tmp_path) as h:
            a = await h.launch("restart-active", duration="wait")
            hold = await h.wait_for_start("restart-active", a)
            b = await h.launch("restart-waiting-one", duration="wait")
            await until(lambda: h.row("restart-waiting-one"))
            c = await h.launch("restart-waiting-two")
            await until(lambda: h.row("restart-waiting-two"))
            await h.restart()
            status = await h.cli_command("gate", "status", "--json")
            output, stderr = await status.communicate()
            assert status.returncode == 0, stderr
            assert hold.encode() in output
            assert b"restart-waiting-one" in output and b"restart-waiting-two" in output
            assert (await h.row("restart-active"))["hold_id"] == hold
            h.finish("restart-active")
            await h.exit(a, 0)
            await h.wait_for_start("restart-waiting-one", b)
            assert not await h.started("restart-waiting-two")
            h.finish("restart-waiting-one")
            await h.exit(b, 0)
            await h.exit(c, 0)
            rows = await h.rows()
            assert len(rows) == 3
            assert len({row["hold_id"] for row in rows}) == 3
            assert rows[0]["ended_at"] <= rows[1]["started_at"] <= rows[1]["ended_at"] <= rows[2]["started_at"]
    asyncio.run(run())
