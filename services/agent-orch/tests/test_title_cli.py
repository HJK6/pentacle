from __future__ import annotations

import json
from argparse import Namespace

import pytest
from test_wsclient import StubServer

from agent_orch import cli
from agent_orch.config import Config


def _args(**overrides):
    data = {
        "text": ["Foo Bar"],
        "timeout": 1.0,
    }
    data.update(overrides)
    return Namespace(**data)


def test_title_parser_accepts_quoted_or_unquoted_words():
    quoted = cli.build_parser().parse_args(["title", "Foo Bar"])
    unquoted = cli.build_parser().parse_args(["title", "Foo", "Bar"])

    assert quoted.text == ["Foo Bar"]
    assert unquoted.text == ["Foo", "Bar"]


def test_title_uses_agent_orch_stream_id_and_splits_session_on_first_colon(monkeypatch, capsys, tmp_path):
    calls = []

    async def fake_rename_once(config, host, session_name, display_name, *, source, timeout):
        calls.append(
            {
                "config": config,
                "host": host,
                "session_name": session_name,
                "display_name": display_name,
                "source": source,
                "timeout": timeout,
            }
        )
        return {"type": "rename.ok", "session": {"stream_id": f"{host}:{session_name}", "display_name": display_name}}

    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-session-with-dashes")
    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hostb", tmp_path))
    monkeypatch.setattr(cli, "rename_once", fake_rename_once)

    assert cli.title(_args()) == 0

    assert calls == [
        {
            "config": calls[0]["config"],
            "host": "hostb",
            "session_name": "codex-session-with-dashes",
            "display_name": "Foo Bar",
            "source": "agent",
            "timeout": 1.0,
        }
    ]
    assert json.loads(capsys.readouterr().out)["type"] == "rename.ok"


def test_title_splits_only_on_first_colon_when_session_has_extra_colons(monkeypatch, capsys, tmp_path):
    # Regression guard: the resolved stream id is host:session_name, but a
    # session_name may itself contain colons. The split must be on the FIRST
    # colon only; a future rsplit/full-split regression would route the rename
    # to the wrong host/session. (Hardening from Stage A code QA.)
    calls = []

    async def fake_rename_once(_config, host, session_name, display_name, *, source, timeout):
        calls.append((host, session_name, display_name, source, timeout))
        return {"type": "rename.ok"}

    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-hostb-1:2-foo")
    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hostb", tmp_path))
    monkeypatch.setattr(cli, "rename_once", fake_rename_once)

    assert cli.title(_args()) == 0

    assert calls == [("hostb", "codex-hostb-1:2-foo", "Foo Bar", "agent", 1.0)]


def test_title_prefers_pentacle_stream_id_over_agent_orch_stream_id(monkeypatch, tmp_path):
    calls = []

    async def fake_rename_once(_config, host, session_name, display_name, *, source, timeout):
        calls.append((host, session_name, display_name, source, timeout))
        return {"type": "rename.ok"}

    monkeypatch.setenv("PENTACLE_STREAM_ID", "hosta:claude-top")
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-ignored")
    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hostb", tmp_path))
    monkeypatch.setattr(cli, "rename_once", fake_rename_once)

    assert cli.title(_args(text=["Better", "Title"], timeout=2.0)) == 0

    assert calls == [("hosta", "claude-top", "Better Title", "agent", 2.0)]


def test_title_requires_resolved_valid_self_stream_id(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hostb", tmp_path))
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: None)

    assert cli.title(_args()) == 2

    captured = capsys.readouterr()
    assert "stream_id_unknown" in captured.err


@pytest.mark.parametrize(
    ("reply", "exit_code"),
    [
        ({"type": "rename.ok"}, 0),
        ({"type": "rename.error", "error_code": "rename_failed", "error": "Rename failed"}, 1),
        ({"type": "rename.error"}, 1),
    ],
)
def test_title_prints_only_public_response_fields(monkeypatch, capsys, tmp_path, reply, exit_code):
    public_session = {"stream_id": "fixture:example", "display_name": "Example Title"}
    private_fields = {
        "token_hash": "synthetic-token-hash",
        "account_binding": {
            "home": "synthetic-home",
            "provider_id": "synthetic-provider",
            "pool_id": "synthetic-pool",
            "executable_sha256": "synthetic-executable-hash",
        },
        "transcript": {"jsonl_path": "synthetic-transcript-path"},
    }

    async def fake_rename_once(*_args, **_kwargs):
        return {
            **reply,
            "session": {**public_session, **private_fields},
            "request_id": "synthetic-request",
        }

    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", public_session["stream_id"])
    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "fixture", tmp_path))
    monkeypatch.setattr(cli, "rename_once", fake_rename_once)

    assert cli.main(["title", public_session["display_name"]]) == exit_code

    stdout = capsys.readouterr().out
    private_keys = (
        private_fields.keys()
        | private_fields["account_binding"].keys()
        | private_fields["transcript"].keys()
    )
    assert not sorted(field for field in private_keys if f'"{field}"' in stdout)
    output = json.loads(stdout)
    expected = {**reply, "session": public_session} if exit_code == 0 else reply
    assert output == expected


