"""Gate CLI behavior against scripted WebSocket replies and real subprocesses."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
import websockets

from agent_orch import cli
from agent_orch.gate_cli import CANCELLED, REFUSED, TIMED_OUT


ROOT = Path(__file__).resolve().parents[3]
PREFIX = "coordination.queue."


def test_gate_parser_requires_expectation_and_preserves_child_flags():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["gate", "run", "--spec", "fixture", "--commit", "aaaaaaa", "--", "true"])
    with pytest.raises(SystemExit):
        parser.parse_args(["gate", "move", "req", "--first", "--before", "other"])
    options = parser.parse_args([
        "gate", "run", "--spec", "fixture", "--commit", "aaaaaaa", "--expect-seconds", "1",
        "--", "python", "-c", "print(1)", "--child-flag",
    ])
    assert options.max_seconds == 8400
    assert options.gate_command == ["--", "python", "-c", "print(1)", "--child-flag"]
    assert cli.main([
        "gate", "run", "--spec", "fixture", "--commit", "aaaaaaa", "--expect-seconds", "1", "true",
    ]) == 2


async def launch(tmp_path, handler, *command, max_seconds=7, run_args=()):
    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        env = {
            "HOME": str(tmp_path), "PATH": os.defpath,
            "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "services", ROOT / "services/agent-orch"))),
            "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}",
            "AGENT_ORCH_STREAM_ID": "fixture:seat", "AGENT_ORCH_STREAM_TOKEN": "fake-retired-token",
            "AGENT_ORCH_TOKEN": "fake-operator-token",
            "PENTACLE_GATE_TEST_POLL_SECONDS": "0.05", "PENTACLE_GATE_TEST_GRACE_SECONDS": "0.15",
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agent_orch.cli", "gate", "run", "--spec", "fixture", "--commit", "a" * 40,
            "--expect-seconds", "1", "--max-seconds", str(max_seconds), *run_args, "--", *command, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=12)
            return process.returncode, stdout, stderr
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


class ScriptedDaemon:
    def __init__(self, *, poll=None, release=None, ask=None):
        self.poll = poll or (lambda count: {"state": "granted", "hold_id": "hold-fixture"})
        self.release = release or (lambda count: {"released": True})
        self.ask = ask or {"id": "gate-fixture", "secret": "fixture-secret", "state": "waiting"}
        self.requests = []
        self.hellos = []

    async def __call__(self, ws):
        await ws.send(json.dumps({"type": "welcome"}))
        hello = json.loads(await ws.recv())
        self.hellos.append(hello)
        await ws.send(json.dumps({"type": "ready"}))
        request = json.loads(await ws.recv())
        self.requests.append(request)
        action = request["type"].removeprefix(PREFIX)
        count = sum(frame["type"] == request["type"] for frame in self.requests)
        result = {"ask": lambda _: self.ask, "poll": self.poll, "release": self.release}[action](count)
        if result is not None:
            suffix = ".error" if "error_code" in result else ".ok"
            await ws.send(json.dumps({"type": request["type"] + suffix,
                                      "request_id": request["request_id"], **result}))


def test_waits_across_transport_loss_and_retries_release_without_seat_token(tmp_path):
    def poll(count):
        if count == 1:
            return None
        if count == 2:
            return {"state": "waiting"}
        return {"state": "granted", "hold_id": "hold-fixture"}

    daemon = ScriptedDaemon(poll=poll, release=lambda count: None if count == 1 else {"released": True})
    marker = tmp_path / "window"
    child = 'import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(os.environ["PENTACLE_GATE_WINDOW"]); sys.exit(12)'
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, sys.executable, "-c", child, str(marker)))
    assert code == 12, stderr
    assert marker.read_text() == "hold-fixture"
    assert [frame["type"] for frame in daemon.requests] == [
        PREFIX + action for action in ("ask", "poll", "poll", "poll", "release", "release")
    ]
    assert daemon.hellos[0]["stream_token"] == "fake-retired-token"
    assert daemon.requests[0]["pid"] > 0 and daemon.requests[0]["process_start"]
    for frame in daemon.hellos[1:] + daemon.requests[1:]:
        assert {"stream_token", "token", "from_stream_id"}.isdisjoint(frame)
    assert [frame["exit_code"] for frame in daemon.requests[-2:]] == [12, 12]


@pytest.mark.parametrize("stage", ["ask", "poll"])
def test_unsupported_never_executes_waiting_command(tmp_path, stage):
    error = {"error_code": "unsupported_in_v2"}
    daemon = ScriptedDaemon(**({stage: error} if stage == "ask" else {"poll": lambda _: error}))
    marker = tmp_path / "ran"
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, "/usr/bin/touch", str(marker)))
    assert code == REFUSED and b"unsupported_in_v2" in stderr
    assert not marker.exists()


@pytest.mark.parametrize("reason,expected", [("bound", TIMED_OUT), ("cancel", CANCELLED)])
def test_stops_child_process_group_with_term_then_kill(tmp_path, reason, expected):
    ready = tmp_path / "child-ready"
    terminated = tmp_path / "child-term"
    completed = tmp_path / "child-finished"
    child = """import pathlib, signal, sys, time
