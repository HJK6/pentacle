"""Plan authoring computes the revision. A relay must always give its own proof."""

from hashlib import sha256
import json
from pathlib import Path

import pytest

from agent_orch import cli
from test_prompt_cli import _Daemon

FIXTURE = Path(__file__).resolve().parents[3] / "test/fixtures/plan_fixtures_v1.json"
SHA = "78f4f333c7bf03cb7dc2e8f6d52f8f40d22614f299e4d49164ef2ea8b7a4407d"


@pytest.fixture
def cases():
    raw = FIXTURE.read_bytes()
    assert sha256(raw).hexdigest() == SHA
    return json.loads(raw)


def ask(daemon, path, *extra):
    return daemon.run("--kind", "decision", "--option", "Approve=approve", "--option", "Revise=revise",
                      "--card-file", str(path), *extra)


@pytest.mark.parametrize("name", ["crlf", "unicode", "maximum"])
def test_card_file_derives_revision_from_exact_markdown(cases, name, monkeypatch, tmp_path):
    daemon = _Daemon(monkeypatch)
    plan = cases["examples"][name]
    path = tmp_path / "card.json"
    path.write_bytes(json.dumps({"plan": {"markdown": plan["markdown"]}}, ensure_ascii=False).encode("utf-8"))
    assert ask(daemon, path) == 0
    payload, = daemon.asked
    assert payload["envelope"]["card"]["plan"] == plan
    assert "supersedes_question_id" not in payload


def test_supersedes_names_old_question_in_same_ask(cases, monkeypatch, tmp_path):
    daemon = _Daemon(monkeypatch)
    path = tmp_path / "change.json"
    plan = cases["examples"]["changed"]
    path.write_bytes(json.dumps({"plan": {"markdown": plan["markdown"]}}).encode())
    old = cases["first"]["question_id"]
    assert ask(daemon, path, "--supersedes", old) == 0
    payload, = daemon.asked
    assert payload["supersedes_question_id"] == old
    assert payload["envelope"]["question_id"] != old
    assert payload["envelope"]["card"]["plan"] == plan


def test_card_file_rejects_invalid_utf8_and_overflow_before_send(cases, monkeypatch, tmp_path):
    daemon = _Daemon(monkeypatch)
    path = tmp_path / "invalid.json"
    for part in cases["invalid_utf8_hex"]:
        path.write_bytes(b'{"plan":{"markdown":"' + bytes.fromhex(part) + b'"}}')
        assert ask(daemon, path) == 2
    raw = b'{"plan":{"markdown":"Map"}}'
    path.write_bytes(raw.ljust(256 * 1024 + 1, b" "))
    assert ask(daemon, path) == 2
    assert not daemon.asked and not daemon.uploads


def test_relay_does_not_infer_plan_revision_or_drop_source_proof(cases, monkeypatch, capsys):
    sent = []
    revision = cases["examples"]["all"]["revision"]
    question_id = cases["first"]["question_id"]

    async def answer(config, payload, *, timeout):
        sent.append(payload)
        if "plan_revision" not in payload:
            return {"type": "prompt.error", "ok": False, "error_code": "plan_revision_required"}
        return {"type": "prompt.answer.ok", "ok": True, "question": {"question_id": question_id}}

    async def no_lookup(*args, **kwargs):
        pytest.fail("the relay must not fetch an answer revision")

    monkeypatch.setattr(cli, "prompt_answer_once", answer)
    monkeypatch.setattr(cli, "prompt_status_once", no_lookup)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    args = ["prompt", "answer", question_id, "--select", "approve", "--text", "after the survey",
            "--source-message-id", "send-1797223229061-abdypy"]
    missing = cli.build_parser().parse_args(args)
    assert missing.func(missing) == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "plan_revision_required"
    assert len(sent) == 1 and "plan_revision" not in sent[0]
    explicit = cli.build_parser().parse_args([*args, "--plan-revision", revision])
    assert explicit.func(explicit) == 0
    assert sent[1] == dict(sent[0], plan_revision=revision)
    assert sent[1]["selections"] == ["approve"] and sent[1]["text"] == "after the survey"
    assert sent[1]["source_message_id"] == "send-1797223229061-abdypy"
