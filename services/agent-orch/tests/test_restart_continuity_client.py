"""Client side of daemon restart continuity (spec_pentacle__daemon_restart_continuity_2026_10).

Restart-matrix cells C1 (await across an outage) and C2 post-admission (the
early `spawn.ok state=starting` reply followed by a dropped socket). The real
daemon journeys live in `services/chat-stream-v2/tests/soak/test_restart_continuity.py`;
these pin the client contract without a daemon.
"""
from __future__ import annotations

import asyncio
import json

import pytest
import websockets
from websockets.frames import Close

from agent_orch import wsclient
from agent_orch.config import Config

# Stuck detector for the small configured deadlines below: a deadline that is
# honored returns long before this; only an ignored one reaches it.
STUCK_S = 10.0


class ReplyingSocket:
    def __init__(self, reply_type: str) -> None:
        self.reply_type = reply_type
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> str:
        request = self.sent[-1]
        return json.dumps({"type": self.reply_type, "ok": True, "request_id": request["request_id"]})

    async def close(self) -> None:
        return None


def fast_retry(monkeypatch, *, deadline: str | None = None) -> None:
    monkeypatch.delenv("AGENT_ORCH_RPC_RETRY_MAX_ATTEMPTS", raising=False)
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_BACKOFF_BASE_S", "0.001")
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_BACKOFF_CAP_S", "0.001")
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_JITTER_FRACTION", "0")
    if deadline is None:
        monkeypatch.delenv("AGENT_ORCH_RPC_RETRY_DEADLINE_S", raising=False)
    else:
        monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_DEADLINE_S", deadline)


def refused_then(monkeypatch, refusals: int, reply_type: str) -> list[int]:
    connects = [0]

    async def connect(config, **_kwargs):
        connects[0] += 1
        if connects[0] <= refusals:
            raise ConnectionRefusedError(111, "Connect call failed")
        return ReplyingSocket(reply_type)

    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect)
    return connects


def config(tmp_path) -> Config:
    return Config("ws://127.0.0.1:9", "", "testhost", tmp_path)


def test_await_survives_outage_longer_than_three_attempts(monkeypatch, tmp_path):
    """C1: a refused daemon for longer than the old 3-attempt bound is survived
    inside the verb's own deadline, and the retried await returns the report."""
    fast_retry(monkeypatch)
    connects = refused_then(monkeypatch, 12, "await_report.ok")
    payload = {"type": "await_report", "request_id": "await-c1", "stream_id": "testhost:child", "msg_id": 0}

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), payload, prefix="await_report", timeout=5))

    assert response["type"] == "await_report.ok"
    assert connects[0] == 13


def test_transport_retry_is_bounded_by_the_verb_deadline(monkeypatch, tmp_path):
    fast_retry(monkeypatch, deadline="0.3")
    connects = refused_then(monkeypatch, 10**9, "await_report.ok")
    payload = {"type": "await_report", "request_id": "await-dl", "stream_id": "testhost:child", "msg_id": 0}

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), payload, prefix="await_report", timeout=5))

    assert response["type"] == "await_report.indeterminate"
    assert response["reason"] == "retry_deadline_exceeded"
    assert response["attempts"] == connects[0] > 3


def test_explicit_max_attempts_still_bounds_transport_retries(monkeypatch, tmp_path):
    """Regression control: the env override keeps its exact meaning."""
    fast_retry(monkeypatch)
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_MAX_ATTEMPTS", "3")
    connects = refused_then(monkeypatch, 10**9, "await_report.ok")
    payload = {"type": "await_report", "request_id": "await-max", "stream_id": "testhost:child", "msg_id": 0}

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), payload, prefix="await_report", timeout=5))

    assert response == {"type": "await_report.indeterminate", "request_id": "await-max",
                        "reason": "retry_exhausted", "attempts": 3,
                        "message": "[Errno 111] Connect call failed"}
    assert connects[0] == 3


def test_non_retry_eligible_verb_still_fails_fast(monkeypatch, tmp_path):
    """Regression control: `close` is single-shot and raises the transport error."""
    fast_retry(monkeypatch)
    connects = refused_then(monkeypatch, 10**9, "close.ok")
    payload = {"type": "close", "request_id": "close-1", "host": "testhost", "session_name": "x"}

    with pytest.raises(ConnectionRefusedError):
        asyncio.run(wsclient._one_shot_rpc(config(tmp_path), payload, prefix="close", timeout=5))
    assert connects[0] == 1


