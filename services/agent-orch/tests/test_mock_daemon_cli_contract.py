from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import websockets

from agent_orch import cli
from agent_orch.config import Config


@dataclass
class MockDaemon:
    responder: Callable[[dict[str, Any]], dict[str, Any] | None]
    requests: list[dict[str, Any]] = field(default_factory=list)
    url: str = ""
    _loop: asyncio.AbstractEventLoop | None = None
    _stop: asyncio.Future[None] | None = None
    _thread: threading.Thread | None = None

    def __enter__(self) -> "MockDaemon":
        ready = threading.Event()

        async def handler(ws):
            async for raw in ws:
                message = json.loads(raw)
                if message.get("type") == "hello":
                    continue
                self.requests.append(message)
                response = self.responder(message)
                if response is not None:
                    await ws.send(json.dumps(response, separators=(",", ":")))

        async def main():
            self._loop = asyncio.get_running_loop()
            self._stop = self._loop.create_future()
            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                self.url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                ready.set()
                await self._stop

        self._thread = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
        self._thread.start()
        assert ready.wait(timeout=5)
        return self

    def __exit__(self, *_exc) -> None:
        if self._loop is not None and self._stop is not None and not self._stop.done():
            self._loop.call_soon_threadsafe(self._stop.set_result, None)
        if self._thread is not None:
            self._thread.join(timeout=5)


def _run_cli_against_mock(monkeypatch, tmp_path: Path, argv: list[str], responder) -> tuple[int, list[dict[str, Any]]]:
    with MockDaemon(responder) as daemon:
        monkeypatch.setattr(cli, "load_config", lambda: Config(daemon.url, "tok", "hosta", tmp_path))
        monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "hosta:leader")
        return cli.main(argv), daemon.requests


def _delivered_spawn_response(request: dict[str, Any]) -> dict[str, Any]:
    request_id = str(request["request_id"])
    stream_id = "hosta:codex-child"
    return {
        "type": "spawn.ok",
        "request_id": request_id,
        "session": {"stream_id": stream_id, "session_name": "codex-child"},
        "initial_prompt_delivery": {
            "request_id": request_id,
            "tell_id": f"initial-prompt-{request_id}",
            "ledger_row_id": 3,
            "to_stream_id": stream_id,
            "delivery_status": "delivered",
            "delivery_ack_at": "2026-08-01T00:00:01Z",
        },
    }


