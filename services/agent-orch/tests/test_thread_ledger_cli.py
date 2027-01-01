"""Tag arguments reach the wire without changing the child thread command."""
import json

import pytest

import agent_orch.cli as cli
from agent_orch import wsclient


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
    (["tag", "add", "--subject", "direct_message:input", "--tag", "none", "--none-reason", "No intake lane"],
     "tag.add", {"subject": "direct_message:input", "tag": "none", "none_reason": "No intake lane"}),
    (["subscription", "set", "--lane", "wl-example", "--timing", "immediate"], "subscription.set",
     {"lane": "wl-example", "timing": "immediate"}),
    (["subscription", "get", "--event-id", "lane-event"], "subscription.get", {"event_id": "lane-event"}),
    (["subscription", "remove"], "subscription.remove", {}),
    (["subscription", "set", "--all-led-lanes", "--kind", "tell", "--detail", "blocker",
      "--timing", "immediate"], "subscription.set",
     {"all_led_lanes": True, "kind": "tell", "detail": "blocker", "timing": "immediate"}),
    (["subscription", "list", "--kind", "spec_completion", "--timing", "next_wake"], "subscription.list",
     {"kind": "spec_completion", "timing": "next_wake"}),
    (["subscription", "remove", "--lane", "wl-example", "--kind", "lane_update", "--detail", "milestone"],
     "subscription.remove", {"lane": "wl-example", "kind": "lane_update", "detail": "milestone"}),
    (["rows", "list", "--lane", "wl-example"], "rows.list", {"lane": "wl-example"}),
    (["rows", "set", "--lane", "wl-example", "--kind", "request", "--detail", "none", "--timing", "dropped"],
     "rows.set", {"lane": "wl-example", "kind": "request", "detail": "none", "timing": "dropped"}),
    (["rows", "remove", "--lane", "wl-example", "--kind", "request", "--detail", "none"], "rows.remove",
     {"lane": "wl-example", "kind": "request", "detail": "none"}),
    (["timeline", "--lane", "wl-example", "--limit", "2", "--after-key",
      '["2026-12-13T05:00:00.000000Z", "input-1", "direct_message", "fixture:seat"]'], "timeline",
     {"lane": "wl-example", "limit": 2,
      "after_key": ["2026-12-13T05:00:00.000000Z", "input-1", "direct_message", "fixture:seat"]}),
    (["audit", "--outbox", "--since", "2026-12-13T00:00:00Z"], "audit",
     {"outbox": True, "since": "2026-12-13T00:00:00Z"}),
    (["thread", "open", "--title", "An idea", "--request-id", "retry"], "thread.open",
     {"title": "An idea", "request_id": "retry"}),
    (["thread", "open", "--title", "Another"], "thread.open", {"title": "Another"}),
    (["thread", "rename", "key", "--title", "New"], "thread.rename", {"thread_id": "key", "title": "New"}),
    (["thread", "park", "key"], "thread.park", {"thread_id": "key"}),
    (["thread", "reopen", "key"], "thread.reopen", {"thread_id": "key"}),
    (["thread", "finish", "key"], "thread.finish", {"thread_id": "key"}),
    (["thread", "show", "key"], "thread.show", {"thread_id": "key"}),
    (["thread", "show", "key", "--include-context"], "thread.show",
     {"thread_id": "key", "include_context": True}),
    (["thread", "file", "key", "--expected-filing", "0", "--home-lane", "wl-example"], "thread.file",
     {"thread_id": "key", "filing_mode": "home_lane_v1", "expected_filing": 0, "home_lane": "wl-example"}),
    (["thread", "file", "key", "--expected-filing", "27", "--clear"], "thread.file",
     {"thread_id": "key", "filing_mode": "home_lane_v1", "expected_filing": 27, "home_lane": None}),
    (["thread", "list", "--state", "parked"], "thread.list", {"state": "parked"}),
    (["timeline", "--thread", "key", "--kind", "thread_event"], "timeline", {"thread": "key", "kind": "thread_event"}),
    (["thread", "lead", "set", "key", "--stream", "fixture:seat"], "thread.lead.set",
     {"thread_id": "key", "stream": "fixture:seat"}),
    (["thread", "lead", "clear", "key"], "thread.lead.clear", {"thread_id": "key"}),
    (["thread", "replace", "key", "--request-id", "r1", "--model", "m", "--effort", "high", "--prompt", "Go on"],
     "thread.replace.v1", {"thread_id": "key", "request_id": "r1", "target": {"model": "m", "effort": "high"}, "prompt": "Go on"}),
    (["thread", "replace", "key", "--request-id", "r1"], "thread.replace.v1",
     {"thread_id": "key", "request_id": "r1", "target": {}}),
    (["thread", "confirm", "key", "--operation-id", "op"], "thread.replace.confirm.v1",
     {"thread_id": "key", "operation_id": "op"}),
    (["thread", "replace-dismiss", "key", "--operation-id", "op"], "thread.replace.dismiss.v1",
     {"thread_id": "key", "operation_id": "op"}),
    (["timeline", "--thread", "key", "--full"], "timeline", {"thread": "key", "full": True}),
    (["thread", "merge-preview", "a", "b"], "thread.merge.preview", {"thread_id": "a", "survivor_id": "b"}),
    (["thread", "undo-preview", "a", "b"], "thread.merge.undo.preview", {"thread_id": "a", "survivor_id": "b"}),
    (["thread", "merge", "a", "b", "--request-id", "join", "--reason", "Related",
      "--expected-revision", "x", "--expected-survivor-revision", "y"], "thread.merge",
     {"thread_id": "a", "survivor_id": "b", "request_id": "join", "reason": "Related",
      "expected_revision": "x", "expected_survivor_revision": "y"}),
    (["thread", "undo", "a", "b", "--request-id", "split", "--reason", "Separate",
      "--expected-revision", "x", "--expected-survivor-revision", "y",
      "--work-tags", '[{"work_id":"request:r","origin_thread_id":"a","thread_id":"b"}]'], "thread.merge.undo",
     {"thread_id": "a", "survivor_id": "b", "request_id": "split", "reason": "Separate",
      "expected_revision": "x", "expected_survivor_revision": "y",
      "work_tags": [{"work_id": "request:r", "origin_thread_id": "a", "thread_id": "b"}]}),
    (["thread", "read", "key", "sent-1", "--assignment-sequence", "27", "--limit", "5", "--after-key",
      '["2026-12-13T05:00:00Z","id","operator_message","thread:key"]'], "thread.read.v2",
     {"thread_id": "key", "original_request_id": "sent-1", "assignment_sequence": 27, "limit": 5,
      "after_key": ["2026-12-13T05:00:00Z", "id", "operator_message", "thread:key"]}),
    (["thread", "reconcile-replies", "--cursor", "31", "--limit", "15"], "thread.reconcile-replies",
     {"mode": "preview", "cursor": 31, "limit": 15}),
    (["thread", "answer", "key", "a", "--assignment-sequence", "1", "--dispatch-id", "dispatch",
      "--message", "Done", "--reply-set", "rs-123"], "thread.answer.v2",
     {"thread_id": "key", "original_request_id": "a", "assignment_sequence": 1, "dispatch_id": "dispatch",
      "message": "Done", "state": "final", "reply_set": "rs-123"}),
    (["thread", "pending-replies", "key"], "thread.pending-replies", {"thread_id": "key"}),
    (["thread", "pending-replies", "key", "--cursor", "[41, null]"], "thread.pending-replies",
     {"thread_id": "key", "cursor": [41, None]}),
    (["thread", "reply", "a", "--reply-set", "rs-123", "--next-final", "--reply-subset", "a",
      "--reply-subset", "b"], "thread.reply", {"message_id": "a", "reply_set": "rs-123",
      "next_final": True, "reply_subset": ["a", "b"]}),
    (["thread", "reply", "a", "--reply-set", "rs-123", "--final", "--message", "Done"], "thread.reply",
     {"message_id": "a", "reply_set": "rs-123", "state": "final", "message": "Done"}),
    (["thread", "answer", "key", "sent-1", "--assignment-sequence", "27", "--dispatch-id", "route-1",
      "--message", "Done.\nTwo lines.", "--stay-active-reason", "Review pending"], "thread.answer.v2",
     {"thread_id": "key", "original_request_id": "sent-1", "assignment_sequence": 27,
      "dispatch_id": "route-1", "state": "final", "message": "Done.\nTwo lines.", "stay_active_reason": "Review pending"}),
    (["setting", "set", "thread.status.enforcement.enabled", "on",
      "--ruling-message-id", "operator-input", "--reason", "Operator approved"], "setting.set",
     {"name": "thread.status.enforcement.enabled", "value": "on",
      "ruling_message_id": "operator-input", "reason": "Operator approved"}),
    (["thread", "due", "--preview"], "thread.due", {"preview": True}),
    (["setting", "set", "thread.review.rolling", "on", "--expected-review", "snapshot"],
     "setting.set", {"name": "thread.review.rolling", "value": "on", "expected_review": "snapshot"}),
    (["thread", "place", "key", "--expected-revision", "abc", "--filing-position", "1.0",
      "--show-first-message-id", "input"], "thread.place",
     {"thread_id": "key", "expected_revision": "abc", "filing_position": "1.0", "places": [],
      "show_first_message_id": "input"}),
    (["thread", "place", "key", "--expected-revision", "abc", "--filing-position", "1.0",
      "--review-json", '{"kind":"question","reason":"Which version?"}'], "thread.place",
     {"thread_id": "key", "expected_revision": "abc", "filing_position": "1.0", "places": [],
      "review": {"kind": "question", "reason": "Which version?"}}),
    (["thread", "place", "key", "--expected-revision", "abc", "--filing-position", "1.0",
      "--review-json", '{"kind":"open","reason":"Waiting"}', "--clear-keep-open"], "thread.place",
     {"thread_id": "key", "expected_revision": "abc", "filing_position": "1.0", "places": [],
      "review": {"kind": "open", "reason": "Waiting"}, "keep_open": False}),
    (["thread", "finish", "key", "--reason", "All settled"], "thread.finish", {"thread_id": "key", "reason": "All settled"}),
    (["thread", "finish", "key", "--operator-source", "input", "--final", "Done.", "--covers", "direct_message", "fixture:seat", "a",
      "--covers", "direct_message", "fixture:seat", "b"], "thread.finish",
     {"thread_id": "key", "operator_source": "input", "final": "Done.",
      "members": [["direct_message", "fixture:seat", "a"], ["direct_message", "fixture:seat", "b"]]}),
    (["thread", "lead", "set", "key", "--stream", "fixture:seat", "--ready-for", "ready-1", "--reference", "tell-1"],
     "thread.lead.set", {"thread_id": "key", "stream": "fixture:seat", "key": "ready-1", "reference": "tell-1"}),
    (["thread", "answer", "key", "a", "--stream", "fixture:seat", "--message", "Done"], "thread.answer.v2",
     {"thread_id": "key", "original_request_id": "a", "stream": "fixture:seat", "message": "Done", "state": "final"}),
    (["thread", "take-back", "key", "--thread-id", "thread", "--reason", "wrong_mark"],
     "thread.take-back", {"thread_id": "thread", "message_id": "key", "reason": "wrong_mark"}),
    (["thread", "open", "--title", "Led", "--lead", "host:agent", "--home-lane", "wl-example"], "thread.open",
     {"title": "Led", "lead": "host:agent", "home_lane": "wl-example"}),
    (["thread", "reopen", "key", "--lead", "host_b:lead", "--home-lane", "wl-garden"], "thread.reopen",
     {"thread_id": "key", "lead": "host_b:lead", "home_lane": "wl-garden"}),
    (["thread", "open", "--title", "Led", "--lead", "host:agent", "--home-lane", "null"], "thread.open",
     {"title": "Led", "lead": "host:agent", "home_lane": None}),
    (["thread", "reopen", "key", "--lead", "host_b:lead", "--home-lane", "null"], "thread.reopen",
     {"thread_id": "key", "lead": "host_b:lead", "home_lane": None}),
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


