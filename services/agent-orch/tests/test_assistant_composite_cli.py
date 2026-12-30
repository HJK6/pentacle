"""Typed CLI coverage for assistant-composite backend replies/operations."""

from __future__ import annotations

import pytest
import asyncio

from agent_orch import cli


def test_assistant_publish_uses_typed_existing_socket_request(monkeypatch, capsys) -> None:
    parser = cli.build_parser()
    args = parser.parse_args([
        "assistant", "publish", "--dispatch-id", "dispatch-1",
        "--reply-to-message-id", "input-1", "--request-id", "pub-1",
        "--composite-stream-id", "fixture-host-chat:assistant",
        "--publish-kind", "prose", "--message", "done",
    ])
    captured = {}

    async def fake_once(_config, payload, *, timeout):
        captured.update(payload=payload, timeout=timeout)
        return {"type": "assistant.publish.ok", "event_id": 9}

    monkeypatch.setattr(cli, "assistant_once", fake_once)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    assert args.func(args) == 0
    assert captured["payload"] == {
        "type": "assistant.publish", "request_id": "pub-1",
        "composite_stream_id": "fixture-host-chat:assistant", "dispatch_id": "dispatch-1",
        "reply_to_message_id": "input-1", "reply_to_question_id": None,
        "publish_kind": "prose", "message": "done", "attachment_ids": [], "evidence_refs": [],
    }
    assert "assistant.publish.ok" in capsys.readouterr().out


def test_assistant_publish_batch_lists_every_answered_input(monkeypatch) -> None:
    """spec_pentacle__assistant_duplicate_reply_sources_2026_10: one publication answers a batch."""
    args = cli.build_parser().parse_args([
        "assistant", "publish", "--dispatch-id", "dispatch-1",
        "--reply-to-message-id", "input-1", "--reply-to-message-ids", "input-1", "input-2,input-3",
        "--request-id", "publish:dispatch-1", "--composite-stream-id", "fixture-host-chat:assistant",
        "--publish-kind", "prose", "--response-state", "final", "--message", "done",
    ])
    captured = {}

    async def fake_once(_config, payload, *, timeout):
        captured.update(payload=payload)
        return {"type": "assistant.publish.ok", "event_id": 9, "closed_dispatch_ids": ["d2", "d3"]}

    monkeypatch.setattr(cli, "assistant_once", fake_once)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    assert args.func(args) == 0
    assert captured["payload"]["reply_to_message_ids"] == ["input-1", "input-2", "input-3"]
    proactive = cli.build_parser().parse_args([
        "assistant", "publish", "--proactive", "--reply-to-message-ids", "input-1",
        "--request-id", "p", "--composite-stream-id", "fixture-host-chat:assistant",
        "--publish-kind", "prose", "--message", "x",
    ])
    assert proactive.func(proactive) == 2


def test_assistant_rebind_reads_revision_then_sends_one_typed_mutation(monkeypatch, capsys) -> None:
    args = cli.build_parser().parse_args([
        "assistant", "rebind", "--target", "fixture-host:new",
        "--request-id", "move-1",
    ])
    calls = []

    async def fake_once(_config, payload, *, timeout):
        calls.append(payload)
        if payload["type"] == "assistant.binding":
            return {"type": "assistant.binding.ok", "revision": 7}
        return {"type": "assistant.rebind.ok", "new_binding": {
            "stream_id": "fixture-host:new", "revision": 8,
        }}

    monkeypatch.setattr(cli, "assistant_once", fake_once)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    assert args.func(args) == 0
    assert [item["type"] for item in calls] == ["assistant.binding", "assistant.rebind"]
    assert calls[1] == {
        "type": "assistant.rebind", "request_id": "move-1",
        "expected_revision": 7, "clear": False,
        "target_stream_id": "fixture-host:new",
    }
    assert "assistant.rebind.ok" in capsys.readouterr().out


def test_assistant_rebind_retry_reads_new_revision_and_replays_receipt(monkeypatch, capsys) -> None:
    args = cli.build_parser().parse_args([
        "assistant", "rebind", "--target", "fixture-host:new", "--request-id", "move-once",
    ])
    revision = 0
    receipt = {"type": "assistant.rebind.ok", "request_id": "move-once",
               "new_binding": {"stream_id": "fixture-host:new", "revision": 1}}
    requests = []

    async def fake_once(_config, payload, *, timeout):
        nonlocal revision
        if payload["type"] == "assistant.binding":
            return {"type": "assistant.binding.ok", "revision": revision}
        requests.append(payload)
        if len(requests) == 1:
            revision = 1
            raise TimeoutError("reply lost after commit")
        return {**receipt, "duplicate": True}

    monkeypatch.setattr(cli, "assistant_once", fake_once)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    assert args.func(args) != 0
    assert args.func(args) == 0
    assert [item["expected_revision"] for item in requests] == [0, 1]
    assert requests[0]["request_id"] == requests[1]["request_id"] == "move-once"
    assert '"duplicate":true' in capsys.readouterr().out


