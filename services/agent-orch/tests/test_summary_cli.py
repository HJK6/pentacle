"""An agent saves the points of a long operator message in one short command."""
import io

import pytest

import agent_orch.cli as cli


@pytest.mark.parametrize("argv,stdin,fields", [
    (["ask@node-a:chat", "Move the visit"], "", dict(text="Move the visit")),
    (["ask@node-a:chat"], "One\nTwo\n", dict(text="One\nTwo\n")),
    (["ask@node-a:chat", "- One\n- Two", "--replace"], "", dict(text="- One\n- Two", replace=True)),
    (["ask@node-a:chat", "--show"], "", None),
    (["ask@node-a:chat"], " \n", 2), (["ask@node-a:chat", "One", "--show"], "", 2), (["ask@node-a:chat", "--show", "--replace"], "", 2),
])
def test_summary(monkeypatch, capsys, argv, stdin, fields):
    seen = []

    async def rpc(_config, payload, **_options):
        seen.append(payload)
        return {"type": payload["type"] + ".ok", "text": "Saved"}

    monkeypatch.setattr(cli, "assistant_once", rpc)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    args = cli.build_parser().parse_args(["summary", *argv])
    if fields == 2:
        assert args.func(args) == 2 and not seen
        assert "agent-orch summary:" in capsys.readouterr().err
        return
    assert args.func(args) == 0
    action = "show" if fields is None else "save"
    assert seen == [dict(type="thread_ledger.message.summary." + action, reference="ask@node-a:chat", **(fields or {}))]
    assert capsys.readouterr().out == "Saved\n"