def test_one_run_of_the_finish_command_has_one_id(monkeypatch, capsys):
    """The service knows a repeat by its ID. A lost answer repeats the same one, a new run of the command never does."""
    frames, lost = [], [True, False, False]

    async def connect(*_args, **_options):
        return object()

    async def transmit(_ws, payload, **options):
        options["on_handoff"]()
        frames.append(payload["request_id"])

    async def answer(_ws, request_id, **_options):
        if lost.pop(0):
            raise ConnectionResetError("lost")
        return {"type": "thread_ledger.thread.finish.ok", "request_id": request_id, "text": "done"}

    async def close(*_args):
        pass

    monkeypatch.setattr(wsclient, "RPC_RETRY_ELIGIBLE_TYPES", {"thread_ledger.thread.finish"})
    for name, value in dict(_connect_rpc_ready=connect, send_frame=transmit, _read_rpc_response=answer, _close_within=close).items():
        monkeypatch.setattr(wsclient, name, value)
    for _ in range(2):
        args = cli.build_parser().parse_args(["thread-ledger", "thread", "finish", "key", "--reason", "All settled"])
        assert args.func(args) == 0
    assert capsys.readouterr().out == "done\n" * 2
    assert frames[0] == frames[1] != frames[2] and all(frames)


def test_reconciliation_reads_only_a_bounded_manifest(tmp_path, monkeypatch, capsys):
    path = tmp_path / "review.json"
    path.write_text('{"members":[]}')
    tail = ["thread", "reconcile-replies", "--mode", "apply", "--manifest", str(path)]
    test_thread_ledger_request(monkeypatch, capsys, tail, "thread.reconcile-replies",
                               {"mode": "apply", "manifest": {"members": []}})
    path.write_text("{}" + " " * (128 * 1024))
    args = cli.build_parser().parse_args(["thread-ledger", *tail])
    assert args.func(args) == 2


