"""`agent-orch provider` sends the existing account RPC and maps each state to an exit code."""
import json

import pytest

from agent_orch import cli


def run(monkeypatch, argv, reply):
    from agent_orch import config, stream_id, wsclient
    monkeypatch.setattr(config, "load_config", object)
    monkeypatch.setattr(stream_id, "discover_leader_stream_id_short", lambda _: "host-a:front-desk")
    seen = []

    async def rpc(config, payload, **kwargs):
        seen.append(payload)
        return reply
    monkeypatch.setattr(wsclient, "account_once", rpc)
    args = cli.build_parser().parse_args(argv)
    return args.func(args), seen


def operation(state, **extra):
    return {"type": "account.ok", "operation": {"operation_id": "pcu-codex-01800-x", "provider": "codex",
            "version": "0.180.0", "state": state, "cells": {}, **extra}}


def test_upgrade_sends_one_account_rpc_with_its_flags(monkeypatch, capsys):
    code, seen = run(monkeypatch, ["provider", "upgrade", "codex", "0.180.0", "--allow-waiting", "--canary-only",
                                   "--canary-model", "gpt-fixture"], operation("staging"))
    assert code == 0
    assert seen == [{"type": "account", "action": "provider-upgrade", "from_stream_id": "host-a:front-desk",
                     "request_id": seen[0]["request_id"], "provider": "codex", "version": "0.180.0",
                     "allow_waiting": True, "canary_only": True, "canary_model": "gpt-fixture"}]
    assert "codex 0.180.0: staging" in capsys.readouterr().out


def test_named_rehearsal_forwards_target(monkeypatch):
    code, seen = run(monkeypatch, ["provider", "upgrade", "codex", "0.180.0", "--canary-only",
                                   "--canary-cell", "host-b:primary"], operation("staging"))
    assert code == 0 and seen[0]["canary_cell"] == "host-b:primary" and seen[0]["canary_only"]


@pytest.mark.parametrize("state,code", [("done", 0), ("rolling", 0), ("staging", 0), ("rolled_back", 1),
                                        ("failed_before_mutation", 1), ("drain_required", 1), ("parked", 1),
                                        ("abandoned", 1)])
def test_exit_code_for_each_state(monkeypatch, capsys, state, code):
    assert run(monkeypatch, ["provider", "cancel", "codex"], operation(state))[0] == code


def test_status_prints_cells_seats_last_outcome_unmanaged_process_and_next_action(monkeypatch, capsys):
    reply = {"type": "account.ok", "operations": [{
        "operation_id": "pcu-codex-01800-x", "provider": "codex", "version": "0.180.0", "state": "parked",
        "park_reason": "account_repin_home_busy", "next_action": "provider cancel",
        "park_detail": {"unmanaged": [{"pid": 4242, "path": "/opt/unknown/codex"}],
                        "unexpected_keys": ["reason"]},
        "cells": {"host-a:ours": {"state": "waiting_for_drain", "seats": ["host-a:worker"]},
                  "host-b:sai": {"state": "rolling", "last_outcome": {"code": "account_repin_home_busy"}},
                  "host-c:ours": {"state": "skipped", "reason": "offline"}}}]}
    code, seen = run(monkeypatch, ["provider", "status"], reply)
    out = capsys.readouterr().out
    assert code == 1 and seen[0]["action"] == "provider-status" and "provider" not in seen[0]
    assert "host-a:ours waiting_for_drain waiting on host-a:worker" in out
    assert "host-b:sai rolling last host outcome account_repin_home_busy" in out
    assert "host-c:ours skipped (offline)" in out
    assert "unmanaged provider process pid 4242 at /opt/unknown/codex" in out
    assert "unexpected identity keys: reason" in out
    assert "next: provider cancel" in out


def test_drain_required_lists_seats_and_json_mode(monkeypatch, capsys):
    reply = {"type": "account.ok", "operation": {"state": "drain_required", "provider": "codex", "version": "0.180.0",
                                                 "seats": {"host-a:ours": ["host-a:worker"]}, "next_action": "drain"}}
    code, _ = run(monkeypatch, ["provider", "upgrade", "codex", "0.180.0", "--json"], reply)
    assert code == 1 and json.loads(capsys.readouterr().out)["operation"]["seats"] == {"host-a:ours": ["host-a:worker"]}


def test_abandon_requires_ack_and_errors_are_non_zero(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["provider", "abandon", "codex"])
    code, seen = run(monkeypatch, ["provider", "abandon", "codex", "--ack", "operator accepted"],
                     {"type": "account.error", "error_code": "provider_upgrade_not_parked"})
    assert code == 1 and seen[0]["ack"] == "operator accepted"
