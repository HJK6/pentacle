from __future__ import annotations

import json

import pytest

from agent_orch import cli


def test_prompt_parser_accepts_ask_status_answer_cancel_and_list():
    parser = cli.build_parser()

    ask = parser.parse_args(
        [
            "prompt",
            "ask",
            "--title",
            "Choose",
            "--body",
            "Pick one",
            "--option",
            "Yes=yes",
        ]
    )
    ask_mode_alias = parser.parse_args(
        [
            "prompt",
            "ask",
            "--title",
            "Explain",
            "--body",
            "Why?",
            "--mode",
            "free_text",
        ]
    )
    status = parser.parse_args(["prompt", "status", "q-1"])
    answer = parser.parse_args(["prompt", "answer", "q-1", "--text", "typed answer"])
    cancel = parser.parse_args(["prompt", "cancel", "q-1", "--note", "moot"])
    listing = parser.parse_args(["prompt", "list", "--from", "hostb:codex-a", "--open"])

    assert ask.prompt_command == "ask"
    assert ask_mode_alias.response_mode == "free_text"
    assert status.question_id == "q-1"
    assert answer.text == "typed answer"
    assert cancel.question_id == "q-1"
    assert cancel.note == "moot"
    assert listing.from_stream_id == "hostb:codex-a"
    assert listing.open is True


def test_investigation_parser_accepts_decide_and_list():
    parser = cli.build_parser()

    decide = parser.parse_args(
        [
            "investigation",
            "decide",
            "inv-1",
            "--decision",
            "real_issue",
            "--proposed-fix",
            "patch it",
            "--affected-subsystem",
            "notification_spawn",
        ]
    )
    listing = parser.parse_args(["investigation", "list", "--status", "open"])
    drain = parser.parse_args(["investigation", "drain"])
    split = parser.parse_args(["investigation", "split", "inv-1", "--event-id", "event-2"])

    assert decide.investigation_command == "decide"
    assert decide.investigation_id == "inv-1"
    assert decide.decision == "real_issue"
    assert decide.affected_subsystem == "notification_spawn"
    assert listing.investigation_command == "list"
    assert listing.status == ["open"]
    assert drain.investigation_command == "drain"
    assert split.investigation_command == "split"
    assert split.event_id == "event-2"


def test_nexus_parser_and_read_commands(monkeypatch, capsys):
    parser = cli.build_parser()
    listing = parser.parse_args(["nexus", "list", "--all"])
    inspect = parser.parse_args(["nexus", "inspect", "example-repo"])
    context = parser.parse_args(["nexus", "context", "--since", "7"])
    assert listing.nexus_command == "list"
    assert listing.all is True
    assert inspect.identifier == "example-repo"

    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = []

    async def _nexus(_config, payload, *, timeout):
        seen.append((payload, timeout))
        return {"type": f"{payload['type']}.ok", "request_id": "n-1"}

    monkeypatch.setattr(cli, "nexus_once", _nexus)
    assert cli.nexus(listing) == 0
    assert cli.nexus(inspect) == 0
    assert cli.nexus(context) == 0
    output = capsys.readouterr().out.strip().splitlines()
    assert [json.loads(line)["type"] for line in output] == [
        "nexus.list.ok", "nexus.inspect.ok", "nexus.context.ok"
    ]
    assert seen[0][0] == {"type": "nexus.list", "all": True}
    assert seen[1][0]["identifier"] == "example-repo"
    assert seen[2][0]["since"] == 7


def test_nexus_mutation_and_auto_route_cli_are_not_exposed():
    parser = cli.build_parser()
    commands = [
        ["nexus", "declare", "child-domain", "--title", "Child", "--charter", "Own child decisions.", "--parent", "example-repo", "--audience", "scoped", "--binding", "repo:example", "--alias", "child", "--epoch", "4"],
        ["nexus", "register", "example-repo", "--mode", "watch"],
        ["nexus", "unregister", "example-repo"],
        ["nexus", "claim", "example-repo", "--override", "--confirmation-token", "tok"],
        ["nexus", "release", "example-repo", "--epoch", "4"],
        ["nexus", "route", "example-repo", "--kind", "decision", "--message", "Choose the safe path.", "--route-id", "route-fixed"],
        ["nexus", "route", "--auto", "--scope", "repo:example", "--kind", "decision", "--message", "Choose automatically."],
        ["nexus", "resolve", "example-repo", "--epoch", "4"],
        ["nexus", "archive", "example-repo", "--epoch", "4"],
    ]
    for argv in commands:
        if argv[1:2] == ["route"] and "--auto" not in argv:
            assert parser.parse_args(argv).nexus_command == "route"
            continue
        with pytest.raises(SystemExit):
            parser.parse_args(argv)