@pytest.mark.parametrize("tail", [
    ["--home-lane", "wl-example"],
    ["--expected-filing", "0"],
    ["--expected-filing", "0", "--home-lane", "wl-example", "--clear"],
    ["--expected-filing", "-1", "--clear"],
    ["--expected-filing", "1.2", "--clear"],
    ["--expected-filing", "false", "--clear"],
])
def test_thread_file_parser_rejects_incomplete_or_ambiguous_mutation(tail):
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(["thread-ledger", "thread", "file", "key", *tail])
    assert error.value.code == 2


def test_thread_file_is_not_a_transport_retry_verb():
    from agent_orch.wsclient import _is_rpc_retry_eligible

    assert not _is_rpc_retry_eligible({"type": "thread_ledger.thread.file", "filing_mode": "home_lane_v1",
                                       "request_id": "lost-reply", "expected_filing": 7, "home_lane": None})


def test_send_file_passes_daemon_tags_and_errors(monkeypatch, capsys):
    _assert_send_file_receipt(monkeypatch, capsys, ["none"], ["none"])


@pytest.mark.parametrize("reply_tags,valid_tags", [
    (["idea", "lane:wl-example"], ["idea", "lane:wl-example"]),
    (["issue", "unsafe\nvalue"], None), (["unrecognized"], None),
])
def test_send_file_sanitizes_new_tag_receipts(monkeypatch, capsys, reply_tags, valid_tags):
    _assert_send_file_receipt(monkeypatch, capsys, reply_tags, valid_tags)


