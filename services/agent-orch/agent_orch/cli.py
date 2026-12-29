from __future__ import annotations

import argparse
import asyncio
import base64
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

from datetime import datetime, timedelta, timezone
from typing import Callable

SERVICES_ROOT = Path(__file__).resolve().parents[2]
if str(SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICES_ROOT))

from .send_boundary import ServiceCredentialUnavailable, SeatCredentialUnavailable, resolve_outbound_identity, seat_credential_source_present, defer_stream_token
from .config import load_config
from . import secret_cli, screen_cli, external_work_cli, prompt_protocol, question_card_cli, triage, work_lane_cli, work_project_cli
from . import role_baseline, schema
from .stream_id import discover_leader_stream_id_short, env_stream_id
from .wsclient import (
    assistant_once,
    asset_comment_resolve_once,
    asset_comments_list_once,
    asset_get_once,
    asset_review_once,
    asset_health_once,
    asset_list_once,
    asset_publish_once,
    dashboard_once,
    await_spawn_once,
    await_report_once,
    close_once,
    coordination_once,
    operator_coordination_once,
    capacity_retry_once,
    screen_lease_once,
    external_work_once,
    drain_sessions_once,
    fetch_snapshot,
    grant_token_once,
    heartbeat_ping_once,
    inbound_audit_once,
    inspect_stream_once,
    ledger_get_once,
    investigation_once,
    nexus_once,
    repo_once,
    notification_await_once,
    notification_create_once,
    notification_resolve_by_dedup_once,
    park_once,
    prompt_answer_once,
    prompt_disposition_once,
    voice_answer_once,
    prompt_ask_once,
    prompt_cancel_once,
    prompt_snooze_once,
    prompt_list_once,
    prompt_status_once,
    reconcile_status_once,
    restart_windows_once,
    reparent_once,
    assistant_lifecycle_once,
    consent_once,
    report_once,
    rename_once,
    role_get_once,
    role_set_once,
    schedule_once,
    send_cancel_once,
    send_receipt_once,
    send_once,
    set_visibility_once,
    spec_update_once,
    status_card_once,
    SPAWN_RPC_TIMEOUT_DEFAULT_S,
    spawn_once,
    spawn_cancel_once,
    spawn_capacity_once,
    spawn_status_once,
    spawn_freeze_once,
    spawn_catalog_get_once,
    tell_once,
    upload_blob_once,
    upload_video_once,
    send_image_once,
    upload_prompt_blob_once,
)

from . import model_routing_cli
from . import start_thread_cli

import _shared
from _shared.session_projection import public_session_reply as _public_session_reply
from _shared.report_payload_v1 import EXAMPLE_SUMMARY, SchemaError, validate as validate_report_payload
from _shared.asset_schema import (
    AssetBodyTooLarge,
    AssetValidationError,
    normalize_tags,
    validate_asset_payload,
)
from _shared.spawn_profiles import (
    HANDOFF_TUPLE_FIELDS,
    SpawnProfileError,
    resolve_handoff,
    resolve_fresh_spawn,
    resolve_spawn,
)


INITIAL_PROMPT_INLINE_CAP_BYTES = 16 * 1024
TELL_TTL_MIN_SECONDS = 1
TELL_TTL_MAX_SECONDS = 3600
# msg_id-mode `await` keeps the 30s default (a coordinated send/report is
# usually imminent). Stream-mode `await` (no --msg-id) is the fire-and-forget
# "spawn it, then await it" case where the worker runs for minutes, so a 30s
# default would time out almost every time — default much higher.
AWAIT_MSG_ID_MODE_DEFAULT_TIMEOUT = 30.0
AWAIT_STREAM_MODE_DEFAULT_TIMEOUT = 900.0
SPEC_ID_RE = re.compile(r"^[A-Za-z0-9_-]+__[A-Za-z0-9_-]+$")
SCHEDULE_MIN_DELAY_SECONDS = 60
SCHEDULE_MAX_DELAY_SECONDS = 365 * 24 * 60 * 60
SCHEDULE_STATES = (
    "pending",
    "retry_pending",
    "firing",
    "fired",
    "cancelled",
    "failed",
    "indeterminate",
    "expired",
)


def _report_payload_example(status: str) -> dict[str, object]:
    if status in {"done", "error", "aborted"}:
        payload: dict[str, object] = {
            "summary": EXAMPLE_SUMMARY,
            "findings": [
                {
                    "severity": "info",
                    "where": "services/agent-orch/agent_orch/cli.py:1",
                    "issue": "No blocking issues found.",
                    "suggested_fix": "n/a",
                }
            ],
            "next_action": "lead_merge",
        }
        if status in {"error", "aborted"}:
            payload["reason"] = "Unable to complete because the required prerequisite is unavailable."
        return payload
    return {"summary": "Work is still in progress."}


def _report_payload_shape(status: str) -> str:
    finding_shape = (
        "each findings[] object requires severity (blocking|major|minor|info), "
        "where (string), issue (string), and suggested_fix (string or null)"
    )
    if status in {"done", "error", "aborted"}:
        reason_requirement = (
            " and reason (non-empty string)" if status in {"error", "aborted"} else ""
        )
        return (
            f"ReportPayloadV1 for --status {status} requires summary (at least 20 characters "
            f"describing the result), findings (array), and next_action (at least 4 characters, "
            f'e.g. "none"){reason_requirement}; {finding_shape}. '
            + ('A done report with no findings sets "no_findings": true beside an empty findings list. '
               if status == "done" else "")
            + "Optional fields: details (string/object/array), extras (object)."
        )
    return (
        "ReportPayloadV1 for --status progress has no required payload fields. "
        "Optional fields: summary, findings, next_action, details, extras; "
        f"if findings is present, {finding_shape}."
    )


def _format_report_payload_validation_failure(exc: BaseException, status: str, *, msg_id: int | None = None) -> str:
    if isinstance(exc, SchemaError):
        detail = str(exc).strip()
        header = f"{exc.code}: {detail}" if detail and detail != exc.code else exc.code
        violations = exc.violations
    else:
        header = str(exc).strip() or "schema_error"
        violations = []

    lines = [header]
    if violations:
        lines.append("Violations:")
        for violation in violations:
            field = str(violation.get("field", "payload"))
            detail = str(violation.get("detail", "")).strip()
            lines.append(f"- {field}: {detail or violation.get('code', 'invalid')}")
    lines.append(_report_payload_shape(status))

    example = json.dumps(_report_payload_example(status), separators=(",", ":"))
    lines.append(
        f"Template --result for --status {status} "
        "(replace summary, findings and next_action with your real result):"
    )
    lines.append(example)
    lines.append("Template command (edit the --result before running):")
    msg_id_arg = str(msg_id) if msg_id is not None else "N"
    lines.append(f"agent-orch report --msg-id {msg_id_arg} --status {status} --result '{example}'")
    # Last, so `| tail -1` still shows what was wrong.
    lines.append(_rejected_line(violations, header))
    return "\n".join(lines)


def _rejected_line(violations: object, fallback: str) -> str:
    """One final line naming the first violation, for output read through a tail."""
    named = [
        v for v in (violations if isinstance(violations, list) else [])
        if isinstance(v, dict) and v.get("field")
    ]
    if not named:
        return f"REJECTED: {fallback}"
    first = named[0]
    detail = str(first.get("detail") or first.get("code") or "invalid").strip()
    more = f" (+{len(named) - 1} more)" if len(named) > 1 else ""
    return f"REJECTED: {first['field']}: {detail}{more}"


class AgentOrchArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse includes the rejected token/value in many errors. Account
        # arguments can contain host/account identifiers, paths or secrets, so
        # use a constant message once an account command has been resolved.
        if self.prog.endswith(" account") or getattr(self, "_account_parse_selected", False):
            sys.stderr.write(f"{self.prog}: invalid account command input\n")
            self.exit(2)
        # `secret show` likewise: a rejected field, path or name must never be echoed back.
        if self.prog.endswith(" secret show") or getattr(self, "_secret_show_parse_selected", False):
            sys.stderr.write(f"{self.prog}: invalid secret show input\n")
            self.exit(2)
        super().error(message)

    def parse_known_args(self, args: list[str] | None = None, namespace: argparse.Namespace | None = None):
        # A selected account subparser marks its root. This lets the root's
        # leftover-argument error use safe formatting without guessing from
        # token text or requiring a valid account action.
        if self.prog.endswith(" account"):
            root = getattr(self, "_account_root_parser", None)
            if root is not None:
                root._account_parse_selected = True
        if self.prog.endswith(" secret show"):
            root = getattr(self, "_secret_show_root_parser", None)
            if root is not None:
                root._secret_show_parse_selected = True
        return super().parse_known_args(args, namespace)

    def parse_args(self, args: list[str] | None = None, namespace: argparse.Namespace | None = None) -> argparse.Namespace:
        account_parser = secret_parser = None
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                account_parser = action.choices.get("account")
                secret_parser = action.choices.get("secret")
                break
        self._account_parse_selected = False
        self._secret_show_parse_selected = False
        if account_parser is not None:
            account_parser._account_root_parser = self
        for action in getattr(secret_parser, "_actions", ()):
            if isinstance(action, argparse._SubParsersAction) and "show" in action.choices:
                action.choices["show"]._secret_show_root_parser = self
        try:
            parsed = super().parse_args(args, namespace)
        finally:
            self._account_parse_selected = False
            self._secret_show_parse_selected = False
        if getattr(parsed, "command", None) == "report" and getattr(parsed, "terminate", False) and parsed.status == "progress":
            self.error("report: --terminate is incompatible with --status=progress")
        if getattr(parsed, "command", None) == "await":
            legacy_stream_id = getattr(parsed, "legacy_stream_id", None)
            legacy_msg_id = getattr(parsed, "legacy_msg_id", None)
            flag_stream_id = getattr(parsed, "from_stream_id", None)
            flag_msg_id = getattr(parsed, "flag_msg_id", None)
            legacy_used = legacy_stream_id is not None or legacy_msg_id is not None
            flag_used = flag_stream_id is not None or flag_msg_id is not None
            if legacy_used and flag_used:
                self.error("await: use either legacy positional <stream_id> <msg_id> or --from <stream_id> [--msg-id <N>]")
            if legacy_used:
                if legacy_stream_id is None or legacy_msg_id is None:
                    self.error("await: legacy positional form requires <stream_id> and <msg_id>")
                parsed.stream_id = legacy_stream_id
                parsed.msg_id = legacy_msg_id
            elif flag_used:
                if flag_stream_id is None:
                    # --msg-id without --from is meaningless (nothing to await on).
                    self.error("await: flag form requires --from <stream_id>")
                parsed.stream_id = flag_stream_id
                # --msg-id is optional: omit it for stream mode (wait on the
                # stream's terminal report for any msg_id, or on close).
                parsed.msg_id = flag_msg_id
            else:
                self.error("await: expected <stream_id> <msg_id> or --from <stream_id> [--msg-id <N>]")
            # Mode-aware default timeout: msg_id mode keeps 30s for back-compat;
            # stream mode defaults large because fire-and-forget workers run for
            # minutes. An explicit --timeout always wins.
            if getattr(parsed, "timeout", None) is None:
                parsed.timeout = (
                    AWAIT_MSG_ID_MODE_DEFAULT_TIMEOUT
                    if parsed.msg_id is not None
                    else AWAIT_STREAM_MODE_DEFAULT_TIMEOUT
                )
        return parsed


def _ttl_arg(value: str) -> int:
    try:
        ttl = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("ttl must be an integer") from exc
    if ttl < TELL_TTL_MIN_SECONDS or ttl > TELL_TTL_MAX_SECONDS:
        raise argparse.ArgumentTypeError("ttl must be between 1 and 3600")
    return ttl


def _thread_id_arg(value: str) -> str:
    if not re.fullmatch(r"thr-[0-9a-f]{32}", value):
        raise argparse.ArgumentTypeError("expected a thread ID (thr- and 32 lowercase hex digits)")
    return value


def _spec_id_arg(value: str) -> str:
    if "\x00" in value or value.count("__") != 1 or not SPEC_ID_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("spec_id must match <repo>__<topic> using only letters, digits, underscore, and dash")
    return value


def _step_done_arg(value: str) -> list[int]:
    raw_steps = value.split(",")
    if any(not item.strip() for item in raw_steps):
        raise argparse.ArgumentTypeError("step-done must be one or more positive integers separated by commas")
    try:
        steps = [int(item) for item in raw_steps]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("step-done must be one or more positive integers separated by commas") from exc
    if any(step < 1 for step in steps):
        raise argparse.ArgumentTypeError("step-done values must be positive integers")
    return steps


def _positive_int_arg(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return parsed


_STREAM_ID_RE = re.compile(r"^[^:\s]+:[^:\s]+$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")


def _classify_id_shape(value: str) -> str:
    if _STREAM_ID_RE.fullmatch(value):
        return "stream id"
    if value.startswith("spec_") or value.count("__") == 1:
        return "spec id"
    if value.startswith(("tell-", "send-")):
        return "tell id"
    if value.startswith(("report-", "late-report-")):
        return "report/request id"
    if value.startswith(("spawn-", "req-", "request-", "await-spawn-")):
        return "request id"
    if _UUID_RE.fullmatch(value):
        return "opaque UUID (commonly a report or tell id)"
    if ":" in value:
        return "malformed stream id"
    return "non-stream id"


def _require_stream_id(command: str, value: str) -> bool:
    shape = _classify_id_shape(value)
    if shape == "stream id":
        return True
    correction = "use the target's canonical <host>:<session> stream id"
    print(
        f"agent-orch {command}: validation failed: expected stream id, got {shape} {value!r}; {correction}",
        file=sys.stderr,
    )
    return False


# The only target alias: tell/send may address the same-named assistant
# composite's current binding (literal, case-sensitive). It stays raw on the wire; the daemon
# resolves the then-current binding per attempt (see README, Peer messaging).
# It is the primary assistant's name, which daemon and CLI read from the same env.
ASSISTANT_ALIAS = os.environ.get("PENTACLE_ASSISTANT_PRIMARY_NAME", "").strip() or "assistant"


class _PromptOptionAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | list[str] | None,
        option_string: str | None = None,
    ) -> None:
        raw = values[0] if isinstance(values, list) else values
        kind = "json" if option_string == "--option-json" else "legacy"
        ordered = list(getattr(namespace, self.dest, None) or [])
        ordered.append((kind, str(raw or "")))
        setattr(namespace, self.dest, ordered)


def start(args: argparse.Namespace) -> int:
    print("agent-orch no longer requires a local wrapper; verbs connect direct to chat_streamd.")
    return 0


def stop(args: argparse.Namespace) -> int:
    print("agent-orch no longer runs a local wrapper; there is nothing to stop.")
    return 0


def _print_response(response: dict[str, object]) -> None:
    print(json.dumps(response, separators=(",", ":")))
    if response.get("error") == "daemon_died":
        print(str(response.get("recovery")), file=sys.stderr)



def _print_spawn_reply(response: dict[str, object]) -> None:
    """Print the answer as one JSON line; repeat its warnings on stderr for a reader."""
    _print_response(_public_session_reply(response))
    for warning in response.get("warnings") or []:
        print(f"agent-orch spawn: warning: {warning}", file=sys.stderr)


def _spawn_ack_schemas() -> dict[str, object]:
    return {
        "inbox_v1": {
            "required_fields": list(schema.REQUIRED_INBOX_FIELDS),
        },
    }


def _compose_role_baseline_prompt(baseline_content: str, prompt: str | None) -> str:
    """Put the resolved role contract ahead of the caller's first prompt.

    Preserve these bytes for the daemon, which stamps parent provenance before
    selecting an inline, staged-pointer, or native-argv delivery wire.
    """
    if prompt is None:
        return baseline_content
    separator = "\n" if baseline_content.endswith(("\n", "\r")) else "\n\n"
    return f"{baseline_content}{separator}{prompt}"


def _initial_prompt_payload(
    args: argparse.Namespace,
    config,
    *,
    baseline_content: str | None = None,
    known_blob_sha: str | None = None,
) -> tuple[dict[str, object], int]:
    text = getattr(args, "initial_prompt", None)
    if text is None and getattr(args, "initial_prompt_file", None) is not None:
        path = Path(args.initial_prompt_file).expanduser()
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise FileNotFoundError(f"initial_prompt_file_unreadable: {path}") from exc
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("prompt_blob_invalid_utf8") from exc
    if text is None and baseline_content is None:
        return {}, 0
    metadata: dict[str, object] = {}
    if baseline_content is not None:
        supplied_length = len(text or "")
        text = _compose_role_baseline_prompt(baseline_content, text)
        # This composer knows exactly where the injected contract ends. The
        # daemon uses this offset only to select display data for new packets.
        metadata["initial_prompt_baseline_end"] = len(text) - supplied_length
    data = text.encode("utf-8")
    if len(data) <= INITIAL_PROMPT_INLINE_CAP_BYTES:
        return {"initial_prompt": text, **metadata}, len(data)
    if known_blob_sha and hashlib.sha256(data).hexdigest() == known_blob_sha:
        return {"initial_prompt_blob_sha": known_blob_sha, **metadata}, len(data)
    upload = asyncio.run(upload_prompt_blob_once(config, data, timeout=float(getattr(args, "timeout", None) or 30.0)))
    if upload.get("type") != "upload_prompt_blob.ok":
        raise RuntimeError(str(upload.get("error_code") or upload.get("type") or "upload_prompt_blob_failed"))
    return {"initial_prompt_blob_sha": upload.get("prompt_blob_sha"), **metadata}, len(data)


def _capture_initial_prompt(
    args: argparse.Namespace,
    config,
    *,
    baseline_content: str | None = None,
    known_blob_sha: str | None = None,
) -> tuple[dict[str, object] | None, int]:
    """Capture a prompt and render the established CLI failure envelope."""
    try:
        if baseline_content is None and known_blob_sha is None:
            payload, _size = _initial_prompt_payload(args, config)
        else:
            prompt_options = {"baseline_content": baseline_content}
            if known_blob_sha is not None:
                prompt_options["known_blob_sha"] = known_blob_sha
            payload, _size = _initial_prompt_payload(args, config, **prompt_options)
        return payload, 0
    except FileNotFoundError as exc:
        code = "initial_prompt_file_not_found"
        exit_code = 2
        prefix = "validation failed"
        detail = str(exc)
    except ValueError as exc:
        code = "initial_prompt_invalid"
        exit_code = 2
        prefix = "validation failed"
        detail = str(exc)
    except RuntimeError as exc:
        code = "initial_prompt_upload_failed"
        exit_code = 5
        prefix = "upload failed"
        detail = str(exc)
    _print_response({
        "type": "spawn.error",
        "ok": False,
        "error_code": code,
        "error": code,
        "no_spawn_attempted": True,
    })
    print(f"agent-orch spawn: {prefix}: {detail}", file=sys.stderr)
    return None, exit_code


def _fresh_schedule_validation_error(code: str, detail: str) -> int:
    _print_response({
        "type": "schedule.insert.error",
        "ok": False,
        "error_code": code,
        "error": detail,
        "no_spawn_attempted": True,
    })
    print(f"agent-orch spawn: validation failed: {code}: {detail}", file=sys.stderr)
    return 2


def _parse_iso8601_with_offset(value: str) -> datetime:
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("--at must be an ISO 8601 timestamp with an explicit offset") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("--at must include an explicit UTC offset")
    return parsed.astimezone(timezone.utc)


def _parse_delay_duration(value: str) -> timedelta:
    raw = value.strip().lower()
    if re.fullmatch(r"\d+", raw):
        return timedelta(seconds=int(raw))
    pattern = re.compile(r"(\d+)([hms])")
    pos = 0
    seconds = 0
    for match in pattern.finditer(raw):
        if match.start() != pos:
            raise ValueError("--delay must be Go-style duration like 3h, 45m, 2h30m, or integer seconds")
        amount = int(match.group(1))
        unit = match.group(2)
        seconds += amount * {"h": 3600, "m": 60, "s": 1}[unit]
        pos = match.end()
    if pos != len(raw) or seconds <= 0:
        raise ValueError("--delay must be Go-style duration like 3h, 45m, 2h30m, or integer seconds")
    return timedelta(seconds=seconds)


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_schedule_fire_time(args: argparse.Namespace, *, now: datetime | None = None) -> str:
    at = getattr(args, "at", None)
    delay = getattr(args, "delay", None)
    if at and delay:
        raise ValueError("--at and --delay are mutually exclusive")
    if not at and not delay:
        raise ValueError("internal error: no schedule time supplied")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if at:
        fires_at = _parse_iso8601_with_offset(str(at))
    else:
        fires_at = current + _parse_delay_duration(str(delay))
    min_bound = current + timedelta(seconds=SCHEDULE_MIN_DELAY_SECONDS)
    max_bound = current + timedelta(seconds=SCHEDULE_MAX_DELAY_SECONDS)
    if fires_at <= min_bound and not getattr(args, "allow_past_time", False):
        raise ValueError(
            f"--at/--delay must resolve after now + {SCHEDULE_MIN_DELAY_SECONDS}s "
            f"({ _utc_iso(min_bound) }); use --allow-past-time to override"
        )
    if fires_at > max_bound and not getattr(args, "allow_far_future", False):
        raise ValueError(
            f"--at/--delay must resolve on or before now + 365d "
            f"({ _utc_iso(max_bound) }); use --allow-far-future to override"
        )
    return _utc_iso(fires_at)


def _prompt_preview(row: dict[str, object], limit: int = 60) -> str:
    preview = str(row.get("prompt_preview") or "")
    if not preview and row.get("initial_prompt_inline"):
        raw = row.get("initial_prompt_inline")
        if isinstance(raw, str):
            preview = raw
    preview = " ".join(preview.split())
    if len(preview) <= limit:
        return preview
    return preview[: max(0, limit - 3)] + "..."


def _print_schedule_table(rows: list[dict[str, object]]) -> None:
    print("schedule_id                            state              fires_at_utc               target_host  provider  prompt")
    for row in rows:
        sid = str(row.get("schedule_id") or "")
        print(
            f"{sid:<38} "
            f"{str(row.get('state') or ''):<18} "
            f"{str(row.get('fires_at_utc') or ''):<26} "
            f"{str(row.get('target_host') or ''):<12} "
            f"{str(row.get('provider') or ''):<9} "
            f"{_prompt_preview(row)}"
        )


_RECEIPT_PHASES_BY_VERB: dict[str, tuple[str, tuple[str, ...]]] = {
    "schedule.insert": ("schedule", ("row_committed",)),
    "schedule.cancel": ("schedule", ("terminal",)),
    "schedule.reschedule": ("schedule", ("row_committed",)),
    "schedule.run": ("schedule", ("spawn_delivered", "terminal")),
    "schedule.recurring.create": ("schedule", ("row_committed",)),
}


def _receipt_recovery_for_payload(payload: dict[str, object]) -> dict[str, object] | None:
    contract = _RECEIPT_PHASES_BY_VERB.get(str(payload.get("type") or ""))
    request_id = payload.get("request_id")
    if contract is None or not isinstance(request_id, str) or not request_id:
        return None
    surface, phases = contract
    return {
        "surface": surface,
        "operation_request_id": request_id,
        "measured_receipt_phases": list(phases),
        "receipt_commands": [
            f"agent-orch {surface} receipt {request_id} --phase {phase}"
            for phase in phases
        ],
    }


def _receipt_recovery_guidance(recovery: dict[str, object] | None) -> str | None:
    if recovery is None:
        return None
    phases = ",".join(str(value) for value in recovery["measured_receipt_phases"])
    commands = "; ".join(str(value) for value in recovery["receipt_commands"])
    return (
        f"recovery_surface={recovery['surface']} "
        f"operation_request_id={recovery['operation_request_id']} "
        f"measured_receipt_phases={phases}; recover with {commands}"
    )


def _direct_rpc_transport_error(
    prefix: str, request_id: str | None, exc: BaseException, *,
    recovery: dict[str, object] | None = None,
) -> tuple[dict[str, object], int, str]:
    if isinstance(exc, ServiceCredentialUnavailable):
        raise exc
    if isinstance(exc, TimeoutError):
        response: dict[str, object] = {
            "type": f"{prefix}.error",
            "request_id": request_id,
            "error_code": "timeout",
            "error": "timeout",
            "raw_error": str(exc),
        }
        if recovery is not None:
            response["recovery"] = recovery
        guidance = _receipt_recovery_guidance(recovery)
        return (
            response,
            67,
            f"timeout waiting for {prefix} response" + (f"; {guidance}" if guidance else ""),
        )
    if isinstance(exc, PermissionError):
        return (
            {
                "type": f"{prefix}.error",
                "request_id": request_id,
                "error_code": "auth_failed",
                "error": "auth_failed",
                "raw_error": str(exc),
            },
            66,
            f"auth failed: {exc}",
        )
    if isinstance(exc, OSError):
        return (
            {
                "type": f"{prefix}.error",
                "request_id": request_id,
                "error_code": "daemon_unreachable",
                "error": "daemon_unreachable",
                "raw_error": str(exc),
            },
            64,
            f"chat_streamd unreachable: {exc}",
        )
    response = {
        "type": f"{prefix}.error" if prefix == "spawn" else f"{prefix}.indeterminate",
        "request_id": request_id,
        "error_code": "connection_dropped",
        "error": "connection_dropped",
        "message": str(exc),
        "raw_error": str(exc),
    }
    if recovery is not None:
        response["recovery"] = recovery
    guidance = _receipt_recovery_guidance(recovery)
    return (
        response,
        65,
        f"connection dropped after request may have been sent: {exc}"
        + (f"; {guidance}" if guidance else ""),
    )


def _schedule_ok(response: dict[str, object]) -> bool:
    return response.get("ok") is True or str(response.get("type") or "").startswith("schedule.") and str(response.get("type") or "").endswith(".ok")


def _run_schedule_once(payload: dict[str, object], timeout: float) -> tuple[dict[str, object], int | None, str | None]:
    try:
        return asyncio.run(schedule_once(load_config(), payload, timeout=timeout)), None, None
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error(
            "schedule",
            payload.get("request_id") if isinstance(payload.get("request_id"), str) else None,
            exc,
            recovery=_receipt_recovery_for_payload(payload),
        )
        return response, exit_code, message


def _schedule_actor_payload(
    args: argparse.Namespace, payload: dict[str, object], *, mutation: bool = False,
) -> dict[str, object]:
    actor = getattr(args, "from_stream_id", None)
    if not actor and hasattr(args, "from_stream_id"):
        try:
            actor = discover_leader_stream_id_short(load_config())
        except ServiceCredentialUnavailable:
            raise
        except Exception:
            actor = None
    if actor:
        payload["from_stream_id"] = actor
    if mutation:
        payload["request_id"] = getattr(args, "request_id", None) or str(uuid.uuid4())
    return payload


def schedule_list(args: argparse.Namespace) -> int:
    payload = _schedule_actor_payload(args, {"type": "schedule.list"})
    if getattr(args, "state", None):
        payload["state"] = args.state
    response, transport_exit, transport_message = _run_schedule_once(payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0))
    if getattr(args, "json", False):
        _print_response(response)
    else:
        if _schedule_ok(response):
            rows = response.get("schedules") if isinstance(response.get("schedules"), list) else []
            _print_schedule_table([row for row in rows if isinstance(row, dict)])
        else:
            _print_response(response)
    if transport_exit is not None:
        print(f"agent-orch schedule list: {transport_message}", file=sys.stderr)
        return transport_exit
    return 0 if _schedule_ok(response) else 1


def schedule_get(args: argparse.Namespace) -> int:
    payload = _schedule_actor_payload(args, {"type": "schedule.get", "schedule_id": args.schedule_id})
    response, transport_exit, transport_message = _run_schedule_once(payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0))
    if getattr(args, "json", False) or not _schedule_ok(response):
        _print_response(response)
    else:
        row = response.get("schedule") if isinstance(response.get("schedule"), dict) else {}
        _print_schedule_table([row])
        prompt_b64 = row.get("initial_prompt_b64")
        if isinstance(prompt_b64, str) and prompt_b64:
            try:
                prompt = base64.b64decode(prompt_b64).decode("utf-8")
            except ServiceCredentialUnavailable:
                raise
            except Exception:
                prompt = "<prompt decode failed>"
            print()
            print(prompt)
    if transport_exit is not None:
        print(f"agent-orch schedule get: {transport_message}", file=sys.stderr)
        return transport_exit
    return 0 if _schedule_ok(response) else 1


def schedule_cancel(args: argparse.Namespace) -> int:
    payload = _schedule_actor_payload(
        args, {"type": "schedule.cancel", "schedule_id": args.schedule_id}, mutation=True,
    )
    response, transport_exit, transport_message = _run_schedule_once(payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0))
    _print_response(response)
    if transport_exit is not None:
        print(f"agent-orch schedule cancel: {transport_message}", file=sys.stderr)
        return transport_exit
    return 0 if _schedule_ok(response) else 1


def schedule_reschedule(args: argparse.Namespace) -> int:
    try:
        fires_at_utc = _resolve_schedule_fire_time(args)
    except ValueError as exc:
        print(f"agent-orch schedule reschedule: validation failed: {exc}", file=sys.stderr)
        return 2
    payload = _schedule_actor_payload(args, {
        "type": "schedule.reschedule",
        "schedule_id": args.schedule_id,
        "fires_at_utc": fires_at_utc,
        **start_thread_cli.fields(args),
    }, mutation=True)
    response, transport_exit, transport_message = _run_schedule_once(payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0))
    _print_response(response)
    if transport_exit is not None:
        print(f"agent-orch schedule reschedule: {transport_message}", file=sys.stderr)
        return transport_exit
    return 0 if _schedule_ok(response) else 1


def schedule_run(args: argparse.Namespace) -> int:
    payload = _schedule_actor_payload(
        args, {"type": "schedule.run", "schedule_id": args.schedule_id}, mutation=True,
    )
    response, transport_exit, transport_message = _run_schedule_once(payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0))
    _print_response(response)
    if transport_exit is not None:
        print(f"agent-orch schedule run: {transport_message}", file=sys.stderr)
        return transport_exit
    return 0 if _schedule_ok(response) else 1


def schedule_receipt(args: argparse.Namespace) -> int:
    payload = _schedule_actor_payload(args, {
        "type": "schedule.receipt",
        "operation_request_id": args.operation_request_id,
        "phase": args.phase,
    })
    response, transport_exit, transport_message = _run_schedule_once(
        payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0),
    )
    _print_response(response)
    if transport_exit is not None:
        print(f"agent-orch schedule receipt: {transport_message}", file=sys.stderr)
        return transport_exit
    return 0 if _schedule_ok(response) else 1


def _recurring_call(
    args: argparse.Namespace, payload: dict[str, object], label: str, *, mutation: bool,
    render: Callable[[dict[str, object]], None] = _print_response,
) -> int:
    """One recurring RPC; ``render`` prints a successful response (errors print as JSON)."""
    payload = _schedule_actor_payload(args, payload, mutation=mutation)
    response, transport_exit, transport_message = _run_schedule_once(
        payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0),
    )
    ok = transport_exit is None and _schedule_ok(response)
    (render if ok else _print_response)(response)
    if transport_exit is not None:
        print(f"agent-orch schedule recurring {label}: {transport_message}", file=sys.stderr)
        return transport_exit
    return 0 if ok else 1


def _print_recurring_table(rows: list[dict[str, object]]) -> None:
    print("recurring_id                          name                  recurrence                                state   next_fire_local            next_fire_utc               last_result          missed")
    for row in rows:
        review = row.get("loop_run") or {}
        last = str(review.get("state") or row.get("last_result") or "-")
        reason = review.get("reason") if review else row.get("last_result_reason")
        if not review and last == "fired" and row.get("last_schedule_state") == "failed":
            last, reason = "failed", row.get("last_schedule_reason")
        if reason:
            last += f":{reason}"
        print(
            f"{str(row.get('recurring_id') or ''):<37} "
            f"{str(row.get('name') or '')[:21]:<21} "
            f"{str(row.get('recurrence_text') or ''):<41} "
            f"{str(row.get('state') or ''):<7} "
            f"{str(row.get('next_fire_local') or ''):<26} "
            f"{str(row.get('next_fire_at_utc') or ''):<27} "
            f"{last:<20} "
            f"{row.get('missed_count', 0)}"
        )


def _recurring_schedule_fields(args: argparse.Namespace) -> dict[str, object]:
    return {
        key: getattr(args, key) for key in ("name", "every", "at_time", "tz", "days")
        if getattr(args, key, None) is not None
    }


_NO_CONNECTORS_SCHEDULE = ("a seat without account tools cannot be started by a schedule or a recurring rule; "
                           "nothing was sent. Start it now with `agent-orch spawn --no-connectors`")


def schedule_recurring_add(args: argparse.Namespace) -> int:
    from _shared.spawn_objective import resolve_objective
    if getattr(args, "no_connectors", False):
        print(f"agent-orch schedule recurring add: {_NO_CONNECTORS_SCHEDULE}", file=sys.stderr)
        return 2
    try:
        routing = model_routing_cli.intent(args)
    except ValueError as exc:
        print(f"agent-orch schedule recurring add: {exc}", file=sys.stderr)
        return 2
    config = load_config()
    host = args.host or config.host_id
    parent = args.parent or "assistant"
    lineage = None if parent == "none" else parent
    _, _, objective_error_code = resolve_objective(
        args.objective, objective_supported=True, parent_stream_id=lineage,
    )
    if objective_error_code:
        print(f"agent-orch schedule recurring add: {objective_error_code}", file=sys.stderr)
        return 2
    if args.every == "weekly" and not args.days:
        print("agent-orch schedule recurring add: validation failed: weekly requires --days", file=sys.stderr)
        return 2
    if routing is not None:
        if getattr(args, "dry_run", False):
            return model_routing_cli.preview_intent(config, args, routing, host=host)
        spawn_fields = {"routing": routing}
    else:
        if not args.provider:
            print("agent-orch schedule recurring add: --provider is required without --complexity", file=sys.stderr)
            return 2
        try:
            resolved_spawn = resolve_fresh_spawn(provider=args.provider, model=args.model, effort=args.effort, host=host)
        except SpawnProfileError as exc:
            print(f"agent-orch schedule recurring add: validation failed: {exc.code}: {exc}", file=sys.stderr)
            return 2
        if args.model is None:
            print(
                "agent-orch schedule recurring add: WARNING: no --model given; using the "
                f"{resolved_spawn['provider']} default {resolved_spawn['model']}/{resolved_spawn['effort']}.",
                file=sys.stderr,
            )
        spawn_fields = {
            **resolved_spawn,
            "requested_provider": args.provider, "requested_model": args.model, "requested_effort": args.effort,
        }
    prompt_payload, prompt_exit = _capture_initial_prompt(args, config)
    if prompt_payload is None:
        return prompt_exit
    if "initial_prompt" not in prompt_payload:
        print("agent-orch schedule recurring add: validation failed: --initial-prompt or --initial-prompt-file is required (inline, within the prompt cap)", file=sys.stderr)
        return 2
    visibility = args.visibility
    payload: dict[str, object] = {
        "type": "schedule.recurring.create",
        "objective": args.objective, "objective_supported": True,
        "target_host": host,
        "role": args.role, "phase": args.phase, "visibility": visibility, "parent": parent,
        **spawn_fields,
        **_qa_request_fields(args),
        **_recurring_schedule_fields(args),
        **start_thread_cli.fields(args),
        **prompt_payload,
    }
    self_close = _resolve_self_close_on_completion(args, visibility=visibility, parent=lineage, handoff=False)
    if getattr(args, "account", None) is not None:
        payload["account"] = args.account
    if self_close is not None:
        payload["self_close_on_completion"] = self_close
    spec_ids = list(args.spec_id or [])
    payload["spec_id"] = spec_ids[0]
    if len(spec_ids) > 1:
        payload["spec_ids"] = spec_ids
    return _recurring_call(args, payload, "add", mutation=True)


def schedule_recurring_list(args: argparse.Namespace) -> int:
    def render(response: dict[str, object]) -> None:
        if getattr(args, "json", False):
            _print_response(response)
            return
        rows = response.get("recurring") if isinstance(response.get("recurring"), list) else []
        _print_recurring_table([row for row in rows if isinstance(row, dict)])

    return _recurring_call(args, {"type": "schedule.recurring.list"}, "list", mutation=False, render=render)


def schedule_recurring_review(args: argparse.Namespace) -> int:
    try:
        data = json.loads(args.data)
        if not isinstance(data, dict):
            raise ValueError("expected an object")
    except ValueError as exc:
        print(f"Invalid review data: {exc}", file=sys.stderr)
        return 2
    return _recurring_call(args, {
        "type": "schedule.recurring.review", "recurring_id": args.recurring_id,
        "action": args.action, "data": data,
    }, "review", mutation=args.action not in ("history", "findings"))


def schedule_recurring_get(args: argparse.Namespace) -> int:
    def render(response: dict[str, object]) -> None:
        row = response.get("recurring") if isinstance(response.get("recurring"), dict) else {}
        prompt_b64 = row.pop("initial_prompt_b64", None)
        _print_response(response)
        if isinstance(prompt_b64, str) and prompt_b64 and not getattr(args, "json", False):
            try:
                prompt = base64.b64decode(prompt_b64).decode("utf-8")
            except ServiceCredentialUnavailable:
                raise
            except Exception:
                prompt = "<prompt decode failed>"
            print()
            print(prompt)

    return _recurring_call(
        args, {"type": "schedule.recurring.get", "recurring_id": args.recurring_id}, "get",
        mutation=False, render=render,
    )


def schedule_recurring_set(args: argparse.Namespace) -> int:
    try:
        routing = model_routing_cli.intent(args)
    except ValueError as exc:
        print(f"agent-orch schedule recurring set: {exc}", file=sys.stderr)
        return 2
    if routing is not None and getattr(args, "dry_run", False):
        config = load_config()
        return model_routing_cli.preview_intent(config, args, routing, host=args.host or config.host_id)
    payload: dict[str, object] = {
        "type": "schedule.recurring.update", "recurring_id": args.recurring_id,
        **_qa_request_fields(args),
        **_recurring_schedule_fields(args),
        **start_thread_cli.fields(args),
    }
    for attr, key in (
        ("host", "target_host"),
        ("role", "role"), ("phase", "phase"), ("visibility", "visibility"), ("parent", "parent"),
        ("objective", "objective"),
        ("account", "account"), ("reason", "reason"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            payload[key] = value
    if routing is not None:
        payload["routing"] = routing
    else:
        for key in ("provider", "model", "effort"):
            value = getattr(args, key, None)
            if value is not None:
                payload[key] = value
    spec_ids = list(args.spec_id or [])
    if spec_ids:
        payload["spec_ids"] = spec_ids
    if args.initial_prompt is not None or args.initial_prompt_file is not None:
        prompt_payload, prompt_exit = _capture_initial_prompt(args, load_config())
        if prompt_payload is None:
            return prompt_exit
        payload.update(prompt_payload)
    return _recurring_call(args, payload, "set", mutation=True)


def _schedule_recurring_simple(verb: str, label: str):
    def command(args: argparse.Namespace) -> int:
        payload: dict[str, object] = {"type": f"schedule.recurring.{verb}", "recurring_id": args.recurring_id}
        if getattr(args, "reason", None) is not None:
            payload["reason"] = args.reason
        return _recurring_call(args, payload, label, mutation=True)
    return command


schedule_recurring_pause = _schedule_recurring_simple("pause", "pause")
schedule_recurring_resume = _schedule_recurring_simple("resume", "resume")
schedule_recurring_run = _schedule_recurring_simple("run", "run")
schedule_recurring_rm = _schedule_recurring_simple("delete", "rm")


def _handoff_request_path(config, source_stream_id: str, *, routed: bool = False) -> Path:
    digest = hashlib.sha256(source_stream_id.encode("utf-8")).hexdigest()[:32]
    filename = f"routed-{digest}.json" if routed else f"{digest}.json"
    return Path(config.runtime_dir).expanduser() / "handoff-requests" / filename


# Invocation fields that never change what a handoff asks for.
_HANDOFF_INTENT_VOLATILE = frozenset({"request_id", "idempotency_key", "timeout"})


def _handoff_intent(args: argparse.Namespace) -> str:
    """Digest of what this invocation asks for, read before any fleet call."""
    fields = {k: v for k, v in sorted(vars(args).items())
              if k not in _HANDOFF_INTENT_VOLATILE and not callable(v)}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _store_handoff_request(config, source_stream_id: str, payload: dict[str, object],
                           intent: str | None = None) -> None:
    """Keep the exact outbound handoff so a retired source can replay its receipt.

    Written before the RPC with owner-only permissions; it holds no credential.
    """
    stored = {k: v for k, v in payload.items() if k != "request_id"}
    entry: dict[str, object] = {"source_stream_id": source_stream_id, "payload": stored}
    if intent is not None:
        entry["intent"] = intent
    _write_handoff_entry(config, source_stream_id, entry)


def _write_handoff_entry(config, source_stream_id: str, entry: dict[str, object]) -> None:
    path = _handoff_request_path(config, source_stream_id, routed="routing" in entry["payload"])
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent, prefix="handoff-") as staging:
            tmp = Path(staging) / "request.json"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(entry, handle)
            os.replace(tmp, path)
    except OSError as exc:
        print(f"agent-orch spawn: handoff request not cached: {exc}", file=sys.stderr)


def _stored_handoff_entry(config, source_stream_id: str, *, routed: bool = False) -> dict[str, object] | None:
    try:
        data = json.loads(_handoff_request_path(config, source_stream_id, routed=routed).read_text())
    except (OSError, ValueError):
        return None
    payload = data.get("payload") if isinstance(data, dict) else None
    if (not isinstance(payload, dict) or data.get("source_stream_id") != source_stream_id
            or payload.get("handoff_from_stream_id") != source_stream_id
            or not isinstance(payload.get("idempotency_key"), str)):
        return None
    return data


def _stored_handoff_request(config, source_stream_id: str, explicit_key: str | None,
                            *, routed: bool = False) -> dict[str, object] | None:
    entry = _stored_handoff_entry(config, source_stream_id, routed=routed)
    payload = entry["payload"] if entry else None
    if payload is None or (explicit_key and payload.get("idempotency_key") != explicit_key):
        return None
    return payload


# Handoff refusals that leave this seat open for the release owner.
_HANDOFF_ESCALATION_REFUSALS = frozenset({"handoff_replacement_unproved", "idempotency_key_conflict"})


def _handoff_source_row(config, stream_id: str, *, timeout: float) -> dict[str, object]:
    snapshot = fetch_snapshot(config, timeout=timeout)
    for row in snapshot.get("sessions") or []:
        if isinstance(row, dict) and row.get("stream_id") == stream_id:
            return row
    raise SpawnProfileError(
        "handoff_source_not_found",
        f"retiring stream row not found: {stream_id}",
    )


def _decorate_role_baseline_ack(
    response: dict[str, object],
    *,
    role: str | None,
    role_source: str | None,
    loaded_baseline: dict[str, str] | None,
) -> None:
    if role is None:
        return
    response["role_baseline"] = loaded_baseline
    if role_source is not None:
        response["role_source"] = role_source
    if loaded_baseline is None:
        print(
            f"agent-orch spawn: role_baseline missing for role '{role}'; "
            "continuing without baseline",
            file=sys.stderr,
        )


def _resolve_self_close_on_completion(
    args: argparse.Namespace, *, visibility: str | None, parent: Any, handoff: bool
) -> bool | None:
    """Resolve the durable `self_close_on_completion` bit for a spawn payload.

    Hidden seats (`--visibility hidden`) with a real parent self-close by
    default so a worker that finishes without an explicit `close`/`report
    --terminate` is still reaped by the daemon; the caller opts out with
    `--no-self-close-on-completion`. Visible/nested seats stay default-off. An
    explicit flag is honoured only with parent-or-handoff lineage (the flag is
    meaningless without it — the daemon rejects a leaderless flag). Returns
    None only when no explicit bit is needed on the wire (default-off)."""
    scoc = getattr(args, "self_close_on_completion", None)
    # A blank/whitespace `--parent` is NOT lineage: the daemon strips it, so the
    # flag would land on a leaderless payload and wrongly win the top-level
    # refusal. Treat it like an absent parent everywhere below.
    has_parent = bool(parent.strip()) if isinstance(parent, str) else parent is not None
    if scoc is True:
        return True if (has_parent or handoff) else None
    if scoc is False:
        # Explicit opt-out must travel as a value. Omitting it lets a later
        # hidden-seat default re-assert self-close during spawn admission.
        return False if (has_parent or handoff) else None
    # Implicit default: a hidden seat with a real parent self-closes so a worker
    # that finishes without an explicit close is still reaped by the daemon.
    return True if (visibility == "hidden" and has_parent) else None


def _derive_default_idempotency_key(
    payload: dict[str, object],
    initial_prompt_payload: dict[str, object] | None,
) -> str:
    """Deterministic key for a spawn with no explicit --idempotency-key or
    --request-id: sha256 of the logical spawn inputs (parent, host, provider,
    model, effort, role, spec_ids, brief), truncated to 32 hex chars.

    Stable across a cross-process retry of the SAME logical spawn so the daemon
    dedups it. `initial_prompt_payload` carries the brief as inline text or a
    content-addressed blob sha -- both deterministic for a given brief -- so the
    brief participates in the key without re-reading the file.
    """
    if "routing" in payload:
        # Routing depends on the full intent, QA attestation and destination.
        # Keep all stable inputs for routed launches and leave old keys stable.
        canonical = {key: value for key, value in payload.items() if key != "request_id"}
        return hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:32]
    spec_ids = payload.get("spec_ids") or (
        [payload["spec_id"]] if payload.get("spec_id") else []
    )
    canonical = {
        "parent_stream_id": payload.get("parent_stream_id", ""),
        "host": payload.get("host", ""),
        "provider": payload.get("provider", ""),
        "model": payload.get("model", ""),
        "effort": payload.get("effort", ""),
        "role": payload.get("role", ""),
        "spec_ids": sorted(str(s) for s in spec_ids),
        "brief": initial_prompt_payload or {},
        "objective": payload.get("objective"),
        "lane_id": payload.get("lane_id"),
        "provision_only": payload.get("provision_only", False),
    }
    if payload.get("no_connectors"):
        canonical["no_connectors"] = True
    if payload.get("handoff_from_stream_id"):
        # Two seats sending the same handoff must not share a key.
        canonical["handoff_from_stream_id"] = payload["handoff_from_stream_id"]
    if payload.get("provider") == "codex" and payload.get("resume_session_id"):
        canonical["resume_session_id"] = payload["resume_session_id"]
        canonical["account"] = payload.get("account")
        if "requested_model" in payload:
            canonical["requested_model"] = payload["requested_model"]
            canonical["requested_effort"] = payload.get("requested_effort")
    if payload.get("provider") == "cursor" and payload.get("resume_session_id"):
        # Two different resumes never share a key; a retry of one does.
        canonical["resume_session_id"] = payload["resume_session_id"]
        canonical["requested_model"] = payload.get("requested_model")
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    return digest[:32]


def spawn(args: argparse.Namespace) -> int:
    """Spawn directly through chat_streamd."""
    from _shared.spawn_objective import resolve_objective
    try:
        routing = model_routing_cli.intent(args)
    except ValueError as exc:
        print(f"agent-orch spawn: validation failed: {exc}", file=sys.stderr)
        return 2
    # The daemon derives an omitted objective from the brief.
    objective = getattr(args, "objective", None)
    config = load_config()
    host = args.host or config.host_id
    handoff = bool(getattr(args, "handoff", False))
    top_level = bool(getattr(args, "top_level", False))
    scheduled = bool(getattr(args, "at", None) or getattr(args, "delay", None))
    if scheduled and getattr(args, "no_connectors", False):
        return _fresh_schedule_validation_error("no_connectors_schedule_unsupported", _NO_CONNECTORS_SCHEDULE)
    decision = getattr(args, "wip_override", None)
    if decision is not None and (scheduled or handoff or not decision.strip()):
        print("--wip-override requires an immediate lead spawn and a reason", file=sys.stderr)
        return 2
    if scheduled and (getattr(args,"pool_override_reason",None) or getattr(args,"pool_authority_ref",None)):
        print("agent-orch spawn: one-spawn pool overrides require an immediate spawn",file=sys.stderr)
        return 2
    if getattr(args, "at", None) and getattr(args, "delay", None):
        print("agent-orch spawn: validation failed: --at and --delay are mutually exclusive", file=sys.stderr)
        return 2
    if blank := _blank_question_guard_flags(args):
        print(f"agent-orch spawn: validation failed: question_guard_invalid: {blank} is missing or empty; "
              "a guarded start needs a real --question-id and non-empty guard terms", file=sys.stderr)
        return 2
    if scheduled and (getattr(args, "provision_only", False) or getattr(args, "lane_id", None)):
        return _fresh_schedule_validation_error("lane_provisioning_not_schedulable",
                                                "--provision-only and --lane-id require an immediate spawn")
    cwd = getattr(args, "cwd", None)
    if cwd is not None:
        if not isinstance(cwd, str) or not cwd:
            print("agent-orch spawn: validation failed: --cwd must be an absolute path", file=sys.stderr)
            return 2
        if not os.path.isabs(cwd):
            print("agent-orch spawn: validation failed: --cwd must be an absolute path", file=sys.stderr)
            return 2
        if scheduled:
            print(
                "agent-orch spawn: validation failed: --cwd cannot be combined with --at or --delay",
                file=sys.stderr,
            )
            return 2
    if scheduled and not handoff:
        if getattr(args, "resume", None) is not None:
            return _fresh_schedule_validation_error(
                "resume_not_schedulable", "--resume cannot be scheduled",
            )
        if getattr(args, "confirm_model_change", False):
            return _fresh_schedule_validation_error(
                "handoff_only_flag", "--confirm-model-change applies only to --handoff",
            )
        if getattr(args, "idempotency_key", None) is not None:
            return _fresh_schedule_validation_error(
                "idempotency_key_not_schedulable",
                "--idempotency-key cannot override the schedule generation key",
            )
        if top_level and getattr(args, "self_close_on_completion", None) is True:
            return _fresh_schedule_validation_error(
                "self_close_requires_parent",
                "--self-close-on-completion requires parent lineage",
            )
    if handoff and args.parent is not None:
        print("agent-orch spawn: validation failed: --handoff is incompatible with --parent", file=sys.stderr)
        return 2
    caller_stream_id = discover_leader_stream_id_short(config) if (
        scheduled or handoff or (args.parent is None and not top_level)
    ) else None
    handoff_from_stream_id = caller_stream_id if handoff else None
    requested_source = getattr(args, "handoff_from", None)
    if requested_source is not None:
        if not handoff or not getattr(args, "account", None) or ":" not in requested_source:
            print("agent-orch spawn: --handoff-from requires --handoff --account and a stream id", file=sys.stderr)
            return 2
        handoff_from_stream_id = requested_source
    parent = args.parent if args.parent is not None else (
        None if (handoff or top_level) else caller_stream_id
    )
    # The daemon derives a missing objective; a present value is shape-checked.
    _, _, objective_error_code = resolve_objective(
        objective, objective_supported=True, parent_stream_id=parent,
    )
    if objective_error_code:
        print(f"agent-orch spawn: {objective_error_code}", file=sys.stderr)
        return 2
    resume_session_id = getattr(args, "resume", None)
    if top_level and (handoff or args.parent is not None):
        print("agent-orch spawn: validation failed: --top-level is incompatible with --handoff/--parent", file=sys.stderr)
        return 2
    if resume_session_id is not None:
        # Resume reopens the original session's identity from the daemon's
        # fetched row; it cannot also re-lineage the stream, so --parent /
        # --handoff are rejected client-side.
        if args.provider not in {"claude", "codex", "cursor"}:
            print("agent-orch spawn: validation failed: --resume requires --provider claude, codex or cursor", file=sys.stderr)
            return 2
        if handoff or args.parent is not None:
            print("agent-orch spawn: validation failed: --resume is incompatible with --handoff/--parent", file=sys.stderr)
            return 2
    provider = getattr(args, "provider", None)
    model = getattr(args, "model", None)
    effort = getattr(args, "effort", None)
    requested_spawn_tuple = {
        "requested_provider": provider,
        "requested_model": model,
        "requested_effort": effort,
    }
    if routing is None and not handoff and not provider:
        print("agent-orch spawn: validation failed: --provider is required unless --handoff or --complexity is used", file=sys.stderr)
        return 2
    if model is not None and provider is not None and provider not in {"claude", "codex", "gemini", "cursor"}:
        print("agent-orch spawn: validation failed: --model requires --provider claude, codex, gemini or cursor", file=sys.stderr)
        return 2
    explicit_key = getattr(args, "idempotency_key", None)
    explicit_request_id = getattr(args, "request_id", None)
    stored_entry = (
        _stored_handoff_entry(config, handoff_from_stream_id)
        if handoff and handoff_from_stream_id and routing is None and not scheduled else None
    )
    stored_handoff = None
    changed_from_key = None
    handoff_intent = _handoff_intent(args) if handoff else None
    if stored_entry is not None:
        stored_payload = stored_entry["payload"]
        stored_key = stored_payload["idempotency_key"]
        given_key = getattr(args, "idempotency_key", None)
        # An entry from an older client has no intent and replays as before.
        unchanged = stored_entry.get("intent") in (None, handoff_intent)
        if (stored_entry.get("intent") is None and getattr(args, "no_connectors", False)
                and not stored_payload.get("no_connectors")):
            # Repeating that older request would start the seat with the account's tools.
            unchanged = False
            if (given_key or getattr(args, "request_id", None)) in (None, stored_key):
                print(f"agent-orch spawn: idempotency_key_conflict: the saved handoff request {stored_key} does not "
                      "carry --no-connectors; nothing was sent. Pass a new --idempotency-key to send this handoff "
                      "with the option", file=sys.stderr)
                return 1
        if unchanged and given_key in (None, stored_key):
            # A fresh --request-id is only a new transport id for the same request.
            stored_handoff = stored_payload
        elif given_key == stored_key or (given_key is None and getattr(args, "request_id", None) == stored_key):
            # An explicit --request-id is also the key when no --idempotency-key is given.
            print(f"agent-orch spawn: idempotency_key_conflict: key {stored_key} is bound to a different "
                  "handoff request; omit --idempotency-key and --request-id to send the changed request", file=sys.stderr)
            return 1
        else:
            # A different request is sent under its own key. The daemon admits
            # it only while no earlier attempt claimed this source generation.
            changed_from_key = stored_key
    if routing is not None and handoff_from_stream_id and not scheduled and not getattr(args, "dry_run", False):
        stored_handoff = _stored_handoff_request(
            config, handoff_from_stream_id, explicit_key or explicit_request_id, routed=True)
    if stored_handoff is not None and routing is None:
        # Retry of this seat's own handoff: resend the exact stored request. A
        # retired source cannot read the fleet, and needs only its receipt.
        payload = {**stored_handoff, "request_id": getattr(args, "request_id", None) or f"spawn-{uuid.uuid4()}"}
        print(f"spawn key: {payload['idempotency_key']}", file=sys.stderr)
        try:
            response = asyncio.run(spawn_once(
                config, payload,
                timeout=float(getattr(args, "timeout", None) or SPAWN_RPC_TIMEOUT_DEFAULT_S),
            ))
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:
            response, exit_code, message = _direct_rpc_transport_error("spawn", str(payload["request_id"]), exc)
            _print_response(response)
            print(f"agent-orch spawn: {message}", file=sys.stderr)
            return exit_code
        _print_response(_public_session_reply(response))
        return 0 if response.get("type") == "spawn.ok" and response.get("ok") is not False else 1
    try:
        if routing is not None:
            if handoff and not handoff_from_stream_id:
                raise SpawnProfileError("handoff_source_unknown", "retiring stream id is unavailable")
            if getattr(args, "dry_run", False):
                if scheduled:
                    try:
                        _resolve_schedule_fire_time(args)
                    except ValueError as exc:
                        print(f"agent-orch spawn: validation failed: {exc}", file=sys.stderr)
                        return 2
                return model_routing_cli.preview_intent(
                    config, args, routing, host=host, handoff_from=handoff_from_stream_id)
            resolved_spawn = {"routing": routing}
            if not handoff and args.role == "nexus" and "nexus_name" in routing.get("assignment", {}):
                resolved_spawn["session_name"] = routing["assignment"]["nexus_name"]
        elif handoff:
            if not handoff_from_stream_id:
                raise SpawnProfileError("handoff_source_unknown", "retiring stream id is unavailable")
            source_row = _handoff_source_row(
                config,
                handoff_from_stream_id,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
            handoff_resolution = resolve_handoff(
                source_provider=source_row.get("provider"),
                source_model=source_row.get("effective_model"),
                source_effort=source_row.get("effective_effort"),
                source_role=source_row.get("role"),
                provider=provider,
                model=model,
                effort=effort,
                role=args.role,
                host=host,
            )
            resolved_spawn = handoff_resolution.spawn
            if handoff_resolution.changed:
                requested_tuple = {
                    field: resolved_spawn[field] for field in HANDOFF_TUPLE_FIELDS
                }
                if not getattr(args, "confirm_model_change", False):
                    changed_fields = ",".join(handoff_resolution.changed_fields)
                    print(
                        "agent-orch spawn: WARNING: changed tuple fields: "
                        f"{changed_fields}; prior tuple={handoff_resolution.source}; "
                        f"requested tuple={requested_tuple}; "
                        "proceeding (pass --confirm-model-change to suppress this warning)",
                        file=sys.stderr,
                    )
        else:
            resolved_spawn = resolve_fresh_spawn(provider=provider, model=model, effort=effort, host=host)
            if model is None and not (provider in {"cursor", "codex"} and resume_session_id is not None):
                # Cursor and Codex resumes without --model keep the stored model.
                print(
                    "agent-orch spawn: WARNING: no --model given; using the "
                    f"{resolved_spawn['provider']} default "
                    f"{resolved_spawn['model']}/{resolved_spawn['effort']}. "
                    "Pass --model to choose a tier, or set a per-host default with "
                    "host_overrides in spawn_defaults.local.json.",
                    file=sys.stderr,
                )
    except SpawnProfileError as exc:
        print(f"agent-orch spawn: validation failed: {exc.code}: {exc}", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch spawn: handoff lookup failed: {exc}", file=sys.stderr)
        return 5
    requested_role = getattr(args, "role", None)
    resolved_role = resolved_spawn.get("role") if handoff and routing is None else requested_role
    role_source = None
    loaded_baseline = None
    if resolved_role is not None:
        role_source = "handoff" if handoff and not requested_role else "spawn"
        loaded_baseline = role_baseline.load_role_baseline(config, str(resolved_role))
    baseline_content = loaded_baseline.get("content") if loaded_baseline else None
    if getattr(args, "provision_only", False):
        if (resolved_role not in {"lead", "nexus"} or getattr(args, "initial_prompt", None) is not None
                or getattr(args, "initial_prompt_file", None) is not None):
            print("agent-orch spawn: --provision-only requires lead/nexus and no task prompt or command", file=sys.stderr)
            return 2
        baseline_content = None
    visibility = args.visibility
    if visibility is None:
        visibility = "default" if (not handoff and not getattr(args, "resume", None) and parent is None) else None
    raw_spec_ids = getattr(args, "spec_id", None)
    spec_ids = [raw_spec_ids] if isinstance(raw_spec_ids, str) else list(raw_spec_ids or [])
    if scheduled:
        try:
            fires_at_utc = _resolve_schedule_fire_time(args)
        except ValueError as exc:
            print(f"agent-orch spawn: validation failed: {exc}", file=sys.stderr)
            return 2
        payload: dict[str, object] = {
            "type": "schedule.insert",
            **_qa_request_fields(args),
            "objective": objective,
            "objective_supported": True,
            "no_watch": bool(getattr(args, "no_watch", False)),
            "request_id": getattr(args, "request_id", None) or str(uuid.uuid4()),
            "fires_at_utc": fires_at_utc,
            "target_host": host,
            "role": resolved_role,
            "visibility": visibility,
            "created_by_stream_id": caller_stream_id,
            "from_stream_id": caller_stream_id,
            "handoff": handoff,
            **resolved_spawn,
        }
        if getattr(args, "account", None) is not None:
            payload["account"] = args.account
        payload.update(_question_guard_fields(args))
        payload.update(start_thread_cli.fields(args))
        # Presence is part of the audit truth: JSON null means the caller omitted
        # that override, while the resolved tuple below records what will launch.
        if routing is None:
            payload.update(requested_spawn_tuple)
        if handoff_from_stream_id is not None:
            payload["handoff_from_stream_id"] = handoff_from_stream_id
        if not handoff or routing is not None:
            payload["phase"] = args.phase
        if not handoff:
            if parent is not None:
                payload["parent_stream_id"] = parent
            if getattr(args, "reparent_children", None) is False:
                payload["reparent_children"] = False
        resolved_self_close = _resolve_self_close_on_completion(
            args, visibility=visibility, parent=parent, handoff=handoff
        )
        if top_level and getattr(args, "self_close_on_completion", None) is False:
            payload["self_close_on_completion"] = False
        if resolved_self_close is not None:
            payload["self_close_on_completion"] = resolved_self_close
        if spec_ids:
            payload["spec_id"] = spec_ids[0]
            if len(spec_ids) > 1:
                payload["spec_ids"] = spec_ids
        if getattr(args, "disposition_waived_reason", None):
            payload["disposition_waived_reason"] = args.disposition_waived_reason
        if handoff and getattr(args, "confirm_model_change", False):
            payload["confirm_model_change"] = True
        initial_prompt_payload, prompt_exit = _capture_initial_prompt(
            args, config, baseline_content=baseline_content,
        )
        if initial_prompt_payload is None:
            return prompt_exit
        payload.update(initial_prompt_payload)
        try:
            response = asyncio.run(schedule_once(config, payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0)))
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:
            response, exit_code, message = _direct_rpc_transport_error(
                "schedule",
                payload.get("request_id") if isinstance(payload.get("request_id"), str) else None,
                exc,
                recovery=_receipt_recovery_for_payload(payload),
            )
            _print_response(response)
            print(f"agent-orch spawn: schedule insert failed: {message}", file=sys.stderr)
            return exit_code
        if _schedule_ok(response):
            _decorate_role_baseline_ack(
                response,
                role=resolved_role,
                role_source=role_source,
                loaded_baseline=loaded_baseline,
            )
        _print_response(_public_session_reply(response))
        return 0 if _schedule_ok(response) else 1
    prompt_options = {"baseline_content": baseline_content}
    if routing is not None and stored_handoff is not None:
        # A retired source can replay a receipt but cannot upload a new brief.
        # Reuse only the content-addressed blob, then build the current intent
        # so the daemon can reject changed inputs under the original key.
        cached_sha = stored_handoff.get("initial_prompt_blob_sha")
        if isinstance(cached_sha, str):
            prompt_options["known_blob_sha"] = cached_sha
    initial_prompt_payload, prompt_exit = _capture_initial_prompt(args, config, **prompt_options)
    if initial_prompt_payload is None:
        return prompt_exit
    payload: dict[str, object] = {
        "type": "spawn",
        **_qa_request_fields(args),
        "objective": objective,
        "objective_supported": True,
        "no_watch": bool(getattr(args, "no_watch", False)),
        "host": host,
        "role": resolved_role,
        "phase": args.phase,
        "visibility": visibility,
        **resolved_spawn,
    }
    if getattr(args, "lane_id", None):
        payload["lane_id"] = args.lane_id
    payload.update(_question_guard_fields(args))
    payload.update(start_thread_cli.fields(args))
    if getattr(args, "provision_only", False):
        payload["provision_only"] = True
    if getattr(args, "account", None) is not None:
        payload["account"] = args.account
    if getattr(args, "no_connectors", False):
        payload["no_connectors"] = True
    for field in ("pool_override_reason","pool_authority_ref"):
        if getattr(args,field,None) is not None: payload[field]=getattr(args,field)
    if spec_ids:
        payload["spec_id"] = spec_ids[0]
        if len(spec_ids) > 1:
            payload["spec_ids"] = spec_ids
    if resume_session_id is not None:
        payload["resume_session_id"] = resume_session_id
        if provider == "codex" and model is None:
            # Distinguish omitted flags from an explicit choice matching the defaults.
            payload["requested_model"] = None
            payload["requested_effort"] = effort
        if provider == "cursor":
            # Null when --model was omitted: the daemon then keeps the chat's stored model.
            payload["requested_model"] = model
    if handoff:
        payload["handoff"] = True
        if handoff_from_stream_id is not None:
            payload["handoff_from_stream_id"] = handoff_from_stream_id
        if getattr(args, "disposition_waived_reason", None):
            payload["disposition_waived_reason"] = args.disposition_waived_reason
        if getattr(args, "confirm_model_change", False):
            payload["confirm_model_change"] = True
        # Default-on; only put the opt-out on the wire so existing handoff
        # spawns keep auto-re-parenting without a contract bump.
        if getattr(args, "reparent_children", None) is False:
            payload["reparent_children"] = False
    payload.update(initial_prompt_payload)
    if cwd is not None:
        payload["cwd"] = cwd
    if parent is not None:
        payload["parent_stream_id"] = parent
    elif top_level:
        # The daemon defaults a missing parent to the caller for ordinary spawns.
        payload["top_level"] = True
    # Hidden seats self-close by default (opt out with
    # --no-self-close-on-completion); visible/nested stay default-off. The flag
    # only rides a spawn with real lineage (parent or handoff): a
    # leaderless/top-level spawn must never carry it — Case A.5 in
    # _classify_self_terminate is checked before the top_level_refused path, so
    # the flag would otherwise let a top-level operator session wrongly
    # self-close.
    resolved_self_close = _resolve_self_close_on_completion(
        args, visibility=visibility, parent=parent, handoff=handoff
    )
    if resolved_self_close is not None:
        payload["self_close_on_completion"] = resolved_self_close
    payload["request_id"] = explicit_request_id or f"spawn-{uuid.uuid4()}"
    # Idempotency key precedence (the retry-dedup contract):
    #   1. explicit --idempotency-key wins;
    #   2. else an explicit --request-id is the caller's stable handle -> key;
    #   3. else a DETERMINISTIC sha256[:32] of the logical spawn inputs (NOT the
    #      volatile per-attempt request_id), so a cross-process retry of the same
    #      logical spawn carries the same key and the daemon returns the existing
    #      seat instead of minting a duplicate.
    if explicit_key:
        payload["idempotency_key"] = explicit_key
    elif explicit_request_id:
        payload["idempotency_key"] = explicit_request_id
    else:
        payload["idempotency_key"] = _derive_default_idempotency_key(
            payload, initial_prompt_payload
        )
    if decision is not None:
        payload["wip_override"] = decision
    if changed_from_key is not None and not explicit_key and not explicit_request_id:
        # The derived key omits some fields, such as the account.
        payload["idempotency_key"] = hashlib.sha256(
            f"{payload['idempotency_key']}:{handoff_intent}".encode("utf-8")).hexdigest()[:32]
    written_entry = None
    # Print the key BEFORE the RPC: a caller interrupted before the reply still
    # sees it on stderr and can retry (same key), `spawn status <key>`, or
    # `spawn cancel <key>`.
    print(f"spawn key: {payload['idempotency_key']}", file=sys.stderr)
    if handoff and handoff_from_stream_id:
        if routing is None:
            _store_handoff_request(config, handoff_from_stream_id, payload, handoff_intent)
            written_entry = _stored_handoff_entry(config, handoff_from_stream_id)
        elif (payload.get("initial_prompt_blob_sha")
              and (stored_handoff or {}).get("idempotency_key") != payload["idempotency_key"]):
            _store_handoff_request(config, handoff_from_stream_id, payload)
    try:
        response = asyncio.run(spawn_once(
            config,
            payload,
            timeout=float(getattr(args, "timeout", None) or SPAWN_RPC_TIMEOUT_DEFAULT_S),
        ))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error(
            "spawn",
            payload.get("request_id") if isinstance(payload.get("request_id"), str) else None,
            exc,
        )
        _print_response(response)
        print(f"agent-orch spawn: {message}", file=sys.stderr)
        return exit_code
    spawn_success = response.get("type") == "spawn.ok" and response.get("ok") is not False
    if spawn_success or response.get("type") == "spawn.indeterminate":
        response["schemas"] = _spawn_ack_schemas()
        _decorate_role_baseline_ack(
            response,
            role=resolved_role,
            role_source=role_source,
            loaded_baseline=loaded_baseline,
        )
    _print_spawn_reply(response)
    refused = not spawn_success and response.get("type") != "spawn.indeterminate" and response.get("state") != "starting"
    if changed_from_key is not None and refused and written_entry is not None:
        # The changed request did not claim, so the earlier request stays the
        # one to replay. A newer entry from another invocation is kept.
        if _stored_handoff_entry(config, str(handoff_from_stream_id)) == written_entry:
            _write_handoff_entry(config, str(handoff_from_stream_id), stored_entry)
    if handoff and response.get("error_code") in _HANDOFF_ESCALATION_REFUSALS:
        print(f"agent-orch spawn: {response.get('error_code')}: this seat stays open on its current account. "
              f"{response.get('next_action') or 'Escalate to the release owner; do not retry with a new key.'}",
              file=sys.stderr)
    if response.get("error_code") == "replayed_stream_dead" and not handoff:
        print(
            f"agent-orch spawn: seat {response.get('stream_id')} for this spawn key is dead "
            f"({response.get('dead_reason')}); pass a new --idempotency-key to start a fresh seat.",
            file=sys.stderr,
        )
    if response.get("error_code") == "replayed_stream_dead" and handoff:
        print(f"agent-orch spawn: the successor {response.get('stream_id')} for this handoff is dead "
              f"({response.get('dead_reason')}). This seat stays open; escalate to the release owner "
              "instead of retrying with a new key.", file=sys.stderr)
    if response.get("type") == "spawn.indeterminate":
        stream_id = str(response.get("stream_id") or "")
        print(
            "agent-orch spawn: admitted pane outcome is indeterminate for "
            f"{stream_id}; inspect with: agent-orch inspect {stream_id}",
            file=sys.stderr,
        )
        return 3
    return 0 if spawn_success else 1


def spawn_cancel(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {"type": "spawn_cancel", "target": args.target}
    if getattr(args, "host", None):
        payload["host"] = args.host
    try:
        response = asyncio.run(spawn_cancel_once(
            load_config(), payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0),
        ))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("spawn_cancel", None, exc)
        _print_response(response)
        print(f"agent-orch spawn cancel: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "spawn_cancel.ok" else 1


def spawn_status(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {"type": "spawn_status", "target": args.target}
    if getattr(args, "host", None):
        payload["host"] = args.host
    try:
        response = asyncio.run(spawn_status_once(
            load_config(), payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0),
        ))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("spawn_status", None, exc)
        _print_response(response)
        print(f"agent-orch spawn status: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "spawn_status.ok" else 1


def spawn_capacity(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {"type": "spawn.capacity"}
    if args.commissioner is not None:
        payload["commissioner_stream_id"] = args.commissioner
    try:
        response = asyncio.run(spawn_capacity_once(load_config(), payload, timeout=args.timeout))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("spawn.capacity", None, exc)
        _print_response(response)
        print(f"agent-orch spawn capacity: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "spawn.capacity.ok" else 1


def spawn_freeze(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {"type": "spawn_freeze", "reason": getattr(args, "reason", "") or ""}
    if getattr(args, "host", None):
        payload["host"] = args.host
    if getattr(args, "ttl", None) is not None:
        payload["ttl_s"] = float(args.ttl)
    for name in ("input_provider","input_account","expected_login_generation","maintenance_id","expected_hold_digest"):
        if getattr(args,name,None) is not None:payload[name]=getattr(args,name)
    if getattr(args,"delegation_dispatch",None) is not None or getattr(args,"delegation_ruling",None) is not None:
        payload["delegation"]={"source_dispatch_id":getattr(args,"delegation_dispatch",None),
                               "ruling_tell_id":getattr(args,"delegation_ruling",None)}
    try:
        response = asyncio.run(spawn_freeze_once(
            load_config(), payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0),
        ))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("spawn_freeze", None, exc)
        _print_response(response)
        print(f"agent-orch spawn freeze: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "spawn_freeze.ok" else 1


def spawn_unfreeze(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {"type": "spawn_unfreeze"}
    if getattr(args, "host", None):
        payload["host"] = args.host
    for name in ("maintenance_id","expected_maintenance_digest","expected_hold_digest"):
        if getattr(args,name,None) is not None:payload[name]=getattr(args,name)
    if getattr(args,"delegation_dispatch",None) is not None or getattr(args,"delegation_ruling",None) is not None:
        payload["delegation"]={"source_dispatch_id":getattr(args,"delegation_dispatch",None),
                               "ruling_tell_id":getattr(args,"delegation_ruling",None)}
    try:
        response = asyncio.run(spawn_freeze_once(
            load_config(), payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0),
        ))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("spawn_unfreeze", None, exc)
        _print_response(response)
        print(f"agent-orch spawn unfreeze: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "spawn_freeze.ok" else 1


def send(args: argparse.Namespace) -> int:
    try:
        routing = model_routing_cli.intent(args, qa_send=True)
    except ValueError as exc:
        print(f"agent-orch send: validation failed: {exc}", file=sys.stderr)
        return 2
    alias = args.stream_id in ("assistant", ASSISTANT_ALIAS)
    if routing is not None and alias:
        print("agent-orch send: routed QA requires the reviewer's canonical stream ID", file=sys.stderr)
        return 2
    if not alias and not _require_stream_id("send", args.stream_id):
        return 2
    config = load_config()
    if routing is not None and getattr(args, "dry_run", False):
        return model_routing_cli.preview_intent(config, args, routing, host=args.stream_id.split(":", 1)[0])
    from_stream_id = discover_leader_stream_id_short(config)
    if not from_stream_id:
        print("agent-orch send: validation failed: stream_id_unknown", file=sys.stderr)
        return 2
    if alias:
        # Raw alias target only: no host/session split and no optimistic ID.
        target_fields: dict[str, object] = {"to_stream_id": args.stream_id}
    else:
        parsed_stream = args.stream_id.split(":", 1)
        if len(parsed_stream) != 2 or not parsed_stream[0] or not parsed_stream[1]:
            print("agent-orch send: validation failed: invalid_stream_id", file=sys.stderr)
            return 2
        host, session_name = parsed_stream
        target_fields = {"host": host, "session_name": session_name}
    try:
        inbox_payload = schema.build_inbox_payload(
            msg_id=args.msg_id,
            from_stream_id=from_stream_id,
            to_stream_id=args.stream_id,
            task=args.prompt_text,
        )
        schema.inline_inbox_json(inbox_payload)
    except schema.InboxValidationError as exc:
        print(f"agent-orch send: validation failed: {exc.code}: {exc}", file=sys.stderr)
        return 2
    request: dict[str, object] = {
        "type": "send",
        **_qa_request_fields(args),
        **target_fields,
        "text": args.prompt_text,
        "from_stream_id": from_stream_id,
        "msg_id": args.msg_id,
        "retry": bool(args.retry),
        "inbox": inbox_payload,
    }
    if routing is not None:
        request["routing"] = routing
        logical_request = {key: value for key, value in request.items() if key != "retry"}
        digest = hashlib.sha256(json.dumps(logical_request, sort_keys=True, separators=(",", ":")).encode())
        request["request_id"] = f"send-qa-{digest.hexdigest()[:32]}"
    if getattr(args, "request_id", None) is not None:
        request["request_id"] = args.request_id
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    try:
        response = asyncio.run(send_once(config, request, timeout=timeout))
    except TimeoutError:
        _print_response({"type": "send.error", "ok": False, "error_code": "timeout", "error": "timeout"})
        print("agent-orch send: timeout waiting for send response", file=sys.stderr)
        return 67
    except PermissionError as exc:
        _print_response({"type": "send.error", "ok": False, "error_code": "auth_failed", "error": "auth_failed", "message": str(exc)})
        print(f"agent-orch send: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        _print_response({"type": "send.error", "ok": False, "error_code": "chat_streamd_unreachable", "error": "chat_streamd_unreachable", "message": str(exc)})
        print(f"agent-orch send: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        _print_response({"type": "send.error", "ok": False, "error_code": "connection_dropped", "error": "connection_dropped", "message": str(exc)})
        print(f"agent-orch send: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    if response.get("type") == "send.result":
        response.setdefault("ok", response.get("delivery") == "landed")
    elif str(response.get("type", "")).startswith("send."):
        response.setdefault("ok", False)
    if not getattr(args, "quiet", False):
        for frame in response.get("progress") or []:
            if isinstance(frame, dict):
                print(
                    "send progress: "
                    f"msg_id={frame.get('msg_id')} state={frame.get('state')} "
                    f"attempt={frame.get('attempt')} reason={frame.get('reason')} "
                    f"next_in_ms={frame.get('next_in_ms')}",
                    file=sys.stderr,
                )
    exit_code = 1
    if response.get("type") == "send.result" and response.get("delivery") == "landed":
        exit_code = 0
    elif (
        response.get("type") == "send.result"
        and response.get("delivery") == COMMITTED_PENDING_PROOF
        and response.get("do_not_resubmit") is True
    ):
        # Durably committed (paste left the composer); only the async proof is
        # late. Non-fatal: never re-evaluate or resend — reconcile the receipt.
        response["ok"] = True
        print(
            "agent-orch send: COMMITTED - target received the message; proof is "
            "pending and reconciles asynchronously. Do NOT resend; reconcile with "
            f"{response.get('reconcile_command') or ('agent-orch send-receipt ' + str(response.get('to_stream_id') or ''))}.",
            file=sys.stderr,
        )
        exit_code = 0
    elif response.get("type") == "send.result" and response.get("delivery") == "not_landed":
        reason = str(response.get("reason") or "not_landed")
        if response.get("queued_for_redelivery") is True:
            print(
                "agent-orch send: DEFERRED - target pane not ready or delivery was not confirmed; "
                f"message QUEUED for redelivery. Do NOT resend; await the report "
                f"(agent-orch await --msg-id {args.msg_id}).",
                file=sys.stderr,
            )
            exit_code = 75
        else:
            print(
                f"agent-orch send: NOT DELIVERED ({reason}) and NOT queued - re-evaluate.",
                file=sys.stderr,
            )
            exit_code = 76
    _print_response(response)
    return exit_code


def send_receipt(args: argparse.Namespace) -> int:
    """Print the daemon's single latest durable receipt projection."""
    if not _require_stream_id("send-receipt", args.stream_id):
        return 2
    try:
        response = asyncio.run(
            send_receipt_once(
                load_config(), args.stream_id, args.request_id,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        _print_response({
            "type": "send.receipt.get.error", "ok": False,
            "error_code": "chat_streamd_unreachable", "error": str(exc),
        })
        return 64
    _print_response(response)
    return 0 if response.get("type") == "send.receipt.get.ok" else 1


def send_cancel(args: argparse.Namespace) -> int:
    try:
        response = asyncio.run(send_cancel_once(load_config(), args.msg_id, timeout=float(getattr(args, "timeout", 30.0) or 30.0)))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("send.cancel", None, exc)
        _print_response(response)
        print(f"agent-orch send-cancel: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "send.cancel.ok" else 1


def tell(args: argparse.Namespace) -> int:
    if args.peer_stream_id not in ("assistant", ASSISTANT_ALIAS) and not _require_stream_id("tell", args.peer_stream_id):
        return 2
    ttl_seconds = int(args.ttl)
    if ttl_seconds < TELL_TTL_MIN_SECONDS or ttl_seconds > TELL_TTL_MAX_SECONDS:
        print("agent-orch tell: validation failed: invalid_ttl", file=sys.stderr)
        return 2
    config = load_config()
    from_stream_id = args.from_stream_id or discover_leader_stream_id_short(config)
    if not from_stream_id:
        print("agent-orch tell: validation failed: stream_id_unknown", file=sys.stderr)
        return 2
    tell_id = args.tell_id or str(uuid.uuid4())
    request = {
        "type": "tell",
        "tell_id": tell_id,
        "from_stream_id": from_stream_id,
        "to_stream_id": args.peer_stream_id,
        "text": args.text,
        "ttl_seconds": ttl_seconds,
    }
    if getattr(args, "advisor_rule_message_id", None) is not None:
        request["advisor_rule_message_id"] = args.advisor_rule_message_id
    if getattr(args, "urgent", False):
        request["urgent"] = True
    if getattr(args, "sanitize", False):
        request["sanitize"] = True
    try:
        response = asyncio.run(tell_once(config, request, timeout=float(args.timeout)))
    except TimeoutError:
        print("agent-orch tell: timeout waiting for tell response", file=sys.stderr)
        return 67
    except PermissionError as exc:
        print(f"agent-orch tell: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch tell: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch tell: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    print(json.dumps(response, separators=(",", ":")))
    if response.get("type") == "tell.ok":
        return 0
    error_code = str(response.get("error_code") or "tell_error")
    print(f"agent-orch tell: tell rejected: {error_code}", file=sys.stderr)
    if error_code == "tell_id_replay_conflict":
        return 4
    if error_code in {"peer_session_unknown_from", "peer_session_unknown_to", "peer_session_closed"}:
        return 3
    return 2


def job_warning(args: argparse.Namespace) -> int:
    from .send_boundary import is_scheduled_job_identity
    from .wsclient import scheduled_job_warning_once

    identity = resolve_outbound_identity()
    if identity.kind != "service" or not is_scheduled_job_identity(identity.stream_id):
        print("agent-orch job-warning: verified job identity required", file=sys.stderr)
        return 2
    fields = {"fault": args.fault, "when": args.when, "count": args.count, "receipt": args.receipt}
    try:
        reply = asyncio.run(scheduled_job_warning_once(load_config(), identity.stream_id, fields))
    except ConnectionRefusedError:
        print("agent-orch job-warning: daemon unreachable", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception:
        print("agent-orch job-warning: warning acceptance unconfirmed", file=sys.stderr)
        return 1
    if not isinstance(reply, dict):
        print("agent-orch job-warning: warning receipt unconfirmed", file=sys.stderr)
        return 1
    if reply.get("type") == "scheduled_job.warning.ok":
        key = (identity.stream_id, args.fault, args.when, args.receipt)
        digest = hashlib.sha256(json.dumps(key, separators=(",", ":")).encode("ascii")).hexdigest()
        if reply.get("status") != "accepted" or reply.get("notice_id") != f"scheduled-warning-{digest}":
            print("agent-orch job-warning: warning receipt unconfirmed", file=sys.stderr)
            return 1
        print(json.dumps(reply, separators=(",", ":")))
        return 0
    print(json.dumps(reply, separators=(",", ":")))
    return 64 if reply.get("error_code") == "daemon_stopping" else 1


def _assistant_call(args: argparse.Namespace, payload: dict[str, object], *, plain_text=False) -> int:
    try:
        response = asyncio.run(assistant_once(
            load_config(), payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0),
        ))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error(
            str(payload.get("type") or "assistant"), None, exc,
        )
        _print_response(response)
        print(f"agent-orch assistant: {message}", file=sys.stderr)
        return exit_code
    ok = str(response.get("type") or "").endswith(".ok")
    if ok and plain_text and isinstance(response.get("text"), str):
        print(response["text"])
    else:
        _print_response(response)
    return 0 if ok else 1


def thread_ledger(args):
    from .thread_ledger_cli import FIELDS, REPLACEMENT
    payload = {"type": "thread_ledger." + args.ledger_action}
    payload.update({key: getattr(args, key) for key in FIELDS if getattr(args, key, None) is not None})
    if args.ledger_action == "thread.reconcile-replies" and args.manifest is not None:
        try:
            with open(args.manifest, "rb") as evidence:
                data = evidence.read(128 * 1024 + 1)
                if len(data) > 128 * 1024:
                    raise ValueError()
                payload["manifest"] = json.loads(data)
            if not isinstance(payload["manifest"], dict):
                raise ValueError()
        except (ValueError, OSError, RecursionError):
            print("A reviewed JSON manifest is required", file=sys.stderr)
            return 2
    if args.ledger_action == "thread.reply":
        returning = args.state == "returned"
        if returning != (args.reason is not None) or returning and (args.message or args.reply_set or args.reply_subset):
            print("Use --return with only --reason", file=sys.stderr)
            return 2
        if (args.next_final and (not args.reply_set or args.message is not None)
                or not args.next_final and not returning and (not args.message or args.reply_subset)):
            print("Use --next-final with --reply-set or supply a reply message", file=sys.stderr)
            return 2
    if args.ledger_action == "thread.replace.v1":
        payload["target"] = {name: getattr(args, name) for name in REPLACEMENT if getattr(args, name)}
    if args.ledger_action == "thread.file":
        payload["home_lane"] = args.home_lane  # Explicit null distinguishes a clear from omission.
    if args.ledger_action == "thread.update":
        try:
            raw = sys.stdin.buffer.read(16 * 1024 + 1)
            if len(raw) > 16 * 1024:
                raise ValueError("batch too large")
            changes = json.loads(raw)
            if not isinstance(changes, list) or not changes:
                raise ValueError("expected a nonempty list")
        except (OSError, ValueError, UnicodeError, RecursionError):
            print("agent-orch thread-ledger thread update: expected a nonempty JSON array (at most 16 KiB) on stdin",
                  file=sys.stderr)
            return 2
        payload["changes"] = changes
    if args.ledger_action == "message.summary.show" and (args.text is not None or args.replace):
        print("agent-orch summary: --show takes only the reference", file=sys.stderr)
        return 2
    if args.ledger_action == "message.summary.save" and args.text is None:
        payload["text"] = "" if sys.stdin.isatty() else sys.stdin.read()
        if not payload["text"].strip():
            print("agent-orch summary: supply the points as text or on stdin", file=sys.stderr)
            return 2
    if args.ledger_action == "thread.post":
        from .file_delivery import owed_targets
        payload.update(owed_targets(args))
    return _assistant_call(args, payload, plain_text=not args.json)


def heartbeat(args):
    if args.heartbeat_action == "status":
        return _assistant_call(args, {"type": "heartbeat.status"})
    if args.heartbeat_action == "checks":
        return _assistant_call(args, {"type": "heartbeat.checks"})
    if args.heartbeat_action == "check-remove":
        return _assistant_call(args, {"type": "heartbeat.check.remove", "key": args.key})

    try:
        result = asyncio.run(heartbeat_ping_once(args.url or load_config().ws_url,
                                                 json.loads(args.current.read_text())))
    except (OSError, ValueError) as exc:
        print(f"agent-orch heartbeat ping: {type(exc).__name__}", file=sys.stderr)
        return 2
    _print_response(result)
    return 0 if result.get("type") == "heartbeat.ping.ok" else 1


NOTE_TYPES = ("result", "problem", "reminder", "relay", "started", "change", "other")


def _publication_ref(value: str) -> str:
    if not re.fullmatch(r"(?:message|lane|report|wake|tell|owed):\S+", value):
        raise argparse.ArgumentTypeError("expected <message|lane|report|wake|tell|owed>:<id>")
    return value


def assistant_publish(args: argparse.Namespace) -> int:
    attachment_ids: object = []
    evidence_refs: object = []
    if args.attachment_ids_json:
        try:
            attachment_ids = json.loads(args.attachment_ids_json)
        except json.JSONDecodeError:
            print("agent-orch assistant publish: --attachment-ids-json must be JSON", file=sys.stderr)
            return 2
    if args.evidence_refs_json:
        try:
            evidence_refs = json.loads(args.evidence_refs_json)
        except json.JSONDecodeError:
            print("agent-orch assistant publish: --evidence-refs-json must be JSON", file=sys.stderr)
            return 2
    if not isinstance(attachment_ids, list) or not isinstance(evidence_refs, list):
        print("agent-orch assistant publish: ID/ref options must be arrays", file=sys.stderr)
        return 2
    proactive = getattr(args, "proactive", False)
    reply_ids = [item for value in (getattr(args, "reply_to_message_ids", None) or [])
                 for item in value.split(",") if item]
    if (proactive and (args.dispatch_id or args.reply_to_message_id or args.reply_to_question_id or reply_ids
                       or args.publish_kind not in {"prose", "status"})
            or not proactive and (not args.dispatch_id or not args.reply_to_message_id)):
        print("agent-orch assistant publish: use --proactive for prose/status without dispatch or reply IDs; otherwise dispatch/reply IDs are required", file=sys.stderr)
        return 2
    payload: dict[str, object] = {
        "type": "assistant.publish",
        "request_id": args.request_id,
        "composite_stream_id": args.composite_stream_id,
        "dispatch_id": args.dispatch_id,
        "reply_to_message_id": args.reply_to_message_id,
        "reply_to_question_id": args.reply_to_question_id,
        "publish_kind": args.publish_kind,
        "message": args.message,
        "attachment_ids": attachment_ids,
        "evidence_refs": evidence_refs,
    }
    if proactive:
        for key in ("dispatch_id", "reply_to_message_id", "reply_to_question_id"):
            payload.pop(key)
    if reply_ids:
        payload["reply_to_message_ids"] = reply_ids
    if getattr(args, "reply_set", None) is not None or getattr(args, "reply_subset", None):
        if not args.reply_set or reply_ids or proactive:
            print("agent-orch assistant publish: --reply-set needs a dispatch anchor and excludes explicit reply IDs",
                  file=sys.stderr)
            return 2
        payload["reply_set"] = args.reply_set
        if args.reply_subset:
            payload["reply_subset"] = args.reply_subset
    if getattr(args, "response_state", None) is not None:
        payload["response_state"] = args.response_state
    for field in ("note_type", "ref"):
        if getattr(args, field, None) is not None:
            payload[field] = getattr(args, field)
    if getattr(args, "why", None) is not None:
        payload["note_reason"] = args.why
    payload.update({k: getattr(args,k) for k in ("owes", "owes_due", "owes_lane", "closes", "updates", "expected_revision") if getattr(args,k,None) is not None})
    from .file_delivery import owed_targets
    payload.update(owed_targets(args))
    if getattr(args, "tags", None):
        payload["tags"] = args.tags
    if getattr(args, "none_reason", None) is not None:
        payload["none_reason"] = args.none_reason
    if getattr(args, "about_thread_id", None) is not None:
        payload["about_thread_id"] = args.about_thread_id
    if getattr(args, "home_person", None):
        payload["home_people"] = args.home_person
    return _assistant_call(args, payload)


def assistant_classify(args: argparse.Namespace) -> int:
    revision = getattr(args, "expected_revision", None)
    about = getattr(args, "correct_about", False)
    if about:
        if not args.composite_stream_id or revision is None or revision < 0:
            print("agent-orch assistant classify: --correct-about requires --composite-stream-id and --expected-revision",
                  file=sys.stderr)
            return 2
    else:
        if not args.dispatch_id:
            print("agent-orch assistant classify: --dispatch-id is required", file=sys.stderr)
            return 2
        if args.correct != (revision is not None) or revision is not None and revision < 1:
            print("agent-orch assistant classify: use --correct with --expected-revision from pending-replies",
                  file=sys.stderr)
            return 2
    raw = getattr(args, "inputs_json", None)
    if raw in (None, "-"):
        raw = sys.stdin.read()
    try:
        inputs = json.loads(raw)
    except (TypeError, ValueError):
        print("agent-orch assistant classify: --inputs-json must be JSON", file=sys.stderr)
        return 2
    if not isinstance(inputs, dict) or not inputs:
        print("agent-orch assistant classify: inputs must be a non-empty object", file=sys.stderr)
        return 2
    payload = {
        "type": "assistant.classify", "request_id": args.request_id,
        "composite_stream_id": args.composite_stream_id, "inputs": inputs,
    }
    if args.dispatch_id:
        payload["dispatch_id"] = args.dispatch_id
    if about:
        payload.update(correct_about=True, expected_revision=revision)
    elif args.correct:
        payload.update(correct=True, expected_revision=revision)
    return _assistant_call(args, payload)


def assistant_open_discussion(args: argparse.Namespace) -> int:
    if (args.withdraw is None) != (args.reason is None):
        print("agent-orch assistant open-discussion: use --withdraw with --reason", file=sys.stderr)
        return 2
    payload = {"type": "assistant.open-discussion", "composite_stream_id": args.composite_stream_id,
               "dispatch_id": args.dispatch_id, "expected_revision": args.expected_revision}
    if args.withdraw is not None:
        payload.update(withdraw=args.withdraw, reason=args.reason)
    return _assistant_call(args, payload)


def assistant_pending_replies(args: argparse.Namespace) -> int:
    payload = {"type": "assistant.pending-replies", "composite_stream_id": args.composite_stream_id}
    about = getattr(args, "about_id", None)
    if about is not None:
        if not args.composite_stream_id:
            print("agent-orch assistant pending-replies: --about-message-id requires --composite-stream-id", file=sys.stderr)
            return 2
        payload["about_id"] = about
    else:
        payload["dispatch_id"] = args.dispatch_id
    return _assistant_call(args, payload)


def assistant_brief(args):
    payload = {'type': 'assistant.brief'}
    if args.composite_stream_id:
        payload['composite_stream_id'] = args.composite_stream_id
    return _assistant_call(args, payload)


def assistant_priorities(args):
    payload = {"type": "assistant.priorities." + args.priorities_action}
    for key in ("composite_stream_id", "id", "rank", "label", "words", "source", "owner", "spec_id", "revision", "done"):
        value = getattr(args, key, None)
        if value is not None: payload[key] = value
    try:
        response = asyncio.run(assistant_once(load_config(), payload, timeout=float(args.timeout)))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, code, message = _direct_rpc_transport_error(payload['type'], None, exc)
        _print_response(response); print(f"agent-orch assistant: {message}", file=sys.stderr); return code
    if getattr(args, 'json', False) or not str(response.get('type', '')).endswith('.ok'):
        _print_response(response)
    else:
        print(f"Revision {response['revision']}")
        for item in response['items']:
            print(f"{item['rank']}. {item['id']} {item['label']} | owner {item['owner'] or 'front desk'} | source {item['source']} | words {item['words']} | spec {item['spec_id'] or '-'} | {'checked' if item['words_checked'] else 'unverified'}")
    return 0 if str(response.get('type', '')).endswith('.ok') else 1


def assistant_owed(args):
    payload = {"type": "assistant.owed." + args.owed_action}
    if args.owed_action == "reconcile":
        try:
            payload["mapping"] = _json_flag(args, "mapping", dict) or {}
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.home_thread_id:
            payload["home_thread_id"] = args.home_thread_id
        if args.apply_digest is not None:
            payload["apply_digest"] = args.apply_digest
    if args.composite_stream_id: payload["composite_stream_id"] = args.composite_stream_id
    for key in ("owed_id", "label", "message_id", "publication_key", "due", "lane_id", "delivered_by", "withdrawn_by", "superseded_by", "void", "reason", "closed", "since",
                "text", "at", "interval", "local_time", "tz", "extra", "by_message", "until", "followup_interval", "followup_extra",
                "shipped_spec_id", "add_spec_id", "add_shipped_spec_id", "drop_spec_id", "commitment", "group"):
        value = getattr(args,key,None)
        if value is not None: payload[key] = value
    spec = getattr(args, "spec_id", None)
    if spec:
        # One spec stays a string so an older daemon reads it unchanged.
        payload["spec_id"] = spec[0] if len(spec) == 1 else spec
    return _assistant_call(args,payload)


def _json_flag(args, name, kind):
    """A JSON object or list given inline or as a file; None when absent, ValueError when malformed."""
    raw = getattr(args, name, None)
    path = getattr(args, name + "_file", None)
    if raw is None and path is None:
        return None
    try:
        value = json.loads(raw if raw is not None else Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"--{name.replace('_', '-')} must be valid JSON ({exc})") from exc
    if not isinstance(value, kind):
        raise ValueError(f"--{name.replace('_', '-')} must be a JSON {'list' if kind is list else 'object'}")
    return value


def assistant_guidance(args):
    payload = {"type": "assistant.guidance." + args.guidance_action}
    if args.composite_stream_id: payload["composite_stream_id"] = args.composite_stream_id
    payload["batch_id"] = args.batch_id
    if args.guidance_action == "read":
        if args.part is not None: payload["part"] = args.part
        if args.packet: payload["packet"] = True
    else:
        payload["status"] = args.status
        if args.epoch: payload["epoch"] = args.epoch
        if args.covered_parts is not None:
            try:
                payload["covered_parts"] = [int(x) for x in args.covered_parts.split(",") if x.strip()]
            except ValueError:
                print("agent-orch assistant guidance review: --covered-parts must be comma-separated integers", file=sys.stderr)
                return 2
        for key in ("cost", "findings", "context_gaps"):
            if getattr(args, key) is not None: payload[key] = getattr(args, key)
    return _assistant_call(args, payload)


def assistant_retro(args):
    action = args.retro_action
    payload = {"type": "assistant.retro." + action}
    if args.composite_stream_id: payload["composite_stream_id"] = args.composite_stream_id
    try:
        if action == "open":
            payload["report_message_id"] = args.report_message_id
            payload["proposals"] = _json_flag(args, "proposals", list) or []
        elif action == "decide":
            payload["input_identity"] = args.input_identity
            payload["decisions"] = _json_flag(args, "decisions", list) or []
        elif action == "revise":
            payload.update(report_id=args.report_id, ordinal=args.ordinal, shown_message_id=args.shown_message_id)
            payload["proposal"] = _json_flag(args, "proposal", dict) or {}
    except ValueError as exc:
        print(f"agent-orch assistant retro {action}: {exc}", file=sys.stderr)
        return 2
    if action in {"show", "withdraw", "dispatch", "note", "feedback", "context"}: payload["report_id"] = args.report_id
    if action == "note":
        payload["message_id"] = args.message_id
        if args.ordinal is not None: payload["ordinal"] = args.ordinal
        if args.version is not None: payload["version"] = args.version
    if action == "feedback":
        payload.update(ordinal=args.ordinal, kind=args.kind, note=args.note, input_identity=args.input_identity)
    if action == "context":
        payload["input_identity"] = args.input_identity
        if args.desk_note is not None: payload["desk_note"] = args.desk_note
        if args.ordinals is not None:
            try:
                payload["ordinals"] = [int(x) for x in args.ordinals.split(",") if x.strip()]
            except ValueError:
                print("agent-orch assistant retro context: --ordinals must be comma-separated integers", file=sys.stderr)
                return 2
    if action == "withdraw" and args.ordinal is not None: payload["ordinal"] = args.ordinal
    if action == "settle":
        payload.update(proposal_id=args.proposal_id, version=args.version, outcome=args.outcome, attempt=args.attempt)
        if args.ref is not None: payload["ref"] = args.ref
    return _assistant_call(args, payload)


def assistant_operation(args: argparse.Namespace) -> int:
    try:
        payload_value = json.loads(args.payload)
    except json.JSONDecodeError:
        print("agent-orch assistant operation: --payload must be a JSON object", file=sys.stderr)
        return 2
    if not isinstance(payload_value, dict):
        print("agent-orch assistant operation: --payload must be a JSON object", file=sys.stderr)
        return 2
    payload: dict[str, object] = {
        "type": "assistant.operation",
        "request_id": args.request_id,
        "composite_stream_id": args.composite_stream_id,
        "dispatch_id": args.dispatch_id,
        "operation": args.operation,
        "payload": payload_value,
    }
    if args.lane_id:
        payload["lane_id"] = args.lane_id
    if args.expected_lane_version is not None:
        payload["expected_lane_version"] = args.expected_lane_version
    if args.evidence_refs_json:
        try:
            evidence_refs = json.loads(args.evidence_refs_json)
        except json.JSONDecodeError:
            print("agent-orch assistant operation: --evidence-refs-json must be JSON", file=sys.stderr)
            return 2
        payload["evidence_refs"] = evidence_refs
    if args.reply_to_message_id:
        payload["reply_to_message_id"] = args.reply_to_message_id
    if args.operation == "route.resolve" and not args.reply_to_message_id:
        print("agent-orch assistant operation: route.resolve requires --dispatch-id and --reply-to-message-id", file=sys.stderr)
        return 2
    return _assistant_call(args, payload)


def assistant_binding(args: argparse.Namespace) -> int:
    return _assistant_call(args, {
        "type": "assistant.binding", "request_id": f"assistant-binding-{uuid.uuid4()}",
    })


def assistant_rebind(args: argparse.Namespace) -> int:
    expected_revision = args.expected_revision
    if expected_revision is None:
        try:
            current = asyncio.run(assistant_once(load_config(), {
                "type": "assistant.binding",
                "request_id": f"assistant-binding-{uuid.uuid4()}",
            }, timeout=args.timeout))
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:
            response, exit_code, message = _direct_rpc_transport_error("assistant.binding", None, exc)
            _print_response(response)
            print(f"agent-orch assistant: {message}", file=sys.stderr)
            return exit_code
        expected_revision = current.get("revision")
        if not isinstance(expected_revision, int):
            _print_response(current)
            return 1
    payload: dict[str, object] = {
        "type": "assistant.rebind", "request_id": args.request_id,
        "expected_revision": expected_revision, "clear": bool(args.clear),
    }
    if args.target:
        payload["target_stream_id"] = args.target
    if args.generation:
        payload["target_generation"] = args.generation
    return _assistant_call(args, payload)


def assistant_transfer(args: argparse.Namespace) -> int:
    action=args.action
    standing=(action in {'authorize','authorization-status','authorization-revoke','resume'} or bool(args.authorization_id)
              or action=='ready' and bool(args.attempt_id) or action=='cancel' and args.expected_attempt is not None)
    payload: dict[str, object] = {'type':'assistant.transfer','action':action,
        'request_id':args.request_id or str(uuid.uuid4())}
    if args.composite_stream_id: payload['composite_stream_id']=args.composite_stream_id
    if standing: payload['mode']='standing-transfer/v1'
    if args.command_id: payload['command_id']=args.command_id
    if args.authorization_id: payload['authorization_id']=args.authorization_id
    if args.expected_revision is not None: payload['expected_revision']=args.expected_revision
    required={
        'authorize':('authorization_id','command_id','request_id','composite_stream_id','dispatch_id','destination','member'),
        'authorization-status':('authorization_id','composite_stream_id'),
        'authorization-revoke':('authorization_id','expected_revision','request_id','composite_stream_id','reason'),
        'resume':('authorization_id','expected_revision','command_id','expected_attempt','request_id','composite_stream_id'),
        'request':('authorization_id','expected_revision','command_id','request_id','composite_stream_id','pointers_file') if standing else ('command_id','dispatch_id','destination','member'),
        'ready':('command_id','pointer_digest'), 'status':('command_id',),
        'cancel':('command_id','expected_attempt','request_id','composite_stream_id') if standing else ('command_id',),
    }[action]
    missing=[flag for flag in required if getattr(args,flag,None) is None or getattr(args,flag,None)=='']
    if missing: raise SystemExit('transfer '+action+' requires '+', '.join('--'+f.replace('_','-') for f in missing))
    if action in {'authorize','request'}:
        for field in ('dispatch_id','destination','expires_at'):
            value=getattr(args,field,None)
            if value is not None: payload[field]=value
        if args.member: payload['members']=args.member
        if args.pointers_file: payload['pointers']=json.loads(Path(args.pointers_file).read_text())
        if args.extension_evidence_file: payload['extension_evidence']=json.loads(Path(args.extension_evidence_file).read_text())
    if action=='ready':
        payload['pointer_digest']=args.pointer_digest
        if args.attempt_id: payload['attempt_id']=args.attempt_id
    if action in {'resume','cancel'} and args.expected_attempt is not None: payload['expected_attempt']=args.expected_attempt
    if action=='authorization-revoke':
        payload['reason']=args.reason
        # Select the existing independent local-admin transport. Never attach a
        # seat token or inherit its identity for an emergency revocation.
        config=load_config()
        try:
            response=asyncio.run(consent_once(config,'assistant.transfer',
                {**payload,'local_admin_token':_local_admin_token(config)},timeout=args.timeout,local_admin=True))
            _print_response(response)
            return 0 if response.get('type')=='assistant.transfer.ok' else 1
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:
            print(f'agent-orch transfer authorization-revoke: {type(exc).__name__}',file=sys.stderr)
            return 1
    return _assistant_call(args,payload)


def assistant_authority(args: argparse.Namespace) -> int:
    value = "disabled" if args.disable else args.set
    payload: dict[str, object] = {
        "type": "assistant.authority", "request_id": args.request_id or f"assistant-authority-{uuid.uuid4()}",
        "action": "restore" if args.restore else "retry" if args.retry else "set" if value is not None else "session_kinds" if args.session_kinds is not None else "read",
    }
    if value is not None:
        payload["value"] = value
    if args.brief_file:
        payload["brief_file"] = args.brief_file
    if args.session_kinds is not None:
        payload["session_kinds"] = args.session_kinds
    model, expected_model = getattr(args, "model", None), getattr(args, "expected_model", None)
    if model is not None or expected_model is not None:
        if args.session_kinds is None or not all(isinstance(v, str) and v.strip() for v in (model, expected_model)):
            raise ValueError("--model and --expected-model require each other and --session-kinds")
        if args.account is not None:
            raise ValueError("model update cannot change account")
        payload.update(model=model, expected_model=expected_model)
    if args.account is not None:
        if args.session_kinds is None:
            raise ValueError("--account requires --session-kinds")
        payload["account"] = args.account
    return _assistant_call(args, payload)


def assistant_ruling(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {
        "type": "assistant.ruling", "request_id": args.request_id,
        "ruling_request_id": args.ruling_request_id, "ruling": args.ruling,
        "reason": args.reason or "", "conditions": args.conditions or "",
    }
    return _assistant_call(args, payload)


def assistant_advice(args: argparse.Namespace) -> int:
    payload = {"type": "assistant." + args.advice_action,
               "request_id": args.request_id or str(uuid.uuid4()),
               "body": Path(args.body_file).read_text(encoding="utf-8")}
    if args.advice_action == "advise":
        payload["work_item"] = args.work_item
    else:
        payload["ruling_request_id"] = args.ruling_request_id
    return _assistant_call(args, payload)


def _park_rpc(args: argparse.Namespace, *, command: str) -> int:
    config = load_config()
    from_stream_id = args.from_stream_id or discover_leader_stream_id_short(config)
    request: dict[str, object] = {
        "type": command,
        "stream_id": args.stream_id,
        "from_stream_id": from_stream_id,
    }
    if command in {"park", "unpark"}:
        request["reason"] = args.reason
    if command == "unpark" and getattr(args, "event_id", None):
        request["event_id"] = args.event_id
    try:
        response = asyncio.run(park_once(config, request, timeout=float(args.timeout)))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error(command, request.get("request_id") if isinstance(request.get("request_id"), str) else None, exc)
        _print_response(response)
        print(f"agent-orch {command}: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == f"{command}.ok" else 1


def park(args: argparse.Namespace) -> int:
    return _park_rpc(args, command="park")


def capacity_retry_control(args: argparse.Namespace) -> int:
    config = load_config()
    actor = args.from_stream_id or discover_leader_stream_id_short(config)
    payload = {"type": "capacity_retry.control", "action": args.action,
               "request_id": args.request_id or f"capacity-retry-{uuid.uuid4()}",
               "from_stream_id": actor}
    if args.all:
        payload["all"] = True
    else:
        if not args.generation:
            print("agent-orch capacity-retry: --generation is required for a seat", file=sys.stderr)
            return 2
        payload.update(target_stream_id=args.target, expected_session_generation=args.generation)
    try:
        reply = asyncio.run(capacity_retry_once(config, payload, timeout=args.timeout))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        reply, code, message = _direct_rpc_transport_error("capacity_retry.control", payload["request_id"], exc)
        _print_response(reply)
        print(f"agent-orch capacity-retry: {message}", file=sys.stderr)
        return code
    _print_response(reply)
    return 0 if reply.get("type") == "capacity_retry.control.ok" else 1


def unpark(args: argparse.Namespace) -> int:
    return _park_rpc(args, command="unpark")


def _coordination_request(args: argparse.Namespace, payload: dict[str, object], *, needs_actor: bool = True,
                          operator_ok: bool = False) -> int:
    config = load_config()
    actor = getattr(args, "from_stream_id", None) or discover_leader_stream_id_short(config)
    if needs_actor and not actor and not operator_ok:
        print("agent-orch coordination: validation failed: stream_id_unknown", file=sys.stderr)
        return 2
    if actor:
        payload["from_stream_id"] = actor
    # A seatless caller that may act as the operator goes out on the operator credential.
    send = operator_coordination_once if operator_ok and not actor else coordination_once
    try:
        response = asyncio.run(send(config, payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0)))
    except TimeoutError:
        guidance = _receipt_recovery_guidance(_receipt_recovery_for_payload(payload))
        print(
            "agent-orch coordination: timeout"
            + (f"; {guidance}" if guidance else " waiting for response"),
            file=sys.stderr,
        )
        return 67
    except PermissionError as exc:
        print(f"agent-orch coordination: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch coordination: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        guidance = _receipt_recovery_guidance(_receipt_recovery_for_payload(payload))
        print(
            f"agent-orch coordination: connection dropped: {exc}"
            + (f"; {guidance}" if guidance else ""),
            file=sys.stderr,
        )
        return 65
    print(json.dumps(response, separators=(",", ":")))
    return 0 if str(response.get("type") or "").endswith(".ok") else 1


def _ttl_expires_at(ttl_seconds: int | None) -> str | None:
    if ttl_seconds is None:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z")


def hold(args: argparse.Namespace) -> int:
    command = str(getattr(args, "hold_command", ""))
    if command == "acquire":
        payload: dict[str, object] = {
            "type": "coordination.hold.acquire",
            "resource": args.resource,
            "reason": args.reason,
        }
        if getattr(args, "owner", None):
            payload["owner"] = args.owner
        expires_at = _ttl_expires_at(getattr(args, "ttl", None))
        if expires_at:
            payload["expires_at"] = expires_at
        return _coordination_request(args, payload)
    if command == "release":
        target = str(args.resource)
        return _coordination_request(
            args,
            {
                "type": "coordination.hold.release",
                **({"hold_id": target} if re.fullmatch(r"hold-[0-9a-f]{32}", target) else {"resource": target}),
                "force": bool(getattr(args, "force", False)),
            },
        )
    if command == "list":
        return _coordination_request(
            args,
            {
                "type": "coordination.hold.list",
                **({"resource": args.resource} if getattr(args, "resource", None) else {}),
            },
            needs_actor=False,
        )
    print("agent-orch hold: unknown command", file=sys.stderr)
    return 2


def oblige(args: argparse.Namespace) -> int:
    expires_at = _ttl_expires_at(getattr(args, "expires_in", None))
    return _coordination_request(
        args,
        {
            "type": "coordination.obligation.create",
            "target_stream": args.stream,
            "text": args.text,
            **({"spec_id": args.spec_id} if getattr(args, "spec_id", None) else {}),
            **({"expires_at": expires_at} if expires_at else {}),
        },
    )


def obligation(args: argparse.Namespace) -> int:
    command = str(getattr(args, "obligation_command", ""))
    if command == "list":
        return _coordination_request(
            args,
            {
                "type": "coordination.obligation.list",
                **({"stream": args.stream} if getattr(args, "stream", None) else {}),
                **({"status": args.status} if getattr(args, "status", None) else {}),
            },
            needs_actor=False,
        )
    if command == "waive":
        return _coordination_request(
            args,
            {
                "type": "coordination.obligation.waive",
                "obligation_id": args.obligation_id,
                "reason": args.reason,
            },
        )
    print("agent-orch obligation: unknown command", file=sys.stderr)
    return 2


def _qa_request_fields(args: argparse.Namespace) -> dict[str, object]:
    return {key: getattr(args, key) for key in ("qa_spec_id", "qa_surface", "qa_cycle")
            if getattr(args, key, None) is not None}


def spec_issue(args: argparse.Namespace) -> int:
    command = str(getattr(args, "spec_issue_command", ""))
    if command in {"adjudicate", "diagnose", "show"}:
        payload = {"type": f"coordination.spec_issue.{command}",
                   "spec_id": args.spec_id, "surface": args.surface}
        for field in ("cycle", "report_id", "adjudicated_valid", "reason", "ruling_id",
                      "diagnosis_id", "diagnosis", "pivot"):
            if getattr(args, field, None) is not None:
                payload[field] = getattr(args, field)
        # A `--ruling` adjudication may come from the operator outside any seat.
        return _coordination_request(args, payload, needs_actor=command != "show",
                                     operator_ok=command == "adjudicate" and payload.get("ruling_id") is not None)
    if command == "list":
        return _coordination_request(
            args,
            {
                "type": "coordination.spec_issue.list",
                **({"stream": args.stream} if getattr(args, "stream", None) else {}),
            },
            needs_actor=False,
        )
    if command == "clear":
        return _coordination_request(
            args,
            {
                "type": "coordination.spec_issue.clear",
                "stream": args.stream,
                "spec_id": args.spec_id,
            },
        )
    print("agent-orch spec-issue: unknown command", file=sys.stderr)
    return 2


def _notify_button_actions(labels: list[str]) -> list[dict[str, object]]:
    actions: list[dict[str, object]] = []
    for index, label in enumerate(labels):
        text = str(label).strip()
        if not text:
            raise ValueError("--button labels must be non-empty")
        lowered = text.lower()
        if lowered in {"yes", "y", "true", "approve", "approved", "ok"}:
            choice = True
        elif lowered in {"no", "n", "false", "deny", "denied", "cancel"}:
            choice = False
        else:
            choice = index == 0
        actions.append(
            {
                "kind": "yes_no",
                "action_id": f"a{index}",
                "label": text,
                "choice": choice,
            }
        )
    return actions


def _notify_actions_from_args(args: argparse.Namespace) -> list[dict[str, object]]:
    if getattr(args, "actions", None):
        try:
            decoded = json.loads(args.actions)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--actions must be JSON: {exc}") from exc
        if not isinstance(decoded, list) or not all(isinstance(item, dict) for item in decoded):
            raise ValueError("--actions must be a JSON list of action objects")
        actions = [dict(item) for item in decoded]
    else:
        actions = _notify_button_actions(list(getattr(args, "button", None) or []))
    for index, action in enumerate(actions):
        action.setdefault("action_id", f"a{index}")
    return actions


def _notification_create_payload_from_args(
    args: argparse.Namespace, *, caller_stream_id: str | None
) -> dict[str, object]:
    producer = str(getattr(args, "producer", None) or caller_stream_id or "agent-orch")
    severity = str(getattr(args, "severity", None) or "info")
    ttl = getattr(args, "ttl", None)
    payload: dict[str, object] = {
        "type": "notification.create",
        "producer": producer,
        "severity": severity,
        "actions": [],
    }
    if caller_stream_id:
        payload["from_stream_id"] = caller_stream_id
    destination = getattr(args, "destination", None)
    if destination is not None:
        payload["destination"] = str(destination)
    if caller_stream_id == "amaterasu:wmi-pg-dailybackup" and (
        not getattr(args, "title", None)
        or not destination
        or not getattr(args, "dedup_key", None)
        or getattr(args, "message", None) is None
    ):
        raise ValueError("WMI backup notify requires --message, --title, --destination and --dedup-key")
    if getattr(args, "message", None) is not None:
        message = str(args.message)
        payload["title"] = str(getattr(args, "title", None) or message)
        if getattr(args, "title", None):
            payload["body"] = message
    else:
        ask = str(getattr(args, "ask", "") or "")
        payload["title"] = str(getattr(args, "title", None) or ask)
        payload["body"] = ask
        payload["actions"] = _notify_actions_from_args(args)
    if ttl is not None:
        payload["ttl_seconds"] = int(ttl)
    dedup_key = getattr(args, "dedup_key", None)
    if dedup_key:
        payload["dedup_key"] = str(dedup_key)
    if getattr(args, "message", None) is not None and getattr(args, "actions", None):
        payload["actions"] = _notify_actions_from_args(args)
    if getattr(args, "await_answer", False):
        if not caller_stream_id:
            raise ValueError("--await-answer requires a discoverable caller stream; pass --from")
        payload["answer_to_stream_id"] = caller_stream_id
    return payload


def notify(args: argparse.Namespace) -> int:
    try:
        config = load_config()
        caller_stream_id = getattr(args, "from_stream_id", None) or discover_leader_stream_id_short(config)
        if getattr(args, "resolve_dedup_key", None):
            resolve_dedup_key = str(args.resolve_dedup_key)
            producer = getattr(args, "producer", None)
            if not producer:
                producer = "agent_question.v1" if resolve_dedup_key.startswith("agent-question:") else "memory-cadence"
            producer = str(producer)
            timeout = float(getattr(args, "timeout", 30.0) or 30.0)
            response = asyncio.run(
                notification_resolve_by_dedup_once(
                    config,
                    {
                        "type": "notification.resolve_by_dedup",
                        "producer": producer,
                        "dedup_key": resolve_dedup_key,
                        "by": caller_stream_id or "system",
                    },
                    timeout=timeout,
                )
            )
            _print_response(response)
            return 0 if response.get("type") == "notification.resolve_by_dedup.ok" else 1
        payload = _notification_create_payload_from_args(args, caller_stream_id=caller_stream_id)
        timeout = float(getattr(args, "timeout", 30.0) or 30.0)
        create_response = asyncio.run(
            notification_create_once(config, payload, timeout=timeout)
        )
        if not (
            create_response.get("type") == "notification.create.ok"
            and isinstance(create_response.get("notification"), dict)
        ):
            _print_response(create_response)
            return 1
        if not getattr(args, "await_answer", False):
            _print_response(create_response)
            return 0
        notification = create_response["notification"]
        notification_id = str(notification.get("notification_id") or "")
        answer_response = asyncio.run(
            notification_await_once(config, notification_id, timeout=timeout)
        )
        if answer_response.get("type") == "notification.await.ok" and isinstance(
            answer_response.get("answer"), dict
        ):
            print(json.dumps(answer_response["answer"], separators=(",", ":")))
            return 0
        _print_response(answer_response)
        return 1
    except ValueError as exc:
        print(f"agent-orch notify: validation failed: {exc}", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error(
            "notification", None, exc
        )
        _print_response(response)
        print(f"agent-orch notify: {message}", file=sys.stderr)
        return exit_code


def investigation(args: argparse.Namespace) -> int:
    command = str(getattr(args, "investigation_command", ""))
    try:
        config = load_config()
        timeout = float(getattr(args, "timeout", 30.0) or 30.0)
        if command == "decide":
            decision: dict[str, object] = {"decision": args.decision}
            if getattr(args, "rationale", None):
                decision["rationale"] = args.rationale
            if getattr(args, "proposed_fix", None):
                decision["proposed_fix"] = args.proposed_fix
            if getattr(args, "affected_subsystem", None):
                decision["affected_subsystem"] = args.affected_subsystem
            if getattr(args, "question_id", None):
                decision["question_id"] = args.question_id
            response = asyncio.run(
                investigation_once(
                    config,
                    {
                        "type": "investigation.decide",
                        "investigation_id": args.investigation_id,
                        "decision": decision,
                    },
                    timeout=timeout,
                )
            )
            _print_response(response)
            return 0 if response.get("type") == "investigation.decide.ok" else 1
        if command == "list":
            payload: dict[str, object] = {"type": "investigation.list"}
            if getattr(args, "status", None):
                payload["statuses"] = list(args.status)
            response = asyncio.run(investigation_once(config, payload, timeout=timeout))
            _print_response(response)
            return 0 if response.get("type") == "investigation.list.ok" else 1
        if command == "drain":
            response = asyncio.run(
                investigation_once(config, {"type": "investigation.drain"}, timeout=timeout)
            )
            _print_response(response)
            return 0 if response.get("type") == "investigation.drain.ok" else 1
        if command == "split":
            response = asyncio.run(
                investigation_once(
                    config,
                    {
                        "type": "investigation.split",
                        "investigation_id": args.investigation_id,
                        "event_id": args.event_id,
                    },
                    timeout=timeout,
                )
            )
            _print_response(response)
            return 0 if response.get("type") == "investigation.split.ok" else 1
        print("agent-orch investigation: unknown command", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("investigation", None, exc)
        _print_response(response)
        print(f"agent-orch investigation: {message}", file=sys.stderr)
        return exit_code


def nexus(args: argparse.Namespace) -> int:
    command = str(getattr(args, "nexus_command", ""))
    try:
        config = load_config()
        timeout = float(getattr(args, "timeout", 30.0) or 30.0)
        if command == "list":
            payload: dict[str, object] = {"type": "nexus.list", "all": bool(args.all)}
            if args.scope:
                if ":" not in args.scope:
                    raise ValueError("--scope must be scope_type:scope_key")
                scope_type, scope_key = args.scope.split(":", 1)
                payload["scope"] = {"scope_type": scope_type, "scope_key": scope_key}
            response = asyncio.run(
                nexus_once(config, payload, timeout=timeout)
            )
        elif command == "context":
            payload = {"type": "nexus.context"}
            if args.since is not None:
                payload["since"] = args.since
            response = asyncio.run(nexus_once(config, payload, timeout=timeout))
        elif command == "updates":
            payload = {"type": "nexus.updates"}
            if args.since is not None:
                payload["since"] = args.since
            if args.ack_revision is not None:
                payload["ack_revision"] = args.ack_revision
            response = asyncio.run(nexus_once(config, payload, timeout=timeout))
        elif command == "metrics":
            response = asyncio.run(nexus_once(config, {"type": "nexus.metrics"}, timeout=timeout))
        elif command == "inspect":
            response = asyncio.run(
                nexus_once(
                    config,
                    {"type": "nexus.inspect", "identifier": args.identifier},
                    timeout=timeout,
                )
            )
        elif command in {"register", "unregister", "claim", "release", "resolve", "archive"}:
            payload: dict[str, object] = {
                "type": f"nexus.{command}",
                "domain_id": args.domain_id,
            }
            if command == "register":
                payload["mode"] = args.mode
            if command in {"release", "resolve", "archive"} and getattr(args, "epoch", None) is not None:
                payload["epoch"] = args.epoch
            if command == "claim":
                payload["override"] = bool(args.override)
                if args.confirmation_token:
                    payload["confirmation_token"] = args.confirmation_token
            response = asyncio.run(nexus_once(config, payload, timeout=timeout))
        elif command == "route":
            payload = {
                "type": "nexus.route",
                "domain_id": args.domain_id or "",
                "kind": args.kind,
                "message": args.message,
            }
            if bool(getattr(args, "auto", False)):
                payload["auto"] = True
            if getattr(args, "scope", None):
                if ":" not in args.scope:
                    raise ValueError("--scope must be scope_type:scope_key")
                scope_type, scope_key = args.scope.split(":", 1)
                payload["scope"] = {"scope_type": scope_type, "scope_key": scope_key}
            if args.route_id:
                payload["route_id"] = args.route_id
            response = asyncio.run(nexus_once(config, payload, timeout=timeout))
        elif command == "declare":
            bindings = []
            for raw in args.binding or []:
                if ":" not in raw:
                    raise ValueError("--binding must be scope_type:scope_key")
                scope_type, scope_key = raw.split(":", 1)
                bindings.append({"scope_type": scope_type, "scope_key": scope_key})
            definition = {
                "schema_version": 1,
                "id": args.domain_id,
                "title": args.title,
                "charter": args.charter,
                "parent_id": args.parent,
                "audience": args.audience,
                "bindings": bindings,
                "spawn_profile": {
                    "role": "nexus",
                    "visibility": "visible",
                    "provider": args.provider,
                    **({"host": args.host} if args.host else {}),
                },
                "aliases": list(args.alias or []),
            }
            payload = {"type": "nexus.declare", "definition": definition}
            if args.epoch is not None:
                payload["epoch"] = args.epoch
            if args.confirm_distinct:
                payload["confirm_distinct"] = True
            response = asyncio.run(nexus_once(config, payload, timeout=timeout))
        else:
            print("agent-orch nexus: unknown command", file=sys.stderr)
            return 2
        _print_response(response)
        return 0 if response.get("type") == f"nexus.{command}.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("nexus", None, exc)
        _print_response(response)
        print(f"agent-orch nexus: {message}", file=sys.stderr)
        return exit_code


def repo(args: argparse.Namespace) -> int:
    command = str(getattr(args, "repo_command", ""))
    try:
        config = load_config()
        timeout = float(getattr(args, "timeout", 30.0) or 30.0)
        payload: dict[str, object] = {"type": f"repo.{command}"}
        if command in {"register", "refresh"}:
            machine = args.machine or config.host_id
            facts = _repo_facts(args.path) if machine == config.host_id else {}
            payload.update({
                "path": args.path,
                "remote": facts.get("remote"),
                "local_id": args.local_id,
                "branch": facts.get("branch"),
                "head": facts.get("head"),
                "upstream": facts.get("upstream"),
                "machine": machine,
                "source": "local_probe" if machine == config.host_id else "remote_probe",
            })
            if args.spec_id is not None:
                payload["spec_ids"] = list(args.spec_id)
            if args.intent is not None:
                payload["intent"] = args.intent
        elif command == "release":
            payload["registration_id"] = args.registration_id
        elif command == "list":
            payload.update({"mine": bool(args.mine), "machine": args.machine, "active": bool(args.active)})
        elif command == "who":
            payload["repo_id"] = args.repo_id
        elif command == "history":
            payload.update({"repo_id": args.repo_id, "machine": args.machine, "spec_id": args.spec_id, "since": args.since})
        elif command == "context":
            payload.update({"identifier": args.identifier, "machine": args.machine})
        elif command == "metrics":
            pass
        else:
            print("agent-orch repo: unknown command", file=sys.stderr)
            return 2
        response = asyncio.run(repo_once(config, payload, timeout=timeout))
        _print_response(response)
        return 0 if response.get("type") == f"repo.{command}.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("repo", None, exc)
        _print_response(response)
        print(f"agent-orch repo: {message}", file=sys.stderr)
        return exit_code


def _repo_facts(path: str) -> dict[str, str | None]:
    """Collect only Git identity facts locally; never read file contents."""
    worktree = Path(path).expanduser().resolve()
    if not worktree.is_dir():
        raise ValueError("repo path is not a directory")

    def git(*args: str) -> str | None:
        result = subprocess.run(["git", "-C", str(worktree), *args], capture_output=True, text=True, check=False)
        value = result.stdout.strip()
        return value or None

    if git("rev-parse", "--is-inside-work-tree") != "true":
        raise ValueError("repo path is not a Git worktree")
    return {
        "remote": git("config", "--get", "remote.origin.url"),
        "branch": git("symbolic-ref", "--quiet", "--short", "HEAD"),
        "head": git("rev-parse", "HEAD"),
        "upstream": git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"),
    }


def _card_blob_uploader(args: argparse.Namespace):
    """Upload one picture for a typed card and return its blob sha."""
    config = load_config()
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)

    def upload(data: bytes) -> str:
        reply = asyncio.run(upload_blob_once(config, data, timeout=timeout))
        if reply.get("type") != "upload_blob.ok":
            raise RuntimeError(f"blob upload failed: {reply.get('error_code') or reply.get('type')}")
        return str(reply["blob_sha"])

    return upload


def _report_reader(args: argparse.Namespace, caller_stream_id: str | None):
    """Read a report row for a report review card by the rule of `agent-orch asset comments`."""
    config = load_config()
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)

    def read(asset_id: str, session: str | None) -> dict:
        try:
            payload = _asset_session_payload_from_args(
                argparse.Namespace(session=session, spec_id=getattr(args, "spec_id", None)),
                caller_stream_id=caller_stream_id, require_stream_id=not bool(getattr(args, "spec_id", None)))
        except ValueError as exc:
            raise prompt_protocol.PromptValidationError(f"{exc}; give --report-session") from exc
        payload.update({"type": "asset.get", "asset_id": asset_id})
        reply = asyncio.run(asset_get_once(config, payload, timeout=timeout))
        if reply.get("type") != "asset.get.ok":
            code = reply.get("error_code") or reply.get("error") or reply.get("type")
            raise prompt_protocol.PromptValidationError(
                f"report {asset_id} could not be read on this host ({code}); nothing was asked")
        return dict(reply.get("asset") or {})

    return read


def _prompt_envelope_from_args(args: argparse.Namespace, *, with_card: bool = True) -> dict[str, object]:
    producer_stream_id = (
        getattr(args, "from_stream_id", None)
        or os.environ.get("PENTACLE_STREAM_ID")
        or os.environ.get("AGENT_ORCH_STREAM_ID")
    )
    raw_options: list[prompt_protocol.PromptOption] = []
    for kind, raw in list(getattr(args, "prompt_options", None) or []):
        if kind == "json":
            raw_options.append(prompt_protocol.parse_option_json(raw))
        else:
            raw_options.append(prompt_protocol.parse_option(raw))
    response_mode = str(getattr(args, "response_mode", "single_choice") or "single_choice")
    card = None
    if with_card:
        if question_card_cli.wants_card(args):
            card, raw_options = question_card_cli.build_card(
                args, raw_options, response_mode=response_mode, upload=_card_blob_uploader(args),
                read_report=_report_reader(args, producer_stream_id))
    else:
        # The inline fallback keeps today's fields: no card, no card-only option keys.
        raw_options = [dataclasses.replace(option, extras=None) for option in raw_options]
        if getattr(args, "report_asset", None) and not raw_options:
            # A report review's answers stay answerable as plain options.
            raw_options = question_card_cli.report_options()
    envelope = prompt_protocol.build_envelope(
        title=str(getattr(args, "title", "") or ""),
        body=str(getattr(args, "body", "") or ""),
        context=getattr(args, "context", None),
        response_mode=response_mode,
        raw_options=raw_options,
        card=card,
        question_id=getattr(args, "question_id", None),
        producer_stream_id=producer_stream_id,
        producer_provider=getattr(args, "provider", None),
        spec_id=getattr(args, "spec_id", None),
        dedup_key=getattr(args, "dedup_key", None),
        ttl_seconds=getattr(args, "ttl", None),
        allow_custom=bool(getattr(args, "allow_custom", False)),
    )
    try:
        context = json.loads(str(envelope.get("context") or ""))
    except ValueError:
        context = None
    if isinstance(context, dict) and context.get("schema") == "HandoffModelChangeApprovalV1":
        envelope["dedup_key"] = None
    return envelope


def secret_run_command(args: argparse.Namespace) -> int:
    return secret_cli.run_command(args)


def secret_list_command(args: argparse.Namespace) -> int:
    return secret_cli.list_command(args)


def secret_show_command(args: argparse.Namespace) -> int:
    from . import secret_show_cli
    return secret_show_cli.show_command(args, ask_once=prompt_ask_once,
                                        load_config=load_config, credential_unavailable=ServiceCredentialUnavailable)


def _is_secret_card_ask(args: argparse.Namespace) -> bool:
    return getattr(args, "subkind", None) == "secret" or any(
        getattr(args, key, None) for key in question_card_cli.SECRET_FLAGS)


def _superseded_question_id(args: argparse.Namespace) -> str | None:
    supersedes = getattr(args, "supersedes", None)
    if supersedes is None:
        return None
    if not supersedes.strip():
        raise prompt_protocol.PromptValidationError("--supersedes requires the previous question ID")
    previous = prompt_protocol.normalize_question_id(supersedes)
    # Named now, so the comparison holds for the ID this ask will carry.
    args.question_id = prompt_protocol.normalize_question_id(getattr(args, "question_id", None))
    if previous == args.question_id:
        raise prompt_protocol.PromptValidationError("--supersedes requires a different question ID")
    return previous


def prompt_ask(args: argparse.Namespace) -> int:
    envelope = None
    durable = None
    ruling_request_id = None
    try:
        # Both the previous ID and the card are checked before any picture is uploaded.
        previous = _superseded_question_id(args)
        envelope = _prompt_envelope_from_args(args)
        warning = question_card_cli.no_own_answer_warning(envelope.get("card"))
        if warning and getattr(args, "allow_custom", False):
            print(f"agent-orch prompt ask: warning: {warning}", file=sys.stderr)
        if getattr(args, "home_message", None):
            envelope["home_message_ids"] = args.home_message
        if getattr(args, "home_person", None):
            envelope["home_people"] = args.home_person
        payload = {"type": "prompt.ask", "envelope": envelope,
                   "actions": prompt_protocol.notification_actions(envelope), "severity": "info"}
        if previous is not None:
            payload["supersedes_question_id"] = previous
        if getattr(args, "thread_id", None) is not None:
            payload["thread_id"] = args.thread_id
        config = load_config()
        timeout = float(getattr(args, "timeout", 30.0) or 30.0)
        deadline = time.monotonic() + timeout
        response = asyncio.run(prompt_ask_once(config, payload, timeout=timeout))
        if response.get("type") in {"prompt.ask.held", "prompt.ask.ruled", "prompt.ask.ok"}:
            durable = response
            ruling_request_id = response.get("ruling_request_id")
        kind = response.get("type")
        if kind == "prompt.ask.ruled":
            print(json.dumps(response, separators=(",", ":")))
            return 76
        if kind == "prompt.ask.held" and not getattr(args, "await_answer", False):
            print(json.dumps(response, separators=(",", ":")))
            return 75
        # A question routed to the front desk has no ruling to wait on.
        while kind == "prompt.ask.held" and not response.get("routed_to") and time.monotonic() < deadline:
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            status = asyncio.run(prompt_status_once(config, str(envelope["question_id"]), timeout=remaining))
            if status.get("type") != "prompt.status.ok":
                raise RuntimeError(str(status.get("error_code") or "status_failed"))
            if status.get("state") == "held":
                response = {"type": "prompt.ask.held", **{k: v for k, v in status.items() if k not in {"type", "state", "ok", "request_id"}}}
                if status.get("ruling_state") in {"denied", "revised", "withdrawn", "release_blocked"}:
                    response["type"] = "prompt.ask.ruled"
                durable = response
            else:
                response = asyncio.run(prompt_ask_once(config, payload, timeout=max(0.01, deadline - time.monotonic())))
                durable = response
            kind = response.get("type")
        if kind == "prompt.ask.held":
            print(json.dumps(response, separators=(",", ":")))
            return 75
        if kind == "prompt.ask.ruled":
            print(json.dumps(response, separators=(",", ":")))
            return 76
        if kind != "prompt.ask.ok":
            error_code = str(response.get("error_code") or response.get("error") or "prompt_publish_failed")
            print(json.dumps(response, separators=(",", ":")))
            return 2 if error_code == "prompt_invalid" else 1
        notice_delivery = response.get("notice_delivery") if isinstance(response.get("notice_delivery"), dict) else None
        notice_target = str(response.get("to_stream_id") or (notice_delivery or {}).get("to_stream_id") or "")
        if notice_target and not (notice_delivery is not None and _notice_delivery_is_authoritative(notice_delivery, to_stream_id=notice_target)):
            print(json.dumps(response, separators=(",", ":")))
            print("agent-orch prompt ask: live-session notice not delivered: "
                  f"{(notice_delivery or {}).get('error_code') or (notice_delivery or {}).get('delivery_status') or 'missing_notice_delivery'} "
                  f"to {notice_target} correlation {(notice_delivery or {}).get('tell_id') or 'unknown'}; reconcile with prompt status", file=sys.stderr)
            return 1
        if not getattr(args, "await_answer", False):
            print(json.dumps(response, separators=(",", ":")))
            return 0
        question = response.get("question") if isinstance(response.get("question"), dict) else {}
        notification_id = str(question.get("notification_id") or "")
        if not notification_id:
            print(json.dumps(response, separators=(",", ":")))
            return 1
        remaining = deadline - time.monotonic()
        waited = asyncio.run(notification_await_once(config, notification_id, timeout=remaining)) if remaining > 0 else {"type": "notification.await.timeout"}
        if waited.get("type") == "notification.await.timeout":
            print(json.dumps({**response, "answer": None, "awaited": False}, separators=(",", ":")))
            return 0
        if waited.get("type") != "notification.await.ok":
            print(json.dumps(waited, separators=(",", ":")))
            return 1
        status = asyncio.run(prompt_status_once(config, str(envelope["question_id"]), timeout=max(0.01, deadline - time.monotonic())))
        print(json.dumps(status, separators=(",", ":")))
        return 0 if status.get("type") == "prompt.status.ok" else 1
    except prompt_protocol.PromptValidationError as exc:
        print(json.dumps({"type": "prompt.error", "ok": False, "error_code": "prompt_invalid", "error": "prompt_invalid", "message": str(exc)}, separators=(",", ":")))
        print(f"agent-orch prompt ask: validation failed: {exc}", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        if durable is not None and envelope is not None:
            print(json.dumps({"type": durable.get("type"), "question_id": envelope["question_id"],
                "ruling_request_id": durable.get("ruling_request_id") or ruling_request_id, "wait_error": str(exc),
                "reconcile": f"agent-orch prompt status {envelope['question_id']}"}, separators=(",", ":")))
            return 75
        if _is_secret_card_ask(args) or (envelope or {}).get("card", {}).get("subkind") == "secret":
            # Never the inline fallback: it would ask for the secret in a chat.
            print(json.dumps({"type": "prompt.error", "ok": False, "error_code": "secret_unavailable",
                              "error": "secret_unavailable",
                              "message": "the daemon could not be reached; nothing was asked. Try again later; "
                                         "never ask for a secret in a chat"}, separators=(",", ":")))
            print("agent-orch prompt ask: the daemon could not be reached; the secret card was not asked",
                  file=sys.stderr)
            return 1
        if (getattr(args, "thread_id", None) is not None
                or getattr(args, "supersedes", None) is not None
                or question_card_cli.has_plan(args)):
            # An inline retry would lose the thread, replacement ID or plan revision.
            response, exit_code, _ = _direct_rpc_transport_error("prompt", None, exc)
            if envelope:
                response["question_id"] = envelope["question_id"]
            _print_response(response)
            return exit_code
        envelope = prompt_protocol.without_card(envelope) if envelope else _prompt_envelope_from_args(args, with_card=False)
        response, _exit_code, message = _direct_rpc_transport_error("prompt", None, exc)
        fallback = prompt_protocol.fallback_response(envelope, error_code=str(response.get("error_code") or response.get("error") or "daemon_unreachable"), message=message)
        print(json.dumps(fallback, separators=(",", ":")))
        print(fallback["inline_prompt"], file=sys.stderr)
        return 0


def prompt_status(args: argparse.Namespace) -> int:
    try:
        response = asyncio.run(
            prompt_status_once(
                load_config(),
                args.question_id,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response.get("type") == "prompt.status.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("prompt", None, exc)
        response["question_id"] = args.question_id
        print(json.dumps(response, separators=(",", ":")))
        print(f"agent-orch prompt status: {message}", file=sys.stderr)
        return exit_code


def prompt_answer(args: argparse.Namespace) -> int:
    # Canonical answer payload (D3): {question_id, selections?: [str], text?: str}.
    # A choice takes selections and/or text; free text takes text only.
    selections = list(getattr(args, "selection", None) or [])
    text = getattr(args, "text", None)
    if not selections and (text is None or not str(text).strip()):
        print(
            "agent-orch prompt answer: provide --select and/or --text",
            file=sys.stderr,
        )
        return 2
    payload: dict[str, object] = {
        "type": "prompt.answer",
        "question_id": args.question_id,
    }
    claimed_by = getattr(args, "by", None)
    if claimed_by:
        payload["by"] = claimed_by
    if selections:
        payload["selections"] = selections
    if text is not None:
        payload["text"] = text
    source = getattr(args, "source_message_id", None)
    if source is not None:
        payload["source_message_id"] = source
    revision = getattr(args, "plan_revision", None)
    if revision is not None:
        payload["plan_revision"] = revision
    try:
        response = asyncio.run(
            prompt_answer_once(
                load_config(),
                payload,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response.get("type") == "prompt.answer.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("prompt", None, exc)
        response["question_id"] = args.question_id
        print(json.dumps(response, separators=(",", ":")))
        print(f"agent-orch prompt answer: {message}", file=sys.stderr)
        return exit_code


_QUESTION_GUARD_FLAGS = {"question_id": "--question-id", "question_permit_value": "--permit-option",
                         "question_confirm_token": "--confirm-token"}


def _blank_question_guard_flags(args: argparse.Namespace) -> str:
    """The first guard flag given empty or blank, or a guard term given without --question-id."""
    for attr, flag in _QUESTION_GUARD_FLAGS.items():
        value = getattr(args, attr, None)
        if value is not None and not str(value).strip():
            return flag
    if getattr(args, "question_id", None) is None and any(
            getattr(args, attr, None) is not None for attr in _QUESTION_GUARD_FLAGS):
        return "--question-id"
    return ""


def _question_guard_fields(args: argparse.Namespace) -> dict[str, str]:
    """Bind this start to one open question; only fields the caller set are sent.
    ``spawn`` refuses a blank flag first, so a set flag is never dropped here."""
    return {attr: str(getattr(args, attr)) for attr in _QUESTION_GUARD_FLAGS if getattr(args, attr, None) is not None}


def prompt_disposition(args: argparse.Namespace) -> int:
    """Record the asking owner's permit or deny of one bound action for a saved prose answer."""
    payload: dict[str, object] = {
        "type": "prompt.disposition", "question_id": args.question_id,
        "source_message_id": args.source_message_id, "action_sha256": args.action_sha256,
        "decision": args.decision, "reason": args.reason,
    }
    try:
        response = asyncio.run(prompt_disposition_once(
            load_config(), payload, timeout=float(getattr(args, "timeout", 30.0) or 30.0)))
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response.get("type") == "prompt.disposition.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("prompt", None, exc)
        response["question_id"] = args.question_id
        print(json.dumps(response, separators=(",", ":")))
        print(f"agent-orch prompt disposition: {message}", file=sys.stderr)
        return exit_code


def voice_answer_answer(args: argparse.Namespace) -> int:
    # Binding-scoped answer for a voice take (voice_answers.v1): the daemon accepts it only from
    # the seat bound to the assistant thread, for a question in that recording's binding.
    selections = list(getattr(args, "selection", None) or [])
    text = getattr(args, "text", None)
    if not selections and (text is None or not str(text).strip()):
        print(
            "agent-orch voice-answer answer: provide --select and/or --text",
            file=sys.stderr,
        )
        return 2
    payload: dict[str, object] = {
        "type": "voice_answer.answer",
        "recording_id": args.recording_id,
        "question_id": args.question_id,
    }
    if selections:
        payload["selections"] = selections
    if text is not None:
        payload["text"] = text
    if args.plan_revision is not None:
        payload["plan_revision"] = args.plan_revision
    try:
        response = asyncio.run(
            voice_answer_once(
                load_config(),
                payload,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response.get("type") == "voice_answer.answer.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("voice_answer", None, exc)
        response["recording_id"] = args.recording_id
        response["question_id"] = args.question_id
        print(json.dumps(response, separators=(",", ":")))
        print(f"agent-orch voice-answer answer: {message}", file=sys.stderr)
        return exit_code


def prompt_cancel(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {
        "type": "prompt.cancel",
        "question_id": args.question_id,
    }
    claimed_by = getattr(args, "by", None)
    if claimed_by:
        payload["by"] = claimed_by
    if getattr(args, "note", None) is not None:
        payload["note"] = args.note
    try:
        response = asyncio.run(
            prompt_cancel_once(
                load_config(),
                payload,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response.get("type") == "prompt.cancel.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("prompt", None, exc)
        response["question_id"] = args.question_id
        print(json.dumps(response, separators=(",", ":")))
        print(f"agent-orch prompt cancel: {message}", file=sys.stderr)
        return exit_code


def prompt_snooze(args: argparse.Namespace) -> int:
    if args.until is not None and len(args.until) != 1:
        print("agent-orch prompt snooze: provide --until once", file=sys.stderr)
        return 2
    payload = {"type": "prompt.snooze", "question_id": args.question_id,
               "until": None if args.clear else args.until[0]}
    try:
        response = asyncio.run(prompt_snooze_once(load_config(), payload, timeout=args.timeout))
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response.get("type") == "prompt.snooze.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("prompt", None, exc)
        response["question_id"] = args.question_id
        print(json.dumps(response, separators=(",", ":")))
        print(f"agent-orch prompt snooze: {message}", file=sys.stderr)
        return exit_code


def prompt_list(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {"type": "prompt.list"}
    if getattr(args, "from_stream_id", None):
        payload["producer_stream_id"] = args.from_stream_id
    if getattr(args, "spec_id", None):
        payload["spec_id"] = args.spec_id
    if getattr(args, "open", False):
        payload["open"] = True
    if getattr(args, "limit", None) is not None:
        payload["limit"] = args.limit
    try:
        response = asyncio.run(
            prompt_list_once(
                load_config(),
                payload,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response.get("type") == "prompt.list.ok" else 1
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("prompt", None, exc)
        print(json.dumps(response, separators=(",", ":")))
        print(f"agent-orch prompt list: {message}", file=sys.stderr)
        return exit_code


def triage_scan_publish(args: argparse.Namespace) -> int:
    memory_root = Path(args.memory_root).expanduser()
    items = triage.discover_items(memory_root)
    published: list[dict[str, object]] = []
    config = None if getattr(args, "dry_run", False) else load_config()
    answer_to_stream_id = getattr(args, "answer_to_stream_id", None)
    if not getattr(args, "dry_run", False):
        answer_to_stream_id = answer_to_stream_id or discover_leader_stream_id_short(config)
        if not answer_to_stream_id:
            raise ValueError("triage scan-publish requires a discoverable answer route; pass --answer-to-stream-id")
    limit = int(getattr(args, "limit", 20) or 20)
    for item in items:
        if len(published) >= limit:
            break
        state = triage.ensure_state(item, write=not getattr(args, "dry_run", False))
        if not triage.item_is_publishable(item, state):
            continue
        payload = triage.notification_payload(item, state, answer_to_stream_id=answer_to_stream_id)
        if getattr(args, "dry_run", False):
            response = {"type": "dry_run", "notification": payload}
        else:
            response = asyncio.run(
                notification_create_once(config, payload, timeout=float(getattr(args, "timeout", 30.0)))
            )
            if response.get("type") == "notification.create.ok":
                state["last_notified_at"] = triage.utc_now()
                triage.write_json(item.triage_path, state)
        published.append({"spec_id": item.spec_id, "state": state, "response": response})
    print(json.dumps({"published": published}, separators=(",", ":")))
    return 0


def _answer_action_and_spec(answer: dict[str, object]) -> tuple[str, str | None]:
    value = answer.get("value")
    if isinstance(value, dict):
        spec_id = value.get("spec_id")
        action = value.get("action")
        target_spec_id = value.get("target_spec_id")
        if not isinstance(action, str) or not action:
            raise ValueError("triage answer value object must contain action")
        if action == "merge":
            if not isinstance(target_spec_id, str) or not target_spec_id:
                raise ValueError("triage merge answer value object must contain target_spec_id")
            action_value = f"merge:{target_spec_id}"
        else:
            action_value = action
        return action_value, spec_id if isinstance(spec_id, str) and spec_id else None
    if isinstance(value, str) and value:
        return value, None
    action_id = answer.get("action_id")
    if isinstance(action_id, str) and action_id:
        if action_id in {"keep", "defer", "deprecate"}:
            return action_id, None
        if action_id.startswith("merge-"):
            return "merge:" + action_id.removeprefix("merge-"), None
    raise ValueError("answer must contain a triage action value or known action_id")


def triage_apply_answer(args: argparse.Namespace) -> int:
    memory_root = Path(args.memory_root).expanduser()
    if getattr(args, "answer_json", None):
        answer = json.loads(args.answer_json)
        if not isinstance(answer, dict):
            raise ValueError("--answer-json must decode to an object")
        action_value, answer_spec_id = _answer_action_and_spec(answer)
    else:
        action_value = str(args.action)
        answer_spec_id = None
    spec_id = getattr(args, "spec_id", None) or answer_spec_id
    if not spec_id:
        raise ValueError("--spec-id is required unless --answer-json value contains spec_id")
    state = triage.apply_action(
        memory_root,
        spec_id=str(spec_id),
        action_value=action_value,
        decided_by=str(args.decided_by),
        reason=getattr(args, "reason", None),
        defer_until=getattr(args, "defer_until", None),
    )
    print(json.dumps(state, separators=(",", ":")))
    return 0



def _asset_publish_payload_from_args(
    args: argparse.Namespace, *, caller_stream_id: str | None
) -> dict[str, object]:
    session_stream_id = str(getattr(args, "session", None) or caller_stream_id or "")
    if not session_stream_id:
        raise ValueError("--session is required when caller stream discovery fails")
    content_path = Path(str(getattr(args, "content_file", "")))
    try:
        raw_body = content_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"--content-file must be UTF-8 text: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"--content-file is unreadable: {exc}") from exc
    content_type = str(getattr(args, "content_type", "") or "")
    thread_id = getattr(args, "thread_id", None)
    if thread_id is not None and (content_type != "report" or session_stream_id != caller_stream_id):
        raise ValueError("--thread-id requires a report published by the current seat")
    body = validate_asset_payload(content_type, raw_body)
    payload: dict[str, object] = {
        "type": "asset.publish",
        "stream_id": session_stream_id,
        "from_stream_id": session_stream_id,
        "producer": caller_stream_id or session_stream_id,
        "title": str(getattr(args, "title", "") or ""),
        "content_type": content_type,
        "body": body,
        "tags": normalize_tags(getattr(args, "tags", None)),
    }
    asset_id = getattr(args, "asset_id", None)
    if asset_id:
        payload["asset_id"] = str(asset_id)
    spec_id = getattr(args, "spec_id", None)
    if spec_id:
        payload["spec_id"] = str(spec_id)
    if thread_id is not None:
        payload["thread_id"] = thread_id
    return payload


def _asset_comment_public_view(comment: object) -> dict[str, object]:
    if not isinstance(comment, dict):
        return {
            "comment_id": "",
            "section_id": "",
            "block_id": "",
            "run_index": None,
            "excerpt": None,
            "body": "",
            "author": "",
            "created_at": "",
            "resolved": False,
            "resolution_note": None,
        }
    return {
        "comment_id": comment.get("comment_id") or "",
        "section_id": comment.get("section_id") or "",
        "block_id": comment.get("block_id") or "",
        "run_index": comment.get("run_index"),
        "excerpt": comment.get("excerpt"),
        "body": comment.get("body") or "",
        "author": comment.get("author") or "",
        "created_at": comment.get("created_at") or "",
        "resolved": bool(comment.get("resolved")),
        "resolution_note": comment.get("resolution_note"),
    }


def _asset_session_payload_from_args(
    args: argparse.Namespace,
    *,
    caller_stream_id: str | None,
    require_stream_id: bool,
) -> dict[str, object]:
    payload: dict[str, object] = {}
    stream_id = str(getattr(args, "session", None) or caller_stream_id or "")
    if stream_id:
        payload["stream_id"] = stream_id
    elif require_stream_id:
        raise ValueError("--session is required when caller stream discovery fails")
    if caller_stream_id:
        payload["from_stream_id"] = caller_stream_id
    spec_id = getattr(args, "spec_id", None)
    if spec_id:
        payload["spec_id"] = str(spec_id)
    return payload


def dashboard(args: argparse.Namespace) -> int:
    command = args.dashboard_command
    try:
        config = load_config()
        caller = discover_leader_stream_id_short(config)
        if not caller and command != "transfer-owner":
            raise ValueError("authenticated internal seat identity is required")
        verb = "dashboard.owner.transfer" if command == "transfer-owner" else f"dashboard.{command}"
        payload = {"type": verb}
        if caller:
            payload["from_stream_id"] = caller
        if command == "transfer-owner":
            payload.update(to_stream_id=args.to_stream, target_generation=args.target_generation,
                           expected_owner=args.expected_owner, reason=args.reason)
        elif command == "visibility":
            payload["person"] = args.person
            if args.hide is not None or args.all:
                payload["hidden_boards"] = args.hide or []
        else:
            payload["id"] = args.id
        if command == "add":
            payload.update(title=args.title, url=args.url)
            if args.order is not None: payload["order"] = args.order
            if args.hidden is not None: payload["hidden"] = args.hidden
        response = asyncio.run(dashboard_once(config, payload, timeout=args.timeout))
        _print_response(response)
        return 0 if response.get("type") == f"{verb}.ok" else 1
    except PermissionError:
        _print_response({"type": "dashboard.error", "error_code": "dashboard_unauthorized"})
        return 1
    except TimeoutError:
        _print_response({"type": "dashboard.error", "error_code": "dashboard_timeout"})
        return 1
    except ValueError as exc:
        _print_response({"type":"dashboard.error", "error_code":"dashboard_invalid", "error":str(exc)})
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("dashboard", None, exc)
        _print_response(response)
        print(f"agent-orch dashboard: {message}", file=sys.stderr)
        return exit_code


def _print_asset_review(review: dict) -> None:
    print(f"{review['stream_id']} {review['asset_id']} revision={review['revision']} schema_version=2")
    for field in ("accepted", "needs_operator"):
        print(f"{field}=" + ", ".join(review[field]))
    for comment in review["comments"]:
        print(f"section={comment['section_id']} block={comment['block_id']} part={comment['part']} "
              f"waits_on={comment['waits_on']} excerpt={comment['excerpt']}")
        for entry in [comment, *comment["replies"]]:
            prefix = "  " if entry is not comment else ""
            print(f"{prefix}{entry['comment_id']} {entry['created_at']} {entry['author']} "
                  f"sent_revision={entry['sent_revision']} {entry['text']}")


def asset(args: argparse.Namespace) -> int:
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    command = getattr(args, "asset_command", None) or "publish"
    try:
        if command != "publish" and getattr(args, "thread_id", None) is not None:
            raise ValueError("--thread-id is only available for asset publish")
        config = load_config()
        caller_stream_id = discover_leader_stream_id_short(config)
        if command == "health":
            response = asyncio.run(asset_health_once(config, {"type": "asset.health"}, timeout=timeout))
            _print_response(response)
            return 0 if response.get("type") == "asset.health.ok" else 1
        if command in {"list", "get"}:
            spec_only_list = (
                command == "list"
                and bool(getattr(args, "spec_id", None))
                and not bool(getattr(args, "session", None))
            )
            require_stream_id = not bool(getattr(args, "spec_id", None))
            payload = _asset_session_payload_from_args(
                args,
                caller_stream_id=caller_stream_id,
                require_stream_id=require_stream_id,
            )
            payload["type"] = f"asset.{command}"
            if command == "get":
                asset_id = getattr(args, "asset_id_arg", None) or getattr(args, "asset_id", None)
                if not asset_id:
                    raise ValueError("asset get requires an asset id")
                payload["asset_id"] = str(asset_id)
            response = asyncio.run(
                (asset_list_once if command == "list" else asset_get_once)(config, payload, timeout=timeout)
            )
            _print_response(response)
            return 0 if response.get("type") == f"asset.{command}.ok" else 1
        if command == "review":
            if not args.asset_id_arg or args.asset_extra_args:
                raise ValueError("asset review requires <asset_id>")
            payload = _asset_session_payload_from_args(
                args, caller_stream_id=caller_stream_id, require_stream_id=not args.spec_id)
            payload.update(type="asset.review.get", asset_id=args.asset_id_arg)
            response = asyncio.run(asset_review_once(config, payload, timeout=timeout))
            if response.get("type") != "asset.review.get.ok":
                _print_response(response)
                return 1
            if args.json:
                _print_response(response["review"])
            else:
                _print_asset_review(response["review"])
            return 0
        if command == "comments":
            subcommand_or_asset_id = getattr(args, "asset_id_arg", None)
            extra = list(getattr(args, "asset_extra_args", None) or [])
            if subcommand_or_asset_id == "reply" and (extra or getattr(args, "text", None)):
                if len(extra) != 2 or not (args.text or "").strip():
                    raise ValueError("asset comments reply requires <asset_id> <comment_id> --text <words>")
                payload = _asset_session_payload_from_args(
                    args, caller_stream_id=caller_stream_id, require_stream_id=not args.spec_id)
                payload.update(type="asset.comment.add", asset_id=extra[0], parent_comment_id=extra[1],
                               body=args.text)
                if getattr(args, "expected_revision", None) is not None:
                    payload["expected_revision"] = args.expected_revision
                response = asyncio.run(asset_review_once(config, payload, timeout=timeout))
                _print_response(response)
                return 0 if response.get("type") == "asset.comment.add.ok" else 1
            if subcommand_or_asset_id == "resolve":
                if len(extra) != 2:
                    raise ValueError("asset comments resolve requires <asset_id> <comment_id>")
                payload = _asset_session_payload_from_args(
                    args,
                    caller_stream_id=caller_stream_id,
                    require_stream_id=not bool(getattr(args, "spec_id", None)),
                )
                payload.update(
                    {
                        "type": "asset.comment.resolve",
                        "asset_id": str(extra[0]),
                        "comment_id": str(extra[1]),
                        "resolved": True,
                        "from_stream_id": caller_stream_id,
                        "resolved_by": caller_stream_id,
                    }
                )
                if getattr(args, "note", None):
                    payload["note"] = str(getattr(args, "note"))
                if getattr(args, "expected_revision", None) is not None:
                    payload["expected_revision"] = args.expected_revision
                response = asyncio.run(
                    asset_comment_resolve_once(config, payload, timeout=timeout)
                )
                _print_response(response)
                return 0 if response.get("type") == "asset.comment.resolve.ok" else 1
            if not subcommand_or_asset_id or extra:
                raise ValueError("asset comments requires <asset_id>")
            payload = _asset_session_payload_from_args(
                args,
                caller_stream_id=caller_stream_id,
                require_stream_id=not bool(getattr(args, "spec_id", None)),
            )
            payload.update(
                {
                    "type": "asset.comments.list",
                    "asset_id": str(subcommand_or_asset_id),
                    "unresolved": bool(getattr(args, "unresolved", False)),
                }
            )
            response = asyncio.run(
                asset_comments_list_once(config, payload, timeout=timeout)
            )
            if response.get("type") == "asset.comments.list.ok":
                comments = [
                    _asset_comment_public_view(comment)
                    for comment in response.get("comments", [])
                ]
                print(json.dumps(comments, separators=(",", ":")))
                return 0
            _print_response(response)
            return 1
        if command != "publish":
            raise ValueError(f"unknown asset command: {command}")
        for field, flag in (("title", "--title"), ("content_type", "--type"), ("content_file", "--content-file")):
            if not getattr(args, field, None):
                raise ValueError(f"asset publish requires {flag}")
        payload = _asset_publish_payload_from_args(
            args, caller_stream_id=caller_stream_id
        )
        response = asyncio.run(asset_publish_once(config, payload, timeout=timeout))
        _print_response(response)
        return 0 if response.get("type") == "asset.publish.ok" else 1
    except AssetBodyTooLarge as exc:
        response = {
            "type": "asset.error",
            "error_code": "asset_body_too_large",
            "error": "asset_body_too_large",
            "message": str(exc),
        }
        _print_response(response)
        print(f"agent-orch asset: asset_body_too_large: {exc}", file=sys.stderr)
        return 2
    except (AssetValidationError, ValueError) as exc:
        response = {
            "type": "asset.error",
            "error_code": "asset_invalid",
            "error": "asset_invalid",
            "message": str(exc),
        }
        _print_response(response)
        print(f"agent-orch asset: asset_invalid: {exc}", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("asset", None, exc)
        _print_response(response)
        print(f"agent-orch asset: {message}", file=sys.stderr)
        return exit_code


def title(args: argparse.Namespace) -> int:
    config = load_config()
    stream_id = discover_leader_stream_id_short(config)
    if not stream_id:
        print("agent-orch title: validation failed: stream_id_unknown", file=sys.stderr)
        return 2
    if ":" not in stream_id:
        print("agent-orch title: validation failed: invalid_stream_id", file=sys.stderr)
        return 2
    host, session_name = stream_id.split(":", 1)
    if not host or not session_name:
        print("agent-orch title: validation failed: invalid_stream_id", file=sys.stderr)
        return 2
    display_name = " ".join(args.text) if isinstance(args.text, list) else str(args.text)
    try:
        response = asyncio.run(
            rename_once(
                config,
                host,
                session_name,
                display_name,
                source="agent",
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except TimeoutError:
        print("agent-orch title: timeout waiting for rename response", file=sys.stderr)
        return 67
    except PermissionError:
        print("agent-orch title: auth failed", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch title: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch title: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    reply_type = response.get("type")
    success = reply_type == "rename.ok"
    public_response: dict[str, Any]
    if success:
        session = response.get("session")
        if not isinstance(session, dict):
            session = {}
        public_session = {}
        for key in ("stream_id", "display_name"):
            value = session.get(key)
            public_session[key] = value if isinstance(value, str) else None
        public_response = {"type": "rename.ok", "session": public_session}
        thread = response.get("thread")
        # Present only for a current Plus lead titling itself: what it needs to file the thread.
        if (isinstance(thread, dict) and isinstance(thread.get("thread_id"), str)
                and type(thread.get("filing_sequence")) is int):
            public_response["thread"] = {"thread_id": thread["thread_id"], "filing_sequence": thread["filing_sequence"]}
    else:
        public_response = {"type": reply_type if isinstance(reply_type, str) else "rename.error"}
        if "error_code" in response:
            code = response["error_code"]
            public_response["error_code"] = code if isinstance(code, str) else "invalid_error_code"
        if "error" in response:
            error = response["error"]
            if public_response.get("error_code") == "internal_error" or not isinstance(error, str):
                error = "Rename failed"
            public_response["error"] = error
    print(json.dumps(public_response, separators=(",", ":")))
    return 0 if success else 1


def role_set(args: argparse.Namespace) -> int:
    config = load_config()
    stream_id = str(getattr(args, "stream_id", "") or "").strip()
    if ":" not in stream_id:
        print("agent-orch role set: validation failed: invalid_stream_id", file=sys.stderr)
        return 2
    role = str(getattr(args, "role", "") or "").strip()
    if not role:
        print("agent-orch role set: validation failed: role_required", file=sys.stderr)
        return 2
    # Load the frontmatter-stripped baseline client-side (same source as spawn
    # --role); a missing file passes None so the daemon reports role_baseline: null.
    baseline = role_baseline.load_role_baseline(config, role)
    baseline_content = baseline.get("content") if isinstance(baseline, dict) else None
    try:
        response = asyncio.run(
            role_set_once(
                config, stream_id, role,
                baseline_content=baseline_content,
                timeout=float(getattr(args, "timeout", 90.0) or 90.0),
            )
        )
    except TimeoutError:
        print("agent-orch role set: timeout waiting for role.set response", file=sys.stderr)
        return 67
    except PermissionError as exc:
        print(f"agent-orch role set: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch role set: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch role set: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    print(json.dumps(_public_session_reply(response), separators=(",", ":")))
    return 0 if response.get("type") == "role.set.ok" else 1


def role_get(args: argparse.Namespace) -> int:
    config = load_config()
    stream_id = str(getattr(args, "stream_id", "") or "").strip()
    if ":" not in stream_id:
        print("agent-orch role get: validation failed: invalid_stream_id", file=sys.stderr)
        return 2
    try:
        response = asyncio.run(
            role_get_once(
                config, stream_id,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except TimeoutError:
        print("agent-orch role get: timeout waiting for role.get response", file=sys.stderr)
        return 67
    except PermissionError as exc:
        print(f"agent-orch role get: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch role get: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch role get: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    print(json.dumps(response, separators=(",", ":")))
    return 0 if response.get("type") == "role.get.ok" else 1


def status(args: argparse.Namespace) -> int:
    config = load_config()
    stream_id = discover_leader_stream_id_short(config)
    if not stream_id:
        print("agent-orch status: validation failed: stream_id_unknown", file=sys.stderr)
        return 2
    if ":" not in stream_id or not all(stream_id.split(":", 1)):
        print("agent-orch status: validation failed: invalid_stream_id", file=sys.stderr)
        return 2
    fields: dict[str, object] = {}
    if args.goal is not None:
        fields["goal"] = args.goal
    if args.plan:
        fields["plan"] = list(args.plan)
    raw_step_done = args.step_done
    step_done = []
    if raw_step_done is not None:
        for item in raw_step_done if isinstance(raw_step_done, list) else [raw_step_done]:
            step_done.extend(item if isinstance(item, list) else [item])
        fields["step_done"] = step_done[0]
    if args.update is not None:
        fields["update"] = args.update
    if args.handoff_planned is not None:
        fields["handoff_planned"] = args.handoff_planned
    if args.eta is not None:
        fields["eta"] = args.eta
    if not fields:
        print(
            "agent-orch status: validation failed: no_fields "
            "(pass at least one of --goal/--plan/--step-done/--update/--handoff-planned/--eta)",
            file=sys.stderr,
        )
        return 2
    try:
        response = {}
        updates = [fields, *({"step_done": step} for step in step_done[1:])]
        for update_fields in updates:
            response = asyncio.run(
                status_card_once(
                    config,
                    stream_id,
                    update_fields,
                    timeout=float(getattr(args, "timeout", 30.0) or 30.0),
                )
            )
            if response.get("type") != "status_card.ok":
                break
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("status_card", None, exc)
        _print_response(response)
        print(f"agent-orch status: {message}", file=sys.stderr)
        return exit_code
    _print_response(_public_session_reply(response))
    return 0 if response.get("type") == "status_card.ok" else 1


# --- Worker self-terminate gating (Spec A) ----------------------------------

WORKER_SELF_TERMINATE_GRACE_S_DEFAULT = 60.0


def _worker_self_terminate_grace_s() -> float:
    raw = os.environ.get("PENTACLE_WORKER_SELF_TERMINATE_GRACE_S")
    if raw is None:
        return WORKER_SELF_TERMINATE_GRACE_S_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return WORKER_SELF_TERMINATE_GRACE_S_DEFAULT
    if value < 0:
        return WORKER_SELF_TERMINATE_GRACE_S_DEFAULT
    return value


def _iso_to_epoch(iso_str: object) -> float | None:
    if not isinstance(iso_str, str) or not iso_str:
        return None
    text = iso_str.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _session_offline_for_seconds(session: dict[str, object] | None, now: float) -> float | None:
    """Return seconds the session has been offline, or None if unknown.

    Prefers ``offline_since_ts`` (epoch seconds; populated by Spec B) when
    available; falls back to ``closed_at`` (ISO timestamp).
    """
    if not isinstance(session, dict):
        return None
    offline_ts = session.get("offline_since_ts")
    if isinstance(offline_ts, (int, float)) and offline_ts > 0:
        return max(0.0, now - float(offline_ts))
    closed_at = session.get("closed_at")
    epoch = _iso_to_epoch(closed_at)
    if epoch is not None:
        return max(0.0, now - epoch)
    return None


def _emit_self_terminate_decision(
    *,
    path: str,
    stream_id: str,
    parent: str | None,
    parent_offline_for_s: float | None,
    operator_confirm_auto: bool,
) -> None:
    offline_str = (
        f"{parent_offline_for_s:.1f}" if isinstance(parent_offline_for_s, (int, float)) else "null"
    )
    print(
        f"self_terminate_decision path={path} stream={stream_id} "
        f"parent={parent or 'null'} parent_offline_for_s={offline_str} "
        f"operator_confirm_auto={'true' if operator_confirm_auto else 'false'}",
        file=sys.stderr,
        flush=True,
    )


def _classify_self_terminate(
    sessions_by_stream: dict[str, dict[str, object]],
    self_stream_id: str,
    *,
    grace_s: float,
    now: float | None = None,
) -> dict[str, object]:
    """Classify a worker's self-terminate request.

    Returns a dict with:
      - ``path``: one of ``handoff_final``, ``orphan_after_grace``,
        ``orphan_grace_pending``, ``top_level_refused``, ``live_leader_refused``.
      - ``operator_confirm_auto``: whether the CLI should auto-set
        ``operator_confirm=True`` on the self-close.
      - ``error_code``: typed error code to surface when ``operator_confirm_auto``
        is False (terminate_requires_leader_close / terminate_requires_operator_close
        / terminate_grace_pending); None for the auto-set paths.
      - ``parent_stream_id``: parent stream_id (string) or None.
      - ``parent_offline_for_s``: float or None.
    """
    if now is None:
        now = time.time()
    self_summary = sessions_by_stream.get(self_stream_id) or {}
    parent_stream_id = self_summary.get("parent_stream_id") or None
    handoff_from = self_summary.get("handoff_from_stream_id") or None
    parent_stream_id_str = str(parent_stream_id) if parent_stream_id else None
    handoff_from_str = str(handoff_from) if handoff_from else None

    # Case A — handoff-final-node: no live parent, came from a handoff.
    if not parent_stream_id_str and handoff_from_str:
        return {
            "path": "handoff_final",
            "operator_confirm_auto": True,
            "error_code": None,
            "parent_stream_id": None,
            "parent_offline_for_s": None,
        }

    # Case A.5 — leader-authorized self-close: the spawning leader set
    # `--self-close-on-completion`, persisted as `self_close_on_completion=True`
    # on the session row. Wins over every refusal path below (top_level_refused,
    # live_leader_refused, orphan_grace_pending). Falsy / missing flag falls
    # through to the existing Case B–D classifications, so a stale snapshot or
    # pre-migration row degrades to refusal (fail-safe).
    if self_summary.get("self_close_on_completion") is True:
        return {
            "path": "worker_authorized_self_close",
            "operator_confirm_auto": True,
            "error_code": None,
            "parent_stream_id": parent_stream_id_str,
            "parent_offline_for_s": None,
        }

    # Case C — top-level operator session.
    if not parent_stream_id_str and not handoff_from_str:
        return {
            "path": "top_level_refused",
            "operator_confirm_auto": False,
            "error_code": "terminate_requires_operator_close",
            "parent_stream_id": None,
            "parent_offline_for_s": None,
        }

    # Parent exists — Case B or Case D.
    parent_summary = sessions_by_stream.get(parent_stream_id_str)
    parent_online = bool(parent_summary.get("online")) if isinstance(parent_summary, dict) else False
    parent_closed_at = parent_summary.get("closed_at") if isinstance(parent_summary, dict) else None
    parent_offline_for_s = _session_offline_for_seconds(parent_summary, now)

    # If parent is unknown to the snapshot OR explicitly online → live leader.
    if parent_online and parent_summary is not None and not parent_closed_at:
        return {
            "path": "live_leader_refused",
            "operator_confirm_auto": False,
            "error_code": "terminate_requires_leader_close",
            "parent_stream_id": parent_stream_id_str,
            "parent_offline_for_s": None,
        }

    # Parent offline: only treat as orphan when we can measure how long it has been offline.
    if parent_offline_for_s is None:
        # Conservative: refuse with grace_pending; the daemon reaper (Spec B) is the
        # authoritative cleanup path when the offline duration is indeterminate.
        return {
            "path": "orphan_grace_pending",
            "operator_confirm_auto": False,
            "error_code": "terminate_grace_pending",
            "parent_stream_id": parent_stream_id_str,
            "parent_offline_for_s": None,
        }

    if parent_offline_for_s <= grace_s:
        return {
            "path": "orphan_grace_pending",
            "operator_confirm_auto": False,
            "error_code": "terminate_grace_pending",
            "parent_stream_id": parent_stream_id_str,
            "parent_offline_for_s": parent_offline_for_s,
        }

    return {
        "path": "orphan_after_grace",
        "operator_confirm_auto": True,
        "error_code": None,
        "parent_stream_id": parent_stream_id_str,
        "parent_offline_for_s": parent_offline_for_s,
    }


def _resolve_self_terminate(config, self_stream_id: str) -> dict[str, object]:
    """Fetch a fresh snapshot and classify the worker's self-terminate request."""
    snapshot = fetch_snapshot(config, events_mode="summary")
    sessions_by_stream: dict[str, dict[str, object]] = {}
    for session in snapshot.get("sessions", []) or []:
        if isinstance(session, dict) and isinstance(session.get("stream_id"), str):
            sessions_by_stream[session["stream_id"]] = session
    return _classify_self_terminate(
        sessions_by_stream,
        self_stream_id,
        grace_s=_worker_self_terminate_grace_s(),
    )


_CLOSE_SAVED_NOTICE = "Close saved. The daemon closes this seat when the current turn ends."


def _close_intent_saved(response: dict[str, Any]) -> bool:
    return response.get("type") == "close.deferred" and response.get("intent_saved") is True


def close(args: argparse.Namespace) -> int:
    """Close (delete) a chat_streamd session by connecting directly to the daemon.

    Mirrors ``report()``: this does NOT route through the local agent-orch
    wrapper socket, so it works from any context that has a valid config —
    including spawned workers and top-level agents that never ran
    ``agent-orch start``.
    ``agent-orch close --operator-confirm <own_stream>`` is the universal
    self-close: the daemon authorizes a caller closing its own stream
    (caller == target). The actual session/tmux teardown happens daemon-side in
    chat_streamd's ``_perform_close`` regardless of how the close RPC arrives.

    Because the CLI no longer routes through the wrapper's ``_close`` handler,
    chat_streamd is the authoritative owner of session lifecycle and a
    ``close.ok`` is durable daemon-side.
    """
    if not _require_stream_id("close", args.stream_id):
        return 2
    request_id = getattr(args, "request_id", None)
    if request_id is not None and not str(getattr(args, "expected_generation", None) or "").strip():
        print("agent-orch close: --request-id requires --expected-generation", file=sys.stderr)
        return 2
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
        print("agent-orch close: --request-id must be nonempty", file=sys.stderr)
        return 2
    request_id = request_id if request_id is not None else f"close-{uuid.uuid4()}"
    print(f"close request ID: {request_id}", file=sys.stderr, flush=True)
    config = load_config()
    caller_stream_id = (
        getattr(args, "caller_stream_id", None)
        or getattr(args, "from_stream_id", None)
        or discover_leader_stream_id_short(config)
    )
    # The daemon's operator-confirm identity check reads ``from_stream_id`` as
    # the caller's identity (chat_streamd ``_check_close_caller_identity``), so a
    # self-close needs from_stream_id == target. Default it to the resolved
    # caller identity, matching the report --terminate self-close follow-up.
    from_stream_id = getattr(args, "from_stream_id", None) or caller_stream_id
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    try:
        response = asyncio.run(
            close_once(
                config,
                args.stream_id,
                reason=args.reason or "manual",
                timeout=timeout,
                operator_confirm=bool(getattr(args, "operator_confirm", False)),
                force=bool(getattr(args, "force", False)),
                defer_if_working=bool(getattr(args, "defer_if_working", False)),
                from_stream_id=from_stream_id,
                caller_stream_id=caller_stream_id,
                progeny_stream_id=getattr(args, "progeny", None),
                disposition_waived_reason=getattr(args, "disposition_waived_reason", None),
                expected_generation=getattr(args, "expected_generation", None),
                request_id=request_id,
            )
        )
    except ValueError as exc:
        print(f"agent-orch close: validation failed: {exc}", file=sys.stderr)
        return 2
    except TimeoutError:
        print("agent-orch close: timeout waiting for close response", file=sys.stderr)
        return 67
    except PermissionError as exc:
        print(f"agent-orch close: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch close: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch close: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    if _close_intent_saved(response):
        print(_CLOSE_SAVED_NOTICE)
        return 0
    _print_response(_public_session_reply(response))
    return 0 if response.get("type") in {"close.ok", "close.already_closed"} else 1


def drain_sessions(args: argparse.Namespace) -> int:
    if not bool(getattr(args, "operator_confirm", False)):
        print("agent-orch drain-sessions: validation failed: --operator-confirm is required", file=sys.stderr)
        return 2
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    try:
        response = asyncio.run(
            drain_sessions_once(
                load_config(),
                list(args.stream_ids),
                timeout=timeout,
                operator_confirm=True,
            )
        )
    except ValueError as exc:
        print(f"agent-orch drain-sessions: validation failed: {exc}", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("drain_sessions", None, exc)
        _print_response(response)
        print(f"agent-orch drain-sessions: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "drain_sessions.ok" else 1


# restart-windows exit codes; the release preflight branches on them.
RESTART_WINDOWS_LIVE = 3
RESTART_WINDOWS_UNSUPPORTED = 4
RESTART_WINDOWS_UNREACHABLE = 69
RESTART_WINDOWS_BUSY = 75


def _restart_override_fact(args: argparse.Namespace) -> int:
    # The release's own record of an override; the daemon accepts only the
    # local-admin file proof from its host, never a seat identity.
    missing = [flag for flag in ("target", "preflight", "reason") if not getattr(args, flag, None)]
    if missing:
        print("agent-orch restart-windows: --record-override requires "
              + ", ".join("--" + flag for flag in missing), file=sys.stderr)
        return 2
    config = load_config()
    try:
        response = asyncio.run(consent_once(config, "restart.override_fact", {
            "target": args.target, "preflight": args.preflight, "reason": args.reason,
            "local_admin_token": _local_admin_token(config)}, timeout=float(args.timeout), local_admin=True))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("restart.override_fact", None, exc)
        _print_response(response)
        print(f"agent-orch restart-windows: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    if response.get("type") == "restart.override_fact.ok":
        return 0
    return RESTART_WINDOWS_UNSUPPORTED if response.get("error_code") == "unsupported_in_v2" else 1


def restart_windows(args: argparse.Namespace) -> int:
    """Print live spawn freezes, holds and screen leases; exit 3 when any is live."""
    if getattr(args, "record_override", False):
        return _restart_override_fact(args)
    try:
        response = asyncio.run(restart_windows_once(load_config(), timeout=float(args.timeout)))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("restart.windows", None, exc)
        if response.get("error_code") in {"timeout", "daemon_unreachable", "connection_dropped"}:
            exit_code = RESTART_WINDOWS_UNREACHABLE
        _print_response(response)
        print(f"agent-orch restart-windows: {message}", file=sys.stderr)
        return exit_code
    error = response.get("error_code")
    if response.get("type") != "restart.windows.ok":
        _print_response(response)
        print(f"agent-orch restart-windows: {error or response.get('type')}", file=sys.stderr)
        return {"unsupported_in_v2": RESTART_WINDOWS_UNSUPPORTED,
                "restart_windows_busy": RESTART_WINDOWS_BUSY}.get(error, 1)
    if args.json:
        print(json.dumps(response, separators=(",", ":")))
    else:
        print(f"live restart windows: {response.get('live', 0)} (read at {response.get('read_at')})")
        for row in response.get("admission") or []:
            print(f"  spawn freeze {row.get('host')} until {row.get('held_until')}: {row.get('reason') or ''}")
        for row in response.get("holds") or []:
            print(f"  hold {row.get('resource')} owner {row.get('owner_stream')} "
                  f"expires {row.get('expires_at') or 'never'}: {row.get('reason') or ''}")
        for row in response.get("screen") or []:
            print(f"  screen lease {row.get('host')} holder {row.get('holder_stream_id')} "
                  f"expires {row.get('expires_at')}")
    return RESTART_WINDOWS_LIVE if response.get("live") else 0


def reconcile_status(args: argparse.Namespace) -> int:
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    try:
        response = asyncio.run(
            reconcile_status_once(
                load_config(),
                host=getattr(args, "host", None),
                timeout=timeout,
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("reconcile.status", None, exc)
        _print_response(response)
        print(f"agent-orch reconcile status: {message}", file=sys.stderr)
        return exit_code
    if bool(getattr(args, "json", False)):
        print(json.dumps(response, separators=(",", ":")))
    else:
        counts = response.get("counts") if isinstance(response.get("counts"), dict) else {}
        print(
            " ".join(
                f"{key}={counts.get(key, 0)}"
                for key in (
                    "row_open_session_dead",
                    "row_closed_tree_alive",
                    "row_open_host_unreachable",
                    "unmanaged_tree",
                )
            )
        )
        details = response.get("details") if isinstance(response.get("details"), list) else []
        for item in details:
            if not isinstance(item, dict):
                continue
            print(f"{item.get('class')} {item.get('stream_id')}")
    return 0 if response.get("type") == "reconcile.status.ok" else 1


def _local_admin_token(config) -> str:
    from .config import local_admin_token
    return local_admin_token(config)


def consent_command(args: argparse.Namespace) -> int:
    config = load_config()
    command = args.consent_command
    key_mode = args.consent_family == "consent-key"
    verb = "consent_key." + ("host_status" if command == "status" else command.replace("-", "_")) if key_mode else "consent." + command
    local = key_mode
    caller = None if local else discover_leader_stream_id_short(config)
    fields = {}
    try:
        if local:
            fields["local_admin_token"] = _local_admin_token(config)
        if key_mode and command == "revoke":
            fields["fingerprint"] = args.fingerprint
        elif key_mode and command == 'offer':
            fields['credential_id'] = args.credential
            fields['offer_request_id'] = args.request_id or str(uuid.uuid4())
        elif key_mode and command in {'cancel','status'}:
            fields['offer_id'] = args.offer_id
        elif not key_mode and command == "request":
            inspected = asyncio.run(assistant_lifecycle_once(config,
                {"action": "inspect", **({"target_stream_id": args.target} if args.target else {})},
                timeout=args.timeout, from_stream_id=caller))
            if inspected.get("type") != "assistant.lifecycle.ok":
                _print_response(inspected)
                return 1
            fields.update(action="lifecycle." + args.action, reason=args.reason,
                target_stream_id=args.target,
                target_generation=args.target_generation or (inspected.get("target") or {}).get("session_generation"),
                expected_revision=args.expected_revision if args.expected_revision is not None else inspected["grant"]["revision"])
        elif not key_mode:
            fields["intent_id"] = args.request_id
        response = asyncio.run(consent_once(config, verb, fields, timeout=args.timeout,
                                             from_stream_id=caller, local_admin=local))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        # Transport exceptions must not render the outbound admin token.
        print(f"agent-orch {args.consent_family}: {type(exc).__name__}", file=sys.stderr)
        return 1
    _print_response(response)
    return 0 if response.get("type") == verb + ".ok" else 1


def lifecycle(args: argparse.Namespace) -> int:
    """Inspect fleet lifecycle authority, or emergency-revoke it on loopback.

    With a primary direct binding the current front desk holds it automatically;
    otherwise the operator-designated grant does. Designation and ordinary
    revocation go through phone consent; transfer is disabled.
    """
    config = load_config()
    caller = getattr(args, "from_stream_id", None) or discover_leader_stream_id_short(config)
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    if args.lifecycle_command == "revoke":
        if not args.emergency:
            print("Use agent-orch consent request revoke --reason …", file=sys.stderr)
            return 1
        try:
            local_token = _local_admin_token(config)
            inspected = asyncio.run(consent_once(config, "assistant.lifecycle", {"action": "inspect", "local_admin_token": local_token}, timeout=timeout, local_admin=True))
            if inspected.get("type") != "assistant.lifecycle.ok":
                _print_response(inspected)
                return 1
            retirement = {}
            if getattr(args, "retire_fd_generation", False):
                if not all((args.target, args.generation, args.request_id, args.composite_stream_id)) or args.expected_revision is None:
                    raise ValueError("FD retirement requires target, generation, expected revision, request id and composite")
                retirement = {"retire_fd_generation": True, "target_stream_id": args.target,
                    "target_generation": args.generation, "expected_revision": args.expected_revision,
                    "request_id": args.request_id, "composite_stream_id": args.composite_stream_id}
            response = asyncio.run(consent_once(config, "assistant.lifecycle", {
                "action": "revoke", "emergency": True, "local_admin_token": local_token,
                "expected_revision": inspected["grant"]["revision"], "reason": args.reason, **retirement,
                "caller_claims": {"os_user": str(os.getuid()), "pid": os.getpid(), "executable": sys.executable}},
                timeout=timeout, local_admin=True))
            _print_response(response)
            return 0 if response.get("type") == "assistant.lifecycle.ok" else 1
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:
            print(f"agent-orch lifecycle revoke: {type(exc).__name__}", file=sys.stderr)
            return 1

    def call(fields: dict[str, object]) -> dict[str, object]:
        return asyncio.run(assistant_lifecycle_once(config, fields, timeout=timeout, from_stream_id=caller))

    try:
        target = getattr(args, "target", None)
        inspected = call({"action": "inspect", **({"target_stream_id": target} if target else {})})
        if args.lifecycle_command == "inspect" or inspected.get("type") != "assistant.lifecycle.ok":
            response = inspected
        else:
            readback = inspected.get("target") or {}
            generation = getattr(args, "target_generation", None) or readback.get("session_generation")
            expected = getattr(args, "expected_revision", None)
            request_id = getattr(args, "request_id", None) or f"lifecycle-{uuid.uuid4()}"
            print(f"lifecycle request id: {request_id}", file=sys.stderr)
            response = call({
                "action": "transfer", "request_id": request_id, "reason": args.reason,
                "target_stream_id": target, "target_generation": generation,
                "expected_revision": expected if expected is not None
                else int((inspected.get("grant") or {}).get("revision") or 0),
            })
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("assistant.lifecycle", None, exc)
        _print_response(response)
        print(f"agent-orch lifecycle: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "assistant.lifecycle.ok" else 1


def reparent(args: argparse.Namespace) -> int:
    """Direct-connect ``agent-orch reparent <worker> --to <new-parent>`` (P8).

    Mirrors ``close()``: connects straight to chat_streamd via ``reparent_once``
    (no wrapper socket), resolves the caller identity the same way close does
    (``--from-stream-id`` / ``--caller-stream-id`` default to the local leader),
    and maps the exit code off the daemon ``reparent.*`` response.
    """
    expected_generation = getattr(args, "expected_generation", None)
    if not isinstance(expected_generation, str) or not expected_generation.strip():
        print("agent-orch reparent: --expected-generation is required", file=sys.stderr)
        return 2
    config = load_config()
    caller_stream_id = (
        getattr(args, "caller_stream_id", None)
        or getattr(args, "from_stream_id", None)
        or discover_leader_stream_id_short(config)
    )
    from_stream_id = getattr(args, "from_stream_id", None) or caller_stream_id
    timeout = float(getattr(args, "timeout", 30.0) or 30.0)
    try:
        response = asyncio.run(
            reparent_once(
                config,
                args.stream_id,
                args.new_parent,
                reason=args.reason or "reparent",
                timeout=timeout,
                from_stream_id=from_stream_id,
                caller_stream_id=caller_stream_id,
                expected_generation=expected_generation.strip(),
            )
        )
    except ValueError as exc:
        print(f"agent-orch reparent: validation failed: {exc}", file=sys.stderr)
        return 2
    except TimeoutError:
        print("agent-orch reparent: timeout waiting for reparent response", file=sys.stderr)
        return 67
    except PermissionError as exc:
        print(f"agent-orch reparent: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch reparent: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch reparent: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    _print_response(response)
    return 0 if response.get("type") == "reparent.ok" else 1


def await_command(args: argparse.Namespace) -> int:
    if not _require_stream_id("await", args.stream_id):
        return 2
    try:
        config = load_config()
        response = asyncio.run(
            await_report_once(
                config,
                args.stream_id,
                args.msg_id,
                timeout=float(args.timeout),
                include_details=bool(args.include_details),
                include_extras=bool(args.include_extras),
            )
        )
    except TimeoutError:
        print("agent-orch await: timeout waiting for await_report response", file=sys.stderr)
        return 67
    except PermissionError as exc:
        print(f"agent-orch await: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch await: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch await: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        return 65
    _print_response(response)
    if response.get("type") == "await_report.closed_without_report" or response.get("reason") == "closed_without_report":
        print(
            "agent-orch await: stream closed without a terminal report",
            file=sys.stderr,
        )
        return 69
    return 0 if response.get("ok") else 1


def _merge_report_structured_flags(payload: dict[str, object], args: argparse.Namespace) -> bool:
    completion_kind = getattr(args, "completion_kind", None)
    qa_verdict = getattr(args, "qa_verdict", None)
    target_sha = getattr(args, "target_sha", None)
    reviewed_scope = getattr(args, "qa_reviewed_scope", None)
    gate_evidence_digest = getattr(args, "qa_gate_evidence_digest", None)
    commission_msg_id = getattr(args, "qa_commission_msg_id", None)
    candidate = getattr(args, "qa_candidate_identity", None)
    qa_review_requested = any(v is not None for v in (
        reviewed_scope, gate_evidence_digest, commission_msg_id, candidate))
    attestation_stream_id = getattr(args, "qa_attestation_stream_id", None)
    attestation_report_id = getattr(args, "qa_attestation_report_id", None)
    violations: list[dict[str, object]] = []

    if (attestation_stream_id is None) != (attestation_report_id is None):
        missing = "--qa-attestation-report-id" if attestation_stream_id else "--qa-attestation-stream-id"
        violations.append({
            "field": "qa_attestation",
            "code": "missing_field",
            "detail": f"qa attestation requires both flags; missing {missing}",
        })
    if completion_kind is not None and "completion_kind" in payload:
        violations.append({
            "field": "completion_kind",
            "code": "flag_payload_conflict",
            "detail": "--completion-kind conflicts with completion_kind in --result or --result-file",
        })
    if qa_verdict is not None and "qa_verdict" in payload:
        violations.append({
            "field": "qa_verdict",
            "code": "flag_payload_conflict",
            "detail": "--qa-verdict conflicts with qa_verdict in --result or --result-file",
        })
    if target_sha is not None and "target_sha" in payload:
        violations.append({
            "field": "target_sha",
            "code": "flag_payload_conflict",
            "detail": "--target-sha conflicts with target_sha in --result or --result-file",
        })
    if qa_review_requested:
        if candidate is not None and (
                not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", candidate)
                or commission_msg_id is None
                or (len(candidate) == 40 and candidate.lower() != str(target_sha).lower())):
            violations.append({
                "field": "qa_review.candidate_identity", "code": "invalid_value",
                "detail": "Supply the target SHA or a 64-hex candidate digest and --qa-commission-msg-id",
            })
        if commission_msg_id is not None and (type(commission_msg_id) is not int or commission_msg_id < 0):
            violations.append({
                "field": "qa_review.commission_msg_id", "code": "invalid_value",
                "detail": "--qa-commission-msg-id must be a nonnegative integer",
            })
        for value, flag in ((reviewed_scope, "--qa-reviewed-scope"),
                            (gate_evidence_digest, "--qa-gate-evidence-digest"),
                            (target_sha, "--target-sha")):
            if value is None:
                violations.append({
                    "field": "qa_review", "code": "missing_field",
                    "detail": f"QA review evidence requires {flag}",
                })
        if reviewed_scope is not None and not reviewed_scope.strip():
            violations.append({
                "field": "qa_review.reviewed_scope", "code": "invalid_value",
                "detail": "--qa-reviewed-scope must be non-empty",
            })
        if gate_evidence_digest is not None and re.fullmatch(r"[a-f0-9]{64}", gate_evidence_digest) is None:
            violations.append({
                "field": "qa_review.gate_evidence_digest", "code": "invalid_value",
                "detail": "--qa-gate-evidence-digest must be a lowercase 64-hex SHA-256",
            })
        if target_sha is not None and re.fullmatch(r"[a-fA-F0-9]{40}", target_sha) is None:
            violations.append({
                "field": "target_sha", "code": "invalid_value",
                "detail": "--target-sha must be a full 40-hex git SHA",
            })
        extras = payload.get("extras")
        if extras is not None and not isinstance(extras, dict):
            violations.append({
                "field": "extras", "code": "wrong_type",
                "detail": "QA review evidence requires extras to be an object",
            })
        elif isinstance(extras, dict) and "qa_review" in extras:
            violations.append({
                "field": "extras.qa_review", "code": "flag_payload_conflict",
                "detail": "QA review flags conflict with extras.qa_review in --result or --result-file",
            })
    if attestation_stream_id is not None and "qa_attestation" in payload:
        violations.append({
            "field": "qa_attestation",
            "code": "flag_payload_conflict",
            "detail": "qa attestation flags conflict with qa_attestation in --result or --result-file",
        })
    if violations:
        raise SchemaError("schema_error", "report structured-flag validation failed", violations=violations)
    if completion_kind is not None:
        payload["completion_kind"] = completion_kind
    if qa_verdict is not None:
        payload["qa_verdict"] = qa_verdict
    if target_sha is not None:
        payload["target_sha"] = target_sha
    if qa_review_requested:
        payload["extras"] = {
            **(payload.get("extras") or {}),
            "qa_review": {
                "candidate_identity": candidate or target_sha,
                "reviewed_scope": reviewed_scope,
                "gate_evidence_digest": gate_evidence_digest,
                **({"commission_msg_id": commission_msg_id} if commission_msg_id is not None else {}),
            },
        }
    if attestation_stream_id is not None:
        payload["qa_attestation"] = {
            "stream_id": attestation_stream_id,
            "report_id": attestation_report_id,
        }
    # Let the shared validator apply the status-dependent QA verdict rule.
    return qa_review_requested


def _report_payload_from_args(args: argparse.Namespace) -> tuple[dict[str, object], bytes | None]:
    if args.result is not None:
        try:
            payload = json.loads(args.result)
        except json.JSONDecodeError as exc:
            raise ValueError(f"schema_error: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("schema_error: --result must be a JSON object")
        if args.reason is not None:
            payload["reason"] = args.reason
        qa_grade = _merge_report_structured_flags(payload, args)
        validate_report_payload(payload, args.status, enforce_inline_caps=True, qa_grade=qa_grade)
        return payload, None
    if args.result_file is not None:
        path = Path(args.result_file).expanduser()
        try:
            stat = path.stat()
        except OSError as exc:
            raise FileNotFoundError(f"result_file_unreadable: {path}") from exc
        max_bytes = 64 * 1024 * 1024
        if stat.st_size > max_bytes:
            raise OverflowError("result_file_too_large")
        try:
            with path.open("rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise FileNotFoundError(f"result_file_unreadable: {path}") from exc
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"schema_error: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("schema_error: result file must be a JSON object")
        qa_grade = _merge_report_structured_flags(payload, args)
        if payload.get("completion_kind") == "seat_only":
            validate_report_payload(payload, args.status, enforce_inline_caps=True, qa_grade=qa_grade)
            return payload, None
        if any(getattr(args, field, None) is not None for field in (
            "completion_kind", "qa_attestation_stream_id",
        )):
            raise SchemaError(
                "schema_error",
                "report structured-flag validation failed",
                violations=[{
                    "field": "result_file",
                    "code": "unsupported_combination",
                    "detail": "completion and attestation flags require inline --result",
                }],
            )
        if any(getattr(args, field, None) is not None for field in (
            "qa_verdict", "target_sha", "qa_reviewed_scope", "qa_gate_evidence_digest", "qa_commission_msg_id",
        )):
            validate_report_payload(payload, args.status, enforce_inline_caps=True, qa_grade=qa_grade)
            return payload, None
        validate_report_payload(payload, args.status, enforce_inline_caps=False)
        return {}, data
    payload: dict[str, object] = {}
    if args.reason is not None:
        payload["reason"] = args.reason
    qa_grade = _merge_report_structured_flags(payload, args)
    validate_report_payload(payload, args.status, enforce_inline_caps=True, qa_grade=qa_grade)
    return payload, None


def _governance_echo_mismatch(
    submitted: dict[str, object], response: dict[str, object],
) -> str | None:
    durable = response.get("report") if isinstance(response.get("report"), dict) else response
    for field in ("completion_kind", "qa_verdict", "target_sha", "qa_attestation"):
        if field in submitted and durable.get(field) != submitted[field]:
            return field
    return None


def _governance_echo_is_durable(
    submitted: dict[str, object], response: dict[str, object],
) -> bool:
    mismatch = _governance_echo_mismatch(submitted, response)
    if mismatch is None:
        return True
    print(f"agent-orch report: durable_governance_field_mismatch: {mismatch}", file=sys.stderr)
    return False


def _verify_report_durability_after_transport_error(
    config,
    *,
    from_stream_id: str,
    report_id: str,
    timeout: float,
) -> dict[str, object] | None:
    try:
        inspect = asyncio.run(
            inspect_stream_once(
                config,
                from_stream_id,
                report_id=report_id,
                event_tail=0,
                timeout=max(1.0, min(timeout, 5.0)),
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(
            f"agent-orch report: report durability unknown for report_id={report_id}; "
            f"stream-mode inspect failed: {exc}",
            file=sys.stderr,
        )
        return None
    report = inspect.get("existing_report") if isinstance(inspect, dict) else None
    if isinstance(report, dict) and report.get("report_id") == report_id:
        print(
            f"agent-orch report: report durability confirmed by stream-mode inspect "
            f"for report_id={report_id}",
            file=sys.stderr,
        )
        if isinstance(report.get("ledger_row_id"), int):
            return report
        print(
            f"agent-orch report: durable report lacked ledger row id for report_id={report_id}",
            file=sys.stderr,
        )
        return None
    print(
        f"agent-orch report: report may not be durable for report_id={report_id}; "
        "retry with the same --report-id or inspect the stream without --msg-id",
        file=sys.stderr,
    )
    return None


def _emit_durable_confirmed(
    report_id: str,
    report: dict[str, object],
    *,
    state: str,
    notice_delivery: dict[str, object],
) -> None:
    print(json.dumps({
        "type": "report.durable_confirmed",
        "report_id": report_id,
        "ledger_row_id": report["ledger_row_id"],
        "state": state,
        "notice_delivery": notice_delivery,
    }, separators=(",", ":")))


def _child_report_ready_tell_ids(report_id: str) -> tuple[str, ...]:
    digest = hashlib.sha256(report_id.encode("utf-8")).hexdigest()
    current = f"child-report-ready-v2-{digest}"
    safe_id = re.sub(r"[^A-Za-z0-9_.:-]+", "-", report_id).strip("-")
    legacy = f"child-report-ready-{safe_id}" if safe_id else ""
    return (current, legacy) if legacy and legacy != current else (current,)


def _notice_delivery_from_ledger_response(
    response: dict[str, object],
    *,
    tell_id: str,
    report_id: str,
    from_stream_id: str,
    to_stream_id: str,
) -> dict[str, object] | None:
    tell = response.get("tell") if isinstance(response.get("tell"), dict) else None
    if (
        response.get("type") != "ledger_get.ok"
        or response.get("tell_id") != tell_id
        or tell is None
        or tell.get("tell_id") != tell_id
        or tell.get("reason_key") != "child_report_ready"
        or tell.get("from_stream_id") != from_stream_id
        or tell.get("to_stream_id") != to_stream_id
        or f"report_id={report_id}" not in str(tell.get("text") or "").splitlines()
    ):
        return None
    delivery_ack_at = tell.get("delivery_ack_at") or tell.get("delivered_at")
    fields = (
        "tell_id",
        "ledger_row_id",
        "delivery_status",
        "delivery_note",
        "to_stream_id",
        "error_code",
    )
    notice_delivery = {
        field: tell[field]
        for field in fields
        if field in tell and tell[field] is not None
    }
    if delivery_ack_at is not None:
        notice_delivery["delivery_ack_at"] = delivery_ack_at
    return notice_delivery


def _reconcile_report_notice_delivery(
    config,
    *,
    from_stream_id: str,
    to_stream_id: str,
    report_id: str,
    timeout: float,
) -> dict[str, object]:
    tell_ids = _child_report_ready_tell_ids(report_id)
    for index, tell_id in enumerate(tell_ids):
        try:
            response = asyncio.run(
                ledger_get_once(
                    config,
                    tell_id,
                    timeout=max(1.0, min(timeout, 5.0)),
                )
            )
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:
            return {
                "delivery_status": "failed",
                "tell_id": tell_ids[0],
                "to_stream_id": to_stream_id,
                "error_code": f"notice_receipt_read_failed:{exc}",
            }
        notice_delivery = _notice_delivery_from_ledger_response(
            response,
            tell_id=tell_id,
            report_id=report_id,
            from_stream_id=from_stream_id,
            to_stream_id=to_stream_id,
        )
        if notice_delivery is not None:
            return notice_delivery
        error_code = str(response.get("error_code") or response.get("error") or "")
        if error_code == "tell_not_found" and index + 1 < len(tell_ids):
            continue
        return {
            "delivery_status": "failed",
            "tell_id": tell_ids[0],
            "to_stream_id": to_stream_id,
            "error_code": error_code or "notice_receipt_mismatch",
        }
    return {
        "delivery_status": "failed",
        "tell_id": tell_ids[0],
        "to_stream_id": to_stream_id,
        "error_code": "notice_receipt_missing",
    }


COMMITTED_PENDING_PROOF = "committed_pending_proof"


def _notice_delivery_is_authoritative(
    notice_delivery: dict[str, object],
    *,
    to_stream_id: str,
) -> bool:
    has_ids = (
        isinstance(notice_delivery.get("tell_id"), str)
        and bool(notice_delivery.get("tell_id"))
        and isinstance(notice_delivery.get("ledger_row_id"), int)
        and notice_delivery.get("to_stream_id") == to_stream_id
    )
    if not has_ids:
        return False
    status = notice_delivery.get("delivery_status")
    if status == "delivered":
        return True
    # A committed-but-late-proof notice is delivered-enough: the durable card
    # exists and the paste left the composer. It reconciles asynchronously, so
    # it is authoritative only when it carries the do_not_resubmit commitment.
    return status == COMMITTED_PENDING_PROOF and notice_delivery.get("do_not_resubmit") is True


def _report_admission_is_exact(
    notice_delivery: dict[str, object],
    *,
    report_id: str,
    to_stream_id: str,
) -> bool:
    """The daemon's typed queue admission for this report's own ready notice."""
    admission = notice_delivery.get("admission")
    tell_id = notice_delivery.get("tell_id")
    return (
        isinstance(admission, dict)
        and admission.get("state") == "admitted"
        and admission.get("report_id") == report_id
        and admission.get("recipient_stream_id") == to_stream_id
        and isinstance(tell_id, str)
        and bool(tell_id)
        and admission.get("notice_id") == tell_id
    )


def _finish_durable_report_recovery(
    config,
    *,
    from_stream_id: str,
    report_id: str,
    timeout: float,
    payload: dict[str, object],
    durable_report: dict[str, object],
    state: str,
) -> int:
    if not _governance_echo_is_durable(payload, durable_report):
        return 2
    to_stream_id = durable_report.get("to_stream_id")
    if not isinstance(to_stream_id, str) or not to_stream_id:
        print(
            "agent-orch report: durable parent target missing; "
            "notice delivery cannot be reconciled",
            file=sys.stderr,
        )
        return 2
    notice_delivery = _reconcile_report_notice_delivery(
        config,
        from_stream_id=from_stream_id,
        to_stream_id=to_stream_id,
        report_id=report_id,
        timeout=timeout,
    )
    _emit_durable_confirmed(
        report_id,
        durable_report,
        state=state,
        notice_delivery=notice_delivery,
    )
    if _notice_delivery_is_authoritative(notice_delivery, to_stream_id=to_stream_id):
        return 0
    print(
        "agent-orch report: parent notice not delivered: "
        f"{notice_delivery.get('error_code') or notice_delivery.get('delivery_status') or 'unknown'} "
        f"to {to_stream_id} "
        f"correlation {notice_delivery.get('tell_id') or 'unknown'}; report remains durable",
        file=sys.stderr,
    )
    return 7


def _best_effort_record_report_rejection(status: str, msg_id: int | None) -> None:
    """pop2: a terminal report rejected client-side by schema validation dies
    here (exit 2) and never reaches the daemon, so a finished self-close seat
    that botched its payload leaves NO durable completion signal. Still transmit
    a minimal frame so the daemon can durably record the rejected attempt (and
    the reconciler sweep can reap the seat). Best-effort and never raises: the
    seat's UX — the printed copy-paste fix and exit 2 — is unchanged whether or
    not the daemon is reachable. Only terminal statuses (which authorize a
    self-close) are worth recording; a rejected `progress` is just noise."""
    if status not in {"done", "error", "aborted"}:
        return
    from_stream_id = env_stream_id()
    if not from_stream_id:
        return
    try:
        config = load_config()
        request: dict[str, object] = {
            "type": "report",
            "from_stream_id": from_stream_id,
            "caller_stream_id": from_stream_id,
            "msg_id": msg_id if isinstance(msg_id, int) else 0,
            "status": status,
        }
        # The daemon re-validates, records the rejection for a self-close seat,
        # then returns its own schema error — which we discard.
        asyncio.run(report_once(config, request, timeout=5.0))
    except ServiceCredentialUnavailable:
        raise
    except Exception:  # noqa: BLE001 - best-effort; the schema rejection stays primary
        pass


_IMAGE_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
# Mirror the daemon's ATTACHMENT_MAX_BYTES (services/chat-stream-v2/comms.py) so
# oversize is caught client-side before an upload, not after.
SEND_IMAGE_MAX_BYTES = 25 * 1024 * 1024


def _detect_image_mime(data: bytes) -> str | None:
    for signature, mime in _IMAGE_MAGIC:
        if data.startswith(signature):
            return mime
    return None


def send_file(args: argparse.Namespace) -> int:
    from .file_delivery import run
    return run(args, load_config=load_config, upload_blob_once=upload_blob_once,
               assistant_once=assistant_once, upload_video_once=upload_video_once)


# Daemon answers that only the composite's bound publisher can receive: the seat
# is the front desk, so a failure must stay a failure, never an own-chat post.
_SEND_IMAGE_BOUND_PUBLISHER_CODES = frozenset({
    "assistant_publish_note_type_required", "assistant_publish_ref_required",
    "assistant_publish_reason_required", "assistant_publish_ref_not_found",
    "assistant_publish_ref_kind_not_allowed", "assistant_publish_duplicate_text",
    "assistant_publish_repeat", "publish_replay_conflict",
    "thread_writer_upgrade_required", "thread_append_v2_disabled",
    "assistant_publish_tags_required", "assistant_publish_tags_invalid",
})


def _send_image_to_composite(args: argparse.Namespace, path: Path, caption: str, timeout: float,
                             caller: str = "") -> int | None:
    """Publish the image to the assistant composite the operator reads.

    The bound front desk's own conversation is not what the operator sees, so
    its image must go out as a proactive publication, and a failure there stays
    a failure. The daemon's binding says which seat that is and which composite
    it serves; ``--to`` and PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID override the
    composite. Returns the exit code, or None when this seat is not a bound
    publisher (the caller then keeps the seat's own-conversation behaviour)."""
    import contextlib
    import io
    from .file_delivery import run
    dashboard_link = getattr(args, "dashboard_link", None)
    command = _image_command(dashboard_link)
    request_id = getattr(args, "request_id", None) if dashboard_link else None
    explicit = (getattr(args, "to", None) or os.environ.get("PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID", "")).strip()
    bound = False
    bound_composite = ""
    try:
        binding = asyncio.run(assistant_once(
            load_config(), {"type": "assistant.binding", "request_id": f"assistant-binding-{uuid.uuid4()}"},
            timeout=timeout))
    except ServiceCredentialUnavailable:
        raise
    except Exception:  # noqa: BLE001 - never echo transport text
        print(f"agent-orch {command}: cannot read the assistant binding; nothing was sent", file=sys.stderr)
        return 1
    if isinstance(binding, dict) and binding.get("type") == "assistant.binding.ok":
        bound = bool(caller) and binding.get("stream_id") == caller
        bound_composite = str(binding.get("composite_stream_id") or "").strip()
    target = explicit or (bound_composite if bound else "")
    if bound and not target:
        print(f"agent-orch {command}: this seat is the bound front desk but no assistant composite "
              "could be resolved; nothing was sent", file=sys.stderr)
        return 1
    threaded = any(tag.startswith("thread:") for tag in (getattr(args, "tags", None) or ()))
    if not target:
        if threaded:
            print(f"agent-orch {command}: no composite for the requested thread", file=sys.stderr)
            return 1
        return None
    publish_args = argparse.Namespace(
        path=None if path is None else str(path), upload_id=None, from_receipt=None,
        to=target, proactive=True,
        note_type=getattr(args, "note_type", None), ref=getattr(args, "ref", None),
        why=getattr(args, "why", None), caption=caption, timeout=timeout,
        dispatch_id=None, reply_to_message_id=None, reply_to_question_id=None,
        dashboard_link=dashboard_link, expected_image_sha=getattr(args, "expected_image_sha", None),
        evidence_refs_json=None, publish_kind=None, request_id=request_id,
        upload_request_id=request_id, response_state=None, tags=getattr(args, "tags", None),
        none_reason=getattr(args, "none_reason", None),
    )
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        rc = run(publish_args, load_config=load_config, upload_blob_once=upload_blob_once,
                 assistant_once=assistant_once)
    lines = [line for line in captured.getvalue().splitlines() if line.strip()]
    try:
        result = json.loads(lines[-1]) if lines else {}
    except ValueError:
        result = {}
    if rc == 0 and result.get("type") == "assistant.publish.ok":
        receipt = {**result, "ok": True, "destination": publish_args.to}
        if dashboard_link is None:
            receipt["source_path"] = str(path)
        elif path is None:
            receipt.pop("upload_id", None)
        print(json.dumps(receipt, indent=2))
        return 0
    code = result.get("error_code")
    if not bound and not threaded and code not in _SEND_IMAGE_BOUND_PUBLISHER_CODES:
        # Not the bound publisher (or the composite is not reachable from this
        # seat): keep the pre-existing own-conversation behaviour, but say so.
        print(
            f"agent-orch {command}: could not publish to {publish_args.to} "
            f"({code or 'publish_failed'}); posting to this seat's own conversation only",
            file=sys.stderr,
        )
        return None
    print(json.dumps({"ok": False, **result}, indent=2), file=sys.stderr)
    if code in {"assistant_publish_note_type_required", "assistant_publish_ref_required",
                "assistant_publish_reason_required"}:
        print(
            f"agent-orch {command}: the front desk publishes to the operator chat and needs "
            "--note-type {result,problem,reminder,relay,started,change,other} and --ref "
            "{message|lane|report|wake|tell|owed}:<id> (--why with other)",
            file=sys.stderr,
        )
        return 2
    return rc or 1



def _resolve_design_preview(project: str, design: str, view: str | None):
    # The release .pth points _shared at app/services, as in a source checkout.
    script = Path(_shared.__file__).resolve().parents[2] / "scripts/design-library.cjs"
    argv = ["node", str(script), "link-preview", "--project", project, "--design", design]
    if view is not None:
        argv.extend(("--view", view))
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Cannot read the Design library on this host") from exc
    if result.returncode:
        reason = result.stderr.strip()
        # Known library refusals are useful. Keep machine paths and process diagnostics local.
        if reason in {
            "No verified current revision for this Design project on this host",
            "Design board was not found", "Design board has no screen",
            "Design screen was not found on this board", "Design screen has no recorded PNG",
            "Recorded PNG exceeds the attachment limit",
        }:
            raise ValueError(reason)
        raise ValueError("Cannot read the Design library on this host")
    preview = json.loads(result.stdout)
    return Path(preview["path"]), preview["sha256"], preview["dashboard_link"]


def send_design_link(args: argparse.Namespace) -> int:
    target = (args.project, args.design) if args.view is None else (args.project, args.design, args.view)
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", part) for part in target):
        print("agent-orch send-design-link: invalid Design project, board or screen ID", file=sys.stderr)
        return 2
    if args.request_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", args.request_id):
        print("agent-orch send-design-link: invalid request ID", file=sys.stderr)
        return 2
    thread = getattr(args, "thread", None)
    if thread is not None and (not re.fullmatch(r"thr-[0-9a-f]{32}", thread)
            or any(getattr(args, name, None) for name in ("to", "note_type", "ref", "why", "tags", "none_reason", "from_stream_id"))):
        print("agent-orch send-design-link: --thread requires an exact thread ID and its own posting options", file=sys.stderr)
        return 2
    try:
        path, expected_sha, link = _resolve_design_preview(args.project, args.design, args.view)
    except ValueError as exc:
        print(f"agent-orch send-design-link: {exc}", file=sys.stderr)
        return 2
    if thread is not None:
        return _send_thread_design_link(args, path, expected_sha, link)
    return _send_local_image(argparse.Namespace(
        **{**vars(args), "path": path, "dashboard_link": link, "expected_image_sha": expected_sha,
           "request_id": "send-design-link:" + (args.request_id or str(uuid.uuid4())),
           "tags": getattr(args, "tags", None)},
    ))


def _send_thread_design_link(args, path, expected_sha, link, key=None):
    from .file_delivery import (ATTACHMENT_MAX_BYTES, CHAT_ATTACHMENT_PURPOSE, AttachmentError,
                                bounded_read, checked_receipt, sanitized_filename, validated_media_type)

    # Use the same verified local Design resolution and managed PNG upload as
    # desk publications. A retry key is scoped to the thread, including upload.
    command = _image_command(link)
    key = key or "design:" + hashlib.sha256((args.request_id or str(uuid.uuid4())).encode()).hexdigest()
    if path is None:
        return _assistant_call(args, {"type": "thread_ledger.thread.post", "thread_id": args.thread,
            "key": key, "message": args.caption.strip(), "dashboard_link": link})
    try:
        data = bounded_read(path, ATTACHMENT_MAX_BYTES)
        filename = sanitized_filename(path.name)
        if (validated_media_type(filename, data[:16]) != "image/png"
                or hashlib.sha256(data).hexdigest() != expected_sha):
            raise AttachmentError("dashboard_link_png_required")
        upload = asyncio.run(upload_blob_once(load_config(), data, timeout=args.timeout,
            purpose=CHAT_ATTACHMENT_PURPOSE, filename=filename, request_id=f"{args.thread}:{key}"))
        if upload.get("type") != "upload_blob.ok":
            print(f"agent-orch {command}: preview upload failed", file=sys.stderr)
            return 1
        receipt = checked_receipt(upload, data, filename, "image/png")
    except ServiceCredentialUnavailable:
        raise
    except (OSError, ValueError, AttachmentError):
        print(f"agent-orch {command}: recorded PNG could not be verified or uploaded", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - keep transport details local
        print(f"agent-orch {command}: preview upload failed", file=sys.stderr)
        return 1
    return _assistant_call(args, {"type": "thread_ledger.thread.post", "thread_id": args.thread,
        "key": key, "message": args.caption.strip(), "dashboard_link": link,
        "attachment_ids": [receipt["upload_id"]]})


_CATALOG_BOARD_ID = r"[a-z0-9][a-z0-9-]{1,63}"
_DASHBOARD_SEGMENT = r"[a-z0-9][a-z0-9-]{0,79}"
_REQUEST_ID = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"


def _image_command(dashboard_link):
    if not dashboard_link:
        return "send-image"
    return "send-design-link" if dashboard_link.get("dashboard") == "design" else "send-dashboard-link"


def dashboard_thread_key(dashboard: str, request_id: str) -> str:
    """A bounded thread post key: 74 characters for any board and request ID."""
    return "dashboard:" + hashlib.sha256(f"{dashboard}\n{request_id}".encode()).hexdigest()


def send_dashboard_link(args: argparse.Namespace) -> int:
    """Post a link to any dashboard Web can open. Design goes through send-design-link unchanged."""
    if args.dashboard == "design":
        if len(args.segments) not in (2, 3) or any(getattr(args, name, None) is not None for name in ("title", "subtitle", "image")):
            print("agent-orch send-dashboard-link: design takes <project> <design> [view] and reads its "
                  "title and picture from the Design library", file=sys.stderr)
            return 2
        project, design, *view = args.segments
        return send_design_link(argparse.Namespace(**{
            **{key: value for key, value in vars(args).items() if key not in {"dashboard", "segments", "title", "subtitle", "image"}},
            "project": project, "design": design, "view": view[0] if view else None}))
    if not re.fullmatch(_CATALOG_BOARD_ID, args.dashboard) or len(args.segments) > 3 or any(
            not re.fullmatch(_DASHBOARD_SEGMENT, part) for part in args.segments):
        print("agent-orch send-dashboard-link: invalid dashboard ID or target segment", file=sys.stderr)
        return 2
    if args.request_id is not None and not re.fullmatch(_REQUEST_ID, args.request_id):
        print("agent-orch send-dashboard-link: invalid request ID", file=sys.stderr)
        return 2
    if any(value is not None and not value.strip() for value in (args.title, args.subtitle)):
        print("agent-orch send-dashboard-link: --title and --subtitle must not be empty", file=sys.stderr)
        return 2
    thread = getattr(args, "thread", None)
    if thread is not None and (not re.fullmatch(r"thr-[0-9a-f]{32}", thread)
            or any(getattr(args, name, None) for name in ("to", "note_type", "ref", "why", "tags", "none_reason", "from_stream_id"))):
        print("agent-orch send-dashboard-link: --thread requires an exact thread ID and its own posting options", file=sys.stderr)
        return 2
    link: dict[str, object] = {"dashboard": args.dashboard}
    if args.segments:
        link["target"] = {"path": list(args.segments)}
    for field in ("title", "subtitle"):
        if getattr(args, field) is not None:
            link[field] = getattr(args, field).strip()
    # An older reader shows this line when it cannot draw the card.
    caption = (args.caption or "").strip() or (args.title or "").strip() or f"Dashboard: {args.dashboard}"
    path = expected_sha = None
    if args.image is not None:
        path = Path(args.image).expanduser()
        try:
            from .file_delivery import bounded_read

            data = bounded_read(path, SEND_IMAGE_MAX_BYTES)
        except (OSError, ValueError):
            print(f"agent-orch send-dashboard-link: --image must be a readable PNG of at most "
                  f"{SEND_IMAGE_MAX_BYTES} bytes", file=sys.stderr)
            return 2
        if _detect_image_mime(data) != "image/png":
            print("agent-orch send-dashboard-link: --image must be a PNG", file=sys.stderr)
            return 2
        expected_sha = hashlib.sha256(data).hexdigest()
    request_id = args.request_id or str(uuid.uuid4())
    args = argparse.Namespace(**{**vars(args), "caption": caption})
    if thread is not None:
        return _send_thread_design_link(args, path, expected_sha, link, dashboard_thread_key(args.dashboard, request_id))
    return _send_local_image(argparse.Namespace(
        **{**vars(args), "path": path, "dashboard_link": link, "expected_image_sha": expected_sha,
           "request_id": f"send-dashboard-link:{args.dashboard}:{request_id}",
           "tags": getattr(args, "tags", None)},
    ))


def send_image(args: argparse.Namespace) -> int:
    """Attach a local PNG/JPEG to your OWN conversation so the operator sees the
    real image in Pentacle chat (mobile + desktop), openable in the viewer.

    Exit codes: 0 delivered, 1 send error, 2 bad input, 66 not authorized."""
    return _send_local_image(args)


def _send_local_image(args: argparse.Namespace) -> int:
    dashboard_link = getattr(args, "dashboard_link", None)
    command = _image_command(dashboard_link)
    from_stream_id = getattr(args, "from_stream_id", None) or env_stream_id()
    if not from_stream_id:
        print(
            f"agent-orch {command}: cannot determine your stream id; run inside a "
            "seat (AGENT_ORCH_STREAM_ID) or pass --from-stream-id",
            file=sys.stderr,
        )
        return 2
    if dashboard_link and args.path is None:
        caption = args.caption.strip()
        timeout = float(args.timeout)
        published = _send_image_to_composite(args, None, caption, timeout, from_stream_id)
        if published is not None:
            return published
        return _post_send_image(load_config(), {
            "type": "send_image", "from_stream_id": from_stream_id, "caller_stream_id": from_stream_id,
            "attachments": [], "caption": caption, "dashboard_link": dashboard_link, "request_id": args.request_id,
        }, command, timeout, {})
    path = Path(args.path).expanduser()
    try:
        if dashboard_link:
            from .file_delivery import bounded_read

            data = bounded_read(path, SEND_IMAGE_MAX_BYTES)
        else:
            data = path.read_bytes()
    except FileNotFoundError:
        if dashboard_link:
            print(f"agent-orch {command}: recorded PNG became unavailable", file=sys.stderr)
            return 2
        print(f"agent-orch {command}: file not found: {path}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        if dashboard_link:
            print(f"agent-orch {command}: recorded PNG became unavailable", file=sys.stderr)
            return 2
        print(f"agent-orch {command}: cannot read {path}: {exc}", file=sys.stderr)
        return 2
    if not data:
        print(f"agent-orch {command}: file is empty", file=sys.stderr)
        return 2
    mime = _detect_image_mime(data)
    if mime is None:
        print(
            f"agent-orch {command}: unsupported image type (only PNG and JPEG are accepted)",
            file=sys.stderr,
        )
        return 2
    if len(data) > SEND_IMAGE_MAX_BYTES:
        print(
            f"agent-orch {command}: image is {len(data)} bytes; the limit is "
            f"{SEND_IMAGE_MAX_BYTES} bytes",
            file=sys.stderr,
        )
        return 2
    source_sha = hashlib.sha256(data).hexdigest()
    if dashboard_link and (mime != "image/png" or source_sha != args.expected_image_sha):
        print(f"agent-orch {command}: recorded PNG failed verification", file=sys.stderr)
        return 2
    caption = (getattr(args, "caption", "") or "").strip()
    timeout = float(args.timeout)
    config = load_config()
    published = _send_image_to_composite(args, path, caption, timeout, from_stream_id)
    if published is not None:
        return published
    try:
        upload = asyncio.run(upload_blob_once(config, data, timeout=timeout))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - surface a stable transport error
        print(f"agent-orch {command}: blob upload failed: {exc}", file=sys.stderr)
        return 1
    if upload.get("type") != "upload_blob.ok":
        print(
            f"agent-orch {command}: blob upload failed: "
            f"{upload.get('error_code') or upload.get('type')}",
            file=sys.stderr,
        )
        return 1
    blob_sha = str(upload.get("blob_sha") or source_sha)
    payload: dict[str, object] = {
        "type": "send_image",
        "from_stream_id": from_stream_id,
        "caller_stream_id": from_stream_id,
        "attachments": [{"key": blob_sha, "mime": mime, "bytes": len(data)}],
        "caption": caption,
    }
    if dashboard_link:
        if blob_sha != source_sha:
            print(f"agent-orch {command}: blob receipt did not match the recorded PNG", file=sys.stderr)
            return 1
        payload.update(dashboard_link=dashboard_link, request_id=args.request_id)
    return _post_send_image(config, payload, command, timeout, {
        "blob_sha": blob_sha,
        **({"source_path": str(path)} if dashboard_link is None else {}),
        "source_sha256": source_sha,
        "bytes": len(data),
    })


def _post_send_image(config, payload, command, timeout, receipt):
    try:
        response = asyncio.run(send_image_once(config, payload, timeout=timeout))
    except PermissionError as exc:
        print(f"agent-orch {command}: not authorized: {exc}", file=sys.stderr)
        return 66
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - stable transport error surface
        print(f"agent-orch {command}: {exc}", file=sys.stderr)
        return 1
    if response.get("type") == "send_image.ok":
        # `event_id` is the durable transcript row — the retrievable delivery
        # receipt (survives reconnect/history).
        print(json.dumps(
            {
                "ok": True,
                "stream_id": response.get("stream_id"),
                "event_id": response.get("event_id"),
                **({"blob_sha": receipt["blob_sha"]} if "blob_sha" in receipt else {}),
                "content_kind": response.get("content_kind"),
                "duplicate": response.get("duplicate", False),
                **{key: value for key, value in receipt.items() if key != "blob_sha"},
            },
            indent=2,
        ))
        return 0
    error_code = response.get("error_code")
    print(json.dumps(
        {
            "ok": False,
            "type": response.get("type"),
            "error_code": error_code,
            "error": response.get("error"),
        },
        indent=2,
    ), file=sys.stderr)
    # The daemon returns authorization failures as a typed send_image.error
    # response (not a raised PermissionError), so map those codes to exit 66;
    # everything else is a generic send error (exit 1). Bad local input already
    # returned 2 before any RPC.
    if error_code in {"stream_ownership_unverified", "authentication_required"}:
        return 66
    return 1


#: The service stored nothing and asks for the same report again. The pauses belong to the command,
#: so that no agent has to time them.
REPORT_RETRY_PAUSES_S = (5.0, 15.0)


def _file_report(config: Config, request: dict[str, object], timeout: float) -> dict[str, object]:
    for pause in REPORT_RETRY_PAUSES_S:
        response = asyncio.run(report_once(config, request, timeout=timeout))
        if response.get("error_code") != "report_try_again":
            return response
        print(f"agent-orch report: not stored yet, the same report goes out again in {pause:.0f} s", file=sys.stderr)
        time.sleep(pause)
    return asyncio.run(report_once(config, request, timeout=timeout))


def report(args: argparse.Namespace) -> int:
    if getattr(args, "terminate", False) and args.status == "progress":
        print("agent-orch report: validation failed: report: --terminate is incompatible with --status=progress", file=sys.stderr)
        return 2
    # Seat-only and self-closing workers can report a proactive errand at 0.
    # Other open seats must name the commission their parent is awaiting.
    msg_id_omitted = args.msg_id is None
    if msg_id_omitted:
        if not getattr(args, "terminate", False) and getattr(args, "completion_kind", None) != "seat_only":
            print(
                "agent-orch report: validation failed: --msg-id is required unless --terminate is used; "
                "use --msg-id 0 explicitly for a proactive non-terminating report",
                file=sys.stderr,
            )
            return 2
        args.msg_id = 0
    if args.status in {"error", "aborted"} and not args.reason and args.result is None and args.result_file is None:
        exc = SchemaError(
            "missing_reason",
            "reason is required for error and aborted reports",
            violations=[{"field": "reason", "code": "missing_field", "detail": "reason is required", "missing": True}],
        )
        message = _format_report_payload_validation_failure(exc, args.status, msg_id=args.msg_id)
        print(f"agent-orch report: validation failed:\n{message}", file=sys.stderr)
        # pop2: this early error/aborted rejection is also a terminal report that
        # would otherwise vanish for a self-close seat — record it too.
        _best_effort_record_report_rejection(args.status, args.msg_id)
        return 2
    try:
        payload, blob_bytes = _report_payload_from_args(args)
    except FileNotFoundError as exc:
        print(f"agent-orch report: validation failed: {exc}", file=sys.stderr)
        return 2
    except OverflowError as exc:
        print(f"agent-orch report: validation failed: {exc}", file=sys.stderr)
        return 2
    except (ValueError, SchemaError) as exc:
        message = _format_report_payload_validation_failure(exc, args.status, msg_id=args.msg_id)
        print(f"agent-orch report: validation failed:\n{message}", file=sys.stderr)
        _best_effort_record_report_rejection(args.status, args.msg_id)
        return 2

    # Check the composed payload so flags, inline JSON and result files follow
    # the same rule. Termination must not silently file a QA re-read at msg 0.
    if msg_id_omitted and payload.get("qa_verdict") is not None:
        print(
            "agent-orch report: validation failed: QA reports require an explicit --msg-id "
            "even with --terminate; use the numeric message id of the current commission",
            file=sys.stderr,
        )
        return 2

    config = load_config()
    from_stream_id = getattr(args, "from_stream_id", None) or discover_leader_stream_id_short(config)
    if not from_stream_id:
        print("agent-orch report: validation failed: stream_id_unknown", file=sys.stderr)
        return 2
    if not _require_stream_id("report", from_stream_id):
        return 2
    report_id = args.report_id or str(uuid.uuid4())
    terminate_decision: dict[str, object] | None = None
    if getattr(args, "terminate", False):
        try:
            terminate_decision = _resolve_self_terminate(config, from_stream_id)
        except ServiceCredentialUnavailable:
            raise
        except Exception as exc:
            print(
                f"agent-orch report: terminate classification failed: {exc}",
                file=sys.stderr,
            )
            return 5
        _emit_self_terminate_decision(
            path=str(terminate_decision.get("path") or ""),
            stream_id=from_stream_id,
            parent=terminate_decision.get("parent_stream_id") if isinstance(terminate_decision.get("parent_stream_id"), str) else None,
            parent_offline_for_s=terminate_decision.get("parent_offline_for_s") if isinstance(terminate_decision.get("parent_offline_for_s"), (int, float)) else None,
            operator_confirm_auto=bool(terminate_decision.get("operator_confirm_auto")),
        )

    request: dict[str, object] = {
        "type": "report",
        "report_id": report_id,
        "from_stream_id": from_stream_id,
        "msg_id": args.msg_id,
        "status": args.status,
        **payload,
    }
    # The authenticated-caller identity (env only — never snapshot discovery, so
    # an explicit --from-stream-id override still skips the snapshot). The daemon
    # rejects a from_stream_id that does not match this caller, so a misused
    # `--from-stream-id <other-stream>` can no longer attribute or terminate
    # another seat. Omitted when unset: a tokenless caller asserts no identity.
    caller_stream_id = env_stream_id()
    if caller_stream_id:
        request["caller_stream_id"] = caller_stream_id
    if getattr(args, "terminate", False):
        request["terminate"] = True
        if terminate_decision and terminate_decision.get("operator_confirm_auto"):
            request["close_on_ingest"] = True
    if getattr(args, "discharges", None):
        request["discharges"] = list(getattr(args, "discharges"))
    timeout = float(args.timeout)
    try:
        if blob_bytes is not None:
            upload = asyncio.run(upload_blob_once(config, blob_bytes, timeout=timeout))
            if upload.get("type") != "upload_blob.ok":
                print(f"agent-orch report: upload failed: {upload.get('error_code') or upload.get('type')}", file=sys.stderr)
                return 5
            request["result_blob_sha"] = upload.get("blob_sha")
        response = _file_report(config, request, timeout)
    except TimeoutError:
        print("agent-orch report: timeout waiting for report response", file=sys.stderr)
        durable_report = _verify_report_durability_after_transport_error(
            config,
            from_stream_id=from_stream_id,
            report_id=report_id,
            timeout=timeout,
        )
        if durable_report is not None:
            return _finish_durable_report_recovery(
                config,
                from_stream_id=from_stream_id,
                report_id=report_id,
                timeout=timeout,
                payload=payload,
                durable_report=durable_report,
                state="confirmed_after_timeout",
            )
        return 67
    except PermissionError as exc:
        print(f"agent-orch report: auth failed: {exc}", file=sys.stderr)
        return 66
    except OSError as exc:
        print(f"agent-orch report: chat_streamd unreachable: {exc}", file=sys.stderr)
        durable_report = _verify_report_durability_after_transport_error(
            config,
            from_stream_id=from_stream_id,
            report_id=report_id,
            timeout=timeout,
        )
        if durable_report is not None:
            return _finish_durable_report_recovery(
                config,
                from_stream_id=from_stream_id,
                report_id=report_id,
                timeout=timeout,
                payload=payload,
                durable_report=durable_report,
                state="confirmed_after_transport_error",
            )
        return 64
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch report: connection dropped after request may have been sent: {exc}", file=sys.stderr)
        durable_report = _verify_report_durability_after_transport_error(
            config,
            from_stream_id=from_stream_id,
            report_id=report_id,
            timeout=timeout,
        )
        if durable_report is not None:
            return _finish_durable_report_recovery(
                config,
                from_stream_id=from_stream_id,
                report_id=report_id,
                timeout=timeout,
                payload=payload,
                durable_report=durable_report,
                state="confirmed_after_transport_error",
            )
        return 65
    if response.get("type") == "report.indeterminate":
        durable_report = _verify_report_durability_after_transport_error(
            config,
            from_stream_id=from_stream_id,
            report_id=report_id,
            timeout=timeout,
        )
        if durable_report is not None:
            return _finish_durable_report_recovery(
                config,
                from_stream_id=from_stream_id,
                report_id=report_id,
                timeout=timeout,
                payload=payload,
                durable_report=durable_report,
                state="confirmed_after_indeterminate",
            )
    if response.get("type") == "report.ok":
        if not _governance_echo_is_durable(payload, response):
            return 2
    print(json.dumps(response, separators=(",", ":")))
    for warning in response.get("warnings", []):
        if not isinstance(warning, dict):
            continue
        print(
            "agent-orch report: warning: "
            f"{warning.get('code') or 'report_warning'}: {warning.get('message') or ''}",
            file=sys.stderr,
        )
    if response.get("type") == "report.ok":
        notice_delivery = (
            response.get("notice_delivery")
            if isinstance(response.get("notice_delivery"), dict)
            else None
        )
        notice_target = str(
            response.get("to_stream_id")
            or (notice_delivery or {}).get("to_stream_id")
            or ""
        )
        # The requested close is always evaluated; an unsatisfied notice decides
        # the exit only after any close outcome.
        notice_exit = 0
        if args.status in {"done", "error", "aborted"} and notice_target and not (
            notice_delivery is not None
            and _notice_delivery_is_authoritative(
                notice_delivery, to_stream_id=notice_target,
            )
        ):
            if notice_delivery is not None and _report_admission_is_exact(
                notice_delivery, report_id=report_id, to_stream_id=notice_target,
            ):
                print(
                    "agent-orch report: report durable and admitted; parent notice pending native proof: "
                    f"{notice_delivery.get('delivery_status') or 'unknown'} to {notice_target} "
                    f"correlation {notice_delivery.get('tell_id')}; do not resubmit",
                    file=sys.stderr,
                )
            else:
                print(
                    "agent-orch report: parent notice not delivered: "
                    f"{(notice_delivery or {}).get('error_code') or (notice_delivery or {}).get('delivery_status') or 'missing_notice_delivery'} "
                    f"to {notice_target} "
                    f"correlation {(notice_delivery or {}).get('tell_id') or 'unknown'}; report remains durable",
                    file=sys.stderr,
                )
                notice_exit = 7
        if getattr(args, "terminate", False):
            if response.get("durability_ack") is not True:
                print(
                    "agent-orch report: terminate refused: report_durability_ack_missing",
                    file=sys.stderr,
                )
                return 5
            if not terminate_decision or not terminate_decision.get("operator_confirm_auto"):
                error_code = str((terminate_decision or {}).get("error_code") or "terminate_refused")
                print(
                    f"agent-orch report: terminate refused: {error_code}",
                    file=sys.stderr,
                )
                # report.ok still ingested daemon-side; CLI returns nonzero so the
                # caller (leader / operator) knows to take over the close.
                return 6
            if response.get("closed") is True:
                return notice_exit
            if response.get("closed") is False:
                print(
                    f"agent-orch report: terminate close failed: {response.get('close_error') or response.get('close_reason') or 'close_failed'}",
                    file=sys.stderr,
                )
                return 5
            try:
                close_response = asyncio.run(
                    close_once(
                        config,
                        from_stream_id,
                        reason="report_terminate",
                        timeout=timeout,
                        operator_confirm=True,
                        from_stream_id=from_stream_id,
                        caller_stream_id=from_stream_id,
                        disposition_waived_reason=getattr(args, "disposition_waived_reason", None),
                    )
                )
            except ServiceCredentialUnavailable:
                raise
            except Exception as exc:
                print(f"agent-orch report: terminate close failed: {exc}", file=sys.stderr)
                return 5
            if _close_intent_saved(close_response):
                print(_CLOSE_SAVED_NOTICE, file=sys.stderr)
                return notice_exit
            if close_response.get("type") != "close.ok":
                print(
                    f"agent-orch report: terminate close failed: {close_response.get('error') or close_response.get('error_code') or close_response.get('type')}",
                    file=sys.stderr,
                )
                return 5
        return notice_exit
    error_code = str(response.get("error_code") or "report_error")
    print(f"agent-orch report: report rejected: {error_code}", file=sys.stderr)
    if response.get("hint"):
        print(f"agent-orch report: hint: {response['hint']}", file=sys.stderr)
    # The JSON line went to stdout; flush it so the reason stays last under `2>&1 | tail`.
    sys.stdout.flush()
    print(
        _rejected_line(
            response.get("schema_violations"),
            f"{error_code}: {response.get('error_message') or ''}".rstrip(": "),
        ),
        file=sys.stderr,
    )
    if error_code in {"report_id_replay_conflict"}:
        return 4
    if error_code in {"stream_unknown", "result_blob_unknown"}:
        return 3
    return 2


def grant_self_token(args: argparse.Namespace) -> int:
    """Bootstrap-once: ask chat_streamd to mint an AGENT_ORCH_STREAM_TOKEN for
    the target stream id and print the plaintext to stdout. From a fresh
    operator shell on the daemon host, without seat/service identity, use:

        agent-orch grant-self-token --stream node:session

    Token-less env-seat bootstrap is refused. Authenticated seats need the
    server's existing operator-authority opt-in for privileged token grants.
    Refused if the session already has a token (`token_already_set`). Typed
    exit codes mirror the other direct verbs: 0 ok, 1 grant_token.error,
    2 invalid stream id, 64 daemon unreachable, 67 timeout.
    """
    config = load_config()
    stream_id = (
        getattr(args, "stream_id", None)
        or os.environ.get("AGENT_ORCH_STREAM_ID")
        or os.environ.get("PENTACLE_STREAM_ID")
    )
    if not stream_id or ":" not in stream_id:
        print(
            "agent-orch grant-self-token: stream id required "
            "(env AGENT_ORCH_STREAM_ID/PENTACLE_STREAM_ID or --stream <host:session>)",
            file=sys.stderr,
        )
        return 2
    try:
        response = asyncio.run(
            grant_token_once(config, stream_id, timeout=args.timeout)
        )
    except TimeoutError:
        print("grant_token: timeout", file=sys.stderr)
        return 67
    except OSError as exc:
        print(f"grant_token: chat_streamd unreachable: {exc}", file=sys.stderr)
        return 64
    if response.get("type") == "grant_token.ok":
        token = response.get("stream_token") or ""
        if not token:
            print("grant_token.ok missing stream_token", file=sys.stderr)
            return 1
        # Plaintext to stdout only — caller captures via $(...) and exports.
        print(token)
        return 0
    err = response.get("error") or "grant_token_error"
    msg = response.get("message") or err
    print(f"grant_token: {err}: {msg}", file=sys.stderr)
    return 1


def await_spawn(args: argparse.Namespace) -> int:
    payload: dict[str, object] = {
        "type": "await_spawn",
        "timeout": args.timeout,
    }
    if args.request_id:
        payload["spawn_request_id"] = args.request_id
    if args.stream_id:
        payload["stream_id"] = args.stream_id
    try:
        response = asyncio.run(
            await_spawn_once(
                load_config(),
                payload,
                timeout=max(30.0, float(args.timeout) + 5.0),
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error(
            "await_spawn",
            payload.get("request_id") if isinstance(payload.get("request_id"), str) else None,
            exc,
        )
        _print_response(response)
        print(f"agent-orch await-spawn: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("ok") else 1


def list_sessions(args: argparse.Namespace) -> int:
    try:
        timeout = getattr(args, "timeout", None)
        snapshot = fetch_snapshot(
            load_config(),
            timeout=float(timeout) if timeout is not None else None,
            events_mode="summary",
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("snapshot", None, exc)
        _print_response(response)
        print(f"agent-orch list: {message}", file=sys.stderr)
        return exit_code
    sessions = snapshot.get("sessions", [])
    print(json.dumps(sessions if isinstance(sessions, list) else [], separators=(",", ":")))
    return 0


def models(args: argparse.Namespace) -> int:
    try:
        response = asyncio.run(
            spawn_catalog_get_once(
                load_config(),
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f"agent-orch models: chat_streamd unavailable: {exc}", file=sys.stderr)
        return 64
    _print_response(response)
    return 0 if response.get("type") == "spawn_catalog_get.ok" else 1


def visibility_set(args: argparse.Namespace) -> int:
    try:
        response = asyncio.run(
            set_visibility_once(
                load_config(),
                args.stream_id,
                args.value,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except ValueError as exc:
        print(f"agent-orch visibility set: validation failed: {exc}", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("set_visibility", None, exc)
        _print_response(response)
        print(f"agent-orch visibility set: {message}", file=sys.stderr)
        return exit_code
    print(json.dumps(_public_session_reply(response), separators=(",", ":")))
    return 0 if response.get("type") == "set_visibility.ok" else 1


def spec_update(args: argparse.Namespace) -> int:
    config = load_config()
    caller_stream_id = getattr(args, "from_stream_id", None) or discover_leader_stream_id_short(config)
    try:
        response = asyncio.run(
            spec_update_once(
                config,
                args.stream_id,
                args.spec_command,
                getattr(args, "spec_id", ""),
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
                from_stream_id=caller_stream_id,
            )
        )
    except ValueError as exc:
        print(f"agent-orch spec {args.spec_command}: validation failed: {exc}", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("session.spec_update", None, exc)
        _print_response(response)
        print(f"agent-orch spec {args.spec_command}: {message}", file=sys.stderr)
        return exit_code
    print(json.dumps(_public_session_reply(response), separators=(",", ":")))
    return 0 if response.get("type") == "session.spec_update.ok" else 1


def _truncate_inspect_text(text: str, max_text: int | None) -> str:
    if max_text is None or len(text) <= max_text:
        return text
    if max_text <= 3:
        return "." * max_text
    return text[: max_text - 3] + "..."


def _print_inspect_pretty(response: dict[str, object], *, max_text: int | None = 160) -> None:
    inspect = response.get("inspect") if isinstance(response.get("inspect"), dict) else response
    if not isinstance(inspect, dict):
        print(json.dumps(response, separators=(",", ":")))
        return
    print(f"stream_id: {inspect.get('stream_id')}")
    session = inspect.get("session") if isinstance(inspect.get("session"), dict) else {}
    print("session:")
    for key in (
        "status",
        "online",
        "role",
        "role_source",
        "opened_at",
        "closed_at",
        "close_kind",
        "self_close_on_completion",
        "no_connectors",
        "requested_model",
        "requested_effort",
        "effective_model",
        "effective_effort",
        "routing_integrity",
        "routing_integrity_reason",
        "routing_integrity_updated_at",
        "bootstrap_state",
        "usage",
    ):
        print(f"  {key}: {session.get(key)}")
    attribution = inspect.get("attribution") if isinstance(inspect.get("attribution"), dict) else {}
    if attribution.get("suspected_cause"):
        print("Attribution:")
        for key in (
            "suspected_cause",
            "correlated_audit_id",
            "correlated_request_id",
            "actor_stream_id",
            "actor_trusted",
            "death_audit_id",
            "last_seen_pane_pid",
        ):
            if key in attribution:
                print(f"  {key}: {attribution.get(key)}")
    close_audit = inspect.get("close_audit") if isinstance(inspect.get("close_audit"), dict) else {}
    if close_audit:
        print("close_audit:")
        for key in (
            "disposition",
            "close_kind",
            "actor_kind",
            "closed_by",
            "auth_kind",
            "reason",
            "request_id",
            "created_at",
        ):
            if key in close_audit:
                print(f"  {key}: {close_audit.get(key)}")
    guidelines = inspect.get("assistant_guidelines")
    if isinstance(guidelines, dict):
        print("assistant_guidelines:")
        for key in ("seat", "identity", "delivered_at", "delivery_status", "matches_current"):
            print(f"  {key}: {guidelines.get(key)}")
    deferred = inspect.get("deferred_reap")
    if isinstance(deferred, dict):
        print("deferred_reap:")
        for key in ("host", "requested_at", "attempts", "last_error", "done_at", "exhausted_at"):
            print(f"  {key}: {deferred.get(key)}")
    events = inspect.get("recent_events") if isinstance(inspect.get("recent_events"), list) else []
    print(f"recent_events: {len(events)}")
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("kind") or event.get("type") or "event"
        text = str(event.get("text") or event.get("content") or "")
        text = _truncate_inspect_text(text, max_text)
        print(f"  - {kind}: {text}")
    report = inspect.get("existing_report")
    if isinstance(report, dict):
        print("existing_report:")
        for key in (
            "report_id",
            "ledger_row_id",
            "from_stream_id",
            "recovery_for_stream_id",
            "msg_id",
            "status",
            "synthesis_kind",
            "degraded",
            "degradation_reason",
            "missing_fields",
            "summary",
            "reason",
        ):
            if key in report:
                print(f"  {key}: {report.get(key)}")
    else:
        print("existing_report: null")
    send_frames = inspect.get("send_frames") if isinstance(inspect.get("send_frames"), list) else []
    print(f"send_frames: {len(send_frames)}")
    for frame in send_frames:
        if not isinstance(frame, dict):
            continue
        frame_type = frame.get("type") or frame.get("kind") or "send.frame"
        delivery = frame.get("delivery")
        reason = frame.get("reason")
        state = frame.get("state")
        attempt = frame.get("attempt") or frame.get("attempts")
        parts = [str(frame_type)]
        for label, value in (("delivery", delivery), ("reason", reason), ("state", state), ("attempt", attempt)):
            if value is not None:
                parts.append(f"{label}={value}")
        print(f"  - {' '.join(parts)}")


def thread(args: argparse.Namespace) -> int:
    from .wsclient import _one_shot_rpc
    identity = resolve_outbound_identity()
    if identity.kind not in {"service", "ambiguous"} and not seat_credential_source_present():
        print("agent-orch thread: unauthorized (verified seat token required)", file=sys.stderr)
        return 2
    payload = defer_stream_token({"type": "thread.read", "request_id": f"thread-{uuid.uuid4()}",
                                  "child_stream_id": args.child}, keep=False, require=True)
    if args.limit is not None:
        payload["limit"] = args.limit
    if args.cursor is not None:
        payload["cursor"] = args.cursor
    try:
        response = asyncio.run(_one_shot_rpc(load_config(), payload, prefix="thread", timeout=args.timeout))
    except SeatCredentialUnavailable:
        print("agent-orch thread: unauthorized (verified seat token required)", file=sys.stderr)
        return 2
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, code, _ = _direct_rpc_transport_error("thread.read", payload["request_id"], exc)
        _print_response(response)
        return code
    _print_response(response)
    return 0 if response.get("type") == "thread.read.ok" else 1


def inspect(args: argparse.Namespace) -> int:
    if not _require_stream_id("inspect", args.stream_id):
        return 2
    try:
        config = load_config()
        response = asyncio.run(
            inspect_stream_once(
                config,
                args.stream_id,
                msg_id=args.msg_id,
                event_tail=args.event_tail,
                include_usage_provenance=getattr(args, "usage_provenance", False),
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("inspect_stream", None, exc)
        _print_response(response)
        print(f"agent-orch inspect: {message}", file=sys.stderr)
        return exit_code
    raw = response.get("inspect") if isinstance(response.get("inspect"), dict) else response
    if args.json:
        print(json.dumps(raw, separators=(",", ":")))
    elif response.get("type") == "inspect_stream.ok" or response.get("ok"):
        max_text = None if getattr(args, "full", False) else getattr(args, "max_text", None) or 160
        _print_inspect_pretty(response, max_text=max_text)
        if getattr(args, "usage_provenance", False) and "usage_provenance" in raw:
            print("usage_provenance:", json.dumps(raw["usage_provenance"]))
    else:
        print(json.dumps(response, separators=(",", ":")), file=sys.stderr)
    return 0 if response.get("type") == "inspect_stream.ok" or response.get("ok") else 1


def ledger_get(args: argparse.Namespace) -> int:
    try:
        response = asyncio.run(
            ledger_get_once(
                load_config(),
                args.tell_id,
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("ledger_get", None, exc)
        _print_response(response)
        print(f"agent-orch ledger get: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "ledger_get.ok" else 1


def inbound_audit(args: argparse.Namespace) -> int:
    try:
        config = load_config()
        stream_id = args.stream_id or discover_leader_stream_id_short(config)
        if not stream_id:
            print("agent-orch audit inbound: validation failed: stream_id_unknown", file=sys.stderr)
            return 2
        response = asyncio.run(
            inbound_audit_once(
                config,
                stream_id,
                limit=int(args.limit),
                timeout=float(getattr(args, "timeout", 30.0) or 30.0),
            )
        )
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        response, exit_code, message = _direct_rpc_transport_error("inbound_audit", None, exc)
        _print_response(response)
        print(f"agent-orch audit inbound: {message}", file=sys.stderr)
        return exit_code
    _print_response(response)
    return 0 if response.get("type") == "inbound_audit.ok" else 1


# The env names propagated by `agent-orch ssh`. Documented invariant:
# any addition requires a spec (see spec_pentacle_agent_orch_leader_auto_bind_2026_05_18).
SSH_SEND_ENV_NAMES = (
    "PENTACLE_STREAM_ID",
    "AGENT_ORCH_STREAM_ID",
    "AGENT_ORCH_STREAM_TOKEN_FILE",
    "AGENT_ORCH_STREAM_TOKEN",
)


def ssh_passthrough(ssh_args: list[str]) -> int:
    """Transparently exec ssh(1) with Pentacle stream env SendEnv hints
    injected immediately after the ssh argv, then all user-supplied tokens verbatim.

    Uses os.execvp so signals, exit codes, and tty handling are identical to invoking
    ssh directly. Does not return on success; on OSError (ssh not on PATH) the caller
    surfaces the error like any other CLI failure.
    """
    send_env = "SendEnv=" + " ".join(SSH_SEND_ENV_NAMES)
    argv = ["ssh", "-o", send_env, *ssh_args]
    os.execvp("ssh", argv)
    # execvp does not return on success; this line is unreachable in practice.
    return 1


def compact(args: argparse.Namespace) -> int:
    request_id = args.request_id or f"compact-{uuid.uuid4()}"
    print(f"compact request: {request_id}", file=sys.stderr)
    return _coordination_request(args, {"type": "compact", "request_id": request_id})


def watch_wake(args: argparse.Namespace) -> int:
    kind = args.watch_wake_kind
    target = args.watch_wake_target
    verb = target if target in {"list", "cancel"} else "register"
    payload: dict[str, object] = {"type": f"{kind}.{verb}",
        "request_id": args.request_id or str(uuid.uuid4())}
    if verb == "cancel":
        if not args.watch_wake_id:
            print(f"agent-orch {kind} cancel: id required", file=sys.stderr)
            return 2
        payload["id"] = args.watch_wake_id
    elif verb == "register":
        if kind == "wake":
            payload.update({"in": args.wake_in, "at": args.wake_at,
                            "note": args.note, "urgent": args.urgent})
        else:
            payload.update(child_stream_id=target, on=args.on, repeat=args.repeat)
    return _coordination_request(args, payload)


def _usage_account_selector(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a non-empty account selector")
    return value


def usage(args: argparse.Namespace) -> int:
    """Read one host's current Claude/Codex account-period usage (/usage limits)."""
    from agent_orch import usage_readback

    if getattr(args, "account", None) is not None:
        from . import account_cli
        return account_cli.usage(args)

    if getattr(args, "unplaced", False):
        from agent_orch import usage_unplaced

        try:
            summary = usage_unplaced.read(args.data_dir)
        except (OSError, Exception) as exc:  # noqa: BLE001 - one readable error line
            print(f"agent-orch usage --unplaced: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(summary, separators=(",", ":")) if args.json else usage_unplaced.render(summary))
        return 0
    if not args.host:
        print("agent-orch usage: --host is required (or --unplaced)", file=sys.stderr)
        return 2
    max_age = args.max_age_seconds
    if max_age is None:
        env_val = os.environ.get("PENTACLE_USAGE_MAX_AGE_SECONDS")
        max_age = int(env_val) if env_val and env_val.isdigit() else usage_readback.DEFAULT_MAX_AGE_SECONDS
    try:
        from .stream_id import env_stream_id
        rows = usage_readback.managed_rows(args.host, max_age) if env_stream_id() else None
        if rows is None:
            rows = usage_readback.read_host(args.host, max_age_s=max_age)
    except usage_readback.UsageReadbackError as exc:
        print(f"agent-orch usage: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(rows, separators=(",", ":")))
    else:
        print(usage_readback.render_table(rows))
    return 0


# Resolve from the services root `_shared` was imported from: the checkout's
# services/ in a source tree, <release>/app/services in a fleet release (put on
# sys.path by pentacle_release.pth; agent_orch itself sits in site-packages there).
USAGE_ROLLUP_TOOL = Path(_shared.__file__).resolve().parents[1] / "chat-stream-v2" / "tools" / "usage_rollup.py"
USAGE_SCORECARD_TOOL = USAGE_ROLLUP_TOOL.with_name("scorecard.py")


def usage_rollup_passthrough(rollup_args: list[str]) -> int:
    """`agent-orch usage rollup ...`: run the read-only rollup tool from this checkout or release.

    The tool reads the collector host's ledger (docs/usage_accounting.md § Rollup and
    calibration); every token after `rollup` is passed verbatim, so its own
    --help, --json and selectors apply. PENTACLE_USAGE_ROLLUP_TOOL overrides the path.
    """
    tool = Path(os.environ.get("PENTACLE_USAGE_ROLLUP_TOOL") or USAGE_ROLLUP_TOOL)
    if not tool.is_file():
        print(f"agent-orch usage rollup: tool not found at {tool}", file=sys.stderr)
        return 2
    return subprocess.call([sys.executable, str(tool), *rollup_args])


def usage_scorecard_passthrough(args: list[str]) -> int:
    tool = USAGE_SCORECARD_TOOL
    if not tool.is_file():
        print(f"agent-orch usage scorecard: tool not found at {tool}", file=sys.stderr)
        return 2
    return subprocess.call([sys.executable, str(tool), *args])


def build_parser() -> argparse.ArgumentParser:
    parser = AgentOrchArgumentParser(prog="agent-orch")
    subparsers = parser.add_subparsers(dest="command", required=True)

    start_parser = subparsers.add_parser("start", help="Deprecated no-op; verbs connect direct to chat_streamd.")
    start_parser.add_argument("--workspace", help=argparse.SUPPRESS)
    start_parser.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    start_parser.add_argument("--as", dest="as_override", help=argparse.SUPPRESS)
    start_parser.set_defaults(func=start)

    stop_parser = subparsers.add_parser("stop", help="Deprecated no-op; no local wrapper is running.")
    stop_parser.add_argument("--workspace", help=argparse.SUPPRESS)
    stop_parser.add_argument("--kill-children", action="store_true", help=argparse.SUPPRESS)
    stop_parser.set_defaults(func=stop)

    compact_parser = subparsers.add_parser("compact", help="Request context compaction for this seat now.")
    compact_parser.add_argument("--request-id", help="Reuse this ID when retrying the same request.")
    compact_parser.add_argument("--timeout", type=float, default=30.0)
    compact_parser.set_defaults(func=compact)

    for kind in ("wake", "watch"):
        timer_parser = subparsers.add_parser(kind)
        timer_parser.add_argument("watch_wake_target", nargs="?", default="register",
                                  help="child stream id (watch), list, or cancel")
        timer_parser.add_argument("watch_wake_id", nargs="?")
        timer_parser.add_argument("--request-id")
        timer_parser.add_argument("--timeout", type=float, default=30.0)
        timer_parser.set_defaults(func=watch_wake, watch_wake_kind=kind)
        if kind == "wake":
            times = timer_parser.add_mutually_exclusive_group()
            times.add_argument("--in", dest="wake_in")
            times.add_argument("--at", dest="wake_at")
            timer_parser.add_argument("--note", default="")
            timer_parser.add_argument("--urgent", action="store_true")
        else:
            timer_parser.add_argument("--on")
            timer_parser.add_argument("--repeat", action="store_true")

    def _no_connectors_flag(parser: argparse.ArgumentParser, help_text: str) -> None:
        # Absent unless given: a stored handoff's intent digest covers every parsed
        # argument, so a new default would make its exact retry look changed.
        parser.add_argument("--no-connectors", action="store_true", default=argparse.SUPPRESS, help=help_text)

    spawn_parser = subparsers.add_parser("spawn")
    _no_connectors_flag(spawn_parser, (
        "Start this Claude seat without the account's connectors (mail, chat, files, calendar and every other "
        "one) and without web search and fetch. It stays that way for resumes, handoffs and child seats. Such "
        "a seat can start only Claude seats, cannot create a schedule and cannot hold an authority role. Not "
        "with --at or --delay. This is not a sandbox: the seat can still run commands and use the programs "
        "and logins on its machine."))
    spawn_parser.add_argument("--account", help="Named account within existing launch authority; retained for delayed/recurring work. Omitted fresh launches use the target default.")
    spawn_parser.add_argument("--pool-override-reason",help="Current primary/operator: override one spawn's pool control")
    spawn_parser.add_argument("--pool-authority-ref",help="Authority receipt for that one spawn")
    spawn_parser.add_argument("--no-watch", action="store_true", help="Skip the default parent watch")
    spawn_parser.add_argument(
        "--question-id", help="Hold this start on one of your open questions; a direct start returns "
                              "retryable question_pending until the answer permits it, --at/--delay waits durably.")
    spawn_parser.add_argument("--permit-option", dest="question_permit_value",
                              help="The option value whose choice permits this start.")
    spawn_parser.add_argument("--confirm-token", dest="question_confirm_token",
                              help="A unique chat reply that maps to --permit-option.")
    start_thread_cli.add_arguments(spawn_parser)
    spawn_parser.add_argument("--provider", help="Legacy provider (optional for --handoff), or an authorized routing override.")
    spawn_parser.add_argument(
        "--model",
        help="Per-spawn model override. Supports claude aliases and codex model ids.",
    )
    spawn_parser.add_argument("--effort", help="Per-spawn reasoning effort for Claude or Codex; defaults are resolved by the agent_orch profile.")
    model_routing_cli.add_intent_flags(spawn_parser)
    spawn_parser.add_argument("--host")
    spawn_parser.add_argument("--qa-spec-id", type=_spec_id_arg)
    spawn_parser.add_argument("--qa-surface", help="Stable QA acceptance surface slug")
    spawn_parser.add_argument("--qa-cycle", type=int, help="Current diagnosis epoch (starts at 1); same-scope repair reviews stay in this cycle, and only spec-issue diagnose advances it")
    spawn_parser.add_argument(
        "--cwd",
        metavar="ABS_PATH",
        help="Start the seat in this absolute project directory (immediate spawns only).",
    )
    spawn_parser.add_argument("--role")
    spawn_parser.add_argument("--lane-id", help="Select the lane for an ambiguous spec membership.")
    spawn_parser.add_argument("--provision-only", action="store_true", help="FD: provision a promptless lead; bind and explicitly activate its lane before sending work.")
    spawn_parser.add_argument("--phase")
    spawn_parser.add_argument(
        "--spec-id",
        type=_spec_id_arg,
        action="append",
        help="Work-folder spec id to tag the spawned stream; repeat for multiple tags.",
    )
    thread_parser = subparsers.add_parser("thread")
    thread_parser.add_argument("child")
    thread_parser.add_argument("--limit", type=int)
    thread_parser.add_argument("--cursor")
    thread_parser.add_argument("--timeout", type=float, default=30.0)
    thread_parser.set_defaults(func=thread)

    from . import thread_ledger_cli
    thread_ledger_cli.register(subparsers, thread_ledger)
    thread_ledger_cli.register_summary(subparsers, thread_ledger)
    heartbeat_parser = subparsers.add_parser("heartbeat", help="Read or record the outside timer heartbeat")
    heartbeat_actions = heartbeat_parser.add_subparsers(dest="heartbeat_action", required=True)
    heartbeat_actions.add_parser("status", help="Read heartbeat settings and receipts").set_defaults(func=heartbeat)
    heartbeat_actions.add_parser("checks", help="Read each fleet check's mode, schedule and outstanding reason"
                                 ).set_defaults(func=heartbeat)
    heartbeat_remove = heartbeat_actions.add_parser(
        "check-remove", help="Stop a check and reset its interval while keeping its evidence and cursor")
    heartbeat_remove.add_argument("key", help="The check key, such as fleet or guidance")
    heartbeat_remove.set_defaults(func=heartbeat)
    heartbeat_ping = heartbeat_actions.add_parser("ping", help="Submit a timer run over native loopback")
    heartbeat_ping.add_argument("--current", required=True, type=Path, help="Timer run receipt as JSON")
    heartbeat_ping.add_argument("--url", help="Override the configured native loopback URL")
    heartbeat_ping.set_defaults(func=heartbeat)
    spawn_parser.add_argument("--objective", help="One-line objective; derived from the brief when omitted and truncated to 120 code points")
    spawn_parser.add_argument(
        "--visibility", choices=["default", "nested", "hidden"],
        help="For an operator standby chat, use default from the current front desk with a roster "
             "objective and no initial prompt or role. See the agent-orch README standby chat recipe.",
    )
    spawn_parser.add_argument("--parent")
    spawn_parser.add_argument("--handoff", action="store_true")
    spawn_parser.add_argument("--handoff-from", help="Front desk: use this source stream with --handoff --account.")
    spawn_parser.add_argument(
        "--confirm-model-change",
        dest="confirm_model_change",
        action="store_true",
        help="Suppress the compatibility warning for a changed handoff tuple; never required for execution.",
    )
    spawn_parser.add_argument("--disposition-waived", dest="disposition_waived_reason", help="Waive handoff in_progress spec disposition gate with a required reason.")
    spawn_parser.add_argument(
        "--resume",
        metavar="SESSION_ID",
        help=(
            "Reopen a closed Codex seat or a dead/closed Claude seat by native session UUID, "
            "continuing its transcript on the original stream. Codex requires the retained "
            "account binding. Use --top-level from a parent seat. Incompatible with --handoff/--parent."
        ),
    )
    spawn_parser.add_argument(
        "--top-level",
        action="store_true",
        help=(
            "Suppress parent auto-inference for an explicit top-level spawn. "
            "Useful with --resume from inside a registered session; incompatible with --handoff/--parent."
        ),
    )
    schedule_time_group = spawn_parser.add_mutually_exclusive_group()
    schedule_time_group.add_argument("--at", help="Schedule handoff for an ISO 8601 timestamp with explicit offset.")
    schedule_time_group.add_argument("--delay", help="Schedule handoff after a duration like 3h, 45m, 2h30m, or integer seconds.")
    spawn_parser.add_argument("--allow-past-time", action="store_true")
    spawn_parser.add_argument("--allow-far-future", action="store_true")
    spawn_parser.add_argument(
        "--no-reparent-children",
        dest="reparent_children",
        action="store_false",
        default=None,
        help=(
            "On --handoff, do NOT auto-re-parent the retiring leader's same-host "
            "direct children to the successor. By default a handoff moves them so "
            "they are not left orphaned on the retiring leader. Cross-host children "
            "are never auto-re-parented in v1 regardless of this flag."
        ),
    )
    spawn_parser.add_argument(
        "--self-close-on-completion",
        dest="self_close_on_completion",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Set the spawned seat's self_close_on_completion bit used by `agent-orch report "
            "--terminate` and completion sweep. With neither flag, --visibility hidden and a real parent sets true "
            "(including an inferred parent); --visibility default/nested and handoff-only "
            "spawns leave this bit unset. "
            "--no-self-close-on-completion persists false so a parented seat stays open for "
            "follow-up sends. Explicit true or false requires parent or handoff lineage: "
            "immediate leaderless spawns omit the bit, while scheduled --top-level flags are refused."
        ),
    )
    initial_prompt_group = spawn_parser.add_mutually_exclusive_group()
    initial_prompt_group.add_argument("--initial-prompt")
    initial_prompt_group.add_argument("--initial-prompt-file")
    spawn_parser.add_argument("--timeout", type=float)
    spawn_parser.add_argument("--request-id")
    spawn_parser.add_argument("--wip-override", metavar="REASON", help="Retry this lead spawn under its original key with a one-use desk decision.")
    spawn_parser.add_argument(
        "--idempotency-key",
        help=(
            "Stable dedup key for this logical spawn. Default: sha256 of the "
            "spawn inputs, printed as `spawn key: <key>` on stderr before the "
            "RPC. A retry with the same key returns the existing seat instead "
            "of a duplicate; use it with `spawn cancel`/`spawn status`."
        ),
    )
    spawn_parser.set_defaults(func=spawn)

    # `spawn cancel`/`spawn status` are surfaced as these sibling verbs; a
    # pre-argparse shim in main() rewrites the `spawn <sub>` form to them.
    spawn_cancel_parser = subparsers.add_parser(
        "spawn-cancel",
        description="Cancel an in-flight spawn by idempotency key or request id before it binds.",
    )
    spawn_cancel_parser.add_argument("target", help="idempotency key or request id")
    spawn_cancel_parser.add_argument("--host")
    spawn_cancel_parser.add_argument("--timeout", type=float, default=30.0)
    spawn_cancel_parser.set_defaults(func=spawn_cancel)

    spawn_status_parser = subparsers.add_parser(
        "spawn-status",
        description="Show the outcome/reservation rows and any admission hold for a spawn key or request id.",
    )
    spawn_status_parser.add_argument("target", help="idempotency key or request id")
    spawn_status_parser.add_argument("--host")
    spawn_status_parser.add_argument("--timeout", type=float, default=30.0)
    spawn_status_parser.set_defaults(func=spawn_status)

    spawn_capacity_parser = subparsers.add_parser(
        "spawn-capacity",
        description="Read the live-seat count and ceiling for the calling seat.",
    )
    spawn_capacity_parser.add_argument("--commissioner", help="Direct operator only: inspect a host-qualified commissioner")
    spawn_capacity_parser.add_argument("--timeout", type=float, default=30.0)
    spawn_capacity_parser.set_defaults(func=spawn_capacity)

    spawn_freeze_parser = subparsers.add_parser(
        "spawn-freeze",
        description="Freeze daemon spawn admission for a deploy window (refuses new spawns with spawn_frozen).",
    )
    spawn_freeze_parser.add_argument("--host")
    spawn_freeze_parser.add_argument("--reason", default="")
    spawn_freeze_parser.add_argument("--ttl", type=float, default=900.0, help="hold TTL seconds; self-expires.")
    spawn_freeze_parser.add_argument("--timeout", type=float, default=30.0)
    spawn_freeze_parser.add_argument("--input-provider", choices=["claude","codex"])
    spawn_freeze_parser.add_argument("--input-account")
    spawn_freeze_parser.add_argument("--expected-login-generation")
    spawn_freeze_parser.add_argument("--maintenance-id")
    spawn_freeze_parser.add_argument("--expected-hold-digest")
    spawn_freeze_parser.add_argument("--delegation-dispatch", help="Operator dispatch granting this seat one maintenance hold; pair with --delegation-ruling.")
    spawn_freeze_parser.add_argument("--delegation-ruling", help="Advisor tell with the matching DELEGATED-HOLD v1 scope; pair with --delegation-dispatch.")
    spawn_freeze_parser.set_defaults(func=spawn_freeze)

    spawn_unfreeze_parser = subparsers.add_parser(
        "spawn-unfreeze",
        description="Clear a daemon spawn admission freeze.",
    )
    spawn_unfreeze_parser.add_argument("--host")
    spawn_unfreeze_parser.add_argument("--timeout", type=float, default=30.0)
    spawn_unfreeze_parser.add_argument("--maintenance-id")
    spawn_unfreeze_parser.add_argument("--expected-maintenance-digest")
    spawn_unfreeze_parser.add_argument("--expected-hold-digest")
    spawn_unfreeze_parser.add_argument("--delegation-dispatch", help="Operator dispatch granting this seat one maintenance hold; pair with --delegation-ruling.")
    spawn_unfreeze_parser.add_argument("--delegation-ruling", help="Advisor tell with the matching DELEGATED-HOLD v1 scope; pair with --delegation-dispatch.")
    spawn_unfreeze_parser.set_defaults(func=spawn_unfreeze)

    schedule_parser = subparsers.add_parser("schedule")
    schedule_sub = schedule_parser.add_subparsers(dest="schedule_command", required=True)
    schedule_list_parser = schedule_sub.add_parser("list")
    schedule_list_parser.add_argument("--json", action="store_true")
    schedule_list_parser.add_argument("--state", choices=list(SCHEDULE_STATES))
    schedule_list_parser.add_argument("--from", dest="from_stream_id")
    schedule_list_parser.add_argument("--timeout", type=float, default=30.0)
    schedule_list_parser.set_defaults(func=schedule_list)

    schedule_get_parser = schedule_sub.add_parser("get")
    schedule_get_parser.add_argument("schedule_id")
    schedule_get_parser.add_argument("--json", action="store_true")
    schedule_get_parser.add_argument("--from", dest="from_stream_id")
    schedule_get_parser.add_argument("--timeout", type=float, default=30.0)
    schedule_get_parser.set_defaults(func=schedule_get)

    schedule_cancel_parser = schedule_sub.add_parser("cancel")
    schedule_cancel_parser.add_argument("schedule_id")
    schedule_cancel_parser.add_argument("--request-id")
    schedule_cancel_parser.add_argument("--from", dest="from_stream_id")
    schedule_cancel_parser.add_argument("--timeout", type=float, default=30.0)
    schedule_cancel_parser.set_defaults(func=schedule_cancel)

    schedule_reschedule_parser = schedule_sub.add_parser("reschedule")
    schedule_reschedule_parser.add_argument("schedule_id")
    schedule_reschedule_time = schedule_reschedule_parser.add_mutually_exclusive_group(required=True)
    schedule_reschedule_time.add_argument("--at")
    schedule_reschedule_time.add_argument("--delay")
    schedule_reschedule_parser.add_argument("--allow-past-time", action="store_true")
    schedule_reschedule_parser.add_argument("--allow-far-future", action="store_true")
    start_thread_cli.add_arguments(schedule_reschedule_parser)
    schedule_reschedule_parser.add_argument("--request-id")
    schedule_reschedule_parser.add_argument("--from", dest="from_stream_id")
    schedule_reschedule_parser.add_argument("--timeout", type=float, default=30.0)
    schedule_reschedule_parser.set_defaults(func=schedule_reschedule)

    schedule_run_parser = schedule_sub.add_parser("run")
    schedule_run_parser.add_argument("schedule_id")
    schedule_run_parser.add_argument("--request-id")
    schedule_run_parser.add_argument("--from", dest="from_stream_id")
    schedule_run_parser.add_argument("--timeout", type=float, default=30.0)
    schedule_run_parser.set_defaults(func=schedule_run)
    schedule_receipt_parser = schedule_sub.add_parser("receipt")
    schedule_receipt_parser.add_argument("operation_request_id")
    schedule_receipt_parser.add_argument("--phase", required=True)
    schedule_receipt_parser.add_argument("--from", dest="from_stream_id")
    schedule_receipt_parser.add_argument("--timeout", type=float, default=30.0)
    schedule_receipt_parser.set_defaults(func=schedule_receipt)

    schedule_recurring_parser = schedule_sub.add_parser(
        "recurring", help="Durable recurring spawn rules (nightly, weekdays, weekly) in an IANA time zone",
    )
    recurring_sub = schedule_recurring_parser.add_subparsers(dest="recurring_command", required=True)

    def _recurring_common(parser: argparse.ArgumentParser, *, creating: bool) -> None:
        parser.add_argument("--name", required=creating)
        parser.add_argument("--every", choices=["daily", "weekdays", "weekly"], required=creating)
        parser.add_argument("--at-time", dest="at_time", metavar="HH:MM", required=creating,
                            help="24-hour wall time in the rule's zone")
        parser.add_argument("--tz", help="IANA zone (default America/Chicago)")
        parser.add_argument("--days", help="weekly only: comma list, e.g. mon,wed")
        parser.add_argument("--provider", help="Legacy provider, or an authorized routing override.")
        parser.add_argument("--account", help="named provider account retained until fire")
        parser.add_argument("--model", help=None if creating else (
            "on another creator's rule (bound front desk only): accepted only when the new "
            "provider or account cannot run the stored model"))
        parser.add_argument("--effort")
        parser.add_argument("--host")
        parser.add_argument("--role")
        parser.add_argument("--phase")
        parser.add_argument("--qa-spec-id", type=_spec_id_arg)
        parser.add_argument("--qa-surface")
        parser.add_argument("--qa-cycle", type=int)
        model_routing_cli.add_intent_flags(parser)
        parser.add_argument("--visibility", choices=["default", "nested", "hidden"])
        parser.add_argument("--parent", help="assistant (default, resolved at fire time), none, or a stream id")
        parser.add_argument("--spec-id", type=_spec_id_arg, action="append", required=creating)
        parser.add_argument("--objective")
        start_thread_cli.add_arguments(parser)
        prompt_group = parser.add_mutually_exclusive_group(required=creating)
        prompt_group.add_argument("--initial-prompt")
        prompt_group.add_argument("--initial-prompt-file")
        parser.add_argument("--request-id")
        parser.add_argument("--from", dest="from_stream_id")
        parser.add_argument("--timeout", type=float, default=30.0)

    recurring_add = recurring_sub.add_parser("add")
    _recurring_common(recurring_add, creating=True)
    _no_connectors_flag(recurring_add, argparse.SUPPRESS)  # refused in words, not as an unknown argument
    recurring_add.set_defaults(func=schedule_recurring_add)
    recurring_set = recurring_sub.add_parser("set")
    recurring_set.add_argument("recurring_id")
    _recurring_common(recurring_set, creating=False)
    recurring_set.add_argument("--reason", help=(
        "required when the bound front desk switches another creator's rule; such a switch "
        "takes only --provider, --account and --model and keeps the rule paused or active"))
    recurring_set.set_defaults(func=schedule_recurring_set)
    recurring_list = recurring_sub.add_parser("list")
    recurring_list.add_argument("--json", action="store_true")
    recurring_list.add_argument("--from", dest="from_stream_id")
    recurring_list.add_argument("--timeout", type=float, default=30.0)
    recurring_list.set_defaults(func=schedule_recurring_list)
    review = recurring_sub.add_parser("review", help="Manage an opt-in recurring review")
    review.add_argument("recurring_id")
    review.add_argument("action", choices=("enroll", "history", "address", "retire", "findings",
                                             "accept", "verify", "dismiss", "reopen", "link", "grant", "publish"))
    review.add_argument("--data", default="{}", help="JSON object with action arguments")
    review.add_argument("--request-id")
    review.add_argument("--from", dest="from_stream_id")
    review.add_argument("--timeout", type=float, default=30.0)
    review.set_defaults(func=schedule_recurring_review)
    recurring_get = recurring_sub.add_parser("get")
    recurring_get.add_argument("recurring_id")
    recurring_get.add_argument("--json", action="store_true")
    recurring_get.add_argument("--from", dest="from_stream_id")
    recurring_get.add_argument("--timeout", type=float, default=30.0)
    recurring_get.set_defaults(func=schedule_recurring_get)
    for name, func in (
        ("pause", schedule_recurring_pause), ("resume", schedule_recurring_resume),
        ("run", schedule_recurring_run), ("rm", schedule_recurring_rm),
    ):
        simple = recurring_sub.add_parser(name)
        simple.add_argument("recurring_id")
        if name in ("pause", "resume"):
            simple.add_argument("--reason", help=f"required when the bound front desk {name}s another creator's rule")
        simple.add_argument("--request-id")
        simple.add_argument("--from", dest="from_stream_id")
        simple.add_argument("--timeout", type=float, default=30.0)
        simple.set_defaults(func=func)

    send_parser = subparsers.add_parser(
        "send",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Deliver a prompt to a sub-agent. Response shapes by retry class:\n"
            "  ok:true, delivery=landed              chat_streamd confirmed the prompt landed.\n"
            "  ok:false, delivery=not_landed, queued_for_redelivery=true\n"
            "                                        target pane was not ready or readback was unconfirmed;\n"
            "                                        queued for redelivery, do not resend; await the report.\n"
            "  ok:false, delivery=not_landed, queued_for_redelivery=false\n"
            "                                        prompt did not land and could not be queued; re-evaluate.\n"
            "  ok:false, error=transport_failed      local transport failed before chat_streamd accepted the send; retry-immediate is safe.\n"
            "  ok:false, error=msg_id_replay_conflict the daemon already accepted this target/msg_id with different payload.\n"
            "  ok:false, error=peer_session_closed   (or host_offline, host_unknown, peer_session_unknown, inbox_invalid) the\n"
            "                                        target is gone or the inputs are wrong; do not retry, re-evaluate.\n"
            "  ok:false, error=send_error            residual catch-all for chat_streamd codes not yet stable; inspect for the\n"
            "                                        underlying error_code before deciding.\n"
            "\n"
            "Note: error=transmit_failed is the prior name for transport_failed; it remains accepted as an alias on input\n"
            "but new code emits transport_failed.\n"
            "\n"
            "During daemon retries, progress is printed to stderr unless --quiet is set.\n"
            "Only the terminal delivery result controls the exit code.\n"
            "Exit codes: 0 landed, 1 send error, 64 unreachable, 65 connection dropped, 66 auth failed,\n"
            "67 timeout, 75 accepted but deferred/queued, 76 not delivered and not queued."
        ),
    )
    send_parser.add_argument(
        "--retry",
        action="store_true",
        help=(
            "Retry the same msg_id after a previous not_landed or transport failure. "
            "Routed QA uses a stable request ID for the same commission. Legacy sends use a "
            "new request ID unless --request-id is set. Reconcile uncertain results using "
            "the reconcile_command."
        ),
    )
    send_parser.add_argument(
        "--inline-inbox",
        dest="inline_inbox",
        action="store_true",
        help="Deprecated no-op; send always carries validated INBOX_V1 inline.",
    )
    send_parser.add_argument("--quiet", action="store_true", help="Suppress retry progress lines on stderr.")
    send_parser.add_argument("--timeout", type=float, default=30.0)
    send_parser.add_argument("--qa-spec-id", type=_spec_id_arg)
    send_parser.add_argument("--qa-surface", help="Stable QA acceptance surface slug")
    send_parser.add_argument("--qa-cycle", type=int, help="Current diagnosis epoch; same-scope repair stays in this cycle, and only spec-issue diagnose advances it")
    send_parser.add_argument("--request-id", type=model_routing_cli.nonblank,
                             help="Reuse this ID to retry the same send.")
    send_parser.add_argument("--provider", help="Authorized QA routing override.")
    send_parser.add_argument("--model", help="Exact model for an authorized QA routing override.")
    send_parser.add_argument("--effort", help="Effort for an authorized QA routing override.")
    model_routing_cli.add_intent_flags(send_parser)
    send_parser.add_argument(
        "stream_id",
        help=f"<host>:<session> stream id, or literal {ASSISTANT_ALIAS} for the assistant's current binding (resolved per attempt; a repeat can duplicate earlier work at the same seat, and after a seat move it can reach the new seat; reconcile an uncertain result at its physical target)",
    )
    send_parser.add_argument("msg_id", type=int)
    send_parser.add_argument("prompt_text")
    send_parser.set_defaults(func=send)

    send_file_parser = subparsers.add_parser(
        "send-file", help="upload a managed file or publish a server-issued upload ID",
        description="Upload-only by default. --to requests daemon-authorized assistant.publish; it grants no authority. An MP4 or MOV video is prepared by the daemon and can also go to --own or --thread. Path checks do not detect secrets inside file contents.",
    )
    file_source = send_file_parser.add_mutually_exclusive_group(required=True)
    file_source.add_argument("path", nargs="?", help="Local allowlisted file, <=25 MiB, or an MP4 or MOV video up to the daemon's limit")
    file_source.add_argument("--upload-id")
    file_source.add_argument("--from-receipt", help="Inline JSON or receipt file; only upload_id is used")
    file_place = send_file_parser.add_mutually_exclusive_group()
    file_place.add_argument("--to", help="Target assistant composite for authorized publication")
    file_place.add_argument("--own", action="store_true", help="Post a video in this seat's own chat")
    file_place.add_argument("--thread", metavar="THREAD_ID", help="Post a video to a thread this seat leads")
    send_file_parser.add_argument("--proactive", action="store_true",
        help="With --to: publish prose/status without dispatch/reply IDs from the current direct-primary binding; request ID defaults to send-file:<upload-id>")
    send_file_parser.add_argument("--note-type", choices=NOTE_TYPES)
    send_file_parser.add_argument("--ref", type=_publication_ref)
    send_file_parser.add_argument("--why", help="With --note-type other: the one-line reason (1-200 characters), logged and never shown")
    send_file_parser.add_argument("--dispatch-id")
    send_file_parser.add_argument("--reply-to-message-id")
    send_file_parser.add_argument("--reply-to-question-id")
    send_file_parser.add_argument("--evidence-refs-json", help="Existing operation/report receipt IDs required by non-prose publication")
    send_file_parser.add_argument("--publish-kind", choices=("prose", "question", "result", "status"))
    send_file_parser.add_argument("--request-id", help="Existing publication key; prose defaults to publish:<dispatch-id>")
    send_file_parser.add_argument("--upload-request-id", help="Reuse for retry of the same upload bytes and metadata")
    send_file_parser.add_argument("--response-state", choices=("acknowledged", "final"))
    send_file_parser.add_argument("--caption", default="")
    send_file_parser.add_argument("--timeout", type=float, default=30.0)
    send_file_parser.set_defaults(func=send_file)

    send_image_parser = subparsers.add_parser(
        "send-image",
        description=(
            "Attach a local PNG/JPEG to your OWN conversation so the operator sees "
            "the real image in Pentacle chat (mobile + desktop) and can open it in "
            "the image viewer. Authenticated by your seat's stream token; the image "
            "posts as your (the agent's) own message. The bound front desk instead "
            "publishes to the operator chat (the composite comes from the daemon binding; --to or "
            "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID override) and needs --note-type "
            "and --ref. Prints the receipt (event id, blob sha, source sha256)."
        ),
    )
    send_image_parser.add_argument("path", help="Path to a local PNG or JPEG image (<=25 MiB).")
    send_image_parser.add_argument("--caption", default="", help="Optional short caption shown with the image.")
    send_image_parser.add_argument("--from-stream-id", dest="from_stream_id", help="Override the caller stream id (defaults to your seat env).")
    send_image_parser.add_argument("--to", help="Assistant composite the front desk publishes to (default: the daemon binding; override: PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID).")
    send_image_parser.add_argument("--note-type", choices=NOTE_TYPES, help="Front desk: note type for the operator chat.")
    send_image_parser.add_argument("--ref", type=_publication_ref, help="Front desk: message|lane|report|wake|tell|owed:<id> the note refers to.")
    send_image_parser.add_argument("--why", help="With --note-type other: the one-line reason.")
    send_image_parser.add_argument("--timeout", type=float, default=30.0)
    send_image_parser.set_defaults(func=send_image)

    design_link_parser = subparsers.add_parser(
        "send-design-link",
        help="Post a Design preview from the host that has the local Design library.",
        description=("Post the verified current revision's recorded PNG to your own chat. "
                     "Run on the Design library host with Node available. The bound front desk publishes "
                     "to its assistant chat using the same note type and reference as send-image."),
    )
    design_link_parser.add_argument("project", help="Design project ID.")
    design_link_parser.add_argument("design", help="Design board ID.")
    design_link_parser.add_argument("view", nargs="?", help="Screen ID. Defaults to the first board screen for the preview.")
    design_link_parser.add_argument("--caption", default="", help="Optional plain caption.")
    design_link_parser.add_argument("--thread", help="Post to this exact thread as its current lead or desk.")
    design_link_parser.add_argument("--request-id", help="Reuse this ID when resuming the same send.")
    design_link_parser.add_argument("--from-stream-id", help="Caller stream ID (defaults to your seat).")
    design_link_parser.add_argument("--to", help="Front desk assistant composite.")
    design_link_parser.add_argument("--note-type", choices=NOTE_TYPES, help="Front desk publication note type.")
    design_link_parser.add_argument("--ref", type=_publication_ref, help="Front desk publication reference.")
    design_link_parser.add_argument("--why", help="Front desk reason with --note-type other.")
    design_link_parser.add_argument("--timeout", type=float, default=30.0)
    design_link_parser.set_defaults(func=send_design_link)

    dashboard_link_parser = subparsers.add_parser(
        "send-dashboard-link",
        help="Post a link to a dashboard Web can open, shown as a card that opens it.",
        description=("Post a typed link to a catalog dashboard, or to Design (same as send-design-link). "
                     "The message text is --caption, else --title, else 'Dashboard: <dashboard>'. "
                     "Destinations are the same as send-design-link."),
    )
    dashboard_link_parser.add_argument("dashboard", help="Catalog dashboard ID, or design.")
    dashboard_link_parser.add_argument("segments", nargs="*", help="Up to three target segments the dashboard opens "
                                       "(design: <project> <design> [view]).")
    dashboard_link_parser.add_argument("--caption", default="", help="Message text.")
    dashboard_link_parser.add_argument("--title", help="Card title.")
    dashboard_link_parser.add_argument("--subtitle", help="Card subtitle.")
    dashboard_link_parser.add_argument("--image", help="PNG shown on the card.")
    dashboard_link_parser.add_argument("--thread", help="Post to this exact thread as its current lead or desk.")
    dashboard_link_parser.add_argument("--request-id", help="Reuse this ID when resuming the same send.")
    dashboard_link_parser.add_argument("--from-stream-id", help="Caller stream ID (defaults to your seat).")
    dashboard_link_parser.add_argument("--to", help="Front desk assistant composite.")
    dashboard_link_parser.add_argument("--note-type", choices=NOTE_TYPES, help="Front desk publication note type.")
    dashboard_link_parser.add_argument("--ref", type=_publication_ref, help="Front desk publication reference.")
    dashboard_link_parser.add_argument("--why", help="Front desk reason with --note-type other.")
    dashboard_link_parser.add_argument("--timeout", type=float, default=30.0)
    dashboard_link_parser.set_defaults(func=send_dashboard_link)


    send_receipt_parser = subparsers.add_parser(
        "send-receipt", help="read one durable latest receipt for a sent request",
    )
    send_receipt_parser.add_argument("--timeout", type=float, default=30.0)
    send_receipt_parser.add_argument("stream_id")
    send_receipt_parser.add_argument("request_id")
    send_receipt_parser.set_defaults(func=send_receipt)

    send_cancel_parser = subparsers.add_parser(
        "send-cancel",
        description="Ask chat_streamd to cancel an in-flight send retry loop for a msg_id.",
    )
    send_cancel_parser.add_argument("stream_id")
    send_cancel_parser.add_argument("msg_id", type=int)
    send_cancel_parser.add_argument("--timeout", type=float, default=30.0)
    send_cancel_parser.set_defaults(func=send_cancel)

    tell_parser = subparsers.add_parser("tell")
    tell_parser.add_argument(
        "peer_stream_id",
        help=f"<host>:<session> stream id, or literal {ASSISTANT_ALIAS} for the assistant's current binding (resolved per attempt; a repeat can duplicate earlier work at the same seat, and after a seat move it can reach the new seat; reconcile an uncertain result at its physical target)",
    )
    tell_parser.add_argument("text")
    tell_parser.add_argument("--from", dest="from_stream_id")
    tell_parser.add_argument("--ttl", type=_ttl_arg, default=300)
    tell_parser.add_argument("--tell-id")
    tell_parser.add_argument("--advisor-rule-message-id",
                             help="full canonical operator input ID for an exact forward to the retained advisor")
    tell_parser.add_argument(
        "--urgent",
        action="store_true",
        help="reserve the safety order, issue one guarded interrupt, then submit it",
    )
    tell_parser.add_argument(
        "--sanitize",
        action="store_true",
        help="strip ANSI/ESC control sequences from the message instead of "
             "rejecting it — for relaying captured terminal output",
    )
    tell_parser.add_argument("--timeout", type=float, default=30.0)
    tell_parser.set_defaults(func=tell)

    job_warning_parser = subparsers.add_parser(
        "job-warning", help="Send a limited scheduled-job warning to the primary desk",
    )
    job_warning_parser.add_argument("--fault", required=True)
    job_warning_parser.add_argument("--when", required=True)
    job_warning_parser.add_argument("--count", required=True, type=int)
    job_warning_parser.add_argument("--receipt", required=True)
    job_warning_parser.set_defaults(func=job_warning)

    assistant_parser = subparsers.add_parser(
        "assistant", help="typed backend publish/authority operations for an assistant composite",
    )
    assistant_sub = assistant_parser.add_subparsers(dest="assistant_command", required=True)
    brief_parser = assistant_sub.add_parser('brief', help='Read the daemon front-desk brief')
    brief_parser.add_argument('--composite-stream-id')
    brief_parser.add_argument('--timeout', type=float, default=30.0)
    brief_parser.set_defaults(func=assistant_brief)
    assistant_publish_parser = assistant_sub.add_parser(
        "publish", help="publish backend prose to the daemon-owned composite stream",
    )
    assistant_publish_parser.add_argument("--request-id", required=True)
    assistant_publish_parser.add_argument("--composite-stream-id", required=True)
    assistant_publish_parser.add_argument("--proactive", action="store_true", help="publish prose/status, optionally with attachments, from the current direct-primary binding")
    assistant_publish_parser.add_argument("--home-person", action="append", help="Name for a proactive Home post. Repeat for a shared post.")
    assistant_publish_parser.add_argument("--note-type", choices=NOTE_TYPES)
    assistant_publish_parser.add_argument("--ref", type=_publication_ref)
    assistant_publish_parser.add_argument("--why", help="With --note-type other: the one-line reason (1-200 characters), logged and never shown")
    assistant_publish_parser.add_argument("--dispatch-id")
    assistant_publish_parser.add_argument("--reply-to-message-id")
    assistant_publish_parser.add_argument(
        "--reply-to-message-ids", nargs="+",
        help="every input this one publication answers (dispatch batch), including --reply-to-message-id",
    )
    for publication in (assistant_publish_parser, send_file_parser):
        publication.add_argument("--reply-set", help="Cover a complete group from pending-replies or classify, including 17+ inputs")
        publication.add_argument("--reply-subset", nargs="+", metavar="ID",
                            help="With --reply-set, select up to 16 none or general_question inputs including the anchor")
    assistant_publish_parser.add_argument("--reply-to-question-id")
    assistant_publish_parser.add_argument(
        "--publish-kind", choices=("prose", "question", "result", "status"), required=True,
    )
    assistant_publish_parser.add_argument("--response-state", choices=("acknowledged", "final"))
    assistant_publish_parser.add_argument("--about-thread-id", help="Explicit ordinary thread label on a Home publication")
    assistant_publish_parser.add_argument("--attachment-ids-json")
    assistant_publish_parser.add_argument("--evidence-refs-json")
    assistant_publish_parser.add_argument("--timeout", type=float, default=30.0)
    assistant_publish_parser.add_argument("--message", required=True)
    for publication in (assistant_publish_parser, send_file_parser, send_image_parser, design_link_parser, dashboard_link_parser):
        publication.add_argument("--tag", dest="tags", action="append",
                                 help="Publication goal:<id>, lane:<id>, thread:<id>, management, idea, issue, general_question, or none (repeatable)")
        publication.add_argument("--none-reason", help="Explain --tag none in one nonblank line of up to 200 characters")
    from .file_delivery import promise_options
    for publication in (assistant_publish_parser, send_file_parser):
        promise_options(publication)
    classify_parser = assistant_sub.add_parser(
        "classify", help="classify each pending input by its exact tags before replying")
    classify_parser.add_argument("--request-id", required=True)
    classify_parser.add_argument("--composite-stream-id", help="Defaults to the primary assistant")
    classify_parser.add_argument("--dispatch-id", help="Required except for --correct-about")
    classify_parser.add_argument(
        "--inputs-json",
        help='JSON map input_id -> {"tags": ["goal:<id>"|"lane:<id>"|"thread:<id>"|"management"|"idea"|"issue"|"general_question"|"none"], '
             '"none_reason": "...", "about_thread_ids": ["thr-..."], "answer": "leads" or "desk", "answer_reason": "operations", "cross_lane_ruling" or "lead_unreachable", "home_decision": {"kind": "new_discussion|continue|direct_action|no_action"}}; '
             'with --correct-about use only about_thread_ids and the answer; omit or pass - to read stdin')
    correction_modes = classify_parser.add_mutually_exclusive_group()
    correction_modes.add_argument(
        "--correct", action="store_true",
        help="correct tags of named, still-unanswered members of an existing pass: bumps the pass revision, invalidates stale --reply-set digests, preserves the member list and accepted replies")
    correction_modes.add_argument("--correct-about", action="store_true",
                                  help="Replace or clear one saved Home association by independent link revision")
    classify_parser.add_argument("--expected-revision", type=int,
                                 help="Required with --correct or --correct-about; use current pass or link revision")
    classify_parser.add_argument("--timeout", type=float, default=30.0)
    classify_parser.set_defaults(func=assistant_classify)
    opening = assistant_sub.add_parser(
        "open-discussion", help="Open the saved Home discussion once in a planner Chat, or withdraw it")
    opening.add_argument("--dispatch-id", required=True)
    opening.add_argument("--expected-revision", required=True, type=int,
                         help="Current pass revision from pending-replies")
    opening.add_argument("--withdraw", metavar="message:ID",
                         help="Withdraw the open discussion, citing the later operator cancellation or correction")
    opening.add_argument("--reason", help="With --withdraw, one nonblank line of up to 200 characters")
    opening.add_argument("--composite-stream-id", help="Defaults to the primary assistant")
    opening.add_argument("--timeout", type=float, default=120.0)
    opening.set_defaults(func=assistant_open_discussion)
    pending_parser = assistant_sub.add_parser(
        "pending-replies", help="list the still-unanswered operator inputs to classify before a first reply")
    pending_parser.add_argument("--composite-stream-id", help="Defaults to the primary assistant")
    pending_target = pending_parser.add_mutually_exclusive_group(required=True)
    pending_target.add_argument("--dispatch-id")
    pending_target.add_argument("--about-message-id", "--about-id", dest="about_id",
                                help="Read a saved Home input or publication:KEY association and revision")
    pending_parser.add_argument("--timeout", type=float, default=30.0)
    pending_parser.set_defaults(func=assistant_pending_replies)
    priorities_parser = assistant_sub.add_parser("priorities", help="read and manage ranked priorities")
    priorities_sub = priorities_parser.add_subparsers(dest="priorities_action", required=True)
    for action in ("list", "add", "move", "remove", "owner"):
        p = priorities_sub.add_parser(action)
        p.add_argument("--composite-stream-id"); p.add_argument("--timeout", type=float, default=30)
        p.set_defaults(func=assistant_priorities)
        if action in {"move", "remove", "owner"}: p.add_argument("id")
        if action in {"add", "move"}: p.add_argument("--rank", type=int, required=True)
        if action == "add":
            p.add_argument("--label", required=True); p.add_argument("--words", required=True)
            p.add_argument("--owner"); p.add_argument("--spec-id")
        if action in {"add", "move"}: p.add_argument("--source", required=True)
        if action == "remove":
            source = p.add_mutually_exclusive_group(required=True)
            source.add_argument("--source"); source.add_argument("--done", action="store_true")
        if action == "owner": p.add_argument("--owner", required=True)
        if action == "list": p.add_argument("--revision", type=int); p.add_argument("--json", action="store_true")
    guidance_parser = assistant_sub.add_parser("guidance", help="read guidance review batches and record their review")
    guidance_sub = guidance_parser.add_subparsers(dest="guidance_action", required=True)
    for action in ("read", "review"):
        p = guidance_sub.add_parser(action)
        p.add_argument("--composite-stream-id", help="Defaults to the primary assistant")
        p.add_argument("--timeout", type=float, default=30)
        p.set_defaults(func=assistant_guidance)
        p.add_argument("batch_id")
        if action == "read":
            p.add_argument("--part", type=int, help="One part of the batch; default is every part")
            p.add_argument("--packet", action="store_true", help="Also return the stored packet")
        else:
            p.add_argument("--status", choices=("reviewed", "failed"), required=True)
            p.add_argument("--epoch", help="current rollback ticket from guidance read")
            p.add_argument("--covered-parts", help="Comma-separated part numbers the reviewer covered")
            p.add_argument("--cost", type=int); p.add_argument("--findings", type=int); p.add_argument("--context-gaps", type=int)
    retro_parser = assistant_sub.add_parser("retro", help="record and decide retro proposals")
    retro_sub = retro_parser.add_subparsers(dest="retro_action", required=True)
    for action in ("open", "show", "decide", "revise", "withdraw", "dispatch", "settle", "note", "feedback", "context"):
        p = retro_sub.add_parser(action)
        p.add_argument("--composite-stream-id", help="Defaults to the primary assistant")
        p.add_argument("--timeout", type=float, default=30)
        p.set_defaults(func=assistant_retro)
        if action in {"show", "revise", "withdraw", "dispatch", "note", "feedback", "context"}: p.add_argument("report_id")
        if action in {"revise", "feedback"}: p.add_argument("ordinal", type=int)
        if action in {"withdraw", "note"}: p.add_argument("--ordinal", type=int)
        if action == "note":
            p.add_argument("--message-id", required=True)
            p.add_argument("--version", type=int, help="Also record this message as the showing of that version of --ordinal")
        if action == "revise": p.add_argument("--shown-message-id", required=True, help="The published message that shows the new version")
        if action == "feedback":
            p.add_argument("--kind", choices=("useless", "duplicate", "wrong", "other"), required=True)
            p.add_argument("--note", required=True); p.add_argument("--input-identity", required=True)
        if action == "context":
            p.add_argument("--input-identity", required=True)
            p.add_argument("--desk-note", help="The desk's own remark, carried in a separate labelled field; the operator's words come from the input")
            p.add_argument("--ordinals", help="Comma-separated proposal numbers under discussion")
        if action == "settle":
            p.add_argument("proposal_id"); p.add_argument("version", type=int)
            p.add_argument("--outcome", choices=("done", "not_sent"), required=True); p.add_argument("--ref")
            p.add_argument("--attempt", type=int, required=True, help="The attempt number the dispatch claim returned; a settlement for any other attempt is refused")
        for flag, needed, what in (("proposals", action == "open", "open"), ("decisions", action == "decide", "decide"), ("proposal", action == "revise", "revise")):
            if action == what:
                group = p.add_mutually_exclusive_group()
                group.add_argument("--" + flag, help="JSON, inline")
                group.add_argument("--" + flag + "-file", help="JSON file")
        if action == "open": p.add_argument("--report-message-id", required=True)
        if action == "decide": p.add_argument("--input-identity", required=True)
    owed_parser = assistant_sub.add_parser("owed", help="read and manage follow-up items")
    owed_sub = owed_parser.add_subparsers(dest="owed_action", required=True)
    for action in ("open", "close", "list", "show", "remind", "edit", "done", "cancel", "snooze", "pause", "resume", "relink", "queue", "reconcile"):
        owed_flags_parser = owed_sub.add_parser(action)
        owed_flags_parser.add_argument("--composite-stream-id", help="Defaults to the primary assistant")
        owed_flags_parser.add_argument("--timeout", type=float, default=30)
        owed_flags_parser.set_defaults(func=assistant_owed)
        if action == "reconcile":
            owed_flags_parser.add_argument("--home-thread-id", help="Verified private home, required for an empty inventory")
            owed_flags_parser.add_argument("--mapping-file", help="Private JSON map of legacy IDs to verified receipts")
            owed_flags_parser.add_argument("--apply-digest", help="Apply the reviewed snapshot. Default is read-only")
        if action in {"show", "close", "relink"}: owed_flags_parser.add_argument("owed_id")
        if action in {"edit", "done", "cancel", "snooze", "pause", "resume"}:
            # The reminder is named by the user's reply target; an id is only for naming one when no reply target exists.
            owed_flags_parser.add_argument("owed_id", nargs="?")
            owed_flags_parser.add_argument("--by-message", required=True, help="The user's message that asked for this change")
        if action in {"remind", "edit"}:
            owed_flags_parser.add_argument("--text", required=action == "remind")
            owed_flags_parser.add_argument("--at", help="First (or next) notice time: offset-bearing ISO-8601 or +2h")
            owed_flags_parser.add_argument("--every", dest="interval", help="Repeat interval such as 30m, 6h or 1d")
            owed_flags_parser.add_argument("--local-time", help="Daily HH:MM in --tz")
            owed_flags_parser.add_argument("--tz", help="IANA timezone, for example America/Chicago")
            owed_flags_parser.add_argument("--extra", help="Extra notices after the first: 0, a count or unlimited")
        if action == "remind": owed_flags_parser.add_argument("--message-id", required=True)
        if action == "snooze": owed_flags_parser.add_argument("--until", required=True)
        if action in {"open", "edit"}:
            owed_flags_parser.add_argument("--followup-interval", help="Desk promise: interval between internal follow-ups")
            owed_flags_parser.add_argument("--followup-extra", help="Desk promise: extra internal follow-ups, a count or unlimited")
        if action == "open":
            owed_flags_parser.add_argument("--label", required=True)
            source = owed_flags_parser.add_mutually_exclusive_group(required=True)
            source.add_argument("--message-id"); source.add_argument("--publication-key")
            owed_flags_parser.add_argument("--due")
            target = owed_flags_parser.add_mutually_exclusive_group()
            target.add_argument("--spec-id", action="append", help="A spec this promise needs accepted (repeatable with work links enabled)")
            target.add_argument("--lane-id")
            owed_flags_parser.add_argument("--shipped-spec-id", action="append", help="A spec this promise needs only shipped")
            owed_flags_parser.add_argument("--message-only", dest="commitment", action="store_const", const="message",
                                           help="Declare at opening that this promise needs no work")
        if action == "relink":
            owed_flags_parser.add_argument("--add-spec-id", action="append", help="Link a spec that needs acceptance")
            owed_flags_parser.add_argument("--add-shipped-spec-id", action="append", help="Link a spec that needs only shipment")
            owed_flags_parser.add_argument("--drop-spec-id", action="append", help="End an active link (replaced when adding in the same correction)")
            kind = owed_flags_parser.add_mutually_exclusive_group()
            kind.add_argument("--work", dest="commitment", action="store_const", const="work",
                              help="Reconcile an unclassified promise as work")
            kind.add_argument("--message-only", dest="commitment", action="store_const", const="message",
                              help="Reconcile an unclassified promise as message-only")
            owed_flags_parser.add_argument("--reason", required=True, help="Why, 20-300 characters, citing the source receipt")
            owed_flags_parser.add_argument("--by-message", help="The operator message supporting the correction, when there is one")
        if action == "queue":
            owed_flags_parser.add_argument("--group", choices=("attention", "active", "ready", "backlog", "waiting", "parked"))
        if action == "close":
            evidence = owed_flags_parser.add_mutually_exclusive_group(required=True)
            for option in ("delivered-by", "withdrawn-by", "superseded-by"): evidence.add_argument("--"+option)
            evidence.add_argument("--void", action="store_true")
            owed_flags_parser.add_argument("--reason")
        if action == "list":
            state = owed_flags_parser.add_mutually_exclusive_group()
            state.add_argument("--closed", action="store_true"); state.add_argument("--void", action="store_true")
            owed_flags_parser.add_argument("--since")
    assistant_publish_parser.set_defaults(func=assistant_publish)
    assistant_operation_parser = assistant_sub.add_parser(
        "operation", help="submit one fixed typed assistant authority operation",
    )
    assistant_operation_parser.add_argument(
        "--operation", required=True,
        choices=("lane.admit", "lane.bind", "lane.decision", "lane.close", "question.open", "question.cancel", "route.resolve", "authority.request",
                 "work_lane.adopt", "work_lane.set_state", "work_lane.set_lead", "work_lane.set_chat",
                 "work_lane.set_text", "work_lane.update"),
    )
    assistant_operation_parser.add_argument("--request-id", required=True)
    assistant_operation_parser.add_argument("--composite-stream-id", required=True)
    assistant_operation_parser.add_argument("--lane-id")
    assistant_operation_parser.add_argument("--dispatch-id", required=True)
    assistant_operation_parser.add_argument("--expected-lane-version", type=int)
    assistant_operation_parser.add_argument("--evidence-refs-json")
    assistant_operation_parser.add_argument("--reply-to-message-id")
    assistant_operation_parser.add_argument("--payload", required=True)
    assistant_operation_parser.add_argument("--timeout", type=float, default=30.0)
    assistant_operation_parser.set_defaults(func=assistant_operation)
    assistant_binding_parser = assistant_sub.add_parser(
        "binding", help="read the daemon's effective direct-primary binding",
    )
    assistant_binding_parser.add_argument("--timeout", type=float, default=30.0)
    assistant_binding_parser.set_defaults(func=assistant_binding)
    assistant_rebind_parser = assistant_sub.add_parser(
        "rebind", help="atomically change the authenticated direct-primary binding",
    )
    rebind_destination = assistant_rebind_parser.add_mutually_exclusive_group(required=True)
    rebind_destination.add_argument("--target")
    rebind_destination.add_argument("--clear", action="store_true")
    assistant_rebind_parser.add_argument("--generation")
    assistant_rebind_parser.add_argument("--request-id", required=True)
    assistant_rebind_parser.add_argument("--expected-revision", type=int)
    assistant_rebind_parser.add_argument("--timeout", type=float, default=30.0)
    assistant_rebind_parser.set_defaults(func=assistant_rebind)
    transfer_parser = assistant_sub.add_parser('transfer', help='Request/read/cancel a daemon-owned full host transfer')
    transfer_parser.add_argument('action', choices=('request','status','cancel','ready','authorize','authorization-status','authorization-revoke','resume'))
    transfer_parser.add_argument('--command-id')
    transfer_parser.add_argument('--request-id')
    transfer_parser.add_argument('--composite-stream-id')
    transfer_parser.add_argument('--dispatch-id')
    transfer_parser.add_argument('--destination')
    transfer_parser.add_argument('--member', action='append')
    transfer_parser.add_argument('--pointers-file')
    transfer_parser.add_argument('--pointer-digest')
    transfer_parser.add_argument('--authorization-id')
    transfer_parser.add_argument('--expected-revision',type=int)
    transfer_parser.add_argument('--expected-attempt',type=int)
    transfer_parser.add_argument('--attempt-id')
    transfer_parser.add_argument('--expires-at')
    transfer_parser.add_argument('--extension-evidence-file')
    transfer_parser.add_argument('--reason')
    transfer_parser.add_argument('--timeout', type=float, default=30.0)
    transfer_parser.set_defaults(func=assistant_transfer)
    assistant_authority_parser = assistant_sub.add_parser(
        "authority", help="read or hot-rebind the independent assistant lane ruling authority",
    )
    authority_change = assistant_authority_parser.add_mutually_exclusive_group()
    authority_change.add_argument("--set", metavar="STREAM_ID")
    authority_change.add_argument("--disable", action="store_true")
    authority_change.add_argument("--restore", action="store_true")
    authority_change.add_argument("--retry", action="store_true")
    authority_change.add_argument("--session-kinds", metavar="KINDS_OR_NONE")
    assistant_authority_parser.add_argument("--account")
    assistant_authority_parser.add_argument("--model", help="future advisor template model; requires --expected-model and unchanged --session-kinds")
    assistant_authority_parser.add_argument("--expected-model", help="exact prior template model for compare-and-swap")
    assistant_authority_parser.add_argument("--brief-file")
    assistant_authority_parser.add_argument("--request-id")
    assistant_authority_parser.add_argument("--timeout", type=float, default=30.0)
    assistant_authority_parser.set_defaults(func=assistant_authority)
    assistant_ruling_parser = assistant_sub.add_parser(
        "ruling", help="answer one generation-bound assistant lane ruling request",
    )
    assistant_ruling_parser.add_argument("--ruling-request-id", required=True)
    assistant_ruling_parser.add_argument("--request-id", required=True)
    assistant_ruling_parser.add_argument("--ruling", choices=("approve", "revise", "deny"), required=True)
    assistant_ruling_parser.add_argument("--reason")
    assistant_ruling_parser.add_argument("--conditions")
    assistant_ruling_parser.add_argument("--timeout", type=float, default=30.0)
    assistant_ruling_parser.set_defaults(func=assistant_ruling)

    for action in ("advise", "answer"):
        advice_parser = assistant_sub.add_parser(action, help="request or answer one advisor review")
        advice_parser.add_argument("--body-file", required=True)
        advice_parser.add_argument("--request-id", required=action == "answer")
        advice_parser.add_argument("--timeout", type=float, default=30.0)
        if action == "advise":
            advice_parser.add_argument("--work-item", required=True)
        else:
            advice_parser.add_argument("--ruling-request-id", required=True)
        advice_parser.set_defaults(func=assistant_advice, advice_action=action)

    model_routing_cli.register(subparsers)

    from . import account_cli
    account_cli.register(subparsers)
    from . import provider_cli
    provider_cli.register(subparsers)
    from . import agent_stop_cli
    agent_stop_cli.register(subparsers, _coordination_request)
    capacity_parser = subparsers.add_parser("capacity-retry", help="hold, explicitly resume, or inspect Codex capacity retries")
    capacity_parser.add_argument("action", choices=("hold", "resume", "status"))
    capacity_target = capacity_parser.add_mutually_exclusive_group(required=True)
    capacity_target.add_argument("--target")
    capacity_target.add_argument("--all", action="store_true")
    capacity_parser.add_argument("--generation")
    capacity_parser.add_argument("--request-id")
    capacity_parser.add_argument("--from", dest="from_stream_id")
    capacity_parser.add_argument("--timeout", type=float, default=30.0)
    capacity_parser.set_defaults(func=capacity_retry_control)

    park_parser = subparsers.add_parser("park")
    park_parser.add_argument("stream_id")
    park_parser.add_argument("--reason", required=True)
    park_parser.add_argument("--from", dest="from_stream_id")
    park_parser.add_argument("--timeout", type=float, default=30.0)
    park_parser.set_defaults(func=park)

    unpark_parser = subparsers.add_parser("unpark")
    unpark_parser.add_argument("stream_id")
    unpark_parser.add_argument("--event-id")
    unpark_parser.add_argument("--reason")
    unpark_parser.add_argument("--from", dest="from_stream_id")
    unpark_parser.add_argument("--timeout", type=float, default=30.0)
    unpark_parser.set_defaults(func=unpark)

    from .gate_cli import register as register_gate
    register_gate(subparsers)

    hold_parser = subparsers.add_parser("hold")
    hold_sub = hold_parser.add_subparsers(dest="hold_command", required=True)
    hold_acquire = hold_sub.add_parser("acquire")
    hold_acquire.add_argument("resource")
    hold_acquire.add_argument("--reason", required=True)
    hold_acquire.add_argument("--ttl", type=int)
    hold_acquire.add_argument("--owner", help="hold owner stream (default: caller)")
    hold_acquire.add_argument("--from", dest="from_stream_id")
    hold_acquire.add_argument("--timeout", type=float, default=30.0)
    hold_acquire.set_defaults(func=hold)
    hold_release = hold_sub.add_parser("release")
    hold_release.add_argument("resource", metavar="RESOURCE_OR_HOLD_ID")
    hold_release.add_argument("--force", action="store_true")
    hold_release.add_argument("--from", dest="from_stream_id")
    hold_release.add_argument("--timeout", type=float, default=30.0)
    hold_release.set_defaults(func=hold)
    hold_list = hold_sub.add_parser("list")
    hold_list.add_argument("--resource")
    hold_list.add_argument("--json", action="store_true")
    hold_list.add_argument("--from", dest="from_stream_id")
    hold_list.add_argument("--timeout", type=float, default=30.0)
    hold_list.set_defaults(func=hold)

    oblige_parser = subparsers.add_parser("oblige")
    oblige_parser.add_argument("stream")
    oblige_parser.add_argument("text")
    oblige_parser.add_argument("--spec-id", type=_spec_id_arg)
    oblige_parser.add_argument("--expires-in", dest="expires_in", type=int, help="obligation deadline in seconds; unfulfilled expiry sets the target's spec-issue flag")
    oblige_parser.add_argument("--from", dest="from_stream_id")
    oblige_parser.add_argument("--timeout", type=float, default=30.0)
    oblige_parser.set_defaults(func=oblige)

    obligation_parser = subparsers.add_parser("obligation")
    obligation_sub = obligation_parser.add_subparsers(dest="obligation_command", required=True)
    obligation_list = obligation_sub.add_parser("list")
    obligation_list.add_argument("--stream")
    obligation_list.add_argument("--status", choices=["open", "discharged", "waived"])
    obligation_list.add_argument("--json", action="store_true")
    obligation_list.add_argument("--from", dest="from_stream_id")
    obligation_list.add_argument("--timeout", type=float, default=30.0)
    obligation_list.set_defaults(func=obligation)
    obligation_waive = obligation_sub.add_parser("waive")
    obligation_waive.add_argument("obligation_id")
    obligation_waive.add_argument("--reason", required=True)
    obligation_waive.add_argument("--from", dest="from_stream_id")
    obligation_waive.add_argument("--timeout", type=float, default=30.0)
    obligation_waive.set_defaults(func=obligation)

    spec_issue_parser = subparsers.add_parser("spec-issue")
    spec_issue_sub = spec_issue_parser.add_subparsers(dest="spec_issue_command", required=True)
    for verb in ("adjudicate", "diagnose", "show"):
        qa_parser = spec_issue_sub.add_parser(verb)
        qa_parser.add_argument("--spec-id", required=True, type=_spec_id_arg)
        qa_parser.add_argument("--surface", required=True)
        qa_parser.add_argument("--from", dest="from_stream_id")
        qa_parser.add_argument("--timeout", type=float, default=30.0)
        if verb != "show":
            qa_parser.add_argument("--cycle", required=True, type=int)
        if verb == "adjudicate":
            qa_parser.add_argument("report_id")
            validity = qa_parser.add_mutually_exclusive_group(required=True)
            validity.add_argument("--valid", dest="adjudicated_valid", action="store_true")
            validity.add_argument("--void", dest="adjudicated_valid", action="store_false")
            qa_parser.add_argument("--reason", required=True)
            qa_parser.add_argument("--ruling", dest="ruling_id",
                                   help="front-desk or operator ruling id; records the ruling even when the verdict is unchanged")
        elif verb == "diagnose":
            qa_parser.add_argument("--diagnosis-id", required=True)
            qa_parser.add_argument("--diagnosis", required=True)
            qa_parser.add_argument("--pivot", required=True)
        qa_parser.set_defaults(func=spec_issue)

    spec_issue_list = spec_issue_sub.add_parser("list")
    spec_issue_list.add_argument("--stream")
    spec_issue_list.add_argument("--json", action="store_true")
    spec_issue_list.add_argument("--from", dest="from_stream_id")
    spec_issue_list.add_argument("--timeout", type=float, default=30.0)
    spec_issue_list.set_defaults(func=spec_issue)
    spec_issue_clear = spec_issue_sub.add_parser("clear")
    spec_issue_clear.add_argument("--stream", required=True)
    spec_issue_clear.add_argument("--spec-id", required=True, type=_spec_id_arg)
    spec_issue_clear.add_argument("--from", dest="from_stream_id")
    spec_issue_clear.add_argument("--timeout", type=float, default=30.0)
    spec_issue_clear.set_defaults(func=spec_issue)

    notify_parser = subparsers.add_parser("notify")
    notify_mode = notify_parser.add_mutually_exclusive_group(required=True)
    notify_mode.add_argument("--message")
    notify_mode.add_argument("--ask")
    notify_mode.add_argument("--resolve-dedup-key", dest="resolve_dedup_key")
    notify_parser.add_argument("--title")
    notify_parser.add_argument("--producer")
    notify_parser.add_argument("--destination")
    notify_parser.add_argument(
        "--severity", default="info", choices=("info", "warning", "critical")
    )
    notify_parser.add_argument("--ttl", type=int)
    notify_parser.add_argument("--dedup-key")
    notify_parser.add_argument("--button", action="append", default=[])
    notify_parser.add_argument("--actions")
    notify_parser.add_argument("--await-answer", action="store_true", dest="await_answer")
    notify_parser.add_argument("--timeout", type=float, default=30.0)
    notify_parser.add_argument("--from", dest="from_stream_id")
    notify_parser.set_defaults(func=notify)

    investigation_parser = subparsers.add_parser("investigation")
    investigation_sub = investigation_parser.add_subparsers(dest="investigation_command", required=True)
    investigation_decide = investigation_sub.add_parser("decide")
    investigation_decide.add_argument("investigation_id")
    investigation_decide.add_argument(
        "--decision",
        required=True,
        choices=("false_positive", "real_issue", "needs_more_information"),
    )
    investigation_decide.add_argument("--rationale")
    investigation_decide.add_argument("--proposed-fix", dest="proposed_fix")
    investigation_decide.add_argument("--affected-subsystem", dest="affected_subsystem")
    investigation_decide.add_argument("--question-id")
    investigation_decide.add_argument("--timeout", type=float, default=30.0)
    investigation_decide.set_defaults(func=investigation)
    investigation_list = investigation_sub.add_parser("list")
    investigation_list.add_argument("--status", action="append")
    investigation_list.add_argument("--timeout", type=float, default=30.0)
    investigation_list.set_defaults(func=investigation)
    investigation_drain = investigation_sub.add_parser("drain")
    investigation_drain.add_argument("--timeout", type=float, default=30.0)
    investigation_drain.set_defaults(func=investigation)
    investigation_split = investigation_sub.add_parser("split")
    investigation_split.add_argument("investigation_id")
    investigation_split.add_argument("--event-id", required=True)
    investigation_split.add_argument("--timeout", type=float, default=30.0)
    investigation_split.set_defaults(func=investigation)

    role_parser = subparsers.add_parser("role")
    role_sub = role_parser.add_subparsers(dest="role_command", required=True)
    role_set_parser = role_sub.add_parser("set")
    role_set_parser.add_argument("stream_id")
    role_set_parser.add_argument("role")
    role_set_parser.add_argument("--timeout", type=float, default=90.0)
    role_set_parser.set_defaults(func=role_set)
    role_get_parser = role_sub.add_parser("get")
    role_get_parser.add_argument("stream_id")
    role_get_parser.add_argument("--timeout", type=float, default=30.0)
    role_get_parser.set_defaults(func=role_get)

    nexus_parser = subparsers.add_parser("nexus")
    nexus_sub = nexus_parser.add_subparsers(dest="nexus_command", required=True)
    nexus_list = nexus_sub.add_parser("list")
    nexus_list.add_argument("--all", action="store_true")
    nexus_list.add_argument("--scope")
    nexus_list.add_argument("--timeout", type=float, default=30.0)
    nexus_list.set_defaults(func=nexus)
    nexus_context = nexus_sub.add_parser("context")
    nexus_context.add_argument("--since", type=int)
    nexus_context.add_argument("--timeout", type=float, default=30.0)
    nexus_context.set_defaults(func=nexus)
    nexus_inspect = nexus_sub.add_parser("inspect")
    nexus_inspect.add_argument("identifier")
    nexus_inspect.add_argument("--timeout", type=float, default=30.0)
    nexus_inspect.set_defaults(func=nexus)
    nexus_route = nexus_sub.add_parser("route")
    nexus_route.add_argument("domain_id")
    nexus_route.add_argument("--kind", choices=("decision", "issue", "idea", "task", "alert"), required=True)
    nexus_route.add_argument("--message", required=True)
    nexus_route.add_argument("--route-id")
    nexus_route.add_argument("--timeout", type=float, default=30.0)
    nexus_route.set_defaults(func=nexus)

    work_project_cli.add_parser(subparsers)
    work_lane_cli.add_parser(subparsers)
    work_lane_cli.add_work_parser(subparsers)
    screen_cli.add_parser(subparsers)
    external_work_cli.add_parser(subparsers)
    prompt_parser = subparsers.add_parser("prompt")
    prompt_sub = prompt_parser.add_subparsers(dest="prompt_command", required=True)
    prompt_ask_parser = prompt_sub.add_parser("ask")
    prompt_ask_parser.add_argument("--title", required=True)
    prompt_ask_parser.add_argument("--body", required=True)
    prompt_ask_parser.add_argument("--context")
    prompt_ask_parser.add_argument("--question-id")
    home_target = prompt_ask_parser.add_mutually_exclusive_group()
    home_target.add_argument("--home-message", action="append", help="Original Home input ID. Repeat for a joint question.")
    home_target.add_argument("--home-person", action="append", help="Name for an unlinked Home card. Repeat to share.")
    prompt_ask_parser.add_argument(
        "--supersedes", metavar="QUESTION_ID", help="Replace this previous question in the same request.")
    prompt_ask_parser.add_argument("--thread-id", type=_thread_id_arg, help="Source thread ID. The desk uses its protected home after cutoff.")
    prompt_ask_parser.add_argument("--spec-id", type=_spec_id_arg)
    prompt_ask_parser.add_argument("--from", dest="from_stream_id")
    prompt_ask_parser.add_argument("--provider")
    prompt_ask_parser.add_argument("--dedup-key")
    prompt_ask_parser.add_argument("--ttl", type=int)
    prompt_ask_parser.add_argument(
        "--allow-custom",
        action="store_true",
        help="Allow a custom free-text answer alongside predefined choice options.",
    )
    prompt_ask_parser.add_argument("--await-answer", action="store_true", dest="await_answer")
    prompt_ask_parser.add_argument("--timeout", type=float, default=30.0)
    prompt_ask_parser.add_argument(
        "--response-mode",
        "--mode",
        dest="response_mode",
        default="single_choice",
        choices=["single_choice", "multi_choice", "free_text"],
    )
    prompt_ask_parser.add_argument(
        "--option",
        action=_PromptOptionAction,
        dest="prompt_options",
        default=[],
        help="Choice option as LABEL or LABEL=VALUE (1-5). Required for choice modes; invalid for free_text.",
    )
    prompt_ask_parser.add_argument(
        "--option-json",
        action=_PromptOptionAction,
        dest="prompt_options",
        help='Choice option JSON: {"label":"Label","value":"value","description":"Optional detail"}. '
             'With a card it may also carry group+chip, entry or image (at most one of them); an option '
             'image is {"image": {"path": ..., "alt": ...}} or {"image": {"blob": {...}, "alt": ...}}.',
    )
    question_card_cli.add_arguments(prompt_ask_parser)
    prompt_ask_parser.set_defaults(func=prompt_ask)

    secret_parser = subparsers.add_parser(
        "secret", help="Use a secret entered on a secret card, without seeing it.",
        description="Secrets entered on a secret card are kept in the secret store. `run` gives a command the "
                    "named fields in its environment and hides them in its output; `list` shows names only. "
                    "There is no way to print a value.")
    secret_sub = secret_parser.add_subparsers(dest="secret_command", required=True)
    secret_run_parser = secret_sub.add_parser(
        "run", help="Run a command with fields of a secret in its environment.",
        description="agent-orch secret run NAME --env VAR=FIELD [--env ...] -- COMMAND ... The command gets "
                    "each field in its environment only (not its arguments), no terminal, and its output has "
                    "every value, and its base64 and URL-encoded forms, replaced by [secret]. A command can "
                    "still transform and print a value: this catches accidents only.")
    secret_run_parser.add_argument("name", help="The secret's name, as on its card (cloudflare/api-token).")
    secret_run_parser.add_argument("--env", action="append", metavar="VAR=FIELD", default=[],
                                   help="Put the field FIELD in the environment variable VAR (repeat).")
    secret_run_parser.add_argument("command", nargs=argparse.REMAINDER, help="After --: the command to run.")
    secret_run_parser.set_defaults(func=secret_run_command)
    secret_list_parser = secret_sub.add_parser("list", help="Names, field ids and the time saved; never a value.")
    secret_list_parser.set_defaults(func=secret_list_command)
    secret_show_parser = secret_sub.add_parser(
        "show", help="Ask to see one AWS parameter on the phone with Face ID.")
    secret_show_parser.add_argument("name", metavar="PARAMETER_NAME", help="Full SSM name including the leading slash.")
    secret_show_parser.set_defaults(func=secret_show_command)

    prompt_status_parser = prompt_sub.add_parser("status")
    prompt_status_parser.add_argument("question_id")
    prompt_status_parser.add_argument("--timeout", type=float, default=30.0)
    prompt_status_parser.set_defaults(func=prompt_status)

    prompt_answer_parser = prompt_sub.add_parser("answer")
    prompt_answer_parser.add_argument("question_id")
    prompt_answer_parser.add_argument(
        "--text", help="Free-text answer (free_text questions, or custom text on a choice).")
    prompt_answer_parser.add_argument(
        "--selection", "--select", action="append",
        help="Selected option value (repeat for multi_choice). Combine with --text if desired.")
    prompt_answer_parser.add_argument(
        "--by", help="Compatibility claim only; the daemon derives actor provenance."
    )
    prompt_answer_parser.add_argument(
        "--source-message-id",
        help="Original chat message ID when relaying the operator's chat reply. Required for a question "
             "that guards a start; the daemon verifies it and refuses before changing the card.")
    prompt_answer_parser.add_argument(
        "--plan-revision", help="Exact revision of the plan shown for this answer. No revision is inferred.")
    prompt_answer_parser.add_argument("--timeout", type=float, default=30.0)
    prompt_answer_parser.set_defaults(func=prompt_answer)

    prompt_disposition_parser = prompt_sub.add_parser(
        "disposition", help="Permit or deny one guarded start after a verified prose answer.")
    prompt_disposition_parser.add_argument("question_id")
    prompt_disposition_parser.add_argument("--source-message-id", required=True)
    prompt_disposition_parser.add_argument(
        "--action-sha256", required=True, help="Digest of the bound action, from the guard's readback.")
    prompt_disposition_parser.add_argument("--decision", required=True, choices=["permit", "deny"])
    prompt_disposition_parser.add_argument(
        "--reason", required=True, help="Basis, including how each condition in the reply is met.")
    prompt_disposition_parser.add_argument("--timeout", type=float, default=30.0)
    prompt_disposition_parser.set_defaults(func=prompt_disposition)

    voice_answer_parser = subparsers.add_parser("voice-answer")
    voice_answer_sub = voice_answer_parser.add_subparsers(dest="voice_answer_command", required=True)
    voice_answer_answer_parser = voice_answer_sub.add_parser("answer")
    voice_answer_answer_parser.add_argument("question_id")
    voice_answer_answer_parser.add_argument(
        "--recording-id", required=True, help="The voice take's recording id from its bound turn.")
    voice_answer_answer_parser.add_argument(
        "--plan-revision", help="The bound item's plan_revision, unchanged. No revision is inferred.")
    voice_answer_answer_parser.add_argument(
        "--text", help="Free-text answer (free_text questions, or custom text on a choice).")
    voice_answer_answer_parser.add_argument(
        "--selection", "--select", action="append",
        help="Selected option value (repeat for multi_choice). Combine with --text if desired.")
    voice_answer_answer_parser.add_argument("--timeout", type=float, default=30.0)
    voice_answer_answer_parser.set_defaults(func=voice_answer_answer)

    prompt_cancel_parser = prompt_sub.add_parser("cancel")
    prompt_cancel_parser.add_argument("question_id")
    prompt_cancel_parser.add_argument("--note")
    prompt_cancel_parser.add_argument(
        "--by", help="Compatibility claim only; the daemon derives actor provenance."
    )
    prompt_cancel_parser.add_argument("--timeout", type=float, default=30.0)
    prompt_cancel_parser.set_defaults(func=prompt_cancel)

    prompt_snooze_parser = prompt_sub.add_parser("snooze", allow_abbrev=False)
    prompt_snooze_parser.add_argument("question_id")
    snooze_time = prompt_snooze_parser.add_mutually_exclusive_group(required=True)
    snooze_time.add_argument("--until", action="append", help="Future UTC timestamp")
    snooze_time.add_argument("--clear", action="store_true", help="Bring the question back now")
    prompt_snooze_parser.add_argument("--timeout", type=float, default=30.0)
    prompt_snooze_parser.set_defaults(func=prompt_snooze)

    prompt_list_parser = prompt_sub.add_parser("list")
    prompt_list_parser.add_argument("--from", dest="from_stream_id")
    prompt_list_parser.add_argument("--spec-id", type=_spec_id_arg)
    prompt_list_parser.add_argument("--open", action="store_true")
    prompt_list_parser.add_argument("--limit", type=int)
    prompt_list_parser.add_argument("--timeout", type=float, default=30.0)
    prompt_list_parser.set_defaults(func=prompt_list)

    triage_parser = subparsers.add_parser("triage")
    triage_sub = triage_parser.add_subparsers(dest="triage_command", required=True)
    triage_scan_parser = triage_sub.add_parser("scan-publish")
    triage_scan_parser.add_argument("--memory-root", required=True)
    triage_scan_parser.add_argument("--limit", type=int, default=20)
    triage_scan_parser.add_argument("--dry-run", action="store_true")
    triage_scan_parser.add_argument("--answer-to-stream-id")
    triage_scan_parser.add_argument("--timeout", type=float, default=30.0)
    triage_scan_parser.set_defaults(func=triage_scan_publish)

    triage_apply_parser = triage_sub.add_parser("apply-answer")
    triage_apply_parser.add_argument("--memory-root", required=True)
    triage_apply_parser.add_argument("--spec-id")
    action_group = triage_apply_parser.add_mutually_exclusive_group(required=True)
    action_group.add_argument("--action", choices=["keep", "defer", "deprecate"])
    action_group.add_argument("--merge-target")
    action_group.add_argument("--answer-json")
    triage_apply_parser.add_argument("--decided-by", default="operator")
    triage_apply_parser.add_argument("--reason")
    triage_apply_parser.add_argument("--defer-until")
    triage_apply_parser.set_defaults(
        func=lambda args: triage_apply_answer(
            argparse.Namespace(
                **{
                    **vars(args),
                    "action": f"merge:{args.merge_target}" if args.merge_target else args.action,
                }
            )
        )
    )


    dashboard_parser = subparsers.add_parser("dashboard")
    dashboard_commands = dashboard_parser.add_subparsers(dest="dashboard_command", required=True)
    for command in ("add", "remove"):
        dp = dashboard_commands.add_parser(command)
        dp.add_argument("--id", required=True)
        dp.add_argument("--timeout", type=float, default=30.0)
        if command == "add":
            dp.add_argument("--title", required=True)
            dp.add_argument("--url", required=True)
            dp.add_argument("--order", type=int)
            dp.add_argument("--hidden", action="store_true", default=None)
        dp.set_defaults(func=dashboard)

    visibility = dashboard_commands.add_parser("visibility", help="Read or replace a person's hidden dashboards")
    visibility.add_argument("--person", required=True)
    choice = visibility.add_mutually_exclusive_group()
    choice.add_argument("--hide", nargs="+", metavar="ID", help="Replace all hidden IDs, including design if needed")
    choice.add_argument("--all", action="store_true", help="Show all eligible dashboards")
    visibility.add_argument("--timeout", type=float, default=30.0)
    visibility.set_defaults(func=dashboard)

    transfer_owner = dashboard_commands.add_parser("transfer-owner")
    transfer_owner.add_argument("--to-stream", required=True)
    transfer_owner.add_argument("--target-generation", required=True)
    transfer_owner.add_argument("--expected-owner", required=True)
    transfer_owner.add_argument("--reason", required=True)
    transfer_owner.add_argument("--timeout", type=float, default=30.0)
    transfer_owner.set_defaults(func=dashboard)

    asset_parser = subparsers.add_parser("asset")
    asset_parser.add_argument("asset_command", nargs="?", choices=["publish", "list", "get", "comments", "review", "health"], default="publish")
    asset_parser.add_argument("asset_id_arg", nargs="?")
    asset_parser.add_argument("asset_extra_args", nargs="*")
    asset_parser.add_argument("--title")
    asset_parser.add_argument(
        "--type",
        dest="content_type",
        metavar="{report,dashboard-catalog}",
        help="report (structured report JSON) or dashboard-catalog (dashboard catalog JSON)",
    )
    asset_parser.add_argument("--content-file")
    asset_parser.add_argument("--tag", action="append", dest="tags", default=[])
    asset_parser.add_argument("--session")
    asset_parser.add_argument("--spec-id", type=_spec_id_arg)
    asset_parser.add_argument("--asset-id")
    asset_parser.add_argument("--thread-id", type=_thread_id_arg, help="Source thread ID. The desk uses its protected home after cutoff.")
    asset_parser.add_argument("--unresolved", action="store_true")
    asset_parser.add_argument("--expected-revision", type=int,
                              help="Report revision a comment reply or resolution answers. The front desk must pass it "
                                   "for another seat's report.")
    asset_parser.add_argument("--note")
    asset_parser.add_argument("--text")
    asset_parser.add_argument("--json", action="store_true")
    asset_parser.add_argument("--timeout", type=float, default=30.0)
    asset_parser.set_defaults(func=asset)

    title_parser = subparsers.add_parser(
        "title", description="name this chat by its goal: two or three words, five at most")
    title_parser.add_argument("text", nargs="+")
    title_parser.add_argument("--timeout", type=float, default=30.0)
    title_parser.set_defaults(func=title)

    status_parser = subparsers.add_parser(
        "status",
        description=(
            "set/update this session's status card (goal, plan steps, latest update, "
            "handoff-planned flag); partial updates allowed"
        ),
    )
    status_parser.add_argument("--goal", default=None, help="the complete goal, 1-2 sentences (<=500 chars)")
    status_parser.add_argument(
        "--plan",
        action="append",
        default=None,
        help="one plan step per flag; providing --plan replaces the whole plan (<=20 steps)",
    )
    status_parser.add_argument(
        "--step-done",
        dest="step_done",
        type=_step_done_arg,
        action="append",
        default=None,
        help="mark 1-based plan step N done; repeat the flag or pass a comma-list",
    )
    status_parser.add_argument("--update", default=None, help="one-line latest update (<=300 chars)")
    status_parser.add_argument("--eta", default=None, help="future ISO-8601 timestamp, positive duration (m/h/d), or none to clear")
    status_parser.add_argument(
        "--handoff-planned",
        dest="handoff_planned",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="set/clear the handoff-planned flag",
    )
    status_parser.add_argument("--timeout", type=float, default=30.0)
    status_parser.set_defaults(func=status)

    close_parser = subparsers.add_parser("close")
    close_parser.add_argument("--reason", default="manual")
    close_parser.add_argument("--request-id", help="Replay the original complete close invocation; requires --expected-generation.")
    close_parser.add_argument(
        "--expected-generation",
        help="Refuse if the target's current session generation differs from this value.",
    )
    close_parser.add_argument(
        "--operator-confirm",
        dest="operator_confirm",
        action="store_true",
        help="Mark this close as operator-authorized (required for operator-shape session names).",
    )
    close_mode = close_parser.add_mutually_exclusive_group()
    close_mode.add_argument(
        "--force",
        action="store_true",
        help="Override the daemon working-session close guard.",
    )
    close_mode.add_argument(
        "--defer-if-working",
        action="store_true",
        help="Defer while the target is working. The daemon remembers and retries a verified self-close.",
    )
    close_parser.add_argument(
        "--from-stream-id",
        dest="from_stream_id",
        default=None,
        help="Override the caller's stream_id used by the daemon's identity check (defaults to local leader).",
    )
    close_parser.add_argument("--caller-stream-id")
    close_parser.add_argument("--progeny", help="Successor stream id that should receive future messages for this stream.")
    close_parser.add_argument("--disposition-waived", dest="disposition_waived_reason", help="Waive in_progress spec disposition gate with a required reason.")
    close_parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Seconds to wait for the chat_streamd close response (direct connection).",
    )
    close_parser.add_argument("stream_id")
    close_parser.set_defaults(func=close)

    drain_sessions_parser = subparsers.add_parser(
        "drain-sessions",
        description="operator-confirmed close of exact stale session-store rows",
    )
    drain_sessions_parser.add_argument(
        "--operator-confirm",
        dest="operator_confirm",
        action="store_true",
        help="Required confirmation for explicit session-store row drain.",
    )
    drain_sessions_parser.add_argument("--timeout", type=float, default=30.0)
    drain_sessions_parser.add_argument("stream_ids", nargs="+", help="exact host:session_name key to close")
    drain_sessions_parser.set_defaults(func=drain_sessions)

    restart_windows_parser = subparsers.add_parser(
        "restart-windows", help="list live spawn freezes, holds and screen leases; exit 3 when any is live")
    restart_windows_parser.add_argument("--json", action="store_true")
    restart_windows_parser.add_argument("--timeout", type=float, default=10.0)
    restart_windows_parser.add_argument(
        "--record-override", action="store_true",
        help="release use: raise the restart_overrode_windows fact (local-admin proof on the daemon host)")
    restart_windows_parser.add_argument("--target")
    restart_windows_parser.add_argument("--preflight")
    restart_windows_parser.add_argument("--reason")
    restart_windows_parser.set_defaults(func=restart_windows)
    reconcile_parser = subparsers.add_parser("reconcile")
    reconcile_sub = reconcile_parser.add_subparsers(dest="reconcile_command", required=True)
    reconcile_status_parser = reconcile_sub.add_parser("status")
    reconcile_status_parser.add_argument("--host")
    reconcile_status_parser.add_argument("--json", action="store_true")
    reconcile_status_parser.add_argument("--timeout", type=float, default=30.0)
    reconcile_status_parser.set_defaults(func=reconcile_status)
    for family in ("consent", "consent-key"):
        group = subparsers.add_parser(family)
        commands = group.add_subparsers(dest="consent_command", required=True)
        names = ("request", "status", "cancel", "deny") if family == "consent" else ("offer", "devices", "list", "status", "cancel", "revoke")
        for name in names:
            command = commands.add_parser(name)
            command.add_argument("--timeout", type=float, default=30.0)
            command.set_defaults(func=consent_command, consent_family=family)
            if family == "consent" and name == "request":
                command.add_argument("action", choices=("designate", "revoke"))
                command.add_argument("--target")
                command.add_argument("--target-generation")
                command.add_argument("--expected-revision", type=int)
                command.add_argument("--reason", required=True)
            elif family == "consent":
                command.add_argument("request_id")
            elif name == 'offer':
                command.add_argument('--credential', required=True)
                command.add_argument('--request-id')
            elif name in {'cancel','status'}:
                command.add_argument('offer_id')
            elif name == "revoke":
                command.add_argument("fingerprint")
    lifecycle_parser = subparsers.add_parser(
        "lifecycle",
        description="inspect fleet lifecycle authority (the current front-desk binding, or the designated grant)",
    )
    lifecycle_sub = lifecycle_parser.add_subparsers(dest="lifecycle_command", required=True)
    lifecycle_inspect = lifecycle_sub.add_parser("inspect", help="effective holder and policy, raw grant, recent audit, optional target readback")
    lifecycle_inspect.add_argument("--target", help="stream id to read back generation and eligibility")
    lifecycle_transfer = lifecycle_sub.add_parser("transfer", help="disabled (authority_transfer_disabled): authority follows the front-desk binding; use operator designate or revoke")
    lifecycle_transfer.add_argument("target", help="recipient stream id (existing open lead or protected assistant)")
    lifecycle_transfer.add_argument("--reason", required=True)
    lifecycle_transfer.add_argument("--target-generation", help="exact recipient generation (default: fresh readback)")
    lifecycle_transfer.add_argument("--expected-revision", type=int, help="grant revision (default: fresh readback)")
    lifecycle_transfer.add_argument("--request-id", help="idempotency key; reuse it to retry the same transfer")
    lifecycle_revoke = lifecycle_sub.add_parser("revoke", help="loopback emergency reduction of authority")
    lifecycle_revoke.add_argument("--emergency", action="store_true", required=True)
    lifecycle_revoke.add_argument("--reason", required=True)
    lifecycle_revoke.add_argument("--retire-fd-generation", action="store_true")
    lifecycle_revoke.add_argument("--target")
    lifecycle_revoke.add_argument("--generation")
    lifecycle_revoke.add_argument("--expected-revision", type=int)
    lifecycle_revoke.add_argument("--request-id")
    lifecycle_revoke.add_argument("--composite-stream-id")
    for sub in (lifecycle_inspect, lifecycle_transfer, lifecycle_revoke):
        sub.add_argument("--from-stream-id", dest="from_stream_id", default=None)
        sub.add_argument("--timeout", type=float, default=30.0)
        sub.set_defaults(func=lifecycle)
    reparent_parser = subparsers.add_parser(
        "reparent",
        description="move an open seat to an open parent in the same daemon; a verified lifecycle manager may move a non-child across hosts",
    )
    reparent_parser.add_argument("stream_id", help="worker stream id to re-parent")
    reparent_parser.add_argument(
        "--to",
        dest="new_parent",
        required=True,
        help="new parent stream id the worker becomes a direct child of",
    )
    reparent_parser.add_argument(
        "--from-stream-id",
        dest="from_stream_id",
        default=None,
        help="caller's own stream id (token-verified by the daemon; defaults to the current seat). Never name the old parent unless you hold its token.",
    )
    reparent_parser.add_argument(
        "--caller-stream-id",
        default=None,
        help="caller stream id recorded as the audit actor (defaults to --from-stream-id).",
    )
    reparent_parser.add_argument("--reason", default="reparent")
    reparent_parser.add_argument("--expected-generation", required=True,
                                 help="target seat generation from inspect; refuse if it changed")
    reparent_parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Seconds to wait for the chat_streamd reparent response (direct connection).",
    )
    reparent_parser.set_defaults(func=reparent)

    await_parser = subparsers.add_parser("await")
    await_parser.add_argument("--read-outbox", action="store_true", help="Deprecated no-op; await uses chat_streamd await_report.")
    await_parser.add_argument("--include-details", action="store_true")
    await_parser.add_argument("--include-extras", action="store_true")
    # default None → resolved in parse_args to a mode-aware default (30s for
    # msg_id mode, larger for stream mode). An explicit value always wins.
    await_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Seconds to wait. Defaults to 30s with --msg-id; larger in stream mode (no --msg-id) for long fire-and-forget workers.",
    )
    await_parser.add_argument("--from", dest="from_stream_id")
    await_parser.add_argument(
        "--msg-id",
        dest="flag_msg_id",
        type=int,
        help="Optional. Omit (stream mode) to resolve on the stream's terminal report for any msg_id or on close; give it to await a specific inbox msg_id.",
    )
    await_parser.add_argument("legacy_stream_id", nargs="?")
    await_parser.add_argument("legacy_msg_id", nargs="?", type=int)
    await_parser.set_defaults(func=await_command)

    report_parser = subparsers.add_parser("report")
    result_group = report_parser.add_mutually_exclusive_group()
    result_group.add_argument("--result")
    result_group.add_argument(
        "--result-file",
        help="legacy file-backed input; QA verdict/target flags compose inline, other file uploads remain unsupported in v2",
    )
    report_parser.add_argument(
        "--msg-id",
        type=int,
        default=None,
        help="Inbox msg_id this report answers. Required for QA reports, including with --terminate; other reports may omit it only with --terminate (defaults to 0). Use 0 explicitly for a proactive report.",
    )
    report_parser.add_argument("--status", choices=["done", "progress", "error", "aborted"], required=True)
    report_parser.add_argument("--reason")
    report_parser.add_argument("--report-id")
    report_parser.add_argument("--completion-kind", choices=["implementation_ready", "tracked", "seat_only"])
    report_parser.add_argument("--qa-verdict", choices=["accept", "reject"])
    report_parser.add_argument("--target-sha", help="Full 40-hex reviewed candidate SHA; with QA review flags, copied exactly to extras.qa_review.candidate_identity")
    report_parser.add_argument("--qa-candidate-identity", help="Typed QA candidate SHA or 64-hex digest. Defaults to --target-sha.")
    report_parser.add_argument("--qa-reviewed-scope", help="Reviewer-supplied nonempty acceptance scope; requires --target-sha and --qa-gate-evidence-digest")
    report_parser.add_argument("--qa-gate-evidence-digest", help="Reviewer-supplied lowercase 64-hex SHA-256 of gate/review evidence; requires --target-sha and --qa-reviewed-scope")
    report_parser.add_argument("--qa-commission-msg-id", type=int, help="Exact typed QA commission message id (0 for spawn, the send id for repair); requires all QA review evidence flags")
    report_parser.add_argument("--qa-attestation-stream-id")
    report_parser.add_argument("--qa-attestation-report-id")
    report_parser.add_argument("--from-stream-id", dest="from_stream_id")
    report_parser.add_argument("--timeout", type=float, default=30.0)
    report_parser.add_argument("--terminate", action="store_true")
    report_parser.add_argument("--discharges", action="append", default=[])
    report_parser.add_argument("--disposition-waived", dest="disposition_waived_reason", help="Waive in_progress spec disposition gate for the terminate close with a required reason.")
    report_parser.add_argument("--debug", action="store_true")
    report_parser.set_defaults(func=report)

    grant_self_token_parser = subparsers.add_parser(
        "grant-self-token",
        help="Bootstrap-once mint an AGENT_ORCH_STREAM_TOKEN for this session. "
             "Prints the plaintext to stdout; pipe to `export` via $(...). "
             "Refused if this session already has a token (one-time).",
    )
    grant_self_token_parser.add_argument(
        "--stream",
        dest="stream_id",
        default=None,
        help="Stream id to grant (defaults to $AGENT_ORCH_STREAM_ID / $PENTACLE_STREAM_ID).",
    )
    grant_self_token_parser.add_argument("--timeout", type=float, default=30.0)
    grant_self_token_parser.set_defaults(func=grant_self_token)

    await_spawn_parser = subparsers.add_parser("await-spawn")
    await_spawn_key = await_spawn_parser.add_mutually_exclusive_group(required=True)
    await_spawn_key.add_argument("--request-id")
    await_spawn_key.add_argument("--stream-id")
    await_spawn_parser.add_argument("--timeout", type=float, default=30.0)
    await_spawn_parser.set_defaults(func=await_spawn)

    list_parser = subparsers.add_parser("list")
    list_parser.add_argument("--include-children", action="store_true", help="Deprecated no-op; direct snapshots include subagents.")
    list_parser.add_argument("--timeout", type=float, default=None)
    list_parser.set_defaults(func=list_sessions)

    models_parser = subparsers.add_parser(
        "models",
        aliases=["profiles"],
        help="show the daemon's current model/profile catalog",
    )
    models_parser.add_argument("--timeout", type=float, default=30.0)
    models_parser.set_defaults(func=models)

    visibility_parser = subparsers.add_parser("visibility")
    visibility_sub = visibility_parser.add_subparsers(dest="visibility_command", required=True)
    visibility_set_parser = visibility_sub.add_parser("set")
    visibility_set_parser.add_argument("stream_id")
    visibility_set_parser.add_argument("value", choices=["default", "nested", "hidden"])
    visibility_set_parser.add_argument("--timeout", type=float, default=30.0)
    visibility_set_parser.set_defaults(func=visibility_set)

    spec_parser = subparsers.add_parser("spec")
    spec_sub = spec_parser.add_subparsers(dest="spec_command", required=True)
    for _spec_cmd in ("attach", "detach", "assign", "unassign"):
        spec_cmd_parser = spec_sub.add_parser(
            _spec_cmd,
            help={"assign": "set the seat's one work assignment (attaches the spec when absent)",
                  "unassign": "clear the seat's work assignment; authority tags are kept"}.get(_spec_cmd))
        spec_cmd_parser.add_argument("stream_id")
        if _spec_cmd != "unassign":
            spec_cmd_parser.add_argument("spec_id", type=_spec_id_arg)
        spec_cmd_parser.add_argument("--from-stream-id")
        spec_cmd_parser.add_argument("--timeout", type=float, default=30.0)
        spec_cmd_parser.set_defaults(func=spec_update)

    inspect_parser = subparsers.add_parser("inspect")
    inspect_parser.add_argument("stream_id")
    inspect_parser.add_argument("--msg-id", type=int)
    inspect_parser.add_argument("--event-tail", type=int)
    inspect_parser.add_argument("--usage-provenance", action="store_true", help="include the usage provenance summary")
    inspect_text = inspect_parser.add_mutually_exclusive_group()
    inspect_text.add_argument("--full", action="store_true", help="print event text without truncation")
    inspect_text.add_argument("--max-text", type=_positive_int_arg, help="maximum event-text characters to print")
    inspect_parser.add_argument("--json", action="store_true")
    inspect_parser.add_argument("--timeout", type=float, default=30.0)
    inspect_parser.set_defaults(func=inspect)

    usage_parser = subparsers.add_parser(
        "usage",
        description="read one host's current Claude/Codex account-period usage (/usage limits) once; "
                    "`agent-orch usage rollup --help` for the per-spec/project rollup and calibration",
    )
    usage_parser.add_argument("--host", help="host name from machines.json")
    usage_parser.add_argument(
        "--account", type=_usage_account_selector,
        help="read the immutable account registry and coherent pool observations",
    )
    usage_parser.add_argument(
        "--unplaced", action="store_true",
        help="list refused/unplaced satellite usage and held-span losses from the daemon DB "
             "(run on the daemon host; never counted)",
    )
    usage_parser.add_argument("--data-dir", default="~/.local/share/pentacle-stream", help=argparse.SUPPRESS)
    usage_parser.add_argument("--json", action="store_true")
    usage_parser.add_argument(
        "--max-age-seconds", type=int, default=None,
        help="maximum reading age in seconds; older readings report 'stale' (default env PENTACLE_USAGE_MAX_AGE_SECONDS or 900)",
    )
    usage_parser.set_defaults(func=usage)

    ledger_parser = subparsers.add_parser("ledger", description="read durable coordination ledger records")
    ledger_sub = ledger_parser.add_subparsers(dest="ledger_command", required=True)
    ledger_get_parser = ledger_sub.add_parser("get", help="retrieve a tell by id with full text and delivery metadata")
    ledger_get_parser.add_argument("tell_id")
    ledger_get_parser.add_argument("--timeout", type=float, default=30.0)
    ledger_get_parser.set_defaults(func=ledger_get)

    audit_parser = subparsers.add_parser(
        "audit", description="read-only views over already-delivered daemon records",
    )
    audit_sub = audit_parser.add_subparsers(dest="audit_command", required=True)
    audit_inbound_parser = audit_sub.add_parser(
        "inbound", help="list delivered tell frames addressed to a stream",
    )
    audit_inbound_parser.add_argument(
        "stream_id", nargs="?", help="recipient stream (defaults to this seat)",
    )
    audit_inbound_parser.add_argument("--limit", type=_positive_int_arg, default=50)
    audit_inbound_parser.add_argument("--json", action="store_true")
    audit_inbound_parser.add_argument("--timeout", type=float, default=30.0)
    audit_inbound_parser.set_defaults(func=inbound_audit)

    # Stub subparser so `agent-orch ssh` shows in `agent-orch --help`. The real
    # dispatch is the pre-argparse sys.argv intercept in main(); argparse never
    # actually runs this parser, so leading ssh flags (-i, -v, -h, -p, -J, --)
    # pass through to ssh untouched. add_help=False so a future code path can't
    # accidentally intercept `-h` here either.
    ssh_parser = subparsers.add_parser(
        "ssh",
        add_help=False,
        help="Passthrough to ssh(1) with SendEnv=PENTACLE_STREAM_ID AGENT_ORCH_STREAM_ID injected.",
        epilog=(
            "This is a passthrough to ssh(1). All arguments after `ssh` are forwarded "
            "verbatim. Run `ssh -h` for ssh's own flags."
        ),
    )
    ssh_parser.set_defaults(func=lambda _args: ssh_passthrough([]))

    return parser


def _service_credential_error(exc: ServiceCredentialUnavailable) -> int:
    print(f"agent-orch: {exc}", file=sys.stderr)
    return 2


def _invoke_command(args: argparse.Namespace) -> int:
    identity = resolve_outbound_identity(getattr(args, "from_stream_id", None))
    if identity.kind not in {"service", "ambiguous"}:
        return args.func(args)
    # Service failures have one diagnostic even when a builder printed a
    # request key or a warning before reaching the boundary. Other outcomes
    # retain those existing messages and exit behavior.
    import contextlib
    import io
    stdout, stderr = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = args.func(args)
    except ServiceCredentialUnavailable:
        raise
    except BaseException:
        sys.stdout.write(stdout.getvalue())
        sys.stderr.write(stderr.getvalue())
        raise
    sys.stdout.write(stdout.getvalue())
    sys.stderr.write(stderr.getvalue())
    return result


def main(argv: list[str] | None = None) -> int:
    # Pre-argparse intercept: `agent-orch ssh ...` is a true ssh(1) passthrough.
    # argparse.REMAINDER does NOT work here -- it stops capturing on leading
    # flag-like tokens (-i, -v, -h, -p, -J), so we slice argv ourselves before
    # any argparse logic runs.
    effective_argv = sys.argv[1:] if argv is None else argv
    if list(effective_argv[:2]) == ["work", "edit-check"]:
        from .work_report_cli import edit_check_main
        return edit_check_main(effective_argv[2:])
    if list(effective_argv[:2]) == ["work", "wait-check"]:
        from .work_report_cli import wait_check_main
        return wait_check_main(effective_argv[2:])
    if list(effective_argv[:2]) == ["work", "lane-state"]:
        from .work_report_cli import lane_state_main
        return lane_state_main(effective_argv[2:])
    if list(effective_argv[:2]) == ["work", "certification"]:
        from .work_report_cli import certification_main
        return certification_main(effective_argv[2:])
    if list(effective_argv[:2]) == ["report", "get"]:
        from .work_report_cli import main as report_get_main
        return report_get_main(effective_argv[2:])
    if effective_argv and effective_argv[0] == "ssh":
        return ssh_passthrough(list(effective_argv[1:]))
    # `agent-orch usage rollup ...` is likewise sliced before argparse so the
    # tool's own flags (--spec, --json, --help) pass through untouched.
    if len(effective_argv) >= 2 and effective_argv[0] == "usage" and effective_argv[1] == "rollup":
        return usage_rollup_passthrough(list(effective_argv[2:]))
    if list(effective_argv[:2]) == ["usage", "scorecard"]:
        return usage_scorecard_passthrough(list(effective_argv[2:]))
    # `agent-orch spawn <subcommand>` is surfaced UX for the
    # sibling verbs (a flat `spawn` parser cannot
    # host subcommands). Rewrite only the exact two-token prefix; `spawn --help`
    # and normal spawns are untouched.
    if len(effective_argv) >= 2 and effective_argv[0] == "spawn" and effective_argv[1] in ("cancel", "status", "capacity", "freeze", "unfreeze"):
        rewritten = [f"spawn-{effective_argv[1]}", *effective_argv[2:]]
        parser = build_parser()
        args = parser.parse_args(rewritten)
        try:
            return _invoke_command(args)
        except ServiceCredentialUnavailable as exc:
            return _service_credential_error(exc)
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            return 1
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _invoke_command(args)
    except ServiceCredentialUnavailable as exc:
        return _service_credential_error(exc)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
