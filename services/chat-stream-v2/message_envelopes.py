"""The daemon's single registry for operator-facing message envelopes.

Each entry owns both sides of its wire contract: a builder used by producers
and an anchored matcher used at authenticated ingest.  The registry is kept
deliberately small and immutable so a new marker cannot silently become a
client-side regex-only convention.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import re
from typing import Any, Callable

from provider_wrappers import (
    PROVIDER_WRAPPERS,
    normalize_provider_user_text,
)


BUG_REF = "spec_pentacle__message_envelope_format_registry_2026_09"
SCHEMA_VERSION = 1
_MAX_UNTAGGED_MARKERS = 100_000
_untagged_marker_count = 0

log = logging.getLogger("chat_streamd_v2.message_envelopes")

BuildMessageEnvelope = Callable[..., str]
MatchMessageEnvelope = Callable[..., dict[str, Any] | None]


@dataclass(frozen=True)
class MessageEnvelopeEntry:
    """One immutable wire format and its client render policy."""

    kind: str
    build: BuildMessageEnvelope
    match: MatchMessageEnvelope
    render_policy: str


def _notice_marker(notice_id: object) -> str:
    value = str(notice_id or "")
    if not value or any(char.isspace() or char == "]" for char in value):
        raise ValueError("notice_id must be non-empty and whitespace-free")
    return f"[pentacle-notice:{value}]"


def _build_notice_marker(*, notice_id: object, **_: Any) -> str:
    return _notice_marker(notice_id)


_NOTICE_MARKER = re.compile(r"^\[pentacle-notice:(?P<id>[^\]\s]+)\]$")


def _match_notice_marker(text: str, **_: Any) -> dict[str, Any] | None:
    match = _NOTICE_MARKER.fullmatch(str(text or ""))
    return {"kind": "notice_marker", "id": match["id"]} if match else None


def _build_notification_answer(*, notice_id: object, body: object, **_: Any) -> str:
    return f"{_notice_marker(notice_id)}\n{str(body or '')}"


_NOTIFICATION_ANSWER = re.compile(
    r"^\[pentacle-notice:(?P<id>notification-answer-[^\]\s]+)\]\n"
    r"\[notification\.answer\]\n"
    r"notification_id=(?P<notification_id>[^\s\r\n]+)\n"
    r"(?P<fields>[\s\S]+)$"
)


def _match_notification_answer(text: str, **_: Any) -> dict[str, Any] | None:
    match = _NOTIFICATION_ANSWER.fullmatch(str(text or ""))
    if not match:
        return None
    marker_suffix = match["id"][len("notification-answer-"):]
    notification_id = match["notification_id"]
    if notification_id != marker_suffix and notification_id.removeprefix("notification-") != marker_suffix:
        return None
    lines = match["fields"].split("\n")
    # _answer_back_text emits one or more answer fields followed by the
    # authenticated human actor.  Requiring that terminal field keeps a
    # truncated marker from becoming a registered envelope.
    if len(lines) < 2 or not lines[-1].startswith("by=") or not lines[-1][3:]:
        return None
    fields: dict[str, str] = {}
    encoded = False
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or not value or "\r" in value:
            return None
        if key in {"answer_json", "text_json", "custom_text_json"}:
            key = key.removesuffix("_json")
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                return None
            if not isinstance(value, str) or not value:
                return None
            encoded = True
        elif key not in {"answer", "text", "custom_text", "choice", "by"}:
            return None
        if key in fields:
            return None
        fields[key] = value
    if not any(key in fields for key in ("answer", "text", "custom_text", "choice")):
        return None
    return {
        "kind": "notification_answer",
        "id": match["id"],
        "notification_id": match["notification_id"],
        # Preserve historical tags while carrying decoded multiline values all
        # the way to clients; one-line fields retain their original wire bytes.
        **(fields if encoded else {}),
    }


_CHILD_STREAM = r"[A-Za-z0-9._-]+:[^\s=]+"
_D2_NOTICE = r"d2:[0-9a-f]{64}"
_CHILD_CLOSED = re.compile(
    rf"^\[pentacle-notice:(?P<id>{_D2_NOTICE})\]\n"
    rf"Child session (?P<child>{_CHILD_STREAM}) closed\.$"
)


def _build_child_session_closed(*, notice_id: object, child_stream_id: object, **_: Any) -> str:
    return f"{_notice_marker(notice_id)}\nChild session {child_stream_id} closed."


def _match_child_session_closed(text: str, **_: Any) -> dict[str, Any] | None:
    match = _CHILD_CLOSED.fullmatch(str(text or ""))
    if not match:
        return None
    return {
        "kind": "child_session_closed",
        "id": match["id"],
        "child_stream_id": match["child"],
    }


_ISO_UTC = r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?Z"
_CHILD_INACTIVITY = re.compile(
    rf"^\[pentacle-notice:(?P<id>{_D2_NOTICE})\]\n"
    rf"Child session (?P<child>{_CHILD_STREAM}) reached an inactivity threshold at "
    rf"(?P<trigger>{_ISO_UTC})\.$"
)


def _valid_utc_timestamp(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _build_child_inactivity_threshold(
    *, notice_id: object, child_stream_id: object, trigger_at: object, **_: Any,
) -> str:
    return (
        f"{_notice_marker(notice_id)}\nChild session {child_stream_id} reached an inactivity "
        f"threshold at {trigger_at}."
    )


def _match_child_inactivity_threshold(text: str, **_: Any) -> dict[str, Any] | None:
    match = _CHILD_INACTIVITY.fullmatch(str(text or ""))
    if not match or not _valid_utc_timestamp(match["trigger"]):
        return None
    return {
        "kind": "child_inactivity_threshold",
        "id": match["id"],
        "child_stream_id": match["child"],
        "trigger_at": match["trigger"],
    }


def _build_fleet_notice(kind: str, *, notice_id: object, **fields: Any) -> str:
    return f"{_notice_marker(notice_id)}\n[{kind}]\n{json.dumps(fields, sort_keys=True, separators=(',', ':'))}"


def _match_fleet_notice(kind: str, text: str) -> dict[str, Any] | None:
    match = re.fullmatch(
        rf"\[pentacle-notice:(?P<id>{_D2_NOTICE})\]\n\[{kind}\]\n(?P<json>\{{[^\r\n]+\}})",
        str(text or ""),
    )
    if not match:
        return None
    try:
        fields = json.loads(match["json"])
    except (TypeError, ValueError):
        return None
    if not isinstance(fields, dict):
        return None
    if kind == "tree_idle":
        if (not isinstance(fields.get("lane_stream_id"), str)
                or not all(isinstance(fields.get(key), int) and not isinstance(fields[key], bool)
                           and fields[key] >= 0 for key in ("open_seats", "oldest_idle_s", "open_terminal_reports"))):
            return None
    elif not isinstance(fields.get("lanes"), list) or not _valid_utc_timestamp(str(fields.get("evaluated_at") or "")):
        return None
    return {**fields, "kind": kind, "id": match["id"]}


def _build_tree_idle(**fields: Any) -> str:
    return _build_fleet_notice("tree_idle", **fields)


def _match_tree_idle(text: str, **_: Any) -> dict[str, Any] | None:
    return _match_fleet_notice("tree_idle", text)


def _build_lane_digest(**fields: Any) -> str:
    return _build_fleet_notice("lane_digest", **fields)


def _match_lane_digest(text: str, **_: Any) -> dict[str, Any] | None:
    return _match_fleet_notice("lane_digest", text)


def build_external_work_due_body(
    notice_id: object, *, label: str, queue_ref: str, episode: int, reasons: list[str],
    last_verified_age_s: int | None, blocked_age_s: int | None,
) -> str:
    """Prose reminder for the bound front desk; like a wake it has no client card."""
    return build_notice_body(notice_id, "\n".join((
        f"[external_work_due] {label}",
        f"queue: {queue_ref}",
        f"episode: {episode}",
        f"reasons: {', '.join(reasons)}",
        f"last_verified_age_s: {'never' if last_verified_age_s is None else last_verified_age_s}",
        f"blocked_age_s: {'none' if blocked_age_s is None else blocked_age_s}",
        "Read the queue and the actual evidence, then run `agent-orch external-work show` and "
        "`agent-orch external-work record --file PATH`. This reminder records nothing.",
    )))


def _report_notice_id(report_id: object) -> str:
    digest = hashlib.sha256(str(report_id or "").encode("utf-8")).hexdigest()
    return f"child-report-ready-v2-{digest}"


def _valid_disposition_context(value: object, report_id: object) -> bool:
    if (not isinstance(value, dict) or value.get("report_id") != report_id
            or not isinstance(value.get("review"), str)
            or value.get("bindings_quality") not in ("known", "unknown")
            or not isinstance(value.get("items"), list)):
        return False
    return all(isinstance(item, dict) and isinstance(item.get("spec_id"), str)
               and isinstance(item.get("status"), str) and item.get("quality") in ("fresh", "unknown")
               and (item.get("observed_at") is None or
                    isinstance(item["observed_at"], str) and _valid_utc_timestamp(item["observed_at"]))
               and isinstance(item.get("other_owners"), list)
               and all(isinstance(owner, str) for owner in item["other_owners"])
               for item in value["items"])


def _build_child_report_ready(
    *, report_id: object, ledger_row_id: object, child_stream_id: object,
    msg_id: object, status: object, summary: object, notice_id: object | None = None,
    qa_attestation_state: object | None = None,
    qa_attestation_reasons: object | None = None,
    effective_model: object | None = None, effective_effort: object | None = None,
    disposition_context: object | None = None,
    owes_disposition_on_close: object | None = None,
    **_: Any,
) -> str:
    resolved_notice_id = str(notice_id or _report_notice_id(report_id))
    summary_text = str(summary or "").strip()
    if len(summary_text) > 1000:
        summary_text = summary_text[:997] + "..."
    lines = [
        "[child_report_ready]",
        f"report_id={report_id}",
        f"ledger_row_id={ledger_row_id}",
        f"child_stream_id={child_stream_id}",
        f"msg_id={msg_id}",
        f"status={status}",
    ]
    if qa_attestation_state == "unverified":
        reasons = qa_attestation_reasons or ""
        if isinstance(reasons, (list, tuple)):
            reasons = ",".join(str(reason) for reason in reasons)
        lines.extend(("qa_attestation_state=unverified", f"qa_attestation_reasons={reasons}"))
    lines.append(f"summary={summary_text}")
    if effective_model is not None:
        lines.append(f"effective_model={effective_model}")
    if effective_effort is not None:
        lines.append(f"effective_effort={effective_effort}")
    if _valid_disposition_context(disposition_context, report_id):
        lines.append("disposition_context=" + json.dumps(disposition_context, sort_keys=True, separators=(",", ":")))
    if isinstance(owes_disposition_on_close, bool):
        lines.append("owes_disposition_on_close=" + str(owes_disposition_on_close).lower())
    return f"{_notice_marker(resolved_notice_id)}\n" + "\n".join(lines)


_REPORT_ID = r"[^\s=]+"
_CHILD_REPORT = re.compile(
    rf"^\[pentacle-notice:(?P<id>child-report-ready-v2-(?P<digest>[0-9a-f]{{64}}))\]\n"
    rf"\[child_report_ready\]\n"
    rf"report_id=(?P<report_id>{_REPORT_ID})\n"
    rf"ledger_row_id=(?P<ledger_row_id>\d+)\n"
    rf"child_stream_id=(?P<child>{_CHILD_STREAM})\n"
    rf"msg_id=(?P<msg_id>[^\s=]+)\n"
    rf"status=(?P<status>done|error|aborted)\n"
    rf"(?:(?:qa_attestation_state=unverified)\nqa_attestation_reasons=(?P<qa_reasons>[A-Za-z0-9_.:-]+(?:,[A-Za-z0-9_.:-]+)*)\n)?"
    rf"summary=(?P<summary>[^\r\n]+)"
    rf"(?:\neffective_model=(?P<effective_model>[^\s=]+)\neffective_effort=(?P<effective_effort>[^\s=]+))?"
    rf"(?:\ndisposition_context=(?P<disposition_context>[^\r\n]*))?"
    rf"(?:\nowes_disposition_on_close=(?P<owes_disposition_on_close>true|false))?$"
)


def _match_child_report_ready(text: str, **_: Any) -> dict[str, Any] | None:
    match = _CHILD_REPORT.fullmatch(str(text or ""))
    if not match or _report_notice_id(match["report_id"]) != match["id"]:
        return None
    result = {
        "kind": "child_report_ready",
        "id": match["id"],
        "report_id": match["report_id"],
        "ledger_row_id": int(match["ledger_row_id"]),
        "child_stream_id": match["child"],
        "msg_id": match["msg_id"],
        "status": match["status"],
    }

    if match["owes_disposition_on_close"] is not None:
        result["owes_disposition_on_close"] = match["owes_disposition_on_close"] == "true"

    try:
        context = json.loads(match["disposition_context"] or "null")
        if _valid_disposition_context(context, match["report_id"]):
            result["disposition_context"] = context
    except (TypeError, ValueError):
        pass  # Optional malformed enrichment cannot erase the ordinary notice.
    return result


def _build_claude_pasted_content(*, id: object, body: object, **_: Any) -> str:
    wrapper_id = str(id)
    if not re.fullmatch(r"[0-9a-f]+", wrapper_id):
        raise ValueError("unsupported provider wrapper")
    # This is the registry builder for the grammar emitted by the authenticated
    # Claude USER path; matching remains delegated to the provider table below.
    return f'\n\n<pasted_content id="{wrapper_id}">\n{str(body)}\n</pasted_content id="{wrapper_id}">\n'


def _match_claude_pasted_content(
    text: str,
    *,
    provider: str | None = None,
    authenticated: bool | None = None,
    provider_wrapper: object = None,
    **_: Any,
) -> dict[str, Any] | None:
    # Direct fixture matching is intentionally grammar-only. Ingest supplies
    # provider/authentication context, which is required before this adapter
    # can classify a wrapper as an internal envelope.
    if provider is not None or authenticated is not None or provider_wrapper is not None:
        if provider != "claude" or authenticated is not True:
            return None
        if isinstance(provider_wrapper, dict):
            wrapper_kind = provider_wrapper.get("kind")
            wrapper_id = provider_wrapper.get("id")
            provenance = provider_wrapper.get("provenance")
            if (
                wrapper_kind == "claude_pasted_content"
                and provenance == "grammar"
                and isinstance(wrapper_id, str)
                and re.fullmatch(r"[0-9a-f]+", wrapper_id)
            ):
                return {"kind": wrapper_kind, "id": wrapper_id, "provenance": provenance}
        _display, normalized_tag = normalize_provider_user_text(
            str(text or ""), provider="claude", authenticated=True,
        )
        return normalized_tag
    for provider, kind, pattern in PROVIDER_WRAPPERS:
        if provider != "claude" or kind != "claude_pasted_content":
            continue
        match = pattern.fullmatch(str(text or ""))
        if match:
            return {"kind": kind, "id": match["id"], "provenance": "grammar"}
    return None


_PEER_DELIVERY = re.compile(
    r"^\[from (?P<sender>[^\]\r\n]+)\] \[(?P<anchor>tell|send):(?P<id>[^\]\r\n]+)\]"
    r"(?: enqueued_at=(?P<enqueued_at>\S+))?\r?\n(?P<payload>[\s\S]*)$"
)


def _build_peer_delivery(*, from_stream_id: str, anchor: str, anchor_id: str, payload: str, **_: Any) -> str:
    if anchor not in {"tell", "send"}:
        raise ValueError("peer delivery anchor must be tell or send")
    return f"[from {from_stream_id}] [{anchor}:{anchor_id}]\n{payload}"


def _match_peer_delivery(text: str, **_: Any) -> dict[str, Any] | None:
    match = _PEER_DELIVERY.fullmatch(str(text or ""))
    if match is None:
        return None
    return {"kind": "peer_delivery", **match.groupdict(), "wire_text": text}


def parse_peer_delivery(text: str) -> dict[str, Any] | None:
    """Decode a candidate only. Exact daemon occurrence proof supplies origin."""
    return _match_peer_delivery(text)


def strip_peer_delivery(text: str) -> str:
    match = parse_peer_delivery(text)
    return match["payload"] if match else str(text or "")


MESSAGE_ENVELOPES = (
    MessageEnvelopeEntry("peer_delivery", _build_peer_delivery, _match_peer_delivery, "chat_prose"),
    MessageEnvelopeEntry("notice_marker", _build_notice_marker, _match_notice_marker, "internal"),
    MessageEnvelopeEntry("notification_answer", _build_notification_answer, _match_notification_answer, "structured_card"),
    MessageEnvelopeEntry("child_session_closed", _build_child_session_closed, _match_child_session_closed, "structured_card"),
    MessageEnvelopeEntry("child_inactivity_threshold", _build_child_inactivity_threshold, _match_child_inactivity_threshold, "structured_card"),
    MessageEnvelopeEntry("tree_idle", _build_tree_idle, _match_tree_idle, "structured_card"),
    MessageEnvelopeEntry("lane_digest", _build_lane_digest, _match_lane_digest, "structured_card"),
    MessageEnvelopeEntry("child_report_ready", _build_child_report_ready, _match_child_report_ready, "structured_card"),
    MessageEnvelopeEntry("claude_pasted_content", _build_claude_pasted_content, _match_claude_pasted_content, "chat_prose"),
)

_ENTRIES_BY_KIND = {entry.kind: entry for entry in MESSAGE_ENVELOPES}


def build_message_envelope(kind: str, **fields: Any) -> str:
    """Build exact wire bytes for a registered kind."""
    try:
        entry = _ENTRIES_BY_KIND[kind]
    except KeyError as exc:
        raise ValueError(f"unknown message envelope kind: {kind}") from exc
    return entry.build(**fields)


def match_message_envelope(
    text: str,
    *,
    provider: str | None = None,
    authenticated: bool | None = None,
    provider_wrapper: object = None,
) -> dict[str, Any] | None:
    """Return a registered tag, with provider context where ingest has it."""
    candidate = str(text or "")
    for entry in MESSAGE_ENVELOPES:
        matched = entry.match(
            candidate,
            provider=provider,
            authenticated=authenticated,
            provider_wrapper=provider_wrapper,
        )
        if matched is not None:
            return matched
    return None


def build_notice_body(notice_id: object, body: object) -> str:
    """Preserve the historical marker primitive while routing construction here."""
    marker = build_message_envelope("notice_marker", notice_id=notice_id)
    text = str(body or "")
    return text if marker in text else f"{marker}\n{text}"


def get_untagged_marker_count() -> int:
    return _untagged_marker_count


def _has_marker_prefix(text: str) -> bool:
    return bool(re.match(r"^\[pentacle-notice:[^\]\s]+\](?:\n|$)", text))


def _record_untagged_marker(text: str) -> None:
    global _untagged_marker_count
    if _untagged_marker_count < _MAX_UNTAGGED_MARKERS:
        _untagged_marker_count += 1
    log.warning(
        "untagged marker-prefixed USER event",
        extra={"subsystem": "message_envelopes", "bug_ref": BUG_REF},
    )


def annotate_message_envelope(event: dict[str, Any]) -> dict[str, Any]:
    """Add the additive tag before projection, retaining original source bytes."""
    result = dict(event)
    raw = event.get("raw")
    clean_raw = dict(raw) if isinstance(raw, dict) else {}
    text = str(event.get("text") or "")
    provider_source = clean_raw.get("provider_content")
    source = provider_source if isinstance(provider_source, str) else text
    if str(event.get("kind") or "").upper() != "USER":
        return result
    provider = str(event.get("provider") or "") or None
    provider_wrapper = event.get("provider_wrapper")
    authenticated_wrapper = bool(
        provider == "claude"
        and isinstance(provider_wrapper, dict)
        and provider_wrapper.get("kind") == "claude_pasted_content"
        and provider_wrapper.get("provenance") == "grammar"
        and isinstance(provider_wrapper.get("id"), str)
        and re.fullmatch(r"[0-9a-f]+", provider_wrapper["id"]),
    )
    # Notice kinds precede the provider adapter in the existing registry.
    # Match display text first so retained XML audit bytes cannot mask a notice.
    matched = None
    if authenticated_wrapper:
        matched = match_message_envelope(
            text,
            provider=provider,
            authenticated=True,
            provider_wrapper=provider_wrapper,
        )
    if matched is None:
        matched = match_message_envelope(
            text,
            provider=provider,
            authenticated=False,
        )
    if matched is not None:
        result["message_envelope"] = {"kind": matched["kind"], "id": matched["id"], "schema_version": SCHEMA_VERSION}
        if matched["kind"] == "notification_answer" and any(
            key in matched for key in ("answer", "text", "custom_text", "choice")
        ):
            result["message_envelope"].update({
                key: matched[key] for key in
                ("notification_id", "answer", "text", "custom_text", "choice", "by")
                if key in matched
            })
    elif _has_marker_prefix(text):
        _record_untagged_marker(text)
    clean_raw["envelope_source"] = source
    result["raw"] = clean_raw
    return result


# Private wire context. A matching receipt, never the words alone, controls display.
HOME_HINT = "\n[Service: another thread also has this message. Answer only your part.]"
HOME_RESULT_HINT = "\n[Service: after your first answer, set RESULT to your finished work and run "
HOME_WAKE_HINT = "\n[Service: prepare your first final answer. "
HOME_RESULT_HINTS = (HOME_RESULT_HINT, "\n[Service: first set a wake to continue ", HOME_WAKE_HINT)


def has_home_hint(text):
    return HOME_HINT in text or any(prefix in text for prefix in HOME_RESULT_HINTS)