def _assert_send_file_receipt(monkeypatch, capsys, reply_tags, valid_tags):
    seen = []
    async def rpc(_config, payload, **_options):
        seen.append(payload)
        if payload.get("tags"):
            return {"type": "assistant.publish.ok", "tags": reply_tags, "tags_unresolved": None,
                    "none_reason": "Private audit note"}
        return {"type": "assistant.publish.error", "error_code": "assistant_publish_tags_required"}
    monkeypatch.setattr(cli, "assistant_once", rpc)
    cmd = ["send-file", "--upload-id", "example", "--proactive", "--to", "fixture:assistant"]
    first = cli.build_parser().parse_args([*cmd, "--tag", "none"])
    assert first.func(first) == 0
    assert seen[0]["tags"] == ["none"]
    row = json.loads(capsys.readouterr().out)
    assert row.get("tags") == valid_tags and row["tags_unresolved"] is None
    assert "none_reason" not in row
    second = cli.build_parser().parse_args(cmd)
    assert second.func(second) == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "assistant_publish_tags_required"


def test_legacy_child_thread_forwards_cursor_and_returns_thread_page(monkeypatch, capsys):
    seen = []
    wire = {"type": "thread.read.ok", "events": [{"kind": "USER", "text": "legacy page"}], "next_cursor": "6"}
    async def rpc(_config, payload, *, prefix, timeout):
        seen.append((dict(payload), prefix, timeout))
        return wire
    monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN", "fixture-token")
    monkeypatch.setattr("agent_orch.wsclient._one_shot_rpc", rpc)
    args = cli.build_parser().parse_args(["thread", "fixture:child", "--cursor", "5"])
    assert args.func is cli.thread
    assert args.func(args) == 0
    request, prefix, _ = seen[0]
    request.pop("request_id")
    assert request == {"type": "thread.read", "child_stream_id": "fixture:child", "cursor": "5"}
    assert prefix == "thread"
    assert json.loads(capsys.readouterr().out) == wire


