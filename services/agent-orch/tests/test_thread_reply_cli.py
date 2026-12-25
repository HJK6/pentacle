"""A lead sends only a message, its state, and the input identity."""
import pytest
import agent_orch.cli as cli


@pytest.mark.parametrize("flags,state", [(["--ack"], "acknowledged"), (["--final"], "final"),
                                         ([], None), (["--ack", "--final"], None)])
def test_reply(monkeypatch, flags, state):
    parser = cli.build_parser()
    argv = ["thread-ledger", "thread", "reply", "first", *flags, "--message", "Received"]
    if not state:
        with pytest.raises(SystemExit) as error:
            parser.parse_args(argv)
        assert error.value.code == 2
        return
    seen = []

    async def rpc(_config, payload, **_options):
        seen.append(payload)
        return {"type": payload["type"] + ".ok", "text": "Received"}

    monkeypatch.setattr(cli, "assistant_once", rpc)
    args = parser.parse_args(argv)
    assert args.func(args) == 0
    assert seen == [dict(type="thread_ledger.thread.reply", message_id="first", message="Received", state=state)]


@pytest.mark.parametrize("verb", ["reply", "answer"])
def test_reply_commands_exclude_standalone_promise_options(verb, capsys):
    with pytest.raises(SystemExit) as exit:
        cli.build_parser().parse_args(["thread-ledger", "thread", verb, "--help"])
    assert exit.value.code == 0
    options = capsys.readouterr().out
    assert "--owes" not in options and "--closes" not in options and "--updates" not in options


@pytest.mark.parametrize("argv,payload", [
    (["thread", "reply", "first", "--return", "--reason", "Not mine"],
     dict(type="thread_ledger.thread.reply", message_id="first", state="returned", reason="Not mine")),
    (["thread", "take-back", "first", "--reason", "wrong_mark"],
     dict(type="thread_ledger.thread.take-back", message_id="first", reason="wrong_mark")),
    (["home-routes", "--since", "2026-12-01T00:00:00Z", "--limit", "5"],
     dict(type="thread_ledger.home.routes", since="2026-12-01T00:00:00Z", limit=5)),
    (["thread", "reply", "first", "--return"], None),
    (["thread", "reply", "first", "--return", "--reason", "Not mine", "--message", "Hello"], None),
    (["thread", "reply", "first", "--final", "--message", "Hello", "--reason", "Not mine"], None)])
def test_marked_message_commands(monkeypatch, argv, payload):
    seen = []

    async def rpc(_config, sent, **_options):
        seen.append(sent)
        return {"type": sent["type"] + ".ok", "text": "Done"}

    monkeypatch.setattr(cli, "assistant_once", rpc)
    args = cli.build_parser().parse_args(["thread-ledger", *argv])
    assert args.func(args) == (0 if payload else 2)
    assert seen == ([payload] if payload else [])
