"""The desk's surface for fleet checks: the ledger setting path plus two heartbeat verbs."""
import asyncio

import pytest

from agent_orch import cli, wsclient
from agent_orch.config import Config


def run(args):
    parsed = cli.build_parser().parse_args(args)
    return parsed.func(parsed)


@pytest.fixture
def sent(monkeypatch):
    seen = []

    async def rpc(_config, payload, **_options):
        seen.append(payload)
        return {"type": payload["type"] + ".ok", "checks": [], "text": "ok"}
    monkeypatch.setattr(cli, "assistant_once", rpc)
    return seen


@pytest.mark.parametrize("name,value", [("check.fleet.mode", "observe"), ("check.fleet.interval_s", "600"),
                                        ("check.guidance.mode", "on")])
def test_settings_use_the_existing_ledger_setting_path(sent, capsys, name, value):
    assert run(["thread-ledger", "setting", "set", name, value]) == 0
    assert sent == [{"type": "thread_ledger.setting.set", "name": name, "value": value}]
    assert run(["thread-ledger", "setting", "get", name]) == 0
    assert sent[1] == {"type": "thread_ledger.setting.get", "name": name}


def test_checks_reads_and_check_remove_names_one_key(sent, capsys):
    assert run(["heartbeat", "checks"]) == 0
    assert run(["heartbeat", "check-remove", "fleet"]) == 0
    assert sent == [{"type": "heartbeat.checks"}, {"type": "heartbeat.check.remove", "key": "fleet"}]


def test_check_remove_requires_a_key():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["heartbeat", "check-remove"])


@pytest.mark.parametrize("verb,extra", [("heartbeat.checks", {}), ("heartbeat.check.remove", {"key": "fleet"})])
def test_a_seat_never_loads_an_operator_credential_for_the_heartbeat_verbs(monkeypatch, tmp_path, verb, extra):
    from agent_orch import send_boundary

    async def rpc(config, payload, *, prefix, timeout, from_stream_id):
        assert from_stream_id == "fixture:seat"
        assert send_boundary.resolve_operator_token(config).value == ""
        assert prefix == payload["type"] == verb
        return {"type": verb + ".ok"}
    monkeypatch.delenv("AGENT_ORCH_INTERNAL_LEADER_STREAM_ID", raising=False)
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "fixture:seat")
    monkeypatch.setattr(wsclient, "_one_shot_rpc", rpc)
    config = Config("ws://127.0.0.1:1", "fixture-operator-credential", "fixture", tmp_path)
    assert asyncio.run(wsclient.assistant_once(config, {"type": verb, **extra}))["type"] == verb + ".ok"


def test_an_unlisted_heartbeat_verb_is_still_refused(tmp_path):
    config = Config("ws://127.0.0.1:1", "fixture-operator-credential", "fixture", tmp_path)
    with pytest.raises(ValueError, match="assistant_verb_invalid"):
        asyncio.run(wsclient.assistant_once(config, {"type": "heartbeat.check.set", "key": "fleet"}))