def test_thread_ledger_seat_does_not_load_an_operator_credential(monkeypatch, tmp_path):
    _assert_no_operator_credential(monkeypatch, tmp_path, {
        "type": "thread_ledger.timeline", "stream": "fixture:seat",
    })


@pytest.mark.parametrize("verb", ["thread.read.v2", "thread.answer.v2", "thread.merge.preview",
                                  "thread.merge", "thread.merge.undo.preview", "thread.merge.undo", "thread.replace.v1",
                                  "thread.replace.confirm.v1", "thread.replace.dismiss.v1"])
def test_thread_v2_seat_does_not_load_an_operator_credential(monkeypatch, tmp_path, verb):
    _assert_no_operator_credential(monkeypatch, tmp_path, {
        "type": "thread_ledger." + verb, "stream": "fixture:seat",
    })


def test_heartbeat_seat_does_not_load_an_operator_credential(monkeypatch, tmp_path):
    _assert_no_operator_credential(monkeypatch, tmp_path, {"type": "heartbeat.status"})


def _assert_no_operator_credential(monkeypatch, tmp_path, request):
    import asyncio
    from agent_orch.config import Config
    from agent_orch import send_boundary, wsclient

    verb = request["type"]

    async def rpc(config, payload, *, prefix, timeout, from_stream_id):
        assert from_stream_id == "fixture:seat"
        assert send_boundary.resolve_operator_token(config).value == ""
        assert prefix == payload["type"] == verb
        return {"type": verb + ".ok"}
    monkeypatch.delenv("AGENT_ORCH_INTERNAL_LEADER_STREAM_ID", raising=False)
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "fixture:seat")
    monkeypatch.setattr(wsclient, "_one_shot_rpc", rpc)
    config = Config("ws://127.0.0.1:1", "fixture-operator-credential", "fixture", tmp_path)
    result = asyncio.run(wsclient.assistant_once(config, request))
    assert result["type"] == verb + ".ok"