def _closed_1001() -> Exception:
    return websockets.exceptions.ConnectionClosedOK(Close(1001, ""), Close(1001, ""), True)


def _accepted() -> dict:
    return {"type": "spawn.ok", "ok": True, "request_id": "spawn-c2", "stream_id": "testhost:v2-c2",
            "state": "starting", "reason": "admitted",
            "session": {"stream_id": "testhost:v2-c2", "state": "starting"},
            "initial_prompt_delivery": {"state": "staged"}}


@pytest.mark.parametrize("loss", [_closed_1001, lambda: ConnectionRefusedError(111, "refused")])
def test_admitted_spawn_recovers_terminal_state_after_socket_loss(monkeypatch, tmp_path, loss):
    """C2 post-admission: after `spawn.ok state=starting` the daemon restarts;
    the client resolves the same request through await_spawn instead of
    returning a bare `connection_dropped`."""
    async def connect_ready(*_args, **_kwargs):
        raise loss()

    calls: list[dict] = []

    async def await_spawn_once(_config, payload, *, timeout, **_kwargs):
        calls.append(payload)
        if len(calls) == 1:
            return {"type": "await_spawn.ok", "ok": True, "state": "starting", "stream_id": "testhost:v2-c2",
                    "pending_reconcile": True}
        return {"type": "await_spawn.ok", "ok": True, "state": "ready", "stream_id": "testhost:v2-c2",
                "session": {"stream_id": "testhost:v2-c2", "state": "ready"}}

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "await_spawn_once", await_spawn_once)

    result = asyncio.run(wsclient._await_starting_spawn(config(tmp_path), _accepted(),
                                                        deadline=wsclient.time.monotonic() + 30))

    assert result["type"] == "spawn.ok" and result["state"] == "ready"
    assert result["stream_id"] == "testhost:v2-c2" and result["request_id"] == "spawn-c2"
    assert all(call == {"spawn_request_id": "spawn-c2"} for call in calls)


def test_admitted_spawn_socket_loss_reports_recorded_failure(monkeypatch, tmp_path):
    async def connect_ready(*_args, **_kwargs):
        raise _closed_1001()

    async def await_spawn_once(_config, payload, *, timeout, **_kwargs):
        return {"type": "await_spawn.error", "ok": False, "error_code": "spawn_failed",
                "error": "boot_not_ready: claude TUI not ready", "stream_id": "testhost:v2-c2"}

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "await_spawn_once", await_spawn_once)

    result = asyncio.run(wsclient._await_starting_spawn(config(tmp_path), _accepted(),
                                                        deadline=wsclient.time.monotonic() + 30))

    assert result["type"] == "spawn.error"
    assert result["error"] == "boot_not_ready: claude TUI not ready"
    assert result["request_id"] == "spawn-c2" and result["stream_id"] == "testhost:v2-c2"


@pytest.mark.parametrize("outcome", ["ready", "failed"])
def test_admitted_spawn_ends_on_the_stored_outcome_when_its_update_came_too_early(monkeypatch, tmp_path, outcome):
    """The seat settled between the admission and the subscription. No later update names it, so the command
    waited for its whole time although the service had the answer."""
    stream_id = "testhost:v2-c2"

    class SilentSocket(ReplyingSocket):
        async def recv(self):
            await asyncio.Event().wait()

    async def connect_ready(*_args, **_kwargs):
        return SilentSocket(""), {"type": "snapshot", "sessions": [_accepted()["session"]]}

    async def await_spawn_once(_config, payload, **_kwargs):
        assert payload == {"spawn_request_id": "spawn-c2"}
        if outcome == "ready":
            return {"type": "await_spawn.ok", "ok": True, "state": "ready", "stream_id": stream_id,
                    "session": {"stream_id": stream_id, "state": "ready"}}
        return {"type": "await_spawn.error", "ok": False, "error_code": "spawn_failed", "error": "boot_not_ready",
                "stream_id": stream_id}

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "await_spawn_once", await_spawn_once)
    result = asyncio.run(wsclient._await_starting_spawn(
        config(tmp_path), _accepted(), deadline=wsclient.time.monotonic() + 1))

    assert (result["type"], result.get("state"), result.get("error")) == (
        ("spawn.ok", "ready", None) if outcome == "ready" else ("spawn.error", None, "boot_not_ready"))
    assert result["request_id"] == "spawn-c2" and result["stream_id"] == stream_id


