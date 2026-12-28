"""The name is the only input. Even an unexpected server payload cannot reach stdout."""
import json

import pytest

from agent_orch import cli


@pytest.mark.parametrize("reply_type", ["prompt.ask.ok", "prompt.ask.error", "prompt.ask.held"])
def test_show_does_not_reprint_rpc_fields(monkeypatch, capsys, reply_type):
    sent = []

    async def send(config, payload, timeout):
        sent.append(payload)
        return {"type": reply_type, "unexpected": "discard-this", "error": "discard-this"}

    monkeypatch.setenv("PENTACLE_STREAM_ID", "fixture:v2-visible")
    monkeypatch.setattr(cli, "load_config", lambda: None)
    monkeypatch.setattr(cli, "prompt_ask_once", send)
    args = cli.build_parser().parse_args(["secret", "show", "/example/demo"])
    code = args.func(args)
    assert len(sent) == 1 and sent[0]["actions"][0]["value"]["answer"] == "not_shown"
    envelope = sent[0]["envelope"]
    assert envelope["producer_stream_id"] == "fixture:v2-visible"
    assert envelope["card"] == {"kind": "input", "subkind": "secret_view", "v": 1,
                                "secret_view": {"store": "ssm", "name": "/example/demo"}}
    assert len(envelope["options"]) == 1 and "allow_custom" not in envelope
    out, err = capsys.readouterr()
    assert "discard-this" not in out + err
    reply = json.loads(out)
    assert reply["question_id"] == envelope["question_id"]
    if reply_type in ("prompt.ask.ok", "prompt.ask.held"):
        assert code == 0 and reply["state"] == "requested"
    else:
        assert code != 0 and reply["error_code"] == "secret_view_unavailable"


@pytest.mark.parametrize("extra", [["--why", "test-private"], ["--list"], ["test-private"]])
def test_no_additional_inputs(extra, capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["secret", "show", "/example/demo", *extra])
    assert "test-private" not in capsys.readouterr().err


def test_malformed_name_never_leaves_the_cli(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: pytest.fail("unexpected RPC"))
    args = cli.build_parser().parse_args(["secret", "show", "test-private"])
    assert args.func(args) == 2
    out, err = capsys.readouterr()
    assert "test-private" not in out + err


def test_view_allowlist_prints_only_a_fixed_refusal(monkeypatch, capsys):
    async def denied(config, payload, timeout):
        return {"type": "prompt.error", "error_code": "secret_view_name_not_allowed", "message": "discard-this"}

    monkeypatch.setenv("PENTACLE_STREAM_ID", "fixture:v2-visible")
    monkeypatch.setattr(cli, "load_config", lambda: None)
    monkeypatch.setattr(cli, "prompt_ask_once", denied)
    args = cli.build_parser().parse_args(["secret", "show", "/example/demo"])
    assert args.func(args) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["message"] == "Viewing this entry is not allowed."
    assert "discard-this" not in out + err