def test_mock_daemon_cli_contract_ring(monkeypatch, tmp_path, capsys):
    cases = [
        (
            [
                "tell",
                "hosta:target",
                "hello",
                "--from",
                "hosta:leader",
                "--tell-id",
                "tell-1",
            ],
            {
                "type": "tell",
                "from_stream_id": "hosta:leader",
                "to_stream_id": "hosta:target",
                "tell_id": "tell-1",
                "text": "hello",
                "ttl_seconds": 300,
            },
            lambda request: {
                "type": "tell.ok",
                "request_id": request.get("request_id", "tell-1"),
                "tell_id": request["tell_id"],
                "ledger_row_id": 1,
                "delivery_status": "queued",
            },
        ),
        (
            [
                "report",
                "--from-stream-id",
                "hosta:leader",
                "--msg-id",
                "7",
                "--status",
                "done",
                "--report-id",
                "report-1",
                "--result",
                '{"summary":"ok (test report body)","findings":[], "no_findings": true,"next_action":"leader_proceed"}',
            ],
            {
                "type": "report",
                "from_stream_id": "hosta:leader",
                "msg_id": 7,
                "status": "done",
                "summary": "ok (test report body)",
                "report_id": "report-1",
            },
            lambda request: {
                "type": "report.ok",
                "request_id": request.get("request_id", "report-1"),
                "report_id": request["report_id"],
                "ledger_row_id": 2,
                "ingested": True,
            },
        ),
        (
            [
                "spawn", "--objective", "Exercise the existing spawn contract",
                "--provider",
                "codex",
                "--host",
                "hosta",
                "--parent",
                "hosta:leader",
                "--visibility",
                "hidden",
                "--initial-prompt",
                "qa",
            ],
            {"objective": "Exercise the existing spawn contract",
                "type": "spawn",
                "provider": "codex",
                "host": "hosta",
                "parent_stream_id": "hosta:leader",
                "visibility": "hidden",
                "initial_prompt": "qa",
            },
            _delivered_spawn_response,
        ),
        (
            ["title", "Gate Speed"],
            {
                "type": "rename",
                "host": "hosta",
                "session_name": "leader",
                "display_name": "Gate Speed",
                "source": "agent",
            },
            lambda request: {
                "type": "rename.ok",
                "request_id": request.get("request_id", "rename-1"),
                "session": {"stream_id": "hosta:leader", "display_name": request["display_name"]},
            },
        ),
        (
            [
                "status",
                "--goal",
                "Ship the card",
                "--plan",
                "daemon",
                "--plan",
                "cli",
                "--step-done",
                "1",
                "--update",
                "daemon merged",
                "--handoff-planned",
            ],
            {
                "type": "status_card",
                "host": "hosta",
                "session_name": "leader",
                "from_stream_id": "hosta:leader",
                "goal": "Ship the card",
                "plan": ["daemon", "cli"],
                "step_done": 1,
                "update": "daemon merged",
                "handoff_planned": True,
            },
            lambda request: {
                "type": "status_card.ok",
                "request_id": request.get("request_id", "status-card-1"),
                "session": {"stream_id": "hosta:leader", "status_card": {"goal": request["goal"]}},
            },
        ),
        (
            ["await", "--from", "hosta:worker", "--timeout", "1"],
            {
                "type": "await_report",
                "stream_id": "hosta:worker",
            },
            lambda request: {
                "type": "await_report.ok",
                "request_id": request.get("request_id", "await-1"),
                "ok": True,
                "stream_id": request["stream_id"],
                "report": {"status": "done", "summary": "ok"},
            },
        ),
        (
            ["reconcile", "status", "--host", "hosta", "--json"],
            {
                "type": "reconcile.status",
                "host": "hosta",
            },
            lambda request: {
                "type": "reconcile.status.ok",
                "request_id": request.get("request_id", "reconcile-1"),
                "counts": {
                    "row_open_session_dead": 1,
                    "row_closed_tree_alive": 0,
                    "row_open_host_unreachable": 0,
                    "unmanaged_tree": 0,
                },
                "details": [],
            },
        ),
        (
            ["reconcile", "status", "--host", "hosta"],
            {
                "type": "reconcile.status",
                "host": "hosta",
            },
            lambda request: {
                "type": "reconcile.status.ok",
                "request_id": request.get("request_id", "reconcile-2"),
                "counts": {
                    "row_open_session_dead": 1,
                    "row_closed_tree_alive": 0,
                    "row_open_host_unreachable": 2,
                    "unmanaged_tree": 0,
                },
                "details": [],
            },
        ),
    ]

    for argv, expected, responder in cases:
        exit_code, requests = _run_cli_against_mock(monkeypatch, tmp_path, argv, responder)
        assert exit_code == 0
        request = requests[-1]
        for key, value in expected.items():
            assert request.get(key) == value

    captured = capsys.readouterr()
    assert "tell.ok" in captured.out
    assert "report.ok" in captured.out
    assert "spawn.ok" in captured.out
    assert "rename.ok" in captured.out
    assert "await_report.ok" in captured.out
    assert "reconcile.status.ok" in captured.out
    assert "row_open_host_unreachable=2" in captured.out