@pytest.mark.parametrize("lost", [False, True])
def test_an_error_of_the_readback_itself_fails_no_admitted_spawn(monkeypatch, tmp_path, lost):
    """The service could not read the outcome. The seat starts all the same, and a caller told `failed` starts a second."""
    ready = {"stream_id": "testhost:v2-c2", "state": "ready", "status": "open"}

    class InventorySocket(ReplyingSocket):
        async def recv(self):
            return json.dumps({"type": "session.inventory", "sessions": [ready]})

    async def connect_ready(*_args, **_kwargs):
        if lost:
            raise _closed_1001()
        return InventorySocket(""), {"type": "snapshot", "sessions": [_accepted()["session"]]}

    async def await_spawn_once(_config, _payload, **_kwargs):
        return {"type": "await_spawn.error", "error_code": "internal_error", "error": "store is not running"}

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "await_spawn_once", await_spawn_once)
    result = asyncio.run(wsclient._await_starting_spawn(
        config(tmp_path), _accepted(), deadline=wsclient.time.monotonic() + 1))

    assert (result["type"], result["state"]) == (("spawn.indeterminate", "starting") if lost else ("spawn.ok", "ready"))


@pytest.mark.parametrize("inventory_edge", ["already_evicted", "failed_open", "evicted"])
def test_admitted_claude_spawn_returns_durable_folder_trust_failure(monkeypatch, tmp_path, inventory_edge):
    accepted = _accepted()
    seat = {**accepted["session"], "status": "open", "provider": "claude"}
    accepted["session"] = seat
    stream_id = seat["stream_id"]
    reason = "claude_folder_trust_required: Claude requires folder trust for this workspace"
    reads = []

    class InventorySocket(ReplyingSocket):
        received = False

        async def recv(self):
            if inventory_edge == "already_evicted" or self.received:
                await asyncio.Event().wait()
            self.received = True
            rows = [{**seat, "state": "failed", "reason": reason}] if inventory_edge == "failed_open" else []
            return json.dumps({"type": "session.inventory", "sessions": rows})

    async def connect_ready(*_args, **_kwargs):
        rows = [] if inventory_edge == "already_evicted" else [seat]
        return InventorySocket(""), {"type": "snapshot", "sessions": rows}

    failed_session = {**seat, "status": "open" if inventory_edge == "failed_open" else "closed"}

    async def await_spawn_once(_config, payload, **_kwargs):
        reads.append(payload)
        if len(reads) == 1 and inventory_edge != "already_evicted":
            return {"type": "await_spawn.ok", "ok": True, "state": "starting", "stream_id": stream_id}
        return {
            "type": "await_spawn.error", "ok": False, "state": "failed", "stream_id": stream_id,
            "session": failed_session, "error_code": "claude_folder_trust_required", "error": reason,
        }

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "await_spawn_once", await_spawn_once)
    result = asyncio.run(wsclient._await_starting_spawn(
        config(tmp_path), accepted, deadline=wsclient.time.monotonic() + 1,
    ))

    assert result == {
        "type": "spawn.error", "ok": False, "request_id": "spawn-c2", "stream_id": stream_id,
        "error_code": "claude_folder_trust_required", "error": reason, "session": failed_session,
    }
    assert reads == [{"spawn_request_id": "spawn-c2"}] * (1 if inventory_edge == "already_evicted" else 2)


def test_admitted_spawn_socket_loss_until_deadline_is_typed_indeterminate(monkeypatch, tmp_path):
    async def connect_ready(*_args, **_kwargs):
        raise _closed_1001()

    async def await_spawn_once(_config, payload, *, timeout, **_kwargs):
        return {"type": "await_spawn.indeterminate", "request_id": "x", "reason": "retry_deadline_exceeded",
                "attempts": 9}

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "await_spawn_once", await_spawn_once)

    result = asyncio.run(wsclient._await_starting_spawn(config(tmp_path), _accepted(),
                                                        deadline=wsclient.time.monotonic() + 30))

    assert result["type"] == "spawn.indeterminate"
    assert result["request_id"] == "spawn-c2" and result["stream_id"] == "testhost:v2-c2"
    assert result["initial_prompt_delivery"]["state"] == "indeterminate"


class MalformedSocket(ReplyingSocket):
    async def recv(self) -> str:
        return "{not json"


