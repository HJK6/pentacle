"""Gate CLI behavior against scripted WebSocket replies and real subprocesses."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import sys
from types import SimpleNamespace

import pytest
import websockets

from agent_orch import cli, gate_cli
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


async def run_cli(tmp_path, handler, *argv, started=None):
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
            sys.executable, "-m", "agent_orch.cli", "gate", *argv, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        helper = asyncio.create_task(started(process)) if started else None
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=12)
            return process.returncode, stdout, stderr
        finally:
            if helper:
                helper.cancel()
            if process.returncode is None:
                process.kill()
                await process.wait()


async def launch(tmp_path, handler, *command, max_seconds=7, run_args=(), started=None):
    return await run_cli(tmp_path, handler, "run", "--spec", "fixture", "--commit", "a" * 40,
                         "--expect-seconds", "1", "--max-seconds", str(max_seconds), *run_args, "--", *command,
                         started=started)


def test_quiet_claim_cli_sends_owner_only_on_add(tmp_path):
    received = []

    async def reply(ws):
        await ws.send(json.dumps({"type": "welcome"}))
        hello = json.loads(await ws.recv())
        assert hello["stream_token"] == "fake-retired-token"
        await ws.send(json.dumps({"type": "ready"}))
        request = json.loads(await ws.recv())
        received.append(request)
        await ws.send(json.dumps({"type": request["type"] + ".ok", "request_id": request["request_id"],
                                  "id": "quiet-fixture"}))

    async def scenario():
        add = await run_cli(tmp_path, reply, "quiet", "add", "--daily", "10:00-10:04",
                            "--reason", "restart", "--owner", "fixture:release")
        remove = await run_cli(tmp_path, reply, "quiet", "remove", "quiet-fixture")
        assert add[0] == remove[0] == 0, (add, remove)

    asyncio.run(scenario())
    add, remove = received
    assert (add["type"], add["owner"], add["daily"]) == (PREFIX + "quiet_add", "fixture:release", "10:00-10:04")
    assert (remove["type"], remove["id"]) == (PREFIX + "quiet_remove", "quiet-fixture")
    assert "owner" not in remove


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
        handler = {"ask": self.ask, "poll": self.poll, "release": self.release}[action]
        result = handler(count) if callable(handler) else handler
        if result is not None:
            suffix = ".error" if "error_code" in result else ".ok"
            await ws.send(json.dumps({"type": request["type"] + suffix,
                                      "request_id": request["request_id"], **result}))


BUSY = {"error_code": "gate_store_busy", "retryable": True, "action_committed": False}


def test_busy_retries_each_phase_without_rebooking_or_losing_exit_code(tmp_path):
    def poll(count):
        if count == 4:
            return {"state": "waiting"}
        if count >= 8:
            return {"state": "granted", "hold_id": "hold-fixture"}
        return BUSY

    daemon = ScriptedDaemon(poll=poll, release=lambda count: BUSY if count == 1 else {"released": True})
    booking = daemon.ask
    daemon.ask = lambda count: BUSY if count == 1 else booking
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, sys.executable, "-c", "raise SystemExit(14)"))
    assert code == 14, stderr
    actions = [frame["type"].removeprefix(PREFIX) for frame in daemon.requests]
    assert actions[:2] == ["ask", "ask"] and actions[-2:] == ["release", "release"]
    assert len(actions) >= 12 and set(actions[2:-2]) == {"poll"}
    assert all(frame["id"] == "gate-fixture" for frame in daemon.requests[2:])
    assert [frame["exit_code"] for frame in daemon.requests[-2:]] == [14, 14]


@pytest.mark.parametrize("stage", ["ask", "poll"])
def test_admission_busy_stays_bounded(tmp_path, stage):
    daemon = ScriptedDaemon(ask=BUSY if stage == "ask" else None, poll=lambda _: BUSY)
    marker = tmp_path / "ran"
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, "/usr/bin/touch", str(marker)))
    assert code == REFUSED and b"gate_store_busy" in stderr and stage.encode() in stderr
    assert not marker.exists()
    actions = [frame["type"].removeprefix(PREFIX) for frame in daemon.requests]
    assert actions == (["ask"] * 4 if stage == "ask" else ["ask"] + ["poll"] * 4)


PEER = ("--host", "peerbox", "--profile", "v2-merge-capacity")
WAIT_FOR = 'import pathlib, sys, time\nwhile not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.02)\nraise SystemExit(13)'


@pytest.mark.parametrize("run_args", [(), PEER], ids=["local", "peer"])
def test_running_child_survives_persistent_busy_in_lease_watch(tmp_path, run_args):
    # Far more consecutive busy replies than the admission bound; the child
    # finishes on its own and keeps its exit code.
    done = tmp_path / "done"

    def poll(count):
        if count == 1:
            return {"state": "granted", "hold_id": "hold-fixture"}
        if count >= 3 + 4 * gate_cli.BUSY_RETRIES:
            done.touch()
        return BUSY

    daemon = ScriptedDaemon(poll=poll)
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, sys.executable, "-c", WAIT_FOR, str(done),
                                         run_args=run_args))
    assert code == 13, stderr
    assert b"gate_store_busy" not in stderr
    actions = [frame["type"].removeprefix(PREFIX) for frame in daemon.requests]
    assert actions[-1] == "release" and daemon.requests[-1]["exit_code"] == 13
    assert actions.count("poll") > 2 + 4 * gate_cli.BUSY_RETRIES


@pytest.mark.parametrize("run_args", [(), PEER], ids=["local", "peer"])
def test_busy_then_recovery_keeps_running(tmp_path, run_args):
    done = tmp_path / "done"

    def poll(count):
        if count == 1:
            return {"state": "granted", "hold_id": "hold-fixture"}
        if count <= 2 + 2 * gate_cli.BUSY_RETRIES:
            return BUSY
        if count >= 6 + 2 * gate_cli.BUSY_RETRIES:
            done.touch()
        return {"state": "granted", "hold_id": "hold-fixture"}

    daemon = ScriptedDaemon(poll=poll)
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, sys.executable, "-c", WAIT_FOR, str(done),
                                         run_args=run_args))
    assert code == 13, stderr
    assert daemon.requests[-1]["exit_code"] == 13


def _sleeper(tmp_path):
    ready = tmp_path / "ready"
    child = "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(6)"
    return ready, (sys.executable, "-c", child, str(ready))


@pytest.mark.parametrize("run_args", [(), PEER], ids=["local", "peer"])
@pytest.mark.parametrize("ending", [
    {"state": "cancelled", "cause": "cancelled"},
    {"error_code": "gate_request_unauthorized"},
    {"error_code": "gate_host_unsupported"},
], ids=["cancelled", "unauthorized", "host_unsupported"])
def test_explicit_cancel_stops_child(tmp_path, run_args, ending):
    ready, command = _sleeper(tmp_path)

    def poll(count):
        if count == 1:
            return {"state": "granted", "hold_id": "hold-fixture"}
        if not ready.exists() or count < 4:
            return BUSY
        return ending

    daemon = ScriptedDaemon(poll=poll)
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, *command, run_args=run_args))
    assert code == CANCELLED, stderr
    assert daemon.requests[-1]["exit_code"] == CANCELLED


@pytest.mark.parametrize("run_args", [(), PEER], ids=["local", "peer"])
@pytest.mark.parametrize("cause,state", [("expired", "cancelled"), ("hold_missing", "cancelled"),
                                         ("process_exit", "cancelled"), ("command_exit", "finished")])
def test_lease_expiry_reported_by_daemon_stops_child(tmp_path, run_args, cause, state):
    ready, command = _sleeper(tmp_path)

    def poll(count):
        if count == 1:
            return {"state": "granted", "hold_id": "hold-fixture"}
        if not ready.exists() or count < 4:
            return BUSY
        return {"id": "gate-fixture", "state": state, "cause": cause, "position": None}

    daemon = ScriptedDaemon(poll=poll)
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, *command, run_args=run_args))
    assert code == CANCELLED, stderr


def test_interrupted_wait_during_busy(tmp_path):
    ready, command = _sleeper(tmp_path)
    daemon = ScriptedDaemon(poll=lambda count: {"state": "granted", "hold_id": "hold-fixture"} if count == 1 else BUSY)

    async def interrupt(process):
        while not ready.exists() or len(daemon.requests) < 6:
            await asyncio.sleep(0.02)
        process.send_signal(signal.SIGINT)

    code, _, stderr = asyncio.run(launch(tmp_path, daemon, *command, started=interrupt))
    assert code == CANCELLED, stderr
    assert daemon.requests[-1]["type"] == PREFIX + "release"
    assert daemon.requests[-1]["exit_code"] == CANCELLED


def test_watch_lease_ignores_busy_and_unreachable_until_daemon_reports_end(monkeypatch):
    replies = iter([BUSY] * 20 + [None] * 5 + [{"state": "granted"}, {"state": "cancelled"}])
    seen = []

    async def follow(config, action, fields, timeout=None):
        reply = next(replies)
        seen.append(reply)
        return reply

    monkeypatch.setattr(gate_cli, "_follow", follow)
    code = asyncio.run(gate_cli._watch_lease(None, {}, asyncio.Event(), 0.001))
    assert code == CANCELLED and len(seen) == 27


@pytest.mark.parametrize("error", [
    {"error_code": "internal_error", "error": "feature read passed its 5.0 s deadline"},
    {"error_code": "gate_request_unauthorized"},
    {"error_code": "gate_host_unsupported"},
    {"error_code": "gate_store_busy"},
    {**BUSY, "action_committed": True},
    {**BUSY, "retryable": False},
])
def test_unconfirmed_or_permanent_errors_are_not_retried(tmp_path, error):
    daemon = ScriptedDaemon(poll=lambda _: error)
    code, _, stderr = asyncio.run(launch(tmp_path, daemon, "/usr/bin/true"))
    assert code == REFUSED and error["error_code"].encode() in stderr
    assert len(daemon.requests) == 2


@pytest.mark.parametrize("response", [None, {**BUSY, "action_committed": True}])
def test_ambiguous_booking_is_never_replayed(tmp_path, response):
    daemon = ScriptedDaemon(ask=lambda _: response)
    code, _, _ = asyncio.run(launch(tmp_path, daemon, "/usr/bin/true"))
    assert code == REFUSED
    assert [frame["type"] for frame in daemon.requests] == [PREFIX + "ask"]


def test_interrupt_during_busy_backoff_prevents_another_booking(monkeypatch):
    interrupted = asyncio.Event()
    calls = []

    async def ask():
        calls.append("ask")
        return BUSY

    async def interrupt(event, seconds):
        assert seconds == 2
        event.set()

    monkeypatch.setattr(gate_cli, "_pause", interrupt)
    assert asyncio.run(gate_cli._retry_busy("ask", ask, interrupted, 20)) == (CANCELLED, None)
    assert calls == ["ask"]


def test_release_deadline_warns_without_replacing_child_result(monkeypatch, capsys):
    monkeypatch.setattr(gate_cli, "RELEASE_SECONDS", 0)
    assert asyncio.run(gate_cli._release(None, {}, 17, 20)) is None
    assert "release unconfirmed" in capsys.readouterr().err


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
        if reason == "cancel" and count == 2:
            return BUSY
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


class _MockChild:
    """A child process that never signals for real; `exit_after` seconds, or never."""

    def __init__(self, exit_after=None):
        self.pid, self.returncode, self._done = 424242, None, asyncio.Event()
        if exit_after is not None:
            asyncio.get_running_loop().call_later(exit_after, self.exit)

    def exit(self):
        self.returncode = -15
        self._done.set()

    async def wait(self):
        await self._done.wait()
        return self.returncode


def _deny_killpg(monkeypatch, sent, reaped=lambda: False):
    def killpg(pgid, signum):
        sent.append(signum)
        if reaped():
            raise ProcessLookupError(3, "No such process")
        if signum != 0:
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(gate_cli.os, "killpg", killpg)


STOP_FAILED = getattr(gate_cli, "STOP_FAILED", 70)


@pytest.mark.parametrize("exit_after,group_gone,expected", [
    (None, False, STOP_FAILED), (0.05, True, TIMED_OUT), (0.05, False, STOP_FAILED),
], ids=["live_child_denied", "zombie_leader_exited", "leader_exited_group_still_denied"])
def test_denied_stop_is_bounded_and_only_an_established_exit_counts(
        monkeypatch, capsys, exit_after, group_gone, expected):
    # No real signal is sent: killpg is mocked and denies SIGTERM and SIGKILL.
    sent, children = [], []
    # A reaped zombie leader leaves no group behind.
    _deny_killpg(monkeypatch, sent, lambda: group_gone and children[0].returncode is not None)

    async def run():
        child = _MockChild(exit_after)
        children.append(child)

        async def spawn(*args, **kwargs):
            return child

        async def watch(*args):
            await asyncio.Event().wait()

        monkeypatch.setattr(gate_cli.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(gate_cli, "_watch_lease", watch)
        # The bound elapses at once, so the run must stop the (mock) group.
        return await asyncio.wait_for(
            gate_cli._run_child(None, {}, "hold", ["cmd"], 0.01, asyncio.Event(), 1, 0.2), 3)

    assert asyncio.run(run()) == expected
    assert gate_cli.signal.SIGTERM in sent
    if expected == STOP_FAILED:
        assert "could not stop" in capsys.readouterr().err


def test_denied_stop_of_zombie_leader_still_kills_surviving_group_members(monkeypatch):
    # No real signal is sent. The group answers EPERM until its leader is
    # reaped (macOS zombie leader); a grandchild then ignores SIGTERM.
    sent, members = [], {"grandchild"}

    async def run():
        child = _MockChild(0.05)

        def killpg(pgid, signum):
            sent.append(signum)
            if child.returncode is None:
                raise PermissionError(1, "Operation not permitted")
            if signum == signal.SIGKILL:
                members.clear()
            if not members:
                raise ProcessLookupError(3, "No such process")

        async def spawn(*args, **kwargs):
            return child

        async def watch(*args):
            await asyncio.Event().wait()

        monkeypatch.setattr(gate_cli.os, "killpg", killpg)
        monkeypatch.setattr(gate_cli.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(gate_cli, "_watch_lease", watch)
        return await asyncio.wait_for(
            gate_cli._run_child(None, {}, "hold", ["cmd"], 0.01, asyncio.Event(), 1, 0.3), 3)

    assert asyncio.run(run()) == TIMED_OUT
    assert signal.SIGKILL in sent and not members