@pytest.mark.parametrize(
    ("argv", "rpc", "reply_type"),
    [
        (["spawn", "--provider", "codex", "--no-watch"], "spawn_once", "spawn"),
        (["status", "--goal", "Keep the card"], "status_card_once", "status_card"),
        (["visibility", "set", "hosta:target", "hidden"], "set_visibility_once", "set_visibility"),
        (["role", "set", "hosta:target", "qa"], "role_set_once", "role.set"),
        (["spec", "attach", "hosta:target", "spec_example__demo"], "spec_update_once", "session.spec_update"),
        (["spec", "detach", "hosta:target", "spec_example__demo"], "spec_update_once", "session.spec_update"),
        (["spec", "assign", "hosta:target", "spec_example__demo"], "spec_update_once", "session.spec_update"),
        (["spec", "unassign", "hosta:target"], "spec_update_once", "session.spec_update"),
        (["close", "hosta:target"], "close_once", "close"),
    ],
    ids=[
        "spawn", "status", "visibility", "role",
        "attach", "detach", "assign", "unassign", "close",
    ],
)
@pytest.mark.parametrize("success", [True, False], ids=["success", "error"])
def test_write_acknowledgements_exclude_credential_metadata(monkeypatch, tmp_path, capsys, argv, rpc, reply_type, success):
    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://127.0.0.1:1", "test", "hosta", tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "hosta:leader")
    binding = {
        "home": "/test/account",
        "provider_id": "synthetic-provider",
        "pool_id": "synthetic-pool",
        "executable_sha256": "synthetic-digest",
        "transcript_root": "/test/transcripts",
    }
    public_session = {
        "stream_id": "hosta:target",
        "session_generation": "generation-demo",
        "spawn_readiness": "pending",
        "spec_ids": ["spec_example__demo"],
        "status_card": {"goal": "Keep the card"},
        "usage": {"tokens": {"output": 17}},
    }
    payload = {
        "session": {
            **public_session,
            "token_hash": "synthetic-hash",
            "token_hash_version": 1,
            "jsonl_path": "/test/transcripts/session.jsonl",
            "observer_binding": {"executable": "/test/observer"},
            "account_binding": binding,
            "usage": {**public_session["usage"], "account_binding": binding},
        },
    }
    if rpc == "spawn_once" and success:
        public_session["pool_override"] = {"provider": "codex", "control_revision": 2}
        payload["session"]["pool_override"] = {
            **public_session["pool_override"], "pool_id": "synthetic-pool",
        }
    reply = {"type": f"{reply_type}.{'ok' if success else 'error'}", "ok": success, **payload}
    if not success:
        reply.update(error_code="test_refusal", error="Synthetic refusal")
    if rpc == "spawn_once" and not success:
        reply.update(error_code="account_pool_cap_reached", pool_id="synthetic-pool", control_revision=2)

    async def rpc_reply(*_args, **_kwargs):
        return dict(reply)

    monkeypatch.setattr(cli, rpc, rpc_reply)
    assert cli.main(argv) == (0 if success else 1)
    output = json.loads(capsys.readouterr().out)
    assert output["session"] == public_session
    assert "pool_id" not in output
    for key in reply.keys() - {"session", "pool_id"}:
        assert output[key] == reply[key]


@pytest.mark.parametrize("admitted", [True, False], ids=["admitted", "refused"])
def test_scheduled_spawn_acknowledgement_excludes_credential_metadata(monkeypatch, tmp_path, capsys, admitted):
    if admitted:
        public_reply = {
            "type": "schedule.insert.ok",
            "schedule": {"schedule_id": "sched-demo", "state": "pending", "target_host": "hosta"},
            "receipt_command": "agent-orch receipt --request-id schedule-demo",
            "request_id": "schedule-demo",
        }
        reply = public_reply
    else:
        public_reply = {
            "type": "schedule.insert.error",
            "error_code": "account_pool_cap_reached",
            "error": "account_pool_cap_reached",
            "control_revision": 2,
            "request_id": "schedule-demo",
        }
        reply = {**public_reply, "pool_id": "synthetic-pool"}

    exit_code, requests = _run_cli_against_mock(
        monkeypatch, tmp_path,
        ["spawn", "--provider", "codex", "--account", "primary", "--delay", "2m",
         "--request-id", "schedule-demo", "--no-watch"],
        lambda _request: reply,
    )

    assert len(requests) == 1
    assert requests[0]["type"] == "schedule.insert"
    assert requests[0]["account"] == "primary"
    assert exit_code == (0 if admitted else 1)
    assert json.loads(capsys.readouterr().out) == public_reply
