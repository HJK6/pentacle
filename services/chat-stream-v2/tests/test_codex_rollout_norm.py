"""Unit tests for the Codex rollout normalizer.

The assertions that matter are the ones about what is NOT a turn: a Codex
transcript opens with setup injections wearing the `user` role; counting them
as activity would make the setup look like a user turn.
"""

from __future__ import annotations

import json
import copy
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]

from claude_jsonl_norm import normalize_claude_jsonl_records  # noqa: E402
from codex_rollout_norm import (  # noqa: E402
    codex_session_identity,
    normalize_codex_rollout_record,
    normalize_codex_rollout_records,
    normalize_codex_rollout_records_grouped,
)
from store import INBOUND_TURN_KINDS  # noqa: E402

FIXTURES = SERVICE_DIR / "tests" / "fixtures"


def _records(name: str) -> list[dict]:
    return [json.loads(line) for line in (FIXTURES / name).read_text().splitlines() if line.strip()]


def _events(name: str = "codex_rollout_first_turn.jsonl") -> list[dict]:
    return normalize_codex_rollout_records(_records(name), host="h", session_name="v2-codex")


def _kinds_by_text(events: list[dict]) -> dict[str, str]:
    return {str(e.get("text") or "")[:24]: str(e.get("kind") or "") for e in events}


def test_terminal_capacity_error_is_visible_after_tool_output() -> None:
    events = _events("codex_terminal_error.jsonl")
    assert [e["kind"] for e in events] == ["TOOL_USE", "TOOL_RESULT", "ERROR"]
    error = events[-1]
    assert error["raw"]["native_turn_state"] == "task_complete"
    assert "capacity" in error["text"] and "server_overloaded" in error["text"]
    assert error["raw"]["provider_error_code"] == "server_overloaded"
    assert error["raw"]["turn_id"] == "turn-public-1"
    assert error["kind"] not in INBOUND_TURN_KINDS


def test_terminal_error_identity_is_stable_without_ordinal_and_distinct_per_turn() -> None:
    record = _records("codex_terminal_error.jsonl")[-1]
    replay = copy.deepcopy(record)
    replay.pop("ordinal")
    another = copy.deepcopy(replay)
    another["payload"]["turn_id"] = "turn-public-2"
    events = normalize_codex_rollout_records([record, replay, another], host="h", session_name="v2-codex")
    assert len(events) == 3
    identities = [e["raw"]["jsonl_record_uuid"] for e in events]
    assert identities[0] == identities[1]
    assert identities[0] != identities[2]


@pytest.mark.parametrize("error", [None, {}, "", False, []])
def test_successful_completion_remains_bookkeeping(error) -> None:
    record = _records("codex_terminal_error.jsonl")[-1]
    record["payload"]["error"] = error
    record["payload"]["last_agent_message"] = "Done."
    assert normalize_codex_rollout_records([record], host="h", session_name="v2-codex") == []
    record["payload"].pop("error")
    assert normalize_codex_rollout_records([record], host="h", session_name="v2-codex") == []


@pytest.mark.parametrize("error", [
    {"message": "private-provider-detail", "codex_error_info": "future-error-code"},
    {"message": "private-provider-detail", "codex_error_info": {"unexpected": "private-provider-detail"}},
    "private-provider-detail", ["private-provider-detail"], True,
])
def test_unknown_or_malformed_terminal_error_uses_safe_generic_text(error) -> None:
    record = _records("codex_terminal_error.jsonl")[-1]
    record["payload"]["error"] = error
    record["payload"]["last_agent_message"] = "An earlier message does not erase the failure."
    events = normalize_codex_rollout_records([record], host="h", session_name="v2-codex")
    assert len(events) == 1 and events[0]["kind"] == "ERROR"
    assert events[0]["raw"]["provider_error_code"] == "unknown"
    assert "private-provider-detail" not in json.dumps(events)
    assert "future-error-code" not in json.dumps(events)


def test_capacity_error_does_not_copy_provider_message_or_extra_fields() -> None:
    record = _records("codex_terminal_error.jsonl")[-1]
    record["payload"]["error"].update(message="private-provider-detail", details="private-provider-detail")
    events = normalize_codex_rollout_records([record], host="h", session_name="v2-codex")
    assert len(events) == 1
    assert "private-provider-detail" not in json.dumps(events)


def _policy_refusal(turn_id: str, ordinal: int) -> dict:
    record = copy.deepcopy(_records("codex_terminal_error.jsonl")[-1])
    record["ordinal"] = ordinal
    record["payload"]["turn_id"] = turn_id
    record["payload"]["error"] = {"message": "private-provider-detail", "details": "private-provider-detail",
                                  "codex_error_info": "cyber_policy"}
    return record