def test_assistant_publish_serializes_explicit_final_response_marker(monkeypatch, capsys) -> None:
    parser = cli.build_parser()
    args = parser.parse_args([
        "assistant", "publish", "--dispatch-id", "dispatch-1",
        "--reply-to-message-id", "input-1", "--request-id", "pub-final",
        "--composite-stream-id", "fixture-host-chat:assistant",
        "--publish-kind", "result", "--response-state", "final", "--message", "done",
    ])
    captured = {}

    async def fake_once(_config, payload, *, timeout):
        captured.update(payload=payload, timeout=timeout)
        return {"type": "assistant.publish.ok", "event_id": 10}

    monkeypatch.setattr(cli, "assistant_once", fake_once)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    assert args.func(args) == 0
    assert captured["payload"]["publish_kind"] == "result"
    assert captured["payload"]["response_state"] == "final"
    assert "assistant.publish.ok" in capsys.readouterr().out


def test_assistant_operation_refuses_non_object_payload(capsys) -> None:
    parser = cli.build_parser()
    args = parser.parse_args([
        "assistant", "operation", "--operation", "lane.admit", "--request-id", "op-1",
        "--composite-stream-id", "fixture-host-chat:assistant", "--dispatch-id", "dispatch-1", "--payload", "[]",
    ])
    assert args.func(args) == 2
    assert "JSON object" in capsys.readouterr().err


def test_authority_request_uses_existing_closed_operation_transport(monkeypatch):
    args = cli.build_parser().parse_args([
        "assistant", "operation", "--operation", "authority.request", "--request-id", "request-once",
        "--composite-stream-id", "fixture-host-chat:assistant", "--dispatch-id", "dispatch-1",
        "--payload", '{"reason":"Needs authority coordination"}',
    ])
    captured = {}
    async def fake_once(_config, payload, *, timeout):
        captured.update(payload)
        return {"type": "assistant.operation.ok"}
    monkeypatch.setattr(cli, "assistant_once", fake_once)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    assert args.func(args) == 0
    assert captured["operation"] == "authority.request"
    assert captured["payload"] == {"reason": "Needs authority coordination"}
    assert captured["dispatch_id"] == "dispatch-1" and captured.get("lane_id") is None


def test_assistant_proactive_publish_omits_dispatch(monkeypatch):
    args = cli.build_parser().parse_args([
        'assistant', 'publish', '--proactive', '--request-id', 'proactive',
        '--composite-stream-id', 'fixture:assistant', '--publish-kind', 'status', '--message', 'progress'])
    captured = {}
    monkeypatch.setattr(cli, '_assistant_call', lambda args, payload: captured.update(payload) or 0)
    assert args.func(args) == 0
    assert 'dispatch_id' not in captured and 'reply_to_message_id' not in captured
    assert 'note_type' not in captured and 'ref' not in captured


def test_assistant_proactive_note_flags_are_forwarded(monkeypatch):
    args = cli.build_parser().parse_args([
        'assistant', 'publish', '--proactive', '--request-id', 'note',
        '--composite-stream-id', 'fixture:assistant', '--publish-kind', 'status', '--message', 'progress',
        '--note-type', 'relay', '--ref', 'tell:one:two'])
    captured = {}
    monkeypatch.setattr(cli, '_assistant_call', lambda args, payload: captured.update(payload) or 0)
    assert args.func(args) == 0
    assert captured['note_type'] == 'relay' and captured['ref'] == 'tell:one:two'


def test_assistant_publish_requires_dispatch_or_proactive(monkeypatch):
    args = cli.build_parser().parse_args([
        'assistant', 'publish', '--request-id', 'bad', '--composite-stream-id', 'fixture:assistant',
        '--publish-kind', 'prose', '--message', 'progress'])
    monkeypatch.setattr(cli, '_assistant_call', lambda *args: 99)
    assert args.func(args) == 2


def test_assistant_proactive_publish_carries_attachments(monkeypatch):
    def parsed(*extra):
        return cli.build_parser().parse_args([
            'assistant', 'publish', '--proactive', '--request-id', 'r', '--composite-stream-id', 'home:assistant',
            '--message', 'm', '--attachment-ids-json', '["u1"]', *extra])
    captured = {}
    monkeypatch.setattr(cli, '_assistant_call', lambda args, payload: captured.update(payload) or 0)
    args = parsed('--publish-kind', 'status')
    assert args.func(args) == 0
    assert captured['attachment_ids'] == ['u1'] and captured['publish_kind'] == 'status'
    assert not {'dispatch_id', 'reply_to_message_id', 'reply_to_question_id', 'reply_to_message_ids'} & set(captured)
    for extra in (['--publish-kind', 'question'], ['--publish-kind', 'result'],
                  ['--publish-kind', 'status', '--reply-to-message-id', 'input-1'],
                  ['--publish-kind', 'status', '--reply-to-question-id', 'q-1']):
        captured.clear()
        args = parsed(*extra)
        assert args.func(args) == 2 and captured == {}


