"""comms.py - send/tell, questions (prompt), notifications/updates.

Contract (v2_design.md module table):
  owns: send/tell, questions (`prompt`), notifications/updates.

Binding requirements:
  - **Handoff-aware tell routing (operator-named must-keep).** A tell/send
    addressed to a dead or handed-off stream follows the handoff lineage
    (`resolve_route_target`-style, bounded depth) to the live successor.
    Carries a pinned regression.
  - `child_report_ready` is a top-level WS push type AND a lineage-routed pane
    tell - see `_artifacts/phase_c_entry_gates.md`. Both paths are required;
    keeping `chat.event` does not cover it.
  - B11: notifications carry TTLs; exactly one gated push emitter (the
    phone-spam SEV class); questions are single durable rows.
  - Retry simplifies to receipt-or-explicit-failure. v1's reply-type
    vocabulary is preserved for the verbs v2 keeps (`send.result`, ...) -
    mobile enumerates them by name. Two v1 uncertainty replies are gone by
    ruling: `close.degraded` (recovered to `close.ok` or an honest
    `close.failed`) and `send.indeterminate` (v2 never emits it).
  - No standing nexus awareness-delivery loop (design L10; the Phase C entry
    gate found zero programmatic consumers). `nexus.context` stays as a pull.

Notification-expiry loop rules: cadence configurable; per-pass cap on rows
expired; backoff on failure; kill switch `--disable-notification-expiry`.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar

import qa_dispatch

import asyncio
from contextlib import nullcontext
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from claude_jsonl_norm import strip_peer_delivery_envelope
from send_metadata import (message_reference, normalize_send_meta, summary_request_block,
                           voice_context_dispatch_block)
from send_timing import SendAttempt, request_timing, send_counter
from boot_ready import (
    CODEX_RESET_BLOCKED,
    DRAFT_PREDICATES,
    SUBMIT_PREDICATES,
    claude_command_exactly_in_active_draft,
    claude_composer_empty,
    claude_prompt_ready,
    codex_prompt_newly_queued,
    codex_reset_interstitial_visible,
    codex_tui_session_visible,
    prompt_in_native_queue,
    submission_proven_after,
)
from ingest import report_broadcast_failure
from mirror import _extract_live_state
from outbound_notices import ensure_notice_marker, notice_needle
from receipt_proof import STALE_RECIPIENT, SWEPT_REASON
from sessions import VerbError, input_begins
from tmux_transport import (
    HELD_INPUT, never_typed,
    DOCUMENT_STAGE_TIMEOUT_CEILING_S, RECEIPT_TIMEOUT_S, RECIPIENT, Recipient, _input_target, assert_injectable, press_escape, receipt_needle, sanitize_injectable,
)
from submission_events import (
    COMMITTED_PENDING_PROOF,
    DurableUserEventProof,
    EventProof,
    EventWatermark,
    PROOF_FAST_WAIT_S,
    proof_tail,
    RULING_NOT_PENDING,
    submission_text_matches,
    system_submission_matches,
)
from v2_runtime import iso_now

log = logging.getLogger("chat_streamd_v2.comms")

ROUTE_MAX_DEPTH = 8

from chat_attachment_types import ATTACHMENT_MAX_BYTES
import store_attachments as operator_documents
from design_links import is_design, require_catalog_link_shape, require_link_content, require_link_png_bytes
ATTACHMENT_ROOT = Path.home() / ".local/share/pentacle-stream/attachments"
SUPPORTED_ATTACHMENT_MIME = {"image/jpeg": "jpg", "image/png": "png"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_NOTICE_TOKEN_RE = re.compile(r"\[pentacle-notice:[^\]\s]+\]")


def is_codex_usage_command(value: object) -> bool:
    """Recognize the quota-reset slash command without retaining its body."""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    first_line = stripped.splitlines()[0].strip() if stripped else ""
    return bool(first_line) and first_line.split(maxsplit=1)[0].casefold() == "/usage"


CODEX_INITIAL_PROMPT_PENDING = "initial_prompt_pending"
_POOL_INPUT_MESSAGE = ContextVar("pool_input_message",default=None)
# A one-entry list [(target, row)], the row read once while that target's lifecycle and pane locks are both
# held; the account input guard reuses it instead of reading the row again.
_LOCKED_ROW = ContextVar("locked_row",default=None)
# Server-set route marker; recovery eligibility also needs its minted decision.
_INGRESS_ROUTE = "_account_ingress_route"
# These tells validate their destination inside the before-paste callback.
_TARGET_CHECKED_TELLS = ("_assistant_authority_request_generation", "_guidelines_token",
                         "_notification_answer_generation")


def _verified_operator_provenance(msg: dict[str, Any]) -> bool:
    """Use only the server-bound operator bit for provider reset actions.

    A wire ``operator``/``trusted`` claim is intentionally ignored.  The v2
    server attaches ``_auth_context`` after filtering wire fields; if a caller
    cannot present that distinguishable connection-bound provenance, the
    action fails closed as agent-originated.
    """
    auth = msg.get("_auth_context")
    return isinstance(auth, dict) and auth.get("operator_authenticated") is True


#: How long the post-paste submission probe watches the pane for evidence that
#: the message left the draft.
SUBMISSION_EVIDENCE_TIMEOUT_S = 4.0
SUBMISSION_EVIDENCE_POLL_S = 0.25
#: S2 PR 2: target time from send or tell start to transcript proof.
TRANSCRIPT_PROOF_BOUND_S = 0.8
#: A slow claim still gets this much time for proof after the paste's Enter.
TRANSCRIPT_PROOF_POST_ENTER_FLOOR_S = 0.5
#: Recency horizon for collapsing a logical send's retries into one delivery.
#: Sized to the desktop client's own optimistic-reconcile horizon
#: (OPTIMISTIC_RECONCILE_WINDOW_MS = 60_000 in the packaged renderer): the span
#: within which the client treats an optimistic send as the same in-flight
#: delivery to reconcile against one server echo. Rotated-request_id retries and
#: prompt reconnect replays of ONE logical send fall inside it; beyond it the
#: client has settled the send, so a later identical-text message — including one
#: after a client restart that reset its optimistic counter to _1 — is a NEW
#: logical send and is delivered. The old client sends no client-generation token
#: on the wire (only stream/text/request_id/optimistic_id; actor is the stable
#: operator principal), so this recency bound is the only available discriminator
#: between a retry and a post-restart identical send.
SEND_DEDUPE_WINDOW_S = 60.0


def watermark_fields(watermark: EventWatermark) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "proof_watermark": watermark.daemon_seq,
        "proof_watermark_state": watermark.state,
    }
    if watermark.reason:
        fields["proof_watermark_reason"] = watermark.reason
    return fields


def payload_digest(target: str, body: str) -> str:
    """What a `tell_id` is allowed to stand for: one body, delivered to one
    stream. The target is the RESOLVED final stream, not the address the caller
    typed, so a lineage change makes the digest differ (QA #13)."""
    return hashlib.sha256(f"{target}\x00{body}".encode()).hexdigest()


def _normalize_pane(text: str) -> str:
    cleaned = _ANSI_RE.sub("", text or "").replace("\r", "").replace("\u00a0", " ")
    return "\n".join(line.rstrip() for line in cleaned.split("\n")).strip()


def _same_submission_prompt(sent_text: str, echo_text: str) -> bool:
    """The pinned semantic matcher used only for immediate pane evidence."""
    sent_value = _normalize_pane(sent_text.replace("\r", "\n")).strip()
    echo_value = _normalize_pane(echo_text.replace("\r", "\n")).strip()
    if not sent_value or not echo_value:
        return False
    if sent_value == echo_value:
        return True
    return re.sub(r"\s+", " ", sent_value).strip() == re.sub(r"\s+", " ", echo_value).strip()


# Stamping this envelope is the only signal that makes both provider normalizers
# classify a peer delivery as kind:TELL (claude_jsonl_norm._PEER_TELL_RE, imported
# by the Codex normalizer), so the transcript renders it as a peer/agent row. The
# matching strip helper (strip_peer_delivery_envelope) lives with the normalizer.
def _peer_delivery_envelope(from_stream_id: str, anchor: str, anchor_id: str, payload: str) -> str:
    from message_envelopes import build_message_envelope
    return build_message_envelope("peer_delivery", from_stream_id=from_stream_id, anchor=anchor,
                                  anchor_id=anchor_id, payload=payload)


class AttachmentValidationError(ValueError):
    pass


class AttachmentFetchError(RuntimeError):
    pass


class _RestageNotice(Exception):
    """The attachment was refused before reservation. Stage only the original notice."""


class AttachmentStageError(RuntimeError):
    pass


def _attachment_ext(mime: object) -> str:
    try:
        return SUPPORTED_ATTACHMENT_MIME[str(mime)]
    except KeyError:
        raise AttachmentValidationError(f"unsupported mime: {mime!r}") from None


def _attachment_sha(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value.lower()))


def _optional_attachment_int(item: dict, field: str, index: int, *, max_value: int | None = None) -> int | None:
    raw = item.get(field)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AttachmentValidationError(f"attachments[{index}] {field} must be an integer")
    if raw < 0:
        raise AttachmentValidationError(f"attachments[{index}] {field} must be non-negative")
    if max_value is not None and raw > max_value:
        raise AttachmentValidationError(f"attachments[{index}] {field} exceeds max {max_value}")
    return raw


def validate_send_attachments(value: object, *, max_bytes: int = ATTACHMENT_MAX_BYTES) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise AttachmentValidationError("attachments must be a non-empty list")
    if len(value) > 5:
        raise AttachmentValidationError("at most 5 attachments per send")
    normalized: list[dict] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise AttachmentValidationError(f"attachments[{index}] must be an object")
        key = item.get("key")
        if not _attachment_sha(key):
            raise AttachmentValidationError(f"attachments[{index}] key must be a 64-hex sha256 blob ref")
        key = str(key).lower()
        mime = item.get("mime")
        _attachment_ext(mime)
        supplied_sha = item.get("sha256")
        if supplied_sha is not None:
            if not _attachment_sha(supplied_sha) or str(supplied_sha).lower() != key:
                raise AttachmentValidationError(f"attachments[{index}] sha256 must match key")
        entry: dict[str, Any] = {"key": key, "mime": mime}
        for field in ("width", "height"):
            number = _optional_attachment_int(item, field, index)
            if number is not None:
                entry[field] = number
        declared = _optional_attachment_int(item, "bytes", index, max_value=max_bytes)
        if declared is not None:
            entry["bytes"] = declared
        if supplied_sha is not None:
            entry["sha256"] = key
        normalized.append(entry)
    return normalized


def build_attachment_inject_text(paths: list[str], caption: str, *, exact: bool = False, documents: bool = False) -> str:
    if not paths:
        raise AttachmentValidationError("at least one attachment path is required")
    # Native echoes can compose Unicode; keep their receipt wire identical.
    # The original operator caption remains in SendPlan.display_text.
    if not exact:
        caption = unicodedata.normalize("NFC", (caption or "").strip())
    return operator_documents.build_sentence(paths, caption, documents=documents)


class _AttachmentMaterializer:
    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self.root = Path(root or ATTACHMENT_ROOT).expanduser()
        self.max_bytes = ATTACHMENT_MAX_BYTES

    @staticmethod
    def _write_local(root: Path, sha: str, ext: str, data: bytes, name: str | None = None) -> Path:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = root / f"{sha}.{ext}"
        if name is not None:
            # A document keeps its short name under a per-hash folder, so the
            # same bytes under two names are two paths.
            (root / sha).mkdir(mode=0o700, exist_ok=True)
            target = root / sha / name
        if target.exists():
            try:
                if target.stat().st_size == len(data) and hashlib.sha256(target.read_bytes()).hexdigest() == sha:
                    os.chmod(target, 0o600)
                    return target
            except OSError:
                pass
        temporary = root / f".{sha}.{uuid.uuid4().hex}.partial"
        try:
            with temporary.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            os.chmod(target, 0o600)
        except OSError:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise
        return target

    async def _remote_path(self, hosts: Any, host: str, sha: str, ext: str, name: str | None = None) -> str:
        runner = getattr(hosts, "run_command", None)
        if not callable(runner):
            raise AttachmentStageError("remote attachment transport is unavailable")
        script = (
            "from pathlib import Path; "
            "p=Path.home()/'.cache/pentacle-stream/attachments'; "
            "p.mkdir(mode=0o700, parents=True, exist_ok=True); print(p)"
        )
        rc, output = await runner(host, "python3", "-c", script)
        if rc != 0:
            raise AttachmentStageError(output.strip() or "remote attachment directory creation failed")
        remote_dir = str(output or "").strip().splitlines()[-1] if str(output or "").strip() else ""
        if not remote_dir.startswith("/"):
            raise AttachmentStageError("remote attachment directory is not absolute")
        # stage_text creates a document's per-hash folder with mode 0700.
        return f"{remote_dir}/{sha}/{name}" if name is not None else f"{remote_dir}/{sha}.{ext}"

    async def materialize(
        self, attachments: list[dict], blob_store: Any, *, host: str, tmux: Any, hosts: Any,
    ) -> list[str]:
        paths: list[str] = []
        for attachment, name in zip(attachments, operator_documents.staged_names(attachments)):
            sha = str(attachment["key"]).lower()
            document = operator_documents.is_document(attachment)
            ext = name.rsplit(".", 1)[-1] if document else _attachment_ext(attachment["mime"])
            try:
                if blob_store is None or not callable(getattr(blob_store, "read_verified", None)):
                    raise ValueError("blob reader is unavailable")
                data = await blob_store.read_verified(sha, max_bytes=self.max_bytes)
                if len(data) > self.max_bytes:
                    raise ValueError("attachment exceeds byte limit")
            except Exception as exc:  # noqa: BLE001 - one typed send failure
                raise AttachmentFetchError(f"failed to materialize attachment {sha}") from exc
            if hosts is None or hosts.is_local(host):
                try:
                    local = await asyncio.to_thread(self._write_local, self.root, sha, ext, data, name)
                except Exception as exc:  # noqa: BLE001 - typed send failure
                    raise AttachmentFetchError(f"failed to write attachment {sha}") from exc
                paths.append(str(local))
                continue
            try:
                remote = await self._remote_path(hosts, host, sha, ext, name)
                if document:
                    await tmux.stage_text(remote, data, ceiling_s=DOCUMENT_STAGE_TIMEOUT_CEILING_S)
                else:
                    await tmux.stage_text(remote, data)
            except Exception as exc:  # noqa: BLE001 - typed send failure
                if document:
                    # A transport message can quote the staged path.
                    raise AttachmentStageError(f"failed to stage attachment {sha}") from exc
                if isinstance(exc, AttachmentStageError):
                    raise
                raise AttachmentStageError(f"failed to stage attachment {sha}: {exc}") from exc
            paths.append(remote)
        return paths


@dataclass
class PublicReceiver:
    arm: Callable[[], Awaitable[None]]
    release: Callable[[], Awaitable[None]]
    armed: bool = False


@dataclass
class SendPlan:
    message: dict[str, Any]
    route: dict[str, Any]
    body: str
    display_text: str
    attachments: list[dict]
    wire_text: str
    optimistic_id: str | None
    meta: dict[str, Any] = field(default_factory=dict)
    lifecycle: tuple[str | None, str] | None = None
    #: Bind classification to the proof path chosen before paste, even during startup.
    use_transcript_proof: bool = False
    #: The send was proven by its queue-map entry (S2 PR 2): provider_queued.
    queued_proof: bool = False
    #: Codex's screen just before the paste: only a queue entry that came after it is this send's.
    codex_before: str | None = None
    qa_commission: dict[str, Any] | None = None
    receiver: PublicReceiver | None = None
    opening_fences: AsyncExitStack | None = None
    chat_paste_possible: bool = False


@dataclass
class _TranscriptProof:
    """One Claude or Codex submission's transcript wait (S2 PR 2)."""
    deadline: float
    snapshot: int | None = None
    hint: tuple[str, str] | None = None
    queued: bool = False


def _session_identity(row: dict[str, Any]) -> tuple[Any, str]:
    return row.get("created_at"), str(row.get("session_generation") or "")


def note_recipient(sessions: Any, msg: dict[str, Any]) -> dict[str, Any]:
    """Fix which session holds the addressed name, before the first wait."""
    stream = str(msg.get("stream_id") or msg.get("to_stream_id") or "").strip() or (
        f"{str(msg.get('host') or '').strip()}:{str(msg.get('session_name') or '').strip()}")
    row = sessions.get(stream)
    return {**msg, "_recipient": _session_identity(row) if row else None}


def _recipient_gone(msg: dict[str, Any], target: str) -> VerbError:
    """Another session's name is not permission to write to it."""
    if isinstance(msg.get("_assistant_alias_binding"), dict) or isinstance(msg.get("_logical_front_desk"), dict):
        # Addressed to the role, not to this session: the same ID may follow the role.
        return VerbError("assistant_binding_stale", "the assistant's session changed before input; nothing was sent; retry",
                         phase="not_started", retryable=True)
    return VerbError(STALE_RECIPIENT, "the addressed session is gone; nothing was sent; send a new message",
                     phase="not_started", retryable=False, target_stream_id=target)


async def _ignore_tell_prerequisite(_route: dict, _prerequisite: tuple[str, str, str]) -> None:
    pass


def _no_tell_delivery_fields(_binding: dict | None, _tell_id: str, _body: str, _enqueued_at: str) -> dict:
    return {}


@dataclass
class CommsHooks:
    """Reactions at the prerequisite and delivery-row boundaries, wired in main."""

    on_tell_prerequisite_ready: Callable[[dict, tuple[str, str, str]], Awaitable[None]] = _ignore_tell_prerequisite
    tell_delivery_fields: Callable[[dict | None, str, str, str], dict] = _no_tell_delivery_fields
    public_delivery: Any = None


class _PaneInputLock(asyncio.Lock):
    """Check durable receiver state after taking the existing per-target lock."""

    def __init__(self, comms, target):
        super().__init__()
        self.comms = comms
        self.target = target

    async def acquire(self):
        await super().acquire()
        try:
            delivery = self.comms.hooks.public_delivery
            if delivery is not None and await delivery.pending(self.target):
                raise VerbError("thread_receiver_pending", "Waiting for receiver confirmation", phase="not_started")
            return True
        except BaseException:
            self.release()
            raise


