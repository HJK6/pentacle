"""`agent-orch prompt ask --kind input --subkind secret`: the card, its one option, and no inline fallback."""
from __future__ import annotations

import json

import pytest

from agent_orch import cli
from test_prompt_cli import _Daemon, _out

DECLINE = {"label": "I don’t have it", "value": "none"}
BASE = ("--kind", "input", "--subkind", "secret", "--secret-name", "cloudflare/api-token",
        "--secret-used-by", "DNS updates for example.org")


def test_flags_build_the_card_and_the_decline_option(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    assert daemon.run(*BASE, "--secret-field", "token:API token:secret") == 0
    assert _out(capsys)["type"] == "prompt.ask.ok"
    envelope = daemon.asked[0]["envelope"]
    assert envelope["card"] == {"v": 1, "kind": "input", "subkind": "secret", "secret": {
        "name": "cloudflare/api-token", "used_by": "DNS updates for example.org",
        "fields": [{"id": "token", "label": "API token", "secret": True}]}}
    assert envelope["response_mode"] == "single_choice" and envelope["options"] == [DECLINE]
    assert "allow_custom" not in envelope
    assert [a["value"]["answer"] for a in daemon.asked[0]["actions"]] == ["none"]


def test_two_fields_one_of_them_not_secret(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    assert daemon.run(*BASE, "--secret-field", "user:User name", "--secret-field", "password:Password:secret") == 0
    fields = daemon.asked[0]["envelope"]["card"]["secret"]["fields"]
    assert fields == [{"id": "user", "label": "User name", "secret": False},
                      {"id": "password", "label": "Password", "secret": True}]


def test_a_label_may_hold_a_colon_and_only_a_last_part_secret_marks_the_field(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    assert daemon.run(*BASE, "--secret-field", "token:Key: the long one:secret") == 0
    assert daemon.asked[0]["envelope"]["card"]["secret"]["fields"] == [
        {"id": "token", "label": "Key: the long one", "secret": True}]


def test_allow_custom_on_a_secret_card_warns_and_still_sends_no_text_box(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    assert daemon.run(*BASE, "--secret-field", "token:API token:secret", "--allow-custom") == 0
    captured = capsys.readouterr()
    assert captured.err == ("agent-orch prompt ask: warning: --allow-custom has no effect: "
                            "a secret card has no own-answer field\n")
    assert json.loads(captured.out)["type"] == "prompt.ask.ok"
    assert "allow_custom" not in daemon.asked[0]["envelope"]


@pytest.mark.parametrize("flags,needle", [
    ((*BASE,), "secret-field"),
    (("--kind", "input", "--subkind", "secret", "--secret-used-by", "x", "--secret-field", "t:T:secret"), "secret-name"),
    (("--kind", "input", "--subkind", "secret", "--secret-name", "a", "--secret-field", "t:T:secret"), "secret-used-by"),
    ((*BASE, "--secret-field", "t:T:secret", "--option", "Yes=yes"), "option"),
    ((*BASE, "--secret-field", "t:T:secret", "--response-mode", "free_text"), "secret_response_mode"),
    ((*BASE, "--secret-field", "t:T"), "secret_field_secret"),
    ((*BASE, "--secret-field", "tokenonly"), "id:label"),
    ((*BASE, "--secret-field", "Bad:T:secret"), "secret_field_id"),
    ((*BASE, "--secret-field", "t::secret"), "secret_field_label"),
    ((*BASE, "--secret-field", "a:A:secret", "--secret-field", "a:B"), "secret_field_duplicate"),
    ((*BASE, "--secret-field", "a:A:secret", "--secret-field", "b:B", "--secret-field", "c:C"), "secret_fields"),
    (("--kind", "input", "--subkind", "secret", "--secret-name", "Bad Name", "--secret-used-by", "x",
      "--secret-field", "t:T:secret"), "secret_name"),
    (("--kind", "input", "--subkind", "secret", "--secret-name", "a", "--secret-used-by", "x" * 61,
      "--secret-field", "t:T:secret"), "secret_used_by"),
    (("--kind", "approval", "--secret-name", "a", "--secret-used-by", "x", "--secret-field", "t:T:secret",
      "--option", "A=a"), "subkind secret"),
    (("--kind", "input", "--secret-name", "a", "--secret-used-by", "x", "--secret-field", "t:T:secret"),
     "subkind secret"),
])
def test_a_secret_card_that_breaks_a_rule_is_refused_before_anything_is_sent(monkeypatch, capsys, flags, needle):
    daemon = _Daemon(monkeypatch)
    assert daemon.run(*flags) == 2
    assert needle in _out(capsys)["message"]
    assert daemon.asked == []


def test_a_card_file_may_carry_the_secret_object_with_a_placeholder(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    card = tmp_path / "card.json"
    card.write_text(json.dumps({"secret": {"name": "portal/bids", "used_by": "Uploads", "fields": [
        {"id": "password", "label": "Password", "secret": True, "placeholder": "Paste it"}]}}))
    assert daemon.run("--kind", "input", "--subkind", "secret", "--card-file", str(card)) == 0
    assert daemon.asked[0]["envelope"]["card"]["secret"]["fields"][0]["placeholder"] == "Paste it"
    assert daemon.asked[0]["envelope"]["options"] == [DECLINE]
    capsys.readouterr()
    assert daemon.run(*BASE, "--secret-field", "t:T:secret", "--card-file", str(card)) == 2
    assert "both" in _out(capsys)["message"]


def test_an_unreachable_daemon_never_turns_a_secret_card_into_a_chat_question(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "fixture:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _offline(*_args, **_kw):
        raise OSError("offline")

    monkeypatch.setattr(cli, "prompt_ask_once", _offline)
    args = cli.build_parser().parse_args(
        ["prompt", "ask", "--question-id", "q-off", "--title", "Token", "--body", "Enter it on the card.",
         *BASE, "--secret-field", "token:API token:secret"])
    assert cli.prompt_ask(args) == 1
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["type"] == "prompt.error" and out["error_code"] == "secret_unavailable"
    assert "inline_prompt" not in out and "prompt.fallback" not in captured.out
    assert "Enter it on the card." not in captured.err


def test_help_names_the_secret_flags(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["prompt", "ask", "--help"])
    text = capsys.readouterr().out
    for flag in ("--secret-name", "--secret-used-by", "--secret-field"):
        assert flag in text
