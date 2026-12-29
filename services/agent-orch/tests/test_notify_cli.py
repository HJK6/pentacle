from __future__ import annotations

import json
from argparse import Namespace

import pytest

from agent_orch import cli
from agent_orch.config import Config


def _args(**overrides):
    data = {
        "message": "scrape done, 142 leads",
        "ask": None,
        "title": None,
        "producer": None,
        "severity": "info",
        "ttl": None,
        "dedup_key": None,
        "button": [],
        "actions": None,
        "await_answer": False,
        "resolve_dedup_key": None,
        "timeout": 1.0,
        "from_stream_id": None,
    }
    data.update(overrides)
    return Namespace(**data)


def test_notify_parser_accepts_message():
    message = cli.build_parser().parse_args(["notify", "--message", "scrape done", "--dedup-key", "scrape:done"])

    assert message.message == "scrape done"
    assert message.dedup_key == "scrape:done"


@pytest.mark.parametrize("argv", [
    ["--ask", "Re-run scrape?"],
    ["--ask", "Re-run scrape?", "--button", "Yes", "--button", "No", "--await-answer"],
    ["--message", "scrape done", "--button", "Yes"],
    ["--message", "scrape done", "--actions", '[{"kind": "ack"}]'],
    ["--message", "scrape done", "--await-answer"],
])
def test_notify_refuses_a_question_and_points_to_prompt(argv, monkeypatch, capsys):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("nothing may be read or sent")

    monkeypatch.setattr(cli, "load_config", unexpected)
    monkeypatch.setattr(cli, "notification_create_once", unexpected)

    assert cli.notify(cli.build_parser().parse_args(["notify", *argv])) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "agent-orch prompt ask" in out.err


def test_notify_message_payload_defaults_producer_to_caller():
    payload = cli._notification_create_payload_from_args(
        _args(title="Scrape finished", ttl=60),
        caller_stream_id="hostb:codex-a",
    )

    assert payload == {
        "type": "notification.create",
        "from_stream_id": "hostb:codex-a",
        "producer": "hostb:codex-a",
        "severity": "info",
        "actions": [],
        "title": "Scrape finished",
        "body": "scrape done, 142 leads",
        "ttl_seconds": 60,
    }


def test_notify_message_payload_accepts_dedup_key():
    payload = cli._notification_create_payload_from_args(
        _args(dedup_key="cadence:validation:path"),
        caller_stream_id="hosta:codex-a",
    )

    assert payload["dedup_key"] == "cadence:validation:path"


@pytest.mark.parametrize("severity,note", [("info", "stored, alerts nobody"), ("warning", None), ("critical", None)])
def test_notify_sends_the_message_and_says_when_it_alerts_nobody(severity, note, monkeypatch, capsys, tmp_path):
    calls = []

    async def fake_create(config, payload, timeout):
        calls.append((payload, timeout))
        return {"type": "notification.create.ok", "notification": {"notification_id": "notif-1"}}

    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hostb", tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "hostb:codex-a")
    monkeypatch.setattr(cli, "notification_create_once", fake_create)

    assert cli.notify(_args(severity=severity)) == 0
    [(payload, timeout)] = calls
    assert payload["title"] == "scrape done, 142 leads" and payload["actions"] == [] and timeout == 1.0
    assert "answer_to_stream_id" not in payload
    out = json.loads(capsys.readouterr().out)
    assert out["type"] == "notification.create.ok" and out["notification"]["notification_id"] == "notif-1"
    assert out.get("note") == note


def test_notify_rejects_empty_resolution_key_before_loading_config(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: pytest.fail("empty key reached configuration"))
    args = cli.build_parser().parse_args(["notify", "--resolve-dedup-key", ""])
    assert cli.notify(args) == 2
    assert "--resolve-dedup-key" in capsys.readouterr().err


def test_notify_resolve_dedup_key_calls_dedup_rpc(monkeypatch, capsys, tmp_path):
    calls = []

    async def fake_resolve(config, payload, timeout):
        calls.append((payload, timeout))
        return {"type": "notification.resolve_by_dedup.ok", "resolved": True}

    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hosta", tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "hosta:codex-a")
    monkeypatch.setattr(cli, "notification_resolve_by_dedup_once", fake_resolve)

    assert cli.notify(_args(message=None, resolve_dedup_key="auto-heal:x", producer="memory-cadence")) == 0
    assert calls == [
        (
            {
                "type": "notification.resolve_by_dedup",
                "producer": "memory-cadence",
                "dedup_key": "auto-heal:x",
                "by": "hosta:codex-a",
            },
            1.0,
        )
    ]
    assert json.loads(capsys.readouterr().out)["resolved"] is True


def test_notify_resolve_dedup_key_targets_agent_questions_by_default(
    monkeypatch, capsys, tmp_path
):
    calls = []

    async def fake_resolve(config, payload, timeout):
        calls.append((payload, timeout))
        return {"type": "notification.resolve_by_dedup.ok", "resolved": True}

    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hosta", tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "hosta:codex-a")
    monkeypatch.setattr(cli, "notification_resolve_by_dedup_once", fake_resolve)

    assert cli.notify(
        _args(message=None, resolve_dedup_key="agent-question:hosta:claude-a:q-1")
    ) == 0
    assert calls[0][0]["producer"] == "agent_question.v1"
    assert json.loads(capsys.readouterr().out)["resolved"] is True


def test_notify_payload_is_provider_agnostic():
    claude_payload = cli._notification_create_payload_from_args(
        _args(),
        caller_stream_id="hostb:claude-a",
    )
    codex_payload = cli._notification_create_payload_from_args(
        _args(),
        caller_stream_id="hostb:codex-a",
    )

    for payload in (claude_payload, codex_payload):
        payload.pop("producer")
        payload.pop("from_stream_id")
    assert claude_payload == codex_payload


def test_wmi_notify_cli_contract():
    args = cli.build_parser().parse_args([
        "notify", "--message", "Synthetic WMI receipt", "--title", "Synthetic WMI backup failure",
        "--from", "amaterasu:wmi-pg-dailybackup", "--producer", "amaterasu:wmi-pg-dailybackup",
        "--destination", "pentacle-updates", "--severity", "critical",
        "--dedup-key", "wmi-backup|synthetic|2026-10-06",
    ])
    payload = cli._notification_create_payload_from_args(args, caller_stream_id=args.from_stream_id)
    assert payload["destination"] == "pentacle-updates"
    assert payload["body"] == "Synthetic WMI receipt"
    assert payload["actions"] == []


@pytest.mark.parametrize("missing", ["title", "destination", "dedup_key", "message"])
def test_wmi_notify_requires_operational_card_fields(missing):
    args = _args(title="Synthetic failure", destination="pentacle-updates",
                 dedup_key="wmi-backup|synthetic|2026-10-06")
    setattr(args, missing, None)
    with pytest.raises(ValueError, match="WMI backup notify requires"):
        cli._notification_create_payload_from_args(args, caller_stream_id="amaterasu:wmi-pg-dailybackup")