def test_non_transport_failure_keeps_the_attempt_bound(monkeypatch, tmp_path):
    """Final QA B3: only a refused/reset/dropped socket gets the deadline-bound
    reconnect; a malformed frame on a healthy socket keeps the prior attempt
    limit and its error."""
    fast_retry(monkeypatch, deadline="0.3")
    connects = [0]

    async def connect(config, **_kwargs):
        connects[0] += 1
        return MalformedSocket("await_report.ok")

    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect)
    payload = {"type": "await_report", "request_id": "await-bad", "stream_id": "testhost:child", "msg_id": 0}

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), payload, prefix="await_report", timeout=5))

    assert connects[0] == wsclient._rpc_retry_policy_from_env(5).max_attempts
    assert response["reason"] == "retry_exhausted" and response["attempts"] == connects[0]


def test_admitted_spawn_recovery_never_outlives_the_spawn_deadline(monkeypatch, tmp_path):
    """Final QA B4: the real nested await_spawn retry (a larger configured retry
    window, daemon still down) is capped by the spawn's own outer deadline."""
    fast_retry(monkeypatch, deadline="30")

    async def connect_ready(*_args, **_kwargs):
        raise _closed_1001()

    async def refused(config, **_kwargs):
        raise ConnectionRefusedError(111, "Connect call failed")

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", refused)
    started = wsclient.time.monotonic()

    result = asyncio.run(wsclient._await_starting_spawn(config(tmp_path), _accepted(), deadline=started + 0.3))

    assert wsclient.time.monotonic() - started < STUCK_S
    assert result["type"] == "spawn.indeterminate" and result["request_id"] == "spawn-c2"


@pytest.mark.parametrize("stall", ["recv-then-slow-close", "send-then-slow-close", "slow-connect"])
@pytest.mark.parametrize("max_attempts", ["1", "3"])
def test_spawn_deadline_includes_socket_cleanup(monkeypatch, tmp_path, stall, max_attempts):
    """Cycle 2 B4: a connected socket that stalls (reply, send or connect) and
    then closes slowly never stretches the spawn deadline. The cancelled
    RPC's close is bounded by the remaining budget (the transport is
    aborted), and the outer wait never awaits that cleanup."""
    fast_retry(monkeypatch, deadline="30")
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_MAX_ATTEMPTS", max_attempts)
    events: list[str] = []

    async def connect_ready(*_args, **_kwargs):
        raise _closed_1001()

    class Transport:
        def abort(self):
            events.append("abort")

    class Socket:
        transport = Transport()

        async def send(self, _raw):
            events.append("sent")
            if stall == "send-then-slow-close":
                await asyncio.Event().wait()

        async def recv(self):
            await asyncio.Event().wait()

        async def close(self):
            events.append("close")
            await asyncio.sleep(60)

    async def connected(config, **_kwargs):
        if stall == "slow-connect":
            await asyncio.sleep(60)
        await asyncio.sleep(0.02)
        return Socket()

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connected)
    deadline_s = 0.15

    async def scenario():
        started = wsclient.time.monotonic()
        result = await wsclient._await_starting_spawn(config(tmp_path), _accepted(), deadline=started + deadline_s)
        return result, wsclient.time.monotonic() - started

    run_started = wsclient.time.monotonic()
    result, elapsed = asyncio.run(scenario())
    assert elapsed < STUCK_S, (elapsed, events)
    assert wsclient.time.monotonic() - run_started < STUCK_S  # loop teardown never awaits the slow close
    assert result["type"] == "spawn.indeterminate" and result["request_id"] == "spawn-c2"
    if stall != "slow-connect":
        assert "abort" in events, events  # cleanup past the deadline aborts, never waits


def test_close_within_without_a_deadline_keeps_the_plain_close():
    calls = []

    class Socket:
        async def close(self):
            await asyncio.sleep(0.05)
            calls.append("closed")

    asyncio.run(wsclient._close_within(Socket(), None))
    assert calls == ["closed"]


def test_backoff_saturates_at_large_attempt_counts():
    """Final QA B5: a deadline-bound retry can pass attempt 1024; the backoff
    saturates at its cap instead of overflowing float conversion."""
    policy = wsclient.RetryPolicy(max_attempts=3, backoff_base_s=0.25, backoff_cap_s=2.0, jitter_fraction=0.0,
                                  deadline_s=3600.0, transport_deadline_bound=True)
    for attempt in (1025, 10**6):
        assert wsclient._retry_backoff_s(policy, attempt) == 2.0
    delay, reason = wsclient._transport_retry_next_delay(policy, wsclient.time.monotonic() + 60, 10**6)
    assert (delay, reason) == (2.0, "")