@pytest.mark.parametrize(
    ("reply", "expected", "exit_code"),
    [
        pytest.param(
            {"type": "rename.ok", "session": {"stream_id": {"token_hash": None}, "display_name": "Example Title"}},
            {"type": "rename.ok", "session": {"stream_id": None, "display_name": "Example Title"}},
            0,
            id="stream-id",
        ),
        pytest.param(
            {"type": "rename.ok", "session": {"stream_id": "fixture:example", "display_name": {"token_hash": None}}},
            {"type": "rename.ok", "session": {"stream_id": "fixture:example", "display_name": None}},
            0,
            id="display-name",
        ),
        pytest.param(
            {"type": "rename.ok", "session": {"stream_id": [], "display_name": False}},
            {"type": "rename.ok", "session": {"stream_id": None, "display_name": None}},
            0,
            id="list-and-bool",
        ),
        pytest.param(
            {"type": "rename.error", "error_code": "rename_failed", "error": {"token_hash": None}},
            {"type": "rename.error", "error_code": "rename_failed", "error": "Rename failed"},
            1,
            id="error-object",
        ),
        pytest.param(
            {"type": "rename.error", "error_code": "title_too_long", "error": "This title has 6 words."},
            {"type": "rename.error", "error_code": "title_too_long", "error": "This title has 6 words."},
            1,
            id="title-too-long",
        ),
        pytest.param(
            {"type": "rename.error", "error_code": 12},
            {"type": "rename.error", "error_code": "invalid_error_code"},
            1,
            id="error-code-number",
        ),
        pytest.param(
            {"type": "rename.error", "error_code": "internal_error", "error": "Unexpected token_hash field"},
            {"type": "rename.error", "error_code": "internal_error", "error": "Rename failed"},
            1,
            id="internal-error",
        ),
        pytest.param({"type": "hello.error", "error": {"token_hash": None}}, None, 66, id="auth-error"),
    ],
)
def test_title_sanitizes_daemon_reply(monkeypatch, capsys, tmp_path, reply, expected, exit_code):
    async def handler(ws):
        assert json.loads(await ws.recv())["type"] == "hello"
        request = json.loads(await ws.recv())
        assert request["type"] == "rename"
        await ws.send(json.dumps({**reply, "request_id": request["request_id"]}))
        await ws.wait_closed()

    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "fixture:example")
    monkeypatch.delenv("AGENT_ORCH_STREAM_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_ORCH_STREAM_TOKEN_FILE", raising=False)
    with StubServer(handler) as daemon:
        monkeypatch.setattr(cli, "load_config", lambda: Config(daemon.url, "", "fixture", tmp_path))
        assert cli.main(["title", "--timeout", "2", "Example Title"]) == exit_code

    captured = capsys.readouterr()
    if "token_hash" in captured.out or "token_hash" in captured.err:
        pytest.fail("title printed a private field name", pytrace=False)
    if exit_code == 66:
        assert not captured.out
        assert captured.err == "agent-orch title: auth failed\n"
    else:
        assert not captured.err
        assert json.loads(captured.out) == expected



@pytest.mark.parametrize(
    ("thread", "expected"),
    [
        ({"thread_id": "thr-" + "a" * 32, "filing_sequence": 0, "extra": "x"},
         {"thread_id": "thr-" + "a" * 32, "filing_sequence": 0}),
        ({"thread_id": "thr-" + "a" * 32, "filing_sequence": True}, None),
        ({"thread_id": 7, "filing_sequence": 0}, None),
        (None, None),
    ],
)
def test_title_prints_a_plus_leads_thread_and_filing_sequence_only(monkeypatch, capsys, tmp_path, thread, expected):
    async def fake_rename_once(config, host, session_name, display_name, *, source, timeout):
        reply = {"type": "rename.ok", "session": {"stream_id": f"{host}:{session_name}", "display_name": display_name}}
        return reply if thread is None else {**reply, "thread": thread}

    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:lead")
    monkeypatch.setattr(cli, "load_config", lambda: Config("ws://test", "tok", "hostb", tmp_path))
    monkeypatch.setattr(cli, "rename_once", fake_rename_once)

    assert cli.title(_args()) == 0
    printed = json.loads(capsys.readouterr().out)
    session = {"stream_id": "hostb:lead", "display_name": "Foo Bar"}
    assert printed == ({"type": "rename.ok", "session": session} if expected is None
                       else {"type": "rename.ok", "session": session, "thread": expected})