def stop(*_):
    pathlib.Path(sys.argv[2]).touch()
signal.signal(signal.SIGTERM, stop)
pathlib.Path(sys.argv[1]).touch()
time.sleep(6)
pathlib.Path(sys.argv[3]).touch()
"""

    def poll(count):
        if reason == "cancel" and count > 1 and ready.exists():
            return {"state": "cancelled"}
        return {"state": "granted", "hold_id": "hold-fixture"}

    daemon = ScriptedDaemon(poll=poll)
    code, _, stderr = asyncio.run(launch(
        tmp_path, daemon, sys.executable, "-c", child, str(ready), str(terminated), str(completed),
        max_seconds=1 if reason == "bound" else 7,
    ))
    assert code == expected, stderr
    assert ready.exists() and terminated.exists() and not completed.exists()
    assert daemon.requests[-1]["exit_code"] == expected


def test_cancellation_while_waiting_does_not_spawn_or_release(tmp_path):
    daemon = ScriptedDaemon(poll=lambda _: {"state": "cancelled"})
    marker = tmp_path / "ran"
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, "/usr/bin/touch", str(marker)))
    assert code == CANCELLED, stderr
    assert not marker.exists()
    assert [frame["type"] for frame in daemon.requests] == [PREFIX + "ask", PREFIX + "poll"]


def test_peer_run_host_and_profile_reach_ask_and_the_child(tmp_path):
    daemon = ScriptedDaemon()
    marker = tmp_path / "env"
    child = ('import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text('
             'os.environ["PENTACLE_GATE_WINDOW"] + " " + os.environ.get("PENTACLE_GATE_HOST", "-"))')
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, sys.executable, "-c", child, str(marker),
                                         run_args=("--host", "peerbox", "--profile", "v2-merge-capacity")))
    assert code == 0, stderr
    ask = daemon.requests[0]
    assert (ask["run_host"], ask["profile"]) == ("peerbox", "v2-merge-capacity")
    assert marker.read_text() == "hold-fixture peerbox"


def test_local_run_sends_no_run_host_and_no_host_env(tmp_path):
    daemon = ScriptedDaemon()
    marker = tmp_path / "env"
    child = 'import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(os.environ.get("PENTACLE_GATE_HOST", "-"))'
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, sys.executable, "-c", child, str(marker)))
    assert code == 0, stderr
    assert {"run_host", "profile"}.isdisjoint(daemon.requests[0])
    assert marker.read_text() == "-"


@pytest.mark.parametrize("argv,fields", [
    (["gate", "status", "--host", "peerbox"], {"host": "peerbox"}),
    (["gate", "status", "--id", "gate-x"], {"id": "gate-x"}),
    (["gate", "status"], {}),
    (["gate", "quiet", "add", "--daily", "15:00-16:00", "--reason", "r", "--host", "peerbox"],
     {"daily": "15:00-16:00", "reason": "r", "host": "peerbox"}),
])
def test_control_host_and_id_fields(monkeypatch, argv, fields):
    from agent_orch import gate_cli
    sent = []

    async def capture(config, payload, timeout):
        sent.append(payload)
        return {"ok": True}

    monkeypatch.setattr(gate_cli, "coordination_once", capture)
    monkeypatch.setattr(gate_cli, "env_stream_id", lambda: None)
    monkeypatch.setattr(gate_cli, "resolve_outbound_identity", lambda actor: SimpleNamespace(kind="service"))
    args = cli.build_parser().parse_args(argv)
    asyncio.run(gate_cli._control(object(), args))
    payload = {k: v for k, v in sent[0].items() if k not in {"type", "request_id"}}
    assert payload == fields