def test_investigation_decide_publishes_to_daemon(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = {}

    async def _investigation(_config, payload, *, timeout):
        seen["payload"] = payload
        seen["timeout"] = timeout
        return {
            "type": "investigation.decide.ok",
            "investigation": {
                "investigation_id": payload["investigation_id"],
                "decision_kind": payload["decision"]["decision"],
            },
        }

    monkeypatch.setattr(cli, "investigation_once", _investigation)
    args = cli.build_parser().parse_args(
        [
            "investigation",
            "decide",
            "inv-1",
            "--decision",
            "needs_more_information",
            "--question-id",
            "q-1",
            "--rationale",
            "need operator input",
            "--timeout",
            "5",
        ]
    )

    assert cli.investigation(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["type"] == "investigation.decide.ok"
    assert seen["payload"]["type"] == "investigation.decide"
    assert seen["payload"]["decision"]["question_id"] == "q-1"
    assert seen["timeout"] == 5.0

    args = cli.build_parser().parse_args(
        [
            "investigation",
            "decide",
            "inv-2",
            "--decision",
            "real_issue",
            "--proposed-fix",
            "patch it",
            "--affected-subsystem",
            "notification_spawn",
        ]
    )
    assert cli.investigation(args) == 0
    assert seen["payload"]["decision"]["affected_subsystem"] == "notification_spawn"


def test_investigation_split_publishes_to_daemon(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = {}

    async def _investigation(_config, payload, *, timeout):
        seen["payload"] = payload
        return {"type": "investigation.split.ok", "result": {"event_id": payload["event_id"]}}

    monkeypatch.setattr(cli, "investigation_once", _investigation)
    args = cli.build_parser().parse_args(
        ["investigation", "split", "inv-1", "--event-id", "event-2"]
    )

    assert cli.investigation(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["type"] == "investigation.split.ok"
    assert seen["payload"]["type"] == "investigation.split"
    assert seen["payload"]["investigation_id"] == "inv-1"
    assert seen["payload"]["event_id"] == "event-2"


def test_investigation_drain_publishes_to_daemon(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = {}

    async def _investigation(_config, payload, *, timeout):
        seen["payload"] = payload
        seen["timeout"] = timeout
        return {"type": "investigation.drain.ok", "results": []}

    monkeypatch.setattr(cli, "investigation_once", _investigation)
    args = cli.build_parser().parse_args(["investigation", "drain", "--timeout", "7"])

    assert cli.investigation(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["type"] == "investigation.drain.ok"
    assert seen["payload"]["type"] == "investigation.drain"
    assert seen["timeout"] == 7.0


def test_prompt_ask_prints_fallback_json_and_inline_block(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _raise_unreachable(_config, _payload, *, timeout):
        raise OSError("offline")

    monkeypatch.setattr(cli, "prompt_ask_once", _raise_unreachable)
    args = cli.build_parser().parse_args(
        [
            "prompt",
            "ask",
            "--question-id",
            "q-1",
            "--title",
            "Choose",
            "--body",
            "Pick one",
            "--spec-id",
            "example__prompt_protocol",
            "--option",
            "Proceed=proceed",
            "--provider",
            "codex",
        ]
    )

    assert cli.prompt_ask(args) == 0
    captured = capsys.readouterr()
    response = json.loads(captured.out)

    assert response["type"] == "prompt.fallback"
    assert response["error_code"] == "daemon_unreachable"
    assert response["envelope"]["producer_stream_id"] == "hostb:codex-a"
    assert response["envelope"]["producer_provider"] == "codex"
    assert "AGENT_QUESTION_V1" in captured.err
    assert "inline fallback only" in captured.err


@pytest.mark.parametrize("outcome", ["ok", "refused", "offline"])
@pytest.mark.parametrize("thread", ["thr-" + "a" * 32, "new"])
def test_thread_question_reaches_rpc_without_an_unbound_fallback(monkeypatch, capsys, outcome, thread):
    from agent_orch import wsclient

    if thread == "new":
        with pytest.raises(SystemExit) as rejected:
            cli.build_parser().parse_args(["prompt", "ask", "--title", "Review", "--body", "Review this", "--thread-id", thread])
        assert rejected.value.code == 2
        assert "expected a thread ID" in capsys.readouterr().err
        return

    producer = "hostb:codex-a"
    monkeypatch.setenv("PENTACLE_STREAM_ID", producer)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    calls = []

    async def rpc(config, payload, **kwargs):
        calls.append((payload, kwargs["from_stream_id"]))
        if outcome == "offline":
            raise ConnectionError("unavailable")
        if outcome == "refused":
            return {"type": "prompt.error", "error_code": "thread_assets_disabled"}
        return {"type": "prompt.ask.ok", "question": {"question_id": "q-1", "state": "open"}}

    monkeypatch.setattr(wsclient, "_one_shot_rpc", rpc)
    args = cli.build_parser().parse_args([
        "prompt", "ask", "--thread-id", thread, "--question-id", "q-1",
        "--title", "Choose", "--body", "Pick one", "--option", "Proceed=proceed",
    ])
    result = cli.prompt_ask(args)
    assert len(calls) == 1
    payload, sender = calls[0]
    assert sender == producer == payload["envelope"]["producer_stream_id"]
    assert payload["thread_id"] == thread and "thread_id" not in payload["envelope"]
    assert (result == 0) == (outcome == "ok")
    response = json.loads(capsys.readouterr().out)
    assert "inline_prompt" not in response
    if outcome == "offline":
        assert response["question_id"] == "q-1"


@pytest.mark.parametrize("verb", [["prompt", "ask", "--title", "Choose", "--body", "Why"], ["asset", "publish"]])
def test_explicit_invalid_thread_is_never_treated_as_unbound(verb):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args([*verb, "--thread-id", ""])
    assert exc.value.code == 2


def test_prompt_ask_publishes_to_daemon(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = {}

    async def _ask(_config, payload, *, timeout):
        seen["payload"] = payload
        seen["timeout"] = timeout
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    args = cli.build_parser().parse_args(
        [
            "prompt",
            "ask",
            "--question-id",
            "q-1",
            "--title",
            "Choose",
            "--body",
            "Pick one",
            "--option",
            "Proceed=proceed",
            "--timeout",
            "5",
        ]
    )

    assert cli.prompt_ask(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["type"] == "prompt.ask.ok"
    assert seen["payload"]["type"] == "prompt.ask"
    assert "thread_id" not in seen["payload"]
    assert seen["payload"]["actions"][0]["value"]["answer"] == "proceed"
    assert seen["timeout"] == 5.0


def test_prompt_ask_loudly_surfaces_undelivered_live_parent_notice(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _ask(_config, payload, *, timeout):
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
            "notice_delivery": {
                "delivery_status": "failed",
                "error_code": "delivery_not_submitted",
                "to_stream_id": "hostb:codex-lead",
                "tell_id": "prompt-question-ready-q-1-abc",
            },
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    args = cli.build_parser().parse_args(
        [
            "prompt", "ask", "--question-id", "q-1", "--title", "Choose",
            "--body", "Pick one", "--option", "Proceed=proceed",
        ]
    )

    assert cli.prompt_ask(args) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["notice_delivery"]["delivery_status"] == "failed"
    assert "live-session notice not delivered" in captured.err
    assert "hostb:codex-lead" in captured.err
    assert "prompt-question-ready-q-1-abc" in captured.err


def _committed_notice(**overrides):
    notice = {
        "delivery_status": "committed_pending_proof",
        "do_not_resubmit": True,
        "action_committed": True,
        "to_stream_id": "hostb:codex-lead",
        "tell_id": "prompt-question-ready-q-1-abc",
        "ledger_row_id": 4242,
    }
    notice.update(overrides)
    return notice


def test_prompt_ask_committed_pending_proof_live_notice_is_authoritative(monkeypatch, capsys):
    """A durably-committed live-session notice whose USER-event proof is late
    is delivered-enough: the card exists and the paste committed, so prompt ask
    returns 0 and reconciles asynchronously instead of hard-failing exit 1."""
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _ask(_config, payload, *, timeout):
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
            "to_stream_id": "hostb:codex-lead",
            "notice_delivery": _committed_notice(),
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    args = cli.build_parser().parse_args(
        [
            "prompt", "ask", "--question-id", "q-1", "--title", "Choose",
            "--body", "Pick one", "--option", "Proceed=proceed",
        ]
    )

    assert cli.prompt_ask(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["type"] == "prompt.ask.ok"
    assert "live-session notice not delivered" not in captured.err


def test_prompt_ask_committed_pending_proof_without_commitment_is_not_authoritative(
    monkeypatch, capsys,
):
    """committed_pending_proof status alone is not enough — without the
    do_not_resubmit commitment the notice is still treated as undelivered."""
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _ask(_config, payload, *, timeout):
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
            "to_stream_id": "hostb:codex-lead",
            "notice_delivery": _committed_notice(do_not_resubmit=False),
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    args = cli.build_parser().parse_args(
        [
            "prompt", "ask", "--question-id", "q-1", "--title", "Choose",
            "--body", "Pick one", "--option", "Proceed=proceed",
        ]
    )

    assert cli.prompt_ask(args) == 1
    assert "live-session notice not delivered" in capsys.readouterr().err


def test_prompt_ask_preserves_mixed_option_order_and_allow_custom(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = {}

    async def _ask(_config, payload, *, timeout):
        seen["payload"] = payload
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    args = cli.build_parser().parse_args(
        [
            "prompt",
            "ask",
            "--question-id",
            "q-options",
            "--title",
            "Choose",
            "--body",
            "Pick one",
            "--option",
            "A=a",
            "--option-json",
            '{"label":"B","value":"b","description":"Second option"}',
            "--option",
            "C=c",
            "--allow-custom",
        ]
    )

    assert cli.prompt_ask(args) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "prompt.ask.ok"
    assert seen["payload"]["envelope"]["options"] == [
        {"label": "A", "value": "a"},
        {"label": "B", "value": "b", "description": "Second option"},
        {"label": "C", "value": "c"},
    ]
    assert seen["payload"]["envelope"]["allow_custom"] is True
    assert "description" not in seen["payload"]["actions"][1]


def test_prompt_ask_surfaces_server_validation_error(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _reject(_config, _payload, *, timeout):
        return {
            "type": "prompt.error",
            "ok": False,
            "error_code": "prompt_invalid",
            "message": "dedup_key already belongs to open question_id: q-1",
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _reject)
    args = cli.build_parser().parse_args(
        [
            "prompt",
            "ask",
            "--question-id",
            "q-2",
            "--title",
            "Choose",
            "--body",
            "Pick one",
            "--option",
            "Proceed=proceed",
        ]
    )

    assert cli.prompt_ask(args) == 2
    captured = capsys.readouterr()
    response = json.loads(captured.out)
    assert response["type"] == "prompt.error"
    assert response["error_code"] == "prompt_invalid"
    assert "AGENT_QUESTION_V1" not in captured.err


def test_prompt_ask_await_answer_reads_back_status(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    calls = []

    async def _ask(_config, payload, *, timeout):
        calls.append(("ask", payload["envelope"]["question_id"], timeout))
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
        }

    async def _await(_config, notification_id, *, timeout):
        calls.append(("await", notification_id, timeout))
        return {
            "type": "notification.await.ok",
            "answer": {"notification_id": notification_id, "value": {"answer": "proceed"}},
        }

    async def _status(_config, question_id, *, timeout):
        calls.append(("status", question_id, timeout))
        return {
            "type": "prompt.status.ok",
            "ok": True,
            "question": {
                "question_id": question_id,
                "state": "answered",
                "answer": {"value": {"answer": "proceed"}},
            },
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    monkeypatch.setattr(cli, "notification_await_once", _await)
    monkeypatch.setattr(cli, "prompt_status_once", _status)
    args = cli.build_parser().parse_args(
        [
            "prompt",
            "ask",
            "--question-id",
            "q-1",
            "--title",
            "Choose",
            "--body",
            "Pick one",
            "--option",
            "Proceed=proceed",
            "--await-answer",
            "--timeout",
            "7",
        ]
    )

    assert cli.prompt_ask(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["type"] == "prompt.status.ok"
    assert response["question"]["answer"]["value"]["answer"] == "proceed"
    assert [(kind, identity) for kind, identity, _ in calls] == [("ask", "q-1"), ("await", "n-1"), ("status", "q-1")]
    assert 0 < calls[2][2] <= calls[1][2] <= calls[0][2] == 7.0


def test_prompt_ask_accepts_free_text(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = {}

    async def _ask(_config, payload, *, timeout):
        seen["payload"] = payload
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    args = cli.build_parser().parse_args(
        [
            "prompt",
            "ask",
            "--title",
            "Explain",
            "--body",
            "Why?",
            "--response-mode",
            "free_text",
        ]
    )

    assert cli.prompt_ask(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["type"] == "prompt.ask.ok"
    assert seen["payload"]["envelope"]["response_mode"] == "free_text"
    assert seen["payload"]["envelope"]["options"] == []
    assert seen["payload"]["actions"] == []


def test_prompt_answer_posts_text(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = []

    async def _answer(_config, payload, *, timeout):
        seen.append({"payload": payload, "timeout": timeout})
        answer = {}
        if "text" in payload:
            answer["text"] = payload["text"]
        if "value" in payload:
            answer["value"] = payload["value"]
        if "selections" in payload:
            answer["selections"] = payload["selections"]
        return {
            "type": "prompt.answer.ok",
            "ok": True,
            "question": {
                "question_id": payload["question_id"],
                "state": "answered",
                "answer": answer,
            },
        }

    monkeypatch.setattr(cli, "prompt_answer_once", _answer)
    parser = cli.build_parser()

    cases = [
        (
            [
                "prompt",
                "answer",
                "q-1",
                "--text",
                "first line\nsecond line",
                "--by",
                "tester",
                "--timeout",
                "9",
            ],
            {
                "type": "prompt.answer",
                "question_id": "q-1",
                "text": "first line\nsecond line",
                "by": "tester",
            },
        ),
        (
            ["prompt", "answer", "q-single", "--select", "yes"],
            {
                "type": "prompt.answer",
                "question_id": "q-single",
                "selections": ["yes"],
            },
        ),
        (
            [
                "prompt",
                "answer",
                "q-multi",
                "--selection",
                "alpha",
                "--selection",
                "beta",
            ],
            {
                "type": "prompt.answer",
                "question_id": "q-multi",
                "selections": ["alpha", "beta"],
            },
        ),
        (
            ["prompt", "answer", "q-both", "--select", "yes", "--text", "with a caveat"],
            {
                "type": "prompt.answer",
                "question_id": "q-both",
                "selections": ["yes"],
                "text": "with a caveat",
            },
        ),
    ]

    for argv, expected_payload in cases:
        args = parser.parse_args(argv)
        assert cli.prompt_answer(args) == 0
        response = json.loads(capsys.readouterr().out)
        assert response["question"]["state"] == "answered"
        assert seen[-1]["payload"] == expected_payload

    assert seen[0]["timeout"] == 9.0


def test_prompt_answer_requires_a_selection_or_text(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _answer(_config, payload, *, timeout):  # pragma: no cover - must not run
        raise AssertionError("empty answer must be rejected before the wire")

    monkeypatch.setattr(cli, "prompt_answer_once", _answer)
    parser = cli.build_parser()
    # No --select and no --text (and blank text) is a client-side error, exit 2,
    # and never reaches the daemon.
    assert cli.prompt_answer(parser.parse_args(["prompt", "answer", "q"])) == 2
    assert cli.prompt_answer(parser.parse_args(["prompt", "answer", "q", "--text", "   "])) == 2


def test_prompt_cancel_posts_cancel(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())
    seen = []

    async def _cancel(_config, payload, *, timeout):
        seen.append({"payload": payload, "timeout": timeout})
        return {
            "type": "prompt.cancel.ok",
            "ok": True,
            "question": {
                "question_id": payload["question_id"],
                "state": "dismissed",
                "answer": {"action_kind": "resolved", "note": payload.get("note")},
            },
        }

    monkeypatch.setattr(cli, "prompt_cancel_once", _cancel)
    args = cli.build_parser().parse_args(
        [
            "prompt",
            "cancel",
            "q-1",
            "--note",
            "not needed",
            "--by",
            "tester",
            "--timeout",
            "9",
        ]
    )

    assert cli.prompt_cancel(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["question"]["state"] == "dismissed"
    assert seen == [
        {
            "payload": {
                "type": "prompt.cancel",
                "question_id": "q-1",
                "by": "tester",
                "note": "not needed",
            },
            "timeout": 9.0,
        }
    ]


def test_prompt_status_and_list_query_daemon(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _status(_config, question_id, *, timeout):
        return {
            "type": "prompt.status.ok",
            "ok": True,
            "question": {"question_id": question_id, "state": "answered"},
        }

    async def _list(_config, payload, *, timeout):
        return {
            "type": "prompt.list.ok",
            "ok": True,
            "questions": [{"question_id": "q-1", "state": "open"}],
            "payload": payload,
        }

    monkeypatch.setattr(cli, "prompt_status_once", _status)
    monkeypatch.setattr(cli, "prompt_list_once", _list)
    status_args = cli.build_parser().parse_args(["prompt", "status", "q-1"])
    list_args = cli.build_parser().parse_args(
        ["prompt", "list", "--spec-id", "example__prompt_protocol", "--open"]
    )

    assert cli.prompt_status(status_args) == 0
    status_response = json.loads(capsys.readouterr().out)
    assert status_response["type"] == "prompt.status.ok"
    assert status_response["question"]["question_id"] == "q-1"

    assert cli.prompt_list(list_args) == 0
    list_response = json.loads(capsys.readouterr().out)
    assert list_response["type"] == "prompt.list.ok"
    assert list_response["payload"]["spec_id"] == "example__prompt_protocol"
    assert list_response["payload"]["open"] is True


def test_prompt_ask_loudly_surfaces_missing_authoritative_notice(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _ask(_config, payload, *, timeout):
        return {
            "type": "prompt.ask.ok",
            "ok": True,
            "question": {
                "question_id": payload["envelope"]["question_id"],
                "state": "open",
                "notification_id": "n-1",
            },
            "to_stream_id": "hostb:codex-lead",
        }

    monkeypatch.setattr(cli, "prompt_ask_once", _ask)
    args = cli.build_parser().parse_args(
        [
            "prompt", "ask", "--question-id", "q-missing", "--title", "Choose",
            "--body", "Pick one", "--option", "Proceed=proceed",
        ]
    )

    assert cli.prompt_ask(args) == 1
    captured = capsys.readouterr()
    assert "live-session notice not delivered" in captured.err
    assert "hostb:codex-lead" in captured.err
    assert "correlation unknown" in captured.err


def test_prompt_ask_held_and_ruled_exit_codes(monkeypatch, capsys):
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'hostb:codex-a')
    monkeypatch.setattr(cli, 'load_config', lambda: object())
    replies = iter([{'type': 'prompt.ask.held', 'ruling_request_id': 'r1', 'ruling_state': 'pending'},
                    {'type': 'prompt.ask.ruled', 'ruling_request_id': 'r1', 'ruling_state': 'denied', 'reason': 'answer'}])
    async def ask(*_args, **_kwargs):
        return next(replies)
    monkeypatch.setattr(cli, 'prompt_ask_once', ask)
    args = cli.build_parser().parse_args(['prompt', 'ask', '--question-id', 'q', '--title', 'Choose', '--body', 'Pick one', '--option', 'Yes=yes'])
    assert cli.prompt_ask(args) == 75
    assert json.loads(capsys.readouterr().out)['type'] == 'prompt.ask.held'
    assert cli.prompt_ask(args) == 76
    assert json.loads(capsys.readouterr().out)['reason'] == 'answer'


def test_prompt_ask_held_wait_transport_loss_reconciles_without_fallback(monkeypatch, capsys):
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'hostb:codex-a')
    monkeypatch.setattr(cli, 'load_config', lambda: object())
    async def ask(*_args, **_kwargs):
        return {'type': 'prompt.ask.held', 'ruling_request_id': 'r1', 'ruling_state': 'pending'}
    async def status(*_args, **_kwargs):
        raise OSError('disconnected')
    monkeypatch.setattr(cli, 'prompt_ask_once', ask)
    monkeypatch.setattr(cli, 'prompt_status_once', status)
    args = cli.build_parser().parse_args(['prompt', 'ask', '--question-id', 'q', '--title', 'Choose', '--body', 'Pick one', '--option', 'Yes=yes', '--await-answer'])
    assert cli.prompt_ask(args) == 75
    captured = capsys.readouterr()
    assert json.loads(captured.out)['reconcile'] == 'agent-orch prompt status q'
    assert 'AGENT_QUESTION_V1' not in captured.out + captured.err


def test_prompt_ask_routed_to_front_desk_does_not_wait(monkeypatch, capsys):
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'hostb:codex-a')
    monkeypatch.setattr(cli, 'load_config', lambda: object())
    async def ask(*_args, **_kwargs):
        return {'type': 'prompt.ask.held', 'question_id': 'q', 'routed_to': ['hosta:desk']}
    async def status(*_args, **_kwargs):
        raise AssertionError('a routed question has no ruling to wait on')
    monkeypatch.setattr(cli, 'prompt_ask_once', ask)
    monkeypatch.setattr(cli, 'prompt_status_once', status)
    args = cli.build_parser().parse_args(['prompt', 'ask', '--question-id', 'q', '--title', 'Choose', '--body', 'Pick one', '--option', 'Yes=yes', '--await-answer'])
    assert cli.prompt_ask(args) == 75
    assert json.loads(capsys.readouterr().out)['routed_to'] == ['hosta:desk']


def test_prompt_ask_published_unanswered_timeout_is_durable(monkeypatch, capsys):
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'hostb:codex-a')
    monkeypatch.setattr(cli, 'load_config', lambda: object())
    async def ask(*_args, **_kwargs):
        return {'type': 'prompt.ask.ok', 'question': {'question_id': 'q', 'notification_id': 'n'}}
    async def await_answer(*_args, **_kwargs):
        return {'type': 'notification.await.timeout'}
    monkeypatch.setattr(cli, 'prompt_ask_once', ask)
    monkeypatch.setattr(cli, 'notification_await_once', await_answer)
    args = cli.build_parser().parse_args(['prompt', 'ask', '--question-id', 'q', '--title', 'Choose', '--body', 'Pick one', '--option', 'Yes=yes', '--await-answer'])
    assert cli.prompt_ask(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['type'] == 'prompt.ask.ok' and result['answer'] is None and result['awaited'] is False


def test_prompt_ask_waits_for_ruling_and_answer_with_one_timeout(monkeypatch, capsys):
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'hostb:codex-a')
    monkeypatch.setattr(cli, 'load_config', lambda: object())
    calls = []
    async def ask(*_args, **kwargs):
        calls.append(('ask', kwargs['timeout']))
        if len([c for c in calls if c[0] == 'ask']) == 1:
            return {'type': 'prompt.ask.held', 'ruling_request_id': 'r', 'ruling_state': 'pending'}
        return {'type': 'prompt.ask.ok', 'question': {'question_id': 'q', 'notification_id': 'n'}}
    async def status(*_args, **kwargs):
        calls.append(('status', kwargs['timeout']))
        return {'type': 'prompt.status.ok', 'question': {'question_id': 'q', 'state': 'answered'}}
    async def await_answer(*_args, **kwargs):
        calls.append(('await', kwargs['timeout']))
        return {'type': 'notification.await.ok', 'answer': {'text': 'yes'}}
    monkeypatch.setattr(cli, 'prompt_ask_once', ask)
    monkeypatch.setattr(cli, 'prompt_status_once', status)
    monkeypatch.setattr(cli, 'notification_await_once', await_answer)
    monkeypatch.setattr(cli.time, 'sleep', lambda _seconds: None)
    args = cli.build_parser().parse_args(['prompt', 'ask', '--question-id', 'q', '--title', 'Choose', '--body', 'Pick one', '--option', 'Yes=yes', '--await-answer', '--timeout', '7'])
    assert cli.prompt_ask(args) == 0
    assert json.loads(capsys.readouterr().out)['question']['state'] == 'answered'
    assert [c[0] for c in calls] == ['ask', 'status', 'ask', 'await', 'status']
    assert all(0 < c[1] <= 7 for c in calls)


def test_prompt_ask_pending_timeout_keeps_hold_without_fallback(monkeypatch, capsys):
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'hostb:codex-a')
    monkeypatch.setattr(cli, 'load_config', lambda: object())
    async def ask(*_args, **_kwargs):
        return {'type': 'prompt.ask.held', 'ruling_request_id': 'r', 'ruling_state': 'pending'}
    monkeypatch.setattr(cli, 'prompt_ask_once', ask)
    times = iter([0, 0, 1, 2, 3])
    monkeypatch.setattr(cli.time, 'monotonic', lambda: next(times, 3))
    monkeypatch.setattr(cli.time, 'sleep', lambda _seconds: None)
    args = cli.build_parser().parse_args(['prompt', 'ask', '--question-id', 'q', '--title', 'Choose', '--body', 'Pick one', '--option', 'Yes=yes', '--await-answer', '--timeout', '1'])
    assert cli.prompt_ask(args) == 75
    captured = capsys.readouterr()
    assert json.loads(captured.out)['type'] == 'prompt.ask.held'
    assert 'AGENT_QUESTION_V1' not in captured.out + captured.err


# -- typed question cards ---------------------------------------------------------------

import copy as _copy
import hashlib as _hashlib
import shutil as _shutil
import subprocess as _subprocess
from pathlib import Path as _Path

_TYPED = {c["id"]: c for c in json.loads(
    (_Path(__file__).parent / "fixtures" / "typed_cards_v1.json").read_text())["cards"]}
_PNG = b"\x89PNG\r\n\x1a\n" + b"typed-card-picture"
_JPEG = b"\xff\xd8\xff\xe0" + b"typed-card-photo"


class _Daemon:
    """Records what the command asks and uploads; answers like the daemon does."""

    def __init__(self, monkeypatch):
        self.asked, self.uploads = [], []
        monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
        monkeypatch.setattr(cli, "load_config", lambda: object())

        async def _ask(_config, payload, *, timeout):
            self.asked.append(payload)
            return {"type": "prompt.ask.ok", "ok": True, "question": {
                "question_id": payload["envelope"]["question_id"], "state": "open", "notification_id": "n-1"}}

        async def _upload(_config, data, *, timeout=30.0, **_kw):
            self.uploads.append(data)
            return {"type": "upload_blob.ok", "blob_sha": _hashlib.sha256(data).hexdigest()}

        monkeypatch.setattr(cli, "prompt_ask_once", _ask)
        monkeypatch.setattr(cli, "upload_blob_once", _upload)

    def run(self, *flags):
        args = cli.build_parser().parse_args(
            ["prompt", "ask", "--question-id", "q-typed", "--title", "Buy it?", "--body", "Buy the thing?", *flags])
        return cli.prompt_ask(args)


def _out(capsys):
    return json.loads(capsys.readouterr().out)


def test_card_flags_build_a_card_without_blocks(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    code = daemon.run("--option", "Approve=approve", "--option", "Decline=decline", "--kind", "approval",
                      "--subkind", "spend", "--recommended", "approve", "--deadline", "Today 5 PM")
    assert code == 0 and _out(capsys)["type"] == "prompt.ask.ok"
    assert daemon.asked[0]["envelope"]["card"] == {
        "v": 1, "kind": "approval", "subkind": "spend", "recommended": "approve", "deadline": "Today 5 PM"}


def test_flags_and_card_file_combine_and_a_key_given_both_ways_is_an_error(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    card = tmp_path / "card.json"
    card.write_text(json.dumps({"blocks": [{"type": "flag", "text": "Heads up"}]}))
    assert daemon.run("--option", "Approve=approve", "--kind", "approval", "--card-file", str(card)) == 0
    assert daemon.asked[0]["envelope"]["card"] == {
        "v": 1, "kind": "approval", "blocks": [{"type": "flag", "text": "Heads up"}]}
    capsys.readouterr()
    card.write_text(json.dumps({"kind": "check", "blocks": []}))
    assert daemon.run("--option", "Approve=approve", "--kind", "approval", "--card-file", str(card)) == 2
    assert "both" in _out(capsys)["message"]
    assert len(daemon.asked) == 1


def test_a_card_needs_a_kind(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    assert daemon.run("--option", "A=a", "--deadline", "soon") == 2
    assert "kind" in _out(capsys)["message"]
    assert daemon.asked == []


def test_a_card_violation_is_reported_before_anything_is_sent(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    picture = tmp_path / "plate.png"
    picture.write_bytes(_PNG)
    card = tmp_path / "card.json"
    card.write_text(json.dumps({"kind": "approval", "blocks": [
        {"type": "image", "path": str(picture), "alt": "The plate"},
        {"type": "flag", "text": "x" * 161}]}))
    assert daemon.run("--option", "Go=go", "--card-file", str(card)) == 2
    message = _out(capsys)["message"]
    assert "card.blocks[1].text" in message and "limit=160, actual=161" in message
    assert daemon.uploads == [] and daemon.asked == []


def test_card_file_pictures_are_uploaded_and_written_as_blobs(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    plate, photo = tmp_path / "plate.png", tmp_path / "choice.jpg"
    plate.write_bytes(_PNG)
    photo.write_bytes(_JPEG)
    card = tmp_path / "card.json"
    card.write_text(json.dumps({"kind": "decision", "blocks": [
        {"type": "image", "path": str(plate), "alt": "The plate", "lines": ["47 min"]}]}))
    option = json.dumps({"label": "Photo", "value": "photo", "image": {"path": str(photo), "alt": "A photo"}})
    other = json.dumps({"label": "Plate", "value": "plate", "image": {"path": str(plate), "alt": "The plate again"}})
    assert daemon.run("--option-json", option, "--option-json", other, "--card-file", str(card)) == 0
    capsys.readouterr()
    envelope = daemon.asked[0]["envelope"]
    plate_blob = {"sha": _hashlib.sha256(_PNG).hexdigest(), "mime": "image/png", "bytes": len(_PNG)}
    photo_blob = {"sha": _hashlib.sha256(_JPEG).hexdigest(), "mime": "image/jpeg", "bytes": len(_JPEG)}
    assert envelope["card"]["blocks"][0] == {"type": "image", "blob": plate_blob, "alt": "The plate", "lines": ["47 min"]}
    assert envelope["options"][0]["image"] == {"blob": photo_blob, "alt": "A photo"}
    assert envelope["options"][1]["image"] == {"blob": plate_blob, "alt": "The plate again"}
    assert sorted(daemon.uploads) == sorted([_PNG, _JPEG])  # the same picture is uploaded once


def test_a_picture_with_both_path_and_blob_or_a_bad_file_is_refused(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    plate = tmp_path / "plate.png"
    plate.write_bytes(_PNG)
    card = tmp_path / "card.json"
    both = {"type": "image", "path": str(plate), "blob": {"sha": "a" * 64, "mime": "image/png", "bytes": 1}, "alt": "x"}
    card.write_text(json.dumps({"kind": "check", "blocks": [both]}))
    assert daemon.run("--option", "Yes=yes", "--card-file", str(card)) == 2
    assert "path or blob" in _out(capsys)["message"]
    text = tmp_path / "notes.txt"
    text.write_text("not a picture")
    card.write_text(json.dumps({"kind": "check", "blocks": [{"type": "image", "path": str(text), "alt": "x"}]}))
    assert daemon.run("--option", "Yes=yes", "--card-file", str(card)) == 2
    assert "PNG and JPEG" in _out(capsys)["message"]
    card.write_text("[1, 2]")
    assert daemon.run("--option", "Yes=yes", "--card-file", str(card)) == 2
    assert "one JSON object" in _out(capsys)["message"]
    assert daemon.asked == [] and daemon.uploads == []


def test_option_json_carries_group_chip_and_entry(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    options = ["--option-json", json.dumps({"label": "Read once", "value": "once", "group": "Read", "chip": "Once"}),
               "--option-json", json.dumps({"label": "Read always", "value": "always", "group": "Read", "chip": "Always"}),
               "--option-json", json.dumps({"label": "Other cap", "value": "other", "description": "Give a percentage",
                                            "entry": {"type": "number", "unit": "%", "min": 80, "max": 100,
                                                      "step": 5, "initial": 85}})]
    assert daemon.run(*options, "--kind", "approval", "--subkind", "limit") == 0
    capsys.readouterr()
    sent = daemon.asked[0]["envelope"]["options"]
    assert (sent[0]["group"], sent[0]["chip"], sent[1]["chip"]) == ("Read", "Once", "Always")
    assert sent[2]["entry"] == {"type": "number", "unit": "%", "min": 80, "max": 100, "step": 5, "initial": 85}
    daemon.asked.clear()
    # Two extras on one option are refused before anything is sent.
    both = json.dumps({"label": "X", "value": "x", "group": "G", "chip": "c",
                       "entry": {"type": "number", "unit": "%", "min": 0, "max": 9, "step": 1, "initial": 1}})
    assert daemon.run("--option-json", both, "--kind", "check") == 2
    assert "option_extra_exclusive" in _out(capsys)["message"] and daemon.asked == []


def test_option_extras_without_a_card_are_refused_and_unknown_option_keys_with_one(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    extra = json.dumps({"label": "A", "value": "a", "group": "G", "chip": "c"})
    assert daemon.run("--option-json", extra) == 2
    assert "card" in _out(capsys)["message"]
    assert daemon.run("--option-json", json.dumps({"label": "A", "value": "a", "colour": "red"}), "--kind", "check") == 2
    assert "colour" in _out(capsys)["message"]
    # An untyped question keeps ignoring keys it does not know, as before.
    assert daemon.run("--option-json", json.dumps({"label": "A", "value": "a", "colour": "red"})) == 0
    assert daemon.asked[0]["envelope"]["options"] == [{"label": "A", "value": "a"}]


def test_the_unreachable_fallback_leaves_the_card_and_option_extras_out(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _offline(*_args, **_kw):
        raise OSError("offline")

    monkeypatch.setattr(cli, "prompt_ask_once", _offline)
    monkeypatch.setattr(cli, "upload_blob_once", _offline)
    plate = tmp_path / "plate.png"
    plate.write_bytes(_PNG)
    card = tmp_path / "card.json"
    card.write_text(json.dumps({"kind": "check", "blocks": [{"type": "image", "path": str(plate), "alt": "x"}]}))
    for flags in (["--kind", "check"], ["--card-file", str(card)]):
        args = cli.build_parser().parse_args(
            ["prompt", "ask", "--question-id", "q-off", "--title", "T", "--body", "B",
             "--option-json", json.dumps({"label": "Yes", "value": "yes", "group": "G", "chip": "c"}),
             "--option-json", json.dumps({"label": "No", "value": "no", "group": "G", "chip": "d"}), *flags])
        assert cli.prompt_ask(args) == 0
        fallback = _out(capsys)
        assert fallback["type"] == "prompt.fallback"
        assert "card" not in fallback["envelope"]
        assert fallback["envelope"]["options"] == [{"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}]


_CODE_CARD = {"kind": "action", "subkind": "code", "input": {"type": "code"}}
_DESIGN_CARD = {"kind": "review", "design": {
    "project_id": "example", "design_id": "orders", "revision_id": "a" * 64, "label": "revision 1",
    "screens": [{"view_id": "screen-01", "title": "Orders", "w": 800, "h": 600,
                 "blob": {"sha": "b" * 64, "mime": "image/png", "bytes": 1}}]}}


@pytest.mark.parametrize("card,option,needle", [
    (_CODE_CARD, "It showed no code=no_code", "use the code field for a code and the separate answer field for a reply without a code"),
    (_DESIGN_CARD, "Approve=approve", "--allow-custom has no effect: a review card has no own-answer field"),
])
def test_allow_custom_on_a_special_card_warns_and_asks_as_before(
        monkeypatch, capsys, tmp_path, card, option, needle):
    daemon = _Daemon(monkeypatch)
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card))
    flags = ["--option", option, "--card-file", str(path)]
    assert daemon.run(*flags) == 0
    assert capsys.readouterr().err == ""
    assert daemon.run(*flags, "--allow-custom") == 0
    captured = capsys.readouterr()
    assert captured.err == f"agent-orch prompt ask: warning: {needle}\n"
    assert json.loads(captured.out)["type"] == "prompt.ask.ok"
    assert daemon.asked[1]["envelope"]["card"] == daemon.asked[0]["envelope"]["card"]
    assert daemon.asked[1]["envelope"]["allow_custom"] is True


# Temporary, with the routine branch of no_own_answer_warning: delete once every phone has the field.
def test_allow_custom_on_a_routine_card_warns_about_older_phones(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    flags = ["--option", "Go=go", "--option", "Stop=stop", "--kind", "approval", "--subkind", "routine"]
    assert daemon.run(*flags) == 0
    assert capsys.readouterr().err == ""
    assert daemon.run(*flags, "--allow-custom") == 0
    captured = capsys.readouterr()
    assert captured.err == ("agent-orch prompt ask: warning: older phones show no own-answer field on a routine card; "
                            "drop --subkind routine if words may be needed\n")
    assert json.loads(captured.out)["type"] == "prompt.ask.ok"
    assert daemon.asked[1]["envelope"]["card"] == daemon.asked[0]["envelope"]["card"]


@pytest.mark.parametrize("flags", [
    ("--option", "Done=done", "--kind", "action"),
    ("--option", "Yes=yes", "--kind", "check"),
    ("--option", "Yes=yes"),
])
def test_allow_custom_is_quiet_where_the_field_is_drawn(monkeypatch, capsys, flags):
    daemon = _Daemon(monkeypatch)
    assert daemon.run(*flags, "--allow-custom") == 0
    assert capsys.readouterr().err == ""


def test_a_refused_card_is_not_also_warned_about(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    assert daemon.run("--kind", "review", "--allow-custom") == 2
    assert "warning" not in capsys.readouterr().err
    assert daemon.asked == []


def test_help_names_the_new_flags_and_the_body_rule(capsys):
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["prompt", "ask", "--help"])
    text = capsys.readouterr().out
    for flag in ("--kind", "--subkind", "--recommended", "--deadline", "--card-file", "--design-project",
                 "--design-board", "--design-label", "--design-view"):
        assert flag in text
    assert "body" in text and "group+chip" in text


# -- review cards: the Design library on this host ---------------------------------------

_HELPER = _Path(__file__).parent / "fixtures" / "make_design_library.cjs"


def _library(tmp_path, label="v1", screens=3, prototypes=0):
    node = _shutil.which("node")
    if node is None or not (_HELPER.parents[4] / "node_modules" / "esbuild").is_dir():
        # The library fixtures bundle with esbuild; the Python gate profile does not install node_modules.
        # The same tests run in a checkout where `npm ci` has run, and lib/design_library is also covered by npm-test.
        pytest.skip("node or node_modules/esbuild is not available")
    done = _subprocess.run(
        [node, str(_HELPER), str(tmp_path / "library"), str(tmp_path / "scratch"), label, str(screens), str(prototypes)],
        capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _review(daemon, *extra):
    return daemon.run("--option", "Approve=approve", "--kind", "review", "--design-project", "example",
                      "--design-board", "orders", "--design-label", "revision 1", *extra)


def test_a_review_card_is_filled_from_the_library_in_board_order(monkeypatch, capsys, tmp_path):
    first = _library(tmp_path, "v1", screens=3, prototypes=1)
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "library"))
    daemon = _Daemon(monkeypatch)
    assert _review(daemon) == 0
    capsys.readouterr()
    design = daemon.asked[0]["envelope"]["card"]["design"]
    blob = {"sha": first["png_sha256"], "mime": "image/png"}
    assert design["revision_id"] == first["revision_id"]
    assert (design["project_id"], design["design_id"], design["label"]) == ("example", "orders", "revision 1")
    assert [s["view_id"] for s in design["screens"]] == ["screen-02", "screen-03"]  # the prototype is left out
    assert all(s["blob"]["sha"] == blob["sha"] and s["blob"]["mime"] == blob["mime"] for s in design["screens"])
    assert [(s["w"], s["h"]) for s in design["screens"]] == [(800, 600), (800, 600)]
    assert len(daemon.uploads) == 2
    # Named views are shown as named, in the order given, prototype included.
    daemon.asked.clear()
    assert _review(daemon, "--design-view", "screen-03", "--design-view", "screen-01") == 0
    capsys.readouterr()
    assert [s["view_id"] for s in daemon.asked[0]["envelope"]["card"]["design"]["screens"]] == ["screen-03", "screen-01"]


def test_a_board_with_more_than_twelve_screens_needs_named_views(monkeypatch, capsys, tmp_path):
    _library(tmp_path, "v1", screens=13)
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "library"))
    daemon = _Daemon(monkeypatch)
    assert _review(daemon) == 2
    message = _out(capsys)["message"]
    assert "13 screens" in message and "--design-view" in message
    assert daemon.asked == [] and daemon.uploads == []
    names = [f"screen-{n:02d}" for n in range(13, 1, -1)]  # twelve, in a different order
    flags = [item for name in names for item in ("--design-view", name)]
    assert _review(daemon, *flags) == 0
    capsys.readouterr()
    assert [s["view_id"] for s in daemon.asked[0]["envelope"]["card"]["design"]["screens"]] == names
    daemon.asked.clear()
    assert _review(daemon, *flags, "--design-view", "screen-01") == 2  # a thirteenth is refused
    assert "12" in _out(capsys)["message"] and daemon.asked == []


def test_a_revision_that_changes_mid_resolution_asks_nothing(monkeypatch, capsys, tmp_path):
    _library(tmp_path, "v1", screens=3)
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "library"))
    daemon = _Daemon(monkeypatch)
    real_upload = cli.upload_blob_once
    published = []

    async def _upload_then_publish(config, data, **kw):
        if not published:
            published.append(_library(tmp_path, "v2", screens=3))  # a newer revision is selected meanwhile
        return await real_upload(config, data, **kw)

    monkeypatch.setattr(cli, "upload_blob_once", _upload_then_publish)
    assert _review(daemon) == 2
    assert "changed" in _out(capsys)["message"]
    assert daemon.asked == []


def test_a_review_needs_its_design_flags_and_a_readable_library(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    assert daemon.run("--option", "Approve=approve", "--kind", "review", "--design-project", "example") == 2
    message = _out(capsys)["message"]
    assert "--design-board" in message and "--design-label" in message
    assert daemon.run("--option", "A=a", "--kind", "check", "--design-board", "orders") == 2
    assert "review" in _out(capsys)["message"]
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "empty"))
    assert _review(daemon) == 2
    message = _out(capsys)["message"]
    assert "Design library" in message or "verified" in message
    assert daemon.asked == []


def test_a_review_with_an_invalid_card_is_refused_before_the_library_is_read(monkeypatch, capsys, tmp_path):
    daemon = _Daemon(monkeypatch)
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "empty"))
    assert _review(daemon, "--deadline", "x" * 61) == 2
    message = _out(capsys)["message"]
    assert "deadline" in message and "Design library" not in message
    assert _review(daemon, "--recommended", "approve") == 2  # a review has no recommended answer
    assert "recommended" in _out(capsys)["message"]
    assert daemon.asked == []


def test_an_empty_flag_is_refused_rather_than_ignored(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    assert daemon.run("--option", "A=a", "--option", "B=b", "--kind", "approval", "--deadline", "") == 2
    assert "deadline" in _out(capsys)["message"]
    assert daemon.run("--option", "A=a", "--design-project", "") == 2
    assert daemon.asked == []


# ---- chat answers that guard one dependent action (spec_pentacle__chat_answer_dependency_2026_12) ----

def test_prompt_answer_carries_the_original_chat_message_id(monkeypatch, capsys):
    seen = {}

    async def _answer(_config, payload, *, timeout):
        seen["payload"] = dict(payload)
        return {"type": "prompt.answer.ok", "ok": True, "question": {"question_id": payload["question_id"]}}

    monkeypatch.setattr(cli, "load_config", lambda: object())
    monkeypatch.setattr(cli, "prompt_answer_once", _answer)
    args = cli.build_parser().parse_args([
        "prompt", "answer", "q-guarded", "--text", "appproved get it built out",
        "--source-message-id", "send-1797223229061-abdypy"])
    assert args.func(args) == 0
    assert seen["payload"] == {"type": "prompt.answer", "question_id": "q-guarded",
                               "text": "appproved get it built out",
                               "source_message_id": "send-1797223229061-abdypy"}
    capsys.readouterr()
    # An unguarded legacy answer is unchanged: no source field is invented.
    args = cli.build_parser().parse_args(["prompt", "answer", "q-plain", "--select", "yes"])
    assert args.func(args) == 0
    assert "source_message_id" not in seen["payload"]


def test_prompt_disposition_sends_one_decision_receipt(monkeypatch, capsys):
    seen = {}

    async def _disposition(_config, payload, *, timeout):
        seen["payload"] = dict(payload)
        return {"type": "prompt.disposition.ok", "ok": True, "receipt": {"decision": payload["decision"]}}

    monkeypatch.setattr(cli, "load_config", lambda: object())
    monkeypatch.setattr(cli, "prompt_disposition_once", _disposition)
    digest = "a" * 64
    args = cli.build_parser().parse_args([
        "prompt", "disposition", "q-guarded", "--source-message-id", "send-1", "--action-sha256", digest,
        "--decision", "permit", "--reason", "approves exactly this dispatch"])
    assert args.func(args) == 0
    assert seen["payload"] == {"type": "prompt.disposition", "question_id": "q-guarded",
                               "source_message_id": "send-1", "action_sha256": digest,
                               "decision": "permit", "reason": "approves exactly this dispatch"}
    assert json.loads(capsys.readouterr().out)["receipt"]["decision"] == "permit"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args([
            "prompt", "disposition", "q-guarded", "--source-message-id", "send-1",
            "--action-sha256", digest, "--decision", "maybe", "--reason", "x"])


# -- report review cards: the report row on this host's daemon -----------------------------

_REPORT_ROW = {"asset_id": "host-migration-report", "title": "Host migration report", "content_type": "report",
               "stream_id": "hostb:codex-a", "host": "hostb", "session_name": "codex-a", "revision": 3}


def _reports(monkeypatch, daemon, row=None, reply=None):
    daemon.reads = []

    async def _get(_config, payload, *, timeout=30.0):
        daemon.reads.append(payload)
        if reply is not None:
            return reply
        return {"type": "asset.get.ok", "asset": dict(row or _REPORT_ROW)}

    monkeypatch.setattr(cli, "asset_get_once", _get)


def _report(daemon, *extra):
    return daemon.run("--kind", "review", "--subkind", "report", "--report-asset", "host-migration-report", *extra)


_REPORT_OPTIONS = [{"label": "Accept", "value": "accept"}, {"label": "Reject", "value": "reject"},
                   {"label": "Submit feedback", "value": "feedback"}]


def test_a_report_review_is_filled_from_the_asker_s_own_row(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    _reports(monkeypatch, daemon)
    assert _report(daemon) == 0
    assert _out(capsys)["type"] == "prompt.ask.ok"
    assert daemon.reads == [{"type": "asset.get", "asset_id": "host-migration-report",
                             "stream_id": "hostb:codex-a", "from_stream_id": "hostb:codex-a"}]
    envelope = daemon.asked[0]["envelope"]
    assert envelope["card"] == {"v": 1, "kind": "review", "subkind": "report", "report": {
        "asset_id": "host-migration-report", "stream_id": "hostb:codex-a", "revision": 3,
        "title": "Host migration report"}}
    assert envelope["options"] == _REPORT_OPTIONS


def test_allow_custom_on_a_report_review_warns(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    _reports(monkeypatch, daemon)
    assert _report(daemon, "--allow-custom") == 0
    assert "a review card has no own-answer field" in capsys.readouterr().err
    assert daemon.asked[0]["envelope"]["options"] == _REPORT_OPTIONS


def test_report_session_names_a_spec_mate_s_row(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    _reports(monkeypatch, daemon, row={**_REPORT_ROW, "stream_id": "hosta:claude-p", "host": "hosta",
                                       "session_name": "claude-p"})
    assert _report(daemon, "--report-session", "hosta:claude-p", "--spec-id", "spec_x__y_2026_12") == 0
    capsys.readouterr()
    assert daemon.reads[0]["stream_id"] == "hosta:claude-p"
    assert daemon.reads[0]["from_stream_id"] == "hostb:codex-a"
    assert daemon.reads[0]["spec_id"] == "spec_x__y_2026_12"
    assert daemon.asked[0]["envelope"]["card"]["report"]["stream_id"] == "hosta:claude-p"


def test_a_long_report_title_is_cut_to_eighty_code_points_with_an_ellipsis(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    _reports(monkeypatch, daemon, row={**_REPORT_ROW, "title": "é" * 100})
    assert _report(daemon) == 0
    capsys.readouterr()
    title = daemon.asked[0]["envelope"]["card"]["report"]["title"]
    assert len(title) == 80 and title == "é" * 79 + "…"


def test_a_report_review_refuses_options_and_misplaced_flags(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    _reports(monkeypatch, daemon)
    assert _report(daemon, "--option", "Accept=accept") == 2
    assert "give no --option" in _out(capsys)["message"]
    assert daemon.run("--kind", "review", "--subkind", "report") == 2
    assert "--report-asset" in _out(capsys)["message"]
    assert daemon.run("--option", "Approve=approve", "--kind", "review", "--report-asset", "host-migration-report") == 2
    assert "--subkind report" in _out(capsys)["message"]
    assert daemon.run("--option", "Yes=yes", "--option", "No=no", "--kind", "decision",
                      "--report-session", "hosta:claude-p") == 2
    assert "--subkind report" in _out(capsys)["message"]
    assert daemon.asked == [] and daemon.reads == []


def test_a_report_the_daemon_will_not_return_is_not_asked(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    _reports(monkeypatch, daemon, reply={"type": "asset.get.error", "error_code": "asset_unauthorized"})
    assert _report(daemon, "--report-session", "hosta:claude-p") == 2
    message = _out(capsys)["message"]
    assert "host-migration-report" in message and "asset_unauthorized" in message
    assert daemon.asked == []


def test_a_daemon_without_report_revisions_is_refused(monkeypatch, capsys):
    daemon = _Daemon(monkeypatch)
    row = dict(_REPORT_ROW)
    row.pop("revision")
    _reports(monkeypatch, daemon, row=row)
    assert _report(daemon) == 2
    assert "revision" in _out(capsys)["message"]
    assert daemon.asked == []


def test_the_unreachable_fallback_keeps_a_report_review_s_three_options(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "hostb:codex-a")
    monkeypatch.setattr(cli, "load_config", lambda: object())

    async def _offline(*_args, **_kw):
        raise OSError("offline")

    monkeypatch.setattr(cli, "prompt_ask_once", _offline)
    monkeypatch.setattr(cli, "asset_get_once", _offline)
    args = cli.build_parser().parse_args(
        ["prompt", "ask", "--question-id", "q-off", "--title", "T", "--body", "Accept the report?",
         "--kind", "review", "--subkind", "report", "--report-asset", "host-migration-report"])
    assert cli.prompt_ask(args) == 0
    fallback = json.loads(capsys.readouterr().out)
    assert fallback["type"] == "prompt.fallback"
    assert "card" not in fallback["envelope"]
    assert fallback["envelope"]["options"] == _REPORT_OPTIONS


def test_help_names_the_report_flags(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["prompt", "ask", "--help"])
    text = capsys.readouterr().out
    assert "--report-asset" in text and "--report-session" in text
