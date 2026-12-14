"""Book and run one command on the daemon host's shared gate runner or a configured peer runner."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import signal
import subprocess
import sys
import time
import uuid

from websockets.exceptions import WebSocketException

from .config import is_loopback_endpoint, load_config
from .send_boundary import (
    SeatCredentialUnavailable, defer_stream_token, resolve_operator_token,
    resolve_outbound_identity, seat_only_config,
)
from .stream_id import env_stream_id
from .wsclient import _one_shot_rpc, _operator_envelope_rpc, coordination_once


REFUSED = 69
TIMED_OUT = 124
CANCELLED = 125
STOP_FAILED = 70
PREFIX = "coordination.queue."
RPC_SECONDS = 10
BUSY_RETRIES = 3
RELEASE_SECONDS = 120
CHECKS = ("runner_process", "quiet_window", "host_load")


def register(subparsers):
    gate = subparsers.add_parser("gate", help="book or manage the daemon host's gate runner")
    commands = gate.add_subparsers(dest="gate_action", required=True)

    run = commands.add_parser("run", help="wait for a lease, then run a command")
    run.add_argument("--spec", required=True)
    run.add_argument("--commit", required=True)
    run.add_argument("--expect-seconds", type=int, required=True)
    run.add_argument("--max-seconds", type=int, default=8400)
    run.add_argument("--host", help="configured peer runner; the daemon host's runner by default")
    run.add_argument("--profile", help="qualified profile the peer runner is eligible for")
    run.add_argument("gate_command", nargs=argparse.REMAINDER, metavar="-- COMMAND ...")
    run.set_defaults(func=_run_command)

    status = commands.add_parser("status", help="show the current lease, line and quiet windows")
    status.add_argument("--json", action="store_true")
    target = status.add_mutually_exclusive_group()
    target.add_argument("--host", help="show a configured peer runner")
    target.add_argument("--id", help="show one request in any state")
    status.set_defaults(func=_control_command)

    move = commands.add_parser("move")
    move.add_argument("id")
    order = move.add_mutually_exclusive_group(required=True)
    order.add_argument("--first", action="store_true")
    order.add_argument("--before")
    move.set_defaults(func=_control_command)

    hold = commands.add_parser("hold")
    hold.add_argument("id")
    hold.add_argument("--reason", required=True)
    hold.add_argument("--until")
    hold.set_defaults(func=_control_command)

    resume = commands.add_parser("resume")
    resume.add_argument("id")
    resume.set_defaults(func=_control_command)

    approve = commands.add_parser("approve")
    approve.add_argument("id")
    approve.add_argument("--check", choices=CHECKS, required=True)
    approve.add_argument("--reason", required=True)
    approve.set_defaults(func=_control_command)

    cancel = commands.add_parser("cancel")
    cancel.add_argument("id")
    cancel.add_argument("--reason", required=True)
    cancel.set_defaults(func=_control_command)

    quiet = commands.add_parser("quiet")
    windows = quiet.add_subparsers(dest="quiet_action", required=True)
    add = windows.add_parser("add")
    add.add_argument("--daily", required=True, metavar="HH:MM-HH:MM")
    add.add_argument("--reason", required=True)
    add.add_argument("--host", help="attach the window to a configured peer runner")
    add.add_argument("--owner", metavar="STREAM", help="verified seat allowed to remove this quiet claim (daemon host runner only)")
    add.set_defaults(func=_control_command, gate_action="quiet_add")
    remove = windows.add_parser("remove")
    remove.add_argument("id")
    remove.set_defaults(func=_control_command, gate_action="quiet_remove")


def _timing(name, default):
    value = float(os.environ.get(name, default))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _process_start():
    result = subprocess.check_output(
        ["/bin/ps", "-p", str(os.getpid()), "-o", "lstart="],
        env={"LC_ALL": "C", "TZ": "UTC0"}, text=True, timeout=5,
    )
    return " ".join(result.split())


def _payload(action, **fields):
    return {"type": PREFIX + action, "request_id": "gate-rpc-" + uuid.uuid4().hex, **fields}


async def _ask(config, actor, fields):
    payload = defer_stream_token(_payload("ask", from_stream_id=actor, **fields), require=True)
    return await _one_shot_rpc(
        seat_only_config(config), payload, prefix="coordination", from_stream_id=actor,
        timeout=RPC_SECONDS, deadline_at=time.monotonic() + RPC_SECONDS,
    )


async def _follow(config, action, fields, timeout=RPC_SECONDS):
    # Request secrets stand alone across seat retirement and daemon restart.
    # Suppress identity discovery and operator configuration on the new socket.
    try:
        return await _one_shot_rpc(
            seat_only_config(config), _payload(action, **fields), prefix="coordination",
            infer_from_env=False, timeout=timeout, deadline_at=time.monotonic() + timeout,
        )
    except (OSError, TimeoutError, WebSocketException):
        return None


def _error(reply):
    return reply.get("error_code") or reply.get("error")


async def _pause(interrupted, seconds):
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(interrupted.wait(), timeout=seconds)


async def _retry_busy(phase, send, interrupted, interval):
    # A lost booking reply is ambiguous. Only replay an explicit pre-commit refusal.
    for attempt in range(BUSY_RETRIES + 1):
        if attempt:
            await _pause(interrupted, min(interval, 2))
        if interrupted.is_set():
            return CANCELLED, None
        reply = await send()
        if not (reply and reply.get("error_code") == "gate_store_busy"
                and reply.get("retryable") is True and reply.get("action_committed") is False):
            return 0, reply
    print(f"agent-orch gate: {phase}: gate_store_busy after {BUSY_RETRIES} retries", file=sys.stderr)
    return REFUSED, None


async def _await_grant(config, claim, interrupted, interval):
    while not interrupted.is_set():
        code, reply = await _retry_busy("poll", lambda: _follow(config, "poll", claim), interrupted, interval)
        if code:
            return code, None
        if reply:
            if error := _error(reply):
                print(f"agent-orch gate: {error}", file=sys.stderr)
                return REFUSED, None
            state = reply.get("state")
            if state == "granted" and isinstance(reply.get("hold_id"), str):
                return 0, reply["hold_id"]
            if state in {"cancelled", "finished"}:
                return CANCELLED, None
        await _pause(interrupted, interval)
    return CANCELLED, None


async def _watch_lease(config, claim, interrupted, interval):
    # A busy store is the daemon's routing read timing out, and an unreachable
    # daemon may be restarting; neither means the lease was lost. Only an
    # explicit daemon answer ends a running command. The local timeout and
    # interrupt in _run_child still apply.
    while True:
        await asyncio.sleep(interval)
        reply = await _follow(config, "poll", claim)
        if not reply:
            continue
        if reply.get("state") in {"cancelled", "finished"}:
            return CANCELLED
        if _error(reply) in {"gate_request_unauthorized", "gate_host_unsupported"}:
            return CANCELLED
        # An older daemon during rollback cannot revoke a command already
        # running. Its local timeout and process group still apply.


class StopFailed(Exception):
    """The command's process group refused SIGTERM and SIGKILL and did not exit."""


