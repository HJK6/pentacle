"""Normalize Claude-style JSONL records into provider-neutral events.

This module contains pure record-to-event transformations.  Input and output
are ordinary Python values, so applications can choose their own transport and
persistence boundaries.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from message_envelopes import _PEER_DELIVERY as _PEER_TELL_RE  # Compatibility for existing registry consumers.
from provider_wrappers import log_provider_classification, normalize_provider_user_text


_IMAGE_COORDINATE_META = re.compile(
    r'\[Image: original [0-9]+x[0-9]+, displayed at [0-9]+x[0-9]+\. '
    r'Multiply coordinates by [0-9]+(?:\.[0-9]+)? to map to original image\.\]'
)


def _to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            text = item.get("text") or item.get("content")
            if isinstance(text, str) and text:
                parts.append(text)
            elif item.get("type") == "tool_reference" and isinstance(item.get("tool_name"), str):
                parts.append(item["tool_name"])
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, separators=(",", ":"))


def _tool_use_text(name: str, tool_input: dict) -> str:
    if name == "Bash":
        return f"Bash({str(tool_input.get('command', '')).strip()})"
    if name == "Read":
        return f"Read {str(tool_input.get('file_path', '')).strip()}"
    if name == "Write":
        return f"Write {str(tool_input.get('file_path', '')).strip()}"
    if name == "Edit":
        return f"Edit {str(tool_input.get('file_path', '')).strip()}"
    if name == "Agent":
        desc = tool_input.get("description") or tool_input.get("subagent_type") or "Sub-agent"
        return f"Agent: {str(desc).strip()}"
    if tool_input:
        return f"{name} {json.dumps(tool_input, separators=(',', ':'))}"
    return name


def _content_blocks(record: dict) -> list[dict]:
    msg = record.get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return []


def _defined(value: dict) -> dict:
    return {k: v for k, v in value.items() if v is not None}


def _stamp_jsonl_event_identity(events: list[dict], record_uuid: object) -> list[dict]:
    for index, event in enumerate(events):
        raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
        raw = dict(raw)
        if record_uuid is not None:
            raw["jsonl_record_uuid"] = record_uuid
        raw["jsonl_event_index"] = index
        event["raw"] = raw
    return events


_SYNTHETIC_USER_TAGS = (
    "<task-notification>",
    "<system-reminder>",
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<command-output>",
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<bash-input>",
    # Some providers place setup records in the USER role: `<environment_context>`
    # is emitted before a user types anything, so classifying it as a real
    # turn puts turn 1 at session birth (the first-turn-nudge defect). Kept in
    # this shared tuple rather than a provider-specific copy — one classifier, one
    # rule, both providers.
    "<environment_context>",
    "<user_instructions>",
    "<recommended_plugins>",
    "<turn_aborted>",
    "[Request interrupted",
)
# Reserved first-line setup openers shared by Claude and Codex. A typed
# message using a reserved opener also becomes SYSTEM; later lines never do.
_INJECTED_USER_OPENERS = (
    "# AGENTS.md instructions for ",
    "This session is being continued from a previous conversation",
)
_ROLE_BASELINE_RE = re.compile(r"^\[role baseline: [a-z_]+\]$")
#: The classifier is envelope-based rather than position-based: of the openers,
#: `<environment_context>` 103, `<recommended_plugins>` 2, and one session that
#: genuinely opens with a typed turn; `<turn_aborted>` appears mid-session.
#: Classification is therefore by ENVELOPE, never by position — the first
#: `role=user` record is usually an injection but not always, and a rule keyed on
#: "first record" would under-count that session's opening turn.
#: A deliberately conservative rule: a literal user message
#: that begins with one of these exact tags is classified SYSTEM.
_HIDDEN_SYSTEM_SUBTYPES: set[str] = set()
# Anchor `tell` or `send`: the daemon stamps agent-orch tell/send alike
# (the peer-delivery layer); both normalize to kind:TELL with sender/payload.
# The newline after the anchor is REQUIRED (the daemon always emits `\n` before the
# payload): without it, human prose like "[from bob] [send:notes] please send them"
# would be misclassified as a peer delivery.
def strip_peer_delivery_envelope(text: str) -> str:
    from message_envelopes import strip_peer_delivery
    return strip_peer_delivery(text)


def _parse_peer_tell(text: str) -> dict[str, str] | None:
    from message_envelopes import parse_peer_delivery
    match = parse_peer_delivery(text)
    if match is None or not match["payload"]:
        return None
    return {"sender": match["sender"], "tell_id": match["id"],
            "enqueued_at": match["enqueued_at"] or "", "payload": match["payload"], "wire_text": text}


def _input_boundary(text: str) -> bool:
    from message_envelopes import parse_peer_delivery
    content, _ = normalize_provider_user_text(text, provider="claude", authenticated=True)
    return parse_peer_delivery(content) is not None or content.startswith("[pentacle-notice:")


def _format_turn_duration_text(duration_ms: int, message_count: int | None) -> str:
    seconds = max(0, int(duration_ms) // 1000)
    if seconds < 60:
        duration = f"{seconds}s"
    else:
        minutes = seconds // 60
        rem = seconds % 60
        duration = f"{minutes}m {rem}s" if rem else f"{minutes}m"
    if message_count:
        return f"Worked for {duration} · {message_count} msgs"
    return f"Worked for {duration}"


def is_reserved_seat_injection(text: str) -> bool:
    first_line = text.lstrip().split("\n", 1)[0].removesuffix("\r")
    return bool(_ROLE_BASELINE_RE.fullmatch(first_line)) or any(
        first_line.startswith(opener) for opener in _INJECTED_USER_OPENERS
    )


def _classify_user_string(text: str, *, include_seat_injections: bool = True) -> str:
    """Return 'user' for real human input, 'system' for synthetic envelopes
    (task notifications, system reminders, command outputs)."""
    stripped = text.lstrip()
    if include_seat_injections and is_reserved_seat_injection(text):
        return "system"
    for tag in _SYNTHETIC_USER_TAGS:
        if stripped.startswith(tag):
            return "system"
    return "user"


def _typed_user_text(record: dict) -> str:
    if record.get("type") != "user":
        return ""
    msg = record.get("message") or {}
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") == "tool_result":
                continue
            text = _to_text(block.get("text") or block.get("content") or "")
            if text:
                parts.append(text)
        text = "\n".join(parts)
    else:
        return ""
    if not text.strip():
        return ""
    if _classify_user_string(text) != "user":
        return ""
    return text


def _is_interrupted_user_record(record: dict) -> bool:
    if record.get("type") != "user" or not record.get("interruptedMessageId"):
        return False
    msg = record.get("message") or {}
    if not isinstance(msg, dict):
        return False
    return _to_text(msg.get("content")).lstrip().startswith("[Request interrupted")


def _claude_user_delivery_states(records: list[dict]) -> dict[str, str]:
    children_by_parent: dict[str, list[int]] = {}
    siblings_by_parent: dict[str, list[int]] = {}

    for index, record in enumerate(records):
        parent_uuid = record.get("parentUuid")
        if isinstance(parent_uuid, str) and parent_uuid:
            children_by_parent.setdefault(parent_uuid, []).append(index)
            siblings_by_parent.setdefault(parent_uuid, []).append(index)

    def has_later_child(record_uuid: str, index: int) -> bool:
        return any(child_index > index for child_index in children_by_parent.get(record_uuid, []))

    states: dict[str, str] = {}
    for index, record in enumerate(records):
        record_uuid = record.get("uuid")
        if not isinstance(record_uuid, str) or not record_uuid:
            continue
        if _is_interrupted_user_record(record):
            states[record_uuid] = "interrupted"
            continue
        if record.get("isSidechain"):
            continue
        if not _typed_user_text(record) or record.get("interruptedMessageId"):
            continue
        if has_later_child(record_uuid, index):
            states[record_uuid] = "sent"
            continue

        parent_uuid = record.get("parentUuid")
        superseding_sibling = False
        if isinstance(parent_uuid, str) and parent_uuid:
            for sibling_index in siblings_by_parent.get(parent_uuid, []):
                if sibling_index == index:
                    continue
                sibling = records[sibling_index]
                sibling_uuid = sibling.get("uuid")
                if not isinstance(sibling_uuid, str) or not sibling_uuid:
                    continue
                if has_later_child(sibling_uuid, sibling_index):
                    superseding_sibling = True
                    break
        states[record_uuid] = "returned_to_prompt" if superseding_sibling else "sent"
    return states


def _annotate_user_delivery_state(payloads: list[dict], states: dict[str, str]) -> list[dict]:
    for payload in payloads:
        raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
        record_uuid = raw.get("jsonl_record_uuid") or raw.get("uuid")
        state = states.get(record_uuid) if isinstance(record_uuid, str) else None
        if not state:
            continue
        kind = payload.get("kind")
        reserved_system = kind == "SYSTEM" and is_reserved_seat_injection(str(payload.get("text") or ""))
        if state in {"sent", "returned_to_prompt"} and kind != "USER" and not reserved_system:
            continue
        if state == "interrupted" and kind != "SYSTEM":
            continue
        raw = dict(raw)
        raw["user_delivery_state"] = state
        if state == "returned_to_prompt":
            raw["returned_to_prompt"] = True
        elif state == "interrupted":
            raw["interrupted"] = True
        payload["raw"] = raw
    return payloads


def normalize_claude_jsonl_record(
    record: dict,
    *,
    host: str,
    session_name: str,
    _preserve_blocks: bool = True,
) -> list[dict]:
    """Map one JSONL record to zero-or-more wire payloads.

    Returns payloads without `daemon_seq` — the daemon stamps that when
    broadcasting. This mapper is for source-authenticated Claude transcripts;
    provider-wrapper display semantics share a fixture with chat-core.
    """
    if not isinstance(record, dict):
        return []
    record_type = record.get("type")
    session_id = str(record.get("sessionId") or record.get("session_id") or "")
    timestamp = str(record.get("timestamp") or "")
    record_uuid = record.get("uuid")
    msg = record.get("message") or {}
    usage = msg.get("usage") if isinstance(msg, dict) and isinstance(msg.get("usage"), dict) else None
    base_raw = _defined({
        "source": "structured",
        "transport": "claude-jsonl",
        "host": host,
        "provider": "claude",
        "session_name": session_name,
        "source_session_identity": session_id or None,
        "uuid": record_uuid,
        "parent_uuid": record.get("parentUuid"),
        "request_id": record.get("requestId"),
        "message_id": msg.get("id") if isinstance(msg, dict) else None,
        "is_sidechain": bool(record.get("isSidechain")),
        "stop_reason": msg.get("stop_reason") if isinstance(msg, dict) and record_type == "assistant" else None,
        "usage": usage,
        "model": msg.get("model") if isinstance(msg, dict) else None,
        "effort": record.get("effort"),
    })

    def make(kind: str, text: str, raw_extra: dict | None = None) -> dict:
        raw = dict(base_raw)
        if raw_extra:
            raw.update(_defined(raw_extra))
        return {
            "host": host,
            "provider": "claude",
            "session_id": session_id,
            "session_name": session_name,
            "stream_id": f"{host}:{session_name}",
            "timestamp": timestamp,
            "kind": kind,
            "text": text,
            "raw": raw,
        }

    if record_type == "system":
        subtype = record.get("subtype")
        if subtype in _HIDDEN_SYSTEM_SUBTYPES:
            return []
        if subtype == "turn_duration":
            duration_ms = int(record.get("durationMs") or 0)
            message_count = record.get("messageCount") or 0
            text = _format_turn_duration_text(duration_ms, message_count)
            return _stamp_jsonl_event_identity([make("SYSTEM", text, {
                "subtype": "turn-summary",
                "duration_ms": duration_ms,
                "message_count": message_count,
            })], record_uuid)
        text = _to_text(record.get("content") or msg.get("content") or subtype or "")
        if subtype == "local_command" and _classify_user_string(text) == "system":
            return _stamp_jsonl_event_identity(
                [make("SYSTEM", text, {"subtype": "synthetic-user", "claude_subtype": subtype})],
                record_uuid,
            )
        return _stamp_jsonl_event_identity([make("SYSTEM", text, {"subtype": subtype})], record_uuid)

    def make_user(provider_content: str, *, queued: bool = False) -> dict:
        content, wrapper = normalize_provider_user_text(
            provider_content, provider="claude", authenticated=True,
        )
        # Kind is part of durable ingest identity. Historical queued peers and
        # synthetic prompts remain USER; the shared interpreter handles them.
        peer_tell = None if queued else _parse_peer_tell(content if _preserve_blocks else content.strip())
        if peer_tell is not None and not _preserve_blocks:
            peer_tell = {**peer_tell, "payload": peer_tell["payload"].strip(), "wire_text": content}
        if queued:
            kind = "SYSTEM" if is_reserved_seat_injection(content) else "USER"
            event = make(kind, content, {"subtype": "queued-command", "queued_at": timestamp})
        elif peer_tell is not None:
            event = make("TELL", peer_tell["payload"], {
                "sender": peer_tell["sender"],
                "tell_id": peer_tell["tell_id"],
                "enqueued_at": peer_tell["enqueued_at"],
                "peer_payload": peer_tell["payload"],
                "peer_wire_text": peer_tell["wire_text"],
            })
        elif _classify_user_string(content) == "system":
            event = make("SYSTEM", content, {"subtype": "synthetic-user"})
        else:
            event = make("USER", content)
        if wrapper is not None:
            event["provider_wrapper"] = wrapper
            event["raw"]["provider_content"] = provider_content
            if queued:
                log_provider_classification("queued-wrapper-recognized")
        return event

    if record_type == "user":
        content = msg.get("content")
        if (record.get("isMeta") is True and record.get("turnCompanion") is True
                and isinstance(content, str) and _IMAGE_COORDINATE_META.fullmatch(content)):
            log_provider_classification("image-meta-suppressed")
            return []
        if isinstance(content, str):
            event = make_user(content)
            if _preserve_blocks:
                legacy = normalize_claude_jsonl_record(record, host=host, session_name=session_name,
                                                      _preserve_blocks=False)
                event["raw"].update(native_input_version=1, source_record=record,
                    native_block_ordinals=[0], native_block_spans=[[0, 0, len(content)]], legacy_input_events=legacy)
            return _stamp_jsonl_event_identity([event], record_uuid)
        if _preserve_blocks:
            events: list[dict] = []
            pending: list[tuple[int, str]] = []
            legacy = normalize_claude_jsonl_record(record, host=host, session_name=session_name,
                                                  _preserve_blocks=False)
            def flush() -> None:
                if pending:
                    event = make_user("\n".join(text for _, text in pending))
                    event["raw"].update(native_input_version=1, source_record=record,
                        native_block_ordinals=[ordinal for ordinal, _ in pending],
                        native_block_spans=[[ordinal, 0, len(text)] for ordinal, text in pending],
                        legacy_input_events=legacy)
                    events.append(event)
                    pending.clear()
            blocks = _content_blocks(record)
            # A finite provider wrapper may frame several native text blocks.
            # Decode that one wrapper together; tools still fence input groups.
            whole_wrapper = (all(block.get("type") == "text" for block in blocks)
                and normalize_provider_user_text(_to_text(blocks), provider="claude", authenticated=True)[1] is not None)
            for ordinal, block in enumerate(blocks):
                if block.get("type") == "tool_result":
                    flush()
                    text = _to_text(block.get("content"))
                    events.append(make("TOOL_RESULT", text, {"tool_use_id": block.get("tool_use_id"),
                        "tool_content": text, "is_error": bool(block.get("is_error")),
                        "native_input_version": 1, "source_record": record,
                        "native_block_ordinals": [ordinal], "legacy_input_events": legacy}))
                    continue
                text = _to_text(block.get("text") or block.get("content") or "")
                if not text:
                    continue
                boundary = not whole_wrapper and _input_boundary(text)
                if boundary:
                    flush()
                pending.append((ordinal, text))
                if boundary:
                    flush()
            flush()
            return _stamp_jsonl_event_identity(events, record_uuid)
        events: list[dict] = []
        user_text: list[str] = []
        for block in _content_blocks(record):
            btype = block.get("type")
            if btype == "tool_result":
                text = _to_text(block.get("content"))
                events.append(make("TOOL_RESULT", text, {
                    "tool_use_id": block.get("tool_use_id"),
                    "tool_content": text,
                    "is_error": bool(block.get("is_error")),
                }))
            else:
                text = _to_text(block.get("text") or block.get("content") or "")
                if text:
                    user_text.append(text)
        if user_text:
            events.insert(0, make_user("\n".join(user_text)))
        return _stamp_jsonl_event_identity(events, record_uuid)

    if record_type == "attachment":
        attachment = record.get("attachment")
        if not isinstance(attachment, dict):
            return []
        origin = attachment.get("origin")
        if (
            attachment.get("type") == "queued_command"
            and isinstance(origin, dict)
            and origin.get("kind") == "human"
        ):
            prompt = str(attachment.get("prompt") or "")
            if not prompt:
                return []
            event = make_user(prompt, queued=True)
            if _preserve_blocks:
                legacy = normalize_claude_jsonl_record(record, host=host, session_name=session_name,
                                                      _preserve_blocks=False)
                event["raw"].update(native_input_version=1, source_record=record,
                    native_block_ordinals=[0], native_block_spans=[[0, 0, len(prompt)]], legacy_input_events=legacy)
            return _stamp_jsonl_event_identity([event], record_uuid)
        return []

    if record_type != "assistant":
        return []

    events = []
    for block in _content_blocks(record):
        btype = block.get("type")
        if btype == "text":
            events.append(make("ASSIST_TEXT", str(block.get("text") or "")))
        elif btype == "thinking":
            thinking = str(block.get("thinking") or "")
            if thinking.strip():
                # Claude Code stores real reasoning signature-only (empty text);
                # a thinking block that carries text is a short progress update
                # the TUI prints as an ordinary assistant paragraph, so chat shows
                # it as assistant text too. The block type stays in raw.
                events.append(make("ASSIST_TEXT", thinking, {
                    "thinking": thinking, "claude_block_type": "thinking",
                }))
            else:
                events.append(make("THINKING", "Thinking", {"thinking": thinking}))
        elif btype == "tool_use":
            name = str(block.get("name") or "Tool")
            tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
            events.append(make("TOOL_USE", _tool_use_text(name, tool_input), {
                "tool_use_id": block.get("id"),
                "tool_name": name,
                "tool_input": tool_input,
            }))
    if not events and base_raw.get("stop_reason") == "refusal":
        # The provider can refuse with nothing that chat shows. The turn still leaves a trace.
        events.append(make("THINKING", "Thinking", {"thinking": ""}))
    return _stamp_jsonl_event_identity(events, record_uuid)


def _parse_timestamp_epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _latest_event_timestamp(current: str | None, candidate: object) -> str | None:
    candidate_text = str(candidate or "")
    if not candidate_text:
        return current
    if current is None:
        return candidate_text
    current_epoch = _parse_timestamp_epoch(current)
    candidate_epoch = _parse_timestamp_epoch(candidate_text)
    if current_epoch is None:
        return candidate_text
    if candidate_epoch is None:
        return current
    return candidate_text if candidate_epoch >= current_epoch else current


def _normalize_queued_command_timestamp(payload: dict, *, min_timestamp: str | None) -> dict:
    raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
    reserved_system = payload.get("kind") == "SYSTEM" and is_reserved_seat_injection(str(payload.get("text") or ""))
    if (payload.get("kind") != "USER" and not reserved_system) or raw.get("subtype") != "queued-command":
        return payload
    original_timestamp = str(payload.get("timestamp") or "")
    payload = dict(payload)
    raw = dict(raw)
    if original_timestamp:
        raw.setdefault("queued_at", original_timestamp)
    payload["raw"] = raw
    if not min_timestamp or not original_timestamp:
        return payload
    original_epoch = _parse_timestamp_epoch(original_timestamp)
    min_epoch = _parse_timestamp_epoch(min_timestamp)
    if original_epoch is None or min_epoch is None or original_epoch >= min_epoch:
        return payload
    payload["timestamp"] = min_timestamp
    return payload


def normalize_claude_jsonl_records_grouped(
    records: list[dict],
    *,
    host: str,
    session_name: str,
) -> list[list[dict]]:
    """Per-record grouping of :func:`normalize_claude_jsonl_records`.

    Same cross-record delivery/timestamp resolution (states computed over the
    whole span, ``latest_timestamp`` carried), but the payloads are grouped 1:1
    with `records` so a byte-accurate tail can advance past exactly the records
    it consumed. Flattening the groups reproduces the batch output verbatim.
    """
    states = _claude_user_delivery_states(records)
    groups: list[list[dict]] = []
    latest_timestamp: str | None = None
    for record in records:
        payloads = normalize_claude_jsonl_record(
            record,
            host=host,
            session_name=session_name,
        )
        group: list[dict] = []
        for payload in _annotate_user_delivery_state(payloads, states):
            payload = _normalize_queued_command_timestamp(payload, min_timestamp=latest_timestamp)
            group.append(payload)
            latest_timestamp = _latest_event_timestamp(latest_timestamp, payload.get("timestamp"))
        groups.append(group)
    return groups


def normalize_claude_jsonl_records(
    records: list[dict],
    *,
    host: str,
    session_name: str,
) -> list[dict]:
    """Normalize an ordered Claude JSONL transcript and resolve user delivery.

    ``returned_to_prompt`` is a cross-record state: a real typed user message
    with no child is only known to have been returned once a sibling branch
    advances. Keep the single-record mapper pure and add the delivery metadata
    here where the parent/child graph is available.
    """
    return [
        payload
        for group in normalize_claude_jsonl_records_grouped(
            records, host=host, session_name=session_name,
        )
        for payload in group
    ]
