"""Tag arguments reach the wire without changing the child thread command."""
import json

import pytest

import agent_orch.cli as cli


@pytest.mark.parametrize("tail", [
    ["assistant", "publish", "--request-id", "key", "--composite-stream-id", "fixture:assistant",
     "--proactive", "--publish-kind", "prose", "--message", "example"],
    ["send-file", "--upload-id", "example", "--to", "fixture:assistant", "--proactive"],
    ["send-image", "example.png"],
    ["send-design-link", "project", "board"],
])
def test_publish_parser_supports_repeated_tag(tail):
    args = cli.build_parser().parse_args([*tail, "--tag", "goal:epic_example", "--tag", "lane:wl-example"])
    assert args.tags == ["goal:epic_example", "lane:wl-example"]


@pytest.mark.parametrize("tail,verb,fields", [
    (["tag", "add", "--subject", "direct_message:input", "--stream", "fixture:seat",
      "--tag", "none"], "tag.add", {"subject": "direct_message:input", "stream": "fixture:seat", "tag": "none"}),
    (["tags", "--subject", "publication:key"], "tags", {"subject": "publication:key"}),
    (["timeline", "--goal", "epic_example", "--limit", "10"], "timeline", {"goal": "epic_example", "limit": 10}),
    (["setting", "set", "thread.filing.enabled", "on"], "setting.set",
     {"name": "thread.filing.enabled", "value": "on"}),
    (["brief", "--lane", "wl-example"], "brief", {"lane": "wl-example"}),
    (["audit"], "audit", {}),
    (["rebuild"], "rebuild", {}),
])
def test_thread_ledger_request(monkeypatch, capsys, tail, verb, fields):
    seen = []
    async def rpc(_config, payload, **_options):
        seen.append(payload)
        return {"type": payload["type"] + ".ok", "text": "ledger output"}
    monkeypatch.setattr(cli, "assistant_once", rpc)
    args = cli.build_parser().parse_args(["thread-ledger", *tail])
    assert args.func(args) == 0
    assert seen == [{"type": "thread_ledger." + verb, **fields}]
    assert capsys.readouterr().out == "ledger output\n"


def test_send_file_passes_daemon_tags_and_errors(monkeypatch, capsys):
    seen = []
    async def rpc(_config, payload, **_options):
        seen.append(payload)
        if payload.get("tags"):
            return {"type": "assistant.publish.ok", "tags": ["none"], "tags_unresolved": None}
        return {"type": "assistant.publish.error", "error_code": "assistant_publish_tags_required"}
    monkeypatch.setattr(cli, "assistant_once", rpc)
    cmd = ["send-file", "--upload-id", "example", "--proactive", "--to", "fixture:assistant"]
    first = cli.build_parser().parse_args([*cmd, "--tag", "none"])
    assert first.func(first) == 0
    assert seen[0]["tags"] == ["none"]
    row = json.loads(capsys.readouterr().out)
    assert row["tags"] == ["none"] and row["tags_unresolved"] is None
    second = cli.build_parser().parse_args(cmd)
    assert second.func(second) == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "assistant_publish_tags_required"


def test_legacy_child_thread_parser():
    args = cli.build_parser().parse_args(["thread", "fixture:child", "--cursor", "5"])
    assert args.func is cli.thread
    assert args.cursor == "5"