def _signal_group(pgid, signum):
    try:
        os.killpg(pgid, signum)
    except ProcessLookupError:
        return False
    return True


async def _exited_within(process, seconds):
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(asyncio.shield(process.wait()), timeout=seconds)
    return process.returncode is not None


async def _stop_group(process, grace):
    deadline = time.monotonic() + grace
    signum = signal.SIGTERM
    while True:
        try:
            if not _signal_group(process.pid, signum):
                break
        except PermissionError:
            # macOS answers EPERM for a group whose leader is already a zombie.
            # Reap the leader within the grace, then keep stopping the rest of
            # the group; a group that still refuses after that is stuck.
            if process.returncode is not None or not await _exited_within(process, grace):
                raise StopFailed(process.pid) from None
            continue
        if signum == signal.SIGKILL:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            signum = signal.SIGKILL
            continue
        signum = 0
        await asyncio.sleep(min(0.1, left))
    await process.wait()


async def _run_child(config, claim, hold_id, command, bound, interrupted, interval, grace, run_host=None):
    if interrupted.is_set():
        return CANCELLED
    try:
        env = {**os.environ, "PENTACLE_GATE_WINDOW": hold_id}
        env.pop("PENTACLE_GATE_HOST", None)
        if run_host:
            env["PENTACLE_GATE_HOST"] = run_host
        process = await asyncio.create_subprocess_exec(*command, env=env, start_new_session=True)
    except OSError as exc:
        print(f"agent-orch gate: cannot start {command[0]}: {exc.strerror}", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126
    child = asyncio.create_task(process.wait())
    stop = asyncio.create_task(interrupted.wait())
    monitor = asyncio.create_task(_watch_lease(config, claim, interrupted, interval))
    stuck = False
    try:
        done, _ = await asyncio.wait((child, stop, monitor), timeout=bound, return_when=asyncio.FIRST_COMPLETED)
        if child in done:
            code = child.result()
            return code if code >= 0 else 128 - code
        try:
            await _stop_group(process, grace)
        except StopFailed:
            stuck = True
            return STOP_FAILED
        if monitor in done:
            return monitor.result()
        return CANCELLED if done else TIMED_OUT
    finally:
        for task in (stop, monitor):
            task.cancel()
        await asyncio.gather(stop, monitor, return_exceptions=True)
        if not child.done() and not stuck:
            try:
                await _stop_group(process, grace)
            except StopFailed:
                stuck = True
        if stuck:
            print(f"agent-orch gate: could not stop process group {process.pid}: permission denied",
                  file=sys.stderr)
        if stuck and not child.done():
            # Never wait without bound on a child that refused to stop.
            child.cancel()
            await asyncio.gather(child, return_exceptions=True)
        else:
            await child


async def _release(config, claim, code, interval):
    deadline = time.monotonic() + RELEASE_SECONDS
    while (left := deadline - time.monotonic()) > 0:
        reply = await _follow(config, "release", {**claim, "exit_code": code}, min(left, RPC_SECONDS))
        if reply and (reply.get("released") or _error(reply) == "unsupported_in_v2"):
            return
        await asyncio.sleep(min(interval, max(0, deadline - time.monotonic())))
    print(f"agent-orch gate: release unconfirmed after {RELEASE_SECONDS} seconds", file=sys.stderr)


async def _launch(config, actor, args, command, interval, grace):
    interrupted = asyncio.Event()
    loop = asyncio.get_running_loop()
    handled = (signal.SIGINT, signal.SIGTERM)
    original = {signum: signal.getsignal(signum) for signum in handled}
    for signum in handled:
        loop.add_signal_handler(signum, interrupted.set)
    try:
        try:
            fields = {
                "spec": args.spec, "commit": args.commit, "expect_seconds": args.expect_seconds,
                "max_seconds": args.max_seconds, "pid": os.getpid(), "process_start": _process_start(),
            }
            for key in ("host", "profile"):
                if getattr(args, key, None):
                    fields["run_host" if key == "host" else key] = getattr(args, key)
            code, reply = await _retry_busy("ask", lambda: _ask(config, actor, fields), interrupted, interval)
            if code:
                return code
        except (OSError, TimeoutError, subprocess.SubprocessError, WebSocketException,
                SeatCredentialUnavailable, PermissionError) as exc:
            print(f"agent-orch gate: booking failed ({type(exc).__name__})", file=sys.stderr)
            return REFUSED
        if _error(reply) or not all(isinstance(reply.get(key), str) for key in ("id", "secret")):
            print(f"agent-orch gate: {_error(reply) or 'booking refused'}", file=sys.stderr)
            return REFUSED
        claim = {key: reply[key] for key in ("id", "secret")}
        result, hold_id = await _await_grant(config, claim, interrupted, interval)
        if result != 0:
            return result
        code = await _run_child(config, claim, hold_id, command, args.max_seconds, interrupted, interval, grace,
                                getattr(args, "host", None))
        await _release(config, claim, code, interval)
        return code
    finally:
        for signum in handled:
            loop.remove_signal_handler(signum)
            signal.signal(signum, original[signum])


def _run_command(args):
    if len(args.gate_command) < 2 or args.gate_command[0] != "--":
        print("agent-orch gate: pass a command after --", file=sys.stderr)
        return 2
    config = load_config()
    if not is_loopback_endpoint(config.ws_url):
        print("agent-orch gate: gate_host_unsupported (use the daemon's loopback endpoint)", file=sys.stderr)
        return REFUSED
    actor = env_stream_id()
    if not actor:
        print("agent-orch gate: a verified seat is required to book the runner", file=sys.stderr)
        return REFUSED
    return asyncio.run(_launch(
        config, actor, args, args.gate_command[1:],
        _timing("PENTACLE_GATE_TEST_POLL_SECONDS", 20),
        _timing("PENTACLE_GATE_TEST_GRACE_SECONDS", 60),
    ))


async def _control(config, args):
    fields = {}
    for key in ("id", "first", "before", "reason", "until", "check", "daily", "host", "owner"):
        value = getattr(args, key, None)
        if value is not None and value is not False:
            fields[key] = value
    payload = _payload(args.gate_action, **fields)
    actor = env_stream_id()
    identity = resolve_outbound_identity(actor)
    if identity.kind == "operator" and resolve_operator_token(config).form == "envelope":
        return await _operator_envelope_rpc(config, payload, caller=None, prefix="coordination",
                                            timeout=RPC_SECONDS)
    if identity.kind == "seat":
        config = seat_only_config(config)
        payload["from_stream_id"] = actor
    return await coordination_once(config, payload, timeout=RPC_SECONDS)


def _print_status(reply):
    print(reply["resource"])
    if lease := reply["lease"]:
        print(f'  Lease {lease["id"]}: {lease["owner_stream"]} {lease["spec"]} {lease["commit"]}'
              f' from {lease["started_at"]} until {lease["expires_at"]}'
              + (" (silent)" if lease["silent"] else "")
              + (" (cancelling)" if lease["cancel_reason"] else ""))
    elif hold := reply["hold"]:
        print(f'  Hold {hold["id"]}: {hold["owner_stream"]} until {hold["expires_at"]}')
    elif reply["snapshot_available"]:
        print("  Runner free")
    else:
        print("  Process snapshot unavailable")
    for entry in reply["queue"]:
        state = "held" if entry["held"] else entry.get("reason", "waiting")
        if entry["silent"]:
            state += ", silent"
        facts = " " + json.dumps(entry["facts"]) if "facts" in entry else ""
        print(f'  {entry["position"]}. {entry["id"]}: {entry["owner_stream"]} '
              f'{entry["spec"]} {entry["commit"]} ({state}){facts}')
    for entry in reply["would_end"]:
        print(f'  {entry["id"]} would end on poll ({entry["end_cause"]})')
    for window in reply["quiet_windows"]:
        print(f'  {window["id"]}: {window["daily"]} UTC ({window["reason"]})')
    if (load := reply["host_load"]) and load.get("source") == "unavailable":
        print(f'  Host load unavailable ({load.get("reason")})')
    elif load:
        print(f'  Host load {load.get("cpu_load_1m")} at {load.get("sampled_at") or load.get("observed_at")}'
              + (f' on {load["host"]} boot {load.get("boot_id")} cores {load.get("logical_cores")}'
                 if "observed_at" in load else ""))
    else:
        print("  Host load unavailable")
    if "lock" in reply:
        lock = reply["lock"]
        print(f'  Peer lock {lock["owner"]}' if lock and lock.get("exists") else
              "  Peer lock free" if lock else "  Peer lock unknown")
    for ident in reply.get("pending_cleanup", ()):
        print(f"  {ident} peer cleanup pending")


def _control_command(args):
    try:
        reply = asyncio.run(_control(load_config(), args))
    except (OSError, TimeoutError, WebSocketException) as exc:
        print(f"agent-orch gate: daemon unavailable ({type(exc).__name__})", file=sys.stderr)
        return REFUSED
    if error := _error(reply):
        print(f"agent-orch gate: {error}", file=sys.stderr)
        return REFUSED
    if args.gate_action == "status" and not args.json and "request" not in reply:
        _print_status(reply)
    else:
        print(json.dumps(reply))
    return 0