@pytest.mark.parametrize("inventory", ["reset", "stalled-read", "starting-then-reset"])
def test_spawn_deadline_includes_the_inventory_socket_cleanup(monkeypatch, tmp_path, inventory):
    """Cycle 2 re-read B4-INVENTORY-CLOSE: once the inventory socket is
    acquired, a transport loss or stalled read followed by a slow close still
    returns a typed spawn.indeterminate within the spawn deadline."""
    fast_retry(monkeypatch, deadline="30")
    events: list[str] = []

    class Transport:
        def abort(self):
            events.append("abort")

    class Socket:
        transport = Transport()

        async def recv(self):  # the real reader bounds this by the deadline
            await asyncio.Event().wait()

        async def close(self):
            events.append("inventory-close")
            await asyncio.sleep(60)

    snapshot = {"sessions": [{"stream_id": "fixture:v2-c2", "state": "starting"}]} if inventory == "starting-then-reset" \
        else {"sessions": []}

    async def connect_ready(*_args, **_kwargs):
        return Socket(), snapshot

    async def await_spawn(*_args, **_kwargs):
        await asyncio.sleep(60)  # a daemon slow to answer the outcome readback
        return {"type": "await_spawn.ok", "state": "starting"}

    async def read_frame(*_args, **_kwargs):
        raise ConnectionResetError("fixture reset")

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "await_spawn_once", await_spawn)
    if inventory != "stalled-read":
        monkeypatch.setattr(wsclient, "_read_rpc_frame", read_frame)
    deadline_s = 0.15

    async def scenario():
        started = wsclient.time.monotonic()
        result = await wsclient._await_starting_spawn(config(tmp_path), _accepted(), deadline=started + deadline_s)
        return result, wsclient.time.monotonic() - started

    result, elapsed = asyncio.run(scenario())
    assert elapsed < STUCK_S, (elapsed, events)
    assert result["request_id"] == "spawn-c2" and result["type"] == "spawn.indeterminate", result
    assert result["stream_id"] == "testhost:v2-c2"
    assert "inventory-close" in events or "abort" in events


@pytest.mark.parametrize("path", ["snapshot", "recovery-readback"])
def test_helper_cleanup_failure_after_proof_keeps_the_proven_result(monkeypatch, tmp_path, path):
    """Helper-level (faked sockets, not the real transport): proof is
    established, then the socket cleanup raises. The proven result is
    returned, not the cleanup error. Real-transport stalled-close races are in
    test_spawn_deadline_real_path.py."""
    fast_retry(monkeypatch, deadline="30")
    failed = {"stream_id": "testhost:v2-c2", "state": "failed", "status": "closed",
              "closed_at": "2026-10-07T00:00:00Z", "error_code": "spawn_failed"}

    class Socket:
        transport = None

        def __init__(self):
            self.sent: list[dict] = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

        async def recv(self):
            request = self.sent[-1]
            return json.dumps({"type": "await_spawn.ok", "ok": True, "request_id": request["request_id"],
                               "state": "ready", "session": {"stream_id": "testhost:v2-c2", "state": "ready"}})

        async def close(self):
            raise RuntimeError("cleanup failed")

    async def connect_ready(*_args, **_kwargs):
        if path == "snapshot":
            return Socket(), {"sessions": [failed]}
        raise ConnectionRefusedError(111, "refused")

    async def connect_rpc_ready(*_args, **_kwargs):
        return Socket()

    monkeypatch.setattr(wsclient, "_connect_ready", connect_ready)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect_rpc_ready)
    started = wsclient.time.monotonic()
    # Generous: the proof arrives at once; the deadline only has to outlast a loaded host.
    result = asyncio.run(wsclient._await_starting_spawn(config(tmp_path), _accepted(), deadline=started + 10))
    assert result["request_id"] == "spawn-c2" and result["stream_id"] == "testhost:v2-c2"
    if path == "snapshot":
        assert result["type"] == "spawn.error" and result["error_code"] == "spawn_failed", result
    else:
        assert result["type"] == "spawn.ok" and result["state"] == "ready", result


