"""A start and a schedule name their thread, or no thread with a reason."""
from __future__ import annotations

import pytest

from agent_orch import cli
from agent_orch.config import Config

THREAD = "thr-" + "0" * 32
SPEC = "spec_example__start"
START = ["spawn", "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "high", "--role", "worker",
         "--spec-id", SPEC, "--objective", "Look", "--initial-prompt", "Look."]
RULE = ["schedule", "recurring", "add", "--name", "Nightly", "--every", "daily", "--at-time", "02:00", "--provider", "codex",
        "--model", "gpt-6.2-sol", "--effort", "high", "--spec-id", SPEC, "--objective", "Nightly", "--initial-prompt", "Run."]
COMMANDS = {
    "spawn": START, "schedule.insert": [*START, "--delay", "1h"], "schedule.recurring.create": RULE,
    "schedule.reschedule": ["schedule", "reschedule", "sched-1", "--delay", "1h"],
    "schedule.recurring.update": ["schedule", "recurring", "set", "rule-1"],
}


@pytest.fixture
def sent(monkeypatch, tmp_path):
    payloads = []

    async def reply(_config, payload, timeout):
        payloads.append(dict(payload))
        return {"type": payload["type"] + ".ok", "ok": True, "stream_id": "host-a:child"}

    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "", "host-a", tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "host-a:leader")
    monkeypatch.setattr(cli, "spawn_once", reply)
    monkeypatch.setattr(cli, "schedule_once", reply)
    return payloads


def run(argv):
    args = cli.build_parser().parse_args(argv)
    return args.func(args)


@pytest.mark.parametrize("verb", COMMANDS)
def test_each_form_reaches_the_daemon(sent, capsys, verb):
    for flags, fields in ((["--thread", THREAD], {"thread_id": THREAD}),
                          (["--no-thread", "Routine check"], {"no_thread_reason": "Routine check"}),
                          # The daemon answers both together and a blank with its own code.
                          (["--thread", THREAD, "--no-thread", ""], {"thread_id": THREAD, "no_thread_reason": ""})):
        assert run([*COMMANDS[verb], *flags]) == 0
        payload = sent[-1]
        assert payload["type"] == verb
        assert {key: payload[key] for key in ("thread_id", "no_thread_reason") if key in payload} == fields
    if verb != "schedule.recurring.update":
        assert run(COMMANDS[verb]) == 0
        assert not {"thread_id", "no_thread_reason"} & sent[-1].keys()
    capsys.readouterr()


def test_another_choice_keeps_the_derived_key(sent, capsys):
    """The daemon then refuses the changed repeat instead of starting a second seat."""
    for flags in ([], ["--thread", THREAD], ["--no-thread", "Routine check"]):
        assert run([*START, *flags]) == 0
    assert len({payload["idempotency_key"] for payload in sent}) == 1
    capsys.readouterr()


def test_help_names_both_forms(capsys):
    for command in (["spawn"], ["schedule", "reschedule"], ["schedule", "recurring", "add"], ["schedule", "recurring", "set"]):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args([*command, "--help"])
        text = capsys.readouterr().out
        assert "--thread THREAD_ID" in text and "--no-thread REASON" in text