def _ingest_both_paths(records: list[dict]) -> dict[str, list[dict]]:
    """Local ingest normalizes per record; satellite ingest uses the grouped span."""
    local = [event for record in records for event in normalize_codex_rollout_record(
        record, host="h", session_name="v2-codex", session_id="fixture-native")]
    satellite = [event for group in normalize_codex_rollout_records_grouped(
        records, host="h", session_name="v2-codex", session_id="fixture-native") for event in group]
    return {"local": local, "satellite": satellite}


def test_policy_refusal_is_named_once_per_turn_and_advises_stopping_on_both_paths() -> None:
    first, second = _policy_refusal("turn-public-1", 4), _policy_refusal("turn-public-2", 9)
    replay = copy.deepcopy(first)
    replay.pop("ordinal")
    for path, events in _ingest_both_paths([first, replay, second]).items():
        assert [e["kind"] for e in events] == ["ERROR"] * 3, path
        assert all(e["raw"]["provider_error_code"] == "cyber_policy" for e in events), path
        assert all("cyber_policy" in e["text"] and "Do not resubmit" in e["text"] for e in events), path
        assert [e["raw"]["turn_id"] for e in events] == ["turn-public-1", "turn-public-1", "turn-public-2"]
        # A replay of the same turn dedups durably; a distinct turn stays distinct.
        identities = {e["raw"]["jsonl_record_uuid"] for e in events}
        assert len(identities) == 2, path
        assert "private-provider-detail" not in json.dumps(events), path
        assert all(e["kind"] not in INBOUND_TURN_KINDS for e in events), path


@pytest.mark.parametrize("native_code,expected", [
    ("server_overloaded", "server_overloaded"),
    ({"response_too_many_failed_attempts": {"http_status_code": 429}}, "provider_throttled"),
    ("future-error-code", "unknown"),
    ("CYBER_POLICY", "unknown"),
    ({"cyber_policy": "private-provider-detail"}, "unknown"),
])
def test_policy_label_leaves_other_terminal_error_labels_unchanged(native_code, expected) -> None:
    record = _policy_refusal("turn-public-1", 4)
    record["payload"]["error"]["codex_error_info"] = native_code
    for path, events in _ingest_both_paths([record]).items():
        assert len(events) == 1, path
        assert events[0]["raw"]["provider_error_code"] == expected, path
        assert "Do not resubmit" not in events[0]["text"], path
        assert "private-provider-detail" not in json.dumps(events), path


@pytest.mark.parametrize("record", [None, [], {}, {"type": "event_msg", "payload": None}])
def test_malformed_terminal_record_does_not_crash(record) -> None:
    assert normalize_codex_rollout_records([record], host="h", session_name="v2-codex") == []


def test_environment_context_is_system_not_user() -> None:
    """Setup injections must not be classified as user activity."""
    events = _events()
    injections = [e for e in events if "<environment_context>" in str(e.get("text") or "")]
    assert injections, "fixture must contain the environment_context injection"
    for event in injections:
        assert event["kind"] == "SYSTEM", f"environment_context must be SYSTEM, got {event['kind']}"
        assert event["raw"].get("subtype") == "synthetic-user", event["raw"]


def test_developer_role_is_never_a_turn() -> None:
    """Injected instruction blocks arrive as role=developer."""
    events = _events()
    dev = [e for e in events if e["raw"].get("subtype") == "developer-instructions"]
    assert dev, "fixture must contain a developer-role injection"
    assert all(e["kind"] == "SYSTEM" for e in dev), dev


def test_typed_prompts_are_user_turns() -> None:
    """Only typed input records count as inbound turns."""
    events = _events()
    users = [e for e in events if e["kind"] == "USER"]
    # Three: two typed prompts plus one bare peer tell.
    assert len(users) == 3, _kinds_by_text(events)
    assert users[0]["text"].startswith("Inspect the example input")
    assert users[1]["text"].startswith("Inspect the next example")
    assert users[2]["text"].startswith("A synthetic coordination instruction")


def test_inbound_turn_count_is_zero_before_the_first_real_message() -> None:
    """The falsifier: replaying only the transcript prefix
    that precedes the operator's first message must yield ZERO inbound turns."""
    prefix = [r for r in _records("codex_rollout_first_turn.jsonl") if int(r.get("ordinal", 0)) <= 3]
    events = normalize_codex_rollout_records(prefix, host="h", session_name="v2-codex")
    assert events, "prefix should still normalize its injections"
    turns = [e for e in events if e["kind"] in INBOUND_TURN_KINDS]
    assert turns == [], f"no inbound turn may exist before the first typed message: {turns}"


