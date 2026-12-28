"""An ask with a plan and a local picture must fail before any plain ask."""

import json

import pytest

from agent_orch import cli
from test_prompt_cli import _Daemon, _PNG
from test_prompt_plan_cli import ask

PLAN_TEXT = "Review the synthetic survey before approving."


@pytest.fixture
def card_with_picture(tmp_path):
    picture = tmp_path / "plan.png"
    picture.write_bytes(_PNG)
    card = tmp_path / "card.json"
    card.write_text(json.dumps({
        "plan": {"markdown": f"# Plan\n\n{PLAN_TEXT}\n"},
        "blocks": [{"type": "image", "path": str(picture), "alt": "Survey illustration"}],
    }), encoding="utf-8")
    return card


def test_unthreaded_plan_picture_upload_timeout_never_falls_back(
    card_with_picture, monkeypatch, capsys,
):
    daemon = _Daemon(monkeypatch)

    async def upload_times_out(_config, data, *, timeout):
        daemon.uploads.append(data)
        raise TimeoutError("plan picture upload timed out")

    monkeypatch.setattr(cli, "upload_blob_once", upload_times_out)
    result = ask(daemon, card_with_picture)
    captured = capsys.readouterr()

    assert daemon.uploads == [_PNG], f"expected one picture upload: {captured.out}"
    assert daemon.asked == [], "an ask RPC followed the failed picture upload"
    response = json.loads(captured.out)
    assert (result, response.get("type"), response.get("error_code")) == (
        67, "prompt.error", "timeout",
    )
    output = captured.out + captured.err
    assert "inline_prompt" not in response
    assert "AGENT_QUESTION_V1" not in output
    assert "prompt.fallback" not in output
    assert PLAN_TEXT not in output


def test_invalid_supersedes_is_rejected_before_plan_picture_upload(
    card_with_picture, monkeypatch, capsys,
):
    cases = {
        "blank": ("   ", "previous question ID"),
        "self": ("q-typed", "different question ID"),
    }
    observed = {}
    for label, (previous_id, _) in cases.items():
        daemon = _Daemon(monkeypatch)
        result = ask(daemon, card_with_picture, "--supersedes", previous_id)
        captured = capsys.readouterr()
        observed[label] = (result, captured.out, len(daemon.uploads), len(daemon.asked))

    for label, (_, hint) in cases.items():
        result, stdout, _, _ = observed[label]
        response = json.loads(stdout)
        assert (result, response.get("type"), response.get("error_code")) == (
            2, "prompt.error", "prompt_invalid",
        ), f"{label}: {response!r}"
        message = response.get("message", "")
        assert "--supersedes" in message and hint in message, f"{label}: {message!r}"

    rpc_counts = {
        label: {"upload": uploads, "ask": asks}
        for label, (_, _, uploads, asks) in observed.items()
    }
    assert rpc_counts == {
        "blank": {"upload": 0, "ask": 0},
        "self": {"upload": 0, "ask": 0},
    }