@pytest.mark.parametrize('note_type', ['started', 'change', 'other'])
def test_assistant_new_note_types_and_why_are_forwarded(monkeypatch, note_type):
    args = cli.build_parser().parse_args([
        'assistant', 'publish', '--proactive', '--request-id', 'note',
        '--composite-stream-id', 'fixture:assistant', '--publish-kind', 'status', '--message', 'progress',
        '--note-type', note_type, '--ref', 'tell:one', '--why', 'operator wants to know'])
    captured = {}
    monkeypatch.setattr(cli, '_assistant_call', lambda args, payload: captured.update(payload) or 0)
    assert args.func(args) == 0
    assert captured['note_type'] == note_type and captured['note_reason'] == 'operator wants to know'


def test_assistant_publish_omits_reason_without_why(monkeypatch):
    args = cli.build_parser().parse_args([
        'assistant', 'publish', '--proactive', '--request-id', 'note',
        '--composite-stream-id', 'fixture:assistant', '--publish-kind', 'status', '--message', 'progress',
        '--note-type', 'result', '--ref', 'tell:one'])
    captured = {}
    monkeypatch.setattr(cli, '_assistant_call', lambda args, payload: captured.update(payload) or 0)
    assert args.func(args) == 0
    assert 'note_reason' not in captured
    assert 'none_reason' not in captured


def test_assistant_publish_forwards_missing_place_outside_note_reason(monkeypatch):
    args = cli.build_parser().parse_args([
        "assistant", "publish", "--dispatch-id", "dispatch-1", "--reply-to-message-id", "input-1",
        "--request-id", "pub-1", "--composite-stream-id", "fixture:assistant", "--publish-kind", "prose",
        "--message", "done", "--tag", "none", "--none-reason", "No intake lane",
    ])
    captured = {}
    monkeypatch.setattr(cli, "_assistant_call", lambda _, payload: captured.update(payload) or 0)
    assert args.func(args) == 0
    assert captured["tags"] == ["none"]
    assert captured["none_reason"] == "No intake lane"
    assert "note_reason" not in captured


def test_assistant_about_message_id_point_read(monkeypatch):
    captured = {}
    monkeypatch.setattr(cli, "_assistant_call", lambda args, payload: captured.update(payload) or 0)
    parser = cli.build_parser()
    args = parser.parse_args(["assistant", "pending-replies", "--composite-stream-id", "fixture:assistant",
                              "--about-message-id", "publication:fixture"])
    assert args.func(args) == 0
    assert captured == {"type": "assistant.pending-replies", "composite_stream_id": "fixture:assistant",
                        "about_id": "publication:fixture"}
    alias = parser.parse_args(["assistant", "pending-replies", "--composite-stream-id", "fixture:assistant",
                               "--about-id", "publication:fixture"])
    assert alias.func(alias) == 0 and captured["about_id"] == "publication:fixture"


@pytest.mark.parametrize("extra, expected", [
    ([], {}),
    (["--withdraw", "message:later", "--reason", "The operator cancelled it."],
     {"withdraw": "message:later", "reason": "The operator cancelled it."}),
])
def test_open_discussion_sends_only_the_saved_scope(monkeypatch, extra, expected):
    captured = {}
    monkeypatch.setattr(cli, "_assistant_call", lambda _, payload: captured.update(payload) or 0)
    args = cli.build_parser().parse_args(["assistant", "open-discussion", "--dispatch-id", "d1",
                                          "--expected-revision", "2", *extra])
    assert args.func(args) == 0
    assert captured == {"type": "assistant.open-discussion", "dispatch_id": "d1",
                        "composite_stream_id": None, "expected_revision": 2, **expected}


@pytest.mark.parametrize("extra", [["--withdraw", "message:later"], ["--reason", "Cancelled."]])
def test_open_discussion_withdrawal_needs_reference_and_reason(monkeypatch, capsys, extra):
    monkeypatch.setattr(cli, "_assistant_call", lambda *_: pytest.fail("no request expected"))
    args = cli.build_parser().parse_args(["assistant", "open-discussion", "--dispatch-id", "d1",
                                          "--expected-revision", "2", *extra])
    assert args.func(args) == 2
    assert "--withdraw with --reason" in capsys.readouterr().err


def test_open_discussion_requires_expected_revision():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["assistant", "open-discussion", "--dispatch-id", "d1"])


def test_classify_help_follows_each_home_input_template(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args(["assistant", "classify", "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Keep the required Home tag and any subject tags" in help_text
    assert "Fill in exactly what classification_template asks for this input." in help_text
    assert "Otherwise omit places and inline, including in observe mode." in help_text
    assert "keep only the tags" not in help_text