def test_wire_shape_matches_the_claude_normalizer() -> None:
    """The normalized event keys are provider-independent."""
    codex = _events()[0]
    claude = normalize_claude_jsonl_records(
        _records("claude_jsonl_first_turn.jsonl"), host="h", session_name="v2-claude",
    )[0]
    assert set(codex) == set(claude), (sorted(codex), sorted(claude))
    assert codex["provider"] == "codex" and codex["stream_id"] == "h:v2-codex"


def test_identity_fields_are_stamped_for_dedup() -> None:
    """`jsonl_record_uuid` and `jsonl_event_index` form the durable
    unique index dedups on; without them a replay would double-insert."""
    for event in _events():
        raw = event["raw"]
        assert raw.get("jsonl_record_uuid"), event
        assert raw.get("jsonl_event_index") == 0, event
    uuids = [e["raw"]["jsonl_record_uuid"] for e in _events()]
    assert len(uuids) == len(set(uuids)), uuids


def test_session_identity_comes_from_session_meta() -> None:
    """The provider states identity once; reading `sessionId` per record (the
    Claude shape) would leave the contamination guard disarmed."""
    records = _records("codex_rollout_first_turn.jsonl")
    assert codex_session_identity(records[0]) == "session-public-1"
    assert all(codex_session_identity(r) == "" for r in records[1:])
    assert all("sessionId" not in r for r in records), "fixture must reflect the rollout schema"
    events = _events()
    assert all(e["session_id"] == "session-public-1" for e in events)


def test_bookkeeping_records_are_not_ingested() -> None:
    """`event_msg` / `token_count` are Codex bookkeeping; ingesting them would
    inflate every stream's tail with rows no view renders."""
    events = _events()
    assert all(e["raw"].get("codex_record_type") == "response_item" for e in events), events


def test_peer_tell_envelope_still_normalizes_to_tell() -> None:
    """A tell that DOES arrive enveloped is a TELL, matching the Claude path.
    (Pasted tells usually reach a Codex pane bare — which is exactly why the
    neutral count includes both USER and TELL.)"""
    record = {
        "type": "response_item", "ordinal": 1, "timestamp": "2026-08-08T18:00:00Z",
        "payload": {"type": "message", "id": "m1", "role": "user", "content": [
            {"type": "input_text", "text": "[from hosta:v2-abc] [tell:t1]\nthe payload"},
        ]},
    }
    events = normalize_codex_rollout_records([record], host="h", session_name="v2-codex")
    assert [e["kind"] for e in events] == ["TELL"], events
    assert events[0]["text"] == "the payload"


def test_normalization_never_amplifies_record_count() -> None:
    """A provider record yields at most one event and bookkeeping records yield
    none; normalization must not fan out or duplicate input."""
    records = _records("codex_rollout_first_turn.jsonl")
    events = normalize_codex_rollout_records(records, host="h", session_name="v2-codex")
    assert len(events) <= len(records), (len(events), len(records))
    for record in records:
        produced = normalize_codex_rollout_records([record], host="h", session_name="v2-codex")
        assert len(produced) <= 1, (record.get("ordinal"), len(produced))
    bookkeeping = [r for r in records if r.get("type") != "response_item"]
    assert bookkeeping, "fixture must contain bookkeeping records"
    assert normalize_codex_rollout_records(bookkeeping, host="h", session_name="v2-codex") == []


def test_inbound_agent_message_counts_outbound_does_not() -> None:
    """Agent messages use their address depth to distinguish inbound turns from
    the primary agent's own outbound dispatch."""
    events = _events("codex_rollout_agent_message.jsonl")
    kinds = [(e["kind"], e["raw"].get("recipient")) for e in events]
    assert ("TELL", "agent/primary") in kinds, kinds
    assert [e["kind"] for e in events if e["raw"].get("recipient") == "agent/primary/worker"] == ["SYSTEM"], kinds
    inbound = [e for e in events if e["kind"] in INBOUND_TURN_KINDS]
    assert len(inbound) == 1, "only the message addressed to the primary agent counts"
    assert inbound[0]["raw"].get("sender") == "agent/primary/worker"