class Comms:
    """tell/send delivery through one per-resolved-pane input lock.

    Injection is spawnctl's atomic paste.  Codex tells may issue one bounded
    Enter-only recovery when the exact body is still structurally editable;
    submission proof is the delivered/Sent boundary for that provider.  The
    lock is deliberately owned here and shared by direct tells, durable
    outbound notices, and send.  Spawn delivery is pre-registration and stays
    outside this addressable-pane path.
    """

    # Wired by main from the local ingest task (S2 PR 2); None without ingest.
    ingest: Any = None
    queue_map: Any = None
    proof_wake: Any = None

    def __init__(
        self, store: Any, sessions: Any, spawnctl: Any, hosts: Any = None,
        *, blob_store: Any = None, attachment_root: str | os.PathLike[str] | None = None,
        submission_proof: Any = None,
    ) -> None:
        self.store = store
        self.sessions = sessions
        self.spawnctl = spawnctl
        self.hooks = CommsHooks()
        #: The probe pool + transport seam. When present, a tell whose resolved
        #: target is a peer is fenced behind `ensure_reachable` and injected over
        #: that peer's `tmux_for`. None keeps tell localhost-only (unit suite).
        self.hosts = hosts
        self._background_promotions: set[asyncio.Task] = set()
        self.submission_proof = submission_proof or DurableUserEventProof(
            store, local_host=str(getattr(sessions, "local_host", "")),
        )
        self.blob_store = blob_store
        self.attachment_materializer = _AttachmentMaterializer(attachment_root)
        #: tell_ids whose delivery is IN FLIGHT, each paired with the digest of
        #: what it is delivering. The durable table remembers completed
        #: deliveries; this covers the retry that matters most — the one fired
        #: while the first attempt is still waiting for its receipt.
        self._inflight: dict[str, tuple[str, asyncio.Future]] = {}
        #: Exactly one input lock per resolved pane.  Route resolution happens
        #: before this map is touched; all baseline capture, paste, Enter-only
        #: recovery, and final evidence for a pane occur under this lock.
        self._pane_input_locks: dict[str, asyncio.Lock] = {}
        # Bound by main only when a composite is configured. The callback is a
        # narrow target filter; ordinary Comms users remain unchanged.
        self.assistant_ingress_policy: Any = None
        self.front_desk_digest: Any = None
        self.goal_tracking_input: Any = None
        self.guidelines: Any = None
        self.capacity_retry: Any = None
        self.broadcast: Any = None
        # The observer seam is attached after bind-first construction. A single
        # queue/drain serializes buffered replays with live arrivals even while
        # an observer awaits broadcasts, so receipt order cannot invert.

    def _pane_input_lock(self, target: str) -> asyncio.Lock:
        """Return the Comms-owned lock for one resolved ``host:session``."""
        return self._pane_input_locks.setdefault(target, _PaneInputLock(self, target))

    async def submit_context_compact(
        self, stream_id: str, command: str, *, expected_generation: str,
        before_input: Any, allow_busy: bool = False,
    ) -> dict[str, Any]:
        """Submit one daemon-owned Claude slash command under the shared pane lock.

        The caller owns the source lifecycle lock. This method rechecks the
        live row and composer after acquiring the pane lock, then persists a
        possible-input fence through `before_input` before touching the pane.
        Only a current-generation USER event confirms submission.
        """
        host, name = self.sessions.split(stream_id)
        async with self._pane_input_lock(stream_id):
            durable = await self.store.fetch_session(host, name) or {}
            live = self.sessions.get(stream_id) or {}
            session_generation = str(live.get("session_generation") or "")
            local_mirror = (
                (live.get("local_mirror") is True or live.get("mirror_local") is True)
                and str(live.get("mirror_generation") or live.get("local_mirror_generation") or "")
                == session_generation
            )
            fresh_capture = (
                live.get("capture_generation") == session_generation
                and live.get("capture_liveness") == "idle"
            )
            if (
                durable.get("status") != "open"
                or durable.get("created_at") != expected_generation
                or durable.get("provider") != "claude"
                or durable.get("context_level") != "compact"
                or live.get("created_at") != expected_generation
                or not session_generation
                or not (live.get("working") is False
                        or (allow_busy and live.get("working") is True))
                or not (local_mirror or fresh_capture)
                or live.get("capture_liveness") not in {None, "idle"}
                or live.get("pane_status") != "pane_alive"
                or live.get("routing_integrity") == "mismatch"
                or live.get("host_status") == "offline"
                or live.get("limit_stalled") is True
                or live.get("parked") is True
            ):
                return {"outcome": "deferred", "reason": "seat_not_idle_or_current"}
            if self.hosts is not None and not self.hosts.is_local(host):
                await self.hosts.ensure_reachable(host, "context_compact")
            tmux = self.hosts.tmux_for(host) if self.hosts is not None else self.spawnctl.tmux
            if not await tmux.input_mode_clear(name):
                return {"outcome": "deferred", "reason": "pane_mode_active_or_unknown"}
            pane = await tmux.capture(name)
            if (
                not claude_prompt_ready(pane)
                or not claude_composer_empty(pane)
                or (not allow_busy and _extract_live_state(pane, "claude")["working"] is True)
            ):
                return {"outcome": "deferred", "reason": "composer_not_proven_empty"}
            watermark = await self._watermark_before_action(stream_id)
            if watermark.state != "reachable":
                return {"outcome": "deferred", "reason": "watermark_unavailable"}
            await before_input(watermark)

            async def confirm_or_recover() -> dict[str, Any]:
                # A pane echo alone is never a submission receipt. An exact
                # active draft permits one Enter-only recovery under this lock.
                try:
                    proof = await self._durable_submission_evidence(
                        stream_id, command, watermark=watermark,
                    )
                    if proof.proven:
                        return {"outcome": "submitted", **proof.audit_fields()}
                    current_pane = await tmux.capture(name)
                    if (claude_command_exactly_in_active_draft(current_pane, command)
                            and await tmux.input_mode_clear(name)):
                        async with self._account_input_guard(stream_id,phase="enter_failed"):
                            await tmux.send_enter_compact(name)
                        proof = await self._durable_submission_evidence(
                            stream_id, command, watermark=watermark,
                        )
                        if proof.proven:
                            return {"outcome": "submitted", **proof.audit_fields()}
                    return {"outcome": "pending_input", **proof.audit_fields()}
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return {"outcome": "pending_input", "reason": type(exc).__name__}

            try:
                async with self._account_input_guard(stream_id):
                    await tmux.paste_compact(name, command)
            except VerbError as exc:
                phase = str(exc.extra.get("phase") or "body_maybe_pasted")
                if phase == "not_started":
                    return {"outcome": "no_input", "reason": exc.code}
                return await confirm_or_recover()
            except asyncio.CancelledError:
                raise
            except Exception:  # pane input may already have happened
                return await confirm_or_recover()
            return await confirm_or_recover()

    async def _watermark_before_action(
        self, stream_id: str,
    ) -> EventWatermark:
        """Take a bounded pre-action watermark when the proof supports it.

        Test and rollout doubles from before the retry API expose only
        ``watermark()``. Keep that fallback one-shot while production proof
        uses its bounded retry window.
        """
        waiter = getattr(self.submission_proof, "wait_for_watermark", None)
        if callable(waiter):
            return await waiter(stream_id, timeout_s=PROOF_FAST_WAIT_S)
        return await self.submission_proof.watermark(stream_id)

    async def resolve_route_target(self, stream_id: str, *, max_depth: int = ROUTE_MAX_DEPTH) -> dict[str, Any]:
        """A tell addressed to a handed-off stream follows the lineage to the
        live successor, bounded in depth and loop-guarded.

        Lineage comes from the successor row's `handoff_from_stream_id` — the
        only forward link the contracted `sessions` table carries. v1 also kept
        a `stream_progeny` table for non-handoff progeny; that path is not
        implemented here (see `spec.md` Phase C bootstrap state)."""
        hops = [stream_id]
        seen = {stream_id}
        current = stream_id
        for _ in range(max_depth):
            host, name = self.sessions.split(current)
            row = self.sessions.get(current) or await self.store.fetch_session(host, name)
            if row is not None and str(row.get("status") or "open") != "closed":
                break
            successor = await self.store.find_successor(current)
            if successor is None:
                break
            if successor in seen:
                hops.append(successor)
                return {"ok": False, "reason": "route_loop", "original_target": stream_id,
                        "final_target": current, "hops": hops, "forwarded": current != stream_id}
            hops.append(successor)
            seen.add(successor)
            current = successor
        else:
            return {"ok": False, "reason": "route_depth_exceeded", "original_target": stream_id,
                    "final_target": current, "hops": hops, "forwarded": current != stream_id}
        return {"ok": True, "reason": None, "original_target": stream_id,
                "final_target": current, "hops": hops, "forwarded": current != stream_id}

    # -- tell --------------------------------------------------------------

    async def tell(self, msg: dict[str, Any]) -> dict[str, Any]:
        """`tell_id` is the CALLER's idempotency key (the CLI documents it as
        one): a retry must never inject the message a second time.

        The key is bound to what was actually DELIVERED — the digest of the
        resolved target plus the body (QA #13). A reuse carrying the same
        payload replays the stored `tell.ok` (v1's duplicate vocabulary,
        unchanged). A reuse carrying a DIFFERENT body, or the same body now
        routing to a different stream, is `tell_id_conflict`: the daemon will
        not answer `.ok` for a message it never delivered.

        Routing and the host guard run BEFORE the dedupe lookup, so a replayed
        id can never be a way around `assert_local` or handoff lineage, and the
        digest is always compared against TODAY's routing, never the target the
        first attempt happened to land on.

        A transport failure is deliberately not remembered, so a retry after a
        real failure is still free to attempt delivery once. A Codex
        submission-unconfirmed result is different: its one paste is durable as
        ``pasted_unsubmitted`` and a same-ID replay performs no input.
        """
        tell_id = str(msg.get("tell_id") or "").strip() or uuid.uuid4().hex[:12]
        if "_recipient" not in msg:
            msg = note_recipient(self.sessions, msg)
        try:
            route, body = await self._route(msg)
        except VerbError as exc:
            # The ID may belong to a call that is still at the pane. Its record is not ours.
            if tell_id not in self._inflight:
                await self._settle_unsent_tell(msg, tell_id, exc, prepared=False)
            if exc.code in {CODEX_RESET_BLOCKED, CODEX_INITIAL_PROMPT_PENDING}:
                await self._record_blocked_input(
                    msg, tell_id, exc, verb="tell", receipt=False,
                )
            raise
        await self._validate_assistant_request_target(msg, route)
        # The idempotency digest hashes the ORIGINAL (unstamped) payload so a
        # tell_id retried across a daemon upgrade — where a prior row hashed the
        # bare body and this build would otherwise hash header+body — is still
        # recognized as the same payload instead of a spurious tell_id_conflict.
        # Only the injected wire text carries the peer-provenance envelope.
        logical = msg.get("_logical_front_desk")
        logical = logical if isinstance(logical, dict) else None
        digest = self._logical_digest(msg, logical, body) if logical else payload_digest(str(route["final_target"]), body)
        wire = self._peer_delivery_wire(msg, "tell", tell_id, body)

        prior = await self.store.get_tell_delivery(tell_id)
        if prior is not None:
            if "advisor_rule_intent" in prior or "advisor_rule_tombstone" in prior:
                raise self._conflict(tell_id)
            if prior["reply"].get("error_code") == STALE_RECIPIENT:
                raise _recipient_gone(msg, str(prior["reply"]["to_stream_id"]))
            # A logical FD retry after a rebind returns the original committed
            # outcome; an attempt is reconciled at the seat it was made on.
            matched = self._same_logical_payload(tell_id, digest, prior, logical, body) if logical else digest
            if not logical:
                self._assert_same_payload(tell_id, digest, prior)
            attempted = str((prior.get("delivery") or {}).get("to_stream_id") or "") if logical else ""
            async with self._pane_input_lock(attempted or str(route["final_target"])):
                prior = await self.store.get_tell_delivery(tell_id)
                self._assert_same_payload(tell_id, matched, prior)
                prior = (await self.store.promote_tell_delivery(
                    tell_id, matched, reconcile=True)) or prior
            return {**prior["reply"], "duplicate": True}
        pending = self._inflight.get(tell_id)
        if pending is not None:
            prior_digest, fut_pending = pending
            if prior_digest != digest:
                raise self._conflict(tell_id)
            kind, value = await asyncio.shield(fut_pending)
            if kind == "error":
                raise value
            return {**value, "duplicate": True}

        # Registered with no await since the lookup above, so a concurrent same-key
        # tell waits on (or conflicts with) this one even while the ingress policy
        # below is still awaiting its durable hold.
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[tell_id] = (digest, fut)
        outcome: tuple[str, Any] = ("error", VerbError("delivery_failed", "tell did not complete"))
        try:
            await self._pool_ingress(str(route["final_target"]),msg)
            policy = self.assistant_ingress_policy
            if callable(policy):
                # Expose the exact allocated identity only to ingress policy.
                # A keyless tell still has no caller key for hold deduplication.
                msg = {**msg, "_delivery_policy_id": tell_id}
                if str(msg.get("tell_id") or "").strip():
                    msg["tell_id"] = tell_id
                suppressed = await policy(
                    target_stream_id=str(route["final_target"]), body=body, msg=msg, verb="tell",
                )
                msg.pop("_delivery_policy_id", None)
                if isinstance(suppressed, dict):
                    feature = self.front_desk_digest
                    fact = feature.delivery(str(route["final_target"]), msg, "tell", tell_id) if feature else None
                    if fact is not None:
                        fact["id"] = msg.get("_outbound_notice_id") or suppressed.get("front_desk_hold_id") or fact["id"]
                        fact["timing"] = {"hold": "next_wake", "drop": "dropped"}.get(
                            suppressed.get("front_desk_disposition"), "record_only")
                    reply = {**suppressed, "tell_id": tell_id}
                    ledger_row_id = await self.store.put_tell_delivery(tell_id, {
                        "payload_digest": digest,
                        "reply": reply,
                        "delivery": {
                            "tell_id": tell_id,
                            "from_stream_id": str(msg.get("from_stream_id") or msg.get("actor_stream_id") or ""),
            **self._tell_sender_provenance(msg),
                            "to_stream_id": str(route["final_target"]),
                            "original_to_stream_id": str(route["original_target"]),
                            "route_hops": list(route.get("hops") or []),
                            **self._logical_receipt(logical),
                            "text": wire,
                            "delivery_status": suppressed["delivery_status"],
                            "assistant_backend_ingress": suppressed.get("assistant_backend_ingress"),
                            "front_desk_hold_id": suppressed.get("front_desk_hold_id"),
                            **({"front_desk_delivery": fact} if fact is not None else {}),
                            "submission_confirmed": False,
                            "delivered_at": None,
                        },
                    })
                    reply["ledger_row_id"] = ledger_row_id
                    if fact is not None:
                        disposition = suppressed.get("front_desk_disposition")
                        feature.record(fact, disposition or "record_only",
                            receipt_id=tell_id, member_id=suppressed.get("front_desk_hold_id"))
                    await self._stamp_milestone_status(msg, body)
                    outcome = ("ok", reply)
                    return reply
            msg={**msg,"tell_id":tell_id}
            async with self._pane_input_lock(str(route["final_target"])):
                await self._validate_assistant_request_target(msg, route)
                advisor_input = (msg.get('_outbound_notice_kind') == 'assistant_lane_ruling_request'
                                 or bool((msg.get('_auth_context') or {}).get('token_verified')))
                if advisor_input and self.guidelines is not None:
                    supplied = await self.guidelines.advisor_for_target(str(route['final_target']))
                    if supplied is not None:
                        await self.hooks.on_tell_prerequisite_ready(route, supplied)
                self._arm_tell_ingress(msg, route)
                reply = await self._deliver_tell(msg, tell_id, route, wire, digest)
            if reply.get("delivery_status") == "delivered":
                await self._stamp_milestone_status(msg, body)
            outcome = ("ok", reply)
            return reply
        except Exception as exc:
            from account_pool_control import POOL_ERRORS
            if isinstance(exc,VerbError) and exc.code in POOL_ERRORS:
                reply=await self._pool_tell_refusal(msg,tell_id,route,digest,exc)
                outcome=("ok",reply)
                return reply
            await self._settle_unsent_tell(msg, tell_id, exc, prepared=True)
            if isinstance(exc, VerbError) and exc.code == CODEX_RESET_BLOCKED:
                await self._record_blocked_input(
                    msg, tell_id, exc, verb="tell", receipt=False,
                )
            outcome = ("error", exc)
            raise
        finally:
            self._inflight.pop(tell_id, None)
            if not fut.done():
                fut.set_result(outcome)

    async def _settle_unsent_tell(self, msg: dict[str, Any], tell_id: str, exc: Exception, *, prepared: bool) -> None:
        """A tell whose recipient is gone or takes no input now reached nobody: refuse its ID for good, or free it.

        A repeat would take the new session for the right one. Messages to the front
        desk follow the role, and daemon notices are routed by their own queue."""
        if not isinstance(exc, VerbError) or not (exc.code in (STALE_RECIPIENT, "assistant_binding_stale") or never_typed(exc)):
            return
        envelope = None
        if exc.code == STALE_RECIPIENT and msg.get(_INGRESS_ROUTE) is True:
            target = str(exc.extra["target_stream_id"])
            fields = {"tell_id": tell_id, "to_stream_id": target, "delivery_status": "not_landed",
                      "submission_confirmed": False}
            envelope = {"payload_digest": "", "reply": {"type": "tell.error", "error_code": exc.code, **fields},
                        "delivery": {"text": "", "reason": exc.code, **fields}}
        await self.store.settle_unsent_tell(tell_id, envelope, prepared=prepared)

    def _arm_tell_ingress(self, msg: dict[str, Any], route: dict[str, Any]) -> None:
        """A server-routed external tell may spend its decision on this target."""
        runtime = getattr(self, "account_runtime", None)
        if (runtime is not None and msg.get(_INGRESS_ROUTE) is True
                and not any(msg.get(k) for k in _TARGET_CHECKED_TELLS)):
            runtime.arm_ingress("tell", route["final_target"])

    async def tell_advisor_rule(self, msg, *, composite, lane_rulings):
        """Dispatch one exact operator admission to the retained advisor."""
        from _shared.advisor_rule import valid_id

        message_id = msg.get("advisor_rule_message_id")
        target = msg.get("to_stream_id")
        tell_id = msg.get("tell_id", uuid.uuid4().hex)
        body = msg.get("message") if "message" in msg else msg.get("text")
        if (not valid_id(message_id) or not valid_id(tell_id)
                or not isinstance(body, str) or not body):
            raise VerbError("advisor_rule_invalid", "invalid advisor rule forward")
        try:
            body.encode("utf-8")
        except UnicodeEncodeError:
            raise VerbError("advisor_rule_invalid", "invalid advisor rule forward") from None
        assert_injectable(body)
        auth = msg.get("_auth_context") or {}
        sender = msg.get("from_stream_id")
        generation = auth.get("session_generation")
        if (auth.get("token_verified") is not True or not sender or sender != auth.get("stream_id")
                or not generation or composite is None):
            raise VerbError("advisor_rule_fd_unverified", "live front desk principal required")
        if not isinstance(target, str) or lane_rulings is None:
            raise VerbError("advisor_rule_advisor_unverified", "retained advisor recipient required")
        noted = note_recipient(self.sessions, {"stream_id": target})["_recipient"]

        from store_lifecycle_authority import logical_payload_hash
        digest = logical_payload_hash({**msg, "tell_id": tell_id})
        wire = _peer_delivery_envelope(sender, "tell", tell_id, body)
        while (pending := self._inflight.get(tell_id)) is not None:
            # A caller's authenticated identity is also checked against the
            # durable intent below, even when it waits for another call.
            prior_digest, future = pending
            if prior_digest != digest:
                raise self._conflict(tell_id)
            await asyncio.shield(future)
        future = asyncio.get_running_loop().create_future()
        self._inflight[tell_id] = (digest, future)
        outcome = ("error", VerbError("delivery_failed", "tell did not complete"))
        try:
            prior = await self.store.reserve_advisor_rule_tell(
                tell_id, digest, message_id, body, wire, sender, generation, target,
                composite.config.stream_id, lane_rulings.binding_conn,
            )
            if prior is not None:
                async with self._pane_input_lock(target):
                    prior = (await self.store.promote_tell_delivery(
                        tell_id, digest, reconcile=True)) or prior
                reply = {**prior["reply"], "duplicate": True}
            else:
                route = await self._resolve_route(
                    {**msg, "stream_id": target, "_recipient": noted}, verb="tell")
                if route["final_target"] != target or route["original_target"] != target:
                    raise VerbError("advisor_rule_advisor_unverified", "advisor delivery cannot be redirected")
                async with self._pane_input_lock(target):
                    reply = await self._deliver_tell(
                        {**msg, "tell_id": tell_id, "_advisor_rule_dispatch": True},
                        tell_id, route, wire, digest,
                    )
            outcome = ("ok", reply)
            return reply
        except Exception as exc:
            outcome = ("error", exc)
            raise
        finally:
            self._inflight.pop(tell_id, None)
            future.set_result(outcome)

    async def _stamp_milestone_status(self, msg: dict[str, Any], body: str) -> None:
        """Best-effort card update after a new tell is delivered or persisted."""
        try:
            text = strip_peer_delivery_envelope(body)
            text = re.sub(r"^\[from [^\]\r\n]+\]\s*", "", text, count=1)
            if not re.match(r"^(START|GATE|BLOCKER|END)\b", text):
                return
            sender = str(msg.get("from_stream_id") or msg.get("actor_stream_id") or "")
            if not sender:
                return
            host, name = self.sessions.split(sender)
            row = await self.store.fetch_session(host, name)
            if row is None or row.get("status") != "open" or row.get("role") not in {"lead", "nexus"}:
                return
            await self.sessions.set_status_card(host, name, {"update": text[:300]})
        except Exception:
            log.exception("subsystem=comms bug_ref=milestone_tells status card stamp failed")

    async def deliver_capacity_continue(self, target, state, attempt_id):
        """One plain continuation; caller owns the original lifecycle lock.

        The trusted token is an in-process object, never a wire capability.
        A prior receipt is reconciled before entering the ordinary tell path.
        """
        if self.capacity_retry is None:
            raise VerbError("capacity_retry_deferred", "capacity policy unavailable", phase="not_started")
        prior = await self.reconcile_notification_answer(attempt_id, target, state["generation"])
        if prior is not None:
            return prior["reply"]
        return await self.tell({
            "stream_id": target, "message": "continue", "tell_id": attempt_id,
            "urgent": False, "_durable_notice_proof": True,
            "_notification_answer_generation": state["generation"],
            "_capacity_retry_token": self.capacity_retry.token, "_capacity_attempt": state,
        })

    async def deliver_outbound_notice(
        self, msg: dict[str, Any], *, check_existing: bool = False
    ) -> dict[str, Any]:
        """Deliver one queued daemon notice with crash-after-paste recovery.

        A queue claim is durable before this method runs.  A retry performs an
        evidence-only lookup from the watermark stored with the first paste.
        It never consults pane chrome and never sends a second paste.
        """
        tell_id = str(msg.get("tell_id") or "").strip()
        generation = msg.get("_notification_answer_generation")
        if generation:
            # Only the owned answer queue requests this boundary. A durable
            # pre-input row means input MAY have happened, never that it did.
            target = str(msg.get("stream_id") or "")
            prior = await self.reconcile_notification_answer(tell_id, target, str(generation))
            if prior is not None:
                marked = ensure_notice_marker(tell_id, str(msg.get("message") or ""))
                self._assert_same_payload(tell_id, payload_digest(target, marked), prior)
                return {**prior["reply"], "duplicate": True}
            host, name = self.sessions.split(target)
            current = await self.store.fetch_session(host, name)
            if (current is None or current.get("status") != "open"
                    or current.get("session_generation") != generation):
                raise VerbError("unknown_session", "asking generation is gone")
            if check_existing and msg.get("_parent_report"):
                # A guarded reservation survives receipt loss. Legacy repeat
                # claims also lack positive evidence of a pre-input failure.
                return {"delivery_status": "proof_unavailable", "proof_state": "unreachable",
                        "submission_confirmed": False, "tell_id": tell_id, "to_stream_id": target}
            # No intent row proves this code has not reached its paste boundary.
            # A queue claim alone is not permission to call it an ambiguous send.
            check_existing = False
        if "_operator_video_owner" in msg:
            # Prior receipts return above. Only new input needs a live receiver.
            from functools import partial
            videos = getattr(self.store, "chat_videos", None)
            if videos is None:
                raise VerbError("operator_videos_disabled", "Operator video sending is switched off.")
            await videos.operator.require_receiver(msg["to_stream_id"])
            msg = {**msg, "_thread_work_check": partial(videos.operator.notice, msg["_operator_video_owner"])}
        route, body = await self._route(msg)
        target = str(route["final_target"])
        await self._validate_assistant_request_target(msg, route)
        policy = self.assistant_ingress_policy
        if callable(policy):
            suppressed = await policy(
                target_stream_id=target, body=body, msg={**msg, "tell_id": tell_id}, verb="notice",
            )
            if isinstance(suppressed, dict):
                return {**suppressed, "tell_id": tell_id}
        host, name = self.sessions.split(target)
        tmux = self.hosts.tmux_for(host) if self.hosts is not None else self.spawnctl.tmux
        marked_body = ensure_notice_marker(tell_id, body)
        if check_existing:
            async with self._pane_input_lock(target):
                prior = await self.store.get_tell_delivery(tell_id)
                digest = payload_digest(target, marked_body)
                if prior is not None:
                    self._assert_same_payload(tell_id, digest, prior)
                    delivery = prior.get("delivery") if isinstance(prior, dict) else None
                    if isinstance(delivery, dict) and delivery.get("proof_watermark") is not None:
                        watermark = EventWatermark(
                            target,
                            int(delivery.get("proof_watermark") or 0),
                            str(delivery.get("proof_watermark_state") or "reachable"),
                            str(delivery.get("proof_watermark_reason") or ""),
                        )
                        observed = await self.submission_proof.lookup(
                            target, expected_text=delivery.get("text") or marked_body, watermark=watermark,
                        )
                    else:
                        observed = EventProof(
                            "unreachable", target, 0, reason="proof_watermark_missing",
                        )
                else:
                    observed = EventProof("unreachable", target, 0, reason="tell_row_missing")
                if observed.proven:
                    promoted = await self.store.promote_tell_delivery(
                        tell_id, digest, proof=observed.audit_fields(),
                    )
                    if promoted is not None:
                        reply = dict(promoted["reply"])
                        reply["duplicate"] = True
                        reply["already_present"] = True
                        return reply
                if prior is not None:
                    return {
                        **prior["reply"],
                        **observed.audit_fields(),
                        "duplicate": True,
                    }
                provider = await self._provider_for_route(route)
                if provider not in SUBMIT_PREDICATES:
                    pane = await tmux.capture(name)
                    if notice_needle(tell_id) in pane:
                        acknowledged_at = iso_now()
                        reply = self._tell_reply(
                            tell_id, route, submission_confirmed=True,
                            delivery_status="delivered", submission_attempts=1,
                            delivery_ack_at=acknowledged_at,
                        )
                        reply["already_present"] = True
                        delivery = {
                            "tell_id": tell_id,
                            "to_stream_id": target,
                            "text": marked_body,
                            "delivery_status": "delivered",
                            "delivery_attempts": 1,
                            "submission_attempts": 1,
                            "submission_confirmed": True,
                            "enqueued_at": acknowledged_at,
                            "delivered_at": acknowledged_at,
                            "delivery_ack_at": acknowledged_at,
                            "request_payload_hash": digest,
                        }
                        reply["ledger_row_id"] = await self.store.put_tell_delivery(
                            tell_id,
                            {"payload_digest": digest, "reply": reply, "delivery": delivery},
                        )
                        return reply
                # The durable outbound row is expected to have a tell row after
                # the initial attempt.  If a crash fell into that pre-persist
                # window, keep this recovery pass evidence-only; the queue
                # settles it from the explicit row_missing state.
                reply = self._tell_reply(
                    tell_id, route, submission_confirmed=False,
                    delivery_status="proof_unavailable", submission_attempts=0,
                    reason="tell_row_missing",
                )
                reply["proof_state"] = "row_missing"
                return reply
        return await self.tell({
            **msg,
            "message": marked_body,
            "stream_id": target,
            "_durable_notice_proof": True,
        })

    async def reconcile_notification_answer(
        self, tell_id: str, target: str, generation: str,
    ) -> dict[str, Any] | None:
        """Reconcile evidence without input; ordinary answers use the caller's lifecycle lock."""
        prior = await self.store.get_tell_delivery(tell_id)
        if prior is None:
            return None
        delivery = prior.get("delivery") or {}
        if (delivery.get("notification_answer_generation") != generation
                or delivery.get("to_stream_id") != target):
            raise self._conflict(tell_id)
        if prior.get("reply", {}).get("delivery_status") == "delivered":
            return prior
        if delivery.get("subscription_notice_id"):
            return await self.store.promote_tell_delivery(
                tell_id, str(prior["payload_digest"]), reconcile=True) or prior
        host, name = self.sessions.split(target)
        current = await self.store.fetch_session(host, name)
        if current is None or current.get("session_generation") != generation:
            return prior
        watermark = EventWatermark(target, int(delivery.get("proof_watermark") or 0),
            str(delivery.get("proof_watermark_state") or "unreachable"),
            str(delivery.get("proof_watermark_reason") or ""))
        proof = await self.submission_proof.lookup(
            target, expected_text=str(delivery.get("text") or ""), watermark=watermark)
        if proof.proven:
            return await self.store.promote_tell_delivery(
                tell_id, str(prior["payload_digest"]), proof=proof.audit_fields()) or prior
        return prior

    async def _deliver_tell(
        self, msg: dict[str, Any], tell_id: str, route: dict[str, Any], body: str, digest: str,
    ) -> dict[str, Any]:
        """Inject once, then durably record the provider's truth boundary."""
        binding = await self.store.exchange_binding(str(msg.get("from_stream_id") or msg.get("actor_stream_id") or ""), str(route["final_target"]))
        original = await self.store.fetch_session(*self.sessions.split(str(route["final_target"]))) or {}
        if original.get("status") != "open" or _session_identity(original) != route["recipient"]:
            raise _recipient_gone(msg, str(route["final_target"]))
        prepared = False
        attachment = None
        wire = body
        msg = dict(msg)
        feature = self.front_desk_digest
        fact = feature.delivery(str(route["final_target"]), msg, "tell", tell_id) if feature else None
        if fact is not None:
            msg["_front_desk_delivery"] = fact

        def attach(watermark):
            nonlocal attachment, wire
            offered = self._take_front_desk_context(
                route, original, watermark, body, strip_peer_delivery_envelope(body), msg, "tell", fact,
            )
            if offered is not None:
                wire, attachment = offered
                msg["_front_desk_attachment"] = attachment
                msg["_front_desk_wire"] = wire
            return wire

        def reject_attachment():
            nonlocal attachment, wire
            if attachment is None:
                return None
            feature.finish_context(attachment)
            attachment = None
            wire = body
            msg.pop("_front_desk_attachment", None)
            msg.pop("_front_desk_wire", None)
            if callable(msg.get("_thread_work_check")):
                raise _RestageNotice(wire)
            return wire

        async def before_paste(watermark):
            nonlocal prepared
            replacement = None
            try:
                await self._prepare_tell_input(msg, tell_id, route, wire, digest, original, watermark)
            except VerbError as exc:
                if exc.code != "attachment_intent_rejected" or (replacement := reject_attachment()) is None:
                    raise
                await self._prepare_tell_input(msg, tell_id, route, wire, digest, original, watermark)
            prepared = True
            if feature is not None:
                feature.record(fact, "attempt", timing="immediate", receipt_id=tell_id,
                               batches=attachment["batch_ids"] if attachment else [])
                if attachment is not None:
                    feature.record_attachment(attachment, tell_id, "tell")
            return replacement
        try:
            confirmed, attempts, provider, proof, watermark, refusal_phase = await self._attempt_delivery(
                msg, route, body, before_paste=before_paste, attach=attach, recovery_verb="tell",
                reject_attachment=reject_attachment,
            )
        except VerbError as exc:
            if attachment is not None and exc.extra.get("phase") == "not_started":
                await self.store.promote_tell_delivery(tell_id, digest, transport_not_started=True)
            raise
        finally:
            if attachment is not None:
                self.front_desk_digest.finish_context(attachment)
        if feature is not None:
            feature.record(fact, "delivered" if proof.proven else "pending", timing="immediate",
                           receipt_id=tell_id, proof_event_id=proof.event_id)
        answer = None
        if msg.get("_notification_answer_generation"):
            answer = await self.reconcile_notification_answer(
                tell_id, str(route["final_target"]), str(msg["_notification_answer_generation"]))
            if answer is not None and (not refusal_phase or answer["reply"].get("submission_confirmed")):
                return answer["reply"]
        native_notice = (msg.get("_durable_notice_proof") is True
                         or msg.get("_advisor_rule_dispatch") is not None)
        durable_notice = native_notice or attachment is not None
        delivery_status = "delivered"
        reason = None
        if refusal_phase:
            delivery_status = "pasted_unsubmitted" if refusal_phase == "body_maybe_pasted" else COMMITTED_PENDING_PROOF
            reason = proof.reason
        elif durable_notice and provider in SUBMIT_PREDICATES and not confirmed:
            # Durable notice paste committed; async proof is late. Non-fatal,
            # promotable via promote_tell_delivery when the event lands.
            delivery_status = COMMITTED_PENDING_PROOF
            reason = proof.reason or "submission_proof_pending"
        elif provider == "codex" and not confirmed:
            # The post-watermark USER event has not yet been ingested.
            delivery_status = COMMITTED_PENDING_PROOF
            reason = "submission_proof_pending"
        ack_at = iso_now() if confirmed else None
        reply = self._tell_reply(
            tell_id,
            route,
            submission_confirmed=confirmed,
            delivery_status=delivery_status,
            submission_attempts=attempts,
            delivery_ack_at=ack_at,
            reason=reason,
            action_committed=not confirmed,
            confirmation_pending=not confirmed,
        )
        if durable_notice:
            reply.update(watermark_fields(watermark))
            reply.update(proof.audit_fields())
        if refusal_phase:
            reply.update(phase=refusal_phase, active_draft=False)
        if refusal_phase == "body_maybe_pasted":
            reply["retry_guidance"] = (
                "The seat is waiting on an approval prompt. Your text was not submitted "
                "and may have been discarded. Do not resend this ID."
            )
        if answer is not None:
            # The generation-fenced prepared row remains the replay and proof authority.
            pending = self._inflight.get(tell_id)
            if pending is not None and not pending[1].done():
                pending[1].set_result(("ok", answer["reply"]))
            return {**answer["reply"], **reply}
        enqueued_at = iso_now()
        delivery = {
            "tell_id": tell_id,
            "cap_input_reason":msg.get('_pool_input_reason'),
            "from_stream_id": str(msg.get("from_stream_id") or msg.get("actor_stream_id") or ""),
            **self._tell_sender_provenance(msg),
            "to_stream_id": str(route["final_target"]),
            "original_to_stream_id": str(route["original_target"]),
            "route_hops": list(route.get("hops") or []),
            **self._logical_receipt(msg.get("_logical_front_desk")),
            "outbound_notice": bool(native_notice or msg.get("_outbound_notice_kind")),
            **self._queue_receipt_fields(msg),
            "text": wire,
            **({"front_desk_delivery": fact} if fact is not None else {}),
            **({"front_desk_attachment": attachment} if attachment is not None else {}),
            "delivery_status": delivery_status,
            "delivery_attempts": attempts,
            "submission_attempts": attempts,
            "submission_confirmed": confirmed,
            "enqueued_at": enqueued_at,
            "delivered_at": enqueued_at if delivery_status == "delivered" else None,
            "delivery_ack_at": ack_at,
            "request_payload_hash": digest,
            **watermark_fields(watermark),
            **proof.audit_fields(),
            "proof_generation": original.get("session_generation"),
            "proof_session_created_at": original.get("created_at"),
            **(
                {
                    key: reply[key]
                    for key in (
                        "action_status", "confirmation_status", "action_committed",
                        "confirmation_pending", "do_not_resubmit", "reconcile",
                    )
                    if key in reply
                }
                if not confirmed else {}
            ),
        }
        delivery.update(self.hooks.tell_delivery_fields(binding, tell_id, body, enqueued_at))
        envelope = {"payload_digest": digest, "reply": reply, "delivery": delivery}
        if prepared:
            finalized = await self.store.promote_tell_delivery(tell_id, digest, prepared_result=envelope)
            if finalized is None:
                # A stale/corrupt completion cannot overwrite original custody.
                finalized = await self.store.get_tell_delivery(tell_id)
                self._assert_same_payload(tell_id, digest, finalized)
            # Ingest may have recorded proof while this was still a preparation
            # row. Finalize its route/exchange metadata before reconciling it.
            if finalized["reply"].get("delivery_status") == COMMITTED_PENDING_PROOF:
                finalized = (await self.store.promote_tell_delivery(tell_id, digest, reconcile=True)) or finalized
            return finalized["reply"]
        reply["ledger_row_id"] = await self.store.put_tell_delivery(tell_id, envelope)
        return reply

    async def _prepare_tell_input(self, msg, tell_id, route, body, digest, original, watermark):
        """Existing tell receipt custody, before input, never a claim of delivery."""
        reply = self._tell_reply(tell_id, route, submission_confirmed=False,
            delivery_status="proof_unavailable", submission_attempts=0, reason="input_outcome_unknown")
        reply.update(action_status="indeterminate", action_committed=False,
                     confirmation_pending=True, confirmation_status="pending", do_not_resubmit=True,
                     reconcile="tell_id_evidence_only", **watermark_fields(watermark))
        delivery = {"tell_id":tell_id, "to_stream_id":str(route["final_target"]), "text":body,
            **self._logical_receipt(msg.get("_logical_front_desk")),
            "outbound_notice": bool(msg.get("_durable_notice_proof") or msg.get("_outbound_notice_kind")
                                    or msg.get("_advisor_rule_dispatch")),
            **self._queue_receipt_fields(msg),
            "from_stream_id":str(msg.get("from_stream_id") or msg.get("actor_stream_id") or ""),
            **self._tell_sender_provenance(msg),
            "delivery_status":"proof_unavailable", "submission_confirmed":False, "submission_attempts":0,
            "delivered_at":None, "request_payload_hash":digest,
            "proof_generation":original.get("session_generation"),
            "proof_session_created_at":original.get("created_at"), **watermark_fields(watermark)}
        if attachment := msg.get("_front_desk_attachment"):
            delivery["front_desk_attachment"] = attachment
        if fact := msg.get("_front_desk_delivery"):
            delivery["front_desk_delivery"] = fact
        envelope = {"payload_digest": digest, "reply": reply, "delivery": delivery}
        if msg.get("_advisor_rule_dispatch") is not None:
            delivery.update(original_to_stream_id=str(route["original_target"]),
                            route_hops=list(route.get("hops") or []))
            await self.store.prepare_advisor_rule_tell(tell_id, envelope)
        else:
            # Only the stored delivery carries the boot; the reply never does.
            delivery["prepared_boot_id"] = self.store.boot_id
            check = msg.get("_thread_work_check")
            await self.store.put_tell_delivery(tell_id, envelope, thread_work_check=check if callable(check) else None)

    def _tell_reply(
        self,
        tell_id: str,
        route: dict[str, Any],
        *,
        submission_confirmed: bool,
        delivery_status: str = "delivered",
        submission_attempts: int = 1,
        delivery_ack_at: str | None = None,
        reason: str | None = None,
        action_committed: bool = False,
        confirmation_pending: bool = False,
    ) -> dict[str, Any]:
        """The compatibility ``tell.ok`` envelope and its evidence fields."""
        reply = {
            "type": "tell.ok", "tell_id": tell_id,
            "delivery_status": delivery_status, "to_stream_id": str(route["final_target"]),
            "original_target": route["original_target"], "forwarded": route["forwarded"],
            "hops": route["hops"], "submission_confirmed": submission_confirmed,
            "submission_attempts": int(submission_attempts),
            "delivery_ack_at": delivery_ack_at,
        }
        if reason:
            reply["reason"] = reason
        if action_committed:
            reply.update({
                "action_status": "committed",
                "confirmation_status": "pending" if confirmation_pending else "confirmed",
                "action_committed": True,
                "confirmation_pending": confirmation_pending,
            })
            if confirmation_pending:
                reply.update({
                    "do_not_resubmit": True,
                    "reconcile": "tell_id_evidence_only",
                    "reconcile_command": f"agent-orch ledger get {tell_id}",
                    "retry_guidance": (
                        "Action is committed; confirmation is pending. "
                        "DO NOT RESUBMIT; reconcile with the existing tell_id."
                    ),
                })
        return reply

    @staticmethod
    def _conflict(tell_id: str) -> VerbError:
        return VerbError(
            "tell_id_conflict",
            f"tell_id {tell_id} was already used for a different message or a different "
            "target stream; reusing an idempotency key requires an identical payload",
        )

    @staticmethod
    def _logical_digest(msg: dict[str, Any], logical: dict[str, Any], body: str) -> str:
        """FD tell identity: authenticated sender, logical destination and body."""
        sender = str(logical.get("sender") or msg.get("from_stream_id") or "")
        return payload_digest(f"front-desk:{logical['name']}\x00{sender}", body)

    def _same_logical_payload(self, tell_id, digest, prior, logical, body) -> str:
        """The stored digest a logical FD retry matches, or tell_id_conflict.

        A row written before logical FD identity hashed its physical seat; it
        matches only when that seat is a proved primary binding, its retained
        sender is this sender and the body is the same. Ambiguous evidence
        fails closed.
        """
        if not isinstance(prior, dict):
            raise self._conflict(tell_id)
        if prior.get("payload_digest") == digest:
            return digest
        delivery = prior.get("delivery") or {}
        attempted = str(delivery.get("to_stream_id") or "")
        sender = str(logical.get("sender") or "")
        if (attempted and attempted in logical.get("aliases", ())
                and sender and str(delivery.get("from_stream_id") or "") == sender
                and delivery.get("logical_front_desk") is None
                and prior.get("payload_digest") == payload_digest(attempted, body)):
            return str(prior["payload_digest"])
        raise self._conflict(tell_id)

    @staticmethod
    def _logical_receipt(logical: Any) -> dict[str, Any]:
        if not isinstance(logical, dict):
            return {}
        return {"logical_front_desk": logical["name"], "requested_to_stream_id": logical.get("requested"),
                "binding_revision": logical.get("binding_revision"),
                "front_desk_binding": {key: logical.get(key) for key in ("stream_id", "generation")}
                | {"revision": logical.get("binding_revision")}}

    def _assert_same_payload(self, tell_id: str, digest: str, prior: dict[str, Any]) -> None:
        """A stored record that predates the envelope has no digest to compare,
        so it cannot be proved to be the same message: fail closed rather than
        replay a `tell.ok` that may name a stream this call never reached."""
        if not isinstance(prior, dict) or prior.get("payload_digest") != digest:
            raise self._conflict(tell_id)

    async def _resolve_route(self, msg: dict[str, Any], *, verb: str) -> dict[str, Any]:
        """Resolve lineage, routing integrity, host fencing, and open-session state."""
        host, name = await self.sessions.resolve(msg)
        route = await self.resolve_route_target(f"{host}:{name}")
        if not route["ok"]:
            raise VerbError(route["reason"] or "route_failed", f"cannot route to {host}:{name}")
        target = str(route["final_target"])
        direct = msg.get("_thread_direct_delivery")
        if direct is not None and direct["stream_id"] != target:
            raise VerbError("thread_direct_stale_lead", "Direct input cannot follow another seat")
        public = msg.get("_thread_public_delivery")
        if public is not None and (not isinstance(public, dict) or public.get("stream_id") != target):
            raise VerbError("thread_public_append_stale_lead", "Thread input cannot follow another seat")
        # Self-requested compaction must not follow a caller that retired after
        # authentication into another seat's handoff successor.
        if msg.get("_self_compact_stream_id") not in {None, target}:
            raise VerbError("compact_self_only", "compact cannot follow a different seat")
        host, name = self.sessions.split(target)
        # Read the authoritative row before any peer reachability/RPC probe.
        # A rejected Codex reset or unresolved initial prompt must not even
        # open the remote transport that would precede pane input.
        runtime=getattr(self,"account_runtime",None)
        if runtime is None:
            row = await self.store.fetch_session(host, name) or self.sessions.get(target)
        else:
            from provider_accounts import AccountError
            try:
                # The durable row and its maintenance assertion are one read.
                row = await runtime.maintenance_row(host, name)
                if row is None:
                    row = self.sessions.get(target)
                    if row is not None: await runtime.maintenance_input(row)
            except AccountError as exc:
                raise VerbError(str(exc),str(exc),**exc.context) from None
        if (noted := msg.get("_recipient")) is not None:
            # A successor is followed only from the session the message was accepted for.
            origin = str(route["original_target"])
            held = row if origin == target else await self.store.fetch_session(*self.sessions.split(origin))
            if held is not None and _session_identity(held) != noted:
                raise _recipient_gone(msg, origin)
        route["recipient"] = _session_identity(row or {})
        if row and row.get("status") == "closed" and row.get("close_kind") == "account_control":
            binding = row.get("account_binding") or {}
            provider, alias = binding.get("provider"), binding.get("alias")
            reason = row.get("close_reason")
            if runtime is not None:
                await runtime.record_closed_input_refusal(msg, target, row)
            raise VerbError(
                "seat_closed_by_account_control",
                f"{target} was closed by account control on {provider}/{alias}. Reason: {reason}. Do not retry.",
                provider=provider, account=alias, reason=reason, retryable=False, nonretryable=True,
                do_not_retry=True, queued_for_redelivery=False, submission_confirmed=False,
                delivery="not_landed", attempts=0,
            )
        if row is not None and str(row.get("status") or "") == "open":
            raw_body = msg.get("message") if "message" in msg else msg.get("text")
            await self._assert_codex_input_allowed(
                route,
                "" if raw_body is None else str(raw_body),
                msg,
            )

        # Injection pastes into `=<name>:` on the target's OWN host, so the host
        # must be resolved before delivery: a bare local paste would hit an
        # unrelated local pane that happens to share the name. A configured peer
        # is fenced behind a bounded reachability probe (offline -> fast
        # `host_offline`); without a `hosts` pool, the unit path stays local-only.
        if self.hosts is not None and not self.hosts.is_local(host):
            await self.hosts.ensure_reachable(host, verb)
        else:
            self.sessions.assert_local(host, verb)

        if row is None or str(row.get("status") or "") != "open":
            raise VerbError("unknown_session", f"{target} is not an open session")

        return route

    async def _route(self, msg: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """The tell route retains its pinned text-only validation contract."""
        route = await self._resolve_route(msg, verb="tell")
        body = str(msg.get("message") or msg.get("text") or "")
        if not body.strip():
            raise VerbError("bad_request", "message is required")
        # Opt-in only (QA #17): a tell explicitly relaying captured terminal
        # output (ANSI colour, a `capture-pane` excerpt — routine agent traffic)
        # sets `sanitize` to STRIP the control sequences instead of being
        # rejected. Absent the flag the behaviour is exactly as before —
        # `assert_injectable` rejects a raw ESC, so no caller ever silently gets
        # a mangled injection, and briefs/spawns (a different path) are untouched.
        if msg.get("sanitize"):
            body = sanitize_injectable(body)
            if not body.strip():
                raise VerbError("bad_request", "message is empty after sanitize")
        await self._assert_codex_input_allowed(route, body, msg)
        # Rejected before the urgent Escape, so a hostile tell leaves the target
        # pane completely untouched. After a sanitize this always passes; it
        # stays the single guarantee that nothing unsafe reaches the pane.
        assert_injectable(body)
        return route, body

    # -- the one injection path (submission-confirmed, busy-aware) ----------

    async def _provider_for_route(self, route: dict[str, Any]) -> str:
        target = str(route["final_target"])
        host, name = self.sessions.split(target)
        row = self.sessions.get(target) or await self.store.fetch_session(host, name)
        return str((row or {}).get("provider") or "")

    @staticmethod
    def _operator_ingress(auth: Any) -> dict[str, str] | None:
        from account_pool_control import operator
        auth = auth if isinstance(auth, dict) else {}
        return {"principal": str(auth["operator_principal"])} if operator(auth) else None

    @staticmethod
    def _send_provenance(msg: dict[str, Any]) -> tuple[str | None, str | None, bool]:
        """Return bounded actor/from metadata without copying message content."""
        auth = msg.get("_auth_context")
        auth = auth if isinstance(auth, dict) else {}
        from_stream_id = str(
            msg.get("from_stream_id") or msg.get("actor_stream_id") or ""
        ).strip() or None
        actor_stream_id = str(
            auth.get("stream_id")
            or auth.get("service_actor")
            or auth.get("operator_principal")
            or from_stream_id
            or ""
        ).strip() or None
        actor_trusted = bool(
            auth.get("token_verified")
            or auth.get("service_authenticated")
            or auth.get("operator_authenticated")
        )
        return from_stream_id, actor_stream_id, actor_trusted

    @staticmethod
    def _queue_receipt_fields(msg: dict[str, Any]) -> dict[str, Any]:
        notice_id = msg.get("_outbound_notice_id")
        return {"outbound_notice_id": notice_id} if notice_id else {}

    @staticmethod
    def _tell_sender_provenance(msg: dict[str, Any]) -> dict[str, Any]:
        """Capture server-authenticated origin once; claims stay display-only."""
        auth = msg.get("_auth_context")
        auth = auth if isinstance(auth, dict) else {}
        sender = str(msg.get("from_stream_id") or msg.get("actor_stream_id") or "")
        peer = auth.get("token_verified") is True and bool(sender) and sender == auth.get("stream_id")
        kind = ("peer" if peer else "operator" if auth.get("operator_authenticated") is True
                else "service" if auth.get("service_authenticated") is True else "unknown")
        provenance = {"sender_verified": kind != "unknown", "sender_kind": kind,
                      "sender_generation": str(auth.get("session_generation") or "") or None if peer else None}
        service = auth.get("service_actor") if kind == "service" else msg.get("_service_ingress_actor")
        if service:
            provenance["sender_service_id"] = service
        if isinstance(notice_source := msg.get("_notice_source"), dict):
            provenance["notice_source"] = notice_source
        return provenance

    @staticmethod
    def _peer_delivery_wire(msg: dict[str, Any], anchor: str, anchor_id: str, payload: str) -> str:
        """Wrap ``payload`` in a `[from …]` envelope for a genuine bound peer, else
        return it unchanged.

        The gate is a token-verified seat whose verified identity equals the
        claimed sender (`token_verified and stream_id == from_stream_id`). The
        server only sets `token_verified` after checking a seat-owned stream token
        against the store, and rejects a mismatched claim as WRONG_SEAT — so this
        binds the stamp to a proven peer. An OPERATOR (operator_authenticated but no
        seat token → token_verified False, empty stream_id) and a system producer
        (whose service_actor is an unverified claim) are deliberately excluded, so
        neither can spoof a peer attribution. Daemon housekeeping
        (`_durable_notice_proof`) is left bare. Submitted envelope-like text
        remains literal inside the actual sender stamp.
        """
        from_stream_id, _actor, _actor_trusted = Comms._send_provenance(msg)
        auth = msg.get("_auth_context")
        auth = auth if isinstance(auth, dict) else {}
        verified_peer = bool(
            auth.get("token_verified")
            and from_stream_id
            and str(auth.get("stream_id") or "") == from_stream_id
        )
        anchor_id = str(anchor_id or "").strip()
        if (
            verified_peer
            and anchor_id
            and not msg.get("_durable_notice_proof")
        ):
            return _peer_delivery_envelope(from_stream_id, anchor, anchor_id, payload)
        return payload

    async def _reconcile_codex_reset_state(
        self, target: str, host: str, name: str, row: dict[str, Any],
    ) -> dict[str, Any]:
        """Clear a stale reset block after observing a normal Codex session."""
        tmux = self.hosts.tmux_for(host) if self.hosts is not None else self.spawnctl.tmux
        try:
            pane = await tmux.capture(name)
        except Exception:  # noqa: BLE001 - capture ambiguity preserves the block
            return row
        if not codex_tui_session_visible(pane):
            return row

        if str(row.get("bootstrap_state") or "") != CODEX_RESET_BLOCKED:
            return row

        updated = await self.store.update_session(
            host,
            name,
            expected_generation=str(row.get("created_at") or ""),
            bootstrap_state="started",
        )
        if updated is None:
            return await self.store.fetch_session(host, name) or row
        self.sessions.apply_durable(target, bootstrap_state="started")
        return updated

    async def _assert_codex_pane_input_safe(self, target: str, pane: str) -> None:
        """Persist and reject the actual ``/usage`` selection surface."""
        if not codex_reset_interstitial_visible(pane):
            return
        host, name = self.sessions.split(target)
        row = await self.store.fetch_session(host, name)
        if row is not None:
            updated = await self.store.update_session(
                host,
                name,
                expected_generation=str(row.get("created_at") or ""),
                bootstrap_state=CODEX_RESET_BLOCKED,
            )
            if updated is not None:
                self.sessions.apply_durable(target, bootstrap_state=CODEX_RESET_BLOCKED)
        raise VerbError(
            CODEX_RESET_BLOCKED,
            "Codex /usage reset selection is visible; automated input is blocked",
            phase="not_started",
            readiness_reason=CODEX_RESET_BLOCKED,
            reset_blocked=True,
            retryable=False,
            nonretryable=True,
            action_committed=False,
            confirmation_pending=False,
            pane_preserved=True,
            startup_input_blocked=True,
            do_not_retry=True,
            target_stream_id=target,
        )

    async def _assert_codex_input_allowed(
        self, route: dict[str, Any], body: str, msg: dict[str, Any],
    ) -> None:
        """Fail closed before any tmux/RPC input can reach a Codex pane."""
        target = str(route["final_target"])
        host, name = self.sessions.split(target)
        row = await self.store.fetch_session(host, name)
        if row is None:
            row = self.sessions.get(target)
        if str((row or {}).get("provider") or "") != "codex":
            return
        operator = _verified_operator_provenance(msg)
        reset_state = str((row or {}).get("bootstrap_state") or "") == CODEX_RESET_BLOCKED
        usage_command = is_codex_usage_command(body)

        # A verified operator may still deliberately use the existing /usage
        # action. No wire-controlled operator claim reaches this branch because
        # `_verified_operator_provenance` reads only server auth.
        if operator and usage_command:
            return
        if reset_state and not usage_command:
            row = await self._reconcile_codex_reset_state(target, host, name, row or {})
            reset_state = str(row.get("bootstrap_state") or "") == CODEX_RESET_BLOCKED
        initial_pending = str((row or {}).get("bootstrap_state") or "") == "unproven"

        if reset_state or usage_command:
            code = CODEX_RESET_BLOCKED
            message = (
                "agent-originated /usage is disabled for Codex; a usage-limit reset "
                "requires a verified operator action"
                if usage_command else
                "Codex pane is reset-blocked; no automated input is permitted until "
                "a verified operator resolves the interstitial"
            )
        elif initial_pending:
            code = CODEX_INITIAL_PROMPT_PENDING
            message = (
                "Codex initial prompt submission is unproven; follow-up input is "
                "blocked until exact USER proof settles bootstrap"
            )
        else:
            return

        from_stream_id, actor_stream_id, actor_trusted = self._send_provenance(msg)
        reset = code == CODEX_RESET_BLOCKED
        raise VerbError(
            code,
            message,
            readiness_reason=CODEX_RESET_BLOCKED if reset else CODEX_INITIAL_PROMPT_PENDING,
            reset_blocked=reset,
            pending=not reset,
            retryable=False,
            nonretryable=True,
            action_committed=False,
            confirmation_pending=False,
            pane_preserved=True,
            startup_input_blocked=True,
            do_not_retry=True,
            target_stream_id=target,
            from_stream_id=from_stream_id,
            actor_stream_id=actor_stream_id,
            actor_trusted=actor_trusted,
        )

    async def _record_blocked_input(
        self,
        msg: dict[str, Any],
        request_id: str,
        exc: VerbError,
        *,
        verb: str = "send",
        receipt: bool = True,
    ) -> None:
        """Record blocked input without storing its body."""
        target = str(exc.extra.get("target_stream_id") or "").strip()
        if not target or ":" not in target:
            return
        from_stream_id, actor_stream_id, actor_trusted = self._send_provenance(msg)
        code = str(exc.code or CODEX_RESET_BLOCKED)
        if receipt:
            receipt_id = f"receipt-{uuid.uuid4()}"
            try:
                await self.store.append_send_receipt(
                    to_stream_id=target,
                    request_id=request_id,
                    receipt_id=receipt_id,
                    state="not_landed",
                    wire_text="",
                    display_text="",
                    attachments=[],
                    delivery="not_landed",
                    submission_confirmed=False,
                    reason=code,
                    attempts=0,
                    from_stream_id=from_stream_id,
                    actor_stream_id=actor_stream_id,
                    actor_trusted=actor_trusted,
                )
            except Exception:  # noqa: BLE001 - preserve the typed rejection
                log.exception("could not append blocked send receipt target=%s", target)
    async def _validate_assistant_request_target(self, msg, route, *, before_input=False):
        from assistant_guidelines import DELIVERY_TOKEN
        if msg.get('_guidelines_token') is DELIVERY_TOKEN:
            target = str(route['final_target'])
            host, name = self.sessions.split(target)
            current = await self.store.fetch_session(host, name)
            generation = msg.get('_guidelines_generation')
            role = msg.get('_guidelines_role')
            if (role not in {'front_desk', 'advisor'} or not generation or current is None
                    or current.get('status') != 'open' or current.get('session_generation') != generation
                    or self.guidelines is None or not await self.guidelines.is_current(role, target, generation)):
                raise VerbError('guidelines_binding_changed', 'guidelines target binding changed')
        from outbound_notices import ASSISTANT_AUTHORITY_REQUEST_TOKEN
        if msg.get("_assistant_authority_request_token") is not ASSISTANT_AUTHORITY_REQUEST_TOKEN:
            return
        target = str(route["final_target"])
        host, name = self.sessions.split(target)
        current = await self.store.fetch_session(host, name)
        if (target != str(msg.get("stream_id") or "") or current is None
                or current.get("status") != "open"
                or not msg.get("_assistant_authority_request_generation")
                or current.get("session_generation") != msg["_assistant_authority_request_generation"]):
            raise VerbError("unknown_session", "bound assistant authority generation is gone")
        ruling_id = str(msg.get("_assistant_lane_ruling_request_id") or "")
        overdue_check = msg.get("_assistant_lane_ruling_overdue_check") if before_input else None
        if ruling_id or callable(overdue_check):
            def effective_pending(conn):
                if callable(overdue_check):
                    return overdue_check(conn, stream_id=target, generation=msg["_assistant_authority_request_generation"])
                from store_host_transfer import ruling_authority_pending_conn
                return ruling_authority_pending_conn(conn, ruling_id, target, current['session_generation'])
            valid = await self.store.submit(effective_pending)
            if not valid:
                if callable(overdue_check):
                    raise VerbError("assistant_ruling_overdue_stale", "overdue ruling notice is no longer current")
                raise VerbError("unknown_session", RULING_NOT_PENDING)

    def _take_front_desk_context(self, route, session, watermark, wire, body, msg, verb, delivery):
        digest = self.front_desk_digest
        target = str(route["final_target"])
        if (digest is None or watermark.state != "reachable" or not self._ingest_reads(target)
                or session.get("provider") not in ("claude", "codex")
                or (self.sessions.get(target) or {}).get("working") is True):
            return None
        return digest.take_context(target, session.get("session_generation"), wire, body, msg, verb, delivery)

    async def _attempt_delivery(
        self, msg: dict[str, Any], route: dict[str, Any], body: str,
        *, before_paste=None, attach=None, recovery_verb=None, reject_attachment=None,
    ) -> tuple[bool, int, str, EventProof, EventWatermark, str | None]:
        """Deliver ``body`` and return proof, attempts, provider, and any refusal phase."""
        target = str(route["final_target"])
        if self.capacity_retry is not None and msg.get("_capacity_retry_token") is not self.capacity_retry.token:
            await self.capacity_retry.cancel_input(target)
        host, name = self.sessions.split(target)
        row = self.sessions.get(target) or await self.store.fetch_session(host, name)
        provider = str((row or {}).get("provider") or "")
        advisor_rule = msg.get("_advisor_rule_dispatch") is True
        proof_provider = provider in SUBMIT_PREDICATES
        if (msg.get("_notification_answer_generation") or callable(msg.get("_thread_work_check"))) and not proof_provider:
            raise VerbError("bad_request", "answer delivery requires a supported USER-proof provider")
        if advisor_rule and not proof_provider:
            raise VerbError("advisor_rule_advisor_unverified", "advisor delivery requires USER-event proof")
        tmux = self.hosts.tmux_for(host) if self.hosts is not None else self.spawnctl.tmux
        overdue = callable(msg.get("_assistant_lane_ruling_overdue_check"))

        async def prepare(watermark):
            if msg.get("_notification_answer_generation"):
                replacement = None
                try:
                    await self._prepare_answer_input(msg, route, body, watermark)
                except VerbError as exc:
                    if (exc.code != "attachment_intent_rejected" or reject_attachment is None
                            or (replacement := reject_attachment()) is None):
                        raise
                    await self._prepare_answer_input(msg, route, body, watermark)
                if fact := msg.get("_front_desk_delivery"):
                    self.front_desk_digest.record(fact, "attempt", timing="immediate",
                                                  receipt_id=msg["tell_id"])
                if attachment := msg.get("_front_desk_attachment"):
                    self.front_desk_digest.record_attachment(attachment, msg["tell_id"], "tell")
                return replacement
            if overdue:
                await self._validate_assistant_request_target(msg, route, before_input=True)
            elif proof_provider and (msg.get("_assistant_authority_request_generation") or msg.get("_guidelines_token")):
                await self._validate_assistant_request_target(msg, route)
            if proof_provider and before_paste is not None:
                return await before_paste(watermark)
        token=_POOL_INPUT_MESSAGE.set(msg)
        aim=RECIPIENT.set(self._fixed_recipient(msg, route))
        try:
            confirmed, attempts, proof, watermark, refusal_phase = await self._inject_body(
                tmux, name, body, provider, bool(msg.get("urgent")), target,
                durable_proof=msg.get("_durable_notice_proof") is True or advisor_rule,
                before_paste=prepare if proof_provider or overdue else None, attach=attach,
                preserve_newlines=advisor_rule, recovery_verb=recovery_verb,
            )
        finally:
            RECIPIENT.reset(aim)
            _POOL_INPUT_MESSAGE.reset(token)
        return confirmed, attempts, provider, proof, watermark, refusal_phase

    def _fixed_recipient(self, msg: dict[str, Any], route: dict[str, Any]) -> Recipient:
        """Every key and paste of this delivery reaches the routed session's pane, or nothing."""
        target = str(route["final_target"])
        host, name = self.sessions.split(target)

        def read(conn):
            row = conn.execute(
                "SELECT s.status,s.created_at,g.generation FROM sessions s LEFT JOIN v2_session_generations g "
                "ON g.host=s.host AND g.session_name=s.session_name WHERE s.host=? AND s.session_name=?",
                (host, name)).fetchone()
            return tuple(row) if row is not None else (None, None, None)

        async def look():
            try:
                status, created_at, generation = await self.store.read_feature(read)
            except Exception as exc:  # noqa: BLE001 - no answer means no input
                raise VerbError("paste_failed", "recipient check failed", phase="not_started") from exc
            if status != "open" or (created_at, str(generation or "")) != route["recipient"]:
                raise _recipient_gone(msg, target)
        return Recipient(name, look, lambda: _recipient_gone(msg, target))

    async def _prepare_answer_input(
        self, msg: dict, route: dict, body: str, watermark: EventWatermark,
    ) -> None:
        """Persist possible-input ownership before the single paste, never a sent claim."""
        if watermark.state != "reachable":
            raise VerbError("answer_proof_unavailable", "cannot establish a pre-input USER watermark")
        tell_id = str(msg["tell_id"])
        target = str(route["final_target"])
        if self.capacity_retry is not None and msg.get("_capacity_retry_token") is self.capacity_retry.token:
            await self.capacity_retry.before_input(msg, route, watermark)
        if target != str(route["original_target"]):
            raise VerbError("unknown_session", "answer cannot follow a replacement producer")
        reply = self._tell_reply(tell_id, route, submission_confirmed=False,
            delivery_status="proof_unavailable", submission_attempts=0,
            reason="input_outcome_unknown", confirmation_pending=True)
        reply.update({"action_status": "indeterminate", "action_committed": False,
                      "confirmation_pending": True, "do_not_resubmit": True,
                      "reconcile": "tell_id_evidence_only", **watermark_fields(watermark)})
        delivery = {"tell_id": tell_id, "to_stream_id": target, "text": msg.get("_front_desk_wire", body),
                    "notification_answer_generation": msg["_notification_answer_generation"],
                    "delivery_status": "proof_unavailable", "submission_confirmed": False,
                    "submission_attempts": 0, "delivered_at": None,
                    "request_payload_hash": payload_digest(target, body),
                    **watermark_fields(watermark)}
        delivery.update(self._queue_receipt_fields(msg))
        if msg.get("_outbound_notice_kind") == "spec_completion_subscription":
            delivery.update(subscription_notice_id=msg["_outbound_notice_id"], outbound_notice=True,
                            proof_generation=msg["_notification_answer_generation"])
        if attachment := msg.get("_front_desk_attachment"):
            current = self.sessions.get(target) or {}
            delivery.update(front_desk_attachment=attachment,
                            proof_generation=msg["_notification_answer_generation"],
                            proof_session_created_at=current.get("created_at"))
        if fact := msg.get("_front_desk_delivery"):
            delivery["front_desk_delivery"] = fact
        from outbound_notices import TRACKING_INPUT_TOKEN
        envelope = {"payload_digest": payload_digest(target, body), "reply": reply, "delivery": delivery}
        if callable(msg.get("_thread_work_check")):
            await self.store.put_tell_delivery(tell_id, envelope, thread_work_check=msg["_thread_work_check"])
        elif callable(msg.get("_promise_admission")):
            await self.store.put_tell_delivery(tell_id, envelope, promise_check=msg["_promise_admission"])
        elif "_outcome_claim" in msg:
            await self.store.put_tell_delivery(tell_id, envelope, outcome_token=msg["_outcome_claim"])
        elif msg.get("_tracking_input_token") is TRACKING_INPUT_TOKEN:
            tracking_target = (target, msg["_notification_answer_generation"])
            if msg.get("_tracking_goal_notice") and self.goal_tracking_input is not None:
                async with self.goal_tracking_input() as questions:
                    await self.store.put_tell_delivery(
                        tell_id, envelope, tracking_target=tracking_target, goal_questions=questions)
            else:
                await self.store.put_tell_delivery(tell_id, envelope, tracking_target=tracking_target)
        else:
            await self.store.put_tell_delivery(tell_id, envelope)

    async def _inject_body(
        self, tmux: Any, name: str, body: str, provider: str, urgent: bool, stream_id: str,
        *, durable_proof: bool = False, before_paste: Any = None, preserve_newlines: bool = False,
        recovery_verb: str | None = None, attach=None,
    ) -> tuple[bool, int, EventProof, EventWatermark, str | None]:
        """Paste once; the paste's own Enter is the only submission."""
        # B6: `urgent` is SENDER-chosen — one Escape, then the message. The
        # caller holds the resolved-pane input lock while this entire sequence
        # runs. The baseline is captured after that optional Escape and before
        # the paste, so all proof is anchored to this input region.
        started = time.monotonic()
        # The quick answer. The check that counts comes at the key.
        self.store.agents.check(stream_id)
        before: str | None = None
        if provider == "codex":
            before = await tmux.capture(name)
            await self._assert_codex_pane_input_safe(stream_id, before)
        if urgent and not preserve_newlines:
            async with self._account_input_guard(stream_id,recovery_verb=recovery_verb):
                await press_escape(tmux, name)
            before = None
            if provider == "codex":
                before = await tmux.capture(name)
                await self._assert_codex_pane_input_safe(stream_id, before)
        # A local Claude or Codex seat proves from its transcript (S2 PR 2); every
        # other seat, a remote one included, keeps this baseline.
        local_transcript = provider in ("codex", "claude") and self._ingest_reads(stream_id)
        if not local_transcript:
            before = before if before is not None else await tmux.capture(name)
        proof_provider = provider in SUBMIT_PREDICATES
        watermark = (await self._watermark_before_action(stream_id) if proof_provider
                     else EventWatermark(stream_id, 0, "not_required"))
        if attach is not None:
            wire = attach(watermark)
            durable_proof = durable_proof or wire != body
            body = wire
        if local_transcript and not durable_proof:
            # Tells that wait in _submission_evidence take the send path and
            # bound; durable_proof tells keep submission_proof.wait.
            async def paste(on_enter: Callable[[float], None]) -> None:
                if preserve_newlines:
                    if urgent:
                        await press_escape(tmux, name)
                    await tmux.paste(name, body, preserve_newlines=True, on_enter=on_enter)
                else:
                    await tmux.paste(name, body, on_enter=on_enter)

            confirmed, _pasted, _queued = await self._transcript_submit(
                stream_id, body, started, paste,
                self._account_input_guard(stream_id, claim=True, execution=preserve_newlines, recovery_verb=recovery_verb),
                lambda proof: self._submission_evidence(
                    tmux, name, body, provider, stream_id=stream_id, watermark=watermark.daemon_seq,
                    transcript=proof),
                before_paste=(lambda: before_paste(watermark)) if before_paste is not None else None)
            proof = EventProof("proven" if confirmed else "pending", stream_id, watermark.daemon_seq)
            return confirmed, 1, proof, watermark, None
        async with self._account_input_guard(stream_id, claim=True, execution=preserve_newlines, recovery_verb=recovery_verb):
            msg = _POOL_INPUT_MESSAGE.get()
            staged = msg and callable(msg.get("_thread_work_check"))
            if not staged and before_paste is not None and isinstance(replacement := await before_paste(watermark), str):
                body = replacement
            if staged:
                # Commit the check and tell reservation together after load-buffer.
                # A refusal leaves neither an input nor a possible-input receipt.
                async def reserve():
                    await before_paste(watermark)
                try:
                    await tmux.paste(name, body, before_body=reserve)
                except _RestageNotice as retry:
                    body, = retry.args
                    await tmux.paste(name, body, before_body=reserve)
            elif msg and callable(msg.get("_promise_admission")):
                await msg["_promise_paste"](msg, tmux, name, body)
            elif preserve_newlines:
                if urgent:
                    await press_escape(tmux, name)
                await tmux.paste(name, body, preserve_newlines=True)
            else:
                await tmux.paste(name, body)
        if not proof_provider:
            confirmed = await self.spawnctl._await_marker(
                name, receipt_needle(body), RECEIPT_TIMEOUT_S, since=before, tmux=tmux,
            )
            proof = EventProof("proven" if confirmed else "pending", stream_id, 0)
            return confirmed, 1, proof, watermark, None
        if durable_proof:
            proof = await self._durable_submission_evidence(
                stream_id, body, watermark=watermark,
            )
            confirmed = proof.proven
        else:
            confirmed = await self._submission_evidence(
                tmux, name, body, provider, baseline=before, stream_id=stream_id,
                watermark=watermark.daemon_seq,
            )
            proof = EventProof("proven" if confirmed else "pending", stream_id, watermark.daemon_seq)
        # Tmux.paste issued the one Enter. A pending proof is reported as is;
        # there is no Enter-only retry (S2).
        return confirmed, 1, proof, watermark, None

    async def _submission_evidence(
        self,
        tmux: Any,
        name: str,
        body: str,
        provider: str,
        *,
        baseline: str | None = None,
        stream_id: str = "",
        watermark: int = 0,
        observation: list[str] | None = None,
        transcript: "_TranscriptProof | None" = None,
    ) -> bool:
        """Existing general send/tell pane receipt seam (not item4 authority).

        With `transcript` (a local Claude or Codex send or tell, S2 PR 2) it
        reads no pane: the queue map, then the post-watermark event tail."""
        if transcript is not None:
            return await self._transcript_evidence(stream_id, body, watermark, transcript)
        submitted = SUBMIT_PREDICATES[provider]
        deadline = time.monotonic() + SUBMISSION_EVIDENCE_TIMEOUT_S
        while True:
            pane = await tmux.capture(name)
            if observation is not None:
                observation[:] = [pane]
            if (
                submission_proven_after(pane, baseline, body, provider)
                if baseline is not None
                else submitted(pane, body)
            ):
                return True
            # Positive durable-event proof of native-queue/submission acceptance.
            # For claude this matches the native queued-command USER event
            # (claude_jsonl_norm subtype queued-command), the direct analogue of
            # codex's native-queue proof — a genuinely-queued message becomes a
            # confirmed landing rather than an inferred committed_pending_proof.
            final = time.monotonic() >= deadline
            if provider in ("codex", "claude") and await self._submission_event_proven(
                stream_id, body, watermark, final=final,
            ):
                return True
            if time.monotonic() >= deadline:
                return not final and provider in ("codex", "claude") and await self._submission_event_proven(
                    stream_id, body, watermark)
            await asyncio.sleep(SUBMISSION_EVIDENCE_POLL_S)

    def _ingest_reads(self, stream_id: str) -> bool:
        """This daemon's ingest reads the seat's transcript: its host is the local
        ingest host. A remote seat feeds no queue map and gets no hint, and with
        no ingest (--disable-ingest) no seat is read (S2 PR 2)."""
        ingest = self.ingest
        return ingest is not None and bool(stream_id) and self.sessions.split(stream_id)[0] == ingest.local_host

    async def _transcript_submit(
        self, stream_id: str, body: str, started: float | None,
        paste: Callable[[Callable[[float], None]], Awaitable[Any]], guard: Any,
        evidence: Callable[["_TranscriptProof"], Awaitable[bool]], *, before_paste: Any = None,
    ) -> tuple[bool, Any, bool]:
        """One Claude or Codex submission proven from the transcript (S2 PR 2).

        Watch the queue map for this wire (a late enqueue is not promoted while a
        waiter can still claim it); snapshot it just before the paste, so only
        entries ingested after count; ask the ingest task for a priority visit of
        a local seat; then `evidence(proof)` (`_submission_evidence`) reads the
        map and the post-watermark event tail until the later of the start-based
        bound and the post-Enter floor. Returns (confirmed, paste result, queued)."""
        proof = _TranscriptProof(
            deadline=(time.monotonic() if started is None else started) + TRANSCRIPT_PROOF_BOUND_S)

        def record_enter(entered_at: float) -> None:
            proof.deadline = max(proof.deadline, entered_at + TRANSCRIPT_PROOF_POST_ENTER_FLOOR_S)

        queue_map, ingest = (self.queue_map if stream_id else None), self.ingest
        if queue_map is not None:
            queue_map.watch(stream_id, body)
        try:
            async with guard:
                if before_paste is not None:
                    await before_paste()
                if queue_map is not None:
                    proof.snapshot = queue_map.snapshot(stream_id)
                pasted = await paste(record_enter)
            row = self.sessions.get(stream_id)
            if ingest is not None and isinstance(row, dict) and self._ingest_reads(stream_id):
                key = (stream_id, ingest.generation_of(row))
                if ingest.hint(*key, proof.deadline):  # refused at the cap: nothing to release
                    proof.hint = key
            return await evidence(proof), pasted, proof.queued
        finally:
            # No await between the waiter's last claim and this release.
            if queue_map is not None:
                queue_map.unwatch(stream_id, body)
            if proof.hint is not None:
                ingest.unhint(*proof.hint)

    async def _transcript_evidence(
        self, stream_id: str, body: str, watermark: int, proof: "_TranscriptProof",
    ) -> bool:
        wake, queue_map = self.proof_wake, self.queue_map
        seen = wake.subscribe(stream_id) if wake is not None and stream_id else None
        try:
            while True:
                if (queue_map is not None and proof.snapshot is not None
                        and queue_map.claim(stream_id, body, proof.snapshot)):
                    proof.queued = True
                    return True
                final = time.monotonic() >= proof.deadline
                if await self._submission_event_proven(stream_id, body, watermark, final=final):
                    return True
                remaining = proof.deadline - time.monotonic()
                if remaining <= 0 and not final:
                    continue
                if remaining <= 0:
                    # A last map check, released with no await in between.
                    if (queue_map is not None and proof.snapshot is not None
                            and queue_map.claim(stream_id, body, proof.snapshot)):
                        proof.queued = True
                        return True
                    return False
                step = min(SUBMISSION_EVIDENCE_POLL_S, remaining)
                if seen is None:
                    await asyncio.sleep(step)
                else:
                    seen = await wake.wait(stream_id, seen, step)
        finally:
            if seen is not None:
                wake.unsubscribe(stream_id)

    def promote_queued_send(self, stream_id: str, request_id: str) -> None:
        """A send's enqueue arrived after its waiter returned: promote its pending
        receipt to landed + provider_queued in the background (S2 PR 2)."""
        async def promote() -> None:
            try:
                receipt = await self.store.promote_send_receipt_queued(stream_id, request_id)
                # The echo was stamped while pending, so push the landing as the
                # durable receipt frame a client lookup would have read. No
                # top-level request_id: it could settle the send's own pending RPC.
                if receipt is not None and self.broadcast is not None:
                    await self.broadcast({"type": "send.receipt.get.ok", "stream_id": stream_id,
                                          "found": True, "receipts": [receipt]})
            except Exception as exc:  # noqa: BLE001 - background evidence only
                log.warning("late enqueue promotion failed stream=%s: %s", stream_id, type(exc).__name__)
        task = asyncio.get_running_loop().create_task(promote())
        self._background_promotions.add(task)
        task.add_done_callback(self._background_promotions.discard)

    async def _durable_submission_evidence(
        self, stream_id: str, body: str, *, watermark: EventWatermark,
    ) -> EventProof:
        """Item4 authority: one exact post-watermark durable USER event."""
        return await self.submission_proof.wait(
            stream_id,
            expected_text=body,
            watermark=watermark,
            timeout_s=PROOF_FAST_WAIT_S,
        )

    async def _submission_watermark(self, stream_id: str) -> int:
        """Snapshot the highest durable event sequence visible before one paste."""
        return await self.store.fetch_session_event_watermark(stream_id)

    @staticmethod
    def _daemon_seq(event: dict[str, Any]) -> int:
        try:
            return max(0, int(event.get("daemon_seq") or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _tail_event_matches_submission(event: dict[str, Any], stream_id: str, body: str) -> bool:
        if str(event.get("stream_id") or "") != stream_id:
            return False
        if event.get("kind") == "SYSTEM":
            return system_submission_matches(event, body)
        if str(event.get("kind") or "") not in {"USER", "TELL"}:
            return False
        stripped = strip_peer_delivery_envelope(body)
        if "provider_text_digest" in event:
            # Ingest digests the text it saw: the bare payload, or the whole
            # enveloped wire when Claude queued the send (S2 (c)).
            return submission_text_matches(event, stripped) or (
                stripped != body and submission_text_matches(event, body))
        text = event.get("text")
        if not isinstance(text, str):
            return False
        # The normalizer stores only the header-stripped payload, so compare the
        # stripped body (a bare body is returned unchanged) to keep proof matching.
        # A queued-command event keeps the envelope, so it compares the wire.
        raw = event.get("raw")
        queued = isinstance(raw, dict) and raw.get("subtype") == "queued-command"
        if not (_same_submission_prompt(stripped, text)
                or (queued and _same_submission_prompt(body, text))):
            return False
        return all(token in text for token in _NOTICE_TOKEN_RE.findall(body))

    async def _submission_event_proven(
        self, stream_id: str, body: str, watermark: int, *, final: bool = True,
    ) -> bool:
        """Preserved non-item4 general send/tell event receipt seam."""
        if not stream_id:
            return False
        send_proof = {}
        if isinstance(timing := request_timing.get(), SendAttempt):
            timing.proof_polls += 1
            source = getattr(timing, "physical_send", None)
            if source is not None:
                send_proof["physical_send"] = (*source, body)

        def matching(tail: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [event for event in tail
                if self._daemon_seq(event) > watermark
                and self._tail_event_matches_submission(event, stream_id, body)]
        matches = matching(await proof_tail(
            self.store, stream_id, final=final, ends=lambda tail: bool(matching(tail)),
            limit=500, after_daemon_seq=watermark, **send_proof,
        ))
        system_matches = [event for event in matches if event.get("kind") == "SYSTEM"]
        if system_matches:
            return len(system_matches) == 1
        if send_proof:
            for event in matches:
                if event.get("kind") == "USER" and (event.get("raw") or {}).get("subtype") != "queued-command":
                    timing.owned_user_anchor = event["daemon_seq"]
                    break
        return bool(matches)


    # -- send --------------------------------------------------------------

    async def _assert_claude_send_ready(self, route: dict[str, Any], *, locked=None) -> None:
        """Early V2 admission does not authorize input before bootstrap readiness.

        `locked` is `(row,)` when the caller read the row under its lifecycle and pane locks."""
        target = str(route["final_target"])
        host, name = self.sessions.split(target)
        row = locked[0] if locked is not None else await self.store.fetch_session(host, name)
        if row is None:
            row = self.sessions.get(target)
        if (row or {}).get("provider") == "claude" and (row or {}).get("bootstrap_state") in {
            "queued", "starting", "failed",
        }:
            raise VerbError(
                "bootstrap_not_ready", "Claude session is not ready for input",
                phase="not_started", action_committed=False, confirmation_pending=False,
                target_stream_id=target,
            )

    async def _prepare_send_plan(self, msg: dict[str, Any]) -> SendPlan:
        """Prepare the canonical text-or-attachments plan without pane I/O."""
        from provider_accounts import AccountError, reject_overrides
        try:
            reject_overrides(msg)
        except AccountError as exc:
            raise VerbError(str(exc), str(exc), **exc.context) from None
        route = await self._resolve_route(msg, verb="send")
        await self._assert_claude_send_ready(route)
        raw_body = msg.get("message") if "message" in msg else msg.get("text")
        body = "" if raw_body is None else str(raw_body)
        if msg.get("sanitize"):
            body = sanitize_injectable(body)

        # This check is deliberately before attachment validation/materialization
        # and before the first receipt acceptance: a reset command must not turn
        # into any transport or pane action while an agent-originated reset is
        # being rejected.
        await self._assert_codex_input_allowed(route, body, msg)

        raw_attachments = msg.get("attachments")
        videos = getattr(self.store, "chat_videos", None)
        film = videos and videos.operator.video(raw_attachments)
        if film:
            if not (msg.get("_video_sender") or msg.get("_assistant_composite_backend_dispatch")):
                raise VerbError("operator_video_sender_unverified", "The sender has changed.")
            if route["forwarded"]:
                raise VerbError("chat_video_other_chat", "A video cannot be forwarded.")
            attachments = raw_attachments
        elif raw_attachments is None or raw_attachments == []:
            attachments: list[dict] = []
        elif operator_documents.has_documents(raw_attachments):
            attachments = await self._document_send_attachments(msg, route, raw_attachments)
        else:
            try:
                attachments = validate_send_attachments(raw_attachments)
            except AttachmentValidationError as exc:
                raise VerbError("attachment_invalid", str(exc)) from exc

        if msg.get("sanitize") and not body.strip() and not attachments:
            raise VerbError("bad_request", "message is empty after sanitize")
        if not body.strip() and not attachments:
            raise VerbError("bad_request", "message is required")
        display_text = body.strip() if attachments and not film else body
        # Stamp wire_text only; display_text stays the operator-visible payload.
        # Attachments re-derive wire_text in _materialize_send_plan (re-stamped there).
        send_anchor = str(msg.get("request_id") or msg.get("msg_id") or "send")
        meta = normalize_send_meta(msg.get("meta"))
        origin = msg.get("_direct_input_origin")
        auth = msg.get("_auth_context") or {}
        if isinstance(origin, dict) and auth.get("token_verified") is True:
            actor = origin.get("actor_stream_id")
            generation = origin.get("actor_generation")
            producer = origin.get("producer")
            if (actor == auth.get("stream_id") == route["final_target"]
                    and generation and generation == auth.get("session_generation")
                    and isinstance(producer, str) and producer):
                meta["_direct_input_origin"] = {"producer": producer, "actor_stream_id": actor,
                                                "actor_generation": generation}
        context = meta.get("voice", {}).get("context_v1")
        if context is not None:
            log.info("subsystem=voice bug_ref=voice_everywhere_context stage=send_prepared visits=%d truncated=%s",
                     len(context["visits"]), context.get("truncated", False))
        wire_body = body + voice_context_dispatch_block(context)
        if auth.get("service_authenticated") and (auth.get("home_opening") or auth.get("home_forward")):
            field = "home_opening" if auth.get("home_opening") else "home_forward"
            meta["_" + field] = auth[field][1]
            if hint := auth.get("home_context"):
                meta["_home_context"] = hint
                wire_body += hint
            display_text = body
        _, actor, trusted = self._send_provenance(msg)
        if trusted and str(actor).startswith("operator:") and not msg.get("_assistant_composite_backend_dispatch"):
            # A thread's own message keeps its thread as its stream in the chat that receives it.
            stream = msg.get("_message_stream") or str(route["final_target"])
            if block := summary_request_block(display_text, message_reference(stream, send_anchor), self.store.summary_rule):
                from store import _send_wire_digest
                # A resend has its own request ID, so its claim compares the text without the block.
                meta["_summary_request"] = {"block": block, "payload_digest": _send_wire_digest(wire_body), "stream": stream}
                wire_body += block
        assert_injectable(wire_body)
        ingress = self._operator_ingress(auth)
        if ingress is not None:
            # Server-derived proof that the operator sent this input; a relayed chat
            # answer cites it as its source (spec_pentacle__chat_answer_dependency_2026_12).
            meta["operator_ingress"] = ingress
        return SendPlan(
            message=msg,
            route=route,
            body=body,
            display_text=display_text,
            attachments=attachments,
            wire_text=self._peer_delivery_wire(msg, "send", send_anchor, wire_body),
            optimistic_id=str(msg.get("optimistic_id") or "").strip() or None,
            meta=meta,
        )

    async def _document_send_attachments(self, msg: dict[str, Any], route: dict[str, Any], raw: list) -> list[dict]:
        """Check the switch and who sends a document every time a descriptor is used.

        The service's own continuation (the backend marker) refuses, in order:
        a malformed list (attachment_invalid), the switch off
        (operator_documents_disabled), then a route proof that is missing,
        unreadable, not admitted by an operator or not the same list
        (operator_document_sender_unverified). send_assistant_backend returns
        the last two as not_landed, so the route ends failed, and route.resolve
        refuses to turn that route into a new intent.

        A request id belongs to its first admitted payload: the first receipt
        the claim wrote under the claim's key; a refusal recorded before the
        input was examined admits nothing. For the plain operator of that
        receipt the order is the switch, then send_request_conflict for a
        changed list, else the stored list. Any other sender, and any id with
        no admitted payload, goes through the arrival checks (shape, switch,
        sender, upload record). Another plain operator whose own upload passes
        them gets send_request_conflict when the id is already retained; two
        arrivals that race are coalesced by the store's existing rule as for
        any send. In neither case is the other's document used. Bytes are
        re-checked by hash when they are staged.
        """
        auth = msg.get("_auth_context")
        try:
            if msg.get("_assistant_composite_backend_dispatch") is True:
                stored = operator_documents.validate_stored(raw, validate_send_attachments)
                if not operator_documents.enabled():
                    raise operator_documents.DocumentError(
                        operator_documents.DISABLED, "documents are not enabled on this daemon")
                admitted = await self.store.find_assistant_composite_route_by_dispatch(str(msg.get("request_id") or ""))
                try:
                    proof = None if admitted is None else operator_documents.validate_stored(
                        json.loads(admitted.get("attachments_json") or "[]"), validate_send_attachments)
                except (TypeError, ValueError):
                    proof = None
                if (proof != stored or admitted is None
                        or not operator_documents.operator_actor(admitted.get("actor_stream_id"))):
                    raise operator_documents.DocumentError(
                        operator_documents.SENDER_UNVERIFIED, "no operator admitted this document")
                return stored
            request = str(msg.get("request_id") or "")
            first = await self.store.first_send_attachments(str(route["final_target"]), request) if request else None
            if first is not None and operator_documents.same_sender(first, auth):
                if not operator_documents.enabled():
                    raise operator_documents.DocumentError(
                        operator_documents.DISABLED, "documents are not enabled on this daemon")
                if not first["attachments"]:
                    raise operator_documents.DocumentError(
                        operator_documents.REQUEST_CONFLICT, "request_id already retained with a different send payload")
                stored = operator_documents.validate_stored(first["attachments"], validate_send_attachments)
                if not operator_documents.same_list(raw, stored, validate_send_attachments):
                    raise operator_documents.DocumentError(
                        operator_documents.REQUEST_CONFLICT, "request_id already retained with a different send payload")
                return stored
            resolved = await operator_documents.resolve_arrival(
                raw, auth=auth, attachment_store=self.store, validate_images=validate_send_attachments)
            if first is not None:
                raise operator_documents.DocumentError(
                    operator_documents.REQUEST_CONFLICT, "request_id already retained with a different send payload")
            return resolved
        except operator_documents.DocumentError as exc:
            raise VerbError(exc.code, str(exc)) from exc
        except AttachmentValidationError as exc:
            raise VerbError("attachment_invalid", str(exc)) from exc

    async def stage_attachments(self, target: str, attachments: list[dict]) -> list[str]:
        """Place saved files on the target's host. The paths depend only on the content."""
        host, _ = self.sessions.split(target)
        tmux = self.hosts.tmux_for(host) if self.hosts is not None else self.spawnctl.tmux
        try:
            return await self.attachment_materializer.materialize(
                attachments, self.blob_store, host=host, tmux=tmux, hosts=self.hosts,
            )
        except AttachmentStageError as exc:
            raise VerbError("attachment_stage_failed", str(exc)) from exc
        except AttachmentFetchError as exc:
            raise VerbError("attachment_fetch_failed", str(exc)) from exc

    async def _materialize_send_plan(self, plan: SendPlan) -> SendPlan:
        """Materialize and stage every attachment before the first paste."""
        if not plan.attachments:
            return plan
        if locator := plan.message.get("_media_locator"):
            caption = plan.display_text
            wire = self.store.chat_videos.operator.command(locator) + ("\n" + caption if caption else "")
            wire = self._peer_delivery_wire(plan.message, "send", plan.message["request_id"], wire)
            assert_injectable(wire)
            # Preserve the admission wire so the caller records the materialized wire before paste.
            return replace(plan, wire_text=wire)
        paths = await self.stage_attachments(str(plan.route["final_target"]), plan.attachments)
        wire_text = build_attachment_inject_text(
            paths, plan.display_text, exact="_home_opening" in plan.meta or "_home_forward" in plan.meta,
            documents=operator_documents.has_documents(plan.attachments))
        wire_text += voice_context_dispatch_block(plan.meta.get("voice", {}).get("context_v1"))
        wire_text += plan.meta.get("_home_context", "")
        wire_text += plan.meta.get("_summary_request", {}).get("block", "")
        send_anchor = str(plan.message.get("request_id") or plan.message.get("msg_id") or "send")
        wire_text = self._peer_delivery_wire(plan.message, "send", send_anchor, wire_text)
        assert_injectable(wire_text)
        return SendPlan(
            message=plan.message,
            route=plan.route,
            body=plan.body,
            display_text=plan.display_text,
            attachments=plan.attachments,
            wire_text=wire_text,
            optimistic_id=plan.optimistic_id,
            meta=plan.meta,
            lifecycle=plan.lifecycle,
        )

    async def _send_enter(self, tmux: Any, name: str) -> str | None:
        """Issue the one allowed Enter-only retry, never a second paste."""
        try:
            sender = getattr(tmux, "send_enter", None)
            if callable(sender):
                return await sender(name)
            rc, output = await tmux.run("send-keys", "-t", _input_target(name), "Enter")
            if rc != 0:
                raise VerbError("paste_failed", output.strip() or "send-keys Enter failed")
            return None
        except VerbError as exc:
            # The text is already in the pane, also when its session is gone by now.
            exc.extra["phase"] = "enter_failed"
            raise
        except Exception as exc:  # noqa: BLE001 - public send error is stable
            raise VerbError("paste_failed", str(exc), phase="enter_failed") from exc

    async def _pool_ingress(self,target,message):
        runtime=getattr(self,"account_runtime",None)
        if runtime is None: return
        from provider_accounts import AccountError
        try:
            reason=await runtime.cap_ingress(*self.sessions.split(target),message)
            if reason=="direct_operator_order": message["_pool_input_reason"]=reason
            return reason
        except AccountError as exc:
            if str(exc) in {"pool_blocked", "pool_at_cap"}:
                await runtime.record_pool_input_refusal(message, exc)
            raise VerbError(str(exc), exc.detail, phase="not_started", **exc.context) from None

    async def _pool_tell_refusal(self,msg,tell_id,route,digest,exc):
        reply={"type":"tell.error","error_code":exc.code,"error":str(exc),"tell_id":tell_id,
               "to_stream_id":route["final_target"],"delivery_status":"not_landed",**exc.extra}
        await self.store.put_tell_delivery(tell_id,{"payload_digest":digest,"reply":reply,
            "delivery":{"tell_id":tell_id,"to_stream_id":route["final_target"],"text":"",
                        "delivery_status":"not_landed","submission_confirmed":False,"reason":exc.code,
                        **({"notification_answer_generation":msg["_notification_answer_generation"]}
                           if callable(msg.get("_promise_admission")) else {})}})
        return reply

    @asynccontextmanager
    async def _account_input_guard(self,target,*,phase="not_started",claim=False,execution=False,
                                  recovery_verb=None):
        runtime=getattr(self,"account_runtime",None)
        if runtime is None and not execution:
            yield
            return
        from provider_accounts import AccountError
        host,name=self.sessions.split(target)
        try:
            account_guard=nullcontext()
            if runtime is not None:
                held=_LOCKED_ROW.get() or ()
                row=held[0][1] if held and held[0][0]==target else await self.store.fetch_session(host,name)
                account_guard=runtime.input_guard(row or {},message=_POOL_INPUT_MESSAGE.get(),phase=phase,
                                                  claim=claim,recovery_verb=recovery_verb)
            # Provider preparation precedes this fence. Hold the graph only for
            # one physical action, never submission evidence or an Enter wait.
            async with account_guard, (self.sessions._graph_lock if execution else nullcontext()):
                yield
        except AccountError as exc:
            if runtime is not None and str(exc) in {"pool_blocked", "pool_at_cap"}:
                await runtime.record_pool_input_refusal(_POOL_INPUT_MESSAGE.get() or {}, exc)
            if str(exc)=="provider_cli_input_maintenance" and phase!="not_started":
                exc.context.update(delivery="pasted_unsubmitted",attempts=1,action_committed=True,
                                   confirmation_pending=True,do_not_resubmit=True)
            raise VerbError(str(exc), exc.detail, phase=phase, **exc.context) from None

    async def _attempt_send_delivery(self, plan: SendPlan) -> tuple[bool, int, str, str | None]:
        token=_POOL_INPUT_MESSAGE.set(plan.message)
        aim=RECIPIENT.set(self._fixed_recipient(plan.message, plan.route))
        try: return await self._attempt_send_delivery_bound(plan)
        finally:
            RECIPIENT.reset(aim)
            _POOL_INPUT_MESSAGE.reset(token)

    @staticmethod
    def _assert_fallback_retry_composer(
        target: str, provider: str, body: str, observation: list[str],
    ) -> None:
        pane = observation[-1] if observation else ""
        draft = DRAFT_PREDICATES.get(provider)
        if not (pane and draft and draft(pane, body)):
            raise VerbError("paste_failed", "Retry composer is unproven", phase="enter_failed")

    async def _attempt_send_delivery_bound(self, plan: SendPlan) -> tuple[bool, int, str, str | None]:
        """Submit one prepared plan: one paste and its Enter.

        Claude and Codex get no Enter-only retry and no draft check (S2): proof
        comes from the pane predicate or the transcript, else the reply stays
        committed_pending_proof. Other providers keep their one retry.
        A local Claude or Codex seat proves from its transcript instead (queue map
        or event, within the start-based bound with a post-Enter floor)."""
        if isinstance(timing := request_timing.get(), SendAttempt):
            measure = timing.measure
        else:
            async def measure(_field, action, *args, **kwargs):
                return await action(*args, **kwargs)

        target = str(plan.route["final_target"])
        host, name = self.sessions.split(target)
        row = self.sessions.get(target) or await self.store.fetch_session(host, name)
        provider = str((row or {}).get("provider") or "")
        if plan.message.get("_thread_public_delivery") is not None and provider not in {"codex", "claude"}:
            raise VerbError("thread_public_append_provider_unsupported", "Thread input provider is unsupported", phase="not_started")
        tmux = self.hosts.tmux_for(host) if self.hosts is not None else self.spawnctl.tmux
        entered = False
        media = "_media_locator" in plan.message

        @asynccontextmanager
        async def input_guard(**kwargs):
            nonlocal entered
            async with self._account_input_guard(target, execution=True, **kwargs):
                if plan.qa_commission is not None:
                    await qa_dispatch.start_existing_review(
                        self.store, plan.message, target, plan.qa_commission, continuing=entered)
                    entered = True
                if chat := plan.meta.get("_registered_chat"):
                    self.store.registered_chat.check_operator(self, plan.message["_auth_context"], chat)
                # The first paste checks after staging. An Enter-only retry still needs its own check.
                if media and kwargs.get("phase") == "enter_failed":
                    await self.store.chat_videos.operator.before_input(plan)
                yield

        before: str | None = None
        if provider == "codex":
            before = await tmux.capture(name)
            await self._assert_codex_pane_input_safe(target, before)
        if plan.message.get("urgent"):
            async with input_guard(recovery_verb="send"):
                await press_escape(tmux, name)
            before = None
            if provider == "codex":
                before = await tmux.capture(name)
                await self._assert_codex_pane_input_safe(target, before)

        plan.codex_before = before
        # A local Claude or Codex seat proves from its transcript; every other
        # seat, a remote one included, keeps the pane baseline (S2 PR 2).
        plan.use_transcript_proof = provider in ("codex", "claude") and self._ingest_reads(target)
        if not plan.use_transcript_proof:
            before = before if before is not None else await tmux.capture(name)
        async def before_body():
            if plan.receiver is not None:
                await plan.receiver.arm()
            if chat := plan.meta.get("_registered_chat"):
                self.store.registered_chat.check_operator(self, plan.message["_auth_context"], chat)
            auth = plan.message.get("_auth_context") or {}
            if opening := auth.get("home_opening") or auth.get("home_forward"):
                # The Home opening rechecks its claim, generation and first position at the pane.
                try:
                    await self.store.read_history(lambda c: opening[0](c, target, plan.message["request_id"]))
                except ValueError as exc:
                    # Only the Home guard's own refusal. It runs before paste-buffer, so nothing reached the pane.
                    if not str(exc).startswith("home_discussion_"):
                        raise
                    raise VerbError(str(exc), str(exc), phase="not_started") from None
            if media:
                # Only activate retrieval once staging has finished and the pane is still eligible.
                try:
                    await self.store.chat_videos.operator.before_input(plan)
                except VerbError as exc:
                    exc.extra["phase"] = "not_started"
                    raise
            if chat:
                plan.chat_paste_possible = True

        # load-buffer can yield after the account guard. Recheck just before paste-buffer.
        staged = ({"before_body": before_body}
                  if media or plan.receiver is not None or plan.meta.get("_registered_chat") or "_home_opening" in plan.meta else {})
        observation: list[str] = []
        if provider not in SUBMIT_PREDICATES:
            async with input_guard(claim=True, recovery_verb="send"):
                pane_mode_reason = await measure("paste_ms", tmux.paste, name, plan.wire_text, **staged)
            confirmed = await measure("proof_poll_ms", self.spawnctl._await_marker,
                name, receipt_needle(plan.wire_text), RECEIPT_TIMEOUT_S, since=before, tmux=tmux, observation=observation,
            )
            if confirmed:
                return True, 1, provider, None
            self._assert_fallback_retry_composer(target, provider, plan.wire_text, observation)
            async with input_guard(phase="enter_failed"):
                enter_mode_reason = await self._send_enter(tmux, name)
            confirmed = await measure("proof_poll_ms", self.spawnctl._await_marker,
                name, receipt_needle(plan.wire_text), RECEIPT_TIMEOUT_S, since=before, tmux=tmux,
            )
            return confirmed, 2, provider, pane_mode_reason or enter_mode_reason

        watermark = 0
        if provider in ("codex", "claude"):
            # One watermark per send: _submit_send_plan persisted it to _input_proof.
            persisted = plan.meta.get("_input_proof") or {}
            watermark = (int(persisted.get("proof_watermark") or 0)
                         if persisted.get("proof_watermark_state") == "reachable"
                         else await self._submission_watermark(target))

        async def submit_once(on_enter=None):
            options = {"on_enter": on_enter} if on_enter is not None else {}
            result = await measure("paste_ms", tmux.paste, name, plan.wire_text, **staged, **options)
            if plan.receiver is not None:
                await plan.receiver.release()
            if plan.opening_fences is not None:
                # Proof can lag Enter. Do not block subsequent ordinary input.
                await plan.opening_fences.aclose()
            return result

        if plan.use_transcript_proof:
            confirmed, pane_mode_reason, plan.queued_proof = await self._transcript_submit(
                target, plan.wire_text, getattr(timing, "started", None),
                submit_once,
                input_guard(claim=True, recovery_verb="send"),
                lambda proof: measure("proof_poll_ms", self._submission_evidence, tmux, name, plan.wire_text,
                                      provider, stream_id=target, watermark=watermark, transcript=proof))
            return confirmed, 1, provider, None if confirmed else pane_mode_reason
        async with input_guard(claim=True, recovery_verb="send"):
            pane_mode_reason = await submit_once()
        confirmed = await measure("proof_poll_ms", self._submission_evidence,
            tmux, name, plan.wire_text, provider, baseline=before,
            stream_id=target, watermark=watermark,
            **({"observation": observation} if provider not in ("claude", "codex") else {}),
        )
        if confirmed:
            return True, 1, provider, None
        if provider in ("claude", "codex"):
            return False, 1, provider, pane_mode_reason
        self._assert_fallback_retry_composer(target, provider, plan.wire_text, observation)
        async with input_guard(phase="enter_failed"):
            enter_mode_reason = await self._send_enter(tmux, name)
        confirmed = await measure("proof_poll_ms", self._submission_evidence,
            tmux, name, plan.wire_text, provider, baseline=before,
        )
        if confirmed:
            return True, 2, provider, None
        return False, 2, provider, pane_mode_reason or enter_mode_reason

    async def _append_send_receipt(
        self,
        plan: SendPlan,
        *,
        request_id: str,
        receipt_id: str,
        state: str,
        delivery: str,
        submission_confirmed: bool,
        reason: str | None = None,
        attempts: int | None = None,
    ) -> dict[str, Any]:
        """Append the receipt record; nothing in this lane updates a prior row."""
        from_stream_id, actor_stream_id, actor_trusted = self._send_provenance(plan.message)
        from account_pool_control import operator
        if operator(plan.message.get("_auth_context") or {}):
            plan.meta["pool_input"]={"reason":"direct_operator_order","wire_text":plan.wire_text}
        choice_route = None
        if (reason == "choice_list_open" and plan.message.get("_assistant_composite_backend_dispatch") is True
                and plan.message.get("_desk_choice_route")):
            choice_route = (plan.message["_desk_choice_route"], plan.message["_assistant_expected_generation"])
        return await self.store.append_send_receipt(
            to_stream_id=str(plan.route["final_target"]),
            request_id=request_id,
            receipt_id=receipt_id,
            state=state,
            wire_text=plan.wire_text,
            display_text=plan.display_text,
            attachments=plan.attachments,
            delivery=delivery,
            submission_confirmed=submission_confirmed,
            optimistic_id=plan.optimistic_id,
            reason=reason,
            attempts=attempts,
            from_stream_id=from_stream_id,
            actor_stream_id=actor_stream_id,
            actor_trusted=actor_trusted,
            meta_json=json.dumps(plan.meta, separators=(",", ":"), sort_keys=True),
            alias_binding=plan.message.get("_assistant_alias_binding"),
            choice_route=choice_route,
        )

    async def _send_result(
        self,
        plan: SendPlan,
        *,
        request_id: str,
        receipt_id: str,
        state: str,
        delivery: str,
        submission_confirmed: bool,
        reason: str | None = None,
        attempts: int | None = None,
        action_committed: bool = False,
        confirmation_pending: bool = False,
        provider_queued: bool = False,
        phase: str | None = None,
        projection: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if projection is None:
            projection = await self._append_send_receipt(
                plan, request_id=request_id, receipt_id=receipt_id, state=state, delivery=delivery,
                submission_confirmed=submission_confirmed, reason=reason, attempts=attempts,
            )
        if projection.get("reason") == SWEPT_REASON:
            # The seat closed in the proof window and the sweep already told the sender.
            state = delivery = "not_landed"
            submission_confirmed, reason, provider_queued = False, SWEPT_REASON, False
            confirmation_pending = False
        elif delivery == COMMITTED_PENDING_PROOF and projection.get("submission_confirmed"):
            state = delivery = "landed"
            submission_confirmed, reason = True, projection.get("reason")
            confirmation_pending = False
        elif delivery == "landed" and projection.get("delivery") == COMMITTED_PENDING_PROOF:
            state, delivery = "accepted", COMMITTED_PENDING_PROOF
            submission_confirmed, reason = False, projection.get("reason")
            action_committed = confirmation_pending = True
        target = str(plan.route["final_target"])
        host, name = self.sessions.split(target)
        result: dict[str, Any] = {
            "type": "send.result", "host": host, "session_name": name,
            "msg_id": plan.message.get("msg_id"), "to_stream_id": target,
            "original_target": plan.route["original_target"],
            "forwarded": plan.route["forwarded"], "hops": plan.route["hops"],
            "receipt_id": receipt_id, "delivery": delivery,
            "submission_confirmed": submission_confirmed,
        }
        if plan.qa_commission and plan.qa_commission.get("decision_id"):
            result["model_routing"] = {key: plan.qa_commission[key] for key in ("decision_id", "revision")}
        if delivery == COMMITTED_PENDING_PROOF:
            # Installed clients recognize accepted state while retaining the
            # canonical delivery's pending-proof and do-not-resubmit semantics.
            result["state"] = state
        if submission_confirmed and attempts is not None:
            result["attempt"] = attempts
        elif attempts is not None:
            result["attempts"] = attempts
        if reason:
            result["reason"] = reason
        if phase:
            result["phase"] = phase
        if reason in HELD_INPUT and plan.meta.get("input_refusal"):
            result["error"] = plan.meta["input_refusal"]
        from account_pool_control import POOL_ERRORS
        if reason in POOL_ERRORS:
            result.update(plan.meta.get("pool_refusal",{}))
            result.update(error_code=reason,retryable=False,nonretryable=True,do_not_retry=True,
                          queued_for_redelivery=False,phase="not_started")
        if provider_queued:
            result["provider_queued"] = True
        if action_committed:
            result.update({
                "action_status": "committed",
                "confirmation_status": "pending" if confirmation_pending else "confirmed",
                "action_committed": True,
                "confirmation_pending": confirmation_pending,
            })
            if confirmation_pending:
                result.update({
                    "do_not_resubmit": True,
                    "reconcile": "send_receipt",
                    "reconcile_command": (
                        f"agent-orch send-receipt {target} {request_id}"
                    ),
                    "retry_guidance": (
                        "Action is committed; confirmation is pending. "
                        "DO NOT RESUBMIT; reconcile with the existing request_id."
                    ),
                })
        return result

    async def _send_failure(self, plan, request_id, receipt_id, exc):
        """Only a refusal before possible input can safely offer Retry."""
        chat = plan.meta.get("_registered_chat")
        phase = "not_started" if chat and not plan.chat_paste_possible else "body_maybe_pasted"
        if isinstance(exc, VerbError):
            phase = str(exc.extra.get("phase") or phase)
        gone = isinstance(exc, VerbError) and exc.code in (STALE_RECIPIENT, "assistant_binding_stale")
        if chat and plan.chat_paste_possible and phase == "not_started" and not gone:
            phase = "body_maybe_pasted"
        if plan.message.get("_thread_public_delivery") is not None:
            # Receipt metadata may be missing or describe a later operation.
            # Only this attempt's durable arm determines whether input was possible.
            if plan.receiver is None or not plan.receiver.armed:
                phase = "not_started"
            elif phase != "enter_failed":
                phase = "body_maybe_pasted"
        if phase == "not_started":
            from account_pool_control import POOL_ERRORS
            plan.meta["pool_input_not_started"] = True
            if isinstance(exc, VerbError):
                reason = str(exc.code)
                if exc.code in POOL_ERRORS:
                    plan.meta["pool_refusal"] = {**exc.extra, "error": str(exc)}
                elif exc.code in HELD_INPUT:
                    plan.meta["input_refusal"] = str(exc)
            elif isinstance(exc, asyncio.CancelledError):
                reason = "cancelled_before_submission"
            else:
                reason = "failed_before_submission"
            return await self._send_result(
                plan, request_id=request_id, receipt_id=receipt_id,
                state="not_landed", delivery="not_landed", submission_confirmed=False,
                reason=reason, phase=phase if chat else None,
            )
        return await self._send_result(
            plan, request_id=request_id, receipt_id=receipt_id,
            state="accepted", delivery=COMMITTED_PENDING_PROOF, submission_confirmed=False,
            reason=phase, action_committed=True, confirmation_pending=True,
        )

    async def _submit_send_plan(
        self, plan: SendPlan, *, request_id: str, receipt_id: str,
        qa_generation: str | None = None,
        assistant_generation: str | None = None,
        voice_generation: str | None = None,
    ) -> dict[str, Any]:
        """Inject one accepted plan and append its known durable outcome."""
        input_begins()
        target = str(plan.route["final_target"])
        try:
            host, name = self.sessions.split(target)
            row = await self.store.fetch_session(host, name)
            direct = plan.message.get("_thread_direct_delivery")
            public = plan.message.get("_thread_public_delivery")
            delivery = self.hooks.public_delivery
            if public is not None:
                if delivery is None:
                    raise VerbError("thread_public_append_stale_lead", "Thread input is no longer eligible", phase="not_started")
                await delivery.check(public, locked=False)
            chat = plan.meta.get("_registered_chat")
            queued_binding = (getattr(self, "queued_send_now", None) is not None
                and (plan.message.get("_auth_context") or {}).get("operator_authenticated"))
            lifecycle = (
                self.sessions._lifecycle_lock(host, name)
                if qa_generation is not None or assistant_generation is not None or voice_generation is not None
                or direct is not None or public is not None or chat or queued_binding or "_home_opening" in plan.meta
                or (row or {}).get("provider") == "claude" else nullcontext()
            )
            # An alias send holds the FD gate through physical input, so a
            # rebind commits either before its binding check or after the
            # paste. Gate before lifecycle, as for binding writers.
            binding_gate = (self.store.front_desk_fence()
                            if isinstance(plan.message.get("_assistant_alias_binding"), dict) else nullcontext())
            # Match bootstrap publishers: lifecycle before pane input, never the reverse.
            input_fence = delivery.fence(public, receipt_id) if public is not None else nullcontext()
            if chat:
                input_fence = self.store.registered_chat.input_guard(
                    self, target, request_id, self._send_provenance(plan.message)[1], chat)
            async with binding_gate, AsyncExitStack() as fences:
                await fences.enter_async_context(lifecycle)
                await fences.enter_async_context(self._pane_input_lock(target))
                plan.receiver = await fences.enter_async_context(input_fence)
                if "_home_opening" in plan.meta:
                    plan.opening_fences = fences
                if public is not None:
                    await delivery.check(public, locked=True)
                if direct is not None:
                    # Admission already verified the pending turn, which blocks lead changes.
                    # Recheck the physical generation under the lifecycle and pane locks.
                    current = await self.store.fetch_session(host, name) or {}
                    if (target != direct["stream_id"] or current.get("status") != "open"
                            or current.get("session_generation") != direct["generation"]):
                        raise VerbError("thread_direct_stale_lead", "Direct lead changed before input", phase="not_started")
                if voice_generation is not None:
                    current = await self.store.fetch_session(host, name) or {}
                    if current.get("status") != "open" or current.get("session_generation") != voice_generation:
                        raise VerbError(
                            "voice_origin_generation_conflict",
                            "Voice origin generation changed before delivery",
                            phase="not_started",
                        )
                if qa_generation is not None:
                    current = await self.store.fetch_session(host, name) or {}
                    if current.get("status") != "open" or current.get("session_generation") != qa_generation:
                        raise VerbError(
                            "qa_reviewer_generation_conflict",
                            "QA reviewer lifecycle changed after admission",
                            phase="not_started",
                        )
                if assistant_generation is not None:
                    current = await self.store.fetch_session(host, name) or {}
                    if current.get("status") != "open" or current.get("session_generation") != assistant_generation:
                        raise VerbError(
                            "assistant_direct_generation_conflict",
                            "Direct assistant target generation changed before delivery",
                            phase="not_started",
                        )
                fence = plan.message.get("_assistant_alias_binding")
                if isinstance(fence, dict):
                    # `send assistant` sampled the binding once; a rebind before
                    # input refuses rather than silently redirecting the send.
                    current = await self.store.get_assistant_binding(
                        env_binding=fence["env_binding"], name=fence["name"])
                    if any(current.get(k) != fence[k] for k in ("stream_id", "generation", "revision")):
                        raise VerbError("assistant_binding_stale",
                                        "assistant binding changed before input; nothing was sent; retry",
                                        phase="not_started", retryable=True)
                # With both locks actually held, one fresh row serves every
                # check below and the physical action's account guard.
                locked = ((await self.store.fetch_session(host, name),)
                          if not isinstance(lifecycle, nullcontext) else None)
                await self._assert_claude_send_ready(plan.route, locked=locked)
                account_runtime = getattr(self, "account_runtime", None)
                if account_runtime is not None:
                    from provider_accounts import AccountError
                    try: await account_runtime.before_input(
                        (locked[0] if locked is not None else await self.store.fetch_session(host,name)) or {},
                        recovery_verb="send", message=plan.message)
                    except AccountError as exc:
                        raise VerbError(str(exc),str(exc),phase="not_started",**exc.context) from None
                current = (locked[0] if locked is not None else await self.store.fetch_session(host, name)) or {}
                lifecycle = (current.get("created_at"), current.get("session_generation") or "")
                if plan.lifecycle is not None and plan.lifecycle != lifecycle:
                    raise _recipient_gone(plan.message, target)
                if current and current.get("status") != "open":
                    raise _recipient_gone(plan.message, target)
                if self.capacity_retry is not None:
                    await self.capacity_retry.cancel_input(target)
                # Persist the actual winning attempt's final-wire anchors before native input.
                watermark = await self.submission_proof.watermark(target)
                attachment = None
                original_wire = plan.wire_text
                offered = self._take_front_desk_context(
                    plan.route, current, watermark, plan.wire_text, plan.body, plan.message, "send",
                    plan.meta.get("_front_desk_delivery"),
                )
                if offered is not None:
                    plan.wire_text, attachment = offered
                plan.meta["_input_proof"] = {
                    **self._tell_sender_provenance(plan.message),
                    "from_stream_id": str(plan.message.get("from_stream_id")
                                          or plan.message.get("actor_stream_id") or ""),
                    "to_stream_id": target, "proof_generation": current.get("session_generation"),
                    "proof_session_created_at": current.get("created_at"),
                    **watermark_fields(watermark),
                    "wire_sha256": hashlib.sha256(plan.wire_text.encode("utf-8")).hexdigest(),
                    "wire_length": len(plan.wire_text), "wire_text": plan.wire_text,
                }
                if attachment is not None:
                    plan.meta["_input_proof"]["front_desk_attachment"] = attachment
                    if plan.message.get("_assistant_composite_backend_dispatch") is True:
                        plan.meta["_input_proof"]["front_desk_dispatch_id"] = request_id
                # A holder, not the row: clearing it in `finally` also cuts off
                # any context copied from this task (a paste worker thread).
                held = [(target, locked[0])] if locked is not None else []
                row_token = _LOCKED_ROW.set(held)
                try:
                    try:
                        await self._append_send_receipt(plan, request_id=request_id, receipt_id=receipt_id,
                            state="accepted", delivery="accepted", submission_confirmed=False, attempts=0)
                    except VerbError as exc:
                        if exc.code != "attachment_intent_rejected" or attachment is None:
                            raise
                        self.front_desk_digest.finish_context(attachment)
                        attachment = None
                        plan.wire_text = original_wire
                        proof = plan.meta["_input_proof"]
                        proof.pop("front_desk_attachment", None)
                        proof.pop("front_desk_dispatch_id", None)
                        proof.update(wire_text=original_wire, wire_length=len(original_wire.encode("utf-8")),
                                     wire_sha256=hashlib.sha256(original_wire.encode("utf-8")).hexdigest())
                        await self._append_send_receipt(plan, request_id=request_id, receipt_id=receipt_id,
                            state="accepted", delivery="accepted", submission_confirmed=False, attempts=0)
                    if self.front_desk_digest is not None:
                        self.front_desk_digest.record(plan.meta.get("_front_desk_delivery"), "attempt",
                            timing="immediate", receipt_id=receipt_id,
                            batches=attachment["batch_ids"] if attachment else [])
                        if attachment is not None:
                            self.front_desk_digest.record_attachment(attachment, receipt_id, "send")
                    confirmed, attempts, provider, pane_mode_reason = await self._attempt_send_delivery(plan)
                finally:
                    held.clear()
                    _LOCKED_ROW.reset(row_token)
                    if attachment is not None:
                        self.front_desk_digest.finish_context(attachment)
                # A local Claude seat's queue proof is its enqueue record; Codex
                # writes none and a remote seat feeds no queue map, so they keep
                # one capture after Enter (Queued Send now needs it).
                provider_queued = plan.queued_proof or (
                    (provider != "claude" or not plan.use_transcript_proof)
                    and pane_mode_reason is None
                    and await self._prompt_in_native_queue(target, provider, plan.wire_text, before=plan.codex_before)
                )
                queued_policy = getattr(self, "queued_send_now", None)
                if (provider_queued and provider == "claude" and queued_policy is not None
                        and (plan.message.get("_auth_context") or {}).get("operator_authenticated")):
                    current = await self.store.fetch_session(host, name) or {}
                    await queued_policy.bind_receipt_locked(target, current.get("session_generation"), request_id, receipt_id)
        except asyncio.CancelledError as exc:
            if plan.message.get("_thread_public_delivery") is not None:
                try:
                    await self._send_failure(plan, request_id, receipt_id, exc)
                except Exception as secondary:
                    log.warning("Cancelled thread receipt failed: %s", type(secondary).__name__)
            raise
        except Exception as exc:
            return await self._send_failure(plan, request_id, receipt_id, exc)

        if public is not None:
            # Echo and queue observations can precede consumption. Only a
            # unique, generation-bound application event settles this input.
            occurrence = await delivery.acknowledgement(public, receipt_id)
            if occurrence is None:
                return await self._send_result(
                    plan, request_id=request_id, receipt_id=receipt_id,
                    state="accepted", delivery=COMMITTED_PENDING_PROOF, submission_confirmed=False,
                    reason="submit_unconfirmed", attempts=attempts, action_committed=True,
                    confirmation_pending=True)
            confirmed, provider_queued = True, False

        reason = pane_mode_reason or "submit_unconfirmed"
        if confirmed:
            anchor = occurrence.anchor if public is not None else getattr(request_timing.get(), "owned_user_anchor", None)
            if anchor is not None and not provider_queued:
                plan.meta["_input_proof"].update(proof_state="proven", proof_event_id=anchor)
            # A prompt held in the provider's native queue is delivered (the TUI
            # owns it and will submit it when the running turn ends) but is not a
            # turn yet. ``delivery`` stays ``landed`` for every existing consumer;
            # the additive ``provider_queued`` flag (receipt reason) lets chat
            # clients show Queued until the transcript echo arrives.
            return await self._send_result(
                plan, request_id=request_id, receipt_id=receipt_id,
                state="landed", delivery="landed", submission_confirmed=True,
                attempts=attempts,
                reason="provider_queued" if provider_queued else None,
                provider_queued=provider_queued,
            )
        # A failed copy-mode cancel can still be followed by paste-buffer.
        # Keep that Chat receipt pending so a reconnect cannot paste again.
        if not plan.chat_paste_possible and (pane_mode_reason is not None or provider not in SUBMIT_PREDICATES):
            return await self._send_result(
                plan, request_id=request_id, receipt_id=receipt_id,
                state="not_landed", delivery="not_landed", submission_confirmed=False,
                reason=reason, attempts=attempts,
                action_committed=True, confirmation_pending=True,
            )
        return await self._send_result(
            plan, request_id=request_id, receipt_id=receipt_id,
            state="accepted", delivery=COMMITTED_PENDING_PROOF, submission_confirmed=False,
            reason=reason, attempts=attempts,
            action_committed=True, confirmation_pending=True,
            provider_queued=provider_queued,
        )

    async def _prompt_in_native_queue(
        self, target: str, provider: str, wire_text: str, *, strict=False, before: str | None = None,
    ) -> bool:
        """One post-delivery capture: is the prompt held in the native queue?

        Purely informational; any capture failure answers False so the send's
        delivery classification is never affected.
        """
        if provider not in ("claude", "codex"):
            return False
        try:
            host, name = self.sessions.split(target)
            tmux = self.hosts.tmux_for(host) if self.hosts is not None else self.spawnctl.tmux
            pane = await tmux.capture(name)
        except Exception:  # noqa: BLE001 - informational probe only
            if strict: raise
            return False
        if isinstance(pane, str) and before is not None:
            return codex_prompt_newly_queued(before, pane, wire_text)
        return isinstance(pane, str) and prompt_in_native_queue(pane, wire_text, provider)

    @staticmethod
    def _send_dedupe_window_floor() -> str:
        """The lower ISO-UTC bound (inclusive) of the send-idempotency recency
        window: receipts older than this no longer collapse a same-identity send,
        so a post-restart identical message is delivered."""
        floor = time.time() - SEND_DEDUPE_WINDOW_S
        return datetime.fromtimestamp(floor, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def _coalesced_send_result(
        self, plan: SendPlan, *, request_id: str, receipt_id: str, winner: dict[str, Any],
    ) -> dict[str, Any]:
        """Return the observed owner after Store admission has resolved the key."""
        input_begins()
        winner_state = str(winner.get("state") or "accepted")
        winner_delivery = str(winner.get("delivery") or winner_state)
        winner_confirmed = bool(winner.get("submission_confirmed"))
        winner_request_id = str(winner.get("request_id") or request_id)
        winner_receipt_id = str(winner.get("receipt_id") or receipt_id)
        source = winner.get("replay_source")
        if source:
            winner_request_id, winner_receipt_id = source
        winner_attempts = winner.get("attempts")
        winner_reason = str(winner.get("reason") or "")
        from account_pool_control import POOL_ERRORS
        if winner_reason in POOL_ERRORS:
            pool_refusal = (winner.get("meta") or {}).get("pool_refusal") or {"reason": winner_reason}
            return await self._send_result(
                replace(plan, meta={"pool_refusal": pool_refusal}),
                request_id=request_id, receipt_id=winner_receipt_id, state="not_landed",
                delivery="not_landed", submission_confirmed=False, reason=winner_reason, attempts=0,
                projection=winner,
            )
        if refusal := (winner.get("meta") or {}).get("input_refusal"):
            plan.meta["input_refusal"] = refusal
        winner_queued = winner_confirmed and winner_reason == "provider_queued"
        target = str(plan.route["final_target"])
        if winner_reason == STALE_RECIPIENT and winner_delivery == "not_landed":
            raise _recipient_gone(plan.message, target)
        host, name = self.sessions.split(target)
        result: dict[str, Any] = {
            "type": "send.result", "host": host, "session_name": name,
            "msg_id": plan.message.get("msg_id"), "to_stream_id": target,
            "original_target": plan.route["original_target"],
            "forwarded": plan.route["forwarded"], "hops": plan.route["hops"],
            "receipt_id": winner_receipt_id,
            "delivery": winner_delivery,
            "submission_confirmed": winner_confirmed,
            "coalesced": True,
            "do_not_resubmit": True,
            "reconcile": "send_receipt",
            "reconcile_command": f"agent-orch send-receipt {target} {winner_request_id}",
            "retry_guidance": (
                "Duplicate of an in-flight or landed send (same logical message); "
                "reconcile with the existing request_id. DO NOT RESUBMIT."
            ),
        }
        if plan.qa_commission and plan.qa_commission.get("decision_id"):
            result["model_routing"] = {key: plan.qa_commission[key] for key in ("decision_id", "revision")}
        if winner_delivery == COMMITTED_PENDING_PROOF:
            result["state"] = winner_state
        if winner_confirmed and winner_attempts is not None:
            result["attempt"] = winner_attempts
        if winner_queued:
            result["provider_queued"] = True
        return result

    async def replayed_send(
        self, msg: dict[str, Any], target: str, expected_chat: dict[str, str] | None,
    ) -> dict[str, Any] | None:
        """The first receipt of a thread message sent before its thread changed the lead."""
        request_id = str(msg.get("request_id") or "")
        body = str((msg.get("message") if "message" in msg else msg.get("text")) or "")
        if msg.get("sanitize"):
            body = sanitize_injectable(body)
        try:
            attachments = validate_send_attachments(msg["attachments"]) if msg.get("attachments") else []
        except AttachmentValidationError:
            return None
        plan = SendPlan(
            message=msg, route={"original_target": target, "final_target": target, "forwarded": False, "hops": [target]},
            body=body, display_text=body.strip() if attachments else body, attachments=attachments, wire_text="",
            optimistic_id=str(msg.get("optimistic_id") or "").strip() or None)
        _, actor_stream_id, actor_trusted = self._send_provenance(msg)
        winner = await self.store.replayed_send(
            target, request_id, display_text=plan.display_text, attachments=attachments,
            optimistic_id=plan.optimistic_id, actor_stream_id=actor_stream_id, actor_trusted=actor_trusted,
            thread_id=(expected_chat or {}).get("thread_id")) if request_id else None
        return None if winner is None else await self._coalesced_send_result(
            plan, request_id=request_id, receipt_id=str(winner["receipt_id"]), winner=winner)

    async def send(self, msg: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        request_id = str(msg.get("request_id") or f"send-{uuid.uuid4()}")
        backend = bool(msg.get("_assistant_composite_backend_dispatch"))
        digest = None
        try:
            from account_pool_control import operator
            digest = hashlib.sha256(request_id.encode(errors="surrogatepass")).hexdigest()[:16]
            kind = ("backend" if backend else "qa_commission" if qa_dispatch.classified(msg, {})
                    else "operator" if operator(msg.get("_auth_context") or {}) else "ordinary")
        except Exception:
            kind = "unknown"
            send_counter.failures += 1
        identity = {"request_hash": digest, "class": kind}
        try:
            send_counter.emit("send_start", identity)
        except Exception:
            send_counter.failures += 1
        timing = SendAttempt()
        timing.phases = dict.fromkeys("hint_post hint_admitted visit first_read prepare writer_enqueue writer_start insert commit event_id line_end size_sample_at sample_bytes".split())
        timing.started = started
        timing.parent = request_timing.get()
        if timing.parent is not None and not timing.parent.closed:
            timing.foreground_reads = timing.parent.foreground_reads
        token = request_timing.set(timing)
        result = {}
        refusal = None
        try:
            result = await self._send(msg, request_id)
            elapsed = time.monotonic() - started
            if elapsed >= 1 and timing.phases["hint_post"] is not None:
                asyncio.create_task(self.ingest.log_slow_send(result["to_stream_id"], digest, elapsed, timing.phases.copy()))
            send_counter.record(started, result, backend=backend)
        except VerbError as exc:
            refusal = exc.code
            raise
        finally:
            request_timing.reset(token)
            timing.closed = True
            # Writer time overlaps proof polling on tail reads. proof_polls counts those reads.
            try:
                send_counter.emit("send_attempt", {**identity, **timing.fields(),
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
                    "outcome": "coalesced" if result.get("coalesced") else result.get("delivery", "error"),
                    "submission_confirmed": result.get("submission_confirmed") is True,
                    "paste_ms": round(timing.paste_ms, 3), "proof_poll_ms": round(timing.proof_poll_ms, 3),
                    "proof_polls": timing.proof_polls, **({"code": refusal} if refusal else {})})
            except Exception:
                send_counter.failures += 1
        return result

    async def _send(self, msg: dict[str, Any], request_id: str) -> dict[str, Any]:
        """Append acceptance before materialization, then append the known result."""
        # Wire clients mint this ID. The fallback preserves direct in-process
        # callers during the mobile rollout; it deliberately adds no dedupe.
        # Bind the peer-delivery envelope anchor to the receipt identity: the
        # normalized event carries request_id as raw.tell_id, and the receipt
        # projection correlates on it. Without this, a fallback anchor (msg_id)
        # could diverge from the receipt request_id and defeat correlation.
        if msg.get("request_id") != request_id:
            msg = {**msg, "request_id": request_id}
        if "_recipient" not in msg:
            msg = note_recipient(self.sessions, msg)
        try:
            plan = await self._prepare_send_plan(msg)
        except VerbError as exc:
            if exc.code in {CODEX_RESET_BLOCKED, CODEX_INITIAL_PROMPT_PENDING, "bootstrap_not_ready", STALE_RECIPIENT}:
                await self._record_blocked_input(msg, request_id, exc)
            raise
        for hop in plan.route["hops"][:-1]:
            # The claim below knows only the last name of a forwarded message.
            prior = await self.store.get_send_receipt(hop, request_id)
            if prior is not None and prior.get("reason") == STALE_RECIPIENT:
                raise _recipient_gone(msg, hop)
        target = str(plan.route["final_target"])
        target_host, target_name = self.sessions.split(target)
        # A composite backend turn already has immutable route, dispatch and
        # generation receipts.  It is never ordinary user QA/progress work.
        # The private marker is introduced only by send_assistant_backend;
        # Server strips it from all ordinary wire sends.
        desk = getattr(getattr(self.sessions, "assistant", None), "front_desk", None)
        origin = desk.send_guard(msg) if desk is not None else None
        if origin:
            await self.store.read_feature(lambda conn: origin(conn, target, request_id), slow=True)
        commission = None
        receipt_id = f"receipt-{uuid.uuid4()}"
        if not bool(msg.get("_assistant_composite_backend_dispatch")):
            # Without QA fields an existing reviewer's admission returns before
            # it reads the row (qa_dispatch.admit), so that send skips the read.
            target_row = (await self.store.fetch_session(target_host, target_name) or {}
                          if any(msg.get(key) is not None for key in qa_dispatch.FIELDS) else {})
            commission = await qa_dispatch.admit(
                self.store, msg, row=target_row, reviewer=target,
                generation=target_row.get("session_generation", ""),
                msg_id=msg.get("msg_id", 0), existing_reviewer=True, receipt_id=receipt_id,
            )
        if commission and commission.get("governed"):
            plan.qa_commission = commission
            plan.optimistic_id = None
        if commission and commission.get("duplicate"):
            original = commission["request_id"]
            receipt_id = commission["receipt_id"]
            winner = await self.store.get_send_receipt(target, original)
            if winner is not None or commission["started"]:
                return await self._coalesced_send_result(
                    plan, request_id=original, receipt_id=receipt_id, winner=winner or {
                        "request_id": original, "state": "accepted", "delivery": COMMITTED_PENDING_PROOF,
                        "receipt_id": receipt_id,
                    },
                )
            # Admission committed before a transport claim existed. Concurrent
            # retries reuse the original fence and can claim at most one input.
            if original != request_id:
                request_id = original
                msg = {**msg, "request_id": original}
                plan = await self._prepare_send_plan(msg)
                if plan.route["final_target"] != target:
                    raise VerbError("qa_reviewer_generation_conflict", "QA route changed before the retained send claim")
                plan.qa_commission = commission
                plan.optimistic_id = None
        request_timing.get().physical_receipt = receipt_id
        if not msg.get("_assistant_composite_backend_dispatch"):
            # Composite sends prove the registered route's dispatch envelope.
            request_timing.get().physical_send = (request_id, receipt_id)
        # Store binds a new alias or claims input in the same serialized decision.
        from_stream_id, actor_stream_id, actor_trusted = self._send_provenance(plan.message)
        public_claim = msg.get("_thread_public_delivery")
        plan.meta.pop("_registered_chat", None)
        if public_claim is not None:
            plan.meta["_thread_public_append"] = public_claim
        elif actor_trusted and str(actor_stream_id).startswith("operator:") and not msg.get("_thread_direct_delivery"):
            binding = msg.get("_registered_chat")
            if "_registered_chat" not in msg and self.store.registered_chat is not None:
                binding = await self.store.registered_chat.ingress(
                    self.store, target, actor_stream_id, msg.get("expected_session_generation"))
            if (binding and binding["stream_id"] != target or
                    "_voice_chat_assignment" in msg and msg["_voice_chat_assignment"] != binding):
                raise VerbError("thread_chat_stale", "The registered Chat assignment changed", phase="not_started")
            if binding:
                plan.meta["_registered_chat"] = binding
        if self.front_desk_digest is not None:
            fact = self.front_desk_digest.delivery(target, msg, "send", request_id)
            if fact is not None:
                plan.meta["_front_desk_delivery"] = fact
        try: claim = await self.store.claim_or_coalesce_send(
            to_stream_id=target,
            request_id=request_id,
            receipt_id=receipt_id,
            wire_text=plan.wire_text,
            display_text=plan.display_text,
            attachments=plan.attachments,
            optimistic_id=plan.optimistic_id,
            window_floor=self._send_dedupe_window_floor(),
            from_stream_id=from_stream_id,
            actor_stream_id=actor_stream_id,
            actor_trusted=actor_trusted,
            meta_json=json.dumps(plan.meta, separators=(",", ":"), sort_keys=True),
            thread_public_claim=public_claim,
            **({"home_guard": origin} if origin else {}),
            **({"video_message": plan.message} if plan.message.get("_video_sender") or
               (plan.attachments and plan.attachments[0].get("mime") == "video/mp4") else {}),
            **({"home_guard": msg["_auth_context"]["home_opening"][0]} if "_home_opening" in plan.meta else {}),
            **({"home_guard": msg["_auth_context"]["home_forward"][0]} if "_home_forward" in plan.meta else {}),
        )
        except ValueError as exc:
            if not str(exc).startswith("thread_chat_"): raise
            raise VerbError(str(exc), "The registered Chat assignment changed", phase="not_started") from exc
        if claim.get("coalesced"):
            return await self._coalesced_send_result(
                plan, request_id=request_id, receipt_id=receipt_id, winner=claim["winner"],
            )
        plan.lifecycle = plan.route["recipient"]
        if fact := claim.get("front_desk_delivery"):
            plan.meta["_front_desk_delivery"] = fact
        runtime = getattr(self, "account_runtime", None)
        if runtime is not None and msg.get(_INGRESS_ROUTE) is True:
            # Only the fresh claim winner of an external send may signal.
            runtime.arm_ingress("send", target)
        try: await self._pool_ingress(target,msg)
        except VerbError as exc:
            from account_pool_control import POOL_ERRORS
            if exc.code not in POOL_ERRORS: raise
            plan.meta["pool_refusal"] = {**exc.extra, "error": str(exc)}
            if public_claim is not None and exc.code == "pool_at_cap" and exc.extra.get("phase") == "not_started":
                # This refusal precedes materialization, receiver arming and provider input.
                plan.meta["pool_input_not_started"] = True
            return await self._send_result(plan,request_id=request_id,receipt_id=receipt_id,
                state="not_landed",delivery="not_landed",submission_confirmed=False,reason=exc.code,attempts=0)
        if self.front_desk_digest is not None:
            fact = plan.meta.get("_front_desk_delivery")
            held = await self.front_desk_digest.ingress(
                target_stream_id=target, body=plan.body,
                msg={**msg, "_front_desk_hold_candidate": fact["id"]} if fact else msg, verb="send",
            )
            if held is not None:
                disposition = held.get("front_desk_disposition")
                if fact:
                    fact["id"] = held.get("front_desk_hold_id") or fact["id"]
                    fact["timing"] = {"hold": "next_wake", "drop": "dropped"}.get(disposition, "record_only")
                result = await self._send_result(
                    plan, request_id=request_id, receipt_id=receipt_id,
                    state="accepted", delivery="persisted", submission_confirmed=False,
                    reason="front_desk_held", action_committed=True,
                )
                self.front_desk_digest.record(fact, disposition or "record_only",
                    receipt_id=receipt_id, member_id=held.get("front_desk_hold_id"))
                return result
        try:
            materialized = await self._materialize_send_plan(plan)
        except asyncio.CancelledError:
            # Materialization stages files only; no provider input has begun.
            try:
                await self._send_result(
                    plan, request_id=request_id, receipt_id=receipt_id,
                    state="not_landed", delivery="not_landed", submission_confirmed=False,
                    reason="cancelled_before_submission",
                )
            except Exception as exc:  # noqa: BLE001 - preserve the original cancellation
                log.warning(
                    "subsystem=send bug_ref=restart_materialization_cancel "
                    "request_id=%s error_type=%s",
                    request_id, type(exc).__name__,
                )
            raise
        except VerbError as exc:
            return await self._send_result(
                plan, request_id=request_id, receipt_id=receipt_id,
                state="not_landed", delivery="not_landed", submission_confirmed=False,
                reason=str(exc.code),
            )
        if materialized.wire_text != plan.wire_text:
            # Provider ingestion can precede submission proof. Publish the final
            # wire correlation before any paste so that first USER already has
            # its caption, attachments and optimistic identity. Keep the original
            # atomic claim and all outcomes as append-only receipt history.
            await self._append_send_receipt(
                materialized, request_id=request_id, receipt_id=receipt_id,
                state="accepted", delivery="accepted", submission_confirmed=False,
            )
        return await self._submit_send_plan(
            materialized, request_id=request_id, receipt_id=receipt_id,
            qa_generation=commission["generation"] if commission is not None else None,
            assistant_generation=(str(msg.get("_assistant_expected_generation") or "") or None)
            if msg.get("_assistant_composite_backend_dispatch") is True else None,
            # ErrorAlerts introduces this only after authenticated operation
            # ownership checks; Server strips all private wire fields.
            voice_generation=msg.get("_voice_operation_generation"),
        )

    async def send_assistant_backend(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Reuse existing transport for daemon-owned composite backend work.

        A refused stored document is a result, not an error, so the route
        records one final failed state instead of an uncertain one.
        """
        try:
            return await self.send({**msg, "_assistant_composite_backend_dispatch": True})
        except VerbError as exc:
            if exc.code not in {operator_documents.DISABLED, operator_documents.SENDER_UNVERIFIED}:
                raise
            return {"type": "send.result", "state": "not_landed", "delivery": "not_landed",
                    "submission_confirmed": False, "reason": exc.code}

    async def post_self_image(
        self,
        *,
        stream_id: str,
        raw_attachments: Any,
        caption: str,
        request_id: str,
        broadcast: Any,
        recent_limit: int,
        dashboard_link: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Attach an already-uploaded image blob to the caller's OWN conversation
        as an agent-authored (ASSIST) transcript event.

        Reuses ``validate_send_attachments`` + the existing ``ChatAttachment``
        shape + the blob store (``read_verified``, the same read the operator flow
        and ``fetch_blob`` use) to prove each blob is really present and within
        the byte limit. Emits exactly one ``chat.event`` on an assistant-authored
        event with NO pane injection and NO cross-host materialization, so the
        operator sees the real image as the agent's own message. Idempotent by
        ``(stream_id, request_id)``: a retry collides on the durable identity
        unique index and re-appends nothing, so history/reconnect shows exactly
        one row. The durable transcript row is the receipt, exposed through
        ``event_id``/``duplicate``; no separate receipt row is written. Validation and
        blob failures raise :class:`VerbError` (surfaced as ``send_image.error``).

        The caller (server handler) resolves ``stream_id`` from the verified seat
        token, so a seat can only ever attach to its own conversation.
        """
        # A link to a catalog board may be text alone: no attachments value, or an empty list. Any
        # other value, malformed ones included, keeps the ordinary checks.
        bare_link = (dashboard_link is not None and not is_design(dashboard_link)
                     and (raw_attachments is None or raw_attachments == []))
        if dashboard_link is not None:
            require_catalog_link_shape(dashboard_link, caption or "", len(raw_attachments) if isinstance(raw_attachments, list) else 0)
        try:
            attachments = [] if bare_link else validate_send_attachments(raw_attachments)
        except AttachmentValidationError as exc:
            raise VerbError("attachment_invalid", str(exc)) from exc

        if dashboard_link is not None:
            require_link_content(dashboard_link, caption or "", attachments)

        # Prove every referenced blob is actually present and within the limit;
        # a path or a dangling ref is never treated as a delivered image.
        blob_store = self.blob_store
        if attachments and (blob_store is None or not callable(getattr(blob_store, "read_verified", None))):
            raise VerbError("attachment_fetch_failed", "blob store unavailable")
        for attachment in attachments:
            sha = str(attachment["key"])
            try:
                data = await blob_store.read_verified(sha, max_bytes=ATTACHMENT_MAX_BYTES)
            except KeyError as exc:
                raise VerbError("attachment_missing", f"blob {sha} was not uploaded") from exc
            except ValueError as exc:
                raise VerbError("attachment_invalid", str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - stable public error surface
                raise VerbError("attachment_fetch_failed", str(exc)) from exc
            if dashboard_link is not None:
                require_link_png_bytes(dashboard_link, data)

        host, name = self.sessions.split(stream_id)
        row = self.sessions.get(stream_id) or await self.store.fetch_session(host, name) or {}
        caption = (caption or "").strip()
        content_kind = ("image_and_text" if caption else "attachment_only") if attachments else "text"
        if caption and attachments and attachments[0].get("mime") == "video/mp4":
            content_kind = "video_and_text"
        event = {
            "stream_id": stream_id,
            "host": host,
            "session_name": name,
            "session_id": str(row.get("session_id") or row.get("created_at") or ""),
            "provider": str(row.get("provider") or ""),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "kind": "ASSIST",
            "text": caption,
            "attachments": attachments,
            "attachment_count": len(attachments),
            "content_kind": content_kind,
            "raw": {"source": "agent_image", "request_id": request_id},
        }
        if dashboard_link is not None:
            event["raw"]["dashboard_link"] = dashboard_link
        identity = f"send_image:{stream_id}:{request_id}"
        seq = await self.store.append_session_event(
            stream_id, event, identity=identity, limit=recent_limit,
        )
        blob_shas = [str(item["key"]) for item in attachments]
        if seq is None:
            # A durable replay of the same (stream, request_id): the one row
            # already exists and was already broadcast on its first insert.
            return {
                "type": "send_image.ok", "ok": True, "stream_id": stream_id,
                "event_id": None, "blob_shas": blob_shas,
                "content_kind": content_kind, "attachment_count": len(attachments),
                "duplicate": True,
            }
        # The durable transcript row (persisted by append_session_event above,
        # served back by request_stream_events / fetch_session_event_tail and
        # surviving reconnect) IS the receipt: `event_id` is a retrievable,
        # single-write record of delivery. We deliberately do NOT write a second
        # v2_send_receipts row — that would be a separate transaction that could
        # fail after the row is committed, forcing either a false success (ok with
        # no retrievable receipt) or a broadcast without a receipt. Binding the
        # success contract to the one durable event keeps it atomic and honest.
        try:
            projected = await self.store.project_session_events([
                {**event, "daemon_seq": seq},
            ])
            await broadcast({"type": "chat.event", "event": projected[0]})
        except Exception:
            await report_broadcast_failure(broadcast, [{**event, "daemon_seq": seq}], "send_image")
            raise
        return {
            "type": "send_image.ok", "ok": True, "stream_id": stream_id,
            "event_id": seq, "blob_shas": blob_shas,
            "content_kind": content_kind, "attachment_count": len(attachments),
            "duplicate": False,
        }
