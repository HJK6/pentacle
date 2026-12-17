"""CLI transports one closed management verb, never a path or a caller identity in its body."""
import json

import pytest
from agent_orch import cli


@pytest.mark.parametrize("action", "list validate inventory stage apply status history reserve confirm finish usage".split())
def test_management_data(monkeypatch, tmp_path, action):
    sent = []
    monkeypatch.setattr(cli, "_assistant_call", lambda args, payload: sent.append(payload) or 0)
    path = tmp_path / "request.json"
    path.write_text(json.dumps({"id": "fixture"}))
    parsed = cli.build_parser().parse_args(["assistant", "learning", action, "--data-file", str(path)])
    assert parsed.func(parsed) == 0
    assert sent == [dict(type="assistant.learning.manage", action=action, args={"id": "fixture"})]


def test_bad_file_and_reload_do_not_send(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_assistant_call", lambda *_: pytest.fail("sent malformed request"))
    parser = cli.build_parser()
    parsed = parser.parse_args(["assistant", "learning", "stage", "--data", "[]"])
    assert parsed.func(parsed) == 2
    with pytest.raises(SystemExit):
        parser.parse_args(["assistant", "learning", "reload"])