@pytest.mark.parametrize("stall", ["receive-past-deadline-no-proof", "cleanup-past-deadline-after-proof"])
def test_helper_task_done_only_after_the_deadline_is_not_proof(monkeypatch, tmp_path, stall):
    """Helper-level (faked websocket, real connect/read/classify/settle/owner
    code). A synchronous loop stall, released only once the absolute deadline
    has passed, lets the wait task finish before the owner's timeout runs.
    Without proof settled in time the owner returns typed indeterminate, not
    the late task result; proof settled in time survives a stalled cleanup."""
    deadline: list[float] = []

    def stall_past_deadline():
        while wsclient.time.monotonic() <= deadline[0] + 0.02:  # barrier: past the deadline
            wsclient.time.sleep(0.005)

    class Socket:
        transport = None

        async def send(self, raw):
            return None

        async def recv(self):
            if stall == "receive-past-deadline-no-proof":
                stall_past_deadline()
            return json.dumps({"type": "snapshot", "sessions": [{"stream_id": "testhost:v2-c2", "state": "ready", "status": "open"}]})

        async def close(self):
            if stall == "cleanup-past-deadline-after-proof":
                stall_past_deadline()

    async def connect(*_args, **_kwargs):
        return Socket()

    monkeypatch.setattr(wsclient.websockets, "connect", connect)

    async def scenario():
        deadline.append(wsclient.time.monotonic() + 0.1)
        return await wsclient._await_starting_spawn(config(tmp_path), _accepted(), deadline=deadline[0])

    result = asyncio.run(scenario())
    assert wsclient.time.monotonic() > deadline[0]
    assert result["request_id"] == "spawn-c2" and result["stream_id"] == "testhost:v2-c2"
    if stall == "receive-past-deadline-no-proof":
        assert result["type"] == "spawn.indeterminate", result
    else:
        assert result["type"] == "spawn.ok" and result["state"] == "ready", result


class StoppingThenReplyingSocket(ReplyingSocket):
    """The daemon's input drain: refuse with nothing recorded, then deliver."""

    def __init__(self, reply_type: str, refusals: list[int], sent: list[dict]) -> None:
        super().__init__(reply_type)
        self.refusals, self.sent = refusals, sent

    async def recv(self) -> str:
        request = self.sent[-1]
        if self.refusals[0] > 0:
            self.refusals[0] -= 1
            verb = request["type"]
            return json.dumps({"type": f"{verb}.error", "error_code": "daemon_stopping", "retryable": True,
                               "action_committed": False, "request_id": request["request_id"]})
        return json.dumps({"type": self.reply_type, "ok": True, "request_id": request["request_id"]})


@pytest.mark.parametrize("payload,reply", [
    ({"type": "tell", "request_id": "tell-stop", "tell_id": "tell-stop", "to_stream_id": "testhost:child",
      "text": "x"}, "tell.ok"),
    ({"type": "send", "request_id": "send-stop", "stream_id": "testhost:child", "msg_id": 7, "text": "x"},
     "send.result"),
])
def test_input_refused_while_the_daemon_stops_is_retried_with_the_same_ids(monkeypatch, tmp_path, payload, reply):
    """A restart: one refused connection, two daemon_stopping refusals, then
    the same request (same ids) is delivered and its one reply returned."""
    fast_retry(monkeypatch)
    connects, refusals, sent = [0], [2], []

    async def connect(config, **_kwargs):
        connects[0] += 1
        if connects[0] == 1:
            raise ConnectionRefusedError(111, "Connect call failed")
        return StoppingThenReplyingSocket(reply, refusals, sent)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect)

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), dict(payload), prefix=payload["type"], timeout=5))

    assert response["type"] == reply and response["ok"] is True, response
    assert connects[0] == 4 and len(sent) == 3
    assert {frame["request_id"] for frame in sent} == {payload["request_id"]}
    assert {frame.get("tell_id") for frame in sent} == {payload.get("tell_id")}


def test_daemon_stopping_is_returned_unretried_for_a_verb_that_is_not_retry_safe(monkeypatch, tmp_path):
    """A send without msg_id has no stable dedupe key: it is not retried."""
    fast_retry(monkeypatch)
    sent = []

    async def connect(config, **_kwargs):
        return StoppingThenReplyingSocket("send.result", [1], sent)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect)
    payload = {"type": "send", "request_id": "send-unsafe", "stream_id": "testhost:child", "text": "x"}

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), payload, prefix="send", timeout=5))

    assert response["error_code"] == "daemon_stopping" and len(sent) == 1