@pytest.mark.parametrize("tail,fields", [
    (["Need the gate slot"], {"words": "Need the gate slot"}),
    (["Blocked on review", "--blocked", "--lane", "wl-example"],
     {"words": "Blocked on review", "blocked": True, "lane": "wl-example"}),
    (["Goal need", "--goal", "epic_example"], {"words": "Goal need", "goal": "epic_example"}),
])
def test_request_names_no_recipient(monkeypatch, capsys, tail, fields):
    seen = []
    async def rpc(_config, payload, **_options):
        seen.append(payload)
        return {"type": payload["type"] + ".ok", "text": "Request filed"}
    monkeypatch.setattr(cli, "assistant_once", rpc)
    args = cli.build_parser().parse_args(["request", *tail])
    assert args.func(args) == 0
    assert seen == [{"type": "thread_ledger.request", **fields}]
    assert capsys.readouterr().out == "Request filed\n"


def test_timeline_after_key_must_be_the_printed_next_key():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["thread-ledger", "timeline", "--lane", "wl-example",
                                       "--after-key", "2026-12-13T05:00:00Z"])


def test_pending_cursor_must_be_the_printed_next_cursor():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["thread-ledger", "thread", "pending-replies", "key", "--cursor", "41"])


@pytest.mark.parametrize("action", ["finish", "park", "reopen"])
def test_desk_cleanup_cli_carries_operator_ruling(monkeypatch, capsys, action):
    seen = []

    async def rpc(_config, payload, **_options):
        seen.append(payload)
        return {"type": payload["type"] + ".ok", "text": "ledger output"}

    monkeypatch.setattr(cli, "assistant_once", rpc)
    tail = ["thread-ledger", "thread", action, "thr-fixture", "--request-id", "cleanup",
            "--expected-revision", "revision-1", "--reason", "Operator requested cleanup",
            "--ruling-message-id", "direct-ruling"]
    expected = {"type": "thread_ledger.thread." + action, "thread_id": "thr-fixture",
                "request_id": "cleanup", "expected_revision": "revision-1",
                "reason": "Operator requested cleanup", "ruling_message_id": "direct-ruling"}
    if action == "park":
        tail += ["--due-at", "2099-01-01T00:00:00Z"]
        expected["due_at"] = "2099-01-01T00:00:00Z"
    args = cli.build_parser().parse_args(tail)
    assert args.func(args) == 0
    assert seen == [expected]
    assert capsys.readouterr().out == "ledger output\n"


def test_post_help_names_the_thread(capsys):
    with pytest.raises(SystemExit) as done:
        cli.build_parser().parse_args(["thread-ledger", "thread", "--help"])
    assert done.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Post to this thread as its lead" in help_text


def test_place_help_separates_review_from_hold_changes(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "260")  # Keep argparse from wrapping at a hyphen inside a flag.
    with pytest.raises(SystemExit) as done:
        cli.build_parser().parse_args(["thread-ledger", "thread", "place", "--help"])
    assert done.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    warning = "Do not combine --review-json with --keep-open, --keep-open-until, or --clear-keep-open."
    assert help_text.count(warning) == 4


def test_a_failure_subscription_can_only_be_read_and_removed(capsys):
    parser = cli.build_parser()
    for verb in ("list", "remove"):
        assert parser.parse_args(["thread-ledger", "subscription", verb, "--lane", "wl-example", "--kind", "failure"]).kind == "failure"
    with pytest.raises(SystemExit):
        parser.parse_args(["thread-ledger", "subscription", "set", "--lane", "wl-example", "--kind", "failure", "--timing", "immediate"])
    assert "invalid choice: 'failure'" in capsys.readouterr().err
