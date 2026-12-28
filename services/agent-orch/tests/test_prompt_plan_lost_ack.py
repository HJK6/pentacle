"""A lost acknowledgement must not turn a plan or replacement into an inline ask."""

import json
from hashlib import sha256

import pytest

from agent_orch import cli
from test_prompt_cli import _Daemon


@pytest.mark.parametrize("case", ["plan", "supersedes"])
def test_lost_ask_ack_preserves_question_identity(tmp_path, monkeypatch, capsys, case):
    daemon = _Daemon(monkeypatch)
    markdown = "Check **the private survey**.\r\n"
    flags = ["--kind", "decision", "--option", "Approve=approve", "--option", "Revise=revise"]
    if case == "plan":
        path = tmp_path / "card.json"
        path.write_bytes(json.dumps({"plan": {"markdown": markdown}}).encode("utf-8"))
        flags.extend(["--card-file", str(path)])
    else:
        flags.extend(["--supersedes", "q-previous"])

    async def lose_ack(config, payload, *, timeout):
        daemon.asked.append(payload)
        raise TimeoutError("lost acknowledgement")

    monkeypatch.setattr(cli, "prompt_ask_once", lose_ack)
    result = daemon.run(*flags)
    captured = capsys.readouterr()
    sent, = daemon.asked
    assert sent["envelope"]["question_id"] == "q-typed"
    if case == "plan":
        assert sent["envelope"]["card"]["plan"] == {
            "markdown": markdown, "revision": sha256(markdown.encode("utf-8")).hexdigest(),
        }
        assert "supersedes_question_id" not in sent
    else:
        assert sent["supersedes_question_id"] == "q-previous"
        assert "plan" not in sent["envelope"]["card"]

    response = json.loads(captured.out)
    assert result == 67, response["type"]
    assert response["type"] == "prompt.error" and response["error_code"] == "timeout"
    assert response["question_id"] == "q-typed"
    assert "inline_prompt" not in response
    assert "AGENT_QUESTION_V1" not in captured.out + captured.err
    assert "private survey" not in captured.out + captured.err