class SilentSocket(ReplyingSocket):
    """A transmitted attempt whose outcome is unknown: no reply before the wait ends."""

    def __init__(self, sent: list[dict]) -> None:
        super().__init__("unused")
        self.sent = sent

    async def recv(self) -> str:
        await asyncio.sleep(STUCK_S)
        raise AssertionError("unreachable")


STOP_PAYLOADS = [
    {"type": "tell", "request_id": "tell-exhaust", "tell_id": "tell-exhaust", "to_stream_id": "testhost:child",
     "text": "x"},
    {"type": "send", "request_id": "send-exhaust", "stream_id": "testhost:child", "msg_id": 7, "text": "x"},
]


@pytest.mark.parametrize("payload", STOP_PAYLOADS, ids=["tell", "send"])
def test_exhaustion_after_only_definite_refusals_returns_the_refusal(monkeypatch, tmp_path, payload):
    """A daemon_stopping refusal sends nothing: when every transmitted attempt
    was refused, retry exhaustion returns that definite retryable refusal, not
    a delivered-awaiting-result or indeterminate outcome."""
    fast_retry(monkeypatch)
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_MAX_ATTEMPTS", "3")
    sent = []

    async def connect(config, **_kwargs):
        return StoppingThenReplyingSocket("unused", [99], sent)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect)

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), dict(payload), prefix=payload["type"], timeout=5))

    assert len(sent) == 3
    assert response["type"] == f"{payload['type']}.error" and response["error_code"] == "daemon_stopping", response
    assert response["retryable"] is True and response["action_committed"] is False


@pytest.mark.parametrize("payload,unknown", [
    (STOP_PAYLOADS[0], "tell.indeterminate"), (STOP_PAYLOADS[1], "transmit_delivered_awaiting_result")],
    ids=["tell", "send"])
def test_exhaustion_keeps_the_indeterminate_result_after_an_unknown_attempt(monkeypatch, tmp_path, payload, unknown):
    """The first transmitted attempt got no reply (its outcome is unknown);
    later attempts were refused. The result stays indeterminate."""
    fast_retry(monkeypatch)
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_MAX_ATTEMPTS", "3")
    connects, sent = [0], []

    async def connect(config, **_kwargs):
        connects[0] += 1
        if connects[0] == 1:
            return SilentSocket(sent)
        return StoppingThenReplyingSocket("unused", [99], sent)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect)

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), dict(payload), prefix=payload["type"],
                                                  timeout=0.2))

    assert len(sent) == 3
    assert unknown in (response["type"], response.get("outcome")), response


class SendRaisesAfterWriteSocket(ReplyingSocket):
    """websockets writes the frame before the awaited drain, which can raise:
    the daemon may have the frame although `send` failed."""

    def __init__(self, sent: list[dict]) -> None:
        super().__init__("unused")
        self.sent = sent

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))
        raise websockets.ConnectionClosedError(None, None)


@pytest.mark.parametrize("payload,unknown", [
    (STOP_PAYLOADS[0], "tell.indeterminate"), (STOP_PAYLOADS[1], "transmit_delivered_awaiting_result")],
    ids=["tell", "send"])
def test_a_frame_handed_to_send_that_raises_keeps_the_result_indeterminate(monkeypatch, tmp_path, payload,
                                                                            unknown):
    """The first frame reached ws.send, whose drain then raised; later
    attempts were refused until exhaustion. The first attempt's outcome is
    unknown, so the result stays indeterminate, with the same ids throughout."""
    fast_retry(monkeypatch)
    monkeypatch.setenv("AGENT_ORCH_RPC_RETRY_MAX_ATTEMPTS", "3")
    connects, sent = [0], []

    async def connect(config, **_kwargs):
        connects[0] += 1
        if connects[0] == 1:
            return SendRaisesAfterWriteSocket(sent)
        return StoppingThenReplyingSocket("unused", [99], sent)
    monkeypatch.setattr(wsclient, "_connect_rpc_ready", connect)

    response = asyncio.run(wsclient._one_shot_rpc(config(tmp_path), dict(payload), prefix=payload["type"], timeout=5))

    assert len(sent) == 3
    assert {frame["request_id"] for frame in sent} == {payload["request_id"]}
    assert {frame.get("tell_id") for frame in sent} == {payload.get("tell_id")}
    assert unknown in (response["type"], response.get("outcome")), response
