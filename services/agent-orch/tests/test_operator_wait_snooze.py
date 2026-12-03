"""The CLI sends exactly one durable-question snooze mutation."""
import json

import pytest

from agent_orch import cli


@pytest.mark.parametrize("flag,until", [
    (["--until", "2040-01-01T00:00:00Z"], "2040-01-01T00:00:00Z"),
    (["--clear"], None),
])
def test_prompt_snooze_sends_only_the_requested_mutation(monkeypatch, capsys, flag, until):
    config = object()
    monkeypatch.setattr(cli, "load_config", lambda: config)
    seen = []

    async def send(client_config, payload, *, timeout):
        assert client_config is config
        seen.append((payload, timeout))
        return {"type": "prompt.snooze.ok", "question": {"snoozed_until": until}}

    args = cli.build_parser().parse_args(["prompt", "snooze", "q-one", *flag, "--timeout", "5"])
    monkeypatch.setattr(cli, "prompt_snooze_once", send)
    assert args.func(args) == 0
    assert seen == [({"type": "prompt.snooze", "question_id": "q-one", "until": until}, 5.0)]
    assert json.loads(capsys.readouterr().out)["question"]["snoozed_until"] == until


@pytest.mark.parametrize("flags", [[], ["--clear", "--until", "2040-01-01T00:00:00Z"],
                                    ["--unt", "2040-01-01T00:00:00Z"], ["--cl"]])
def test_prompt_snooze_requires_exactly_one_form(flags):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["prompt", "snooze", "q-one", *flags])


def test_prompt_snooze_refuses_two_return_times_before_sending(monkeypatch, capsys):
    def unexpected_config_read():
        pytest.fail("a conflicting command must stop before transport")

    monkeypatch.setattr(cli, "load_config", unexpected_config_read)
    args = cli.build_parser().parse_args([
        "prompt", "snooze", "q-one", "--until", "2040-01-01T00:00:00Z", "--until", "2041-01-01T00:00:00Z",
    ])
    assert args.func(args) == 2
    assert "provide --until once" in capsys.readouterr().err