@pytest.mark.parametrize(("message_type", "sealed"), [
    ("FINAL_ANSWER", []), ("MESSAGE", []),
    ("MESSAGE", [{"type": "encrypted_content", "encrypted_content": "sample"}]),
])
def test_collaboration_reply_adds_no_bubble_or_turn(message_type, sealed):
    # Codex 0.171.0 to 0.177.3 send the native helper result back to the parent
    # as an agent_message; an interim one also carries an encrypted item.
    # Identical words from a user or a peer are still visible.
    text = f"Message Type: {message_type}\nTask name: /root\nSender: /root/sample\nPayload:\nChild reply"
    content = [{"type": "input_text", "text": text}]
    internal = {
        "type": "agent_message", "author": "/root/sample", "recipient": "/root", "content": sealed + content,
        "internal_chat_message_metadata_passthrough": {
            "content_item_metadata": [{"provenance": {"type": "tool", "namespace": "collaboration"}}
                                      for _ in sealed + content],
        },
    }
    typed = {"type": "message", "role": "user", "content": content}
    peer = {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": f"[from hosta:v2-abc] [tell:t1]\n{text}"},
    ]}
    final = {"type": "message", "role": "assistant", "phase": "final_answer",
             "content": [{"type": "output_text", "text": "Parent reply"}]}
    records = [{"type": "response_item", "ordinal": i, "payload": payload}
               for i, payload in enumerate((typed, peer, internal, final))]
    events = normalize_codex_rollout_records(records, host="h", session_name="v2-codex")
    assert [(event["kind"], event["text"]) for event in events] == [
        ("USER", text), ("TELL", text), ("ASSIST_TEXT", "Parent reply"),
    ]
    assert sum(event["kind"] in INBOUND_TURN_KINDS for event in events) == 2
    assert events[1]["raw"]["peer_payload"] == text
    assert events[2]["raw"]["phase"] == "final_answer"


@pytest.mark.parametrize("provenance", [None, {"type": "tool", "namespace": "other"},
                                        {"type": "user", "namespace": "collaboration"}])
def test_unrelated_agent_message_provenance_still_counts_as_tell(provenance):
    text = "Message Type: FINAL_ANSWER\nTask name: /root\nSender: /root/sample\nPayload:\nChild reply"
    record = {"type": "response_item", "payload": {
        "type": "agent_message", "author": "/root/sample", "recipient": "/root",
        "content": [{"type": "input_text", "text": text}],
        "internal_chat_message_metadata_passthrough": {"content_item_metadata": [{"provenance": provenance}]},
    }}
    event, = normalize_codex_rollout_records([record], host="h", session_name="v2-codex")
    assert (event["kind"], event["text"], event["raw"]["sender"]) == ("TELL", text, "/root/sample")


def test_classifier_covers_the_synthetic_envelope_inventory() -> None:
    """The classifier recognizes the setup-envelope vocabulary."""
    for tag in ("<environment_context>", "<recommended_plugins>", "<turn_aborted>"):
        record = {
            "type": "response_item", "ordinal": 1, "timestamp": "2026-08-08T18:00:00Z",
            "payload": {"type": "message", "id": f"m{tag}", "role": "user",
                        "content": [{"type": "input_text", "text": f"{tag}\nExample body\n"}]},
        }
        events = normalize_codex_rollout_records([record], host="h", session_name="v2-codex")
        assert [e["kind"] for e in events] == ["SYSTEM"], (tag, events)


def test_a_session_opening_with_a_typed_turn_is_not_swallowed() -> None:
    """A typed first record remains a user turn; classification is by content,
    never by position."""
    record = {
        "type": "response_item", "ordinal": 1, "timestamp": "2026-08-08T18:00:00Z",
        "payload": {"type": "message", "id": "m1", "role": "user",
                    "content": [{"type": "input_text", "text": "Fix the failing test."}]},
    }
    events = normalize_codex_rollout_records([record], host="h", session_name="v2-codex")
    assert [e["kind"] for e in events] == ["USER"], events


def test_assistant_phase_is_preserved_for_provider_turn_correlation():
    from codex_rollout_norm import normalize_codex_rollout_record
    for phase in ("commentary", "final_answer", None):
        event = normalize_codex_rollout_record({
            "type": "response_item", "timestamp": "2026-09-28T12:00:00Z",
            "payload": {"type": "message", "id": "phase-fixture", "role": "assistant", "phase": phase,
                        "content": [{"type": "output_text", "text": "A reply"}]},
        }, host="fixture-root", session_name="visible", session_id="phase-session")[0]
        assert event["raw"].get("phase") == phase
        assert event["kind"] == "ASSIST_TEXT"
