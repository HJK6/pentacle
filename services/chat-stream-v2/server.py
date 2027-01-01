"""server.py — WS accept, hello/snapshot, uniform dispatch, request correlation.

Contract (v2_design.md module table):
  owns: WS accept, hello/snapshot, uniform dispatch, request correlation.
  notes: no business logic.

Protocol (v2_design.md § Protocol):
  - One uniform request/response envelope. Requests carry `type` + `request_id`;
    replies are `<verb>.ok` / `<verb>.error` correlated by `request_id`.
  - Reply type strings are preserved exactly from v1 for every kept verb.
  - Any v1 verb not implemented returns structured `unsupported_in_v2` with the
    verb echoed — cutover telemetry doubles as requirements discovery
    (spec constraint 4).

Architecture constraint 1 (spec): the WS port binds before any reconciliation or
scanning. `main.py` owns that ordering; this module exposes `bind()` separately
from `serve_forever()` so the ordering is enforceable, not aspirational.
"""

from __future__ import annotations

from session_names import is_direct_stream
from work_lanes_projection import frame_for_reader, questions_for, reader_view
import store_host_transfer as host_transfer
import qa_dispatch
import desk_stamp
import wmi_brief_producer

import asyncio
import screen_monitor_principal
import screen_acquisitions_principal
import errno
import functools
import hmac
import hashlib
import inspect
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import ssl
import time
import uuid
from dataclasses import dataclass, field, replace
from contextlib import asynccontextmanager, contextmanager
from contextvars import Context, ContextVar
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from pathlib import Path
from weakref import WeakValueDictionary

try:
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed
except ImportError:  # pragma: no cover
    from websockets.server import serve  # type: ignore[no-redef]
    from websockets.exceptions import ConnectionClosed  # type: ignore[no-redef]

from _shared import operator_auth
from _shared.asset_schema import hosted_dashboard_policy


def hosted_dashboard_frame_policy():
    """The policy clients read, plus `dashboardEmbed`: this release's Web serves /next/embed/dashboard/<id>."""
    policy = hosted_dashboard_policy()
    return None if policy is None else {**policy, "dashboardEmbed": True}
from _shared.report_payload_v1 import is_advisor_rule_report
from comms import (
    ATTACHMENT_MAX_BYTES, AttachmentValidationError, _INGRESS_ROUTE, note_recipient, validate_send_attachments,
)
import store_attachments as operator_documents
from send_timing import send_counter
from tmux_transport import sanitize_injectable
from ingest import BROADCAST_FAILED
import store_lifecycle_authority as lifecycle_authority
from loop_watchdog import RequestTiming, request_timing
import store_consent as consent
import local_admin
from ledger import TERMINAL_REPORT_STATUSES, StatusCardError, _claim_wire_fields
from seat_token_telemetry import (
    SeatTokenTelemetry,
    TOKEN_REASON_ABSENT,
    TOKEN_REASON_EXPIRED,
    TOKEN_REASON_INTERNAL_ERROR,
    TOKEN_REASON_MALFORMED,
    TOKEN_REASON_VERIFIED,
    TOKEN_REASON_WRONG_SEAT,
)
from sessions import (VerbError, _finish_despite_cancel, input_begun, public_report, public_session_usage,
                      refused_before_input, with_bootstrap_state)
from design_links import validate_dashboard_link
from store import FeatureReadTimeout, SELF_CLOSE_INTENT_PREFIX, STREAM_TOKEN_HASH_VERSION, StoreReadBusy, role_source_for
from daemon_identity import (
    MAX_PROTOCOL_VERSION, MIN_PROTOCOL_VERSION, PROTOCOL_VERSION, SCHEMA_VERSION,
)
from machine_stats import validate_machine_stats
from submission_events import COMMITTED_PENDING_PROOF_STATUSES
from v2_runtime import primary_assistant_name

log = logging.getLogger("chat_streamd_v2.server")

_monotonic = time.monotonic
_process_time_ns = time.process_time_ns
_wall_time_ns = time.time_ns
# One second leaves diagnostic headroom within the three-second delivery target.
REQUEST_STORE_DIAG_SLOW_SECONDS = 1.0
# Fresh CLI RPCs give up after ten seconds; report the host-stats order holder first.
HOST_STATS_ORDER_STALL_ALERT_S = 5.0
UNSUPPORTED_LOG_INTERVAL_SECONDS = 60.0
MAX_UNSUPPORTED_LABEL_LENGTH = 128
MAX_UNSUPPORTED_VERBS = 256
MAX_UNSUPPORTED_CALLERS_PER_VERB = 32
UNSUPPORTED_OVERFLOW_VERB = "<overflow>"
UNSUPPORTED_OTHER_CALLER = "<other>"
UNSUPPORTED_FALLBACK_LABELS = frozenset({"<unknown>", "<missing>"})
_TELEMETRY_LOG_SAFE_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:/<>-"
)


# Connection diagnostics are projections, never authentication or queue policy.
_CONN_BUCKETS = ("snapshot", "session.inventory", "work_lanes.inventory", "host.status",
                 "working.state", "schedule.inventory", "hosts.stats", "limits.update",
                 "chat.event", "pong", "other")
_CONN_METRICS = ("broadcast_enqueued", "broadcast_sent", "broadcast_sent_bytes",
                 "direct_sent", "direct_sent_bytes", "coalesced", "deduped")
_CONN_CLIENTS = {"pentacle-mobile": "mobile", "pentacle-web": "web",
                 "pentacle": "desktop", "agent-orch": "cli"}
_CONN_METHODS = ("scoped_v2", "operator_v2", "system_token", "seat_token",
                 "local_admin", "loopback", "none")
_CONN_REASONS = frozenset({"absent", "malformed", "expired", "wrong-seat", "internal-error",
                          "operator_auth_invalid", "authentication_required", "operator_auth_required",
                          "system_producer_auth_required", "revoked", "tls_required"})
_CONN_LOG_SAFE: ContextVar[bool] = ContextVar("accepted_connection_log_projection", default=False)
_CONN_AUTH: ContextVar[Any] = ContextVar("connection_auth_diagnostic", default=None)
# Transport-owned application receive time, inherited only by this request's task.
# It is never populated from a client field. The challenge uses the same wall clock.
_HELLO_RECEIVED_AT: ContextVar[Any] = ContextVar("hello_received_at", default=None)


def _conn_bucket(value: Any) -> str:
    return value if isinstance(value, str) and value in _CONN_BUCKETS else "other"


def _conn_size(value: Any) -> int:
    return len(value) if isinstance(value, bytes) else len(value.encode("utf-8"))


def _conn_ms(start: float, now: float) -> int:
    return max(0, int((now - start) * 1000))


def _conn_stream(value: Any) -> str | None:
    return value if isinstance(value, str) and len(value) <= 128 and re.fullmatch(
        r"[A-Za-z0-9._-]+:[A-Za-z0-9._-]+", value) else None


def _conn_reason(value: Any) -> str:
    if value is None:
        return "unknown"
    if value == "":
        return "empty"
    if value == "keepalive ping timeout":
        return "keepalive_ping_timeout"
    if isinstance(value, str) and value in {"normal", "going_away", "slow_consumer",
                                           "liveness_force_close", "focused_heartbeat_timeout"}:
        return value
    return "redacted"


def _conn_safe(function):
    """Diagnostics must never replace a product outcome (including logger failure)."""
    @functools.wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception:
            return None
    return guarded


def request_action_label(action: str, args: dict) -> str:
    """Specialize a registered action only with fixed view names."""
    if (action in ("thread.list", "thread_ledger.thread.list")
            and args.get("overview") is True and args.get("include_context") is True):
        return action + (".open_attention" if args.get("view") == "open_attention" else ".overview")
    return action


def _main_db_mtime_ns(path):
    return os.stat(path).st_mtime_ns


@_conn_safe
def _request_clocks():
    return _process_time_ns(), _wall_time_ns()


@_conn_safe
def _emit_store_request(fields, hint="unknown"):
    log.info("request_store_diag %s", json.dumps(
        dict(fields, main_db_mtime_in_window=hint), separators=(",", ":")))


@dataclass
class _ConnectionDiagnostic:
    started: float
    transport: str
    tls: bool
    conn_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    client_kind: str = "unknown"
    client_name: str = "unknown"
    client_metadata_source: str = "unavailable"
    app_build: str | None = None
    stream_id: str | None = None
    queue_max: int = 0
    queue_peak: int = 0
    queued: dict = field(default_factory=lambda: dict.fromkeys(_CONN_BUCKETS, 0))
    traffic: dict = field(default_factory=lambda: {k: dict.fromkeys(_CONN_METRICS, 0) for k in _CONN_BUCKETS})
    snapshot: dict | None = None
    snapshot_at: float | None = None
    rx_messages: int = 0
    rx_bytes: int = 0
    tx_messages: int = 0
    non_handshake_tx: int = 0
    tx_bytes: int = 0
    last_rx: float | None = None
    last_tx: float | None = None
    last_ping: float | None = None
    last_pong: float | None = None
    send_lock_wait_max_ms: int = 0
    send_call_max_ms: int = 0
    auth_state: str = "never"
    auth_states: dict = field(default_factory=dict)
    auth_window: int = 0
    auth_count: int = 0
    auth_suppressed: int = 0
    auth_suppressed_total: int = 0
    events_mode: str = "unknown"
    snapshot_requested: bool | None = None
    work_lanes_v1: bool | None = None
    episode: int = 0
    high_since: float | None = None
    high_emitted: bool = False
    last_enter: float | None = None
    pressure_suppressed: int = 0
    pressure_suppressed_total: int = 0
    force_emitted: bool = False
    local_close: bool = False
    writer_failed: bool = False
    welcome_complete: bool = False
    close_exception: Any = None
    finalized: bool = False


@dataclass
class _AuthDiagnostic:
    websocket: Any
    stage: str
    started: float
    elapsed: float = 0.0
    successes: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)
    explicit: bool = False
    finished: bool = False
    owner: Any = field(default_factory=asyncio.current_task, repr=False)


import report_producer

@dataclass(frozen=True)
class _FileService:
    verb: str
    owns: Callable[[Any], bool]
    sources: Callable[[], dict[str, str]]
    read_token: Callable[[str], str | None]


_ProducerConfigs = tuple[report_producer.ReportProducer | None, wmi_brief_producer.BriefProducer | None]
_ProducerInputs = tuple[
    _ProducerConfigs, dict[str, str | None], dict[Path, str | None], dict[str, Callable[[str], str | None]],
]

SYSTEM_PRODUCER_STREAM_TOKEN_ENV = "PENTACLE_SYSTEM_PRODUCER_STREAM_TOKEN"
SYSTEM_PRODUCER_STREAM_TOKEN_FILE_ENV = "PENTACLE_SYSTEM_PRODUCER_STREAM_TOKEN_FILE"
SYSTEM_PRODUCER_STREAM_ID_ENV = "PENTACLE_SYSTEM_PRODUCER_STREAM_ID"
FIXED_SYSTEM_PRODUCER_STREAM_ID = "altum-bot-cd"
BOT_MESSAGING_PRODUCER_STREAM_ID = "bot-messaging-desk"
BOT_MESSAGING_STREAM_TOKEN_FILE_ENV = "PENTACLE_BOT_MESSAGING_STREAM_TOKEN_FILE"
WMI_BACKUP_PRODUCER_STREAM_ID = "amaterasu:wmi-pg-dailybackup"
WMI_BACKUP_STREAM_TOKEN_FILE_ENV = "PENTACLE_WMI_BACKUP_STREAM_TOKEN_FILE"
WMI_BACKUP_NOTIFICATION_DESTINATION = "pentacle-updates"
# The one configured report producer (report_producer.py; its name and binding
# are runtime config) may send hello + one constrained report asset.publish.
REPORT_PRODUCER_PUBLISH_FIELDS = frozenset({
    "type", "request_id", "from_stream_id", "stream_id", "stream_token", "producer",
    "title", "content_type", "body", "tags", "asset_id", "spec_id",
})
BOT_MESSAGING_DEDUP_RE = re.compile(
    r"^bot-messaging\|(registration|delivery)\|"
    r"(callback_rejected|callback_timeout|callback_unreachable|challenge_mismatch|aws_error|handoff_failed|unknown)\|"
    r"([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$"
)
WMI_BACKUP_DEDUP_RE = re.compile(
    r"^wmi-backup\|[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\|([0-9]{4}-[0-9]{2}-[0-9]{2})$"
)
SYSTEM_NOTIFICATION_CREATE_FIELDS = frozenset({
    "type", "request_id", "from_stream_id", "stream_token", "producer",
    "title", "body", "severity", "dedup_key", "actions",
})
SYSTEM_NOTIFICATION_DEDUP_RE = re.compile(
    r"^(?:pipeline\|[A-Za-z0-9][A-Za-z0-9_.-]{0,119}"
    r"|census\|[A-Za-z0-9][A-Za-z0-9_.-]{0,119}"
    r"\|[A-Za-z0-9][A-Za-z0-9_.-]{0,119}"
    r"|infra-census\|[A-Za-z][-A-Za-z0-9]{0,127})"
    r"\|([0-9]{4}-[0-9]{2}-[0-9]{2})$"
)

# -- External scoped principal ("Dot") ---------------------------------------
# A least-privilege, revocable, read-mostly outside agent. It is an ordinary
# per-RPC-revalidated seat (so a seat close/revoke drops it live), restricted to
# a tiny verb allowlist and keyed into the scope by durable config membership.
# It is authorized ONLY over a daemon-terminated TLS connection, so its token is
# refused over plain ws (see `_handle_tls_client`/`transport_tls`).
#: Comma-separated stream ids that receive the Dot scope (env; constructor param
#: overrides for tests). Changing the set is a deploy-window action; live
#: revocation uses the seat token lifecycle, not this set.
DOT_PRINCIPAL_STREAM_IDS_ENV = "PENTACLE_DOT_PRINCIPAL_STREAM_IDS"
DOT_TLS_PORT_ENV = "PENTACLE_DOT_TLS_PORT"
DOT_TLS_CERT_ENV = "PENTACLE_DOT_TLS_CERT"
DOT_TLS_KEY_ENV = "PENTACLE_DOT_TLS_KEY"
DOT_TLS_BINDS_ENV = "PENTACLE_DOT_TLS_BINDS"
#: v1 un-defer (operator b3e1c657, parent ruling f4e6c3cf): the read view is
#: DISABLED by default. This env toggle (default off) re-enables the single
#: projected read verb (`list_sessions`) + the projected inventory broadcast; it
#: is a deploy-window (restart) action and a new grant is required to turn it on.
DOT_READ_ENABLED_ENV = "PENTACLE_DOT_READ_ENABLED"
#: Default-deny verb allowlist for a Dot principal. `ping`/`hello` are the
#: protocol handshake; `send` is constrained to the assistant composite in
#: `_on_send`. `list_sessions` is the (projected) read, reachable ONLY when the
#: read toggle is on (see `Server.dot_read_enabled` / `_dot_allowed_verbs`).
#: Every other registered handler denies with `dot_scope_denied`.
DOT_BASE_ALLOWED_VERBS = frozenset({"ping", "hello", "send"})
DOT_READ_VERBS = frozenset({"list_sessions"})
#: The full potential surface (read enabled). Membership tests for the effective
#: surface use `Server._dot_allowed_verbs`, which excludes the read verbs when
#: the toggle is off.
DOT_ALLOWED_VERBS = DOT_BASE_ALLOWED_VERBS | DOT_READ_VERBS
#: The ONLY session fields a Dot principal may read. Split into pure metadata
#: and free-text descriptive labels; the latter can carry operator content and
#: are the enumerated egress surface accepted at activation. Content/transcript
#: fields (last_text, draft, question, preview, pending_peer_messages, usage
#: internals, agents, assistant_activity, ...) are never included.
DOT_METADATA_FIELDS = frozenset({
    "stream_id", "host", "session_name", "role", "role_source", "phase",
    "spec_id", "spec_ids", "working", "turn_state",
    "turn_state_since", "parent_stream_id", "handoff_from_stream_id",
    "online", "pending", "visibility", "provider", "model", "effort",
    "effective_model", "effective_effort", "last_event_at", "last_kind",
    "session_generation", "bootstrap_state", "state", "host_status",
    "host_status_reason", "host_status_since",
})
#: Human-authored / title-bearing fields that can carry operator content and so
#: egress to Dot's cloud path. `working_label` is here (not metadata) because the
#: composite builds it as "Waiting for {title}" (assistant_composite.project_session).
DOT_FREETEXT_FIELDS = frozenset({
    "display_name", "objective", "objective_source", "status_card", "working_label",
})
DOT_LIST_FIELDS = DOT_METADATA_FIELDS | DOT_FREETEXT_FIELDS
DOT_REQUIRES_TLS_CODE = "external_requires_tls"
DOT_SCOPE_DENIED_CODE = "dot_scope_denied"
# Literal, case-sensitive peer alias for the same-named assistant composite's
# current binding, recognized only by the tell/send entry branches (contract 3).
ASSISTANT_ALIAS = primary_assistant_name()
_ASSISTANT_ALIAS_TARGET_MEMBERS = ("stream_id", "host", "session_name")


def _is_primary_alias(target: object) -> bool:
    # Stable callers need not inherit the daemon's configured display name.
    return target in ("assistant", ASSISTANT_ALIAS)
#: Deny-by-default verb allowlist for a stream-scoped credential (the Cosmo
#: client).  Every other registered handler denies with `scope_denied`.  Outbound
#: server frames (welcome/snapshot/pong/chat.event/working.state/notification/
#: session.inventory) are not request verbs; they are filtered to the one scope
#: stream in `_frame_for_client` and the hello snapshot.
SCOPED_ALLOWED_VERBS = frozenset({
    "hello", "ping", "request_stream_events", "send", "send.receipt.get",
    "upload_blob_init", "upload_blob_chunk", "fetch_blob", "transcribe_blob",
    "register_push",
})
SCOPE_DENIED_CODE = "scope_denied"
WORK_REPORT_READER = "work-report-reader"
WORK_REPORT_READER_TOKEN_FILE_ENV = "PENTACLE_WORK_REPORT_READER_TOKEN_FILE"
#: Server-owned opt-in (default OFF = strict). When OFF, a verified internal
#: seat token authenticates the seat but does NOT by itself confer operator
#: authority, so privileged operator RPCs (grant_token, spawn_freeze/unfreeze,
#: role=nexus) still require real operator/service auth or the session's parent
#: — the historical public default. When ON, a verified INTERNAL seat gains
#: operator-equivalent authority (agents are the only operator interface on a
#: headless/CLI install). An external/restricted ("Dot") principal is excluded
#: in every mode, loopback included, and can never become an authenticated
#: operator. Changing the flag is a deploy-window (restart) action.
SEAT_OPERATOR_AUTHORITY_ENV = "PENTACLE_SEAT_OPERATOR_AUTHORITY"

#: WS frame ceiling. Blob transport sends a 1 MiB *decoded* chunk, which is
#: ~1.37 MiB once base64-wrapped in a JSON envelope — over the websockets 1 MiB
#: default, which would drop the connection with a 1009 instead of letting the
#: app-level chunk-size check answer `upload_blob_chunk_oversize`. 4 MiB clears
#: one legal chunk with margin while still rejecting absurd frames at the wire.
WS_MAX_SIZE = 4 * 1024 * 1024

# Request credits cover authentication, hello barriers, handlers and replies.
# Byte credits count retained raw UTF-8 payloads, not transport/decoded buffers.
_ADMISSION_LIMITS = {
    # global tasks, connection tasks, principal tasks, corresponding byte caps
    "ordinary": (64, 8, 16, 32 << 20, 8 << 20, 16 << 20),
    "parked": (16, 4, 4, 1 << 20, 256 << 10, 256 << 10),
    "durable": (32, 8, 8, 32 << 20, 8 << 20, 8 << 20),
    "control": (4, 1, 1, 64 << 10, 16 << 10, 16 << 10),
    "diag": (1, 1, 1, 16 << 10, 16 << 10, 16 << 10),
}


class _RequestPool:
    """Synchronous admission: no queue, semaphore waiter or admission task."""

    def __init__(self, name: str, limits: tuple[int, ...]) -> None:
        # Diagnostics are deliberately single-flight, including across principals.
        self.limits = limits if name == "diag" else (max(1, int(os.environ.get(
            f"PENTACLE_ADMIT_{name.upper()}", limits[0]))), *limits[1:])
        self.total = [0, 0]
        self.connections: dict[Any, list[int]] = {}
        self.principals: dict[tuple[str, str], list[int]] = {}
        self.credits: dict[int, _RequestCredit] = {}

    @staticmethod
    def _fits(usage: list[int], count: int, size: int, raw_size: int) -> bool:
        return usage[0] < count and usage[1] + raw_size <= size

    def acquire(self, websocket: Any, principal: tuple[str, str], size: int,
                *, verb: str = "unknown", connection_id: str | None = None):
        g, c, p, gb, cb, pb = self.limits
        connection = self.connections.get(websocket, [0, 0])
        identity = self.principals.get(principal, [0, 0])
        if not (self._fits(self.total, g, gb, size)
                and self._fits(connection, c, cb, size)
                and self._fits(identity, p, pb, size)):
            return None
        self.connections[websocket] = connection
        self.principals[principal] = identity
        for usage in (self.total, connection, identity):
            usage[0] += 1
            usage[1] += size
        if connection_id is None:
            connection_id = next((c.connection_id for c in self.credits.values()
                                  if c.websocket is websocket), None) or uuid.uuid4().hex
        credit = _RequestCredit(self, websocket, principal, size, verb=verb,
                                connection_id=connection_id, started=_monotonic())
        self.credits[id(credit)] = credit
        return credit

    @staticmethod
    def _return(mapping, key, size):
        usage = mapping[key]
        usage[0] -= 1
        usage[1] -= size
        if not usage[0]:
            del mapping[key]


@dataclass
class _RequestCredit:
    pool: _RequestPool
    websocket: Any
    principal: tuple[str, str]
    size: int
    released: bool = False
    verb: str = "unknown"
    connection_id: str = ""
    started: float = 0.0

    def transfer(self, principal: tuple[str, str]) -> bool:
        if principal == self.principal:
            return True
        usage = self.pool.principals.get(principal, [0, 0])
        if not self.pool._fits(usage, self.pool.limits[2], self.pool.limits[5], self.size):
            return False
        self.pool._return(self.pool.principals, self.principal, self.size)
        self.pool.principals[principal] = usage
        usage[0] += 1
        usage[1] += self.size
        self.principal = principal
        return True

    def release(self, _task=None) -> None:
        # Done callbacks also cover cancellation before the coroutine starts.
        if self.released:
            return
        self.released = True
        self.pool.credits.pop(id(self), None)
        self.pool.total[0] -= 1
        self.pool.total[1] -= self.size
        self.pool._return(self.pool.connections, self.websocket, self.size)
        self.pool._return(self.pool.principals, self.principal, self.size)


Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def _ignore(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _ignore_async(*_args: Any, **_kwargs: Any) -> None:
    return None


def _lane_read_by(msg: dict[str, Any]) -> str | None:
    """`Server._lane_reader` for a read, which may not carry its connection."""
    auth = msg.get("_auth_context") or {}
    return auth.get("operator_principal") if auth.get("operator_authenticated") is True and not auth.get("token_verified") else None


@dataclass
class ServerHooks:
    """Facts the server just recorded; `main.assemble_server` attaches the
    reactions. Each runs at its stage with the caller's await and handling."""
    on_broadcast_failed: Callable[[str], Awaitable[None]] = _ignore_async
    on_scoped_blob_uploaded: Callable[[str, str], Awaitable[None]] = _ignore_async
    on_token_checked: Callable[..., None] = _ignore
    on_spawn_unfrozen: Callable[[], Awaitable[None]] = _ignore_async
    on_assistant_rebound: Callable[[Any], None] = _ignore
    direct_access: Callable[..., bool] | None = None
    resolve_named_contact: Callable[[str, str, Any], Awaitable[str]] | None = None
    annotate_history: Callable[[str, list[dict]], Awaitable[list[dict]]] | None = None
    home_sender: Callable[[str], str | None] = _ignore
    home_profile: Callable[[Callable[[], str | None] | None], Awaitable[dict[str, Any] | None]] = _ignore_async
    dashboard_visibility: Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]] | None = None
    secret_view_enabled: Callable[[], bool] = lambda: False


# Frames about threads in the assistant chat. Only an unscoped, registered operator receives them.
ORIGIN_FRAMES = frozenset({"assistant.thread_origins.changed", "message.duty"})


def _thread_summary(frame_type, frame):
    if frame_type != "message.summary":
        return False
    # The writer receives the already encoded frame.
    payload = json.loads(frame) if isinstance(frame, str) else frame
    return str(payload.get("stream_id")).startswith("thread:")


# Each client has a bounded broadcast queue drained by one writer task. Overflow
# coalesces full state; append-only chat events on a stuck client disconnect it.
CLIENT_SEND_QUEUE_MAX = int(os.environ.get("PENTACLE_CLIENT_SEND_QUEUE_MAX", "256"))
CLIENT_SEND_QUEUE_WARN_RATIO = 0.80
#: How long a connection may stay without a sign-in and without a request that was served.
SIGN_IN_LIMIT_S = 60.0
#: Answered without any proof, so they do not keep a connection open.
_OPEN_VERBS = frozenset({"ping", "hello", "screen.lease.status"})
#: A satellite sends no hello. These answers alone say that its secret was not accepted; after any other one, like that
#: its version has to change first, it stays connected.
_SATELLITE_VERBS = frozenset({"event.push", "host.stats"})
_SATELLITE_REFUSED = frozenset({"event_push_unconfigured", "unauthorized"})
COALESCIBLE_BROADCAST_FRAME_TYPES = frozenset({
    "host.status", "session.inventory", "working.state",
    "schedule.inventory", "work_lanes.inventory",
    "hosts.stats",
    # A complete replacement: a slow client only needs the newest limits frame.
    "limits.update",
})
EARLY_COALESCIBLE_BROADCAST_FRAME_TYPES = frozenset({
    "session.inventory", "working.state", "hosts.stats", "work_lanes.inventory",
})
#: Bounded backfill clamp (lifted): a client can never pull more than this many
#: recent events in one `request_stream_events`. Env-overridable like v1.
RECENT_LIMIT = int(os.environ.get("PENTACLE_RECENT_LIMIT", "500"))
# A resumable request reads at most one fixed-size page before yielding a frame.
# This is deliberately not environment-overridable: it is an implementation
# bound, not an operational knob.
STREAM_EVENTS_PAGE_MAX = 8
# For phone builds that do not limit their own reads (history_self_bound_v1). Zero disables the walk limit.
MOBILE_OLDER_PAGES_PER_MINUTE = 6
MOBILE_ORIGIN_PAGES_PER_MINUTE = 3  # Within the same total, leaving room for scrolling.
# Mobile and desktop clients accept websocket messages below 1 MiB. Each
# resumable frame is assembled to this fixed wire budget; unlike the retired
# whole-reply cap, no oversized history is fetched and then trimmed.
STREAM_EVENTS_FRAME_BUDGET_BYTES = 900 * 1024
# Compact session fields a mobile summary client does not consume. Keeping them
# off its inventory keeps that frame at its slim size.
_MOBILE_SUMMARY_OMITTED_FIELDS = frozenset({
    "assistant_activity", "summary_source_event", "last_tool_activity",
    "spec_binding_provenance", "spec_resolution", "usage", "preview", "pane_pid", "last_activity",
    "busy_reasons", "background_busy", "background_label",
    "requested_model", "requested_effort", "effective_model", "effective_effort",
    "routing_integrity", "routing_integrity_reason",
    "routing_integrity_event_id", "routing_integrity_updated_at",
})
# A mobile client gets the complete list again for every change. A list in which
# only these fields moved waits, and the newest list goes out when the wait ends.
_MOBILE_LIST_HELD_FIELDS = frozenset({
    "working_label", "last_event_at", "last_text", "last_text_provenance", "last_kind",
    "context_tokens", "context_level", "context_updated_at", "busy",
    "model", "effort", "eta_at", "eta_set_at", "draft", "spec_issues", "objective", "objective_source",
})
MOBILE_LIST_HOLD_S = 5.0
# A mobile client that announces `status_log_v1` gets this many of a chat's newest
# status updates in each row, and reads the whole log with `inspect_stream`.
MOBILE_STATUS_LOG_ENTRIES = 5
# An agent's chat title. The operator names a chat freely.
TITLE_WORDS_MAX = 5
INSPECT_DEFAULT_EVENT_TAIL = 50
INSPECT_TERMINAL_STATUSES = tuple(sorted(TERMINAL_REPORT_STATUSES))
# v2's send path deliberately has no durable send-frame source. Returning a
# typed marker keeps that capability gap distinct from a genuine empty list;
# adding a second send-frame cache here would violate the v2 subtraction rule.
SEND_FRAMES_NOT_IMPLEMENTED = {
    "status": "not_implemented",
    "source": "v2_comms.send",
    "reason": "v2 does not persist send outcomes for inspect",
}


@dataclass(frozen=True)
class _EncodedFrame:
    """A text frame whose JSON was produced away from the asyncio loop."""

    frame_type: str
    payload: str
    event_count: int = 0
    wire_bytes: int = 0
    origin_guard: Callable[[], bool] | None = field(default=None, compare=False, repr=False)
    # Sent instead when the guard refuses. Without it only the optional origins are taken out.
    refusal: _EncodedFrame | None = field(default=None, compare=False, repr=False)


class _LivePublication(str):
    """Plain encoded chat event eligible for projection by its socket writer."""


class _Refusal(str):
    """Encoded answer to a request. Unlike an update it may go to a connection that has not signed in."""


def _strip_thread_origin_facts(event):
    """Ordinary event transport does not carry optional or legacy origin facts."""
    raw = event.get("raw")
    if not isinstance(raw, dict):
        return event
    legacy = raw.get("assistant_composite") is True
    if "thread_origin" not in raw and not (legacy and "thread" in raw):
        return event
    return {**event, "raw": {key: value for key, value in raw.items()
                             if key != "thread_origin" and not (legacy and key == "thread")}}


def _strip_unread_raw_copies(event):
    """Sent events drop the service's own copies of the record; the stored row keeps them."""
    raw = event.get("raw")
    if not isinstance(raw, dict):
        return event
    unread = {"source_record", "legacy_input_events"}
    if "tool_content" in raw and raw["tool_content"] == event.get("text"):
        unread.add("tool_content")
    if unread.isdisjoint(raw):
        return event
    return {**event, "raw": {key: value for key, value in raw.items() if key not in unread}}


def _check_frame_origins(frame: _EncodedFrame) -> _EncodedFrame:
    if frame.origin_guard is None or frame.origin_guard():
        return frame
    if frame.refusal is not None:
        return frame.refusal
    # Preserve the encoded frame's events, order and cursor. Withdrawing only
    # optional metadata also keeps the original event/frame byte budget valid.
    value = json.loads(frame.payload)
    for event in value["events"]:
        raw = event.get("raw")
        if isinstance(raw, dict):
            raw.pop("thread_origin", None)
    payload = _json_bytes(value)
    return _EncodedFrame(frame.frame_type, payload.decode("utf-8"), frame.event_count, len(payload))


def _short_status_log(row: dict[str, Any]) -> dict[str, Any]:
    card = row.get("status_card")
    updates = card.get("updates") if isinstance(card, dict) else None
    if not isinstance(updates, list) or len(updates) <= MOBILE_STATUS_LOG_ENTRIES:
        return row
    return {**row, "status_card": {**card, "updates": updates[-MOBILE_STATUS_LOG_ENTRIES:],
                                   "updates_total": len(updates)}}


def _encode_frame(payload: Any) -> str:
    if isinstance(payload, dict) and payload.get("type") in {"snapshot", "session.inventory", "work_lanes.inventory"}:
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return json.dumps(payload)


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _event_frame_parts(
    *,
    frame_type: str,
    request_id: Any,
    stream_id: str,
    complete: bool,
    session_generation: str | None = None,
    history_limited: bool = False,
    thread_origins_incomplete: bool = False,
) -> tuple[bytes, bytes]:
    """Return the JSON prefix/suffix around the events array.

    The event objects are encoded separately and appended once. Keeping the
    envelope separate makes the byte budget exact without repeatedly dumping a
    growing candidate payload.
    """
    envelope: dict[str, Any] = {
        "type": frame_type,
        "stream_id": stream_id,
        "events": [],
        "complete": complete,
    }
    if history_limited:
        envelope["history_limited"] = True
    if thread_origins_incomplete:
        envelope["thread_origins_incomplete"] = True
    if session_generation:
        envelope["session_generation"] = session_generation
    if request_id is not None:
        envelope["request_id"] = request_id
    encoded = _json_bytes(envelope)
    marker = b'"events":[]'
    marker_start = encoded.find(marker)
    if marker_start < 0:  # pragma: no cover - fixed local envelope
        raise RuntimeError("request_stream_events envelope lost its events marker")
    prefix_end = marker_start + len(b'"events":[')
    suffix_start = marker_start + len(marker)
    return encoded[:prefix_end], b"]" + encoded[suffix_start:]


def _keep_whole(page: list[dict], annotated: list[dict], budget: int) -> list[dict]:
    """Never let optional facts cause an otherwise complete event to be truncated."""
    return [candidate if candidate is original or len(_json_bytes(candidate)) <= budget
            else original for original, candidate in zip(page, annotated)]


def _oversized_event_preview(event: dict[str, Any], max_bytes: int) -> bytes:
    """Bound a wire-only copy, retaining replay identity and visibility metadata."""
    preview = dict(event)
    if isinstance(event.get("raw"), dict):
        preview["raw"] = dict(event["raw"])
    raw = preview.get("raw")
    peer_body = (
        str(event.get("kind", "")).upper() == "TELL"
        and isinstance(raw, dict)
        and isinstance(raw.get("peer_payload"), str)
        and bool(raw["peer_payload"])
    )
    text = raw["peer_payload"] if peer_body else str(event.get("text") or "")
    suffix = "\n\n[Event truncated for backfill; original retained by daemon.]"

    def encode(prefix: str) -> bytes:
        preview["text"] = prefix + suffix
        if peer_body:
            # TELL renders peer_payload instead of text in existing clients.
            raw["peer_payload"] = preview["text"]
        return _json_bytes(preview)

    encoded = encode("")
    if len(encoded) > max_bytes:
        # Remove payload members individually, never the raw identity container.
        # Provenance tags must survive: losing them can change visibility/trust.
        protected = {
            "raw", "text", "daemon_seq", "stream_id", "kind", "timestamp",
            "host", "provider", "session_id", "session_name", "event_id", "message_id",
            "reply_to_message_id", "reply_to_question_id", "request_id", "receipt_id",
            "optimistic_id", "correlatedDaemonSeq", "jsonl_record_uuid",
            "jsonl_resolution_for_record_uuid", "client_origin", "lane_id", "publish_kind",
            "routing_state", "accepted_sequence", "queue_sequence", "action_committed",
            "message_envelope", "provider_wrapper",
        }
        protected_raw = {
            "jsonl_record_uuid", "jsonl_event_index", "uuid", "jsonl_resolution_for_record_uuid",
            "source", "transport", "sender", "tool_use_id", "tool_call_id", "parent_tool_use_id",
            "tool_name", "is_sidechain", "is_error", "working", "subtype", "displayRule", "display_rule",
            "parent_uuid", "optimistic_id", "request_id", "receipt_id", "client_origin",
            "returned_to_prompt", "user_delivery_state", "daemon_notice",
        }
        if peer_body:
            protected_raw.add("peer_payload")
        candidates = [
            (len(_json_bytes(value)), preview, key)
            for key, value in preview.items() if key not in protected
        ]
        if isinstance(raw, dict):
            candidates.extend(
                (len(_json_bytes(value)), raw, key)
                for key, value in raw.items() if key not in protected_raw
            )
        for _size, container, key in sorted(candidates, key=lambda item: item[0], reverse=True):
            del container[key]
            encoded = _json_bytes(preview)
            if len(encoded) <= max_bytes:
                break
        if len(encoded) > max_bytes:
            raise ValueError("request_stream_events event identity exceeds its frame byte budget")

    # Search characters but measure full escaped UTF-8 JSON, including both TELL
    # bodies. Slicing Python text cannot cut a multibyte character or JSON escape.
    low, high = 0, min(len(text), max_bytes - len(encoded))
    while low < high:
        middle = (low + high + 1) // 2
        candidate = encode(text[:middle])
        if len(candidate) <= max_bytes:
            low, encoded = middle, candidate
        else:
            high = middle - 1
    log.warning("subsystem=backfill bug_ref=oversized_single_event preview_bytes=%d", len(encoded))
    return encoded


def _assemble_event_frames(
    events: list[dict[str, Any]],
    *,
    request_id: Any,
    stream_id: str,
    force_chunks: bool,
    session_generation: str | None = None,
    complete: bool = True,
    history_limited: bool = False,
    thread_origins_incomplete: bool = False,
) -> list[_EncodedFrame]:
    """Encode one bounded page in one pass and return wire-ready frames.

    Ordinary events are encoded once each; oversized singletons get an explicit
    bounded preview. The newest chunk is emitted first, each oldest-first. The
    client can persist the minimum `daemon_seq` from any delivered chunk and
    resume with `before_daemon_seq` after a disconnect.
    """
    event_json = [_json_bytes(event) for event in events]
    direct_type = "request_stream_events.ok"
    direct_prefix, direct_suffix = _event_frame_parts(
        frame_type=direct_type,
        request_id=request_id,
        stream_id=stream_id,
        complete=complete,
        history_limited=history_limited,
        thread_origins_incomplete=thread_origins_incomplete,
        session_generation=session_generation,
    )
    direct_size = len(direct_prefix) + len(direct_suffix)
    direct_size += sum(len(item) for item in event_json) + max(0, len(event_json) - 1)
    if not force_chunks and direct_size <= STREAM_EVENTS_FRAME_BUDGET_BYTES:
        return [_EncodedFrame(
            direct_type,
            (direct_prefix + b",".join(event_json) + direct_suffix).decode("utf-8"),
            len(events), direct_size,
        )]

    chunk_type = "request_stream_events.chunk"
    chunk_prefix, chunk_suffix = _event_frame_parts(
        frame_type=chunk_type,
        request_id=request_id,
        stream_id=stream_id,
        complete=False,
        session_generation=session_generation,
    )
    base_size = len(chunk_prefix) + len(chunk_suffix)
    frames: list[_EncodedFrame] = []
    pending_newest_first: list[bytes] = []
    pending_size = base_size

    def emit_pending() -> None:
        if not pending_newest_first:
            return
        ordered = list(reversed(pending_newest_first))
        payload = chunk_prefix + b",".join(ordered) + chunk_suffix
        if len(payload) > STREAM_EVENTS_FRAME_BUDGET_BYTES:  # pragma: no cover
            raise RuntimeError("request_stream_events chunk exceeded its byte budget")
        frames.append(_EncodedFrame(chunk_type, payload.decode("utf-8"), len(ordered), len(payload)))

    for event, encoded_event in zip(reversed(events), reversed(event_json)):
        if base_size + len(encoded_event) > STREAM_EVENTS_FRAME_BUDGET_BYTES:
            encoded_event = _oversized_event_preview(
                event, STREAM_EVENTS_FRAME_BUDGET_BYTES - base_size,
            )
        candidate_size = pending_size + len(encoded_event) + (1 if pending_newest_first else 0)
        if pending_newest_first and candidate_size > STREAM_EVENTS_FRAME_BUDGET_BYTES:
            emit_pending()
            pending_newest_first = []
            pending_size = base_size
            candidate_size = pending_size + len(encoded_event)
        if candidate_size > STREAM_EVENTS_FRAME_BUDGET_BYTES:
            raise ValueError("request_stream_events event exceeds its frame byte budget")
        pending_newest_first.append(encoded_event)
        pending_size = candidate_size
    emit_pending()
    return frames


def _encoded_stream_events_error(request_id: Any, error: str) -> _EncodedFrame:
    payload: dict[str, Any] = {
        "type": "request_stream_events.error",
        "error_code": "internal_error",
        "error": error,
    }
    if request_id is not None:
        payload["request_id"] = request_id
    encoded = _json_bytes(payload)
    return _EncodedFrame("request_stream_events.error", encoded.decode("utf-8"), wire_bytes=len(encoded))

# v1 handshake parity: the daemon SPEAKS FIRST with an unsolicited `welcome`
# frame the instant a client connects (v1 chat_streamd.py:19120-19139). The
# desktop client parks in `await_welcome` and will NOT send its `hello` until it
# receives this frame — any other first frame fails its handshake and drops it
# into degraded/local-tmux mode (raw window names, unfiltered hidden workers,
# peer-probe phantoms). v2 had dropped the welcome, so every real client hung on
# connect. The `auth.operator` challenge mirrors v1's shape so a desktop built
# for operator-auth-v2 can authenticate its UI principal. The nonce, proof
# transcript, client kinds, and expiry are the shared v1 contract verbatim.
def _welcome_frame(*, nonce: str, expires_at: float, runtime_sha: str = "") -> dict[str, Any]:
    """The unsolicited first frame every client requires before sending hello."""
    return {
        "type": "welcome",
        "runtime_sha": runtime_sha,
        "release_sha": runtime_sha,
        "schema_version": SCHEMA_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "min_protocol_version": MIN_PROTOCOL_VERSION,
        "max_protocol_version": MAX_PROTOCOL_VERSION,
        "auth_required": False,
        "auth": {
            "operator": {
                "protocol_version": operator_auth.AUTH_PROTOCOL_VERSION,
                "scheme": operator_auth.AUTH_SCHEME,
                "nonce": nonce,
                "expires_at": expires_at,
            }
        },
    }


#: Verbs that put input into a pane or commit an answer. An admitted one
#: outlives its submitting connection and is drained at shutdown; once the
#: drain begins, a new one is refused before anything is recorded.
_INPUT_VERBS = frozenset({
    "send", "tell", "compact", "notification.resolve", "notification.resolve_by_dedup", "prompt.answer",
    "voice_answer.answer",
})
#: The desk's reply to the operator: its classification and its publication.
_REPLY_VERBS = frozenset({"assistant.publish", "assistant.classify"})


def _is_send_frame(raw: Any, registered_inputs=()) -> bool:
    """Cheap pre-dispatch peek for input verbs (`_INPUT_VERBS`). Used to
    let accepted durable work outlive the submitting connection
    (spec_example_2026_01). Any
    parse failure falls through to the normal (connection-scoped) path."""
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(msg, dict):
        return False
    verb = str(msg.get("type") or "")
    return verb in _INPUT_VERBS or verb in registered_inputs


def _send_request_hash(request_id: Any) -> str | None:
    return hashlib.sha256(str(request_id).encode(errors="surrogatepass")).hexdigest()[:16] if request_id else None


class Server:
    """The accept loop and the single generic dispatch table."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 7791,
        store: Any = None,
        sessions: Any = None,
        spawnctl: Any = None,
        comms: Any = None,
        ledger: Any = None,
        local_host: str = "localhost",
        binds: list[str] | None = None,
        hosts: Any = None,
        reconciler: Any = None,
        token_telemetry: SeatTokenTelemetry | None = None,
        dot_principal_stream_ids: Any = None,
        dot_tls_port: int | None = None,
        dot_tls_cert: str | None = None,
        dot_tls_key: str | None = None,
        dot_tls_binds: list[str] | None = None,
        dot_read_enabled: bool | None = None,
        seat_operator_authority: bool | None = None,
    ) -> None:
        #: Interfaces to bind (v1 parity: Tailscale IP + 127.0.0.1). `--host`
        #: stays a single-bind alias; `--bind` (repeatable) lists all interfaces.
        #: All binds share one port (port-bind-first order, spec constraint 1),
        #: so a multi-bind server needs an explicit `--port`.
        self.binds = [b for b in (binds or []) if b] or [host]
        self.host = self.binds[0]
        self.port = port
        # Diagnostic labels only; read once alongside the listener configuration.
        networks = []
        skipped = 0
        for part in str(os.environ.get("PENTACLE_CONN_DIAG_TAILNET_NETWORKS") or "").split(","):
            entry = part.strip()
            if not entry:
                continue
            try:
                if "/" not in entry:
                    raise ValueError("CIDR required")
                networks.append(ipaddress.ip_network(entry))
            except ValueError:
                skipped += 1
        self._conn_diag_tailnet_networks = tuple(networks)
        if skipped:
            log.warning("Connection diagnostic tailnet networks: skipped %d invalid entries", skipped)
        self.store = store
        if hasattr(store, "on_home_started"):
            store.on_home_started = self._home_started
        self.sessions = sessions
        self.spawnctl = spawnctl
        self.edit_gate = None
        self.token_telemetry = token_telemetry or getattr(spawnctl, "token_telemetry", None)
        self.comms = comms
        # Attached by main after the durable store is available.  Keeping it
        # optional makes old deployments and focused unit servers unchanged.
        # ``assistant_composite`` is the primary assistant alias; ``assistant_composites``
        # is the fixed name->composite map (primary and second assistant).  Focused unit tests set
        # only the single alias, so the resolver below falls back to it.
        self.assistant_composite: Any = None
        self.assistant_composites: dict[str, Any] = {}
        self.lane_rulings = None
        #: The peer probe pool. When present, `hello`/`snapshot` serves its live
        #: hosts dict (local entry + every peer's binary reachability); absent,
        #: the snapshot carries the local-only entry (unit tests).
        self.hosts = hosts
        #: Durable row↔presence reconciler, attached by main after construction
        #: just like the ledger/notify subsystems.
        self.reconciler = reconciler
        #: Owner of the primary composite's bound-seat restore (wired by main).
        self.assistant_restore: Any = None
        self.assistant_model: Any = None
        self.authority_restore: Any = None
        #: Assigned by `main.py` after construction — the ledger needs
        #: `broadcast`, which only exists once the server does.
        self.ledger = ledger
        #: Assigned by `main.py` after construction (same reason as `ledger`).
        #: When present, the hello snapshot carries the open Updates cards and
        #: its verb handlers are merged into the dispatch table.
        self.notify: Any = None
        self.work_lanes: Any = None
        self._lane_detail_history: dict[str, dict[str, dict[str, str]]] = {}
        #: Assigned by `main.py` after construction. The blob store owns partial
        #: upload state; the server tears down a closed connection's uploads
        #: through it (spec: the connection is an upload's one owning path).
        self.blobs: Any = None
        self.chat_videos: Any = None
        self.error_alerts: Any = None
        self.hooks = ServerHooks()
        #: Monotonic time of the last broadcast-failure close, daemon-wide.
        self._broadcast_failure_closed_at: float | None = None
        #: Assigned by `main.py` after construction. Its fixed-order cache is
        #: projected into subscribed hello snapshots as `limits`.
        self.limits: Any = None
        #: Live trackers are attached by `main.py` after the local mirror and
        #: remote presence observers are constructed. Unit-only Server
        #: instances still expose the stable empty v1-parity map.
        self.working_state_trackers: list[Any] = []
        #: Assigned by `main.py` after construction. Lifecycle audit is
        #: read-only and intentionally absent from unit-only Server instances.
        self.lifecycle: Any = None
        #: The connections that get updates: those whose hello was accepted, for as long as its proof holds.
        self._clients: set[Any] = set()
        #: Signed in with a seat token alone. They leave `_clients` with it, and only the token brings them back.
        self._client_seat_sign_ins: set[Any] = set()
        #: Connections that a request which needs some proof or a local peer was served on.
        self._client_served: set[Any] = set()
        #: The credential registry as it was when its revoked credentials were last looked for.
        self._registry_seen: tuple[int, ...] | None = None
        self._connection_diagnostics: dict[Any, _ConnectionDiagnostic] = {}
        self._operator_rejected: set[Any] = set()
        #: Broadcasts stay bounded behind one writer per client. RPC replies
        #: write from their request task and use the shared send lock below.
        self._client_send_queues: dict[Any, asyncio.Queue] = {}
        self._client_writer_tasks: dict[Any, asyncio.Task] = {}
        self._client_send_locks: dict[Any, asyncio.Lock] = {}
        # Only active keyed backend decisions retain locks. Keep the policy and
        # forwarded send in one decision so a racing wake cannot pass a hold.
        self._backend_send_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        #: spec_example_2026_01:
        #: an accepted `send`'s injection must survive the SUBMITTING connection
        #: closing. Per-connection request tasks are cancelled on disconnect
        #: (see `_handle_client`), so send-injection tasks are tracked HERE at
        #: daemon level instead — never cancelled by a disconnect, drained on
        #: shutdown. Physical delivery (and its per-pane FIFO order via
        #: `comms._pane_input_lock`) is preserved; the result frame is delivered
        #: best-effort iff the submitter is still attached (direct send no-ops a
        #: gone client). Durable receipt queryability is supplied separately by
        #: the append-only receipt log, never by this task registry.
        self._detached_send_tasks: set[asyncio.Task] = set()
        #: Set by `drain_input` at the start of shutdown; refuses new input.
        self._input_stopping = False
        self._admission_connections = 0
        self._admission_connection_limit = max(1, int(os.environ.get("PENTACLE_ADMIT_CONNECTIONS", 32)))
        self._admission_pools = {name: _RequestPool(name, limits)
                                 for name, limits in _ADMISSION_LIMITS.items()}
        self._admission_diag_key = uuid.uuid4().bytes
        self._client_identities: dict[Any, str] = {}
        self._contact_proof_clients: set[Any] = set()
        self._contact_proof_consumed: set[Any] = set()
        self._consent_sent: dict[Any, dict[str, str]] = {}
        # Per-client hello.subscribe state drives projection of broadcasts and
        # snapshot/list/history reads. Defaults are top-level-only.
        self._client_include_subagents: dict[Any, bool] = {}
        self._client_opened_by_host_ids: dict[Any, frozenset[str] | None] = {}
        self._client_exclude_event_types: dict[Any, frozenset[str]] = {}
        self._client_events_mode: dict[Any, str] = {}
        self._mobile_older_pages: dict[Any, dict[str, list[tuple[float, bool]]]] = {}
        self._client_snapshot_requested: dict[Any, bool] = {}
        self._client_assistant_composite_v1: dict[Any, bool] = {}
        self._client_work_lanes_v1: dict[Any, bool] = {}
        self._client_status_log_v1: set[Any] = set()
        #: Phones that limit their own reads of older pages.
        self._client_history_self_bound: set[Any] = set()
        self._client_assistant_owes_v1: set[Any] = set()
        self._client_assistant_input_results_v1: dict[Any, bool] = {}
        #: Per-client last-sent digest, keyed by coalescing key, of the most
        #: recent COALESCIBLE broadcast frame handed to that client. A frame
        #: byte-identical to the last one is suppressed (zero new visible state):
        #: a busy fleet re-broadcasts session.inventory on every mutation, and a
        #: full-mode client sees ~40 KB frames that are mostly identical -> queue
        #: fills -> 1011. Reset on (re)connect (the hello snapshot reseeds).
        self._client_last_sent_digest: dict[Any, dict[tuple, int]] = {}
        #: The one frame currently owned by each client's writer, if it is a
        #: coalescible broadcast.  This is send-idle state, not a second
        #: delivery/dedupe ledger: broadcast needs it only to avoid treating a
        #: last-delivered A as redundant while a different B for the same key
        #: is blocked in websocket.send().
        self._client_inflight_coalescible: dict[Any, tuple[str, str]] = {}
        #: Mobile clients: (digest of the fields that never wait, time) of the last list queued.
        self._mobile_list_sent: dict[Any, tuple[int, float]] = {}
        self._mobile_list_held: set[Any] = set()
        self._mobile_list_task: asyncio.Task[None] | None = None
        # Host stats fanout starts with the fresh replay in _admit_hello.
        # Ordinary broadcasts retain their pre-hello registration semantics.
        self._host_stats_clients: set[Any] = set()
        # Stream identity proven by a per-request token. It is bound to the
        # websocket for the lifetime of the connection so a caller cannot use
        # one authenticated request to pivot the same socket to another stream.
        self._client_authenticated_streams: dict[Any, str] = {}
        self._client_token_hashes: dict[Any, str] = {}
        # Fixed service principals are connection-bound after exact hello proof.
        # They never enter the seat-token maps above.
        self._client_system_producers: dict[Any, str] = {}
        self._client_brief_configs: dict[Any, wmi_brief_producer.BriefProducer] = {}
        self._brief_tell_attempts: list[float] = []
        self._file_services: dict[str, _FileService] = {}
        # -- External scoped ("Dot") principal + its TLS transport -----------
        # Membership set (durable config): which verified seat ids get the Dot
        # scope. Env is the deploy-time source; the constructor param overrides
        # it for tests. Live revocation uses the seat token lifecycle.
        if dot_principal_stream_ids is None:
            dot_principal_stream_ids = [
                part.strip()
                for part in str(os.environ.get(DOT_PRINCIPAL_STREAM_IDS_ENV) or "").split(",")
                if part.strip()
            ]
        self.dot_principal_stream_ids: frozenset[str] = frozenset(
            s for s in dot_principal_stream_ids if s
        )
        # Daemon-terminated TLS listener. When a cert/key is configured the
        # daemon binds a SECOND ws server with its own SSLContext; a connection
        # it accepts is TLS by construction (a plain-ws client cannot complete
        # the handshake), which is the ONLY source of `transport_tls`.
        self.dot_tls_port: int = int(
            dot_tls_port if dot_tls_port is not None
            else (os.environ.get(DOT_TLS_PORT_ENV) or 0)
        )
        self.dot_tls_cert: str = str(
            dot_tls_cert if dot_tls_cert is not None
            else (os.environ.get(DOT_TLS_CERT_ENV) or "")
        )
        self.dot_tls_key: str = str(
            dot_tls_key if dot_tls_key is not None
            else (os.environ.get(DOT_TLS_KEY_ENV) or "")
        )
        if dot_tls_binds is None:
            env_binds = [
                part.strip()
                for part in str(os.environ.get(DOT_TLS_BINDS_ENV) or "").split(",")
                if part.strip()
            ]
            dot_tls_binds = env_binds or list(self.binds)
        self.dot_tls_binds: list[str] = [b for b in dot_tls_binds if b] or list(self.binds)
        # v1: the Dot read view (projected `list_sessions` + projected inventory
        # broadcast) is DISABLED unless this toggle is explicitly on. The hello
        # response and error-frame hardening below are unconditional and do NOT
        # depend on this flag. Changing the flag is a restart action.
        if dot_read_enabled is None:
            dot_read_enabled = str(os.environ.get(DOT_READ_ENABLED_ENV) or "").strip().lower() in {
                "1", "true", "yes", "on",
            }
        self.dot_read_enabled: bool = bool(dot_read_enabled)
        #: Opt-in seat operator authority (default OFF). See
        #: SEAT_OPERATOR_AUTHORITY_ENV. Gates BOTH the operator context minted in
        #: `_auth_context` and the role=nexus grant in `Sessions.set_role` (which
        #: keys on the `operator_authenticated` this flag controls), so the two
        #: share one trust policy. Never applied to a Dot principal.
        if seat_operator_authority is None:
            seat_operator_authority = str(
                os.environ.get(SEAT_OPERATOR_AUTHORITY_ENV) or ""
            ).strip().lower() in {"1", "true", "yes", "on"}
        self._seat_operator_authority: bool = bool(seat_operator_authority)
        #: Effective reachable verbs for a Dot principal this run. Read verbs are
        #: included only when the read toggle is on; else they deny by default.
        self._dot_allowed_verbs: frozenset[str] = (
            DOT_BASE_ALLOWED_VERBS | DOT_READ_VERBS if self.dot_read_enabled
            else DOT_BASE_ALLOWED_VERBS
        )
        self._tls_ws_server: Any = None
        #: Connections accepted by the TLS listener. Membership == "this socket
        #: terminated TLS in the daemon", the authenticated transport boundary.
        self._tls_connections: set[Any] = set()
        #: Connections that have EVER authenticated as a Dot principal. Sticky for
        #: the connection's life so a revoked Dot (whose per-RPC dot_principal has
        #: flipped false) cannot fall through the loopback exemption into local
        #: access: the dispatch/broadcast gates key on this, not on the live flag.
        self._client_dot_connections: set[Any] = set()
        #: Sticky per-connection marker for a stream-scoped credential (Cosmo),
        #: mirroring the Dot marker so a revoked scoped credential can never fall
        #: back to loopback/operator rights for the connection's remaining life.
        self._client_scoped_connections: set[Any] = set()
        #: Scoped connections whose latest per-RPC recheck found the credential
        #: revoked, so egress (broadcasts) stops within one heartbeat too.
        self._client_scoped_revoked: set[Any] = set()
        self._client_home_history: set[Any] = set()
        #: Wire-provided client names are claims only. A UI principal enters this
        #: connection-local map only after an auth-v2 proof checks against the
        #: existing operator credential registry.
        self.operator_credential_registry = operator_auth.OperatorCredentialRegistry()
        if hasattr(self.spawnctl, "routing_operator_registry"):
            self.spawnctl.routing_operator_registry = lambda: self.operator_credential_registry
        self._consent_expiry_task: asyncio.Task | None = None
        self._operator_challenges: dict[Any, tuple[str, float]] = {}
        self._connection_trust: dict[Any, operator_auth.ConnectionTrust] = {}
        self._unsupported_records: dict[str, dict[str, Any]] = {}
        self._unsupported_last_logged_at: dict[str, float] = {}
        self.window_schedule: Any = None
        self._ws_server: Any = None
        #: Spawn — and ONLY spawn — waits on this during the boot window: a
        #: spawn arriving before boot reconciliation settles could have its
        #: reservation adopted or released underneath it (QA #18). Default SET
        #: (ungated), so a Server not driven by `main.py`'s boot sequence (unit
        #: tests) is unaffected; `main.py` clears it before bind and sets it once
        #: `reconcile_spawn_intents()` returns. Port-bind-first (spec constraint
        #: 1) is untouched — bootstrap readiness separately gates the welcome.
        self.spawn_ready = asyncio.Event()
        self.spawn_ready.set()
        #: `list_sessions` waits on this during the boot window. The port binds
        #: (spec constraint 1), but the
        #: in-memory inventory is empty until the first `sessions.refresh()`
        #: re-adopts the persisted open rows
        #: AFTER bind — so a restart could serve an empty `list_sessions` and make
        #: every live session vanish from the UI for the adoption window (B10).
        #: Gating just this verb closes that race deterministically instead of
        #: relying on adoption winning it. Default SET (ungated) so a Server not
        #: driven by `main.py`'s boot sequence (unit tests) is unaffected;
        #: `main.py` clears it before bind and sets it once `refresh()` returns.
        self.inventory_ready = asyncio.Event()
        self.inventory_ready.set()
        # Main clears this before bind and releases it after adoption and SHA
        # resolution. Standalone servers retain their existing ready default.
        self.bootstrap_ready = asyncio.Event()
        self.bootstrap_ready.set()
        # ONE generic dispatch table. Unknown types fall through to
        # `unsupported_in_v2` — never a per-verb error branch. Keys and reply
        # types are v1's vocabulary verbatim.
        self.lock_free_reads: set[str] = set()
        from gate_queue import GateQueue, VERBS as GATE_VERBS
        # main attaches the peer route; chat core never imports it.
        self.gate_queue = GateQueue(store, local_host, host_sample=self.host_stats_snapshot)
        self.handlers: dict[str, Handler] = {
            "ping": self._on_ping,
            "hello": self._on_hello,
            "dashboard.visibility": self._on_dashboard_visibility,
            "list_sessions": self._on_list_sessions,
            "inspect_stream": self._on_inspect_stream,
            "thread.read": self._on_thread_read,
            "rename": self._on_rename,
            "set_visibility": self._on_set_visibility,
            "status_card": self._on_status_card,
            "spawn": self._on_spawn,
            "model_routing": self._on_model_routing,
            "assistant.lifecycle": self._on_assistant_lifecycle,
            **{f"consent.{verb}": self._on_consent for verb in ("request", "open", "approve", "deny", "cancel", "status", "push_register", "push_unregister")},
            **{f"consent_key.{verb}": self._on_consent for verb in ("offer", "devices", "open", "accept", "status", "host_status", "decline", "cancel", "revoke", "list")},
            **{f"coordination.spec_issue.{verb}": self._on_qa_issue for verb in ("adjudicate", "diagnose", "show")},
            "await_spawn": self._on_await_spawn,
            "spawn_cancel": self._on_spawn_cancel,
            "spawn_status": self._on_spawn_status,
            "spawn_freeze": self._on_spawn_freeze,
            "spawn_unfreeze": self._on_spawn_unfreeze,
            "reparent": self._on_reparent,
            "close": self._on_close,
            "tell": self._on_tell,
            "send": self._on_send,
            "compact": self._on_compact,
            "transcribe_blob": self._on_transcribe_blob,
            "assistant.brief": self._on_assistant_brief,
            **{"coordination.hold." + action: self._on_coordination_hold for action in ("acquire", "release", "list")},
            **{f"coordination.queue.{action}": self._on_gate_queue for action in GATE_VERBS},
            "assistant.publish": self._on_assistant_publish,
            "assistant.classify": self._on_assistant_classify,
            "assistant.open-discussion": self._on_assistant_classify,
            "assistant.pending-replies": self._on_assistant_pending_replies,
            **{"assistant.owed." + action: self._on_assistant_owed
               for action in ("open", "close", "list", "show", "remind", "edit", "done", "cancel", "snooze", "pause", "resume",
                              "relink", "queue", "reconcile", "checkins")},
            **{"assistant.priorities." + action: self._on_assistant_priorities for action in ("list", "add", "move", "remove", "owner")},
            "assistant.operation": self._on_assistant_operation,
            "work.unattended": self._on_work_unattended,
            "work.report.get": self._on_work_report_get,
            "work.item.seats": self._on_work_item_seats,
            "work.lane.state": self._on_work_lane_state,
            "contact.dispatch.proof": self._on_contact_dispatch_proof,
            "work.owed": self._on_work_owed,
            "work_lanes.updates": self._on_work_lane_updates,
            "work_lanes.updates.seen": self._on_work_lane_updates,
            "work_lanes.list": self._on_work_lanes_list,
            "work_lanes.show": self._on_work_lanes_show,
            "work_lanes.adopt_preview": self._on_work_lanes_adopt_preview,
            "work_lanes.lane_id": self._on_work_lanes_lane_id,
            "assistant.binding": self._on_assistant_binding,
            "assistant.restore": self._on_assistant_restore,
            "assistant.model": self._on_assistant_model,
            "assistant.rebind": self._on_assistant_rebind,
            "assistant.authority": self._on_assistant_authority,
            "assistant.advise": self._on_assistant_advice,
            "assistant.answer": self._on_assistant_advice,
            "assistant.ruling": self._on_assistant_ruling,
            "send_image": self._on_send_image,
            "send.receipt.get": self._on_send_receipt_get,
            "ledger_get": self._on_ledger_get,
            "inbound_audit": self._on_inbound_audit,
            "report": self._on_report,
            "await_report": self._on_await_report,
            "role.set": self._on_role_set,
            "role.get": self._on_role_get,
            "request_stream_events": self._on_request_stream_events,
            "daemon.stats": self._on_daemon_stats,
            "reconcile.status": self._on_reconcile_status,
        }
        self.local_host = local_host
        self.host_transfer: Any = None
        self.watch_wake: Any = None
        if self.sessions is not None:
            self.sessions.retry_self_close_intent = self._retry_self_close_intent
            self.sessions.retry_archive_closes = self._retry_archive_closes
            self.sessions.on_turn_end = self._on_proven_turn_trigger
        self._thread_status_turns: dict[str, asyncio.Task] = {}
        self._turn_end_closes: dict[str, asyncio.Task] = {}
        self._turn_end_closing = False
        self.runtime_sha = ""
        self._host_stats: dict[str, dict[str, Any]] = {}
        self._host_stats_order_lock = asyncio.Lock()
        self._host_stats_order_holder: tuple[str, str | None, str, float] | None = None

    def host_stats_snapshot(self) -> dict[str, dict[str, Any]]:
        return {host: dict(stats) for host, stats in self._host_stats.items()}

    def hosts_stats_frame(self) -> dict[str, Any]:
        return {"type": "hosts.stats", "hosts": self.host_stats_snapshot()}

    @asynccontextmanager
    async def _host_stats_ordered(self):
        """Hold the host-stats order lock; a waiter stalled past the alert threshold logs its holder."""
        alarm = asyncio.get_running_loop().call_later(
            HOST_STATS_ORDER_STALL_ALERT_S, self._host_stats_order_stalled, "merge_host_stats", _monotonic())
        try:
            async with self._host_stats_order_lock:
                alarm.cancel()
                self._host_stats_order_holder = ("merge_host_stats", None, "broadcast", _monotonic())
                try:
                    yield
                finally:
                    self._host_stats_order_holder = None
        finally:
            alarm.cancel()

    @_conn_safe
    def _host_stats_order_stalled(self, waiter: str, waiting_since: float) -> None:
        # Fixed shape: operation names, opaque connection id and timings only.
        now, holder = _monotonic(), self._host_stats_order_holder
        log.warning("host_stats_order_stall %s", json.dumps({
            "waiter": waiter, "waited_ms": _conn_ms(waiting_since, now),
            "holder": holder and {"operation": holder[0], "conn_id": holder[1],
                                  "phase": holder[2], "held_ms": _conn_ms(holder[3], now)},
        }, separators=(",", ":")), extra={"subsystem": "server", "bug_ref": "host_stats_greeting_stall_2026_12"})

    async def merge_host_stats(self, host: str, stats: dict[str, Any]) -> None:
        async with self._host_stats_ordered():
            normalized = validate_machine_stats(stats, host)
            if normalized is None:
                raise ValueError("bad_stats")
            normalized["sampled_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            self._host_stats[host] = normalized
            # broadcast snapshots recipients before its first auth wait. A
            # new subscriber during that wait already replays this sample.
            await self.broadcast(self.hosts_stats_frame())

    # -- lifecycle ---------------------------------------------------------

    async def bind(self, *, start_serving: bool = True) -> int:
        """Bind every interface in `self.binds` on one port.
        Main binds paused, then starts listeners before its paired boot markers.
        Returns the bound port. Call FIRST (spec constraint 1). A list host binds
        all given interfaces on the same port (v1 dual-bind parity: Tailscale IP +
        127.0.0.1); a single bind keeps the plain-string form unchanged."""
        target: Any = self.binds if len(self.binds) > 1 else self.binds[0]
        try:
            self._ws_server = await serve(
                self._handle_client, target, self.port, max_size=WS_MAX_SIZE,
                start_serving=start_serving,
            )
        except OSError as exc:
            bind_errno = exc.errno or errno.EADDRNOTAVAIL
            log.error("v2 bind failed host=%s errno=%s", ",".join(self.binds), bind_errno)
            await self.close()
            if exc.errno is None:
                raise OSError(bind_errno, str(exc)) from exc
            raise

        bound_addresses = {
            (sock.family, sock.getsockname()[0])
            for sock in (getattr(self._ws_server, "sockets", None) or ())
        }
        failed_binds: list[tuple[str, int | None]] = []
        for bind in self.binds:
            try:
                requested_addresses = {
                    (family, sockaddr[0])
                    for family, _type, _proto, _canonname, sockaddr in socket.getaddrinfo(
                        bind,
                        self.port,
                        type=socket.SOCK_STREAM,
                        flags=socket.AI_PASSIVE,
                    )
                }
            except OSError as exc:
                failed_binds.append((bind, exc.errno))
                continue
            if requested_addresses.isdisjoint(bound_addresses):
                failed_binds.append((bind, errno.EADDRNOTAVAIL))

        if failed_binds:
            for bind, bind_errno in failed_binds:
                log.error("v2 bind failed host=%s errno=%s", bind, bind_errno)
            await self.close()
            bind, bind_errno = failed_binds[0]
            raise OSError(
                bind_errno or errno.EADDRNOTAVAIL,
                f"requested bind unavailable: {bind}",
            )

        for sock in getattr(self._ws_server, "sockets", None) or []:
            self.port = sock.getsockname()[1]
            break
        log.info("v2 bound host=%s port=%s", ",".join(self.binds), self.port)
        await self._bind_tls_listener(start_serving=start_serving)
        return self.port

    async def start_serving(self) -> None:
        """Start every paused listener before main announces readiness."""
        assert self._ws_server is not None, "bind() must precede start_serving()"
        await self._ws_server.start_serving()
        if self._tls_ws_server is not None:
            try:
                await self._tls_ws_server.start_serving()
            except OSError as exc:
                # TLS remains optional, including a late listen() failure.
                log.error("v2 tls start failed errno=%s", exc.errno)
                self._tls_ws_server.close()
                await self._tls_ws_server.wait_closed()
                self._tls_ws_server = None

    async def _bind_tls_listener(self, *, start_serving: bool = True) -> None:
        """Bind the optional daemon-terminated TLS (wss) listener for external
        scoped principals. Enablement hinges on a configured cert+key; the port
        may be 0 to pick a free one (tests) while production pins a fixed port. A
        client that reaches this listener necessarily completed a TLS handshake
        with the daemon, which is the sole, non-spoofable source of
        `transport_tls`."""
        if not (self.dot_tls_cert and self.dot_tls_key):
            return
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_context.load_cert_chain(certfile=self.dot_tls_cert, keyfile=self.dot_tls_key)
        target: Any = self.dot_tls_binds if len(self.dot_tls_binds) > 1 else self.dot_tls_binds[0]
        try:
            self._tls_ws_server = await serve(
                self._handle_tls_client, target, self.dot_tls_port,
                ssl=ssl_context, max_size=WS_MAX_SIZE, start_serving=start_serving,
            )
        except OSError as exc:
            # A failed TLS bind must not take the plain listener down; the daemon
            # keeps serving the fleet, and the external path is simply absent.
            log.error("v2 tls bind failed host=%s port=%s errno=%s",
                      ",".join(self.dot_tls_binds), self.dot_tls_port, exc.errno)
            self._tls_ws_server = None
            return
        bound_port = self.dot_tls_port
        for sock in getattr(self._tls_ws_server, "sockets", None) or []:
            bound_port = sock.getsockname()[1]
            break
        self.dot_tls_port = bound_port
        log.info("v2 tls bound host=%s port=%s", ",".join(self.dot_tls_binds), bound_port)

    async def _handle_tls_client(self, websocket: Any) -> None:
        """TLS connections run the same handler, flagged as TLS for their life."""
        self._tls_connections.add(websocket)
        try:
            await self._handle_client(websocket)
        finally:
            self._tls_connections.discard(websocket)

    async def serve_forever(self) -> None:
        assert self._ws_server is not None, "bind() must be called before serve_forever()"
        await self._ws_server.serve_forever()

    def begin_stopping(self) -> None:
        """The stop transition, the one place the stopping flag is set: input
        verbs are refused retryably from here on and spawn admission closes.
        Synchronous, so the signal handler runs it the instant a stop is
        requested, even mid-boot; boot never reopens either once it is set."""
        self._input_stopping = True
        self.spawn_ready.clear()

    @property
    def stopping(self) -> bool:
        return self._input_stopping

    async def drain_input(self, timeout: float) -> int:
        """Wait up to `timeout` for admitted input (each may already have
        committed its pre-input record) to finish its paste and outcome record
        while the Store still runs. Returns how many are still running; `close`
        keeps its own bounded wait for them."""
        if self._detached_send_tasks:
            await asyncio.wait(tuple(self._detached_send_tasks), timeout=max(0.0, timeout))
        return len(self._detached_send_tasks)

    async def close(self, *, deadline: float | None = None) -> None:
        """Stop serving. `deadline` (monotonic) is the daemon's shutdown
        budget: every wait below takes min(its own cap, what remains), and a
        task that ignores cancellation is left behind, not awaited."""
        def within(cap: float) -> float:
            return cap if deadline is None else max(0.0, min(cap, deadline - time.monotonic()))

        async def settle(tasks: Any, cap: float = 3.0) -> None:
            if deadline is None:
                await asyncio.gather(*tasks, return_exceptions=True)
            elif tasks:
                await asyncio.wait(tasks, timeout=within(cap))

        # A cancelled turn-end close leaves its intent for the sweep after restart.
        self._turn_end_closing = True
        turn_end = (*getattr(self, "_turn_end_closes", {}).values(), *getattr(self, "_thread_status_turns", {}).values())
        for task in turn_end:
            task.cancel()
        await settle(turn_end, cap=1.0)
        transfer = getattr(self, 'host_transfer', None)
        if transfer is not None:
            await settle((asyncio.create_task(transfer.stop()),), cap=1.0)
        if self._consent_expiry_task is not None:
            self._consent_expiry_task.cancel()
            await settle((self._consent_expiry_task,), cap=1.0)
            self._consent_expiry_task = None
        # spec_example_2026_01:
        # let accepted sends finish injecting before teardown, then cancel any
        # stragglers so shutdown stays bounded.
        if self._detached_send_tasks:
            pending = tuple(self._detached_send_tasks)
            _, still_running = await asyncio.wait(pending, timeout=within(5.0))
            for task in still_running:
                task.cancel()
            if still_running:
                await settle(still_running)
        if self._mobile_list_task is not None:
            self._mobile_list_task.cancel()
        for task in tuple(self._client_writer_tasks.values()):
            task.cancel()
        self._client_writer_tasks.clear()
        if self._tls_ws_server is not None:
            self._tls_ws_server.close()
            await self._wait_listener_closed(self._tls_ws_server, within(3.0))
            self._tls_ws_server = None
        if self._ws_server is None:
            return
        self._ws_server.close()
        await self._wait_listener_closed(self._ws_server, within(3.0))
        self._ws_server = None

    @staticmethod
    async def _wait_listener_closed(listener: Any, timeout: float) -> None:
        closing = asyncio.ensure_future(listener.wait_closed())
        done, _ = await asyncio.wait({closing}, timeout=timeout)
        if not done:  # never wait on a listener's cancellation past the budget
            closing.cancel()
            closing.add_done_callback(lambda task: None if task.cancelled() else task.exception())
            return
        closing.result()  # a listener error propagates, as wait_for did

    # -- bounded, privacy-safe connection observations --------------------

    def _diag_transport(self, websocket: Any) -> str:
        transport = getattr(websocket, "transport", None)
        extra = getattr(transport, "get_extra_info", lambda _key: None)
        sock = extra("socket")
        if getattr(sock, "family", None) == socket.AF_UNIX:
            return "unix"
        peer = getattr(websocket, "remote_address", None)
        if not isinstance(peer, (tuple, list)) or not peer or not isinstance(peer[0], str):
            return "unknown"
        try:
            address = ipaddress.ip_address(peer[0])
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
        except (ValueError, TypeError):
            return "unknown"
        if address.is_loopback:
            return "loopback"
        local = getattr(websocket, "local_address", None) or extra("sockname")
        binds = self.dot_tls_binds if websocket in self._tls_connections else self.binds
        fleet_listener = isinstance(local, (tuple, list)) and bool(local) and (
            local[0] in binds or "0.0.0.0" in binds or "::" in binds)
        if fleet_listener and any(address in network for network in self._conn_diag_tailnet_networks):
            return "tailnet"
        return "other"

    @_conn_safe
    def _diag_register(self, websocket: Any) -> None:
        if websocket in self._connection_diagnostics:
            return
        queue = self._client_send_queues[websocket]
        state = _ConnectionDiagnostic(_monotonic(), self._diag_transport(websocket),
                                      websocket in self._tls_connections, queue_max=queue.maxsize)
        self._connection_diagnostics[websocket] = state
        queue._conn_diagnostic = state
        self._emit_conn_diag(state, "connect", logging.INFO, queue_max=queue.maxsize)

    @_conn_safe
    def _emit_conn_diag(self, state: _ConnectionDiagnostic, event: str, level: int, **fields: Any) -> None:
        if state.finalized:
            return
        now = _monotonic()
        age = 0 if event == "connect" else _conn_ms(state.started, now)
        payload = dict(schema=1, event=event, conn_id=state.conn_id, age_ms=age,
                       transport=state.transport, tls=state.tls, client_kind=state.client_kind,
                       client_name=state.client_name, client_metadata_source=state.client_metadata_source,
                       app_build=state.app_build, stream_id=state.stream_id, **fields)
        if event == "close":
            payload["duration_ms"] = age
        log.log(level, "conn_diag %s", json.dumps(payload, separators=(",", ":"), allow_nan=False))

    @_conn_safe
    def _diag_store_request(self, state, timing, msg, elapsed, start) -> None:
        end = _request_clocks()
        verb = msg.get("type") if isinstance(msg, dict) else None
        action = "unknown"
        if isinstance(verb, str) and verb in self.handlers and len(verb.encode("utf-8", errors="replace")) <= 64:
            action = request_action_label(verb, msg)
        cpu_ms = "unknown"
        if start and end and end[0] >= start[0]:
            cpu_ms = round((end[0] - start[0]) / 1_000_000, 3)
        fields = dict(conn_id=state.conn_id, action=action, elapsed_ms=round(elapsed * 1000, 3),
                      process_cpu_ms=cpu_ms, checkpoint_overlap="unknown", feature_reader_counted=False,
                      store_scope="completed_writer_history_slow", **timing.fields())
        if timing.reader_waits is not None:
            fields["reader_waits"] = timing.reader_waits
        # SQLite's automatic checkpoints aren't observable here. A single off-loop
        # metadata sample can supply a hint. Never wait for it or queue a backlog.
        if not start or not end or end[1] < start[1] or getattr(self, "_request_stat", None) is not None:
            return _emit_store_request(fields)
        try:
            path = getattr(self.store, "path", None)
            if not path or path == ":memory:":
                return _emit_store_request(fields)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 0.1
            self._request_stat = loop.run_in_executor(None, _main_db_mtime_ns, path)
        except Exception:
            return _emit_store_request(fields)

        # After timeout the slot stays occupied until the actual worker returns.
        # Callbacks retain only the bounded diagnostic fields, no request context.
        emitted = False

        def emit(hint="unknown"):
            nonlocal emitted
            if not emitted:
                emitted = True
                _emit_store_request(fields, hint)

        def finished(future):
            self._request_stat = None
            timer.cancel()
            hint = "unknown"
            if not future.cancelled() and future.exception() is None and loop.time() <= deadline:
                stamp = future.result()
                if isinstance(stamp, int) and 0 < stamp <= end[1]:
                    hint = start[1] <= stamp
            emit(hint)

        timer = loop.call_at(deadline, emit, context=Context())
        self._request_stat.add_done_callback(finished, context=Context())

    def _diag_queue(self, state: _ConnectionDiagnostic, queue: Any = None) -> dict:
        if queue is None and state.snapshot is not None:
            return dict(state.snapshot)
        return dict(queue_depth=sum(state.queued.values()), queue_max=state.queue_max,
                    queue_peak=state.queue_peak, queued_by_type=dict(state.queued))

    def _diag_counters(self, state: _ConnectionDiagnostic, now: float, queue: Any = None) -> dict:
        result = self._diag_queue(state, queue)
        result["traffic"] = {key: dict(value) for key, value in state.traffic.items()}
        for name in ("last_rx", "last_tx", "last_ping", "last_pong"):
            at = getattr(state, name)
            result[name + "_age_ms"] = None if at is None else _conn_ms(at, now)
        result.update(send_lock_wait_max_ms=state.send_lock_wait_max_ms,
                      send_call_max_ms=state.send_call_max_ms)
        return result

    @_conn_safe
    def _diag_snapshot(self, websocket: Any) -> None:
        state = self._connection_diagnostics.get(websocket)
        queue = self._client_send_queues.get(websocket)
        if state is not None and queue is not None:
            state.snapshot = self._diag_queue(state, queue)
            state.snapshot_at = _monotonic()

    @_conn_safe
    def _diag_traffic(self, websocket: Any, frame_type: Any, metric: str) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is not None and not state.finalized:
            state.traffic[_conn_bucket(frame_type)][metric] += 1

    @_conn_safe
    def _diag_enqueued(self, websocket: Any, queue: Any, frame_type: Any) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is None or state.finalized:
            return
        # Unit consumers can replace an empty queue; ownership follows the live queue.
        queue._conn_diagnostic = state
        state.queue_max = queue.maxsize
        bucket = _conn_bucket(frame_type)
        state.queued[bucket] += 1
        state.traffic[bucket]["broadcast_enqueued"] += 1
        state.queue_peak = max(state.queue_peak, queue.qsize())
        self._diag_pressure(state, queue)

    @_conn_safe
    def _diag_removed(self, queue: Any, frame_type: Any, *, coalesced: bool = False) -> None:
        state = getattr(queue, "_conn_diagnostic", None)
        if state is not None and not state.finalized:
            bucket = _conn_bucket(frame_type)
            state.queued[bucket] = max(0, state.queued[bucket] - 1)
            if coalesced:
                state.traffic[bucket]["coalesced"] += 1

    @_conn_safe
    def _diag_pressure(self, state: _ConnectionDiagnostic, queue: Any) -> None:
        if state.finalized:
            return
        now, depth = _monotonic(), queue.qsize()
        if state.high_since is None and depth >= max(1, int(queue.maxsize * 0.80)):
            state.episode += 1
            state.high_since = now
            state.high_emitted = state.last_enter is None or now - state.last_enter >= 60.0
            if state.high_emitted:
                state.last_enter = now
                self._emit_conn_diag(state, "slow_consumer", logging.WARNING, phase="enter",
                    episode=state.episode, episode_ms=0, pressure_episodes_suppressed=state.pressure_suppressed,
                    **self._diag_counters(state, now, queue))
                state.pressure_suppressed = 0
            else:
                state.pressure_suppressed += 1
                state.pressure_suppressed_total += 1
        elif state.high_since is not None and depth <= queue.maxsize // 2:
            if state.high_emitted:
                self._emit_conn_diag(state, "slow_consumer", logging.INFO, phase="recover",
                    episode=state.episode, episode_ms=_conn_ms(state.high_since, now),
                    pressure_episodes_suppressed=state.pressure_suppressed,
                    **self._diag_counters(state, now, queue))
            state.high_since = None
            state.high_emitted = False

    @_conn_safe
    def _diag_force(self, websocket: Any, *, initiator: str, cause: str, cause_source: str,
                    code: int, reason: str) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is not None and not state.finalized and not state.force_emitted:
            state.force_emitted = True
            self._emit_conn_diag(state, "force_close", logging.WARNING, initiator=initiator,
                cause=cause, cause_source=cause_source, close_code=code, close_reason=reason,
                **self._diag_counters(state, _monotonic(), self._client_send_queues.get(websocket)))

    @_conn_safe
    def _diag_rx(self, websocket: Any, raw: Any) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is None or state.finalized:
            return
        state.rx_messages += 1
        state.rx_bytes += _conn_size(raw)
        state.last_rx = _monotonic()
        try:
            msg = json.loads(raw)
            if isinstance(msg, dict) and msg.get("type") == "ping":
                state.last_ping = state.last_rx
        except (ValueError, TypeError):
            pass

    @contextmanager
    def _diag_wait(self, websocket: Any):
        state = self._connection_diagnostics.get(websocket)
        measurement = [_monotonic(), False] if state is not None else None
        try:
            yield measurement
        finally:
            if measurement is not None and not measurement[1]:
                self._diag_acquired(websocket, measurement)

    @_conn_safe
    def _diag_acquired(self, websocket: Any, measurement: Any) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is not None and measurement is not None and not state.finalized:
            state.send_lock_wait_max_ms = max(state.send_lock_wait_max_ms,
                                              _conn_ms(measurement[0], _monotonic()))
            measurement[1] = True

    @contextmanager
    def _diag_send(self, websocket: Any, payload: Any, frame_type: Any, *, broadcast: bool = False):
        state = self._connection_diagnostics.get(websocket)
        started = _monotonic() if state is not None else 0.0
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            self._diag_sent(state, started, payload, frame_type, broadcast, succeeded)

    @_conn_safe
    def _diag_sent(self, state: Any, started: float, payload: Any, frame_type: Any,
                   broadcast: bool, succeeded: bool) -> None:
        if state is None or state.finalized:
            return
        now = _monotonic()
        state.send_call_max_ms = max(state.send_call_max_ms, _conn_ms(started, now))
        if not succeeded:
            return
        size, bucket = _conn_size(payload), _conn_bucket(frame_type)
        prefix = "broadcast" if broadcast else "direct"
        state.traffic[bucket][prefix + "_sent"] += 1
        state.traffic[bucket][prefix + "_sent_bytes"] += size
        state.tx_messages += 1
        if frame_type not in {"welcome", "hello.error"}:
            state.non_handshake_tx += 1
        state.tx_bytes += size
        state.last_tx = now
        if bucket == "pong":
            state.last_pong = now

    @staticmethod
    def _diag_frame_type(frame: Any) -> str:
        def kind(value):
            # Preserve handshake identity for the whole-connection access count;
            # traffic buckets and emitted diagnostic types remain unchanged.
            return value if isinstance(value, str) and value in {"welcome", "hello.error"} else _conn_bucket(value)
        if isinstance(frame, _EncodedFrame):
            return kind(frame.frame_type)
        if isinstance(frame, dict):
            return kind(frame.get("type"))
        # Only already-encoded direct frames lack a top-level object here.
        try:
            decoded = json.loads(frame)
            return kind(decoded.get("type")) if isinstance(decoded, dict) else "other"
        except (TypeError, ValueError):
            return "other"

    @_conn_safe
    def _diag_hello_metadata(self, websocket: Any, msg: dict) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is None:
            return
        client = msg.get("client")
        if state.client_metadata_source != "verified_credential":
            state.client_name = client if isinstance(client, str) and client in _CONN_CLIENTS else "unknown"
            state.client_kind = _CONN_CLIENTS.get(state.client_name, "unknown")
            state.client_metadata_source = "hello_claim"
        # Values and their hashes are only compared transiently, never retained.
        secret_values = []
        for key in ("token", "stream_token", "local_admin_token", "secret", "proof", "nonce", "credential_id"):
            value = msg.get(key)
            if isinstance(value, str):
                secret_values.append(value)
        auth = msg.get("auth_v2")
        if isinstance(auth, dict):
            secret_values.extend(value for key, value in auth.items()
                                 if key in {"secret", "proof", "nonce", "credential_id"} and isinstance(value, str))
        forbidden = set(secret_values)
        forbidden.update(hashlib.sha256(value.encode("utf-8")).hexdigest() for value in secret_values)
        state.app_build = None
        for key in ("build_sha", "app_build", "build_number"):
            value = msg.get(key)
            pattern = r"[0-9a-f]{7,40}" if key == "build_sha" else r"(?:[0-9]{1,10}|[0-9]{1,10}\.[0-9]{1,10}\.[0-9]{1,10}(?:\+[0-9]{1,10})?)"
            if isinstance(value, str) and value not in forbidden and re.fullmatch(pattern, value):
                state.app_build = value
                break

    @_conn_safe
    def _diag_auth_observe(self, websocket: Any, msg: dict, context: dict, elapsed: float) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is None or state.finalized:
            return
        current = _CONN_AUTH.get()
        decision = current if (current is not None and current.websocket is websocket
                               and not current.finished and current.owner is asyncio.current_task()) else _AuthDiagnostic(
            websocket, "revalidation", _monotonic())
        decision.elapsed += elapsed
        decision.explicit |= self._token_auth_requested(msg) or "auth_v2" in msg
        trust = self._connection_trust.get(websocket)
        if context.get("scoped_principal"):
            decision.successes["scoped_v2"] = _conn_stream(context.get("scope_stream"))
        elif trust is not None and getattr(trust, "scope", None):
            decision.failures["scoped_v2"] = "revoked"
        if self._operator_authenticated(websocket):
            decision.successes["operator_v2"] = None
        if context.get("service_attempted"):
            if context.get("service_authenticated"):
                decision.successes["system_token"] = None
            else:
                decision.failures["system_token"] = "revoked" if "system_token" in state.auth_states and not self._token_auth_requested(msg) else "system_producer_auth_required"
        if context.get("token_verified"):
            decision.successes["seat_token"] = _conn_stream(context.get("stream_id"))
        elif context.get("reason_code") and not context.get("service_attempted"):
            reason = context["reason_code"]
            decision.failures["seat_token"] = reason if reason in _CONN_REASONS else "internal-error"
        if context.get("local_admin_verified"):
            decision.successes["local_admin"] = None
        if decision is not current:
            self._diag_auth_finish(decision)

    @_conn_safe
    def _diag_auth_failure(self, websocket: Any, reason: str, method: str | None = None) -> None:
        decision = _CONN_AUTH.get()
        if (decision is None or decision.websocket is not websocket or decision.finished
                or decision.owner is not asyncio.current_task()):
            return
        if reason == DOT_REQUIRES_TLS_CODE:
            reason = "tls_required"
        # Generic admission gates must not overwrite precise verification
        # failures; a separately attempted credential remains observable.
        if (method is not None and method not in decision.failures) or not decision.failures:
            method = method or next((m for m in _CONN_METHODS if m in decision.successes), "none")
            decision.failures[method] = reason if reason in _CONN_REASONS else "internal-error"

    @_conn_safe
    def _diag_admitted(self, websocket: Any, msg: dict, events_mode: str, snapshot_requested: bool) -> None:
        state = self._connection_diagnostics.get(websocket)
        decision = _CONN_AUTH.get()
        if state is None or decision is None or decision.websocket is not websocket:
            return
        state.events_mode = events_mode
        state.snapshot_requested = snapshot_requested
        state.work_lanes_v1 = self._client_wants_work_lanes(msg)
        if not decision.successes and not decision.failures and self._is_loopback_client(websocket):
            decision.successes["loopback"] = None
        self._diag_auth_finish(decision)

    @_conn_safe
    def _diag_auth_finish(self, decision: _AuthDiagnostic) -> None:
        if decision.finished:
            return
        decision.finished = True
        state = self._connection_diagnostics.get(decision.websocket)
        if state is None or state.finalized:
            return
        now = _monotonic()
        # One successful principal, selected by the fixed enforcement precedence.
        method = next((m for m in _CONN_METHODS if m in decision.successes), None)
        if method is not None:
            # Method precedence does not erase an independently verified seat.
            stream = decision.successes.get("scoped_v2") or decision.successes.get("seat_token")
            if stream is not None:
                state.stream_id = stream
            trust = self._connection_trust.get(decision.websocket)
            if method in {"operator_v2", "scoped_v2"} and trust is not None:
                name = trust.client_kind
                state.client_name = name if name in _CONN_CLIENTS else "unknown"
                state.client_kind = _CONN_CLIENTS.get(state.client_name, "unknown")
                state.client_metadata_source = "verified_credential"
            elif method == "system_token":
                state.client_kind, state.client_name = "service", "system-producer"
                state.client_metadata_source = "verified_credential"
                state.stream_id = None
        decisions = [(m, r) for m, r in decision.failures.items()]
        if method is not None and method not in decision.failures:
            decisions.append((method, None))
        for selected, reason in decisions:
            signature = (reason, decision.successes.get(selected))
            repeated = state.auth_states.get(selected) == signature
            state.auth_states[selected] = signature
            state.auth_state = "failed" if reason else "accepted"
            if repeated and (reason is None or not decision.explicit):
                continue
            window = int(max(0.0, now - state.started) // 60.0)
            if window != state.auth_window:
                state.auth_window, state.auth_count = window, 0
            if state.auth_count >= 5:
                state.auth_suppressed += 1
                state.auth_suppressed_total += 1
                continue
            state.auth_count += 1
            fields = dict(auth_method=selected, auth_stage=decision.stage,
                          auth_elapsed_ms=max(0, int(decision.elapsed * 1000)),
                          auth_suppressed=state.auth_suppressed)
            state.auth_suppressed = 0
            if reason:
                fields["reason"] = reason
            else:
                fields.update(events_mode=state.events_mode, snapshot_requested=state.snapshot_requested,
                              work_lanes_v1=state.work_lanes_v1)
            self._emit_conn_diag(state, "auth_fail" if reason else "auth_ok",
                                 logging.WARNING if reason else logging.INFO, **fields)

    @_conn_safe
    def _diag_finalize(self, websocket: Any, termination: str, error: Any = None) -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is None or state.finalized:
            return
        try:
            protocol = getattr(websocket, "protocol", None)
            evidence = error if isinstance(error, ConnectionClosed) else state.close_exception
            received = getattr(protocol, "close_rcvd", None) or getattr(evidence, "rcvd", None)
            sent = getattr(protocol, "close_sent", None) or getattr(evidence, "sent", None)
            order = getattr(protocol, "close_rcvd_then_sent", None)
            if order is None:
                order = getattr(evidence, "rcvd_then_sent", None)
            initiator = "peer" if order is True else "server" if order is False else "server" if state.local_close else "unknown"
            def code(frame):
                value = getattr(frame, "code", None)
                return value if isinstance(value, int) and not isinstance(value, bool) else None
            sent_code, received_code = code(sent), code(received)
            sent_reason, received_reason = _conn_reason(getattr(sent, "reason", None)), _conn_reason(getattr(received, "reason", None))
            chosen = sent if initiator == "server" and sent is not None else received if received is not None else sent
            close_code, close_reason = code(chosen), _conn_reason(getattr(chosen, "reason", None))
            if chosen is None:
                terminal = getattr(websocket, "close_code", None)
                close_code = terminal if isinstance(terminal, int) and not isinstance(terminal, bool) else None
                close_reason = "unknown"
            if received_code == 4000 and received_reason in {"liveness_force_close", "focused_heartbeat_timeout"}:
                self._diag_force(websocket, initiator="peer", cause="liveness", cause_source="peer_close_frame", code=4000, reason=received_reason)
            elif sent_code == 1011 and sent_reason == "keepalive_ping_timeout":
                self._diag_force(websocket, initiator="server", cause="liveness", cause_source="protocol_close", code=1011, reason=sent_reason)
            if termination == "transport_lost":
                if received is not None and sent is not None:
                    termination = "handshake"
                elif state.writer_failed:
                    termination = "writer_failed"
            now = _monotonic()
            queue = self._client_send_queues.get(websocket)
            self._emit_conn_diag(state, "close", logging.INFO, initiator=initiator,
                termination=termination, close_code=close_code, close_reason=close_reason,
                close_sent_code=sent_code, close_received_code=received_code,
                close_sent_reason=sent_reason, close_received_reason=received_reason,
                auth_state=state.auth_state, rx_messages=state.rx_messages, rx_bytes=state.rx_bytes,
                tx_messages=state.tx_messages, tx_bytes=state.tx_bytes,
                non_handshake_tx=state.non_handshake_tx,
                queue_snapshot_age_ms=0 if queue is not None or state.snapshot_at is None else _conn_ms(state.snapshot_at, now),
                auth_suppressed_total=state.auth_suppressed_total,
                pressure_episodes_suppressed_total=state.pressure_suppressed_total,
                **self._diag_counters(state, now, queue))
        finally:
            state.finalized = True
            self._connection_diagnostics.pop(websocket, None)

    # -- connection --------------------------------------------------------

    async def _handle_client(self, websocket: Any) -> None:
        # Reserve before allocating a writer, queue, diagnostics or bootstrap waits.
        if self._admission_connections >= self._admission_connection_limit:
            await websocket.close(code=1013, reason="server_overloaded")
            return
        self._admission_connections += 1
        safe_context = _CONN_LOG_SAFE.set(True)
        termination = "welcome_failed"
        error = None
        try:
            self._register_client(websocket, broadcast=False)
            if not self.bootstrap_ready.is_set():
                ready = asyncio.create_task(self.bootstrap_ready.wait())
                closed = asyncio.create_task(websocket.wait_closed())
                try:
                    await asyncio.wait((ready, closed), return_when=asyncio.FIRST_COMPLETED)
                    if closed.done():
                        return
                finally:
                    for pending in (ready, closed):
                        if not pending.done():
                            pending.cancel()
                    await asyncio.gather(ready, closed, return_exceptions=True)
                if getattr(websocket, "close_code", None) is not None:
                    return
            await self._handle_client_inner(websocket)
            state = self._connection_diagnostics.get(websocket)
            if state is not None and state.welcome_complete:
                termination = "transport_lost"
        except asyncio.CancelledError as exc:
            termination, error = "handler_cancelled", exc
            raise
        except BaseException as exc:
            state = self._connection_diagnostics.get(websocket)
            termination = "handler_error" if state is not None and state.welcome_complete else "welcome_failed"
            error = exc
            raise
        finally:
            # Unregister is not a close receipt: writer/eviction can reach it first.
            # This also releases maps after the old welcome-failure early return.
            self._unregister_client(websocket)
            self._diag_finalize(websocket, termination, error)
            self._admission_connections -= 1
            _CONN_LOG_SAFE.reset(safe_context)

    def _admission_principal(self, websocket: Any) -> tuple[str, str]:
        seat = self._client_authenticated_streams.get(websocket)
        if seat:
            return ("seat", seat)
        service = self._client_system_producers.get(websocket)
        if service:
            return ("service", service)
        trust = self._connection_trust.get(websocket)
        if trust is not None and trust.credential_id:
            return ("credential", trust.credential_id)
        return ("shared", "local" if self._is_loopback_client(websocket) else "preauth")

    def _refuse_request(self, websocket: Any, request: dict) -> None:
        verb = request.get("type")
        known = (isinstance(verb, str) and verb in self.handlers
                 and len(verb.encode("utf-8", errors="replace")) <= 64)
        rid = request.get("request_id")
        # Bound the encoded response even for hostile correlation fields.
        if isinstance(rid, str):
            rid = rid.encode("utf-8", errors="replace")[:128].decode("utf-8", errors="ignore")
        elif len(json.dumps(rid, ensure_ascii=False).encode("utf-8", errors="replace")) > 128:
            rid = None
        if request.get("protocol") == 2 and isinstance(verb, str) and verb in {"upload_blob_init", "upload_blob_chunk"}:
            frame = {"type": "upload_blob.error", "request_id": rid,
                     "protocol": 2, "error_code": "upload_quota"}
        else:
            frame = {"type": f"{verb}.error" if known else "protocol.error",
                     "request_id": rid, "error_code": "server_overloaded", "retryable": True}
        if (self._admission_principal(websocket) != ("shared", "preauth")
                and websocket not in self._operator_rejected and websocket not in self._client_dot_connections):
            refused_before_input(frame)
        self._enqueue(websocket, frame["type"], _Refusal(json.dumps(frame)))

    async def _handle_client_inner(self, websocket: Any) -> None:
        # v1 parity: speak first. It uses the same send lock as RPC results, so
        # a client that sends hello without waiting still receives welcome first.
        nonce, expires_at = operator_auth.new_nonce()
        self._operator_challenges[websocket] = (nonce, expires_at)
        if not await self._send_direct(websocket, json.dumps(_welcome_frame(
            nonce=nonce, expires_at=expires_at, runtime_sha=self.runtime_sha,
        ))):
            return
        state = self._connection_diagnostics.get(websocket)
        if state is not None:
            state.welcome_complete = True
        inflight: set[asyncio.Task] = set()
        limit = asyncio.create_task(self._limit_sign_in(websocket))
        hello_barrier: asyncio.Task | None = None
        try:
            async for raw in websocket:
                started = _monotonic()
                received_at = time.time()
                self._diag_rx(websocket, raw)
                # One task per request: a verb that parks (`await_report`) must
                # not hold up the requests behind it. Replies correlate by
                # `request_id`, so out-of-order completion is expected.
                try:
                    request = json.loads(raw)
                except (ValueError, TypeError):
                    request = None
                request = request if isinstance(request, dict) else {}
                verb = request.get("type")
                is_hello = verb == "hello"
                send_ingress = None
                if verb == "send":
                    operator_at_ingress = self._operator_authenticated(websocket)
                    # A pipelined send can lose credit before hello establishes its authority.
                    if operator_at_ingress or (hello_barrier is not None and not hello_barrier.done()):
                        send_ingress = (started, operator_at_ingress)
                        send_counter.emit("send_outer_ingress", {
                            "request_hash": _send_request_hash(request.get("request_id")),
                            "attribution": "operator" if operator_at_ingress else "unknown",
                        })
                principal = self._admission_principal(websocket)
                durable = _is_send_frame(raw, self._file_services)
                pool = "durable" if durable else "ordinary"
                # Discarded voice takes may still await the transcription
                # backend. Keep them bounded without consuming upload/UI credits.
                if isinstance(verb, str) and verb in {"await_report", "await_spawn", "transcribe_blob"}:
                    pool = "parked"
                elif verb == "daemon.stats" and principal != ("shared", "preauth"):
                    pool = "diag"
                elif isinstance(verb, str) and verb in {"ping", "spawn_cancel"} and principal != ("shared", "preauth"):
                    pool = "control"
                raw_size = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
                safe_verb = (verb if isinstance(verb, str) and verb in self.handlers
                             and len(verb.encode("utf-8", errors="replace")) <= 64 else "unknown")
                diagnostic = self._connection_diagnostics.get(websocket)
                credit = self._admission_pools[pool].acquire(
                    websocket, principal, raw_size, verb=safe_verb,
                    connection_id=diagnostic.conn_id if diagnostic is not None else None)
                if credit is None:
                    self._refuse_request(websocket, request)
                    continue
                received_token = _HELLO_RECEIVED_AT.set((websocket, received_at) if is_hello else None)
                try:
                    task = asyncio.create_task(self._serve_after_hello(
                        websocket, raw, hello_barrier, credit, send_ingress))
                finally:
                    _HELLO_RECEIVED_AT.reset(received_token)
                task.add_done_callback(credit.release)
                if is_hello:
                    hello_barrier = task
                # spec_example_2026_01:
                # an accepted send or answer must NOT be aborted when this
                # submitter disconnects, so track send tasks at daemon level
                # instead of in `inflight` (which the finally below cancels).
                if durable:
                    self._detached_send_tasks.add(task)
                    task.add_done_callback(self._detached_send_tasks.discard)
                else:
                    inflight.add(task)
                    task.add_done_callback(inflight.discard)
        except ConnectionClosed as exc:
            state = self._connection_diagnostics.get(websocket)
            if state is not None:
                state.close_exception = exc
        finally:
            limit.cancel()
            for task in inflight:
                task.cancel()
            # Drain the cancelled request tasks before tearing blob uploads down:
            # a cancelled `upload_blob_chunk` task may still be mid-`_append`/
            # `_finish` in the blob executor, and `abort_connection` must not
            # race that disk work (close/unlink an fd or temp file it is using).
            # Awaiting here lets each task unwind (its executor slice completes,
            # its per-upload lock releases) so teardown is race-free.
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)
            self._unregister_client(websocket)
            # The connection owns its in-flight blob uploads; drop their partial
            # state (fd, temp file) now that it is gone. A later chunk for the
            # same request_id then meets `upload_blob_unknown_request_id`.
            if self.blobs is not None:
                await self.blobs.abort_connection(websocket)
            if self.chat_videos is not None:
                await self.chat_videos.abort_connection(websocket)

    async def _serve_after_hello(self, websocket: Any, raw: Any, barrier: asyncio.Task | None,
                                 credit: _RequestCredit, send_ingress: tuple[float, bool] | None = None) -> None:
        # CLI callers may send the RPC immediately after hello. Authenticate
        # that hello first, without serializing long-running ordinary RPCs.
        if barrier is not None:
            try:
                await asyncio.shield(barrier)
            except asyncio.CancelledError:
                # Disconnect cancels hello, not its admitted durable followers.
                # Explicit cancellation of this request must still propagate.
                if (not _is_send_frame(raw, self._file_services) or not barrier.cancelled()
                        or asyncio.current_task().cancelling()):
                    raise
            # Only an unbound charge moves to an identity established by hello.
            # A captured known-principal charge survives disconnect/map removal.
            principal = self._admission_principal(websocket)
            if (credit.principal[0] == "shared" and principal[0] != "shared"
                    and not credit.transfer(principal)):
                try:
                    request = json.loads(raw)
                except (ValueError, TypeError):
                    request = None
                self._refuse_request(websocket, request if isinstance(request, dict) else {})
                return
        if send_ingress is None:
            await self._serve(websocket, raw)
        else:
            await self._serve(websocket, raw, send_ingress=send_ingress)

    async def _serve(self, websocket: Any, raw: Any, *, send_ingress: tuple[float, bool] | None = None) -> None:
        """Only a completed daemon write under 1 s counts as timely. Client receipt is unmeasured."""
        # Reply frames write straight to their originating socket. A handler may
        # return an async iterator to STREAM frames (blob fetch: 1 MiB slices
        # read + encoded off-loop, one at a time, so the loop never holds the
        # whole blob); the per-client send lock keeps blob slices contiguous.
        # Correlated history chunks instead yield the socket between frames.
        try:
            request = json.loads(raw)
        except (TypeError, ValueError):
            request = None
        if isinstance(request, dict) and request.get("type") == "hello":
            result = await self._dispatch(raw, websocket=websocket)
            # Subscribe, refresh replay and request the socket send lock
            # without yielding. Never wait for another recipient's token
            # check in a stats merge. Later samples queue behind this replay.
            result = self._admit_hello(websocket, result)
            await self._send_direct(websocket, result, request_type="hello", request_id=request.get("request_id"))
            return
        request_id = request.get("request_id") if isinstance(request, dict) else None
        send_started, operator_at_ingress = send_ingress or (None, False)
        if send_started is not None and not (operator_at_ingress or self._operator_authenticated(websocket)):
            send_started = None
        result = await self._dispatch(raw, websocket=websocket)
        if isinstance(request, dict) and websocket in self._client_send_locks and self._was_served(request, result):
            self._client_served.add(websocket)
        await asyncio.sleep(0)
        sent = False
        try:
            sent = await self._send_direct(
                websocket, result,
                interleave_history=isinstance(request, dict) and request.get("type") == "request_stream_events",
                request_type=request.get("type") if isinstance(request, dict) else None,
                request_id=request_id,
            )
        except Exception as exc:
            # A secret reveal's reply holds the value: a failed write is logged by its type alone, never
            # raised on to the task's unretrieved-exception log with its text. The card stays used.
            if not (isinstance(request, dict) and request.get("type") == "secret.reveal"):
                raise
            log.warning("secret.reveal reply not sent error=%s", type(exc).__name__)
        finally:
            if send_started is not None and request_id:
                send_counter.emit("send_outer_reply", {
                    "elapsed_ms": round((_monotonic() - send_started) * 1000, 3),
                    "request_hash": _send_request_hash(request_id),
                    "written": sent,
                })
        if isinstance(request, dict) and request.get("type") in {
            "notification.resolve", "notification.resolve_by_dedup", "prompt.answer",
            "voice_answer.answer",
        }:
            for frame in result:
                if isinstance(frame, dict):
                    if _CONN_LOG_SAFE.get() or websocket in self._connection_diagnostics:
                        log.info("answer response socket_send=%s", "completed" if sent else "failed",
                                 extra={"subsystem": "server", "bug_ref": "notification_answer_disconnect_delivery_2026_09"})
                    else:
                        # Preserve the standalone telemetry API; accepted sockets,
                        # including detached work after finalization, use only the
                        # fixed outcome above.
                        notification = frame.get("notification") or {}
                        question = frame.get("question") or {}
                        log.info("answer response send request_id=%s nid=%s type=%s socket_send=%s",
                                 frame.get("request_id"), notification.get("notification_id")
                                 or question.get("notification_id") or request.get("notification_id"),
                                 frame.get("type"), "completed" if sent else "failed",
                                 extra={"subsystem": "server", "bug_ref": "notification_answer_disconnect_delivery_2026_09"})

    @staticmethod
    def _was_served(request: dict[str, Any], result: Any) -> bool:
        """Whether this answer shows that the connection may be here. Open requests and refusals do not."""
        verb = request.get("type")
        if verb in _OPEN_VERBS:
            return False
        if hasattr(result, "__aiter__"):
            return True
        errors = [frame for frame in result if isinstance(frame, dict) and str(frame.get("type") or "").endswith(".error")]
        if verb in _SATELLITE_VERBS:
            return not any(frame.get("error", frame.get("error_code")) in _SATELLITE_REFUSED for frame in errors)
        return not errors

    def _signed_in(self, websocket: Any) -> bool:
        return websocket in self._client_snapshot_requested and websocket not in self._operator_rejected

    def _sign_in(self, websocket: Any, auth: dict[str, Any]) -> None:
        """The hello is accepted. From here on, with no await in between, updates reach this connection."""
        if (websocket not in self._client_send_locks or websocket in self._client_system_producers
                or not (self._is_loopback_client(websocket) or self._operator_authenticated(websocket)
                        or websocket in self._client_authenticated_streams)):
            return
        if auth.get("token_verified") and not self._operator_authenticated(websocket):
            self._client_seat_sign_ins.add(websocket)
        else:
            self._client_seat_sign_ins.discard(websocket)
        self._clients.add(websocket)

    async def _limit_sign_in(self, websocket: Any) -> None:
        """Close a connection that never signs in and never has a request served. One that waits for an answer stays."""
        while True:
            await asyncio.sleep(SIGN_IN_LIMIT_S)
            if self._signed_in(websocket) or websocket in self._client_served:
                return
            if not any(credit.websocket is websocket for pool in self._admission_pools.values()
                       for credit in pool.credits.values()):
                await self._close_ws(websocket, 1008, "sign_in_timeout")
                return

    def _close_revoked(self) -> None:
        """Close what was signed in with a credential that is revoked now. Reads the registry only after it changed."""
        try:
            found = os.stat(self.operator_credential_registry.path)
            seen = (found.st_ino, found.st_mtime_ns, found.st_size)
            if seen == self._registry_seen:
                return
            credentials = self.operator_credential_registry.load().credentials
        except (AttributeError, OSError, ValueError):
            return
        self._registry_seen = seen
        for websocket, trust in tuple(self._connection_trust.items()):
            if (credentials.get(trust.credential_id) or {}).get("revoked_at"):
                self._unregister_client(websocket)
                asyncio.create_task(self._close_ws(websocket, 1008, "operator_credential_revoked"))

    def _gets_updates(self, websocket: Any) -> bool:
        """Asked with no await before an update leaves: it may have waited while its sign-in ended."""
        self._close_revoked()
        return websocket in self._clients

    async def _still_signed_in(self, websocket: Any) -> bool:
        """A remote seat proves its token for every update, a local one as soon as its session is no longer open."""
        if self._operator_authenticated(websocket):
            return True
        if self._is_loopback_client(websocket) and (
                websocket not in self._client_seat_sign_ins or self.sessions is None
                or self.sessions.has_open(self._client_authenticated_streams.get(websocket))):
            return True
        return bool((await self._auth_context(websocket, {})).get("token_verified"))

    def _admit_hello(self, websocket: Any, result: list[Any]) -> list[Any]:
        """Admit host-stats fanout beside a fresh replay; no await, so no newer merge can interleave."""
        if any(isinstance(frame, dict) and frame.get("type") == "hello.error" for frame in result):
            return result
        if (websocket not in self._client_system_producers and (
                self._is_loopback_client(websocket)
                or self._operator_authenticated(websocket)
                or websocket in self._client_authenticated_streams)):
            self._activate_client(websocket)
        return [
            self.hosts_stats_frame()
            if isinstance(frame, dict) and frame.get("type") == "hosts.stats"
            else frame
            for frame in result
        ]

    def _origin_invalidation_authorized(self, websocket, credentials=None):
        return (self._client_assistant_composite_v1.get(websocket, False)
                and self._current_operator_authorized(websocket, credentials))

    def _current_operator_authorized(self, websocket, credentials=None):
        trust = self._connection_trust.get(websocket)
        if (not self._operator_authenticated(websocket) or websocket in self._client_authenticated_streams
                or trust is None):
            return False
        if credentials is None:
            try:
                credentials = self.operator_credential_registry.load().credentials
            except (OSError, ValueError):
                return False
        credential = credentials.get(trust.credential_id)
        return bool(credential and not credential.get("revoked_at") and not credential.get("scope")
                    and credential.get("client_kind") == trust.client_kind)

    def _home_delivery_authorized(self, websocket, frame_type):
        # Personal updates can wait behind the send lock. Named phones also
        # receive Home messages and cards through the shared broadcast queue.
        if frame_type in ("home.started", "dashboard.visibility.changed"):
            return self._current_operator_authorized(websocket)
        if frame_type in ("chat.event", "notification"):
            trust = self._connection_trust.get(websocket)
            if trust and self.hooks.home_sender(f"operator:{trust.credential_id}"):
                return self._current_operator_authorized(websocket)
        return True

    def _thread_labels_enabled(self, websocket):
        composite = self.assistant_composite
        return bool(getattr(self, "thread_ledger", None) is not None and getattr(composite, "enabled", False)
                    and composite.config.name == primary_assistant_name() and composite.config.direct_primary
                    and self._origin_invalidation_authorized(websocket)
                    and self.shows_stream({"_client_websocket": websocket}, composite.config.stream_id))

    async def broadcast(self, frame: dict[str, Any]) -> None:
        """Project a top-level frame for each connected client before enqueue."""
        frame_type = str(frame.get("type") or "")
        if frame_type == BROADCAST_FAILED:
            await self._close_failed_broadcast_stream(frame)
            return
        chat_wake = getattr(self, "chat_commit_wake", None)
        if chat_wake is not None and frame_type == "chat.event":
            chat_wake.wake()
        commit_observer = getattr(self, "chat_commit_observer", None)
        if commit_observer is not None and frame_type == "chat.event":
            commit_observer(frame.get("event") or {})
        if frame_type == 'notification' and str((frame.get('notification') or {}).get('producer') or '').startswith('consent.'):
            await self._publish_consent()
            return
        if self._clients:
            self._close_revoked()
        recipients = self._host_stats_clients if frame_type == "hosts.stats" else self._clients
        if not recipients:
            return
        if frame_type == "chat.event" and isinstance(frame.get("event"), dict):
            # Once per event; the commit observers above still see the whole event.
            frame = {**frame, "event": _strip_unread_raw_copies(frame["event"])}
        # All connected clients with the same subscription receive the same
        # projected frame. Render it once per subscription group instead of
        # rebuilding and JSON-encoding a fleet inventory for every socket.
        groups: dict[
            tuple[bool, frozenset[str] | None, frozenset[str], bool, str, bool, bool, bool, bool, bool, str | bool | None, Any], list[Any],
        ] = {}
        origin_credentials = None
        if frame_type in ORIGIN_FRAMES or _thread_summary(frame_type, frame):
            try:
                origin_credentials = (await asyncio.to_thread(self.operator_credential_registry.load)).credentials
            except (OSError, ValueError):
                return
        for websocket in tuple(recipients):
            if websocket in self._client_system_producers:
                continue
            if origin_credentials is not None and not self._origin_invalidation_authorized(websocket, origin_credentials):
                continue
            if frame_type == "work_lanes.inventory" and self.work_lanes is not None:
                if websocket in self._client_dot_connections or websocket in self._client_scoped_connections:
                    continue
                if (websocket in self.work_lanes.update_clients) != ("updates_new" in frame):
                    continue
            if not await self._still_signed_in(websocket):
                continue
            key = (
                bool(self._client_include_subagents.get(websocket, False)),
                self._client_opened_by_host_ids.get(websocket),
                self._client_exclude_event_types.get(websocket, frozenset()),
                self._operator_authenticated(websocket),
                # events_mode partitions the group: `_frame_for_client` reduces
                # session.inventory for summary clients, so a summary and a full
                # client must not share one rendered projection.
                self._client_events_mode.get(websocket, "full"),
                # Composite inventory and events differ by negotiated capability.
                # Never reuse an unsupported client's projection for a capable one.
                bool(self._client_assistant_composite_v1.get(websocket, False)),
                bool(self._client_work_lanes_v1.get(websocket, False)),
                websocket in self._client_status_log_v1,
                bool(self._client_assistant_input_results_v1.get(websocket, False)),
                frame_type in {"session.inventory", "working.state"} and self._uses_mobile_summary(websocket),
                # A private chat's question, its mark on an item, its report and its schedule are for its own person only.
                reader_view(frame, self._lane_reader(websocket)) if frame_type == "work_lanes.inventory"
                else ("_reader" in frame or frame_type == "notification"
                      and "_thread_direct_audience" in (frame.get("notification") or {}))
                and self._lane_reader(websocket),
                # A restricted connection never shares a copy. `_frame_for_client` decides for it alone.
                websocket if websocket in self._client_dot_connections or websocket in self._client_scoped_connections
                or websocket in self._contact_proof_clients else None,
            )
            groups.setdefault(key, []).append(websocket)
        for clients in groups.values():
            # Proof rejection is connection-bound, unlike the shared projection.
            # Recheck after grouping's awaited auth checks and before choosing a
            # representative, so neither member order can bypass or poison it.
            clients = [client for client in clients if client in self._clients and client not in self._operator_rejected]
            if not clients:
                continue
            projected = self._frame_for_client(clients[0], frame_type, frame, origin_credentials=origin_credentials)
            if projected is None:
                continue
            encoded = _encode_frame(projected)
            if frame_type == "chat.event":
                event = projected.get("event")
                if (isinstance(event, dict) and event.get("provider") == "composite" and event.get("kind") == "ASSIST_TEXT"
                        and str(event.get("message_id")).startswith("publication:")
                        and isinstance(event.get("raw"), dict) and event["raw"].get("assistant_composite") is True):
                    encoded = _LivePublication(encoded)
            if frame_type == "session.inventory" and self._uses_mobile_summary(clients[0]):
                clients = self._mobile_lists_due(clients, projected)
            self._enqueue_changed(clients, frame_type, encoded)

        # A committed ingest batch can call broadcast repeatedly without any
        # awaited operation suspending. Give the existing socket writers a turn
        # before the next frame; otherwise a healthy reader's bounded queue can
        # overflow solely because its writer never ran. A blocked writer still
        # accumulates pressure and follows the unchanged overflow policy.
        await asyncio.sleep(0)

    def _enqueue_changed(self, clients: list[Any], frame_type: str, encoded: str) -> None:
        # Per-client byte-identical suppression for coalescible (latest-wins)
        # frames: a frame equal to the one this client was last sent for the
        # same key carries no new visible state. Append-only frames
        # (chat.event) are never deduped.
        dedupe = frame_type in COALESCIBLE_BROADCAST_FRAME_TYPES
        key = self._coalesce_frame_key(frame_type, encoded) if dedupe else None
        digest = hash(encoded) if dedupe else 0
        for websocket in clients:
            # Suppress only a frame byte-identical to the one last DELIVERED
            # to this client for the same key — the digest is recorded by the
            # writer loop AFTER a successful send, never at enqueue, so a
            # frame coalesced-away or dropped before delivery is re-sent (it
            # was never delivered) and the client always converges.
            if (dedupe
                    and self._client_last_sent_digest.get(websocket, {}).get(key) == digest
                    and not self._has_different_pending_coalescible(
                        websocket, key, encoded)):
                self._diag_traffic(websocket, frame_type, "deduped")
                continue
            self._enqueue(websocket, frame_type, encoded)

    def _mobile_lists_due(self, clients: list[Any], projected: dict[str, Any]) -> list[Any]:
        """Return the mobile clients whose list goes out now; the others get the newest one later."""
        urgent = hash(_encode_frame({"sessions": [
            {field: value for field, value in row.items() if field not in _MOBILE_LIST_HELD_FIELDS}
            for row in projected["sessions"]
        ]}))
        now, due = _monotonic(), []
        for websocket in clients:
            last = self._mobile_list_sent.get(websocket)
            if last is not None and last[0] == urgent and now - last[1] < MOBILE_LIST_HOLD_S:
                self._mobile_list_held.add(websocket)
                continue
            self._mobile_list_held.discard(websocket)
            self._mobile_list_sent[websocket] = (urgent, now)
            due.append(websocket)
        if self._mobile_list_held and (self._mobile_list_task is None or self._mobile_list_task.done()):
            self._mobile_list_task = asyncio.create_task(self._send_held_mobile_lists())
        return due

    async def _send_held_mobile_lists(self) -> None:
        while self._mobile_list_held:
            first = min(self._mobile_list_sent[websocket][1] for websocket in self._mobile_list_held)
            await asyncio.sleep(max(0.01, first + MOBILE_LIST_HOLD_S - _monotonic()))
            # Built when it is sent and without an await: a held list can never
            # bring back an older start or stop of work.
            for websocket in tuple(self._mobile_list_held):
                if _monotonic() - self._mobile_list_sent[websocket][1] < MOBILE_LIST_HOLD_S:
                    continue
                self._mobile_list_held.discard(websocket)
                try:
                    projected = self._frame_for_client(websocket, "session.inventory", {
                        "type": "session.inventory", "sessions": self.sessions.list_open()})
                    if projected is not None:
                        self._enqueue_changed(self._mobile_lists_due([websocket], projected),
                                              "session.inventory", _encode_frame(projected))
                except Exception:  # noqa: BLE001 - one client must not stop the others
                    # Without this list the phone would keep an old one until the next
                    # change. A new connection starts with a complete list.
                    log.exception("held mobile session list failed")
                    self._drop_slow_consumer(websocket, "session_list_failed")

    def _register_client(self, websocket: Any, *, broadcast: bool = True) -> None:
        websocket._pentacle_registration_live = True
        if broadcast:
            self._clients.add(websocket)
        if websocket not in self._client_send_queues:
            self._client_send_queues[websocket] = asyncio.Queue(maxsize=CLIENT_SEND_QUEUE_MAX)
        self._client_send_locks.setdefault(websocket, asyncio.Lock())
        self._diag_register(websocket)
        task = self._client_writer_tasks.get(websocket)
        if task is not None and not task.done():
            return
        task = asyncio.create_task(self._client_writer_loop(websocket))
        self._client_writer_tasks[websocket] = task

    def _activate_client(self, websocket: Any) -> None:
        self._host_stats_clients.add(websocket)

    def _unregister_client(self, websocket: Any) -> None:
        if hasattr(websocket, "_pentacle_registration_live"):
            websocket._pentacle_registration_live = False
        self._diag_snapshot(websocket)
        self._clients.discard(websocket)
        self._client_seat_sign_ins.discard(websocket)
        self._client_served.discard(websocket)
        self._client_identities.pop(websocket, None)
        self._contact_proof_clients.discard(websocket)
        self._contact_proof_consumed.discard(websocket)
        self._consent_sent.pop(websocket, None)
        self._client_include_subagents.pop(websocket, None)
        self._client_opened_by_host_ids.pop(websocket, None)
        self._client_exclude_event_types.pop(websocket, None)
        self._client_events_mode.pop(websocket, None)
        self._mobile_older_pages.pop(websocket, None)
        self._client_history_self_bound.discard(websocket)
        self._client_snapshot_requested.pop(websocket, None)
        self._client_assistant_composite_v1.pop(websocket, None)
        self._client_work_lanes_v1.pop(websocket, None)
        self._client_status_log_v1.discard(websocket)
        self._client_assistant_owes_v1.discard(websocket)
        self._client_assistant_input_results_v1.pop(websocket, None)
        if self.work_lanes is not None:
            self.work_lanes.update_clients.discard(websocket)
        self._client_last_sent_digest.pop(websocket, None)
        self._mobile_list_sent.pop(websocket, None)
        self._mobile_list_held.discard(websocket)
        self._client_inflight_coalescible.pop(websocket, None)
        self._host_stats_clients.discard(websocket)
        self._client_authenticated_streams.pop(websocket, None)
        self._client_token_hashes.pop(websocket, None)
        self._client_system_producers.pop(websocket, None)
        self._client_brief_configs.pop(websocket, None)
        self._client_dot_connections.discard(websocket)
        self._client_scoped_connections.discard(websocket)
        self._client_scoped_revoked.discard(websocket)
        self._client_home_history.discard(websocket)
        self._tls_connections.discard(websocket)
        self._operator_challenges.pop(websocket, None)
        self._operator_rejected.discard(websocket)
        self._connection_trust.pop(websocket, None)
        self._client_send_queues.pop(websocket, None)
        self._client_send_locks.pop(websocket, None)
        task = self._client_writer_tasks.pop(websocket, None)
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def _publication_for_client(self, websocket, plain):
        # The queued string and the shared group projection never contain a
        # private title. Bind the proof to the reader holding this send lock.
        if not self._thread_labels_enabled(websocket):
            return plain
        frame = json.loads(plain)
        event = frame["event"]
        if event.get("stream_id") != self.assistant_composite.config.stream_id:
            return plain
        auth = await self._auth_context(websocket, {})
        auth["current_operator"] = self._registered_operator_admission(websocket, auth)
        annotated = await self.thread_ledger.live_publication(event, auth)
        if (annotated is None or "thread_origin" not in annotated["raw"]
                or not self._thread_labels_enabled(websocket)):
            return plain
        encoded = _json_bytes({**frame, "thread_origins_v1": True, "event": annotated})
        return encoded.decode("utf-8") if len(encoded) <= WS_MAX_SIZE else plain

    async def _client_writer_loop(self, websocket: Any) -> None:
        try:
            while True:
                queue = self._client_send_queues.get(websocket)
                if queue is None:
                    return
                _frame_type, frame = await queue.get()
                self._diag_removed(queue, _frame_type)
                state = self._connection_diagnostics.get(websocket)
                if state is not None:
                    self._diag_pressure(state, queue)
                lock = self._client_send_locks.get(websocket)
                if lock is None:
                    return
                coalescible = _frame_type in COALESCIBLE_BROADCAST_FRAME_TYPES
                if coalescible:
                    self._client_inflight_coalescible[websocket] = (_frame_type, frame)
                try:
                    with self._diag_wait(websocket) as measurement:
                        async with lock:
                            self._diag_acquired(websocket, measurement)
                            # Projection may predate a proof rejection while
                            # this queued frame waits for the send lock.
                            if (websocket in self._operator_rejected or
                                    not isinstance(frame, _Refusal) and not (
                                        await self._still_signed_in(websocket) and self._gets_updates(websocket)) or
                                    not self._home_delivery_authorized(websocket, _frame_type) or
                                    ((_frame_type in ORIGIN_FRAMES or _thread_summary(_frame_type, frame))
                                     and not self._origin_invalidation_authorized(websocket))):
                                continue
                            if isinstance(frame, _LivePublication):
                                frame = await self._publication_for_client(websocket, frame)
                                if (websocket in self._operator_rejected or not self._gets_updates(websocket)
                                        or not self._home_delivery_authorized(websocket, _frame_type)):
                                    continue
                            with self._diag_send(websocket, frame, _frame_type, broadcast=True):
                                await websocket.send(frame)
                    # Record the DELIVERED digest (not at enqueue): byte-identical
                    # coalescible frames are suppressed in broadcast() only once this
                    # exact state has actually reached the client, so a frame
                    # coalesced-away or dropped before delivery is never suppressed.
                    if coalescible:
                        self._client_last_sent_digest.setdefault(websocket, {})[
                            self._coalesce_frame_key(_frame_type, frame)
                        ] = hash(frame)
                finally:
                    if coalescible and self._client_inflight_coalescible.get(websocket) == (_frame_type, frame):
                        self._client_inflight_coalescible.pop(websocket, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a broken socket kills its writer, not the daemon
            state = self._connection_diagnostics.get(websocket)
            if state is not None:
                state.writer_failed = True
                if isinstance(exc, ConnectionClosed):
                    state.close_exception = exc
            phone = self._uses_mobile_summary(websocket)
            self._unregister_client(websocket)
            if phone and not isinstance(exc, ConnectionClosed):
                # Left open, the phone would keep an old list without noticing.
                asyncio.create_task(self._close_ws(websocket, 1011, "send_failed"))

    @staticmethod
    def _coalesce_frame_key(frame_type: str, frame: str) -> tuple:
        """Coalescing identity for a queued full-state frame."""
        if frame_type not in ("host.status", "working.state"):
            return (frame_type,)
        try:
            payload = json.loads(frame)
        except (TypeError, ValueError):
            return (frame_type, object())
        if frame_type == "host.status":
            return (frame_type, str(payload.get("host") or ""))
        return (frame_type, str(payload.get("stream_id") or ""))

    def _has_different_pending_coalescible(self, websocket: Any, key: tuple, frame: str) -> bool:
        """Whether a differing latest-wins frame for ``key`` is unsent.

        A delivered digest alone cannot prove an arriving byte-identical A is
        redundant: delivered A -> pending B -> arriving A must deliver that
        final A.  ``asyncio.Queue`` has no non-destructive public inspection
        API; its backing deque is inspected only while this event-loop turn is
        running (no await here), just like the queue compaction path below.
        """
        inflight = self._client_inflight_coalescible.get(websocket)
        if (inflight is not None
                and self._coalesce_frame_key(inflight[0], inflight[1]) == key
                and inflight[1] != frame):
            return True
        queue = self._client_send_queues.get(websocket)
        if queue is None:
            return False
        for pending_type, pending_frame in tuple(queue._queue):
            if (pending_type in COALESCIBLE_BROADCAST_FRAME_TYPES
                    and self._coalesce_frame_key(pending_type, pending_frame) == key
                    and pending_frame != frame):
                return True
        return False

    def _evict_superseded_queue_frames(self, queue: asyncio.Queue, *, target_key: tuple | None = None) -> bool:
        """Coalesce all stale state, or remove only an arriving frame's key."""
        items = [queue.get_nowait() for _ in range(queue.qsize())]
        for _ in items:
            queue.task_done()
        kept_reversed: list[tuple[str, str]] = []
        seen_keys: set = set()
        for item in reversed(items):
            if item[0] in COALESCIBLE_BROADCAST_FRAME_TYPES:
                key = self._coalesce_frame_key(item[0], item[1])
                if key == target_key or (target_key is None and key in seen_keys):
                    self._diag_removed(queue, item[0], coalesced=True)
                    continue
                if target_key is None:
                    seen_keys.add(key)
            kept_reversed.append(item)
        for item in reversed(kept_reversed):
            queue.put_nowait(item)
        state = getattr(queue, "_conn_diagnostic", None)
        # Targeted replacement and its following put are one synchronous
        # enqueue; report pressure at the final depth, not this temporary gap.
        if state is not None and target_key is None:
            self._diag_pressure(state, queue)
        return len(kept_reversed) < len(items)

    def _enqueue(self, websocket: Any, frame_type: str, frame: str) -> bool:
        if websocket not in self._clients and not isinstance(frame, _Refusal):
            return False
        queue = self._client_send_queues.get(websocket)
        if queue is None:
            return False
        if frame_type in EARLY_COALESCIBLE_BROADCAST_FRAME_TYPES:
            # Remove pending predecessors before putting the newest state at
            # its arrival position. The writer's in-flight frame is untouched.
            self._evict_superseded_queue_frames(
                queue, target_key=self._coalesce_frame_key(frame_type, frame))
        try:
            queue.put_nowait((frame_type, frame))
        except asyncio.QueueFull:
            enqueued = False
            if self._evict_superseded_queue_frames(queue):
                try:
                    queue.put_nowait((frame_type, frame))
                    enqueued = True
                except asyncio.QueueFull:
                    pass
            if not enqueued:
                # Coalescing freed nothing (the backlog is incompressible, e.g.
                # a chat.event burst). Drop the CONNECTION (1011): it SIGNALS the
                # loss so the client reconnects and refetches — a bounded,
                # recoverable overload policy. Steady-state desktop pressure is
                # removed upstream by the byte-identical dedupe (below), so this
                # path is a rare true-overload backstop, never the normal case.
                self._drop_slow_consumer(websocket)
                return False
        self._diag_enqueued(websocket, queue, frame_type)
        depth = queue.qsize()
        warn_at = max(1, int(CLIENT_SEND_QUEUE_MAX * CLIENT_SEND_QUEUE_WARN_RATIO))
        if depth >= warn_at:
            # A client this far behind is on a link that cannot drain the fleet's
            # full-state churn. Collapse its superseded frames NOW (lossless,
            # latest-wins) instead of letting the backlog climb to a hard
            # QueueFull: it cuts the volume a slow mobile must carry and parse and
            # prevents the 1011 overflow drop below — the daemon-owned half of the
            # mobile 4000 focused_heartbeat_timeout reconnect churn (the pong reply
            # path itself is healthy; see the spec). Only fire when the arriving
            # frame is itself coalescible, so an incompressible chat.event flood
            # falls to the QueueFull drop rather than paying an O(queue) scan per
            # frame.
            if frame_type in COALESCIBLE_BROADCAST_FRAME_TYPES:
                self._evict_superseded_queue_frames(queue)
        return True

    def _drop_slow_consumer(self, websocket: Any, reason: str = "slow_consumer") -> None:
        state = self._connection_diagnostics.get(websocket)
        if state is not None:
            state.local_close = True
        self._diag_force(websocket, initiator="server", cause=reason,
                         cause_source="server_policy", code=1011, reason=reason)
        self._unregister_client(websocket)
        asyncio.create_task(self._close_ws(websocket, 1011, reason))

    async def _close_failed_broadcast_stream(self, frame: dict[str, Any]) -> None:
        """Drop the subscribers of every listed stream (1011) to refetch, at most once per 60 s daemon-wide; then alert."""
        stream_ids, site = [str(s) for s in frame.get("stream_ids") or ()], str(frame.get("site") or "")
        now, last = _monotonic(), self._broadcast_failure_closed_at
        if last is None or now - last >= 60:
            self._broadcast_failure_closed_at = now
            probes = [{"event": {"stream_id": s}} for s in stream_ids]
            for websocket in tuple(self._clients):
                # The recipients `broadcast` would choose; the sync filter after the await rechecks rejection.
                if websocket in self._client_system_producers or not await self._still_signed_in(websocket):
                    continue
                if any(self._frame_for_client(websocket, "chat.event", p) is not None for p in probes):
                    self._drop_slow_consumer(websocket, "broadcast_failed")
        try:
            await self.hooks.on_broadcast_failed(site)
        except Exception as exc:  # noqa: BLE001 - a stopping Store must not mask the caller's failure
            log.error("broadcast failure alert failed streams=%s: %s", ",".join(stream_ids), exc)

    @staticmethod
    async def _close_ws(websocket: Any, code: int, reason: str) -> None:
        close = getattr(websocket, "close", None)
        if callable(close):
            try:
                await close(code=code, reason=reason)
            except Exception:  # noqa: BLE001
                pass

    def _rejected_direct_frame(self, frame: Any, request_type: str | None, request_id: Any) -> tuple[Any, bool]:
        """Keep control/refusal delivery, replacing application payloads at egress."""
        value = frame.payload if isinstance(frame, _EncodedFrame) else frame
        if not isinstance(value, dict):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                value = {}
        if not isinstance(value, dict):
            value = {}
        kind = str(value.get("type") or "")
        # These endpoints intentionally have their own unauthenticated policy.
        # In particular, screen.lease.status is outside this rejection change.
        if kind in {
            "welcome", "pong", "enroll.ok", "enroll.error",
            "event.push.ok", "event.push.error", "host.stats.ok", "host.stats.error",
            "screen.lease.status.ok", "screen.lease.status.error",
        }:
            return frame, False
        correlation = value.get("request_id", request_id)
        if kind.endswith(".error"):
            code = value.get("error_code")
            safe_code = code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) else "authentication_required"
            return self._auth_error_frame(kind.removesuffix(".error"), correlation, safe_code), False
        verb = request_type
        if not verb:
            family, _, suffix = kind.rpartition(".")
            verb = family if suffix in {"ok", "chunk", "result", "ack"} else "protocol"
        return self._auth_error_frame(verb, correlation, "authentication_required"), True

    async def _send_direct(
        self, websocket: Any, frames: Any, *, interleave_history: bool = False,
        request_type: str | None = None, request_id: Any = None,
    ) -> bool:
        """Write greeting or results without entering broadcast fanout."""
        lock = self._client_send_locks.get(websocket)
        if lock is None:
            return False

        async def send_frame(frame):
            # Caller holds the existing send lock. Iterator/storage and earlier
            # sends may have yielded since admission; recheck for every frame.
            suppressed = False
            if websocket in self._operator_rejected:
                frame, suppressed = self._rejected_direct_frame(frame, request_type, request_id)
            if isinstance(frame, _EncodedFrame):
                frame = _check_frame_origins(frame)
            payload = frame.payload if isinstance(frame, _EncodedFrame) else frame if isinstance(frame, str) else _encode_frame(frame)
            with self._diag_send(websocket, payload, self._diag_frame_type(frame)):
                await websocket.send(payload)
            return not suppressed

        try:
            if interleave_history and hasattr(frames, "__aiter__"):
                # Fetch outside the lock; history retains its fair yields.
                async for frame in frames:
                    with self._diag_wait(websocket) as measurement:
                        async with lock:
                            self._diag_acquired(websocket, measurement)
                            if websocket not in self._client_send_locks:
                                return False
                            if not await send_frame(frame):
                                return False
                    await asyncio.sleep(0)
                return True
            with self._diag_wait(websocket) as measurement:
                async with lock:
                    self._diag_acquired(websocket, measurement)
                    if hasattr(frames, "__aiter__"):
                        async for frame in frames:
                            if not await send_frame(frame):
                                return False
                    else:
                        for frame in ((frames,) if isinstance(frames, str) else frames):
                            # Snapshot assembly can await storage while the finisher
                            # starts. Resolve its capabilities under the same send
                            # lock as the refresh so an older greeting cannot undo it.
                            if (isinstance(frame, dict) and frame.get("type") == "snapshot"
                                    and self.error_alerts is not None
                                    and self.error_alerts.finisher is not None
                                    and self._operator_authenticated(websocket)
                                    and websocket not in self._client_authenticated_streams):
                                frame = {**frame, "capabilities": {
                                    **frame.get("capabilities", {}),
                                    "error_alerts_v1": True, "outbound_commit_v1": True,
                                }, "error_reporting_credential_id": self._connection_trust[websocket].credential_id}
                            if not await send_frame(frame):
                                return False
        except ConnectionClosed as exc:
            state = self._connection_diagnostics.get(websocket)
            if state is not None:
                state.close_exception = exc
            self._unregister_client(websocket)
            return False
        finally:
            close = getattr(frames, "aclose", None)
            if callable(close):
                await close()
        return True


    # -- dispatch ----------------------------------------------------------

    async def _dispatch(self, raw: Any, *, websocket: Any = None) -> list[dict[str, Any]]:
        state = getattr(self, "_connection_diagnostics", {}).get(websocket)
        if state is None:
            return await self._dispatch_inner(raw, websocket=websocket)
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            msg = None
        is_hello = isinstance(msg, dict) and msg.get("type") == "hello"
        if is_hello:
            self._diag_hello_metadata(websocket, msg)
        decision = _AuthDiagnostic(websocket, "hello" if is_hello else "request", _monotonic())
        token = _CONN_AUTH.set(decision)
        timing = RequestTiming()
        if (isinstance(msg, dict) and msg.get("type") == "thread_ledger.thread.show"
                and msg.get("include_context") is True):
            timing.reader_waits = []
        timing_token = request_timing.set(timing)
        clocks = _request_clocks()
        try:
            return await self._dispatch_inner(raw, websocket=websocket)
        finally:
            timing.closed = True
            try:
                elapsed = _monotonic() - decision.started
                if elapsed > REQUEST_STORE_DIAG_SLOW_SECONDS:
                    self._diag_store_request(state, timing, msg, elapsed, clocks)
            finally:
                request_timing.reset(timing_token)
                self._diag_auth_finish(decision)
                _CONN_AUTH.reset(token)

    async def _dispatch_inner(self, raw: Any, *, websocket: Any = None) -> list[dict[str, Any]]:
        """Parse, route through the one table, correlate. Returns frames to send."""
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return [{"type": "protocol.error", "error_code": "bad_json"}]
        if not isinstance(msg, dict):
            return [{"type": "protocol.error", "error_code": "bad_envelope"}]

        verb = str(msg.get("type") or "")
        request_id = msg.get("request_id")
        # A declared protocol outside this daemon's compatibility window is
        # rejected before recording client identity, authentication state, or
        # any hello side effect. Legacy peers omit the field and retain the v2
        # handshake behavior.
        if verb == "hello" and "protocol_version" in msg:
            peer_protocol = msg.get("protocol_version")
            if (type(peer_protocol) is not int
                    or not MIN_PROTOCOL_VERSION <= peer_protocol <= MAX_PROTOCOL_VERSION):
                return [{
                    "type": "hello.error", "request_id": request_id,
                    "error_code": "unsupported_protocol",
                    "supported_protocol_min": MIN_PROTOCOL_VERSION,
                    "supported_protocol_max": MAX_PROTOCOL_VERSION,
                }]
        if websocket is not None:
            first_proof_hello = (verb == "hello" and msg.get("client") == "fast-contact-proof-v1"
                                 and websocket not in self._client_identities
                                 and websocket not in self._contact_proof_clients)
            if first_proof_hello:
                self._contact_proof_clients.add(websocket)
            if websocket in self._contact_proof_clients:
                if not first_proof_hello and verb != "contact.dispatch.proof":
                    return [self._auth_error_frame(verb, request_id, "contact_proof_only")]
                if verb == "contact.dispatch.proof":
                    if websocket in self._contact_proof_consumed:
                        return [self._auth_error_frame(verb, request_id, "contact_proof_consumed")]
                    self._contact_proof_consumed.add(websocket)
        caller = self._client_identities.get(websocket) if websocket is not None else None
        if verb == "hello" and websocket is not None:
            client = str(msg.get("client") or "").strip()
            if client:
                caller = client
                self._client_identities[websocket] = client
        handler = self.handlers.get(verb)
        report_actor = self._report_producer_id()
        # Restricted producers get their typed verb refusal
        # below, even for a verb this daemon does not implement.
        if handler is None and not (
            websocket is not None
            and (self._client_system_producers.get(websocket) == BOT_MESSAGING_PRODUCER_STREAM_ID
                 or self._client_system_producers.get(websocket) == WORK_REPORT_READER
                 or self._client_system_producers.get(websocket) == screen_acquisitions_principal.ACTOR
                 or wmi_brief_producer.is_actor(self._client_system_producers.get(websocket))
                 or self._file_service_for(self._client_system_producers.get(websocket)) is not None
                 or (report_actor is not None
                     and self._client_system_producers.get(websocket) == report_actor))
        ):
            return [self._unsupported(verb, request_id, caller=caller)]
        # Never let a wire client provide internal authorization fields. The
        # routing-integrity handler receives a server-derived context carrying
        # the owner of a validated stream token; a bare from_stream_id remains
        # only a claim and cannot authorize an acknowledgement.
        dispatch_msg = {
            key: value for key, value in msg.items() if not str(key).startswith("_")
        }
        if handler == self._on_gate_queue and len(dispatch_msg) != len(msg):
            return [{"type": f"{verb}.error", "request_id": request_id, "error_code": "gate_arguments_invalid"}]
        if verb in self._file_services and len(dispatch_msg) != len(msg):
            return [self._auth_error_frame(verb, request_id, "system_producer_payload_invalid")]
        # Authentication can outlast adoption. Refuse a choice that arrived during startup
        # after authenticating it, before it can queue behind the recovering seat's actor lock.
        model_refusal = None
        if verb == "assistant.model" and msg.get("choice") is not None and self.assistant_model is not None:
            model_refusal = self.assistant_model.startup_refusal()
        if websocket is not None:
            dispatch_msg["_auth_context"] = await self._auth_context(websocket, msg)
            if (verb in {"send", "thread_ledger.thread.append.v2"} and msg.get("attachments")
                    or verb.startswith("chat_video.")):
                # The trusted host adds the viewer after browser RPC validation.
                viewer = dispatch_msg.pop("video_viewer", None)
                if viewer is not None:
                    dispatch_msg["_auth_context"]["video_viewer"] = viewer
                dispatch_msg["_auth_context"]["video_socket"] = websocket
            if self._rejected_rpc(websocket, verb):
                self._diag_auth_failure(websocket, "authentication_required")
                return [self._auth_error_frame(verb, request_id, "authentication_required")]
            service_auth = dispatch_msg["_auth_context"]
            if verb in {"upload_blob_init", "upload_blob_chunk"} and msg.get("protocol") == 2:
                # This opt-in surface always requires a current registered v2
                # operator, including loopback. Refusals use its closed enum.
                try:
                    if self.error_alerts is None:
                        raise ValueError("operator_required")
                    await self.error_alerts.principal(dispatch_msg)
                except ValueError:
                    return [{"type": "upload_blob.error", "request_id": request_id,
                             "protocol": 2, "error_code": "upload_forbidden"}]
            if service_auth.get("service_attempted"):
                if not service_auth.get("service_authenticated"):
                    self._diag_auth_failure(websocket, "system_producer_auth_required", "system_token")
                    return [self._auth_error_frame(
                        verb, request_id, "system_producer_auth_required"
                    )]
                if verb == "hello":
                    if not self._valid_system_producer_hello(msg, service_auth["service_actor"]):
                        self._diag_auth_failure(websocket, "system_producer_auth_required", "system_token")
                        return [self._auth_error_frame(
                            verb, request_id, "system_producer_auth_required"
                        )]
                elif (service := self._file_service_for(service_auth["service_actor"])) is not None:
                    if verb != service.verb:
                        return [self._auth_error_frame(verb, request_id, "system_producer_forbidden")]
                elif (verb == "account" and getattr(self, "account_runtime", None) is not None
                      and self.account_runtime.watcher_authorized(service_auth, msg.get("host"))
                      and msg.get("action") in {"probe", "observe-failure", "observation"}):
                    pass  # Typed payload and generation checks are in AccountRuntime.
                elif service_auth["service_actor"] == screen_acquisitions_principal.ACTOR:
                    if verb not in screen_acquisitions_principal.VERBS:
                        return [self._auth_error_frame(verb, request_id, "system_producer_forbidden")]
                    if not screen_acquisitions_principal.valid_request(msg):
                        return [self._auth_error_frame(verb, request_id, "system_producer_payload_invalid")]
                elif service_auth["service_actor"] == screen_monitor_principal.ACTOR:
                    if verb=='tell':
                        target=screen_monitor_principal.composite()
                        if not screen_monitor_principal.valid_tell(msg) or self._composite_for(target) is None:
                            return [self._auth_error_frame(verb, request_id, "system_producer_payload_invalid")]
                        actor=screen_monitor_principal.ACTOR
                        dispatch_msg['from_stream_id']=actor
                        dispatch_msg['_wmi_brief_ingress_body']=sanitize_injectable(msg['text'])
                        dispatch_msg['text']=f"[from {actor}] [tell:{msg['tell_id']}]\n"+dispatch_msg['_wmi_brief_ingress_body']
                    elif verb in screen_monitor_principal.VERBS:
                        if not screen_monitor_principal.valid_request(msg):
                            return [self._auth_error_frame(verb, request_id, "system_producer_payload_invalid")]
                    else:
                        return [self._auth_error_frame(verb, request_id, "system_producer_forbidden")]
                elif service_auth["service_actor"] == WORK_REPORT_READER:
                    if verb not in {"work.report.get", "work.item.seats", "work.lane.state", "work.wait.check", "work.release.certification"}:
                        return [self._auth_error_frame(verb, request_id, "system_producer_forbidden")]
                elif wmi_brief_producer.is_actor(service_auth["service_actor"]):
                    if verb != "tell":
                        return [self._auth_error_frame(verb, request_id, "system_producer_forbidden")]
                    producer = self._client_brief_configs.get(websocket)
                    if (producer is None or not producer.valid_tell(msg)
                            or not self._verify_system_producer_token(msg.get("stream_token"), producer.stream_id)
                            or self._composite_for(producer.composite_stream_id) is None
                            or self._composite_for(producer.ops_stream_id) is not None):
                        return [self._auth_error_frame(verb, request_id, "system_producer_payload_invalid")]
                    now = _monotonic()
                    self._brief_tell_attempts = [
                        at for at in self._brief_tell_attempts
                        if now - at < wmi_brief_producer.RATE_WINDOW_SECONDS
                    ]
                    if len(self._brief_tell_attempts) >= wmi_brief_producer.RATE_ATTEMPTS:
                        return [self._auth_error_frame(verb, request_id, "system_producer_rate_limited")]
                    self._brief_tell_attempts.append(now)
                    # Stamp before either Comms or the durable unbound queue.
                    # Never treat a service token as a seat token to get a stamp.
                    actor = service_auth["service_actor"]
                    dispatch_msg["from_stream_id"] = actor
                    dispatch_msg["_wmi_brief_ingress_body"] = sanitize_injectable(msg["text"])
                    dispatch_msg["text"] = (
                        f"[from {actor}] [tell:{msg['tell_id']}]\n"
                        + dispatch_msg["_wmi_brief_ingress_body"]
                    )
                elif report_actor is not None and service_auth["service_actor"] == report_actor:
                    if verb != "asset.publish":
                        return [self._auth_error_frame(
                            verb, request_id, "system_producer_forbidden"
                        )]
                    if not self._valid_report_producer_publish(msg):
                        return [self._auth_error_frame(
                            verb, request_id, "system_producer_payload_invalid"
                        )]
                elif verb != "notification.create":
                    return [self._auth_error_frame(
                        verb, request_id, "system_producer_forbidden"
                    )]
                elif not self._valid_system_notification_create(msg, service_auth["service_actor"]):
                    return [self._auth_error_frame(
                        verb, request_id, "system_producer_payload_invalid"
                    )]
            if verb == "contact.dispatch.proof" and websocket not in self._contact_proof_clients:
                return [self._auth_error_frame(verb, request_id, "contact_proof_only")]
            if handler is None:
                return [self._unsupported(verb, request_id, caller=caller)]
            auth = dispatch_msg["_auth_context"]
            code = None
            if not self._is_loopback_client(websocket) and verb not in {
                "ping", "hello", "enroll", "event.push", "host.stats", "screen.lease.status",
            }:
                if not self._positively_authenticated(auth) and not (
                        verb == 'assistant.transfer' and auth.get('retired_transfer_owner')):
                    code = "authentication_required"
            # Local bootstrap is retained for ordinary RPCs only before a
            # claimed proof is rejected on this connection. Minting a seat
            # credential or changing spawn admission always requires proof,
            # even from a native loopback peer. Restricted producer and scoped
            # connection checks still apply before the handler is reached.
            if code is None and verb in {"grant_token", "spawn_freeze", "spawn_unfreeze"} and not (
                auth.get("operator_authenticated")
                or (auth.get("peer_loopback") and auth.get("local_admin_verified"))
            ):
                from maintenance_delegation import eligible
                if (verb in {"spawn_freeze", "spawn_unfreeze"}
                        and isinstance(dispatch_msg.get("delegation"), dict) and eligible(auth)
                        and websocket not in self._client_dot_connections
                        and websocket not in self._client_scoped_connections):
                    # Server-only resolver; client underscore keys were stripped.
                    dispatch_msg["_delegation_candidate"] = self.lane_rulings
                else:
                    code = "operator_auth_required"
            if code:
                self._diag_auth_failure(websocket, code)
                return [self._auth_error_frame(verb, request_id, code)]
            if verb == "work_lanes.updates.seen" and (
                    websocket in self._client_scoped_connections or websocket in self._client_dot_connections):
                return [self._auth_error_frame(verb, request_id, "work_lanes_unauthorized")]
            # External scoped ("Dot") connection enforcement. Keyed on the STICKY
            # connection marker (not the per-RPC dot_principal flag) and run for
            # EVERY verb incl. base-exempt ping/hello and even loopback — so a
            # revoked Dot, whose dot_principal has flipped false, cannot fall
            # through the loopback exemption above into local access.
            if websocket in self._client_dot_connections:
                dot_auth = dispatch_msg["_auth_context"]
                if not dot_auth.get("dot_principal"):
                    # Seat token revoked / no longer in the Dot set: refuse. The
                    # connection stays Dot-scoped for its remaining life.
                    self._diag_auth_failure(websocket, "authentication_required")
                    return [self._auth_error_frame(verb, request_id, "authentication_required")]
                if not dot_auth.get("transport_tls"):
                    self._diag_auth_failure(websocket, "tls_required")
                    return [self._auth_error_frame(verb, request_id, DOT_REQUIRES_TLS_CODE)]
                # v1: `list_sessions` (the read) is denied unless the read toggle
                # is on; `self._dot_allowed_verbs` already excludes the read verbs
                # when it is off, so the default-deny branch below covers it.
                if verb not in self._dot_allowed_verbs:
                    return [self._auth_error_frame(verb, request_id, DOT_SCOPE_DENIED_CODE)]
            # Stream-scoped credential (Cosmo) enforcement.  Keyed on the sticky
            # marker and run for EVERY verb, so a revoked scoped credential (whose
            # scoped_principal has flipped false) is refused rather than falling
            # through.  Deny-by-default: only the scoped allowlist is reachable.
            if websocket in self._client_scoped_connections:
                scoped_auth = dispatch_msg["_auth_context"]
                if not scoped_auth.get("scoped_principal"):
                    self._diag_auth_failure(websocket, "authentication_required")
                    return [self._auth_error_frame(verb, request_id, "authentication_required")]
                if verb not in SCOPED_ALLOWED_VERBS:
                    return [self._auth_error_frame(verb, request_id, SCOPE_DENIED_CODE)]
                if verb == "fetch_blob":
                    decision = _CONN_AUTH.get()
                    if decision is not None and decision.websocket is websocket:
                        self._diag_auth_finish(decision)
                    readable = await self._scoped_blob_readable(
                        str(scoped_auth.get("credential_id") or ""),
                        str(dispatch_msg.get("blob_sha") or ""),
                        str(scoped_auth.get("scope_stream") or ""),
                    )
                    if not readable:
                        return [self._auth_error_frame(verb, request_id, "blob_forbidden")]
            if verb in {"work_lanes.show", "work_lanes.list"} and self.work_lanes is not None and (
                    websocket in self.work_lanes.update_clients):
                dispatch_msg["_client_websocket"] = websocket
            if verb in {
                "hello", "ping", "list_sessions", "inspect_stream", "request_stream_events", "send.receipt.get", "work.report.get",
                "thread_ledger.labels.read",
                "work.item.seats", "work.lane.state",
                "work_lanes.updates", "work_lanes.updates.seen",
                # Upload verbs carry the owning connection so an interrupted
                # upload can be torn down when that connection closes.
                "upload_blob_init", "upload_blob_chunk",
                "upload_prompt_blob_init", "upload_prompt_blob_chunk",
                *(f"chat_video.{action}" for action in ("begin", "append", "finish", "get", "cancel", "limits")),
                "chat_attachment.open", "chat_attachment.read", "chat_attachment.complete",
                # Bind both steps to the signing phone connection.
                "secret.reveal_open", "secret.reveal",
            }:
                dispatch_msg["_client_websocket"] = websocket
        if verb != "hello":
            # Publish completed authentication before business work can park;
            # an older handler completion must never resurrect newer lost trust.
            decision = _CONN_AUTH.get()
            if decision is not None and decision.websocket is websocket:
                self._diag_auth_finish(decision)
        actor_reset = None
        ingress_reset = None
        account_runtime = getattr(self, "account_runtime", None)
        # Only from here on: a caller refused at sign-in learns nothing more.
        begun: list[bool] = []
        begun_reset = input_begun.set(begun)
        try:
            if self._input_stopping and (verb in _INPUT_VERBS or verb in self._file_services):
                # Nothing is recorded, so the same id delivers once after boot.
                raise VerbError("daemon_stopping", "daemon is restarting; nothing was sent; retry with the same id",
                                retryable=True, action_committed=False, submission_confirmed=False,
                                phase="not_started")
            auth = dispatch_msg.get('_auth_context') or {}
            if model_refusal and (auth.get("operator_authenticated") or auth.get("token_verified")):
                raise model_refusal
            if (account_runtime is not None and verb in {"tell", "send", "spawn"} and websocket is not None
                    and self._recovery_ingress(auth, dispatch_msg)):
                ingress_reset = account_runtime.mint_ingress(verb)
            if (auth.get('token_verified') and auth.get('session_generation')
                    and not auth.get('dot_principal') and verb not in {'assistant.transfer','hello','ping'}):
                actor = (auth.get('stream_id'), auth.get('session_generation'))
                await self.store.require_current_actor(*actor)
                actor_reset = host_transfer.actor_context.set(actor)
            # event.push takes no seat lock: it is a satellite verb, and its mirror reads run on the feature reader.
            # await_spawn can park at boot or on a read without blocking the actor's sends.
            unlocked_read = verb in self.lock_free_reads or (
                verb in {"work_lanes.show", "work_lanes.list", "list_sessions"} and self._lane_updates_enabled(dispatch_msg))
            # A Home opening rechecks desk authority in each of its own transactions
            # and must not hold the desk's actor lock across the planner launch.
            if actor_reset is not None and verb not in {'spawn','assistant.open-discussion',
                                                        'await_report','notification.await','request_stream_events',
                                                        'event.push','await_spawn'} and not unlocked_read:
                fence = self.host_transfer.actor_lock(actor)
                # A reply to the operator does not wait for this seat's tell or send
                # at another pane, nor they for the reply. Replies keep their own
                # order, and every other command still excludes both. A note that
                # cites a tell waits as before, so the cited tell has settled.
                if verb in _REPLY_VERBS and not str(dispatch_msg.get("ref") or "").startswith("tell:"):
                    fence = fence.replies
                elif verb == "tell" and "advisor_rule_message_id" not in dispatch_msg:
                    fence = fence.commands
                elif verb == "send" and auth.get("operator_authenticated") is not True:
                    # With operator authority a send can be the input a reply then answers.
                    fence = fence.commands
                async with fence:
                    await self.store.require_current_actor(*actor)
                    if self._rejected_rpc(websocket, verb):
                        return [self._auth_error_frame(verb, request_id, "authentication_required")]
                    if (handler == self._on_report and websocket in self._client_send_locks
                            and is_advisor_rule_report(dispatch_msg)):
                        reply = await self._on_report(dispatch_msg, connected_seat=True)
                    else:
                        reply = await handler(dispatch_msg)
            else:
                if self._rejected_rpc(websocket, verb):
                    return [self._auth_error_frame(verb, request_id, "authentication_required")]
                if verb in {"send", "thread_ledger.thread.append.v2", "thread_ledger.thread.post",
                            "thread_ledger.thread.show", "thread_ledger.timeline", "thread_ledger.assistant.home.history"}:
                    timing = request_timing.get()
                    if timing is not None:
                        timing.foreground_reads = self._registered_operator_trust(websocket, auth) is not None
                if websocket is not None and (handler == self._on_send
                                              or getattr(handler, "takes_operator_admission", False) is True):
                    reply = await handler(
                        dispatch_msg, admit_operator=lambda: self._registered_operator_admission(websocket, auth),
                    )
                else:
                    reply = await handler(dispatch_msg)
                if actor_reset is not None and (verb == "await_spawn" or unlocked_read):
                    # The unlocked read may outlive the caller's authority.
                    await self.store.require_current_actor(*actor)
                    if self._rejected_rpc(websocket, verb):
                        return [self._auth_error_frame(verb, request_id, "authentication_required")]
        except (VerbError, StatusCardError, host_transfer.TransferError) as exc:  # expected business failures
            reply = {"type": f"{verb}.error", "error_code": exc.code, "error": str(exc),
                     **getattr(exc, "extra", {})}
        except Exception as exc:  # noqa: BLE001 - one generic error boundary
            log.error("handler failed")
            reply = {"type": f"{verb}.error", "error_code": "internal_error", "error": str(exc)}
        finally:
            input_begun.reset(begun_reset)
            if ingress_reset is not None:
                account_runtime.reset_ingress(ingress_reset)
            if actor_reset is not None:
                host_transfer.actor_context.reset(actor_reset)
        # A streaming handler returns an async iterator; it sets `request_id` on
        # every frame itself (v1 echoes it on each blob frame), so it is passed
        # through untouched rather than list-wrapped and correlated here.
        if hasattr(reply, "__aiter__"):
            return reply
        frames = list(reply) if isinstance(reply, list) else [reply]
        if not begun:
            for frame in frames:
                refused_before_input(frame)
        if (verb == "thread_ledger.thread.list" and frames and frames[0].get("type") == verb + ".ok"
                and frames[0].get("view") == "open_attention" and self._thread_labels_enabled(websocket)
                and "assistant.thread_origins.changed" not in self._client_exclude_event_types.get(websocket, ())
                and self.thread_ledger.composite is self.assistant_composite
                and callable(getattr(self.assistant_composite, "notify_thread_origins_changed", None))
                and callable(getattr(self.assistant_composite, "broadcast", None))):
            frames[0]["thread_list_changes_v1"] = True
        if (websocket in self._client_send_locks and verb == "thread_ledger.assistant.home.history"
                and frames and frames[0].get("type") == "thread_ledger.assistant.home.history.ok"):
            self._client_home_history.add(websocket)
        # Record blob ownership when a scoped credential completes an upload, so a
        # later fetch/transcribe/send-attachment can be confined to its own blobs.
        if (verb == "upload_blob_chunk" and websocket in self._client_scoped_connections
                and frames and isinstance(frames[0], dict)
                and frames[0].get("type") == "upload_blob.ok" and frames[0].get("blob_sha")):
            cred = str(dispatch_msg.get("_auth_context", {}).get("credential_id") or "")
            if cred:
                await self.hooks.on_scoped_blob_uploaded(str(frames[0]["blob_sha"]), cred)
        if any(frame.get("error_code") == "unsupported_in_v2" for frame in frames):
            # Some lifted handlers reject a supported wire verb with the same
            # capability-gap code instead of falling through the dispatch table.
            # Keep those paths in the same aggregate as unknown verbs.
            self._record_unsupported(verb, caller=caller)
        if request_id is not None and frames:
            frames[0].setdefault("request_id", request_id)
        # v1 (parent ruling f4e6c3cf): a Dot connection may receive only acks/
        # errors that disclose no fleet data. The handler error boundary above
        # embeds free-form exception text + VerbError extras; reduce any
        # Dot-bound `*.error` frame to a stable code-only shape. Success acks
        # (ping pong, hello, the already-sanitized send.result) pass through.
        if websocket is not None and websocket in self._client_dot_connections:
            frames = [self._dot_scrub_outbound(frame) for frame in frames]
        return frames

    @staticmethod
    def _dot_scrub_outbound(frame: dict[str, Any]) -> dict[str, Any]:
        """Reduce a Dot-bound error frame to `{type, error_code, request_id}`.

        Non-error frames pass through unchanged. This is the final egress scrub
        for the external scoped principal: a `send` (or any) failure can never
        carry backend/internal identifiers to Dot via the error string/extras.
        """
        if not isinstance(frame, dict) or not str(frame.get("type") or "").endswith(".error"):
            return frame
        scrubbed: dict[str, Any] = {
            "type": frame["type"],
            "error_code": frame.get("error_code") or "error",
        }
        if "request_id" in frame:
            scrubbed["request_id"] = frame["request_id"]
        return scrubbed

    @staticmethod
    def _token_auth_requested(msg: dict[str, Any]) -> bool:
        """Identify requests that actually carry or require seat identity."""
        return bool(
            "stream_token" in msg
            or "from_stream_id" in msg
            or "actor_stream_id" in msg
        )

    @staticmethod
    def _token_input_reason(token: Any) -> str | None:
        if token is None or token == "":
            return TOKEN_REASON_ABSENT
        if not isinstance(token, str):
            return TOKEN_REASON_MALFORMED
        if token != token.strip() or any(
            ord(char) < 0x21 or ord(char) > 0x7E for char in token
        ):
            return TOKEN_REASON_MALFORMED
        return None

    def _rejected_rpc(self, websocket: Any, verb: str) -> bool:
        return websocket in self._operator_rejected and verb not in {
            "ping", "hello", "enroll", "event.push", "host.stats", "screen.lease.status",
        }

    def _diag_auth_result(self, websocket: Any, msg: dict, context: dict, started: float | None) -> dict:
        # A context may have captured operator trust before a storage/thread
        # await. It cannot restore that authority after rejection on this socket.
        if websocket in self._operator_rejected:
            context.update(operator_authenticated=False, operator_principal="",
                           operator_trusted=False, credential_id="", scoped_principal=False)
        if started is not None:
            self._diag_auth_observe(websocket, msg, context, _monotonic() - started)
        return context

    async def _auth_context(self, websocket: Any, msg: dict[str, Any]) -> dict[str, Any]:
        """Return connection-bound stream auth and record a safe reason code."""
        started = _monotonic() if websocket in self._connection_diagnostics else None
        trust = self._connection_trust.get(websocket)
        operator_authenticated = self._operator_authenticated(websocket)
        context: dict[str, Any] = {
            "stream_id": "",
            "token_verified": False,
            "operator_authenticated": operator_authenticated,
            "operator_principal": f"operator:{trust.credential_id}" if operator_authenticated else "",
            "credential_id": trust.credential_id if operator_authenticated else "",
            "connection_client": self._client_identities.get(websocket),
            "transport": trust.transport if trust is not None else "legacy",
            "operator_trusted": bool(trust and trust.operator_trusted),
            "service_authenticated": False,
            "service_actor": "",
            "service_attempted": False,
            # True only for a connection the daemon's own TLS listener accepted.
            "transport_tls": websocket in self._tls_connections,
            # Set once a verified seat id is in the configured Dot scope set.
            "dot_principal": False,
            "peer_loopback": self._is_loopback_client(websocket),
            "local_admin_verified": (isinstance(msg.get("local_admin_token"), str)
                                     and self._is_loopback_client(websocket)
                                     and await asyncio.to_thread(local_admin.verify, msg.get("local_admin_token"))),
        }
        if msg.get("type") == "assistant.publish" and websocket in self._client_assistant_owes_v1:
            context["assistant_owes_v1"] = True
        trust_scope = getattr(trust, "scope", None) if trust is not None else None
        if trust_scope:
            # A stream-scoped credential (Cosmo).  It authenticates as a valid v2
            # credential but is NEVER elevated to operator rights, and a per-RPC
            # registry recheck enforces revocation within one heartbeat.  Scope is
            # server-authoritative (from the stored record), never from the wire.
            self._client_scoped_connections.add(websocket)
            revoked = await asyncio.to_thread(
                self._scoped_credential_revoked, trust.credential_id, trust.client_kind,
            )
            if revoked:
                self._client_scoped_revoked.add(websocket)
            else:
                self._client_scoped_revoked.discard(websocket)
            context.update({
                "operator_authenticated": False,
                "operator_principal": "",
                "operator_trusted": False,
                "scoped_principal": not revoked,
                "scope": None if revoked else dict(trust_scope),
                "scope_stream": "" if revoked else str(trust_scope.get("stream") or ""),
                "credential_id": trust.credential_id,
            })
            return self._diag_auth_result(websocket, msg, context, started)
        producer_inputs = self._producer_inputs()
        configs, file_sources, _, _ = producer_inputs
        bound_system_actor = self._client_system_producers.get(websocket)
        if bound_system_actor is not None:
            claim = str(msg.get("from_stream_id") or "").strip()
            token_was_supplied = "stream_token" in msg
            credentials_changed = bool(
                (claim and claim != bound_system_actor)
                or (token_was_supplied and not self._verify_system_producer_token(
                    msg.get("stream_token"), bound_system_actor, producer_inputs
                ))
            )
            if (bound_system_actor in file_sources
                    or wmi_brief_producer.is_actor(bound_system_actor)
                    or self._file_service_for(bound_system_actor) is not None):
                # Re-read the credential even on tokenless bound connections.
                # Removal/rotation must revoke old sockets as well as new ones.
                expected = self._system_producer_token(bound_system_actor, producer_inputs)
                credentials_changed = credentials_changed or not expected or (
                    hashlib.sha256(expected.encode("utf-8")).hexdigest()
                    != self._client_token_hashes.get(websocket)
                )
            if wmi_brief_producer.is_actor(bound_system_actor):
                configured = configs[1]
                credentials_changed = credentials_changed or configured is None or (
                    configured != self._client_brief_configs.get(websocket)
                )
            context.update({
                "service_attempted": True,
                "service_authenticated": not credentials_changed,
                "service_actor": bound_system_actor if not credentials_changed else "",
                "reason_code": TOKEN_REASON_WRONG_SEAT if credentials_changed else TOKEN_REASON_VERIFIED,
            })
            return self._diag_auth_result(websocket, msg, context, started)

        cached_hash = self._client_token_hashes.get(websocket)
        claim = str(msg.get("from_stream_id") or "").strip()
        # On asset.list `producer` is a row filter (report boards list a spec
        # by its producer id), not an identity claim.
        producer = "" if msg.get("type") == "asset.list" else str(msg.get("producer") or "").strip()
        cd_token_matches = self._verify_system_producer_token(msg.get("stream_token"), inputs=producer_inputs)
        file_token_matches = {
            actor: self._verify_system_producer_token(msg.get("stream_token"), actor, producer_inputs)
            for actor in file_sources
        }
        producer_ids = {FIXED_SYSTEM_PRODUCER_STREAM_ID, *file_sources}
        service_attempted = bool(
            claim in producer_ids
            or wmi_brief_producer.is_actor(claim)
            or self._file_service_for(claim) is not None
            or producer in producer_ids
            or cd_token_matches or any(file_token_matches.values())
        )
        if service_attempted:
            if claim in file_sources:
                configured_id = claim
                enabled = file_token_matches[claim]
            else:
                configured_id = str(os.environ.get(SYSTEM_PRODUCER_STREAM_ID_ENV) or "").strip()
                enabled = configured_id == FIXED_SYSTEM_PRODUCER_STREAM_ID and cd_token_matches
            authenticated = bool(
                enabled and claim == configured_id
                and msg.get("type") == "hello"
                and self._valid_system_producer_hello(msg, configured_id, producer_inputs)
            )
            if authenticated:
                self._client_system_producers[websocket] = configured_id
                if wmi_brief_producer.is_actor(configured_id):
                    self._client_brief_configs[websocket] = configs[1]
                if configured_id in file_sources:
                    self._client_token_hashes[websocket] = hashlib.sha256(
                        msg["stream_token"].encode("utf-8")
                    ).hexdigest()
            context.update({
                "service_attempted": True,
                "service_authenticated": authenticated,
                "service_actor": configured_id if authenticated else "",
                "reason_code": TOKEN_REASON_VERIFIED if authenticated else TOKEN_REASON_WRONG_SEAT,
            })
            return self._diag_auth_result(websocket, msg, context, started)

        if not self._token_auth_requested(msg) and not cached_hash:
            return self._diag_auth_result(websocket, msg, context, started)

        token = msg.get("stream_token")
        claim = str(msg.get("from_stream_id") or msg.get("actor_stream_id") or "").strip()
        # Keep wire-controlled values out of telemetry labels. The operation
        # label is intentionally a fixed vocabulary, even for malformed input.
        operation = "identity"
        # A tokenless RPC can follow an authenticated hello on this socket.
        # Keep only its hash and revalidate against current durable state.
        # An explicitly supplied bad token never falls back to the binding.
        use_binding = "stream_token" not in msg and cached_hash is not None
        reason_code = None if use_binding else self._token_input_reason(token)
        owner: str | None = None
        verified_generation: str | None = None
        retired_owner: dict[str, Any] | None = None

        if reason_code is None:
            if self.store is None:
                reason_code = TOKEN_REASON_INTERNAL_ERROR
            else:
                token_hash = cached_hash if use_binding else hashlib.sha256(token.encode("utf-8")).hexdigest()
                try:
                    state = await self.store.stream_token_state(token_hash)
                    if state is None:
                        reason_code = TOKEN_REASON_EXPIRED
                    elif state.get("token_hash_version") != STREAM_TOKEN_HASH_VERSION:
                        reason_code = TOKEN_REASON_INTERNAL_ERROR
                    elif state.get("status") != "open":
                        reason_code = TOKEN_REASON_EXPIRED
                        if (msg.get('type') == 'assistant.transfer' and msg.get('action') in {'status','request','authorization-status'}
                                and (not claim or claim == state.get('stream_id'))):
                            # Identity authenticates only a stored migration receipt;
                            # it never becomes token_verified or admits a new move.
                            context['retired_transfer_owner'] = {
                                'stream_id':state['stream_id'],'session_generation':state['session_generation']}
                        # Narrow read-back identity for a retired protected
                        # assistant's own handoff receipt. Never token_verified;
                        # SpawnCtl serves only the stored receipt with it.
                        closed_owner = str(state.get("stream_id") or "")
                        if (msg.get("type") == "spawn" and msg.get("handoff") is True
                                and closed_owner
                                and msg.get("handoff_from_stream_id") == closed_owner
                                and (not claim or claim == closed_owner)):
                            retired_owner = {
                                "stream_id": closed_owner,
                                "session_generation": state.get("session_generation"),
                                "token_hash": token_hash,
                            }
                    else:
                        owner = str(state.get("stream_id") or "").strip() or None
                        verified_generation = state.get("session_generation")
                        reason_code = (
                            TOKEN_REASON_VERIFIED
                            if owner
                            else TOKEN_REASON_INTERNAL_ERROR
                        )
                except Exception:  # noqa: BLE001 - auth is fail-closed
                    reason_code = TOKEN_REASON_INTERNAL_ERROR

        if reason_code == TOKEN_REASON_VERIFIED:
            prior = self._client_authenticated_streams.get(websocket)
            if (prior is not None and str(owner) != prior) or (
                claim and claim != owner
            ):
                reason_code = TOKEN_REASON_WRONG_SEAT
                owner = None
            else:
                owner = str(owner)
                # Detached requests retain verified context, not departed bindings.
                if getattr(websocket, "_pentacle_registration_live", True):
                    self._client_authenticated_streams[websocket] = owner
                    self._client_token_hashes[websocket] = token_hash
                    if websocket in self._client_seat_sign_ins:
                        self._clients.add(websocket)

        if reason_code == TOKEN_REASON_VERIFIED:
            checked = {"reason_code": TOKEN_REASON_VERIFIED, "stream_id": owner or claim}
        else:
            self._client_authenticated_streams.pop(websocket, None)
            self._client_token_hashes.pop(websocket, None)
            if websocket in self._client_seat_sign_ins:
                self._clients.discard(websocket)
            checked = {"reason_code": reason_code or TOKEN_REASON_INTERNAL_ERROR, "stream_id": ""}
        self.hooks.on_token_checked(**checked, operation=operation)
        token_verified = reason_code == TOKEN_REASON_VERIFIED
        context.update(
            {
                "stream_id": owner or "",
                "session_generation": verified_generation if reason_code == TOKEN_REASON_VERIFIED else None,
                "token_verified": token_verified,
                "reason_code": reason_code or TOKEN_REASON_INTERNAL_ERROR,
                "dot_principal": bool(
                    reason_code == TOKEN_REASON_VERIFIED
                    and owner in self.dot_principal_stream_ids
                ),
            }
        )
        if context["dot_principal"] and getattr(websocket, "_pentacle_registration_live", True):
            # Sticky: once a Dot, enforced as a Dot for the connection's life.
            self._client_dot_connections.add(websocket)
        if retired_owner is not None and reason_code == TOKEN_REASON_EXPIRED:
            context["retired_handoff_owner"] = retired_owner
        # Opt-in seat operator authority (default OFF). A verified INTERNAL seat
        # is the operator interface on a headless/CLI install, so a deployment
        # may elect to treat its seat token as operator-equivalent for the
        # privileged RPCs. This is gated behind `self._seat_operator_authority`
        # so the historical public default (seat token authenticates the seat
        # but confers no operator authority) is preserved unless a deployment
        # opts in. A Dot (external/restricted) principal is NEVER elevated, in
        # any mode, loopback included: it cannot fabricate an authenticated
        # operator dispatch. Unverified, expired, wrong-seat and anonymous
        # connections remain fail-closed regardless of the flag.
        if token_verified and self._seat_operator_authority and not context["dot_principal"]:
            context["operator_authenticated"] = True
            context["operator_principal"] = context["operator_principal"] or f"agent:{owner}"
            context["operator_authority_source"] = "stream_token"
        return self._diag_auth_result(websocket, msg, context, started)

    @staticmethod
    def _report_producer_id() -> str | None:
        producer = report_producer.load()
        return producer.stream_id if producer is not None else None

    def register_file_service(self, verb, *, owns, sources, read_token, handler) -> None:
        """Wire one durable RPC for a restricted, file-authenticated namespace."""
        self._file_services[verb] = _FileService(verb, owns, sources, read_token)
        self.handlers[verb] = handler

    def _file_service_for(self, actor: Any) -> _FileService | None:
        return next((service for service in self._file_services.values() if service.owns(actor)), None)

    def _producer_inputs(self) -> _ProducerInputs:
        configs = report_producer.load(), wmi_brief_producer.load()
        sources = self._file_token_sources(configs)
        readers = {}
        for service in self._file_services.values():
            sources = {actor: path for actor, path in sources.items() if not service.owns(actor)}
            enrolled = service.sources()
            sources.update(enrolled)
            readers.update(dict.fromkeys(enrolled, service.read_token))
        return configs, sources, {}, readers

    @staticmethod
    def _file_token_sources(configs: _ProducerConfigs | None = None) -> dict[str, str | None]:
        """Fixed principals whose credential is a user-owned 0600 token file,
        re-read on every RPC (removal/rotation revokes bound sockets too)."""
        sources = {
            screen_monitor_principal.ACTOR: os.environ.get(screen_monitor_principal.TOKEN_FILE_ENV),
            screen_acquisitions_principal.ACTOR: os.environ.get(screen_acquisitions_principal.TOKEN_FILE_ENV),
            WORK_REPORT_READER: os.environ.get(WORK_REPORT_READER_TOKEN_FILE_ENV),
            WMI_BACKUP_PRODUCER_STREAM_ID: os.environ.get(WMI_BACKUP_STREAM_TOKEN_FILE_ENV),
            BOT_MESSAGING_PRODUCER_STREAM_ID: os.environ.get(BOT_MESSAGING_STREAM_TOKEN_FILE_ENV),
        }
        from provider_accounts import watcher_sources
        sources.update(watcher_sources())
        producer, brief = configs if configs is not None else (report_producer.load(), wmi_brief_producer.load())
        if producer is not None:
            sources[producer.stream_id] = producer.token_file
        if brief is not None:
            sources[brief.stream_id] = brief.token_file
        return sources

    @staticmethod
    def _system_producer_token(
        actor: str = FIXED_SYSTEM_PRODUCER_STREAM_ID, inputs: _ProducerInputs | None = None
    ) -> str | None:
        # Fixed principals and the warning-only scheduled job namespace.
        if inputs is None:
            configs = report_producer.load(), wmi_brief_producer.load()
            inputs = configs, Server._file_token_sources(configs), {}, {}
        (report, brief), sources, reads, readers = inputs
        if wmi_brief_producer.is_actor(actor):
            if brief is None or brief.stream_id != actor or (report is not None and report.stream_id == actor):
                return None
        if actor in readers and report is not None and report.stream_id == actor:
            return None

        def read(source_actor, path, *, strict):
            if (reader := readers.get(source_actor)) is not None:
                if path is None:
                    return None
                key = Path(path)
                if key not in reads:
                    reads[key] = reader(path)
                return reads[key]
            return Server._read_token_path(path, reads, strict=strict)

        if actor in sources:
            expected = read(actor, sources[actor], strict=True)
            if not expected:
                return None
            # A file principal never shares a credential with the CD producer
            # or with another file principal: a shared value is refused.
            others = [Server._system_producer_token(FIXED_SYSTEM_PRODUCER_STREAM_ID, inputs)]
            others += [read(other, path, strict=False) for other, path in sources.items() if other != actor]
            for other in others:
                if other and hmac.compare_digest(expected.encode("utf-8"), other.encode("utf-8")):
                    return None
            return expected
        if actor == FIXED_SYSTEM_PRODUCER_STREAM_ID:
            return Server._read_token_path(os.environ.get(SYSTEM_PRODUCER_STREAM_TOKEN_FILE_ENV), reads, strict=False)
        return None

    @staticmethod
    def _read_token_path(token_file: str | None, reads: dict[Path, str | None], *, strict: bool) -> str | None:
        if not token_file:
            return None
        try:
            path = Path(token_file).expanduser()
            if strict and not report_producer.private_file(path):
                return None
            if path not in reads:
                reads[path] = None  # Remember a failed read too.
                reads[path] = path.read_text(encoding="utf-8").strip() or None
            return reads[path]
        except (OSError, ValueError, UnicodeError):
            return None

    def _verify_system_producer_token(
        self, token: Any, actor: str = FIXED_SYSTEM_PRODUCER_STREAM_ID, inputs: _ProducerInputs | None = None
    ) -> bool:
        expected = self._system_producer_token(actor, self._producer_inputs() if inputs is None else inputs)
        return bool(expected and isinstance(token, str) and hmac.compare_digest(expected.encode("utf-8"), token.encode("utf-8")))

    @staticmethod
    def _auth_error_frame(verb: str, request_id: Any, code: str) -> dict[str, Any]:
        frame = {"type": f"{verb}.error", "error_code": code}
        if verb == "work.item.seats":
            frame["error"] = "Work item seat lookup was denied."
        if request_id is not None:
            frame["request_id"] = request_id
        return frame

    def _valid_system_producer_hello(
        self, msg: dict[str, Any], actor: str = FIXED_SYSTEM_PRODUCER_STREAM_ID, inputs: _ProducerInputs | None = None
    ) -> bool:
        subscribe = msg.get("subscribe")
        return bool(
            msg.get("from_stream_id") == actor
            and self._verify_system_producer_token(msg.get("stream_token"), actor, inputs)
            and isinstance(subscribe, dict)
            and subscribe.get("snapshot") is False
            and subscribe.get("mode") == "rpc"
        )

    def _valid_report_producer_publish(self, msg: dict[str, Any]) -> bool:
        producer = report_producer.load()
        if producer is None or not set(msg).issubset(REPORT_PRODUCER_PUBLISH_FIELDS):
            return False
        actor = producer.stream_id
        cutoff = producer.cutoff(msg.get("asset_id"))
        body = msg.get("body")
        return bool(
            cutoff is not None
            and msg.get("from_stream_id") == actor
            and self._verify_system_producer_token(msg.get("stream_token"), actor)
            and msg.get("stream_id") == actor
            and msg.get("producer") == actor
            and isinstance(msg.get("request_id"), str)
            and msg["request_id"]
            and len(msg["request_id"]) <= 120
            and msg.get("content_type") == "report"
            and msg.get("spec_id") == producer.spec_id
            and msg.get("tags") == [producer.tag]
            and msg.get("title") == producer.title_for(cutoff)
            and isinstance(body, str)
            and body
            and len(body.encode("utf-8")) <= producer.body_max_bytes
        )

    def _valid_system_notification_create(
        self, msg: dict[str, Any], actor: str = FIXED_SYSTEM_PRODUCER_STREAM_ID
    ) -> bool:
        wmi = actor == WMI_BACKUP_PRODUCER_STREAM_ID
        bot = actor == BOT_MESSAGING_PRODUCER_STREAM_ID
        fields = SYSTEM_NOTIFICATION_CREATE_FIELDS | {"destination"} if wmi else SYSTEM_NOTIFICATION_CREATE_FIELDS
        if not set(msg).issubset(fields):
            return False
        if (
            msg.get("from_stream_id") != actor
            or not self._verify_system_producer_token(msg.get("stream_token"), actor)
            or msg.get("producer") != actor
            or not isinstance(msg.get("request_id"), str)
            or not msg["request_id"]
            or not isinstance(msg.get("title"), str)
            or not msg["title"].strip()
            or ("body" in msg and not isinstance(msg.get("body"), str))
            or not isinstance(msg.get("severity"), str)
            or msg.get("severity") not in {"info", "warning", "critical"}
            or ("actions" in msg and msg.get("actions") != [])
            or not isinstance(msg.get("dedup_key"), str)
        ):
            return False
        if wmi and (
            msg.get("destination") != WMI_BACKUP_NOTIFICATION_DESTINATION
            or len(msg["request_id"]) > 120
            or len(msg["title"]) > 120
            or not isinstance(msg.get("body"), str)
            or not msg["body"].strip()
            or len(msg["body"]) > 1200
            or msg.get("severity") not in {"warning", "critical"}
        ):
            return False
        if bot:
            return (
                msg["title"] == "Bot messaging failure"
                and "body" not in msg
                and msg["severity"] == "critical"
                and BOT_MESSAGING_DEDUP_RE.fullmatch(msg["dedup_key"]) is not None
            )
        pattern = WMI_BACKUP_DEDUP_RE if wmi else SYSTEM_NOTIFICATION_DEDUP_RE
        match = pattern.fullmatch(msg["dedup_key"])
        if match is None:
            return False
        try:
            datetime.strptime(match.group(1), "%Y-%m-%d")
        except ValueError:
            return False
        return True

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    @staticmethod
    def _safe_telemetry_label(value: str, *, fallback: str) -> str:
        raw = value or fallback
        suffix = "...<truncated>"
        safe: list[str] = []
        length = 0
        for char in raw:
            rendered = char if char in _TELEMETRY_LOG_SAFE_CHARS else f"%{ord(char):02X}"
            if length + len(rendered) > MAX_UNSUPPORTED_LABEL_LENGTH:
                return "".join(safe)[: max(0, MAX_UNSUPPORTED_LABEL_LENGTH - len(suffix))] + suffix
            safe.append(rendered)
            length += len(rendered)
        label = "".join(safe)
        if value and label in (
            UNSUPPORTED_OVERFLOW_VERB,
            UNSUPPORTED_OTHER_CALLER,
            *UNSUPPORTED_FALLBACK_LABELS,
        ):
            # Keep raw untrusted labels distinct from the aggregate sentinels.
            label = "".join(
                f"%{ord(char):02X}" if char in "<>" else char
                for char in label
            )
        return label

    def _record_unsupported(self, verb: str, *, caller: str | None) -> None:
        telemetry_verb = self._safe_telemetry_label(verb, fallback="<missing>")
        caller_name = self._safe_telemetry_label(caller or "", fallback="<unknown>")
        if telemetry_verb not in self._unsupported_records:
            # Reserve one record slot for the overflow bucket until it exists;
            # otherwise the first overflow hit would create MAX+1 records.
            named_capacity = MAX_UNSUPPORTED_VERBS - (
                0 if UNSUPPORTED_OVERFLOW_VERB in self._unsupported_records else 1
            )
            if named_capacity <= 0 or len(self._unsupported_records) >= named_capacity:
                telemetry_verb = UNSUPPORTED_OVERFLOW_VERB
        timestamp = self._utc_now()
        record = self._unsupported_records.setdefault(
            telemetry_verb,
            {
                "count": 0,
                "callers": {},
                "first_seen": timestamp,
                "last_seen": timestamp,
                "last_caller": caller_name,
            },
        )
        record["count"] += 1
        callers = record["callers"]
        if caller_name not in callers:
            # Apply the same reservation to the bounded caller map so the
            # first overflow identity cannot create MAX+1 caller keys.
            caller_capacity = MAX_UNSUPPORTED_CALLERS_PER_VERB - (
                0 if UNSUPPORTED_OTHER_CALLER in callers else 1
            )
            if caller_capacity <= 0 or len(callers) >= caller_capacity:
                caller_name = UNSUPPORTED_OTHER_CALLER
        callers[caller_name] = callers.get(caller_name, 0) + 1
        record["last_seen"] = timestamp
        record["last_caller"] = caller_name

        now = _monotonic()
        last_logged_at = self._unsupported_last_logged_at.get(telemetry_verb)
        if last_logged_at is None or now - last_logged_at >= UNSUPPORTED_LOG_INTERVAL_SECONDS:
            self._unsupported_last_logged_at[telemetry_verb] = now
            log.warning(
                "unsupported_in_v2 verb=%s caller=%s count=%d timestamp=%s",
                "unknown" if _CONN_LOG_SAFE.get() or _CONN_AUTH.get() is not None else telemetry_verb,
                "unknown" if _CONN_LOG_SAFE.get() or _CONN_AUTH.get() is not None else caller_name,
                record["count"],
                timestamp,
            )

    def _unsupported_stats_snapshot(self) -> dict[str, Any]:
        verbs: dict[str, dict[str, Any]] = {}
        total = 0
        for verb in sorted(self._unsupported_records):
            record = self._unsupported_records[verb]
            count = int(record["count"])
            total += count
            verbs[verb] = {
                "verb": verb,
                "count": count,
                "caller": record["last_caller"],
                "callers": dict(sorted(record["callers"].items())),
                "first_seen": record["first_seen"],
                "last_seen": record["last_seen"],
            }
        recent = sorted(
            verbs.values(),
            key=lambda record: (record["last_seen"], record["verb"]),
            reverse=True,
        )
        return {"total": total, "verbs": verbs, "recent": recent}

    def _unsupported(self, verb: str, request_id: Any, *, caller: str | None = None) -> dict[str, Any]:
        self._record_unsupported(verb, caller=caller)
        reply = {
            "type": f"{verb}.error",
            "error_code": "unsupported_in_v2",
            "verb": verb,
        }
        if request_id is not None:
            reply["request_id"] = request_id
        return reply

    # -- handlers (no business logic lives here) ---------------------------

    async def _on_ping(self, msg: dict[str, Any]) -> dict[str, Any]:
        websocket = msg.get("_client_websocket")
        if websocket in self._client_home_history:
            try:
                await self.thread_ledger.verify_home_history_operator(msg["_auth_context"])
            except ValueError:
                self._unregister_client(websocket)
                await self._close_ws(websocket, 1008, "operator_credential_revoked")
        return {"type": "pong"}

    @staticmethod
    def _optional_string_list(value: Any, field_name: str) -> frozenset[str] | None:
        if value is None:
            return None
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"subscribe.{field_name} must be list[str]")
        return frozenset(item for item in value if item)

    def _subscription_for_message(
        self, msg: dict[str, Any],
    ) -> tuple[bool, frozenset[str] | None, frozenset[str], str]:
        websocket = msg.get("_client_websocket")
        if websocket is None:
            return True, None, frozenset(), "full"
        if websocket not in self._client_include_subagents:
            return False, None, frozenset(), "full"
        return (
            bool(self._client_include_subagents.get(websocket, False)),
            self._client_opened_by_host_ids.get(websocket),
            self._client_exclude_event_types.get(websocket, frozenset()),
            self._client_events_mode.get(websocket, "full"),
        )

    def _session_is_visible_to_client(
        self,
        session: dict[str, Any] | None,
        include_subagents: bool,
        opened_by_host_ids: frozenset[str] | None,
        include_assistant_composite: bool = False,
    ) -> bool:
        if session is None:
            return True
        if is_direct_stream(session.get("stream_id") or f"{session.get('host')}:{session.get('session_name')}"):
            return False
        if (
            str(session.get("provider") or "") == "composite"
            and self._composite_for(session.get("stream_id")) is not None
            and not include_assistant_composite
        ):
            return False
        visibility = str(session.get("visibility") or "default").lower()
        if not include_subagents and visibility in {"hidden", "nested", "subagent"}:
            return False
        if opened_by_host_ids is None:
            return True
        return str(session.get("opened_by_host_id") or "") in opened_by_host_ids

    def _stream_is_visible_to_client(
        self,
        stream_id: str,
        include_subagents: bool,
        opened_by_host_ids: frozenset[str] | None,
        include_assistant_composite: bool = False,
        *, project_visibility: bool = False,
    ) -> bool:
        if is_direct_stream(stream_id):
            return False
        session = self.sessions.get(stream_id) if self.sessions is not None and stream_id else None
        if project_visibility and session is not None:
            session = self._project_assistant_composite_session(session)
        return self._session_is_visible_to_client(
            session, include_subagents, opened_by_host_ids, include_assistant_composite,
        )

    def shows_stream(self, msg: dict[str, Any], stream_id: str) -> bool:
        """Whether the requesting connection is shown this stream, for its history and what belongs to it."""
        include_subagents, opened_by_host_ids, _excluded, _events_mode = self._subscription_for_message(msg)
        return self._stream_is_visible_to_client(
            stream_id, include_subagents, opened_by_host_ids,
            self._assistant_composite_capable_for_message(msg),
        )

    def _filter_sessions_for_client(
        self,
        sessions: list[dict[str, Any]],
        include_subagents: bool,
        opened_by_host_ids: frozenset[str] | None,
        include_assistant_composite: bool = False,
        scoped_stream_id: str | None = None,
    ) -> list[dict[str, Any]]:
        projected = (
            self._project_assistant_composite_session(session)
            for session in sessions if isinstance(session, dict)
        )
        return [
            session for session in projected
            # Daff is listed only for its authenticated Cosmo scope. Keep this
            # inventory policy out of the shared direct-access visibility checks.
            if not (
                session.get("provider") == "composite"
                and session.get("stream_id") == "daff:assistant"
                and scoped_stream_id != "daff:assistant"
            )
            and self._session_is_visible_to_client(
                session, include_subagents, opened_by_host_ids, include_assistant_composite,
            )
        ]

    def _composites(self) -> dict[str, Any]:
        """The active name->composite map, falling back to the single primary.

        Focused unit tests set only ``self.assistant_composite``; production sets
        the full ``assistant_composites`` map.  Either way this returns the live
        composites to resolve against.
        """
        composites = self.assistant_composites
        if composites:
            return composites
        return {ASSISTANT_ALIAS: self.assistant_composite} if self.assistant_composite is not None else {}

    def _composite_for(self, stream_id: object) -> Any:
        """Return the named assistant composite that owns ``stream_id``, or None."""
        for composite in self._composites().values():
            if composite is not None and composite.is_stream(stream_id):
                return composite
        return None

    def _composite_for_message(self, msg: dict[str, Any]) -> Any:
        """Resolve the composite a composite-scoped verb targets.

        Backend verbs carry the composite identity explicitly (``composite_stream_id``);
        fall back to the primary when absent so single-composite callers are
        unchanged.
        """
        resolved = self._composite_for(str(msg.get("composite_stream_id") or ""))
        return resolved if resolved is not None else self.assistant_composite

    def _enabled_composites(self) -> list[Any]:
        return [c for c in self._composites().values() if c is not None and getattr(c, "enabled", False)]

    def _any_composite_enabled(self) -> bool:
        return bool(self._enabled_composites())

    def _project_assistant_composite_session(self, session: dict[str, Any]) -> dict[str, Any]:
        composite = self._composite_for(session.get("stream_id"))
        if composite is not None:
            return composite.project_session(session)
        projected = dict(session)
        policy = getattr(getattr(self, "sessions", None), "assistant", None)
        daff = self._composites().get("daff")
        config = getattr(daff, "config", None)
        bound_daff = bool(
            getattr(daff, "enabled", False) and config is not None and config.direct_primary
            and session.get("stream_id") == config.direct_primary_stream_id
            and session.get("session_generation") == config.direct_primary_generation
        )
        primary = getattr(self, "assistant_composite", None)
        primary_config = getattr(primary, "config", None)
        bound_front_desk = bool(
            getattr(primary, "enabled", False) and primary_config is not None and primary_config.direct_primary
            and session.get("stream_id") == primary_config.direct_primary_stream_id
            and session.get("session_generation") == primary_config.direct_primary_generation
        )
        if bound_daff or bound_front_desk or (policy is not None and policy.is_daff_backend(session)):
            # Reuse hidden-seat presentation, including legacy persisted defaults.
            # Diagnostic inventories retain these rows; direct access is unchanged.
            projected["visibility"] = "hidden"
        if getattr(self, "queued_send_now", None) is not None:
            from queued_send_now import route_for
            projected["capabilities"] = {**(session.get("capabilities") or {}),
                "queued_send_now": bool(route_for(session, self.local_host,
                    getattr(getattr(self, "hosts", None), "peers", None)))}
        return projected

    @staticmethod
    def _client_wants_assistant_composite(msg: dict[str, Any]) -> bool:
        capabilities = msg.get("capabilities") if isinstance(msg.get("capabilities"), dict) else {}
        subscribe = msg.get("subscribe") if isinstance(msg.get("subscribe"), dict) else {}
        subscribed = subscribe.get("capabilities") if isinstance(subscribe.get("capabilities"), dict) else {}
        return bool(capabilities.get("assistant_composite_v1") or subscribed.get("assistant_composite_v1"))

    @staticmethod
    def _client_wants_work_lanes(msg: dict[str, Any]) -> bool:
        capabilities = msg.get("capabilities") if isinstance(msg.get("capabilities"), dict) else {}
        subscribe = msg.get("subscribe") if isinstance(msg.get("subscribe"), dict) else {}
        subscribed = subscribe.get("capabilities") if isinstance(subscribe.get("capabilities"), dict) else {}
        return bool(capabilities.get("work_lanes_v1") or subscribed.get("work_lanes_v1"))

    @staticmethod
    def _client_wants_assistant_input_results(msg: dict[str, Any]) -> bool:
        capabilities = msg.get("capabilities") if isinstance(msg.get("capabilities"), dict) else {}
        subscribe = msg.get("subscribe") if isinstance(msg.get("subscribe"), dict) else {}
        subscribed = subscribe.get("capabilities") if isinstance(subscribe.get("capabilities"), dict) else {}
        return bool(capabilities.get("assistant_input_results_v1") or subscribed.get("assistant_input_results_v1"))

    def _lane_updates_enabled(self, msg):
        return self.work_lanes is not None and msg.get("_client_websocket") in self.work_lanes.update_clients

    async def _lanes_for_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        frame = await self.work_lanes.current(read=True, with_updates=self._lane_updates_enabled(msg))
        return frame_for_reader(frame, self._lane_reader(msg.get("_client_websocket")))

    def _lane_reader(self, websocket):
        """The person whose own questions a lane may show on this connection, None for an agent or anyone not signed in."""
        if not self._operator_authenticated(websocket) or websocket in self._client_authenticated_streams:
            return None
        return f"operator:{self._connection_trust[websocket].credential_id}"

    def _work_lanes_capable_for_message(self, msg: dict[str, Any]) -> bool:
        """Lane data only for non-scoped, non-Dot clients that negotiated work_lanes_v1."""
        if self.work_lanes is None:
            return False
        websocket = msg.get("_client_websocket")
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("dot_principal") or auth.get("scoped_principal") or self._scoped_stream_for(websocket) is not None:
            return False
        if websocket is not None and websocket in self._client_dot_connections:
            return False
        return bool((websocket is not None and self._client_work_lanes_v1.get(websocket, False))
                    or self._client_wants_work_lanes(msg))

    def _assistant_composite_capable_for_message(self, msg: dict[str, Any]) -> bool:
        websocket = msg.get("_client_websocket")
        return bool(websocket is not None and self._client_assistant_composite_v1.get(websocket, False))

    def _uses_mobile_summary(self, websocket: Any) -> bool:
        state = self._connection_diagnostics.get(websocket)
        return (
            state is not None
            and state.client_metadata_source == "verified_credential"
            and state.client_kind == "mobile"
            and self._client_events_mode.get(websocket) == "summary"
        )

    def _mobile_working_state(self, websocket: Any, state: dict[str, Any]) -> dict[str, Any]:
        """Mobile summary clients receive only queued, failed and unconfirmed input IDs."""
        projected = {key: value for key, value in state.items() if key != "assistant_activity"}
        if "assistant_activity" in state and self._client_assistant_input_results_v1.get(websocket, False):
            # A recorded failure or uncertainty keeps its state after a late answer, so
            # the answer time decides whether the input still needs attention.
            visible = {"failed", "uncertain"}
            desk = self.assistant_composite
            if desk and state.get("stream_id") == desk.config.stream_id and desk.desk_queue_held:
                visible.add("queued")
            projected["assistant_input_results"] = {
                message_id: item["response_state"] for message_id, item in state["assistant_activity"]["inputs"].items()
                if item["response_state"] in visible and not item["final_visible_at"]}
        return projected

    @staticmethod
    def _summary_snapshot_sessions(
        sessions: list[dict[str, Any]], *, mobile: bool = False,
    ) -> list[dict[str, Any]]:
        """Return v1-compatible compact session rows for summary-mode hello.

        The full inventory stays authoritative for normal subscribers.  Summary
        subscribers receive the sidebar fields, but never persistence-only
        columns such as token hashes, transcript paths, or reopen bookkeeping.
        A mobile summary client also skips fields it does not consume.
        """
        fields = (
            "stream_id", "host", "session_name", "provider", "display_name",
            "last_event_at", "last_text", "last_kind", "last_tool_activity", "draft", "question",
            "pending_peer_messages", "role", "role_source", "phase", "spec_id", "spec_ids",
            "qualified_spec_ids", "spec_binding_provenance", "assigned_spec_id", "spec_resolution",
            "visibility", "self_close_on_completion", "online", "pending",
            "working", "working_label", "background_busy", "background_label", "busy",
            "busy_reasons", "parent_stream_id", "handoff_from_stream_id",
            "opened_by_host_id", "status_card", "usage", "context_tokens",
            "model_context_window", "context_updated_at", "context_level", "model",
            "effort", "requested_model", "requested_effort", "effective_model",
            "effective_effort", "routing_integrity", "routing_integrity_reason",
            "routing_integrity_event_id", "routing_integrity_updated_at", "agent_id", "preview", "attached",
            "created", "last_activity", "pane_pid", "pane_status", "capture_liveness", "close_pending",
            "close_intent_id", "close_requested_at", "session_generation", "turn_state",
            "session_kind", "capabilities", "assistant_activity", "working_turn_started_ms",
            "turn_state_since", "turn_state_sources", "host_status",
            "host_status_reason", "host_status_since",
            "bootstrap_state", "state", "agents", "objective", "objective_source",
            "summary_source_event",
        )
        if mobile:
            fields = tuple(field for field in fields if field not in _MOBILE_SUMMARY_OMITTED_FIELDS)
        legacy = frozenset({
            "stream_id", "host", "session_name", "provider", "display_name", "role",
            "phase", "visibility", "online", "pending", "working", "working_label",
            "parent_stream_id", "handoff_from_stream_id", "opened_by_host_id",
            "host_status", "host_status_reason", "host_status_since",
        })
        # A supplied null turn start means idle; dropping it would read as legacy.
        explicit = frozenset({"working_turn_started_ms"})
        return [
            {
                field: session[field]
                for field in fields
                if field in session
                and (field in legacy or field in explicit
                     or session[field] not in (None, "", False, 0, [], {}))
            }
            for session in sessions
            if isinstance(session, dict)
        ]

    def _frame_for_client(
        self, websocket: Any, frame_type: str, payload: dict[str, Any], *, origin_credentials=None,
    ) -> dict[str, Any] | None:
        if websocket in self._operator_rejected or websocket in self._contact_proof_clients:
            return None
        if "_reader" in payload:
            if not payload["_reader"] or payload["_reader"] != self._lane_reader(websocket):
                return None
            payload = {key: value for key, value in payload.items() if key != "_reader"}
        if frame_type == "notification":
            notification = payload.get("notification") or {}
            if ("_thread_direct_audience" in notification
                    or is_direct_stream((notification.get("question") or {}).get("producer_stream_id"))):
                owner = notification.get("_thread_direct_audience")
                if not owner or owner != self._lane_reader(websocket):
                    return None
                payload = {**payload, "notification": {k: v for k, v in notification.items()
                                                            if k != "_thread_direct_audience"}}
        if not (self._is_loopback_client(websocket)
                or self._operator_authenticated(websocket)
                or websocket in self._client_authenticated_streams):
            return None
        # External scoped ("Dot") connection: keyed on the sticky marker so a
        # revoked Dot (loopback or not) is never dropped back onto the normal
        # fan-out. v1 (read OFF, the default): a Dot connection receives NO
        # broadcast frame at all — not even the projected inventory — so no
        # subscription/push read path exists and the assistant's reply frames
        # (chat.event/peer delivery) never reach Dot. When the read toggle is on,
        # only the field-projected session inventory ever reaches it (never
        # chat.event/working.state/report/notification/schedule). A revoked Dot
        # (auth_stream cleared / no longer in the set) or a plain-ws Dot gets
        # nothing at all.
        if websocket in self._client_dot_connections:
            auth_stream = self._client_authenticated_streams.get(websocket)
            if (websocket not in self._tls_connections
                    or auth_stream not in self.dot_principal_stream_ids):
                return None
            if not self.dot_read_enabled:
                return None
            if frame_type != "session.inventory":
                return None
            sessions = payload.get("sessions") if isinstance(payload.get("sessions"), list) else []
            return {
                **payload,
                "sessions": [self._dot_project_session(s) for s in sessions if isinstance(s, dict)
                             and not is_direct_stream(s.get("stream_id"))],
            }
        if frame_type == "chat.event" and isinstance(payload.get("event"), dict):
            payload = {**payload, "event": _strip_thread_origin_facts(payload["event"])}
            payload.pop("thread_origins_v1", None)
        # Stream-scoped credential (Cosmo): every outbound frame is filtered to the
        # one scope stream; a revoked scoped connection receives nothing.
        scope_stream = self._scoped_stream_for(websocket)
        if scope_stream is not None:
            if websocket in self._client_scoped_revoked:
                return None
            if frame_type == "session.inventory":
                sessions = payload.get("sessions") if isinstance(payload.get("sessions"), list) else []
                return {**payload, "sessions": [
                    s for s in sessions if isinstance(s, dict) and s.get("stream_id") == scope_stream
                ]}
            if frame_type == "chat.event":
                event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
                return dict(payload) if str(event.get("stream_id") or "") == scope_stream else None
            if frame_type in {"working.state", "completion.report", "session.died", "notification"}:
                stream_id = str(payload.get("stream_id") or payload.get("from_stream_id") or "")
                if frame_type == "notification":
                    stream_id = str((payload.get("notification") or {}).get("stream_id") or stream_id)
                return dict(payload) if stream_id == scope_stream else None
            # Any other broadcast frame (host.stats, schedule.*, ...) is withheld.
            return None
        # The server speaks first, but a connection has the restrictive default
        # immediately: broadcasts may race the client's hello and must never
        # leak hidden/nested work during that window.
        include_subagents = bool(self._client_include_subagents.get(websocket, False))
        opened_by_host_ids = self._client_opened_by_host_ids.get(websocket)
        exclude_event_types = self._client_exclude_event_types.get(websocket, frozenset())
        if frame_type in exclude_event_types:
            return None
        if frame_type == 'notification' and str((payload.get('notification') or {}).get('producer') or '').startswith('consent.'):
            return None
        # Schedules expose prompt previews and lineage. Registration in the
        # broadcast set happens before hello, so recipient eligibility must be
        # connection-bound and fail closed here rather than inferred from the
        # ordinary inventory subscription.
        if frame_type.startswith("schedule.") and not self._operator_authenticated(websocket):
            return None
        if frame_type == "session.inventory":
            sessions = payload.get("sessions") if isinstance(payload.get("sessions"), list) else []
            projected = self._filter_sessions_for_client(
                sessions, include_subagents, opened_by_host_ids,
                bool(self._client_assistant_composite_v1.get(websocket, False)),
                self._scoped_stream_for(websocket),
            )
            # A summary-mode (mobile) client gets the SAME compact rows on the
            # broadcast path as it already gets in its hello snapshot — the
            # existing reduction was applied only to the snapshot, so summary
            # clients were receiving full ~4.5 KB/session rows on every
            # broadcast. Full-size inventory frames head-of-line-block the
            # focused-liveness pong on a slow link (focused_heartbeat churn).
            if self._client_events_mode.get(websocket) == "summary":
                mobile = self._uses_mobile_summary(websocket)
                projected = self._summary_snapshot_sessions(projected, mobile=mobile)
                if mobile:
                    projected = [public_session_usage(row) for row in projected]
                    if websocket in self._client_status_log_v1:
                        projected = [_short_status_log(row) for row in projected]
            return {**payload, "sessions": projected}
        if frame_type == "chat.event":
            event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
            if not self._stream_is_visible_to_client(
                str(event.get("stream_id") or ""), include_subagents, opened_by_host_ids,
                bool(self._client_assistant_composite_v1.get(websocket, False)),
                project_visibility=True,
            ):
                return None
        if _thread_summary(frame_type, payload):
            # A thread has no session row. Its timeline is an operator read.
            return dict(payload) if self._origin_invalidation_authorized(websocket, origin_credentials) else None
        if frame_type in {"working.state", "completion.report", "session.died", "send.receipt.get.ok",
                          *ORIGIN_FRAMES, "message.summary"}:
            stream_id = str(payload.get("stream_id") or payload.get("from_stream_id") or "")
            if stream_id and not self._stream_is_visible_to_client(
                stream_id, include_subagents, opened_by_host_ids,
                bool(self._client_assistant_composite_v1.get(websocket, False)),
                project_visibility=True,
            ):
                return None
        if frame_type == "work_lanes.inventory":
            if not self._client_work_lanes_v1.get(websocket, False):
                return None
            return frame_for_reader(payload, self._lane_reader(websocket))
        if frame_type == "working.state" and self._uses_mobile_summary(websocket):
            return self._mobile_working_state(websocket, payload)
        return dict(payload)

    def _scoped_credential_revoked(self, credential_id: str, client_kind: str) -> bool:
        """Per-RPC revocation check for a scoped credential (fail closed)."""
        try:
            record = self.operator_credential_registry.load().credentials.get(credential_id)
        except Exception:  # noqa: BLE001 - an unreadable registry fails closed
            return True
        return (record is None or bool(record.get("revoked_at"))
                or record.get("client_kind") != client_kind)

    def _scoped_stream_for(self, websocket: Any) -> str | None:
        """The single stream a scoped connection is confined to, or None."""
        if websocket not in self._client_scoped_connections:
            return None
        trust = self._connection_trust.get(websocket)
        scope = getattr(trust, "scope", None) if trust is not None else None
        stream = (dict(scope).get("stream") if scope else None)
        return stream or None

    async def _scoped_blob_readable(self, credential_id: str, sha: str, scope_stream: str) -> bool:
        """A scoped credential may read only blobs it owns or that its own stream
        references (e.g. an image the assistant posted into the scoped chat)."""
        if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or not credential_id or self.store is None):
            return False
        if await self.store.scoped_owner(kind="blob", key=sha) == credential_id:
            return True
        return bool(scope_stream) and await self.store.blob_referenced_in_stream(
            sha=sha, stream_id=scope_stream,
        )

    def _operator_authenticated(self, websocket: Any) -> bool:
        """The one connection-bound operator predicate used by auth and fanout.

        A stream-scoped (Cosmo) credential is NEVER an operator, even though its
        record carries ``operator_trusted``: excluding scope here makes every
        operator predicate (hello gate, snapshot fanout, consent registration,
        schedule surface) deny-by-default for scoped connections at one point.
        """
        trust = self._connection_trust.get(websocket)
        return bool(
            websocket not in self._operator_rejected
            and trust
            and trust.transport == "v2"
            and trust.operator_trusted
            and not getattr(trust, "scope", None)
            and trust.client_kind in operator_auth.CLIENT_KINDS
        )

    def _registered_operator_trust(self, websocket, auth):
        """Check the current binding for scheduling without minting send authority."""
        trust = self._connection_trust.get(websocket)
        if (websocket not in self._client_send_locks or not self._operator_authenticated(websocket)
                or trust is None or not trust.credential_id
                or auth.get("token_verified") or auth.get("service_attempted")
                or auth.get("local_admin_verified")):
            return None
        return trust if auth.get("operator_principal") == f"operator:{trust.credential_id}" else None

    def _registered_operator_admission(self, websocket, auth):
        """Mint an in-process capability whose socket must still be trusted at INSERT."""
        trust = self._registered_operator_trust(websocket, auth)
        if trust is None:
            return None
        principal = f"operator:{trust.credential_id}"

        def current_principal():
            if (websocket in self._client_send_locks and self._operator_authenticated(websocket)
                    and self._connection_trust.get(websocket) is trust):
                return principal
            return None

        return current_principal

    @staticmethod
    def _positively_authenticated(auth: dict[str, Any]) -> bool:
        """The per-request principal proof; a loopback bootstrap supplies none."""
        return any(auth.get(key) for key in (
            "operator_authenticated", "token_verified", "service_authenticated",
            "scoped_principal",
        ))

    @classmethod
    def _recovery_ingress(cls, auth: dict[str, Any], msg: dict[str, Any]) -> bool:
        if not cls._positively_authenticated(auth):
            return False
        if auth.get("token_verified") is True:
            sender = str(auth.get("stream_id") or "")
            supplied = msg.get("from_stream_id") or msg.get("actor_stream_id")
            return bool(sender) and (supplied is None or str(supplied) == sender)
        return True

    @staticmethod
    def _is_loopback_client(websocket: Any) -> bool:
        """Bootstrap trusts local native tools, never browser-origin requests."""
        # Browsers can connect to loopback from unrelated websites. Presence
        # of Origin removes the local exception even for null/empty/local
        # values; the existing operator/stream/service auth still applies.
        # These are transport headers, never fields in a client message.
        headers = getattr(getattr(websocket, "request", None), "headers", None)
        if headers is None:  # supported legacy websockets server API
            headers = getattr(websocket, "request_headers", None)
        if headers is not None and any(str(name).lower() == "origin" for name in headers):
            return False
        peer = getattr(websocket, "remote_address", None)
        if not isinstance(peer, (tuple, list)) or not peer:
            return False
        try:
            address = ipaddress.ip_address(peer[0])
        except (ValueError, TypeError):
            return False
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return address.is_loopback

    def _authenticate_operator_hello(self, websocket: Any, msg: dict[str, Any]) -> str | None:
        """Bind a v2 UI principal to this socket, or fail the claimed proof closed."""
        challenge = self._operator_challenges.pop(websocket, None)
        if websocket in self._operator_rejected:
            self._diag_auth_failure(websocket, "operator_auth_invalid", "operator_v2")
            return "operator_auth_invalid"
        auth_v2 = msg.get("auth_v2")
        if auth_v2 is None:
            return None
        try:
            received = _HELLO_RECEIVED_AT.get()
            received_at = received[1] if received is not None and received[0] is websocket else time.time()
            if challenge is None or received_at > challenge[1]:
                raise operator_auth.OperatorAuthError("operator auth challenge unavailable")
            if not isinstance(auth_v2, dict) or set(auth_v2) != {"scheme", "credential_id", "proof"}:
                raise operator_auth.OperatorAuthError("invalid operator auth frame")
            if auth_v2.get("scheme") != operator_auth.AUTH_SCHEME:
                raise operator_auth.OperatorAuthError("unsupported operator auth scheme")
            client_kind = operator_auth.canonical_client_kind(msg.get("client"))
            credential_id = operator_auth.canonical_uuid(auth_v2.get("credential_id"))
            proof = operator_auth.decode_b64url(
                auth_v2.get("proof"), expected_bytes=operator_auth.AUTH_PROOF_BYTES,
            )
            trust = self.operator_credential_registry.verify(
                credential_id, client_kind, challenge[0], operator_auth.encode_b64url(proof),
            )
        except operator_auth.OperatorAuthError:
            self._operator_rejected.add(websocket)
            self._clients.discard(websocket)
            self._connection_trust.pop(websocket, None)
            self._diag_auth_failure(websocket, "operator_auth_invalid", "operator_v2")
            return "operator_auth_invalid"
        self._connection_trust[websocket] = trust
        return None

    def _dot_hello_frames(self, events_mode: str) -> list[dict[str, Any]]:
        """The complete hello response for a Dot connection: `[hello, snapshot]`
        with an empty, well-formed snapshot and NO `hosts.stats` frame. Discloses
        no fleet data; unblocks a client that waits for a snapshot."""
        composite_enabled = bool(self._any_composite_enabled())
        hello: dict[str, Any] = {"type": "hello"}
        if composite_enabled:
            hello["capabilities"] = {"assistant_composite_v1": True}
        # NB: no `consent_host_id` — it would disclose the daemon's host id
        # (self.local_host) to Dot. Dot does no consent flow, and the hello
        # response must carry no host detail.
        snapshot: dict[str, Any] = {
            "type": "snapshot",
            "events_mode": events_mode,
            "capabilities": {
                "close_expected_generation": True,
                **({"assistant_composite_v1": True} if composite_enabled else {}),
            },
            "sessions": [],
            "notifications": [],
            "updates": [],
            "hosts": {},
            "working_states": {},
        }
        return [hello, snapshot]

    def _scoped_hello_frames(self, events_mode: str) -> list[dict[str, Any]]:
        """The complete hello response for a scoped (Cosmo) connection:
        `[hello, snapshot]` with an empty, well-formed snapshot and NO
        `hosts.stats` frame.  A scoped client is confined to one stream and reads
        it via `request_stream_events`; its hello discloses no fleet data (no
        sessions/hosts/working_states), mirroring the Dot restriction.  Carries
        the composite capability so the client knows the assistant surface is up.
        """
        composite_enabled = bool(self._any_composite_enabled())
        hello: dict[str, Any] = {"type": "hello"}
        if composite_enabled:
            hello["capabilities"] = {"assistant_composite_v1": True}
        snapshot: dict[str, Any] = {
            "type": "snapshot",
            "events_mode": events_mode,
            "capabilities": {
                "close_expected_generation": True,
                **({"assistant_composite_v1": True} if composite_enabled else {}),
            },
            "sessions": [],
            "notifications": [],
            "updates": [],
            "hosts": {},
            "working_states": {},
        }
        return [hello, snapshot]

    def _home_admission(self, msg):
        socket = msg.get("_client_websocket")
        trust = self._connection_trust.get(socket)
        if self.store and trust and trust.client_kind in {"pentacle-mobile", "pentacle"}:
            return self._registered_operator_admission(socket, msg.get("_auth_context") or {})
        return None

    def _send_person_update(self, person, frame, *, mobile_only=False):
        encoded = json.dumps(frame, separators=(",", ":"))
        for ws in tuple(self._clients):
            if (not self._client_snapshot_requested.get(ws) or not self._operator_authenticated(ws)
                    or ws in self._client_authenticated_streams):
                continue
            trust = self._connection_trust[ws]
            if mobile_only and trust.client_kind != "pentacle-mobile":
                continue
            if self.hooks.home_sender(f"operator:{trust.credential_id}") == person:
                self._enqueue(ws, frame["type"], encoded)

    def _home_started(self, person: str, first_seq: int):
        self._send_person_update(person, {
            "type": "home.started", "name": person, "first_seq": first_seq,
        }, mobile_only=True)

    async def _on_dashboard_visibility(self, msg):
        error = {"type": "dashboard.visibility.error", "request_id": msg.get("request_id")}
        person = msg.get("person")
        visibility = self.hooks.dashboard_visibility
        if visibility is None:
            return dict(error, error_code="dashboard_unauthorized")
        try:
            selection = await visibility(msg.get("_auth_context") or {}, person, msg.get("hidden_boards", ...))
        except PermissionError:
            return dict(error, error_code="dashboard_unauthorized")
        except ValueError:
            return dict(error, error_code="dashboard_invalid")
        if "hidden_boards" in msg:
            self._send_person_update(person, {"type": "dashboard.visibility.changed", **selection})
        return {"type": "dashboard.visibility.ok", "request_id": msg.get("request_id"),
                "person": person, **selection}

    async def _on_hello(self, msg: dict[str, Any]) -> list[dict[str, Any]]:
        websocket = msg.get("_client_websocket")
        current = _CONN_AUTH.get()
        if websocket not in self._connection_diagnostics or (
                current is not None and current.websocket is websocket and not current.finished
                and current.owner is asyncio.current_task()):
            return await self._on_hello_inner(msg)
        self._diag_hello_metadata(websocket, msg)
        decision = _AuthDiagnostic(websocket, "hello", _monotonic())
        decision.explicit = "auth_v2" in msg or self._token_auth_requested(msg)
        token = _CONN_AUTH.set(decision)
        try:
            return await self._on_hello_inner(msg)
        finally:
            self._diag_auth_finish(decision)
            _CONN_AUTH.reset(token)

    async def _on_hello_inner(self, msg: dict[str, Any], *, refresh: bool = False) -> list[dict[str, Any]]:
        """Apply hello.subscribe before constructing the connection's frames."""
        subscribe = msg.get("subscribe") if isinstance(msg.get("subscribe"), dict) else {}
        websocket = msg.get("_client_websocket")
        if websocket in self._contact_proof_clients and (subscribe.get("snapshot") is not False or subscribe.get("mode") != "rpc"):
            return [{"type": "hello.error", "error_code": "contact_proof_only"}]
        try:
            opened_by_host_ids = self._optional_string_list(
                subscribe.get("opened_by_host_ids"), "opened_by_host_ids",
            )
            exclude_event_types = self._optional_string_list(
                subscribe.get("exclude_event_types"), "exclude_event_types",
            ) or frozenset()
        except ValueError as exc:
            return [{"type": "hello.error", "error": str(exc)}]
        include_subagents = bool(subscribe.get("include_subagents"))
        events_mode = str(subscribe.get("events_mode") or "full").lower()
        if events_mode not in {"full", "summary"}:
            events_mode = "full"
        snapshot_requested = subscribe.get("snapshot") is not False and str(
            subscribe.get("mode") or "",
        ).lower() != "rpc"
        websocket = msg.get("_client_websocket")
        consent_ready = True
        if websocket is not None and not refresh:
            auth_started = _monotonic() if websocket in self._connection_diagnostics else None
            error_code = self._authenticate_operator_hello(websocket, msg)
            decision = _CONN_AUTH.get()
            if auth_started is not None and decision is not None and decision.websocket is websocket:
                decision.elapsed += _monotonic() - auth_started
            if error_code:
                return [{"type": "hello.error", "error_code": error_code}]
            # The dispatch-time `_auth_context` ran before `_authenticate_operator_hello`
            # bound this socket's trust, so re-derive it now that the credential
            # (and any server-authoritative scope/revocation) is known.  This makes
            # `scoped_principal` live on the hello itself and keeps the scoped
            # connection registry/revocation set in sync.
            auth = await self._auth_context(websocket, msg)
            msg["_auth_context"] = auth
            if not self._is_loopback_client(websocket) and not (
                self._operator_authenticated(websocket) or auth.get("token_verified")
                or auth.get("scoped_principal")
                or (auth.get("service_authenticated") and not snapshot_requested
                    and str(subscribe.get("mode") or "").lower() == "rpc")
            ):
                self._diag_auth_failure(websocket, "authentication_required")
                return [{"type": "hello.error", "error_code": "authentication_required"}]
            self._client_include_subagents[websocket] = include_subagents
            self._client_opened_by_host_ids[websocket] = opened_by_host_ids
            self._client_exclude_event_types[websocket] = exclude_event_types
            self._client_events_mode[websocket] = events_mode
            self._client_snapshot_requested[websocket] = snapshot_requested
            self._client_assistant_composite_v1[websocket] = self._client_wants_assistant_composite(msg)
            self._client_work_lanes_v1[websocket] = self._client_wants_work_lanes(msg)
            caps = msg.get("capabilities")
            if isinstance(caps, dict) and caps.get("status_log_v1") is True:
                self._client_status_log_v1.add(websocket)
            else:
                self._client_status_log_v1.discard(websocket)
            if isinstance(caps, dict) and caps.get("history_self_bound_v1") is True:
                self._client_history_self_bound.add(websocket)
            else:
                self._client_history_self_bound.discard(websocket)
            if isinstance(caps, dict) and caps.get("assistant_owes_v1") is True:
                self._client_assistant_owes_v1.add(websocket)
            else:
                self._client_assistant_owes_v1.discard(websocket)
            self._client_assistant_input_results_v1[websocket] = self._client_wants_assistant_input_results(msg)
            if self.work_lanes is not None:
                if (self._work_lanes_capable_for_message(msg) and isinstance(caps, dict)
                        and caps.get("work_lane_updates_v1") is True):
                    self.work_lanes.update_clients.add(websocket)
                else:
                    self.work_lanes.update_clients.discard(websocket)
            self._sign_in(websocket, auth)
            self._diag_admitted(websocket, msg, events_mode, snapshot_requested)
            # v1 (parent ruling f4e6c3cf): a Dot connection's hello discloses no
            # fleet data, whatever it subscribed to. Return exactly
            # [hello, <empty snapshot>] — no fleet sessions/notifications/
            # working_states/schedules, and crucially NO directly-appended
            # hosts.stats frame (which carries live host telemetry and bypasses
            # _frame_for_client). This also unblocks the stock agent-orch client,
            # which blocks waiting for a snapshot frame. Unconditional: Dot never
            # reads the fleet via hello; when the read toggle is on it reads via
            # the explicit projected list_sessions RPC instead.
            if websocket in self._client_dot_connections:
                return self._dot_hello_frames(events_mode)
            # A scoped (Cosmo) connection authenticates as a valid credential but
            # is NOT an operator: it gets an empty, fleet-free hello (no sessions,
            # hosts, working states or hosts.stats) and reads its one scope stream
            # via request_stream_events, under the one-stream egress filter.  It
            # also never enters the operator consent registration below.
            if websocket in self._client_scoped_connections:
                return self._scoped_hello_frames(events_mode)
            ledger = getattr(self, "thread_ledger", None)
            # Both interactive apps negotiate the assistant and work lanes.
            # A bootstrap readback, RPC client or snapshot refresh must never enroll.
            if (not refresh and snapshot_requested and getattr(ledger, "home_setup_pending", False)
                    and ledger.available and isinstance(caps, dict) and caps.get("assistant_composite_v1") is True
                    and caps.get("work_lanes_v1") is True and (proof := self._home_admission(msg))):
                try:
                    await ledger.enroll_fresh_home(dict(auth, current_operator=proof))
                except (ValueError, sqlite3.Error, OSError):
                    log.warning("subsystem=assistant_home fresh_enrollment=unavailable")
            if self.store and self._operator_authenticated(websocket) and self._connection_trust[websocket].client_kind == 'pentacle-mobile':
                try:
                    # A protected handoff can hold authority_lock throughout
                    # launch. This credential-only upsert checks the registry
                    # in the Store transaction and never reads or grants a role.
                    await self.store.consent_operation('consent.client_support', {'capabilities': msg.get('capabilities', {})},
                        await self._auth_context(websocket, {}), self.operator_credential_registry, self.sessions.assistant.role)
                except consent.ConsentError as exc:
                    if exc.code != "consent_registry_unavailable":
                        raise
                    consent_ready = False
                    now = time.monotonic()
                    if now >= getattr(self, "_consent_support_warn_after", 0.0):
                        log.warning("consent capability registration unavailable: registry unavailable")
                        self._consent_support_warn_after = now + 60.0
        if not snapshot_requested:
            frames = [{
                "type": "ready", "snapshot": False, "events_mode": events_mode,
                "hostedDashboardPolicy": hosted_dashboard_frame_policy(),
            }]
            if self._any_composite_enabled():
                frames[0]["capabilities"] = {"assistant_composite_v1": True}
            if self._lane_updates_enabled(msg):
                frames[0].setdefault("capabilities", {}).update(work_lanes_v1=True, work_lane_updates_v1=True)
            asked = msg.get("capabilities")
            if self.spawnctl is not None and isinstance(asked, dict) and asked.get("seat_no_connectors_v1") is True:
                # Answered only when asked: an older daemon ignores `no_connectors`,
                # so the CLI sends such a start only after this answer.
                frames[0].setdefault("capabilities", {})["seat_no_connectors_v1"] = True
            if str(subscribe.get("mode") or "").lower() != "rpc" and "hosts.stats" not in exclude_event_types:
                frames.append(self.hosts_stats_frame())
            return frames

        # Bootstrap frames: `hello`, `snapshot`, then the daemon-owned fleet
        # projection. The stats frame is a complete replacement, not a delta.
        if self.hosts is not None:
            hosts = self.hosts.snapshot()
        else:
            hosts = {self.local_host: {"host": self.local_host, "online": True, "host_status": "online"}}
        sessions = self.sessions.list_open() if self.sessions else []
        working_states = self._working_states_snapshot(int(time.time() * 1000))
        snapshot_sessions = self._filter_sessions_for_client(
            sessions, include_subagents, opened_by_host_ids,
            self._assistant_composite_capable_for_message(msg),
            self._scoped_stream_for(websocket),
        )
        # `agent-orch list` consumes this snapshot (summary mode), so the role
        # provenance projection must ride the snapshot rows, not only the
        # list_sessions RPC. Enrich before the summary reduction so the compact
        # projection can carry it.
        if self.store is not None and snapshot_sessions:
            sources = await self.store.all_role_sources(advisory=True)
            snapshot_sessions = [
                {
                    **row,
                    "role_source": role_source_for(
                        row,
                        sources.get(
                            (str(row.get("host") or ""), str(row.get("session_name") or "")), {},
                        ).get("role_source"),
                    ),
                }
                for row in snapshot_sessions
            ]
        mobile_summary = self._uses_mobile_summary(websocket)
        if events_mode == "summary":
            snapshot_sessions = self._summary_snapshot_sessions(
                snapshot_sessions, mobile=mobile_summary,
            )
            if mobile_summary:
                snapshot_sessions = [public_session_usage(row) for row in snapshot_sessions]
                if websocket in self._client_status_log_v1:
                    snapshot_sessions = [_short_status_log(row) for row in snapshot_sessions]
        snapshot: dict[str, Any] = {
            "type": "snapshot",
            "events_mode": events_mode,
            "consent_host_id": self.local_host,
            # A client must not infer this from a version stamp: it needs an
            # explicit wire guarantee before it can safely close a same-name
            # target after a reconnect. Old daemons simply omit this field.
            # The same holds for the additive history and preview identities.
            "capabilities": {
                "close_expected_generation": True,
                "history_session_generation": True,
                # Only to a caller whose send may carry the field, typed or spoken.
                **({"expected_chat_v1": True} if (
                    getattr(self.store, "registered_chat", None) is not None
                    and self._operator_authenticated(websocket)
                    and not (msg.get("_auth_context") or {}).get("token_verified")
                ) else {}),
                **({} if mobile_summary else {"summary_source_event": True}),
                **({"error_alerts_v1": True,
                    **({"outbound_commit_v1": True} if self.error_alerts.finisher is not None else {})}
                   if self.error_alerts is not None
                   and self._operator_authenticated(websocket)
                   and not (msg.get("_auth_context") or {}).get("token_verified") else {}),
                **({"consent_enrollment_offer_v1": True, "consent_open_v1": True,
                    **({"secret_reveal_v2": True} if self.hooks.secret_view_enabled() else {})} if (
                    consent_ready and self._consent_expiry_task is not None and not self._consent_expiry_task.done()
                    and self._operator_authenticated(websocket)
                    and self._connection_trust[websocket].client_kind == "pentacle-mobile"
                    and not (msg.get("_auth_context") or {}).get("token_verified")
                    and websocket not in self._client_authenticated_streams
                ) else {}),
                **({"assistant_composite_v1": True} if self._any_composite_enabled() else {}),
                **({"operator_videos_v1": True} if self.chat_videos is not None
                   and self.chat_videos.operator.offered(msg, snapshot=True) else {}),
                **({"chat_videos_v1": True} if self.chat_videos is not None and self.chat_videos.takes_films else {}),
                **({operator_documents.ABILITY: True} if operator_documents.enabled()
                   and operator_documents.plain_operator(msg.get("_auth_context")) else {}),
                **({"work_lanes_v1": True} if self.work_lanes is not None else {}),
                **({"work_lane_updates_v1": True} if self._lane_updates_enabled(msg) else {}),
                **({"thread_labels_v1": True} if self._thread_labels_enabled(websocket) else {}),
            },
            "error_reporting_credential_id": (msg.get("_auth_context") or {}).get("credential_id") if self.error_alerts is not None and self._operator_authenticated(websocket) and not (msg.get("_auth_context") or {}).get("token_verified") else None,
            "sessions": snapshot_sessions,
            "notifications": (await self.notify.snapshot_notifications(
                summary=(events_mode == "summary"), auth=msg.get("_auth_context") or {},
            ) if self.notify else []) + (
                # Only a verified operator can receive a consent projection.
                await self._consent_notifications_for_msg(msg)
                if self.store and (websocket is None or self._operator_authenticated(websocket)) else []
            ),
            "updates": [],
            "hosts": hosts,
            "working_states": {
                stream_id: self._mobile_working_state(websocket, state) if mobile_summary else state
                for stream_id, state in working_states.items()
                if "working.state" not in exclude_event_types
                and self._stream_is_visible_to_client(
                    stream_id, include_subagents, opened_by_host_ids,
                    self._assistant_composite_capable_for_message(msg),
                    project_visibility=True,
                )
            },
        }
        # `_authenticate_operator_hello` above must bind this exact socket
        # before schedules enter its initial snapshot. Authless, token-auth,
        # satellite, and pre-hello connections receive no schedule surface.
        if (
            websocket is not None
            and self._operator_authenticated(websocket)
            and self.window_schedule is not None
        ):
            reader = self._lane_reader(websocket)
            snapshot["schedules"] = await self.window_schedule.schedule_inventory(reader)
            recurring_inventory = getattr(self.window_schedule, "recurring_inventory", None)
            if recurring_inventory is not None:
                snapshot["recurring"] = await recurring_inventory(reader)
        if "limits.update" not in exclude_event_types:
            snapshot["limits"] = self.limits.snapshot() if self.limits else [
                {"id": "claude", "label": "Claude", "pct": None, "resets_at_iso": None, "resets_text": None, "upstream_reported_at": None, "probed_at": None},
                {"id": "fable", "label": "Fable", "pct": None, "resets_at_iso": None, "resets_text": None, "upstream_reported_at": None, "probed_at": None},
                {"id": "codex", "label": "Codex", "pct": None, "resets_at_iso": None, "resets_text": None, "upstream_reported_at": None, "probed_at": None},
            ]
            snapshot["limits_health"] = (
                self.limits.health_snapshot()
                if self.limits and hasattr(self.limits, "health_snapshot")
                else None
            )
        hello: dict[str, Any] = {"type": "hello"}
        if self._any_composite_enabled():
            hello["capabilities"] = {"assistant_composite_v1": True}
        if self._lane_updates_enabled(msg):
            hello.setdefault("capabilities", {}).update(work_lanes_v1=True, work_lane_updates_v1=True)
        if self._work_lanes_capable_for_message(msg):
            # The hello bootstrap carries the same projection as the push frame;
            # on a busy advisory reader the next frame is sent even if unchanged.
            try: snapshot["work_lanes"] = await self._lanes_for_message(msg)
            except StoreReadBusy: self.work_lanes.force_emit()
        hello["hostedDashboardPolicy"] = hosted_dashboard_frame_policy()
        snapshot["hostedDashboardPolicy"] = hello["hostedDashboardPolicy"]
        if profile := await self.hooks.home_profile(self._home_admission(msg)):
            if self._connection_trust[websocket].client_kind == "pentacle-mobile":
                snapshot["home_profile"] = profile
            else:
                # The Web host needs only this workstation's dashboard list.
                snapshot["dashboard_visibility"] = {k: profile[k] for k in ("hidden_boards", "boards_revision") if k in profile}
        frames: list[dict[str, Any]] = [hello, snapshot]
        if "hosts.stats" not in exclude_event_types:
            frames.append(self.hosts_stats_frame())
        return frames

    def _working_states_snapshot(self, daemon_now_ms: int | None = None) -> dict[str, dict[str, Any]]:
        """Merge the local and remote tracker maps for the hello snapshot."""
        if daemon_now_ms is None:
            daemon_now_ms = int(time.time() * 1000)
        merged: dict[str, dict[str, Any]] = {}
        for tracker in self.working_state_trackers:
            snapshot = getattr(tracker, "snapshot", None)
            if not callable(snapshot):
                continue
            try:
                values = snapshot(daemon_now_ms)
            except TypeError:
                # Keep lightweight test doubles and older optional trackers
                # readable while the built-in tracker uses daemon-now renders.
                values = snapshot()
            if isinstance(values, dict):
                merged.update({
                    str(stream_id): dict(payload)
                    for stream_id, payload in values.items()
                    if isinstance(payload, dict)
                })
        for composite in self._enabled_composites():
            merged[composite.config.stream_id] = composite.working_payload(daemon_now_ms)
        return merged

    # Session registry verbs. Every one is a thin adapter: parse the envelope,
    # call `sessions.py`, name the reply. No business rules live in this file.

    async def _on_list_sessions(self, msg: dict[str, Any]) -> dict[str, Any]:
        # Wait out the boot adoption window so a restart never serves an empty
        # inventory (B10); a no-op the instant boot completes and forever after.
        await self.inventory_ready.wait()
        # Served from the in-memory inventory — O(open), never a store round
        # trip (design: this is UI polling, the hottest verb at 100k/12d).
        include_subagents, opened_by_host_ids, _excluded, _events_mode = self._subscription_for_message(msg)
        active = self._filter_sessions_for_client(
            self.sessions.list_open(), include_subagents, opened_by_host_ids,
            self._assistant_composite_capable_for_message(msg),
            self._scoped_stream_for(msg.get("_client_websocket")),
        )
        sources = await self.store.all_role_sources() if self.store is not None else {}
        active = [
            {
                **row,
                "role_source": role_source_for(
                    row, sources.get((str(row.get("host") or ""), str(row.get("session_name") or "")), {}).get("role_source"),
                ),
            }
            for row in active
        ]
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("dot_principal"):
            active = [self._dot_project_session(row) for row in active]
        reply: dict[str, Any] = {"type": "list_sessions.ok", "active": active}
        if self._work_lanes_capable_for_message(msg):
            try: reply["work_lanes"] = await self._lanes_for_message(msg)
            except StoreReadBusy: self.work_lanes.force_emit()
        return reply

    @staticmethod
    def _dot_project_session(session: dict[str, Any]) -> dict[str, Any]:
        """Project a session row to the Dot allowlist only. Content/transcript
        fields (last_text, draft, question, preview, pending_peer_messages, usage
        internals, agents, ...) are dropped: this is the server-side egress
        boundary for the external scoped principal."""
        return {k: v for k, v in session.items() if k in DOT_LIST_FIELDS}

    async def _on_thread_read(self, msg: dict[str, Any]) -> dict[str, Any]:
        auth = dict(msg.get("_auth_context") or {})
        if auth.get("token_verified"):
            auth["thread_token_hash"] = hashlib.sha256(str(msg.get("stream_token") or "").encode()).hexdigest()
        return await self.store.read_child_thread(msg, auth)

    async def _on_inspect_stream(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Return bounded, read-only data from the v2 durable sources.

        Reports follow v1 inspect precedence: an exact terminal row for the
        requested ``(stream_id, msg_id)`` wins; a missing exact row falls back
        to the newest terminal row for the stream.  v2 ``send`` replies are
        transient and are therefore exposed as an explicit marker rather than
        a falsy placeholder or a new parallel cache.
        """
        host, name = await self.sessions.resolve(msg)
        stream_id = f"{host}:{name}"
        await self._require_direct_native_access(stream_id, msg.get("_auth_context") or {})
        # An explicit inspect is an administrative, named lookup.  The hello
        # subscription narrows presentation streams (snapshot/list/events), but
        # must not rewrite a known live id to `unknown_session` here.
        msg_id = msg.get("msg_id")
        if msg_id is not None and (not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id < 0):
            raise VerbError("invalid_request", "msg_id must be a non-negative integer")
        report_id = msg.get("report_id")
        if report_id is not None and (not isinstance(report_id, str) or not report_id.strip()):
            raise VerbError("invalid_request", "report_id must be a non-empty string")
        raw_tail = msg.get("event_tail", INSPECT_DEFAULT_EVENT_TAIL)
        if raw_tail is None:
            raw_tail = INSPECT_DEFAULT_EVENT_TAIL
        if not isinstance(raw_tail, int) or isinstance(raw_tail, bool):
            raise VerbError("invalid_request", "event_tail must be a non-negative integer")
        event_tail = max(0, min(int(raw_tail), RECENT_LIMIT))
        session = self.sessions.get(stream_id) or await self.store.fetch_session(host, name)
        if session is None:
            raise VerbError("unknown_session", "Unknown session")
        recent_events = (
            await self.store.fetch_session_event_tail(stream_id, limit=event_tail)
            if event_tail else []
        )
        _inspect_composite = self._composite_for(stream_id)
        if _inspect_composite is not None:
            recent_events = await _inspect_composite.enrich_events(recent_events)
        recent_events = [_strip_unread_raw_copies(_strip_thread_origin_facts(event)) for event in recent_events]
        bootstrap_event = bool(recent_events) or bool(session.get("_bootstrap_event_seen"))
        if not bootstrap_event:
            bootstrap_event = bool(
                await self.store.fetch_session_event_tail(stream_id, limit=1)
            )
        session = with_bootstrap_state(session, event_seen=bootstrap_event)
        if self._composite_for(stream_id) is not None:
            session = {**session, "assistant_mirror": await self.store.assistant_mirror_state(stream_id),
                       "assistant_strict_publication": await self.store.strict_publication_state(stream_id)}
        if report_id is not None:
            existing_report = await self.store.get_report(report_id)
            if existing_report is not None and existing_report.get("from_stream_id") != stream_id:
                existing_report = None
        else:
            existing_report = await self.store.find_report(
                stream_id, msg_id, statuses=INSPECT_TERMINAL_STATUSES,
            )
            if msg_id is not None and existing_report is None:
                existing_report = await self.store.find_report(
                    stream_id, statuses=INSPECT_TERMINAL_STATUSES,
                )
        if isinstance(session, dict):
            stored = await self.store.fetch_role_source(host, name)
            session = {
                **session,
                "role_source": role_source_for(session, (stored or {}).get("role_source")),
            }
        close_audit = await self.store.latest_close_audit(stream_id)
        include_provenance = msg.get("include_usage_provenance") is True
        usage_provenance = None
        if include_provenance and hasattr(self.store, "usage_provenance_summary"):
            try:
                usage_provenance = await self.store.usage_provenance_summary(
                    stream_id, str(session.get("session_generation") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - inspect stays available
                log.warning("inspect usage provenance failed sid=%s: %s", stream_id, exc)
        return {
            "type": "inspect_stream.ok",
            "stream_id": stream_id,
            "session": session,
            "recent_events": recent_events,
            "send_frames": dict(SEND_FRAMES_NOT_IMPLEMENTED),
            "existing_report": public_report(existing_report),
            "close_audit": close_audit,
            "lane_ruling": (await self.lane_rulings.latest_for_target(stream_id)) if self.lane_rulings else None,
            "restore": (await self.authority_restore.status()) if (
                self.authority_restore and self.assistant_composite and
                stream_id == self.assistant_composite.config.direct_primary_stream_id) else None,
            "deferred_reap": await self.store.get_deferred_reap(stream_id),
            **({"usage_provenance": usage_provenance} if include_provenance else {}),
            **({"assistant_guidelines": await self.guidelines.inspect(stream_id)}
               if getattr(getattr(self, "guidelines", None), "enabled", False) else {}),
        }

    async def _authorize_seat_mutation(self, msg: dict[str, Any]) -> tuple[str, str]:
        """Resolve the target and apply the one seat-mutation authority rule."""
        host, name = await self.sessions.resolve(msg)
        auth = msg.get("_auth_context")
        if isinstance(auth, dict):
            target = await self.store.fetch_session(host, name)
            code = await self.sessions.may_mutate_seat(
                auth, {**target, "stream_id": f"{host}:{name}"} if target else None)
            if code:
                raise VerbError(code, "only the seat itself, its parent, the front desk or the operator may change it")
        return host, name

    async def _on_rename(self, msg: dict[str, Any]) -> dict[str, Any]:
        host, name = await self._authorize_seat_mutation(msg)
        title = str(msg.get("display_name") or "")
        source = str(msg.get("source") or "agent").strip() or "agent"
        words = sum(any(map(str.isalnum, word)) for word in title.split())
        # The phone sends no source and an agent can claim any, so only the signed-in caller proves the operator.
        if words > TITLE_WORDS_MAX and (msg.get("_auth_context") or {}).get("operator_authenticated") is not True:
            raise VerbError("title_too_long", f"This title has {words} words. Use two or three, at most {TITLE_WORDS_MAX}. "
                                              "The old title stays.")
        session = await self.sessions.rename(host, name, title, source)
        stream_id = f"{host}:{name}"
        # The follow is bound to the generation and title this rename committed.
        await self._follow_thread_title(stream_id, explicit=True, session=session)
        response = {"type": "rename.ok", "session": session}
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        ledger = getattr(self, "thread_ledger", None)
        if (ledger is not None and ledger.available and auth.get("token_verified") is True
                and auth.get("stream_id") == stream_id and auth.get("session_generation")
                and not auth.get("dot_principal") and not auth.get("scoped_principal")):
            # Only a verified current Plus lead titling itself learns how to file its thread.
            generation = auth["session_generation"]
            hint = await self.store.read_feature(
                lambda conn: self.store.registered_chat.filing_hint(conn, ledger, stream_id, generation))
            if hint:
                response["thread"] = hint
        return response

    async def _follow_thread_title(self, stream_id: str, explicit: bool = False, *,
                                   session: dict[str, Any] | None = None) -> None:
        ledger = getattr(self, "thread_ledger", None)
        if ledger is not None:
            chosen = (session.get("session_generation"), str(session.get("title") or "")) if explicit else None
            await self.store.registered_chat.follow(ledger, stream_id, chosen=chosen)

    async def _on_set_visibility(self, msg: dict[str, Any]) -> dict[str, Any]:
        host, name = await self._authorize_seat_mutation(msg)
        requested = str(msg.get("visibility") or "").strip()
        session = await self.sessions.set_visibility(host, name, requested)
        return {"type": "set_visibility.ok", "session": session}

    async def _on_status_card(self, msg: dict[str, Any]) -> dict[str, Any]:
        host, name = await self._authorize_seat_mutation(msg)
        fields = {k: msg[k] for k in ("goal", "plan", "step_done", "update", "handoff_planned", "eta") if k in msg}
        session = await self.sessions.set_status_card(host, name, fields)
        return {"type": "status_card.ok", "session": session}

    async def _on_qa_issue(self, msg):
        return await qa_dispatch.issue(self.store, msg)

    async def _on_model_routing(self, msg: dict[str, Any]) -> dict[str, Any]:
        return await self.store.model_routing.settings(msg, self.operator_credential_registry)

    async def _on_spawn(self, msg: dict[str, Any]) -> dict[str, Any]:
        identity = f"{msg.get('host') or self.local_host}:{msg.get('session_name') or ''}"
        if is_direct_stream(identity) and not msg.get("_thread_direct_spawn"):
            raise VerbError("thread_direct_unauthorized", "Use the direct thread start operation")
        if (msg.get("handoff") or msg.get("resume_session_id")) and any(is_direct_stream(stream) for stream in (
                (msg.get("_auth_context") or {}).get("stream_id"), msg.get("handoff_from_stream_id"),
                msg.get("parent_stream_id"))):
            raise VerbError("thread_direct_unauthorized", "Use direct thread recovery to replace its lead")
        from provider_accounts import AccountError, reject_overrides
        try:
            reject_overrides(msg, allow_account=True)
            runtime = getattr(self, "account_runtime", None)
            if "account" in msg and not (msg.get("_auth_context") or {}).get("retired_handoff_owner"):
                if runtime is None: raise AccountError("account_feature_off")
                await runtime.authorize_choice(msg)
        except AccountError as exc: raise VerbError(str(exc), str(exc), **exc.context) from None
        await self._authorize_spawn_parent(msg)
        if "wip_override" in msg:
            from spawnctl import new_work_commission
            msg = msg.copy()
            reason, auth = msg.pop("wip_override"), msg.get("_auth_context") or {}
            key = msg.get("idempotency_key")
            if (not isinstance(reason, str) or not lifecycle_authority.scrub(reason, lifecycle_authority.MAX_REASON)
                    or len(reason) > lifecycle_authority.MAX_REASON
                    or not isinstance(key, str) or not key.strip() or key != key.strip()
                    or msg.get("role") != "lead" or msg.get("provision_only")):
                raise VerbError("wip_override_invalid", "Supply one keyed lead spawn and a nonblank reason up to 1024 characters.")
            desk = await self.store.lifecycle_authority_effective()
            actor = (auth.get("stream_id"), auth.get("session_generation"))
            if not (new_work_commission(msg, resume=msg.get("resume_session_id") is not None)
                    and all(actor) and desk["source"] == "binding"
                    and actor == (desk["holder_stream_id"], desk["holder_generation"])):
                raise VerbError("wip_override_denied", "Only the current front desk can override the cap.")
            msg["_auth_context"] = {**auth, "wip_decision": (*actor, reason, msg.get("request_id"))}
        # Hold a spawn until boot reconciliation has settled the reservation
        # table (QA #18). Only spawn waits; the gate is open outside the boot
        # window, so this is a no-op for every steady-state spawn.
        await self.spawn_ready.wait()
        if self.lane_rulings is not None and not msg.get("provision_only"):
            try:
                pending = await self.lane_rulings.request_spawn(msg)
            except ValueError as exc:
                raise VerbError(str(exc), str(exc)) from exc
            if pending is not None:
                return pending
        return await self.spawnctl.spawn(msg, self.local_host)

    async def _authorize_spawn_parent(self, msg: dict[str, Any]) -> None:
        """A supplied parent, in any launch mode, must be one the caller may act
        for. Only ordinary child creation defaults a missing parent to the
        verified caller; `top_level`, `handoff`, resume and in-process service
        launches (the scheduler) keep their own lineage rules."""
        auth = msg.get("_auth_context")
        if not isinstance(auth, dict) or auth.get("service_authenticated"):
            return
        parent = str(msg.get("parent_stream_id") or "").strip()
        if not parent:
            if (auth.get("token_verified") and auth.get("stream_id") and msg.get("top_level") is not True
                    and not msg.get("handoff") and msg.get("resume_session_id") is None):
                msg["parent_stream_id"] = str(auth["stream_id"])
            return
        host, name = self.sessions.split(parent)
        row = await self.store.fetch_session(host, name)
        if row is None or row.get("status") != "open":
            return  # SpawnCtl refuses a missing or closed parent as spawn_parent_closed.
        code = await self.sessions.may_mutate_seat(auth, {**row, "stream_id": parent})
        if code:
            raise VerbError(code, "spawn may name only a parent the caller may act for")

    async def _on_await_spawn(self, msg: dict[str, Any]) -> dict[str, Any]:
        # A client reconnecting after a restart must read outcomes only after
        # boot reconciliation has settled interrupted spawns; before that, a
        # retained `indeterminate` is a stale pre-adoption snapshot.
        await self.spawn_ready.wait()
        if self.lane_rulings is not None:
            ruling = await self.lane_rulings.await_spawn(msg)
            if ruling is not None:
                return ruling
        return await self.spawnctl.await_spawn(msg)

    async def _on_spawn_cancel(self, msg: dict[str, Any]) -> dict[str, Any]:
        return await self.spawnctl.spawn_cancel(msg, self.local_host)

    async def _on_spawn_status(self, msg: dict[str, Any]) -> dict[str, Any]:
        return await self.spawnctl.spawn_status(msg, self.local_host)

    async def _on_spawn_freeze(self, msg: dict[str, Any]) -> dict[str, Any]:
        host = str(msg.get("host") or self.local_host).strip()
        runtime=getattr(self,"account_runtime",None)
        from provider_cli_maintenance import FIELDS,freeze,legacy
        if "delegation" in msg and not FIELDS <= msg.keys():
            raise VerbError("maintenance_delegation_invalid", "maintenance fields required", reason="maintenance_fields")
        if FIELDS & msg.keys():
            if runtime is None:raise VerbError("provider_cli_maintenance_unavailable","account runtime required")
            from provider_accounts import AccountError
            try:return await freeze(runtime,msg,host)
            except AccountError as exc:raise VerbError(str(exc),str(exc),**exc.context) from None
        if runtime is not None:
            from provider_accounts import AccountError
            try:return await legacy(runtime,host,reason=str(msg.get("reason") or ""),ttl=float(msg.get("ttl_s") or 900))
            except AccountError as exc:raise VerbError(str(exc),str(exc),**exc.context) from None
        return await self.spawnctl.set_spawn_freeze(
            host, reason=str(msg.get("reason") or ""),
            ttl_s=float(msg.get("ttl_s") or 900.0),
        )

    async def _on_spawn_unfreeze(self, msg: dict[str, Any]) -> dict[str, Any]:
        host = str(msg.get("host") or self.local_host).strip()
        if "delegation" in msg and not msg.get("maintenance_id"):
            raise VerbError("maintenance_delegation_invalid", "maintenance id required", reason="maintenance_id")
        runtime=getattr(self,"account_runtime",None)
        if runtime is not None:
            from provider_cli_maintenance import slot,unfreeze,legacy
            from provider_accounts import AccountError
            try:
                present=await runtime.run(lambda a:slot(a,host)) is not None
                scoped=any(k in msg for k in ("maintenance_id","expected_maintenance_digest")) or present
                if not scoped and "expected_hold_digest" in msg:
                    # A plain hold has no input slot: compare its digest and clear only that hold.
                    receipt=await legacy(runtime,host,clear=True,expected_hold_digest=msg.get("expected_hold_digest"))
                else:
                    receipt=await unfreeze(runtime,msg,host) if scoped else await legacy(runtime,host,clear=True)
            except AccountError as exc:raise VerbError(str(exc),str(exc),**exc.context) from None
        else:
            if any(k in msg for k in ("maintenance_id","expected_maintenance_digest","expected_hold_digest","recover_expired_maintenance")):
                raise VerbError("provider_cli_maintenance_unavailable","account runtime required")
            receipt = await self.spawnctl.clear_spawn_freeze(host)
        await self.hooks.on_spawn_unfrozen()
        return receipt

    async def _on_reparent(self, msg: dict[str, Any]) -> dict[str, Any]:
        host, name = await self.sessions.resolve(msg)
        new_parent = str(msg.get("new_parent_stream_id") or "").strip()
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        raw_expected_generation = msg.get("expected_generation")
        if raw_expected_generation is not None and (
                not isinstance(raw_expected_generation, str) or not raw_expected_generation.strip()):
            raise VerbError("expected_generation_invalid", "expected_generation must be a non-empty string")
        manager = await self.sessions.assistant.manager_holds(auth)
        if not manager:
            try:
                return await self.sessions.reparent(host, name, new_parent, auth_context=auth,
                                                    expected_generation=raw_expected_generation)
            except VerbError as exc:
                if exc.code != "reparent_unauthorized":
                    raise
                row = await self.store.fetch_session(host, name)
                await self._manager_audit(
                    "reparent", msg, auth, f"{host}:{name}",
                    str((row or {}).get("session_generation") or "") or None,
                    result="refused", refusal_code=exc.code, actor_kind="seat")
                raise
        sid = f"{host}:{name}"
        policy = self.sessions.assistant
        # Authority (outermost), then the worker's lifecycle lock: the grant is
        # re-verified and cannot change until the effect is written. Once both
        # are held, admission, effect and outcome audit finish together; a
        # cancelled caller sees its cancellation only after the outcome row.
        async with policy.authority_lock, self.sessions._lifecycle_lock(host, name):
            return await _finish_despite_cancel(
                self._manager_reparent_locked(msg, auth, host, name, new_parent))

    async def _manager_reparent_locked(self, msg: dict[str, Any], auth: dict[str, Any],
                                       host: str, name: str, new_parent: str) -> dict[str, Any]:
        sid = f"{host}:{name}"
        policy = self.sessions.assistant
        target = await self.store.fetch_session(host, name)
        generation = str((target or {}).get("session_generation") or "") or None
        code = policy.manager_request_code(msg)
        if code is None and not await policy.manager_holds(auth):
            code = "authority_holder_required"
        expected_generation = str(msg.get("expected_generation") or "").strip()
        if code is None and not expected_generation:
            code = "lifecycle_generation_required"
        if code is None and generation != expected_generation:
            code = "lifecycle_generation_mismatch"
        if code is not None:
            await self._manager_audit("reparent", msg, auth, sid, generation, result="refused", refusal_code=code)
            raise VerbError(code, f"manager reparent refused: {code}")
        await self._manager_audit("reparent", msg, auth, sid, generation, result="admitted")
        try:
            reply = await self.sessions.reparent(
                host, name, new_parent, auth_context=auth, manager_authorized=True,
                expected_generation=expected_generation)
        except VerbError as exc:
            await self._manager_audit("reparent", msg, auth, sid, generation, result="refused", refusal_code=exc.code)
            raise
        await self._manager_audit("reparent", msg, auth, sid, generation, result="applied")
        return reply

    async def _on_role_set(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Set a role on a live seat, then deliver its baseline into the pane
        through the existing tell path. The nexus authority gate lives in
        `sessions.set_role`; delivery is best-effort post-set and reports
        `role_baseline: null` when no baseline content was supplied."""
        host, name = await self.sessions.resolve(msg)
        role = str(msg.get("role") or "").strip()
        session = await self.sessions.set_role(
            host, name, role, auth_context=msg.get("_auth_context"),
        )
        stored = await self.store.fetch_role_source(host, name)
        session = {
            **session,
            "role_source": role_source_for(session, (stored or {}).get("role_source")),
        }
        baseline = await self._deliver_role_baseline(host, name, role, msg)
        return {"type": "role.set.ok", "session": session, "role_baseline": baseline}

    async def _on_role_get(self, msg: dict[str, Any]) -> dict[str, Any]:
        host, name = await self.sessions.resolve(msg)
        stream_id = f"{host}:{name}"
        session = (
            self.sessions.get(stream_id) if self.sessions is not None else None
        ) or await self.store.fetch_session(host, name)
        if session is None:
            raise VerbError("unknown_session", f"{stream_id} is not a known session")
        stored = await self.store.fetch_role_source(host, name)
        return {
            "type": "role.get.ok",
            "stream_id": stream_id,
            "role": session.get("role"),
            "role_source": role_source_for(session, (stored or {}).get("role_source")),
            "role_actor": (stored or {}).get("actor"),
            "role_changed_at": (stored or {}).get("changed_at"),
        }

    async def _deliver_role_baseline(
        self, host: str, name: str, role: str, msg: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Paste the frontmatter-stripped baseline the caller supplied into the
        seat's pane, stamped `[role baseline: <role>]`, via `comms.tell`. Both
        provider normalizers reserve this closed first line as SYSTEM. Absent
        content (missing baseline file → the CLI passes null) delivers nothing."""
        content = msg.get("baseline_content")
        if content is None or not str(content).strip() or self.comms is None:
            return None
        stamp = f"[role baseline: {role}]"
        tell_reply = await self.comms.tell({
            "to_stream_id": f"{host}:{name}",
            "text": f"{stamp}\n{content}",
            "from_stream_id": str(msg.get("from_stream_id") or "").strip() or "daemon:role",
            "sanitize": True,
            "_notice_source": {"detail": "role_baseline", "role": role},
        })
        return {
            "stamp": stamp,
            "delivery_status": tell_reply.get("delivery_status"),
            "submission_confirmed": tell_reply.get("submission_confirmed"),
            "tell_id": tell_reply.get("tell_id"),
        }

    def _front_desk_composite(self) -> Any:
        """The primary composite when its direct binding names the FD."""
        composite = self.sessions.assistant.front_desk
        if composite is None or not self.sessions.assistant.front_desk_mode or not composite.enabled:
            return None
        return composite

    async def _on_tell(self, msg: dict[str, Any]) -> dict[str, Any]:
        if "advisor_rule_message_id" in msg:
            return await self.comms.tell_advisor_rule(
                msg, composite=self._front_desk_composite(), lane_rulings=self.lane_rulings)
        msg = note_recipient(self.sessions, msg)
        if _is_primary_alias(msg.get("to_stream_id")):
            return await self._alias_tell(msg)
        host, name = await self.sessions.resolve(msg)
        target_stream_id = f"{host}:{name}"
        if is_direct_stream(target_stream_id):
            raise VerbError("thread_direct_unauthorized", "Use the direct thread input operation")
        composite = self._composite_for(target_stream_id)
        if composite is not None:
            return await self._composite_tell(composite, target_stream_id, msg)
        front_desk = self._front_desk_composite()
        if front_desk is not None and target_stream_id in await self.store.front_desk_aliases():
            # The current or a proved former FD seat id is a logical FD address:
            # canonicalize before physical routing, even if the old seat is open.
            return await self._composite_tell(front_desk, front_desk.config.stream_id,
                                              {**msg, "_fd_requested_to": target_stream_id})
        # Suppression is applied by Comms.tell, after its route/body/Codex guards
        # and under the tell_id idempotency ledger.
        return await self.comms.tell({**msg, _INGRESS_ROUTE: True})

    async def _composite_tell(
        self, composite: Any, composite_stream_id: str, msg: dict[str, Any],
    ) -> dict[str, Any]:
        """Route `tell <name>:assistant` to the composite's current bound pane.

        Only operator credentials and agent stream tokens may tell a composite;
        scoped/Dot clients are refused.  The binding is resolved at send time and
        the generation checked, so a rebind is picked up and a stale generation
        refused.  If there is no live binding the tell is durably queued and
        flushed, in order, when the composite is next bound.
        """
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("dot_principal") or auth.get("scoped_principal"):
            raise VerbError(DOT_SCOPE_DENIED_CODE, "a scoped client may not tell the assistant composite")
        if not (auth.get("operator_authenticated") is True
                or auth.get("service_authenticated") is True
                or auth.get("token_verified") is True):
            raise VerbError("assistant_tell_unauthorized",
                            "assistant composite tell requires operator or agent stream authority")
        body = msg.get("text") if "text" in msg else msg.get("message")
        body = "" if body is None else str(body)
        if not body.strip():
            raise VerbError("bad_request", "message is required")
        tell_id = str(msg.get("tell_id") or msg.get("request_id") or uuid.uuid4().hex)
        from_stream_id = str(
            msg.get("from_stream_id") or auth.get("stream_id") or auth.get("operator_principal") or ""
        )
        delivered = await self._deliver_composite_tell(
            composite, composite_stream_id, from_stream_id, body, tell_id, str(msg.get("request_id") or ""),
            service_ingress_body=msg.get("_wmi_brief_ingress_body"),
            requested_to=str(msg.get("_fd_requested_to") or msg.get("to_stream_id") or composite_stream_id),
            auth=auth, ingress=True,
        )
        if delivered is not None:
            return delivered
        # No live binding: queue until the composite is next bound.
        await self.store.enqueue_composite_tell(
            name=composite.config.name, tell_id=tell_id, from_stream_id=from_stream_id,
            body=body, request_id=str(msg.get("request_id") or ""),
            service_ingress_body=msg.get("_wmi_brief_ingress_body"),
            verified_from_stream_id=str(auth.get("stream_id") or "") or None if auth.get("token_verified") is True else None,
            verified_generation=str(auth.get("session_generation") or "") or None if auth.get("token_verified") is True else None,
        )
        return {
            "type": "tell.ok", "to_stream_id": composite_stream_id, "tell_id": tell_id,
            "delivery_status": "queued_unbound", "queued": True, "submission_confirmed": False,
        }

    async def _deliver_composite_tell(
        self, composite: Any, composite_stream_id: str, from_stream_id: str,
        body: str, tell_id: str, request_id: str,
        *, service_ingress_body: str | None = None, requested_to: str | None = None,
        auth: dict[str, Any] | None = None, ingress: bool = False,
    ) -> dict[str, Any] | None:
        """Deliver one composite tell to the current bound pane.

        Returns the `tell.ok` reply, or None when the composite is unbound (caller
        queues).  Raises `assistant_direct_generation_conflict` when the bound
        seat's live generation no longer matches the binding.
        """
        binding = await composite.binding()
        target = str(binding.get("stream_id") or "").strip()
        generation = str(binding.get("generation") or "").strip()
        if not target:
            return None
        host, _, name = target.partition(":")
        seat = await self.store.fetch_session(host, name)
        if (seat is None or seat.get("status") != "open"
                or seat.get("presumed_dead_at") or seat.get("closed_at")):
            # The bound pane is gone or preserved-dead (a protected seat the
            # reconciler keeps at status='open' with presumed_dead_at while a
            # recovery owner respawns it): treat as unbound and queue until the
            # binding is rebound to the live successor.
            return None
        if generation and seat.get("session_generation") != generation:
            # The pane was replaced without a rebind: refuse the stale generation.
            raise VerbError("assistant_direct_generation_conflict",
                            "assistant binding generation is stale")
        logical = None
        if composite is self._front_desk_composite():
            # FD tell identity is the logical destination, not this seat, so a
            # retry after a rebind replays the committed outcome.
            verified = str((auth or {}).get("stream_id") or "") if (auth or {}).get("token_verified") else ""
            logical = {"name": composite.config.name, "requested": requested_to or composite_stream_id,
                       "binding_revision": binding.get("revision"), "sender": verified or from_stream_id,
                       "stream_id": target, "generation": generation,
                       "aliases": await self.store.front_desk_aliases()}
        if ingress and getattr(self, "account_runtime", None) is not None:
            # Only the fresh external route, never a queue flush or notice.
            self.account_runtime.arm_ingress("tell", target)
        reply = await self.comms.tell({
            "type": "tell", "to_stream_id": target, "host": host, "session_name": name,
            "from_stream_id": from_stream_id or composite_stream_id, "message": body,
            "tell_id": tell_id, "request_id": request_id,
            "_auth_context": {key: (auth or {})[key] for key in (
                "token_verified", "stream_id", "session_generation",
                "operator_authenticated", "operator_principal", "service_authenticated", "service_actor",
            ) if key in (auth or {})},
            **({"_logical_front_desk": logical} if logical else {}),
            # Only authenticated service dispatch or its durable queue entry
            # supplies the sanitized original. Never infer trust from a header.
            "_wmi_brief_ingress_body": service_ingress_body,
            "_service_ingress_actor": from_stream_id if service_ingress_body is not None else None,
            # Addressed composite delivery bypasses the routine backend-ingress
            # filter (it is an explicit tell to the bound pane, not incidental peer
            # chatter persisted without a paste).
            "_assistant_composite_backend_dispatch": True,
        })
        delivered = {
            "type": "tell.ok", "to_stream_id": composite_stream_id, "tell_id": tell_id,
            "delivery_status": reply.get("delivery_status"),
            "submission_confirmed": reply.get("submission_confirmed"),
        }
        if reply.get("front_desk_hold_id"):
            delivered["front_desk_hold_id"] = reply["front_desk_hold_id"]
        # Preserve the committed-but-not-yet-proven acknowledgement for callers
        # which must not resend an already committed brief.
        for key in ("action_committed", "action_status", "confirmation_status", "confirmation_pending",
                    "do_not_resubmit", "duplicate"):
            if key in reply:
                delivered[key] = reply[key]
        return delivered

    async def _flush_composite_tells(self, composite: Any) -> int:
        """Deliver this composite's queued tells, in order, to the new binding.

        Called after a (re)bind.  Stops at the first still-unbound or stale-
        generation delivery, leaving the remainder queued in order.
        """
        delivered = 0
        for row in await self.store.claim_composite_tells(name=composite.config.name):
            if row['from_stream_id'] == 'daemon:guidelines' and row['body'] == 'guidelines:refresh':
                guidelines = getattr(self, 'guidelines', None)
                if guidelines is not None and guidelines.enabled:
                    await guidelines.front_desk()
                await self.store.delete_composite_tell(seq=row['seq'])
                delivered += 1
                continue
            try:
                result = await self._deliver_composite_tell(
                    composite, composite.config.stream_id, row["from_stream_id"],
                    row["body"], row["tell_id"], row.get("request_id") or "",
                    service_ingress_body=row.get("service_ingress_body"),
                    auth={"token_verified": True, "stream_id": row["verified_from_stream_id"],
                          "session_generation": row["verified_generation"]}
                    if row.get("verified_from_stream_id") and row.get("verified_generation") else None,
                )
            except VerbError:
                break
            if result is None:
                break
            if not (self._composite_tell_committed(result)
                    or await self._composite_tell_durably_held(result)):
                # Delivery is not yet committed (e.g. pasted_unsubmitted: the
                # paste sits in an active draft and the target has not received
                # it as input).  Keep the row queued and stop in order — a later
                # rebind/recovery flush retries; a same-tell_id replay is a no-op
                # so retrying never duplicates.
                break
            await self.store.delete_composite_tell(seq=row["seq"])
            delivered += 1
        return delivered

    async def _composite_tell_durably_held(self, reply: dict[str, Any]) -> bool:
        """Whether the front-desk digest durably holds this tell for the bound seat.

        A peer tell to the front desk is delivered into the digest hold (no paste),
        the same as while bound. Only a hold whose notice row survives a restart
        counts; a drop or any reply without that row stays queued. A replay of the
        same tell_id recovers the same hold, so this never double-delivers.
        """
        hold_id = str(reply.get("front_desk_hold_id") or "")
        if reply.get("delivery_status") != "persisted" or not hold_id:
            return False
        row = await self.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (hold_id,)).fetchone())
        return row is not None

    @staticmethod
    def _composite_tell_committed(reply: dict[str, Any]) -> bool:
        """Whether a composite-tell delivery is committed enough to dequeue.

        True for a confirmed submission and for the non-fatal do-not-resubmit
        states (``committed_pending_proof`` and the legacy proof-pending
        aliases): those are durably committed and a resubmit would duplicate.
        False for ``pasted_unsubmitted`` and any not-landed/failure status, which
        are safe (and necessary) to retry.
        """
        if reply.get("submission_confirmed"):
            return True
        status = str(reply.get("delivery_status") or "")
        return status == "delivered" or status in COMMITTED_PENDING_PROOF_STATUSES

    def _alias_admission(self, msg: dict[str, Any], *, verb: str) -> tuple[Any, dict[str, Any]]:
        """Admit an assistant-alias peer tell/send and derive its peer context.

        Alias spelling grants no authority: only a verified seat token whose
        claimed sender matches (or, for tell, an already-allowlisted service)
        may use it. Operator-elevation flags are cleared so a dual
        operator+peer seat is admitted and digested as a peer.
        """
        if any(key in msg for key in _ASSISTANT_ALIAS_TARGET_MEMBERS):
            raise VerbError("bad_request", "the assistant alias takes no other target member")
        if "inbox" in msg and (
            not isinstance(msg.get("inbox"), dict) or msg["inbox"].get("to") != msg.get("to_stream_id")
        ):
            raise VerbError("bad_request", "inbox.to must match the assistant alias target")
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("dot_principal") or (verb == "tell" and auth.get("scoped_principal")):
            raise VerbError(DOT_SCOPE_DENIED_CODE, "a scoped client may not use the assistant alias")
        if auth.get("scoped_principal"):
            raise VerbError(SCOPE_DENIED_CODE, "scoped client may send only to its own stream")
        unauthorized = VerbError(f"assistant_{verb}_unauthorized",
                                 f"assistant alias {verb} requires a verified agent stream token")
        verified = str(auth.get("stream_id") or "").strip() if auth.get("token_verified") is True else ""
        claim = str(msg.get("from_stream_id") or "").strip()
        if verified:
            # The sender claim is required, not inferred: an absent or blank
            # claim never inherits the token's seat for alias addressing.
            if claim != verified:
                raise unauthorized
        elif not (verb == "tell" and auth.get("service_authenticated") is True):
            raise unauthorized
        peer = {**auth, "operator_authenticated": False, "operator_principal": "",
                "operator_trusted": False, "credential_id": ""}
        peer.pop("operator_authority_source", None)
        composite = self._composites().get(ASSISTANT_ALIAS)
        if composite is None or not composite.enabled:
            raise VerbError("assistant_composite_unavailable", "assistant composite not configured")
        return composite, peer

    async def _alias_tell(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Peer alias tell: the existing composite tell, as a peer."""
        composite, peer = self._alias_admission(msg, verb="tell")
        composite_stream_id = composite.config.stream_id
        return await self._composite_tell(
            composite, composite_stream_id,
            {**msg, "to_stream_id": composite_stream_id, "_auth_context": peer},
        )

    async def _alias_send(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Peer alias send: one ordinary physical send to the sampled binding.

        The binding is sampled once for this attempt; there is no at-effect
        fence, alias receipt, queue or retry. Ordinary Comms.send admission,
        idempotency, digest and receipts then apply to the physical target.
        """
        composite, peer = self._alias_admission(msg, verb="send")
        binding = await composite.binding()
        target = str(binding.get("stream_id") or "").strip()
        generation = str(binding.get("generation") or "").strip()
        host, separator, name = target.partition(":")
        seat = await self.store.fetch_session(host, name) if separator else None
        if (seat is None or seat.get("status") != "open"
                or seat.get("presumed_dead_at") or seat.get("closed_at")):
            raise VerbError("assistant_alias_unbound",
                            "no open bound assistant seat; nothing was accepted")
        if generation and seat.get("session_generation") != generation:
            raise VerbError("assistant_direct_generation_conflict",
                            "assistant binding generation is stale")
        # A transient physical-target copy: never the caller's object, and no
        # private marker survives (only the server-derived peer context).
        physical = {key: value for key, value in msg.items() if not str(key).startswith("_")}
        physical.update(to_stream_id=target, host=host, session_name=name, _auth_context=peer,
                        _assistant_alias_binding={"name": composite.env_config.name,
                            "env_binding": composite._env_binding(), "stream_id": target,
                            "generation": generation, "revision": binding.get("revision")})
        if isinstance(msg.get("inbox"), dict):
            physical["inbox"] = {**msg["inbox"], "to": target}
        return await self._on_send(physical)

    async def _on_compact(self, msg: dict[str, Any]) -> dict[str, Any]:
        """A seat chooses when to submit its own ordinary compact command."""
        from ledger import CONTEXT_COMPACT_COMMAND

        auth = msg.get("_auth_context") or {}
        caller = str(auth.get("stream_id") or "")
        if auth.get("token_verified") is not True or not caller:
            raise VerbError("compact_self_only", "compact requires the calling seat's token")
        host, name = self.sessions.split(caller)
        # Authorization boundary: a wire target must never select another seat.
        for key, expected in (("stream_id", caller), ("to_stream_id", caller),
                              ("host", host), ("session_name", name)):
            if key in msg and msg[key] != expected:
                raise VerbError("compact_self_only", "compact acts only on the calling seat")
        request_id = str(msg.get("request_id") or "").strip()
        if not request_id:
            raise VerbError("bad_request", "request_id is required")
        row = await self.store.fetch_session(host, name) or {}
        send_request_id = f"compact:{request_id}"
        result = await self.comms.send({
            "stream_id": caller,
            "request_id": send_request_id,
            "text": CONTEXT_COMPACT_COMMAND if row.get("provider") == "claude" else "/compact",
            "_self_compact_stream_id": caller,
            "_direct_input_origin": {"producer": "compact", "actor_stream_id": caller,
                                     "actor_generation": auth.get("session_generation")},
            # Preserve the trusted actor in receipts, without a peer-message
            # sender field that would wrap the slash command in an envelope.
            "_auth_context": auth,
        })
        return {**result, "type": "compact.error" if result.get("delivery") == "not_landed" else "compact.ok",
                "request_id": request_id, "send_request_id": send_request_id}

    async def _on_send(self, msg: dict[str, Any], *,
                       admit_operator: Callable[[], Callable[[], str | None] | None] | None = None) -> dict[str, Any]:
        from provider_accounts import AccountError, reject_overrides
        try: reject_overrides(msg)
        except AccountError as exc: raise VerbError(str(exc), str(exc), **exc.context) from None
        from thread_chat import expected_chat as read_expected_chat
        expected_chat = read_expected_chat(msg)
        msg = note_recipient(self.sessions, msg)
        msg, desk_label, desk_map_ok = desk_stamp.stamp_with_label(msg)
        desk_dispatch = desk_label is not None
        # Desk credentials are identified by the map. Before rollout, verify
        # PENTACLE_DESK_STAMP_CONFIG is set and loads. Unset keeps legacy admission
        # because the credential registry has no desk flag.
        operator_admission = None
        if admit_operator is not None and desk_map_ok and not desk_dispatch:
            operator_admission = admit_operator()
        if _is_primary_alias(msg.get("to_stream_id")):
            return await self._alias_send(msg)
        host, name = await self.sessions.resolve(msg)
        stream_id = f"{host}:{name}"
        if is_direct_stream(stream_id):
            raise VerbError("thread_direct_unauthorized", "Use the direct thread input operation")
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        composite = self._composite_for(stream_id)
        if self.chat_videos and self.chat_videos.operator.video(msg.get("attachments")):
            if (desk_dispatch or msg.get("meta") or msg.get("sanitize") or not msg.get("request_id")
                    or msg.get("from_stream_id") or msg.get("actor_stream_id") or msg.get("urgent")
                    or not isinstance(msg.get("message", msg.get("text", "")), str)
                    or not str(msg.get("msg_id" if composite else "optimistic_id") or "").strip()
                    or not self.chat_videos.sends_to(stream_id)
                    or composite is not None and (not composite.config.direct_primary or composite is not self.assistant_composite)):
                raise VerbError("chat_video_other_chat", "A video cannot be sent to this chat.")
            sender = self.chat_videos.operator.sender(auth, auth.get("video_socket"))
            items = await self.chat_videos.operator.resolve(msg["attachments"], sender)
            target = (await composite.binding()).get("stream_id") if composite else stream_id
            checked = await self.chat_videos.operator.require_receiver(target or "")
            msg = dict(msg, attachments=items, _video_sender=replace(sender, receiver_target=checked))
        if composite is not None:
            if expected_chat is not None:
                raise VerbError("thread_chat_stale", "The assistant is no thread's Chat", phase="not_started")
            if auth.get("dot_principal"):
                # Attributed external handoff to the CURRENT assistant binding, not an
                # operator grant; bypasses the operator-only composite intake.
                # `stream_id` is the stable composite id (e.g. home:assistant),
                # the only target identity Dot's ack is allowed to echo.
                return await self._dot_send_to_assistant(msg, auth, composite_stream_id=stream_id)
            if auth.get("scoped_principal"):
                # A scoped client (Cosmo) may send only into its own scope stream,
                # with attachments it owns; its request id is recorded for receipts.
                if auth.get("scope_stream") != stream_id:
                    raise VerbError(SCOPE_DENIED_CODE, "scoped client may send only to its own stream")
                cred = str(auth.get("credential_id") or "")
                request_id = str(msg.get("request_id") or "")
                try:
                    attachments = await self._validate_assistant_input_attachments(
                        msg.get("attachments"), owner_credential_id=cred,
                    )
                    accepted = await composite.accept_input(
                        {**msg, "attachments": attachments}, operator_principal=f"scoped:{cred}",
                        scoped_credential_id=cred,
                    )
                except ValueError as exc:
                    raise VerbError(str(exc), str(exc)) from exc
                return {
                    "type": "send.result", "host": host, "session_name": name,
                    "to_stream_id": stream_id,
                    **({"state": "landed", "delivery": "landed", "submission_confirmed": True,
                        "action_committed": True, "receipt_id": accepted.get("receipt_id")}
                       if composite.config.direct_primary else {"delivery": "accepted"}),
                    "assistant_composite": accepted,
                }
            if auth.get("operator_authenticated") is not True:
                raise VerbError("assistant_send_unauthorized", "assistant composite send requires authenticated caller")
            literal = msg.get("text") if "text" in msg else msg.get("message")
            # A background upload has no live socket. Select the primary home
            # only for our finisher; the writer checks its durable mandate.
            if auth.get("outbound_finisher") is True:
                msg = {**msg, "thread_home_v2": (
                    composite is self.assistant_composite and desk_map_ok and not desk_dispatch
                )}
            admission = (operator_admission if composite is self.assistant_composite
                         and (literal is None or isinstance(literal, str)) else None)
            try:
                attachments = (msg["attachments"] if msg.get("_video_sender") else
                               await self._existing_composite_documents(composite, msg))
                if attachments is None:
                    attachments = await self._validate_assistant_input_attachments(
                        msg.get("attachments"), document_auth=auth)
                accepted = await composite.accept_input(
                    {**msg, "attachments": attachments},
                    operator_principal=str(auth.get("operator_principal") or "") or None,
                    desk_dispatch=desk_dispatch,
                    operator_admission=admission,
                )
            except ValueError as exc:
                raise VerbError(str(exc), str(exc)) from exc
            return {
                "type": "send.result",
                "host": host,
                "session_name": name,
                "to_stream_id": stream_id,
                **({
                    # The canonical USER row and its per-attempt receipt
                    # committed atomically; answer routing remains pending.
                    "state": "landed", "delivery": "landed",
                    "submission_confirmed": True, "action_committed": True,
                    "receipt_id": accepted.get("receipt_id"),
                } if composite.config.direct_primary else {"delivery": "accepted"}),
                "assistant_composite": accepted,
            }
        # A Dot principal may send ONLY to the assistant composite binding.
        if auth.get("dot_principal"):
            raise VerbError(DOT_SCOPE_DENIED_CODE, "Dot may message only the assistant binding")
        # A scoped client may send ONLY to its own scope stream (the composite).
        if auth.get("scoped_principal"):
            raise VerbError(SCOPE_DENIED_CODE, "scoped client may send only to its own stream")
        if self.lane_rulings is not None and not msg.get("_video_sender"):
            try:
                pending = await self.lane_rulings.request_send(msg, target=stream_id)
            except ValueError as exc:
                raise VerbError(str(exc), str(exc)) from exc
            if pending is not None:
                return pending
        # Wire callers cannot suppress ordinary QA/progress admission with the
        # private daemon-only backend marker.  Only main's composite dispatcher
        # reaches ``Comms.send_assistant_backend`` directly.
        direct_msg = dict(msg)
        direct_msg.pop("_assistant_composite_backend_dispatch", None)
        direct_msg.pop("_thread_public_delivery", None)
        direct_msg.pop("_registered_chat", None)
        operator = auth.get("operator_principal") if auth.get("operator_authenticated") else None
        if expected_chat is not None and self.store.registered_chat is None:
            raise VerbError("thread_chat_stale", "Chat registration unavailable", phase="not_started")
        if operator and self.store.registered_chat is not None:
            try:
                binding = await self.store.registered_chat.ingress(
                    self.store, stream_id, operator, msg.get("expected_session_generation"), expected_chat)
            except VerbError:
                # A repeated message gets its first receipt, also after its thread changed the lead.
                replay = await self.comms.replayed_send(msg, stream_id, expected_chat)
                if replay is None:
                    raise
                return replay
            direct_msg["_registered_chat"] = binding
        direct_msg[_INGRESS_ROUTE] = True
        # Routine backend-ingress suppression applies to a composite's hidden
        # backend seats (the primary's astra/luna); resolve the owning composite for the
        # target.  A direct-primary assistant (daff) has no such backends.
        backend_composite = next(
            (c for c in self._composites().values()
             if c is not None and c.is_backend_stream(stream_id)), None,
        )
        request_key = str(direct_msg.get("request_id") or "").strip()
        if backend_composite is not None and request_key:
            lock = self._backend_send_locks.setdefault((stream_id, request_key), asyncio.Lock())
            async with lock:
                return await self._send_to_resolved_session(
                    direct_msg, host, name, stream_id, backend_composite)
        return await self._send_to_resolved_session(direct_msg, host, name, stream_id, backend_composite)

    async def _send_to_resolved_session(
        self, direct_msg: dict[str, Any], host: str, name: str, stream_id: str,
        backend_composite: Any,
    ) -> dict[str, Any]:
        if backend_composite is not None:
            suppressed = await backend_composite.suppress_routine_backend_ingress(
                target_stream_id=stream_id, body=str(direct_msg.get("text") or direct_msg.get("message") or ""),
                msg=direct_msg, verb="send",
            )
            if suppressed is not None:
                return {
                    "type": "send.result", "host": host, "session_name": name,
                    "to_stream_id": stream_id, "delivery": "persisted",
                    "submission_confirmed": False, "action_committed": True,
                    "assistant_backend_ingress": "persisted_suppressed",
                }
        result = await self.comms.send(direct_msg)
        if (
            result.get("submission_confirmed") is True
            or str(result.get("delivery") or "") in {"landed", "persisted"}
        ):
            try:
                await self._bootstrap_visible_session_metadata(stream_id, direct_msg)
            except Exception:  # noqa: BLE001 - metadata must never turn a landed send into failure
                log.exception("visible session metadata bootstrap failed stream=%s", stream_id)
        return result

    async def _bootstrap_visible_session_metadata(
        self, stream_id: str, msg: dict[str, Any],
    ) -> None:
        """Give a first operator turn an immediate, provider-independent card.

        The provider launch instruction can replace this provisional text with
        a better summary. This fallback matters for managed provider sandboxes
        that correctly refuse to let the model read Pentacle's seat-token file.
        """
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("operator_authenticated") is not True:
            return
        row = self.sessions.get(stream_id)
        if row is None:
            return
        if (
            str(row.get("status") or "open") != "open"
            or str(row.get("parent_stream_id") or "").strip()
            or str(row.get("visibility") or "default") == "hidden"
        ):
            return
        body = str(msg.get("text") or msg.get("message") or "")
        summary = re.sub(r"\s+", " ", body).strip()
        if not summary:
            return
        host, name = self.sessions.split(stream_id)
        if not str(row.get("title") or "").strip():
            title = summary if len(summary) <= 80 else summary[:77].rstrip() + "..."
            ledger = getattr(self, "thread_ledger", None)
            recorded = True
            generation = row.get("session_generation")
            if ledger is not None and ledger.available:
                # The first-message summary stands in until a chosen title replaces it. Its durable
                # origin lands first, so a missed follow or a restart never promotes it.
                try:
                    await ledger.write(
                        lambda conn: self.store.registered_chat.record_origin(conn, stream_id, generation, title))
                except Exception:  # noqa: BLE001 - without its origin the title waits for the agent; the card still lands
                    log.warning("first-message title origin failed stream=%s", stream_id, exc_info=True)
                    recorded = False
            # Fill only a still empty title of this generation. A title chosen meanwhile wins.
            if recorded and await self.sessions.fill_empty_title(host, name, title, generation=generation):
                await self._follow_thread_title(stream_id)
        if not isinstance(row.get("status_card"), dict):
            goal = summary if len(summary) <= 500 else summary[:497].rstrip() + "..."
            await self.sessions.set_status_card(host, name, {
                "goal": goal,
                "plan": ["Understand the request", "Complete and validate the work"],
                "update": "Request received; work started.",
            })

    async def _dot_send_to_assistant(
        self, msg: dict[str, Any], auth: dict[str, Any], *, composite_stream_id: str,
    ) -> dict[str, Any]:
        """Deliver a Dot principal's message to the CURRENT assistant backend.

        The backend is resolved at send time from the live binding (never a
        hardcoded seat), and delivered as an ordinary attributed peer `send`
        carrying the Dot's own `from_stream_id`, so the existing `[from <dot>]`
        envelope and token-verified provenance apply. It is NOT operator intake:
        The assistant receives it as an attributed external handoff and applies its normal
        grant rules.

        v1 (parent ruling f4e6c3cf): the ack returned to Dot must disclose no
        fleet data. The resolved backend seat id (and its host/session_name) is
        live fleet binding state, so the ack echoes only the stable composite id
        (`composite_stream_id`, e.g. home:assistant) plus safe delivery status —
        never the resolved backend seat/host/session_name.
        """
        composite = self._composite_for(composite_stream_id)
        if composite is None:
            raise VerbError("assistant_composite_unavailable", "assistant composite not configured")
        binding = await composite.binding()
        target = str(binding.get("stream_id") or "").strip()
        if not target:
            raise VerbError("assistant_binding_unavailable", "no current assistant binding to receive the message")
        dot_id = str(auth.get("stream_id") or "").strip()
        body = msg.get("text") if "text" in msg else msg.get("message")
        body = "" if body is None else str(body)
        if not body.strip():
            raise VerbError("bad_request", "message is required")
        send_msg = {
            "type": "send",
            "to_stream_id": target,
            # Drives the `[from <dot>]` peer envelope and attributed provenance;
            # the verified seat identity equals this claim, so it is honoured.
            "from_stream_id": dot_id,
            "text": body,
            "request_id": msg.get("request_id"),
            "msg_id": msg.get("msg_id"),
            "_auth_context": auth,
        }
        result = await self.comms.send(send_msg)
        # Build a sanitized ack from scratch: only the stable composite id and a
        # whitelist of non-identifying delivery-status fields leave to Dot. The
        # resolved backend seat/host/session_name from `comms.send` is dropped.
        ack: dict[str, Any] = {"type": "send.result", "to_stream_id": composite_stream_id}
        if isinstance(result, dict):
            for key in ("delivery", "state", "submission_confirmed",
                        "action_committed", "submission_attempts", "provider_queued"):
                if key in result:
                    ack[key] = result[key]
        if msg.get("request_id") is not None:
            ack["request_id"] = msg.get("request_id")
        return ack

    async def accept_assistant_operator_input(
        self, msg: dict[str, Any], *, operator_principal: str,
    ) -> dict[str, Any]:
        """Server-only daemon intake; it cannot be reached by a seat token."""
        composite = self._composite_for(str(msg.get("to_stream_id") or ""))
        if composite is None:
            composite = self.assistant_composite
        if composite is None:
            raise ValueError("assistant_composite_unavailable")
        principal = str(operator_principal or "").strip()
        if not principal:
            raise ValueError("assistant_operator_principal_required")
        attachments = await self._validate_assistant_input_attachments(msg.get("attachments"))
        return await composite.accept_input(
            {**msg, "attachments": attachments}, operator_principal=principal,
        )

    async def _validate_assistant_input_attachments(
        self, raw: object, *, owner_credential_id: str | None = None,
        document_auth: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Images as always; documents only where the caller passes the live auth."""
        if raw is None or raw == []:
            return []
        try:
            if document_auth is not None and operator_documents.has_documents(raw):
                attachments = await operator_documents.resolve_arrival(
                    raw, auth=document_auth, attachment_store=self.store,
                    validate_images=validate_send_attachments)
            else:
                attachments = validate_send_attachments(raw)
        except operator_documents.DocumentError as exc:
            raise VerbError(exc.code, str(exc)) from exc
        except AttachmentValidationError as exc:
            raise VerbError("attachment_invalid", str(exc)) from exc
        blob_store = getattr(self.comms, "blob_store", None)
        if blob_store is None or not callable(getattr(blob_store, "read_verified", None)):
            raise VerbError("attachment_fetch_failed", "blob store unavailable")
        for attachment in attachments:
            if owner_credential_id is not None:
                # A scoped credential may attach only blobs it owns.
                owner = await self.store.scoped_owner(kind="blob", key=str(attachment["key"]))
                if owner != owner_credential_id:
                    raise VerbError("blob_forbidden", "scoped credential may attach only its own blobs")
            try:
                await blob_store.read_verified(str(attachment["key"]), max_bytes=ATTACHMENT_MAX_BYTES)
            except KeyError as exc:
                raise VerbError("attachment_missing", "attachment was not uploaded") from exc
            except ValueError as exc:
                raise VerbError("attachment_invalid", str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - stable public surface
                raise VerbError("attachment_fetch_failed", str(exc)) from exc
        return attachments

    async def _dashboard_catalog_boards(self):
        """The live catalog's boards for dashboard link checks, or None when no catalog is configured."""
        read = getattr(self, "dashboard_catalog", None)
        return await read() if read is not None else None

    async def _existing_composite_documents(self, composite: Any, msg: dict[str, Any]) -> list[dict] | None:
        """A repeated document input from its own operator, with the switch on, returns its first result.

        The incoming list must be the stored one, or the repeat is send_request_conflict. Any
        other repeat returns None and is answered by the arrival checks, as a new input would be.
        """
        if not operator_documents.has_documents(msg.get("attachments")):
            return None
        identity = str(msg.get("optimistic_id") or "").strip() or str(msg.get("msg_id") or "").strip()
        if not identity:
            return None
        route = await self.store.get_assistant_composite_route(
            stream_id=composite.config.stream_id, input_identity=identity)
        if route is None:
            return None
        credential = operator_documents.plain_operator(msg.get("_auth_context"))
        if (not operator_documents.enabled() or credential is None
                or route.get("actor_stream_id") != "operator:" + credential):
            return None
        stored = route.get("attachments")
        if stored is None:
            try:
                stored = json.loads(route.get("attachments_json") or "[]")
            except (TypeError, ValueError):
                stored = []
        try:
            stored = operator_documents.validate_stored(stored, validate_send_attachments) if stored else []
            same = operator_documents.same_list(msg.get("attachments"), stored, validate_send_attachments)
        except (operator_documents.DocumentError, AttachmentValidationError) as exc:
            raise VerbError("attachment_invalid", str(exc)) from exc
        if not same:
            raise VerbError(operator_documents.REQUEST_CONFLICT, "request_id already retained with a different send payload")
        return stored

    async def _assistant_publication_attachments(self, attachment_ids, route):
        """Use the existing authenticated, content-addressed blob boundary."""
        if self.chat_videos is not None and self.chat_videos.names(attachment_ids):
            return await self.chat_videos.for_message(attachment_ids, str(route.get('stream_id') or ''))
        blob_store = getattr(self.comms, "blob_store", None)
        if blob_store is None or not callable(getattr(blob_store, "read_verified", None)):
            raise ValueError("assistant_publish_attachment_validation_unavailable")
        from store_attachments import publication_attachment
        from chat_attachment_types import validated_media_type, sanitized_filename
        attachments = []
        for upload_id in attachment_ids:
            row = await self.store.attachment_upload(upload_id)
            attachment = publication_attachment(row, str(route.get('stream_id') or ''))
            try:
                data = await blob_store.read_verified(row['blob_sha'], max_bytes=ATTACHMENT_MAX_BYTES)
                if (len(data) != row['size_bytes']
                        or sanitized_filename(row['filename']) != row['filename']
                        or validated_media_type(row['filename'], data[:16]) != row['media_type']):
                    raise ValueError('metadata mismatch')
            except (ValueError, KeyError) as exc:
                raise ValueError('assistant_publish_attachment_unverified') from exc
            attachments.append(attachment)
        return attachments

    def _get_transcriber(self) -> Any:
        """Lazily build the transcription proxy bound to the blob store.

        Kept on the server so the 10-minute content-addressed cache survives
        across calls. Authentication is enforced by the generic dispatch gate
        (a new verb requires operator/token/service auth for non-loopback
        clients, exactly like ``send``)."""
        transcriber = getattr(self, "_transcriber", None)
        if transcriber is None:
            from transcribe import Transcriber
            blob_store = getattr(self.comms, "blob_store", None)
            transcriber = Transcriber(blob_store)
            self._transcriber = transcriber
        return transcriber

    async def configure_error_alerts(self, queue, alerts=None):
        from error_alerts import ErrorAlerts, VALIDATORS
        self.error_alerts = ErrorAlerts(self, queue)
        await self.error_alerts.start()
        self.blobs.error_alerts = self.error_alerts
        if alerts is not None:
            # Before any background producer starts (main.py ordering).
            alerts.sink = self.error_alerts
        for verb in VALIDATORS:
            self.handlers[verb] = self.error_alerts.request
        for verb, adapter in (("transcribe_blob", self.error_alerts.transcribe), ("send", self.error_alerts.send)):
            handler = self.handlers[verb]
            async def wrapped(msg, adapter=adapter, handler=handler, **options):
                # Dispatch's admission callback reaches the inner send unchanged.
                inner = functools.partial(handler, **options) if options else handler
                try:
                    return await adapter(msg, inner)
                except ValueError as exc:
                    code = str(exc) if str(exc) in {"operator_required", "credential_revoked", "invalid_request", "operation_forbidden", "blob_forbidden", "origin_mismatch", "event_conflict"} else "invalid_request"
                    raise VerbError(code, code) from None
            wrapped.takes_operator_admission = verb == "send" and handler == self._on_send
            self.handlers[verb] = wrapped
        from outbound_finisher import OutboundFinisher
        # Composed after the wrapped send so server-owned sends bind receipts.
        self.error_alerts.finisher = OutboundFinisher(self, self.error_alerts)
        await self.error_alerts.finisher.start()
        # bind/bootstrap precedes this composition. Refresh the same authenticated
        # snapshot consumers once, preserving their existing projection/subscription.
        for websocket in tuple(self._clients):
            if not self._operator_authenticated(websocket) or not self._client_snapshot_requested.get(websocket):
                continue
            if websocket in self._client_authenticated_streams:
                continue
            opened = self._client_opened_by_host_ids.get(websocket)
            frames = await self._on_hello_inner({
                "_client_websocket": websocket,
                "_auth_context": await self._auth_context(websocket, {}),
                "subscribe": {
                    "events_mode": self._client_events_mode.get(websocket, "full"),
                    "include_subagents": self._client_include_subagents.get(websocket, False),
                    **({"opened_by_host_ids": sorted(opened)} if opened is not None else {}),
                    "exclude_event_types": sorted(self._client_exclude_event_types.get(websocket, ())),
                },
                "capabilities": {
                    "assistant_composite_v1": self._client_assistant_composite_v1.get(websocket, False),
                    "work_lanes_v1": self._client_work_lanes_v1.get(websocket, False),
                    "work_lane_updates_v1": self.work_lanes is not None and websocket in self.work_lanes.update_clients,
                },
            }, refresh=True)
            await self._send_direct(websocket, [frame for frame in frames if frame.get("type") == "snapshot"])

    async def _on_transcribe_blob(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Transcribe an uploaded audio blob on the managed mic backend.

        Reads the content-addressed blob and forwards it to the loopback mic
        route with ``prompt_profile=fleet``; the daemon never loads a model.
        See ``transcribe.py`` for the contract and error codes."""
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        blob_sha = str(msg.get("blob_sha") or "")
        if auth.get("scoped_principal"):
            # A scoped credential may transcribe only blobs it owns.
            owner = await self.store.scoped_owner(kind="blob", key=blob_sha)
            if owner != str(auth.get("credential_id") or ""):
                raise VerbError("blob_forbidden", "scoped credential may transcribe only its own blobs")
        result = await self._get_transcriber().transcribe_blob(
            request_id=str(msg.get("request_id") or ""),
            blob_sha=blob_sha,
            mime=str(msg.get("mime") or ""),
        )
        return {"type": "transcribe_blob.ok", **result}

    async def _on_assistant_brief(self, msg, *, admit_operator=None):
        from assistant_brief import Brief
        composite = self._composite_for_message(msg)
        if composite is None:
            raise VerbError('assistant_brief_unauthorized', 'assistant composite unavailable')
        composite.owed.server = self
        try:
            await self.store.submit(lambda conn: composite.owed.authorize(conn, msg.get('_auth_context') or {}, False))
        except ValueError as exc:
            raise VerbError('assistant_brief_unauthorized', 'brief requires front desk, advisor, or operator') from exc
        auth = dict(msg.get('_auth_context') or {})
        auth["current_operator"] = admit_operator() if admit_operator else None
        text = await Brief(self.store, composite, server=self, auth=auth).text('requested')
        return {'type': 'assistant.brief.ok', 'text': text}

    _on_assistant_brief.takes_operator_admission = True

    async def _on_coordination_hold(self, msg):
        from coordination_holds import Holds
        try:
            result = await Holds(self.store, self._composite_for_message(msg)).request(
                msg['type'].rsplit('.', 1)[1], msg, msg.get('_auth_context') or {})
            return {'type': msg['type'] + '.ok', **result}
        except ValueError as exc:
            raise VerbError(str(exc).split(':', 1)[0], str(exc)) from exc

    async def _on_gate_queue(self, msg):
        from coordination_holds import Holds

        composite = self.assistant_composite
        owed = composite.owed if composite is not None else None
        try:
            result = await self.gate_queue.request(
                msg["type"].rsplit(".", 1)[1], msg, msg.get("_auth_context") or {},
                identity=Holds(self.store, composite)._identity,
                front_desk=owed.binding if owed else None,
                outbound=owed.outbound if owed else None,
            )
        except FeatureReadTimeout as exc:
            # Gate feature reads only route a request before its transaction or read status.
            raise VerbError("gate_store_busy", "Gate store read timed out",
                            retryable=True, action_committed=False) from exc
        except ValueError as exc:
            raise VerbError(str(exc).split(":", 1)[0], str(exc)) from exc
        return {"type": msg["type"] + ".ok", **result}

    async def _on_assistant_priorities(self, msg: dict[str, Any]) -> dict[str, Any]:
        composite = self._composite_for_message(msg)
        if composite is None or (msg.get("composite_stream_id") and not composite.is_stream(msg["composite_stream_id"])):
            raise VerbError("assistant_owed_unauthorized", "assistant composite unavailable")
        composite.owed.server = self
        try:
            result = await composite.priorities.request(msg["type"].rsplit(".", 1)[1], msg, msg.get("_auth_context") or {})
            return {"type": msg["type"] + ".ok", **result}
        except ValueError as exc:
            raise VerbError(str(exc).split(":", 1)[0], str(exc)) from exc

    async def _on_assistant_owed(self, msg: dict[str, Any], *, admit_operator=None) -> dict[str, Any]:
        composite = self._composite_for_message(msg)
        if composite is None or (msg.get("composite_stream_id") and not composite.is_stream(msg["composite_stream_id"])):
            raise VerbError("assistant_owed_unauthorized", "assistant composite unavailable")
        composite.owed.server = self
        try:
            action = msg["type"].rsplit(".", 1)[1]
            auth = dict(msg.get("_auth_context") or {})
            auth["current_operator"] = admit_operator() if admit_operator else None
            result = await composite.owed.request(action, msg, auth)
            return {"type": msg["type"] + ".ok", **result}
        except ValueError as exc:
            raise VerbError(str(exc).split(":", 1)[0], str(exc)) from exc

    _on_assistant_owed.takes_operator_admission = True

    async def _on_assistant_publish(self, msg: dict[str, Any]) -> dict[str, Any]:
        composite = self._composite_for_message(msg)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if not msg.get("dispatch_id") and (
            composite is None or auth.get("token_verified") is not True
            or auth.get("scoped_principal") or auth.get("dot_principal")
        ):
            raise VerbError("assistant_publish_provenance_unverified",
                            "proactive publication requires a verified current binding")
        if msg.get("attachment_ids") and (
            auth.get("token_verified") is not True
            or not isinstance(auth.get("session_generation"), str)
            or not auth["session_generation"].strip()
        ):
            raise VerbError("publish_not_authorized", "file publication requires a verified publisher generation")
        if composite is None or not auth.get("token_verified"):
            if msg.get("attachment_ids"):
                raise VerbError("publish_not_authorized", "file publication requires an authorized current publisher")
            raise VerbError("assistant_publish_unauthorized", "assistant.publish requires a verified backend stream token")
        try:
            return await composite.publish(msg, actor_stream_id=str(auth.get("stream_id") or "") or None)
        except ValueError as exc:
            if msg.get("attachment_ids") and str(exc) in {
                "assistant_publish_provenance_unverified", "assistant_actor_generation_unverified",
                "assistant_direct_actor_unverified", "assistant_direct_dispatch_unverified",
            }:
                raise VerbError("publish_not_authorized", "file publication requires an authorized current publisher") from exc
            code = str(exc).split(":", 1)[0]
            if code in {"assistant_publish_classification_required", "assistant_publish_reply_incomplete",
                        "assistant_publish_reply_uncovered", "assistant_publish_reply_tags_conflict",
                        "assistant_publish_reply_set_unknown"}:
                import shlex
                recovery = shlex.join(["agent-orch", "assistant", "pending-replies",
                                       "--dispatch-id", msg["dispatch_id"]])
                raise VerbError(code, f"{code}: {recovery}") from exc
            raise VerbError(code, str(exc)) from exc

    async def _on_assistant_classify(self, msg: dict[str, Any]) -> dict[str, Any]:
        composite = self._composite_for_message(msg)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if composite is None or auth.get("token_verified") is not True:
            raise VerbError("assistant_classify_unauthorized",
                            "assistant.classify requires a verified backend stream token")
        try:
            return await composite.classify(msg, actor_stream_id=str(auth.get("stream_id") or "") or None)
        except ValueError as exc:
            raise VerbError(str(exc).split(":", 1)[0], str(exc)) from exc

    async def _on_assistant_pending_replies(self, msg: dict[str, Any]) -> dict[str, Any]:
        composite = self._composite_for_message(msg)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if composite is None or auth.get("token_verified") is not True:
            raise VerbError("assistant_classify_unauthorized",
                            "assistant.pending-replies requires a verified backend stream token")
        try:
            return await composite.pending_replies(msg, actor_stream_id=str(auth.get("stream_id") or "") or None)
        except ValueError as exc:
            raise VerbError(str(exc).split(":", 1)[0], str(exc)) from exc

    async def _assistant_question_operation(self, operation: str, msg: dict[str, Any]) -> dict[str, Any]:
        if self.notify is None:
            raise ValueError("assistant_question_adapter_unavailable")
        payload = dict(msg.get("payload") or {}) if isinstance(msg.get("payload"), dict) else {}
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        actor = str(auth.get("stream_id") or "").strip()
        if not actor or auth.get("token_verified") is not True:
            raise ValueError("assistant_question_actor_unverified")
        if operation == "question.open":
            envelope = payload.get("envelope")
            if not isinstance(envelope, dict):
                raise ValueError("assistant_question_envelope_required")
            ledger = getattr(self.notify, "thread_ledger", None)
            if (("thread_id" in payload or getattr(ledger, "thread_home", False))
                    and self._composite_for_message(msg) is not self.assistant_composite):
                raise ValueError("assistant_question_actor_unverified")
            # The established question store retains issuer provenance.  This
            # server-only marker permits a hidden composite lead to ask while
            # keeping response delivery on the current lane binding.
            payload["envelope"] = {
                **envelope,
                "producer_stream_id": actor,
                "_assistant_composite_question_proxy": True,
            }
        prompt_type = "prompt.ask" if operation == "question.open" else "prompt.cancel"
        return await self.notify.prompt({
            **payload,
            "type": prompt_type,
            "request_id": str(msg.get("request_id") or ""),
            "from_stream_id": actor,
            "_auth_context": {**auth, "assistant_composite_question_proxy": True},
        })

    async def _assistant_home_question_state(self, stream_id: str, question_id: str) -> str | None:
        if self.notify is None:
            return None
        return await self.notify.home_question_state(stream_id, question_id)

    async def _recover_assistant_home_question(self, stream_id: str, input_id: str, question_id: str) -> bool:
        return self.notify is not None and await self.notify.recover_home_question(stream_id, input_id, question_id)

    async def _assistant_question_answer(
        self, question_id: str, body: str, source_msg: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve an existing question through a composite chat reply.

        The same accepted USER route is subsequently dispatched to the lane's
        current backend.  No answer tell is ever directed to the historical
        question producer.
        """
        if self.notify is None:
            return {"ok": False, "error_code": "assistant_question_adapter_unavailable"}
        auth = source_msg.get("_auth_context") if isinstance(source_msg.get("_auth_context"), dict) else {}
        if auth.get("operator_authenticated") is not True:
            return {"ok": False, "error_code": "assistant_question_answer_unauthorized"}
        request_id = str(source_msg.get("request_id") or source_msg.get("optimistic_id") or question_id)
        answer_source = {"message_id": request_id, "body": body, "verified": True, "route": "assistant_composite_reply"}
        reply = await self.notify.prompt({
            "type": "prompt.answer",
            "request_id": "assistant-question-answer:" + request_id,
            "question_id": question_id,
            "text": body,
            "_auth_context": {**auth, "assistant_composite_question_answer_proxy": True},
            # The operator's own authenticated reply is the answer's source.
            "_answer_source": answer_source,
        })
        stored_answer = ((reply.get("question") or {}).get("answer") or {})
        return {"ok": bool(str(reply.get("type") or "").endswith(".ok")), "reply": reply,
                "source_confirmed": stored_answer.get("source") == answer_source}

    async def _on_assistant_operation(self, msg: dict[str, Any]) -> dict[str, Any]:
        from work_lane_members import WorkTitleTooLong
        from store_work_lanes import (LaneIconRefused, WorkLaneCloseBlocked, WorkLaneGoalUnresolved, WorkLaneMemberConflict,
                                      WorkLaneMemberInUse, WorkLanePauseRefused, WorkLaneLeadAlreadyBound)
        composite = self._composite_for_message(msg)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if composite is None or not auth.get("token_verified"):
            raise VerbError("assistant_operation_unauthorized", "assistant.operation requires a verified backend stream token")
        if self.lane_rulings is not None:
            composite.ruling_hook = self.lane_rulings.request_composite
        try:
            if msg.get("operation") == "work_lane.set_members":
                try: shown = await self.store.get_work_lane(str(msg.get("lane_id") or ""), read=True, events_tail=True)
                except StoreReadBusy: raise VerbError("work_lanes_busy", "Lane details are busy; retry", retryable=True, action_committed=False) from None
                # Let the store handle stale CAS and replay before catalog checks.
                if (shown and shown["lane"]["version"] == msg.get("expected_lane_version")
                        and isinstance(msg.get("payload"), dict)):
                    from work_lane_members import SPEC_ID_RE, validate_members
                    payload = msg["payload"]
                    existing = set(shown["lane"]["members"])
                    specs = self.work_lanes.specs if self.work_lanes is not None else None
                    if "append_member" in payload:
                        resolved = None
                        target = payload["append_member"]
                        if (set(payload) == {"append_member"} and isinstance(target, str)
                                and SPEC_ID_RE.fullmatch(target) and target not in existing and specs is not None
                                and await asyncio.to_thread(specs.resolution_for, target) == "resolved"):
                            resolved = target
                        # Pass only the daemon's resolution. The writer validates the
                        # original intent after authority, replay and CAS checks.
                        return await composite.operation(msg, actor_stream_id=str(auth.get("stream_id") or "") or None,
                                                         resolved_append=resolved)
                    members, _ = validate_members(payload.get("members"), payload.get("no_spec_reason"),
                                                  derived=any(member.get("goal_id") for member in shown["members"]))
                    for identity in members:
                        if identity not in existing and (
                                specs is None or await asyncio.to_thread(specs.resolution_for, identity) != "resolved"):
                            raise VerbError("work_lane_member_unresolved", f"{identity} is not a resolved spec")
            return await composite.operation(msg, actor_stream_id=str(auth.get("stream_id") or "") or None)
        except (WorkLaneCloseBlocked, WorkLanePauseRefused) as exc:
            raise VerbError(exc.code, str(exc), **exc.details) from exc
        except WorkLaneLeadAlreadyBound as exc:
            raise VerbError(exc.code, str(exc), other_lane_id=exc.other_lane_id) from exc
        except LaneIconRefused as exc:
            raise VerbError(exc.code, str(exc), suggestions=exc.suggestions) from exc
        except (WorkLaneGoalUnresolved, WorkLaneMemberConflict, WorkLaneMemberInUse, WorkTitleTooLong) as exc:
            raise VerbError(exc.code, str(exc)) from exc
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from exc

    def _work_lanes_reader(self, msg: dict[str, Any], *, require_inventory: bool = True) -> None:
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        websocket = msg.get("_client_websocket")
        if (require_inventory and self.work_lanes is None) or self.store is None:
            raise VerbError("work_lanes_unavailable", "work lanes are not enabled on this daemon")
        if (auth.get("dot_principal") or auth.get("scoped_principal")
                or self._scoped_stream_for(websocket) is not None
                or not (auth.get("operator_authenticated") or auth.get("token_verified")
                        or (websocket is not None and self._is_loopback_client(websocket)))):
            raise VerbError("work_lanes_unauthorized", "work lanes require an operator or verified seat")

    async def _on_work_unattended(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._work_lanes_reader(msg, require_inventory=False)
        return {"type": "work.unattended.ok", "unattended_work": await self.store.work_unattended(now=time.time())}

    def _work_report_service_reader(self, msg: dict[str, Any]) -> bool:
        auth = msg.get("_auth_context") or {}
        return bool(auth.get("service_authenticated") and auth.get("service_actor") == WORK_REPORT_READER)

    async def _on_work_lane_state(self, msg):
        if not self._work_report_service_reader(msg):
            raise VerbError("unauthorized", "Lane state requires the publisher reader")
        lane_id = msg.get("lane_id")
        if (not isinstance(lane_id, str) or not lane_id or any(
                not k.startswith("_") and k not in {"type", "request_id", "lane_id", "from_stream_id", "stream_token"}
                for k in msg)):
            raise VerbError("invalid_lane_lookup", "Supply one lane ID")

        def read(conn):
            row = conn.execute("SELECT work_state,parked_at,version FROM v2_assistant_composite_lanes "
                               "WHERE lane_id=? AND work_state IS NOT NULL", (lane_id,)).fetchone()
            if row is None:
                return {"type": "work.lane.state.ok", "lane_id": lane_id, "state": "absent",
                        "parked": False, "version": 0, "observed_at": time.time()}
            return {"type": "work.lane.state.ok", "lane_id": lane_id, "state": row[0],
                    "parked": bool(row[1]), "version": row[2], "observed_at": time.time()}
        return await self.store.read_feature(read)

    async def _on_work_item_seats(self, msg: dict[str, Any]) -> dict[str, Any]:
        from store_specs import normalize_spec_ids

        if not self._work_report_service_reader(msg):
            self._work_lanes_reader(msg, require_inventory=False)
        if any(not key.startswith("_") and key not in {
            "type", "request_id", "spec_id", "from_stream_id", "stream_token",
        } for key in msg):
            raise VerbError("invalid_spec_lookup", "spec_id is the only lookup argument")
        raw = msg.get("spec_id")
        ids = normalize_spec_ids(spec_id=raw) if isinstance(raw, str) else []
        if not ids:
            raise VerbError("invalid_spec_id", "spec_id must be a nonempty string")
        seats = release = None
        if self.store is not None:
            try:
                seats = await self.store.work_item_seats(ids[0])
            except Exception:
                # The consumer must distinguish an unreadable inventory from known absence.
                log.warning("work item seat inventory unavailable")
            # The release feature's reader is wired at assembly; core never imports it.
            reader = getattr(self, "work_item_release", None)
            try:
                release = await reader(ids[0]) if reader is not None else None
            except Exception:
                log.warning("work item release state unavailable", exc_info=True)
        response = {"type": "work.item.seats.ok", "known": seats is not None, "seats": seats or []}
        if release is not None:
            # A reasoned drop must not erase a verified shipment; absence means the reader cannot exclude one.
            response["release"] = release
        return response

    async def _on_work_report_get(self, msg: dict[str, Any]) -> dict[str, Any]:
        if self.store is None:
            raise VerbError("unavailable", "report store is unavailable")
        service_reader = self._work_report_service_reader(msg)
        if not service_reader:
            self._work_lanes_reader(msg, require_inventory=False)
        report_id = msg.get("report_id")
        if any(not key.startswith("_") and key not in {
            "type", "request_id", "report_id", "from_stream_id", "stream_token",
        } for key in msg):
            raise VerbError("invalid_report_lookup", "report_id is the only lookup argument")
        from _shared.advisor_rule import ACCEPT_KEY
        if not isinstance(report_id, str) or not report_id.strip() or len(report_id) > 200:
            raise VerbError("invalid_report_id", "report_id must be a nonempty string of at most 200 characters")
        # Only ingestion is authoritative. Rejection history and live reporter
        # sessions have no bearing on this immutable accepted row.
        try:
            report = (await self.store.get_report(report_id, include_advisor_rule=True)
                      if service_reader else await self.store.get_report(report_id))
        except Exception as exc:
            raise VerbError("unavailable", "report store is unavailable") from exc
        if report is None:
            raise VerbError("not_found", "no ingested report with this report_id")
        response = {"type": "work.report.get.ok", **{key: report.get(key) for key in (
            "report_id", "status", "from_stream_id", "provenance_qualified_spec_ids", "created_at",
        )}}
        if report.get("completion_kind") == "seat_only":
            response.update(completion_kind="seat_only", provenance_qualified_spec_ids=[])
        if service_reader and ACCEPT_KEY in report:
            response.update({ACCEPT_KEY: report[ACCEPT_KEY], "session_generation": report["session_generation"]})
        # The dedicated reader may verify protected releases. Other metadata
        # readers retain their original response, and opaque payload stays private.
        extras = report.get("extras")
        review = extras.get("qa_review") if isinstance(extras, dict) else None
        if (service_reader and report.get("status") == "done"
                and report.get("qa_verdict") in {"accept", "reject"}
                and isinstance(report.get("target_sha"), str)
                and re.fullmatch(r"[a-fA-F0-9]{40}", report["target_sha"])
                and isinstance(report.get("session_generation"), str) and report["session_generation"].strip()
                and isinstance(review, dict)
                and isinstance(review.get("reviewed_scope"), str) and review["reviewed_scope"].strip()
                and re.fullmatch(r"[a-f0-9]{64}", str(review.get("gate_evidence_digest") or ""))
                and type(review.get("commission_msg_id")) is int and review["commission_msg_id"] >= 0):
            bound = await self.store.model_routing.bound_report(report, review)
            if not bound and review.get("candidate_identity") != report["target_sha"]:
                return response
            # A self-described role or commission number is not a commission.
            # Match the existing durable identity, including its captured generation.
            commission = await self.store.submit(lambda conn: conn.execute(
                "SELECT coordinator, spec_id, phase FROM v2_qa_commissions "
                "WHERE reviewer=? AND generation=? AND msg_id=?",
                (report["from_stream_id"], report["session_generation"], review["commission_msg_id"]),
            ).fetchone())
            qualified = report.get("provenance_qualified_spec_ids")
            if (commission is not None and commission["coordinator"] != report["from_stream_id"]
                    and isinstance(qualified, list) and commission["spec_id"] in qualified
                    and commission["phase"] != "spec"):
                response.update({key: report[key] for key in ("qa_verdict", "target_sha", "session_generation")})
                response["qa_review"] = {key: review[key] for key in (
                    "reviewed_scope", "candidate_identity", "gate_evidence_digest", "commission_msg_id",
                )}
                if bound:
                    response["qa_review"].update({key: review[key] for key in (
                        "model_routing_decision_id", "model_routing_revision") if key in review})
        return response

    async def _on_work_owed(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._work_lanes_reader(msg, require_inventory=False)
        reader = getattr(getattr(self, "watch_wake", None), "root_binding", None)
        root = reader() if callable(reader) else None
        return {"type": "work.owed.ok", "owed_dispositions": await self.store.work_owed(now=time.time(), root_binding=root)}

    async def _on_work_lane_updates(self, msg):
        self._work_lanes_reader(msg)
        if not self._lane_updates_enabled(msg):
            raise VerbError("work_lanes_unauthorized", "lane updates require a negotiated session")
        auth = msg["_auth_context"]
        ws = msg["_client_websocket"]
        if msg["type"] == "work_lanes.updates.seen" and (
                not self._operator_authenticated(ws) or not auth.get("operator_authenticated")
                or auth.get("token_verified") or ws in self._client_authenticated_streams):
            raise VerbError("work_lanes_unauthorized", "only the operator can mark updates seen")
        return await self.work_lanes.feed(msg)

    async def _on_work_lanes_list(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._work_lanes_reader(msg)
        limit = msg.get("limit", 200)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise VerbError("work_lanes_list_invalid", "limit must be 1..200")
        before = msg.get("before_updated_at")
        if before is not None and not isinstance(before, str):
            raise VerbError("work_lanes_list_invalid", "before_updated_at must be a string")
        before_lane_id = msg.get("before_lane_id")
        if before_lane_id is not None and not isinstance(before_lane_id, str):
            raise VerbError("work_lanes_list_invalid", "before_lane_id must be a string")
        try: return await self.work_lanes.list(include_done=bool(msg.get("include_done")), limit=limit,
                                               before_updated_at=before, before_lane_id=before_lane_id,
                                               with_updates=self._lane_updates_enabled(msg),
                                               reader=_lane_read_by(msg))
        except StoreReadBusy: raise VerbError("work_lanes_busy", "Lanes are busy; retry", retryable=True, action_committed=False) from None

    async def _on_work_lanes_show(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._work_lanes_reader(msg)
        lane_id = str(msg.get("lane_id") or "")
        slices = msg.get("with_slices", False)
        if type(slices) is not bool or (slices and any(k in msg for k in (
                "changed_after", "events_after", "members_after", "goal_id"))):
            raise VerbError("work_lane_slice_read_invalid", "slices require a full lane detail read")
        # A full reply shows the newest events; a .delta also needs every event from events_after on.
        # The cursor can become known during the read, so the event is read without checking it here.
        after, event_after = msg.get("changed_after"), msg.get("events_after")
        delta = isinstance(after, str) and isinstance(event_after, str) and msg.get("members_after") is None
        try:
            shown = await self.store.get_work_lane(lane_id, read=True, events_after=event_after if delta else None,
                                                   events_tail=True,
                                                   with_updates=self._lane_updates_enabled(msg),
                                                   with_slices=slices) if lane_id else None
            asked = await self.work_lanes.questions_by_spec() if self.work_lanes is not None else None
        except StoreReadBusy: raise VerbError("work_lanes_busy", "Lane details are busy; retry", retryable=True, action_committed=False) from None
        if shown is None or shown["_projection_row"] is None:
            self._lane_detail_history.pop(lane_id, None)
            raise VerbError("work_lane_not_found", "no first-class lane with that id")
        from work_lanes_projection import project_lane, session_presence, _iso_now, page_lane_detail
        row = shown["_projection_row"]
        open_sessions = session_presence(self.sessions)
        questions = questions_for(asked, _lane_read_by(msg))
        projected = project_lane(row, (open_sessions or {}).get(str(row.get("bound_stream_id") or "")), _iso_now(),
                                 all_members=True, sessions_by_stream=open_sessions,
                                 worked_by_spec=self.work_lanes.worked.values if self.work_lanes is not None else None,
                                 questions_by_spec=questions)
        try:
            options = dict(members_limit=msg.get("members_limit", 32), members_after=msg.get("members_after"),
                           goal_filter=msg.get("goal_id"), sessions_by_stream=open_sessions, questions_by_spec=questions)
            full = page_lane_detail(shown, projected, **options)
            full["events_total"] = shown["events_total"]
            event_after = msg.get("events_after")
            if event_after is not None and (not isinstance(event_after, str) or not event_after):
                raise ValueError("work_lane_events_after_invalid")
            if "changed_after" not in msg:
                return full
            after = msg["changed_after"]
            if not isinstance(after, str) or (after and not re.fullmatch(r"[0-9a-f]{64}", after)):
                raise ValueError("work_lane_changed_after_invalid")
            all_options = {**options, "members_after": None, "goal_filter": None, "_all_members": True}
            all_rows = page_lane_detail(shown, projected, **all_options)
            live_fields = ("worked", "status_behind", "lead_seat", "open_questions", "observation")
            def digest(value):
                return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                                 separators=(",", ":"), default=str).encode()).hexdigest()
            hashes = {member["spec_id"]: digest({k: v for k, v in member.items() if k not in live_fields})
                      for member in all_rows["members"]}
            lane_header = {k: v for k, v in full["lane"].items() if k != "members"}
            cursor = digest([hashes, all_rows["explicit_member_positions"], full["updates"],
                             full["work_index"], lane_header])
            history = self._lane_detail_history.setdefault(lane_id, {})
            prior = history.get(after)
            history.pop(cursor, None)
            history[cursor] = hashes
            while len(history) > 8:
                history.pop(next(iter(history)))
            full["cursor"] = cursor
            if prior is None or msg.get("members_after") is not None:
                return full
            events = shown["events"]
            if event_after is not None:
                position = next((i for i, event in enumerate(events) if event.get("event_id") == event_after), None)
                if position is None:
                    return full
                events = events[position + 1:]
            else:
                events = full["events"]
            goal = msg.get("goal_id")
            members = [member for member in all_rows["members"] if goal is None or member.get("goal_id") == goal]
            selected_ids = {member["spec_id"] for member in members}
            delta = {"type": "work_lanes.show.delta", "lane_id": lane_id, "base_cursor": after, "cursor": cursor,
                     "detail_revision": full["detail_revision"], "lane": lane_header,
                     "projection": {k: v for k, v in full["projection"].items() if k not in {"members", "members_total", "members_next"}},
                     "member_ids": [member["spec_id"] for member in members],
                     "members": [member for member in members if prior.get(member["spec_id"]) != hashes[member["spec_id"]]],
                     "live": {member["spec_id"]: {k: member.get(k) for k in live_fields} for member in members},
                     "explicit_member_positions": {k: v for k, v in all_rows["explicit_member_positions"].items()
                                                   if k in selected_ids},
                     "updates": full["updates"], "work_index": full["work_index"],
                     "events": events, "events_total": full["events_total"]}
            size_frame = {**delta, **({"request_id": msg["request_id"]} if "request_id" in msg else {})}
            return full if len(json.dumps(size_frame).encode("utf-8")) > WS_MAX_SIZE else delta
        except ValueError as exc:
            log.warning("work_lanes.show refused lane=%s error=%s", lane_id, exc)
            raise VerbError(str(exc), "invalid lane detail request or oversized source projection") from None

    async def _on_work_lanes_adopt_preview(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._work_lanes_reader(msg)
        composite = self._composite_for_message(msg)
        if composite is None:
            raise VerbError("assistant_composite_unavailable", "no assistant composite")
        candidates = await self.store.work_lane_adopt_preview(
            composite_stream_id=composite.config.stream_id, env_binding=composite._env_binding())
        if msg.get("epic") is not None:
            if not isinstance(msg["epic"], str) or not msg["epic"].strip():
                raise VerbError("work_lane_epic_invalid", "epic must be an id")
            specs = self.work_lanes.specs
            if specs is None:
                raise VerbError("work_index_unavailable", "work index is unavailable")
            try:
                members = await asyncio.to_thread(specs.epic_spec_members, msg["epic"])
            except ValueError as exc:
                raise VerbError(str(exc), str(exc)) from None
            for candidate in candidates:
                candidate["members"] = members.copy()
                candidate["member_sources"] = [{"epic_id": msg["epic"], "source": "catalog"}]
                candidate["no_spec_reason"] = None
        candidates = await self.store.work_lane_preview_conflicts(
            composite_stream_id=composite.config.stream_id, candidates=candidates)
        return {"type": "work_lanes.adopt_preview.ok", "candidates": candidates}

    async def _on_work_lanes_lane_id(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._work_lanes_reader(msg)
        composite = self._composite_for_message(msg)
        if composite is None:
            raise VerbError("assistant_composite_unavailable", "no assistant composite")
        key = msg.get("adoption_key")
        if not isinstance(key, str) or not key.strip():
            raise VerbError("work_lane_adoption_key_invalid", "adoption_key must be a string")
        try:
            lane_id = await self.store.lane_id_for(key, composite.config.stream_id)
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from None
        return {"type": "work_lanes.lane_id.ok", "adoption_key": key, "lane_id": lane_id}

    async def _on_assistant_binding(self, msg: dict[str, Any]) -> dict[str, Any]:
        composite = self._composite_for_message(msg)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if composite is None or not (auth.get("operator_authenticated") or auth.get("token_verified")):
            raise VerbError("assistant_binding_unauthorized", "assistant.binding requires authenticated access")
        try:
            reply = await composite.binding()
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from exc
        restore = self.assistant_restore
        if restore is not None and restore.composite is composite:
            reply = {**reply, "restore": await restore.status()}
        return reply

    async def _on_assistant_restore(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Operator start or retry of the bound-seat restore (idempotent by request id)."""
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        restore = self.assistant_restore
        if restore is None or not auth.get("operator_authenticated"):
            raise VerbError("assistant_restore_unauthorized",
                            "assistant.restore requires authenticated operator authority")
        request_id = str(msg.get("request_id") or "").strip()
        action = str(msg.get("action") or "").strip()
        if not request_id or len(request_id) > 200 or action not in {"restore", "retry"}:
            raise VerbError("bad_request", "assistant.restore needs request_id and action restore|retry")
        result = await restore.manual(action, request_id)
        if result.get("error_code"):
            raise VerbError(result["error_code"], result["error_code"])
        return {"type": "assistant.restore.ok", "request_id": request_id,
                "duplicate": bool(result.get("duplicate")), "restore": result["restore"]}

    async def _on_assistant_model(self, msg: dict[str, Any]) -> dict[str, Any]:
        """The present model of the assistant, or the owner's order to change it."""
        if self.assistant_model is None:
            raise VerbError("assistant_model_unavailable", "This service has no assistant")
        return await self.assistant_model.request(msg, msg.get("_auth_context") or {})

    async def _on_assistant_rebind(self, msg: dict[str, Any]) -> dict[str, Any]:
        composite = self._composite_for_message(msg)
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if composite is None or not auth.get("token_verified") or not auth.get("stream_id"):
            raise VerbError("assistant_rebind_unauthorized", "assistant.rebind requires a verified stream token")
        try:
            receipt = await composite.rebind(msg, actor_stream_id=str(auth["stream_id"]))
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from exc
        if not receipt.get("duplicate"):
            # A fresh binding: deliver anything queued while the composite was
            # unbound, in order, to the new pane.
            try:
                await self._flush_composite_tells(composite)
            except Exception:  # noqa: BLE001 - a flush failure must not fail the rebind
                log.exception("composite tell flush failed after rebind stream=%s", composite.config.stream_id)
            # Resume direct route processing: a direct input re-queued while the
            # old pane was dead must now replay to the new binding.  The route
            # worker does not observe a rebind on its own.
            try:
                self.hooks.on_assistant_rebound(composite)
            except Exception:  # noqa: BLE001 - a wake failure must not fail the rebind
                log.exception("composite route-worker wake failed after rebind stream=%s", composite.config.stream_id)
        return receipt

    async def _on_assistant_authority(self, msg: dict[str, Any]) -> dict[str, Any]:
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if self.lane_rulings is None or not (auth.get("token_verified") or auth.get("operator_authenticated")):
            raise VerbError("assistant_authority_unauthorized", "assistant.authority requires authentication")
        action = str(msg.get("action") or "read")
        try:
            model, expected_model = msg.get("model"), msg.get("expected_model")
            if "model" in msg or "expected_model" in msg:
                if (action != "session_kinds" or not all(isinstance(v, str) and v.strip() for v in (model, expected_model))
                        or msg.get("account") is not None):
                    raise ValueError("assistant_session_model_invalid")
            if action == "read":
                return {"type": "assistant.authority.ok", **await self.lane_rulings.binding(),
                        **await self.lane_rulings.advisor_sessions.status(),
                        "shape": await self.authority_restore.shape() if self.authority_restore else None,
                        "restore": await self.authority_restore.status() if self.authority_restore else None}
            if action in {"restore", "retry"}:
                composite = self.assistant_composite
                if (not auth.get("token_verified") or not composite or not self.authority_restore or
                    (auth.get("stream_id"), auth.get("session_generation")) !=
                    (composite.config.direct_primary_stream_id, composite.config.direct_primary_generation)):
                    raise ValueError("assistant_authority_unauthorized")
                return {"type": "assistant.authority.ok", "restore": await self.authority_restore.manual(action, brief_file=msg.get("brief_file"))}
            if action == "session_kinds" and auth.get("token_verified"):
                return await self.lane_rulings.configure_sessions(msg.get("session_kinds"),
                    actor_stream_id=auth["stream_id"], actor_generation=auth["session_generation"], account=msg.get("account"),
                    model=model, expected_model=expected_model)
            if action != "set" or not auth.get("token_verified"):
                raise ValueError("assistant_authority_unauthorized")
            return await self.lane_rulings.configure(
                str(msg.get("value") or ""), actor_stream_id=str(auth.get("stream_id") or ""),
                actor_generation=str(auth.get("session_generation") or ""),
                brief_file=msg.get("brief_file"),
            )
        except ValueError as exc:
            raise VerbError(str(exc).split(':', 1)[0], str(exc)) from exc

    async def _on_assistant_ruling(self, msg: dict[str, Any]) -> dict[str, Any]:
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if self.lane_rulings is None or not auth.get("token_verified"):
            raise VerbError("assistant_ruling_unauthorized", "assistant.ruling requires a verified stream token")
        try:
            return await self.lane_rulings.ruling(
                msg, actor_stream_id=str(auth.get("stream_id") or ""),
                actor_generation=str(auth.get("session_generation") or ""),
            )
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from exc

    async def _on_assistant_advice(self, msg: dict[str, Any]) -> dict[str, Any]:
        auth = msg.get("_auth_context") or {}
        if self.lane_rulings is None or not auth.get("token_verified"):
            raise VerbError("assistant_ruling_unauthorized", "A verified stream token is required")
        method = self.lane_rulings.answer if msg["type"] == "assistant.answer" else self.lane_rulings.advise
        try:
            return await method(msg, actor_stream_id=auth["stream_id"],
                                actor_generation=auth["session_generation"])
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from exc

    async def _on_send_image(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Attach an uploaded image to the caller's OWN conversation.

        The destination is the seat bound to the verified stream token, never a
        wire-supplied target, so a seat can only ever post to its own stream. An
        operator connection (no seat token) and any unverified caller are refused
        with a genuine ``stream_ownership_unverified`` receipt; the operator's own
        image path is the existing ``send`` attachment flow, not this verb.
        """
        auth = msg.get("_auth_context") or {}
        stream_id = str(auth.get("stream_id") or "").strip()
        if not (auth.get("token_verified") and stream_id):
            raise VerbError(
                "stream_ownership_unverified",
                "send_image requires a verified seat token bound to your own stream",
            )
        request_id = str(msg.get("request_id") or "").strip()
        if not request_id:
            raise VerbError("bad_request", "request_id is required")
        dashboard_link = (await validate_dashboard_link(msg["dashboard_link"], self._dashboard_catalog_boards)
                          if "dashboard_link" in msg else None)
        return await self.comms.post_self_image(
            stream_id=stream_id,
            raw_attachments=msg.get("attachments"),
            caption=str(msg.get("caption") or ""),
            request_id=request_id,
            broadcast=self.broadcast,
            recent_limit=RECENT_LIMIT,
            dashboard_link=dashboard_link,
        )

    async def _on_contact_dispatch_proof(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Return only operator-dispatch proof to the current authenticated FD."""
        auth = msg.get("_auth_context") or {}
        composite = self._composites().get(ASSISTANT_ALIAS)
        config = getattr(composite, "config", None)
        if not (auth.get("token_verified") and config is not None and getattr(composite, "enabled", False)
                and getattr(config, "direct_primary", False)
                and auth.get("stream_id") == config.direct_primary_stream_id
                and auth.get("session_generation") == config.direct_primary_generation):
            raise VerbError("contact_proof_forbidden", "current front desk required")
        if set(msg) - {"type", "request_id", "dispatch_id", "input_id", "resolve_name", "_auth_context"}:
            raise VerbError("bad_request", "unexpected proof fields")
        dispatch, input_id = msg.get("dispatch_id"), msg.get("input_id")
        if not (isinstance(dispatch, str) and re.fullmatch(r"assistant-direct-[0-9a-f]{32}", dispatch)
                and isinstance(input_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", input_id)):
            raise VerbError("bad_request", "invalid dispatch identity")
        row = await self.store.find_assistant_composite_route_by_dispatch(dispatch)
        if not (row and row.get("stream_id") == config.stream_id and row.get("input_identity") == input_id
                and row.get("routing_state") == "resolved" and row.get("delivery_state") == "landed"
                and row.get("route_target") == auth.get("stream_id")
                and row.get("route_target_generation") == auth.get("session_generation")
                and re.fullmatch(r"operator:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", str(row.get("actor_stream_id") or ""))
                and isinstance(row.get("body"), str)):
            raise VerbError("contact_proof_not_found", "operator dispatch not found")
        try:
            route = json.loads(row.get("route_json") or "{}")
        except (TypeError, ValueError):
            raise VerbError("contact_proof_not_found", "operator dispatch not found") from None
        if not isinstance(route, dict) or route.get("desk_dispatch") or route.get("admission_mode") != "direct_primary":
            raise VerbError("contact_proof_not_found", "operator dispatch not found")
        try:
            attachments = json.loads(row.get("attachments_json") or "[]")
            if not isinstance(attachments, list):
                raise ValueError("invalid attachments")
            canonical = json.dumps({"body": row["body"], "attachments": attachments,
                                    "reply_to_message_id": row.get("reply_to_message_id"),
                                    "reply_to_question_id": row.get("reply_to_question_id")},
                                   sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except (ValueError, TypeError):
            raise VerbError("contact_proof_not_found", "operator dispatch not found") from None
        if not hmac.compare_digest(str(row.get("payload_digest") or ""), hashlib.sha256(canonical.encode()).hexdigest()):
            raise VerbError("contact_proof_not_found", "operator dispatch not found")
        directory = {}
        if "resolve_name" in msg:
            if self.hooks.resolve_named_contact is None:
                raise VerbError("directory_unavailable", "SMS recipient directory unavailable") from None
            directory["recipient_binding"] = await self.hooks.resolve_named_contact(
                dispatch, row["body"], msg["resolve_name"])
        return {"type": "contact.dispatch.proof.ok", **directory, "dispatch_id": dispatch, "input_id": input_id,
                "operator": True, "text_sha256": hashlib.sha256(row["body"].encode("utf-8")).hexdigest(),
                "created_at": row.get("created_at")}

    async def _require_direct_native_access(self, stream_id, auth):
        if not is_direct_stream(stream_id):
            return False
        check = self.hooks.direct_access
        if check is None or self.store is None or not await self.store.read_feature(lambda conn: check(conn, stream_id, auth)):
            raise VerbError("thread_direct_unauthorized", "Private thread history requires its audience")
        return True

    async def _on_send_receipt_get(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Read the one highest-rowid durable receipt visible to this client."""
        target = str(msg.get("to_stream_id") or "").strip()
        request_id = str(msg.get("request_id") or "").strip()
        if not target or not request_id:
            raise VerbError("bad_request", "to_stream_id and request_id are required")
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if auth.get("scoped_principal"):
            # A scoped credential may read only its own stream and only receipts
            # for request ids it issued.
            if target != auth.get("scope_stream"):
                raise VerbError(SCOPE_DENIED_CODE, "scoped credential may read only its own stream")
            owner = await self.store.scoped_owner(kind="request", key=request_id)
            if owner != str(auth.get("credential_id") or ""):
                raise VerbError(SCOPE_DENIED_CODE, "scoped credential may read only its own request ids")
        private = await self._require_direct_native_access(target, auth)
        include_subagents, opened_by_host_ids, _excluded, _events_mode = self._subscription_for_message(msg)
        if not private and not self._stream_is_visible_to_client(
            target, include_subagents, opened_by_host_ids,
            self._assistant_composite_capable_for_message(msg),
        ):
            raise VerbError("unknown_session", "Unknown or inactive session")
        from receipt_proof import verified_original_generation
        try:
            generation = verified_original_generation(msg.get("original_request"), target, request_id)
            receipt = (await self.store.reconcile_send_receipt(
                target, request_id, original_generation=generation)
                if generation else await self.store.get_send_receipt(target, request_id))
        except Exception as exc:
            log.warning("receipt proof unavailable kind=%s", type(exc).__name__)
            receipt = await self.store.get_send_receipt(target, request_id)
        return {
            "type": "send.receipt.get.ok",
            "found": receipt is not None,
            "receipts": [receipt] if receipt is not None else [],
        }

    async def _on_ledger_get(self, msg: dict[str, Any]) -> dict[str, Any]:
        return await self.ledger.ledger_get(msg)

    async def _on_inbound_audit(self, msg: dict[str, Any]) -> dict[str, Any]:
        return await self.ledger.inbound_audit(msg)

    async def _on_report(self, msg: dict[str, Any], *, connected_seat: bool = False) -> dict[str, Any]:
        # Snapshot the authenticated generation before persistence can yield to
        # a close/reopen. The current session is not a replacement credential.
        auth = dict(msg.get("_auth_context") or {})
        if is_advisor_rule_report(msg):
            binding_conn = self.lane_rulings.binding_conn if connected_seat and self.lane_rulings else None
            return await self.ledger.report(msg, advisor_binding_conn=binding_conn)
        extras = msg.get("extras")
        correlation = extras.get("assistant_composite") if isinstance(extras, dict) else None
        composite = self._composite_for(
            str(correlation.get("stream_id") or "")
        ) if isinstance(correlation, dict) else None
        if composite is None:
            composite = self.assistant_composite
        if (composite is None or not composite.enabled or correlation is None
                or msg.get("status") not in {"done", "error", "aborted"}):
            return await self.ledger.report(msg)
        if (not auth.get("token_verified") or not isinstance(correlation, dict)
                or set(correlation) != {"stream_id", "lane_id", "dispatch_id"}
                or correlation.get("stream_id") != composite.config.stream_id
                or any(not isinstance(value, str) or not value.strip() for value in correlation.values())):
            raise ValueError("assistant_terminal_report_correlation_invalid")
        correlation = dict(correlation)
        await composite._authenticated_generation(msg, str(auth.get("stream_id") or ""))
        async def complete_before_close(reply):
            completed = await composite.terminal_report({
                **msg, **reply, **correlation, "actor_stream_id": str(auth.get("stream_id") or ""),
            }, actor_generation=str(auth.get("session_generation") or ""))
            if completed is None:
                raise ValueError("assistant_terminal_report_scope_unverified")
        return await self.ledger.report(msg, before_close=complete_before_close)

    async def _on_await_report(self, msg: dict[str, Any]) -> dict[str, Any]:
        return await self.ledger.await_report(msg)

    async def _on_request_stream_events(self, msg: dict[str, Any], *, admit_operator=None) -> Any:
        """Return a cursor-resumable, byte-bounded event stream."""
        host, name = await self.sessions.resolve(msg)
        if host == "thread":
            raise VerbError("unknown_session", "Unknown or inactive session")
        stream_id = f"{host}:{name}"
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        private = await self._require_direct_native_access(stream_id, auth)
        if auth.get("scoped_principal") and stream_id != auth.get("scope_stream"):
            raise VerbError(SCOPE_DENIED_CODE, "scoped credential may read only its own stream")
        history_generation = msg.get("generation")
        recovered_history = False
        if history_generation is not None:
            if (not isinstance(history_generation, str) or not history_generation
                    or not auth.get("operator_authenticated") or auth.get("scoped_principal")
                    or auth.get("dot_principal")
                    or self._scoped_stream_for(msg.get("_client_websocket")) is not None):
                raise VerbError(SCOPE_DENIED_CODE, "original transcript history requires operator authentication")
            recovered_history = await self.store.chat_history_readable(stream_id, history_generation)
            if not recovered_history and not await self._work_lane_history_readable(msg, stream_id, auth):
                raise VerbError("unknown_session", "Unknown transcript generation")
        if not private and not self.shows_stream(msg, stream_id) and not recovered_history and not await self._work_lane_history_readable(msg, stream_id, auth):
            raise VerbError("unknown_session", "Unknown or inactive session")
        raw_limit = msg.get("limit")
        try:
            limit = RECENT_LIMIT if raw_limit is None else int(raw_limit)
        except (TypeError, ValueError):
            limit = RECENT_LIMIT
        effective_limit = max(0, min(limit, RECENT_LIMIT))

        raw_before = msg.get("before_daemon_seq")
        try:
            before_daemon_seq = None if raw_before is None else int(raw_before)
        except (TypeError, ValueError):
            before_daemon_seq = None
        if before_daemon_seq is not None and before_daemon_seq < 0:
            before_daemon_seq = None

        raw_chunk_limit = msg.get("chunk_limit")
        try:
            requested_chunk_limit = 0 if raw_chunk_limit is None else int(raw_chunk_limit)
        except (TypeError, ValueError):
            requested_chunk_limit = 0
        requested_chunk_limit = max(0, requested_chunk_limit)
        page_size = min(effective_limit, STREAM_EVENTS_PAGE_MAX)
        if requested_chunk_limit:
            page_size = min(page_size, requested_chunk_limit)

        websocket = msg.get("_client_websocket")
        connection = self._connection_diagnostics.get(websocket)
        admission = admit_operator() if admit_operator else None
        origin_auth = None
        if msg.get("include_thread_origins") is True and admit_operator and not recovered_history:
            origin_auth = dict(auth, current_operator=admission)
        request_id = msg.get("request_id")
        limited = False
        origin = isinstance(request_id, str) and request_id.startswith("assistant-origins-")
        trust = self._connection_trust.get(websocket)
        if (trust is not None and trust.client_kind == "pentacle-mobile" and websocket not in self._client_history_self_bound
                and before_daemon_seq is not None and effective_limit > 0 and MOBILE_OLDER_PAGES_PER_MINUTE > 0):
            pages = self._mobile_older_pages.setdefault(websocket, {})
            now = _monotonic()
            recent = [read for read in pages.get(stream_id, ()) if read[0] > now - 60]
            limited = len(recent) >= MOBILE_OLDER_PAGES_PER_MINUTE or (
                origin and sum(is_origin for _, is_origin in recent) >= MOBILE_ORIGIN_PAGES_PER_MINUTE)
            if limited:
                # A short success stops ordinary paging. Origin refreshes keep
                # walking even on an empty page unless explicitly incomplete.
                effective_limit = 0
                log.info("mobile_history_walk_limited conn_id=%s origin_refresh=%s",
                         connection.conn_id if connection else None, origin)
            else:
                recent.append((now, origin))
                pages[stream_id] = recent
        return self._stream_request_stream_events(
            stream_id=stream_id,
            request_id=request_id,
            complete=not (limited and origin),
            history_limited=limited,
            foreground=admission is not None and not origin and before_daemon_seq is None,
            limit=effective_limit,
            before_daemon_seq=before_daemon_seq,
            page_size=page_size,
            client_kind=connection.client_kind if connection is not None else "unknown",
            **({"generation": history_generation} if recovered_history else {}),
            **({"origin_auth": origin_auth} if origin_auth is not None else {}),
        )

    _on_request_stream_events.takes_operator_admission = True

    async def _work_lane_history_readable(self, msg: dict[str, Any], stream_id: str,
                                          auth: dict[str, Any]) -> bool:
        """Work lanes D4: a closed visible chat of a first-class lane, for operator clients only.

        The pointer validator is re-applied now, so a pointer that became a
        hidden, protected or backend seat is refused rather than served.
        """
        generation = msg.get("generation")
        if (self.store is None or self.work_lanes is None or not isinstance(generation, str) or not generation
                or not auth.get("operator_authenticated") or auth.get("scoped_principal")
                or auth.get("dot_principal")
                or self._scoped_stream_for(msg.get("_client_websocket")) is not None):
            return False
        composite = self.assistant_composite
        env_binding = composite._env_binding() if composite is not None else None
        return await self.store.work_lane_history_readable(stream_id, generation, env_binding)

    async def _stream_request_stream_events(
        self,
        *,
        stream_id: str,
        request_id: Any,
        limit: int,
        before_daemon_seq: int | None,
        page_size: int,
        generation: str | None = None,
        client_kind: str = "unknown",
        origin_auth: dict[str, Any] | None = None,
        complete: bool = True,
        history_limited: bool = False,
        foreground: bool = False,
    ) -> Any:
        """Walk a bounded cursor page at a time, yielding wire-ready frames."""
        remaining = limit
        cursor = before_daemon_seq
        sent_frame = False
        sent_chunks = False
        origins_incomplete = False
        request_started = _monotonic()
        # Streaming continues after dispatch has closed the original request.
        timing = RequestTiming(foreground_reads=foreground)
        pages = events = wire_bytes = 0
        frame_s = 0.0
        # Every success frame is labelled with the lifecycle the first page's
        # snapshot read; each later page must read that same lifecycle.
        lifecycle: tuple[Any, str] | None = None

        async def read_page(query_limit):
            nonlocal lifecycle
            token = request_timing.set(timing)
            try:
                rows = await self.store.fetch_session_event_page(
                    stream_id, before_daemon_seq=cursor, limit=query_limit, history=True,
                    **({"generation": generation} if generation is not None else {}),
                )
            finally:
                request_timing.reset(token)
            if hasattr(rows, "session_generation"):
                read = (rows.session_created_at, rows.session_generation)
                if lifecycle is None:
                    lifecycle = read
                elif read != lifecycle:
                    raise RuntimeError("request_stream_events session lifecycle changed")
            return rows

        async def assemble(page, *, force_chunks):
            nonlocal frame_s
            started = _monotonic()
            try:
                return await asyncio.to_thread(_assemble_event_frames, page, request_id=request_id,
                                               stream_id=stream_id, force_chunks=force_chunks, complete=complete,
                                               history_limited=history_limited,
                                               thread_origins_incomplete=origins_incomplete,
                                               session_generation=lifecycle[1] if lifecycle else None)
            finally:
                frame_s += _monotonic() - started

        try:
            if limit <= 0 or page_size <= 0:
                await read_page(0)
            while remaining > 0 and page_size > 0:
                quota = min(page_size, remaining)
                query_limit = quota + (1 if remaining > quota else 0)
                rows = await read_page(query_limit)
                has_more = remaining > quota and len(rows) > quota
                page = rows[-quota:] if has_more else rows[:quota]
                if not page:
                    break

                _page_composite = self._composite_for(stream_id)
                if _page_composite is not None:
                    page = await _page_composite.enrich_events(page)
                page = [_strip_unread_raw_copies(_strip_thread_origin_facts(event)) for event in page]
                prefix, suffix = _event_frame_parts(
                    frame_type="request_stream_events.chunk", request_id=request_id,
                    stream_id=stream_id, complete=False,
                    session_generation=lifecycle[1] if lifecycle else None)
                budget = STREAM_EVENTS_FRAME_BUDGET_BYTES - len(prefix) - len(suffix)
                if self.hooks.annotate_history is not None:
                    page = _keep_whole(page, await self.hooks.annotate_history(stream_id, page), budget)
                ledger = getattr(self, "thread_ledger", None)
                read_origins = getattr(ledger, "read_assistant_thread_origins", None)
                check_origins = getattr(ledger, "assistant_thread_origins_authorized", None)
                if (origin_auth is not None and _page_composite is not None
                        and _page_composite is self.assistant_composite and callable(read_origins)
                        and callable(check_origins)):
                    annotated = await read_origins(stream_id, page, origin_auth)
                    if annotated is None:
                        origins_incomplete = True
                    else:
                        page = _keep_whole(page, annotated, budget)
                        origins_incomplete |= any(a is not b for a, b in zip(page, annotated))
                frames = await assemble(page, force_chunks=sent_chunks or has_more)
                # The assembler emits the newest chunk first, preserving order
                # within each frame. Check after encoding every decorated frame.
                unconsumed = len(page)
                for frame in frames:
                    start = unconsumed - frame.event_count
                    if callable(check_origins) and any(
                            isinstance(event.get("raw"), dict) and "thread_origin" in event["raw"]
                            for event in page[start:unconsumed]):
                        frame = _check_frame_origins(replace(
                            frame, origin_guard=lambda: check_origins(stream_id, origin_auth)))
                    unconsumed = start
                    sent_frame = True
                    if frame.frame_type == "request_stream_events.chunk":
                        sent_chunks = True
                    yield frame
                    events += frame.event_count
                    wire_bytes += frame.wire_bytes
                pages += 1

                remaining -= len(page)
                if not has_more:
                    break
                next_cursor = page[0].get("daemon_seq")
                if (
                    not isinstance(next_cursor, int)
                    or isinstance(next_cursor, bool)
                    or (cursor is not None and next_cursor >= cursor)
                ):
                    raise RuntimeError("request_stream_events cursor did not advance")
                cursor = next_cursor

            if sent_chunks or not sent_frame:
                terminal = await assemble([], force_chunks=False)
                yield terminal[0]
                wire_bytes += terminal[0].wire_bytes
        except Exception as exc:
            log.exception("request_stream_events failed stream_id=%s", stream_id)
            error = await asyncio.to_thread(_encoded_stream_events_error, request_id, str(exc))
            yield error
            wire_bytes += error.wire_bytes
        finally:
            timing.closed = True
            request_hash = hashlib.sha256(json.dumps(request_id).encode()).hexdigest()[:16]
            log.info("wire_history_timing %s", json.dumps({
                "request_hash": request_hash, "client_kind": client_kind, "pages": pages,
                "events": events, "bytes": wire_bytes, "frame_ms": round(frame_s * 1000, 3),
                "elapsed_ms": round((_monotonic() - request_started) * 1000, 3),
                **timing.fields(),
            }, separators=(",", ":")))

    def _admission_snapshot(self) -> dict[str, Any]:
        """Current holders only; no await, request data, raw identities or history."""
        now = _monotonic()

        def principal_id(principal):
            return hashlib.blake2s(repr(principal).encode("utf-8"),
                                   key=self._admission_diag_key, digest_size=12).hexdigest()

        def verbs(credits):
            result = {}
            for credit in credits:
                row = result.setdefault(credit.verb, {"count": 0, "oldest_age_ms": 0})
                row["count"] += 1
                row["oldest_age_ms"] = max(row["oldest_age_ms"],
                    max(0, int((now - credit.started) * 1000)))
            return result

        pools = {}
        for name, pool in self._admission_pools.items():
            credits = list(pool.credits.values())
            connections = {}
            principals = {}
            for credit in credits:
                connections.setdefault(credit.websocket, []).append(credit)
                principals.setdefault(credit.principal, []).append(credit)
            connection_rows = [dict(
                connection_id=held[0].connection_id, active=websocket in self._client_send_locks,
                principal_ids=sorted({principal_id(c.principal) for c in held}),
                tasks=len(held), bytes=sum(c.size for c in held), held_verbs=verbs(held),
            ) for websocket, held in connections.items()]
            principal_rows = [dict(
                principal_id=principal_id(principal),
                kind=principal[0] if principal[0] in {"seat", "service", "credential", "shared"} else "unknown",
                connection_ids=sorted({c.connection_id for c in held}),
                tasks=len(held), bytes=sum(c.size for c in held), held_verbs=verbs(held),
            ) for principal, held in principals.items()]
            pools[name] = dict(
                usage={"tasks": pool.total[0], "bytes": pool.total[1]},
                limits={axis: {"tasks": pool.limits[i], "bytes": pool.limits[i + 3]}
                        for i, axis in enumerate(("global", "connection", "principal"))},
                held_verbs=verbs(credits),
                connections=sorted(connection_rows, key=lambda r: r["connection_id"]),
                principals=sorted(principal_rows, key=lambda r: r["principal_id"]),
            )
        return {"schema": 1, "subsystem": "admission",
                "bug_ref": "spec_pentacle__admission_observability_web_shared_credits_2026_10",
                "connections": {"count": self._admission_connections,
                                "limit": self._admission_connection_limit},
                "pools": pools}

    async def _on_daemon_stats(self, _msg: dict[str, Any]) -> dict[str, Any]:
        from managed_logs import status as managed_log_status
        lifecycle = None
        snapshot = getattr(self.lifecycle, "snapshot", None)
        if callable(snapshot):
            lifecycle = await snapshot()
        stats = {
            "unsupported_in_v2": self._unsupported_stats_snapshot(),
            "seat_tokens": self.token_telemetry.snapshot(),
            "edit_gate": dict(self.edit_gate.counts) if self.edit_gate else {},
            "admission": self._admission_snapshot(),
        }
        boot_queue_depths = getattr(self.spawnctl, "boot_queue_depths", None)
        if callable(boot_queue_depths):
            stats["boot_queue_depth"] = boot_queue_depths()
        if lifecycle is not None:
            stats["lifecycle"] = lifecycle
        managed = managed_log_status()
        if managed is not None:
            stats["managed_logs"] = managed
        return {
            "type": "daemon.stats.ok",
            "stats": stats,
        }

    async def _on_reconcile_status(self, msg: dict[str, Any]) -> dict[str, Any]:
        if self.reconciler is None:
            raise VerbError("unsupported_in_v2", "reconciler is not configured")
        requested = msg.get("host")
        host = str(requested).strip() if isinstance(requested, str) and requested.strip() else None
        payload = await self.reconciler.status(host=host)
        return {"type": "reconcile.status.ok", **payload}

    async def _on_close(self, msg: dict[str, Any], *, retry_self_close: bool = False) -> dict[str, Any]:
        if "progeny_stream_id" in msg:
            log.info("close refused subsystem=sessions "
                     "bug_ref=spec_pentacle__remote_self_close_progeny_2026_09 "
                     "reason=close_progeny_unsupported")
            raise VerbError(
                "close_progeny_unsupported",
                "close --progeny is unsupported; use spawn --handoff for succession. "
                "The session has not been closed.",
            )
        host, name = await self.sessions.resolve(msg)
        target_stream_id = f"{host}:{name}"
        raw_expected_generation = msg.get("expected_generation")
        if raw_expected_generation is None:
            expected_generation: str | None = None
        elif isinstance(raw_expected_generation, str) and raw_expected_generation.strip():
            expected_generation = raw_expected_generation.strip()
        else:
            raise VerbError(
                "expected_generation_invalid",
                "expected_generation must be a non-empty string when supplied",
            )
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        caller_stream_id = str(auth.get("stream_id") or "").strip()
        claimed_stream_id = str(msg.get("from_stream_id") or msg.get("actor_stream_id") or "").strip()
        operator_authenticated = bool(auth.get("operator_authenticated")
            and not auth.get("token_verified") and not auth.get("scoped_principal")
            and not auth.get("stream_id") and auth.get("operator_principal"))
        expired_self_close = False
        if auth.get("reason_code") == TOKEN_REASON_EXPIRED and self.store is not None:
            token = msg.get("stream_token")
            if isinstance(token, str) and token:
                try:
                    state = await self.store.stream_token_state(
                        hashlib.sha256(token.encode("utf-8")).hexdigest()
                    )
                except Exception:  # noqa: BLE001 - authorization stays fail-closed
                    state = None
                expired_self_close = (
                    isinstance(state, dict)
                    and str(state.get("stream_id") or "") == target_stream_id
                    and str(state.get("status") or "") != "open"
                    and not (claimed_stream_id and claimed_stream_id != target_stream_id)
                )
        if not bool(auth.get("token_verified")) and not expired_self_close and not operator_authenticated:
            self._log_close_unauthorized(auth)
            raise VerbError("close_unauthorized", "close requires a verified self or direct-parent caller")
        if expired_self_close:
            caller_stream_id = target_stream_id
        close_kind = "session_close"
        coordinator_authorized = False
        manager_generation: str | None = None
        if caller_stream_id == target_stream_id and self.sessions.assistant.front_desk_mode:
            binding = await self.store.lifecycle_authority_effective()
            if (binding.get("binding_stream_id"), binding.get("binding_generation")) == (
                    caller_stream_id, auth.get("session_generation")):
                target = await self.store.fetch_session(host, name)
                await self._manager_audit("close", msg, auth, target_stream_id,
                    str((target or {}).get("session_generation") or "") or None,
                    result="refused", refusal_code="front_desk_handoff_required")
                raise VerbError("front_desk_handoff_required", "the current front desk must hand off before closing itself")
        if caller_stream_id != target_stream_id:
            target = await self.store.fetch_session(host, name) if self.store is not None else None
            if not (
                caller_stream_id
                and isinstance(target, dict)
                and str(target.get("parent_stream_id") or "").strip() == caller_stream_id
            ):
                if operator_authenticated:
                    close_kind = "operator_close"
                elif await self.sessions.assistant.manager_holds(auth):
                    # The current FD binding (or legacy holder), fenced to the
                    # generation read now; every lifecycle fence and the
                    # principal are re-checked under the lifecycle and graph
                    # locks before any kill.
                    manager_generation = expected_generation or self._manager_target_generation(target)
                    close_kind = "manager_close"
                else:
                    # A seat token proves only that seat's identity. Visibility
                    # and a caller-supplied confirmation bit do not promote it
                    # into a connection-authenticated operator principal.
                    self._log_close_unauthorized(auth)
                    await self._manager_audit(
                        "close", msg, auth, target_stream_id,
                        str((target or {}).get("session_generation") or "") or None,
                        result="refused", refusal_code="close_unauthorized", actor_kind="seat")
                    raise VerbError(
                        "close_unauthorized",
                        "close requires a verified self, direct-parent, or authenticated operator",
                    )
            elif (self.sessions.assistant.front_desk_mode and not operator_authenticated
                  and await self.sessions.assistant.manager_holds(auth)):
                # The current FD closing its own child takes the one FD close
                # path; parentage never narrows FD-held authority or its fences.
                manager_generation = expected_generation or self._manager_target_generation(target)
                close_kind = "manager_close"
            else:
                coordinator_authorized = True
        claim_verified: str | None = None
        claim_mismatch: dict[str, Any] | None = None
        if isinstance(msg.get("ac_claim"), dict) and self.ledger is not None:
            claim_verified, claim_mismatch = await self.ledger.verify_ac_claim(msg["ac_claim"])
            await self.ledger._alert_claim_result(
                claim_verified, claim_mismatch,
                report_id=str(msg.get("report_id") or f"close:{target_stream_id}"),
                from_stream_id=target_stream_id,
            )
        if self.lane_rulings is not None and msg.get("_ruling_release") is not self.lane_rulings:
            target_row = await self.store.fetch_session(host, name)
            target_generation = str((target_row or {}).get("session_generation") or "")
            if target_generation and manager_generation is not None and target_generation != manager_generation:
                await self._manager_audit("close", msg, auth, target_stream_id, target_generation,
                                          result="refused", refusal_code="lifecycle_generation_mismatch")
                raise VerbError("lifecycle_generation_mismatch", "manager target generation changed before ruling")
            if target_generation:
                try:
                    ruling_hold = await self.lane_rulings.request_close(
                        msg, target_stream_id=target_stream_id,
                        target_generation=target_generation, auth=auth,
                    )
                except ValueError as exc:
                    raise VerbError(str(exc), str(exc)) from exc
                if ruling_hold is not None:
                    return ruling_hold
        defer_if_working = bool(msg.get("defer_if_working"))
        if expired_self_close:
            actor_kind, auth_kind = "expired_self", "expired"
        elif close_kind == "operator_close" and not coordinator_authorized:
            actor_kind, auth_kind = "operator", "operator_authenticated"
        elif close_kind == "manager_close":
            actor_kind, auth_kind = self.sessions.assistant.manager_kind, "token_verified"
        elif coordinator_authorized:
            actor_kind, auth_kind = "parent", "token_verified"
        else:
            actor_kind, auth_kind = "self", "token_verified"
        direct_self = actor_kind == "self" and msg.get("_ruling_release") is None
        requires_idle = bool(msg.get("requires_idle") or msg.get("reap"))
        if direct_self and not requires_idle:
            defer_if_working = True
        # A parent or front desk close with no explicit choice gets the busy
        # check; a literal `force` skips it. An explicit `defer_if_working` or
        # `reap`/`requires_idle` wins over `force`. Every unforced parent or
        # desk close is guarded. A released desk ruling always defers, so its
        # durable retry loop closes the seat once idle, whichever guard it chose.
        leader_close = coordinator_authorized or manager_generation is not None
        guard_choice = defer_if_working or requires_idle
        forced = leader_close and msg.get("force") is True and not guard_choice
        guarded = leader_close and not forced
        busy_guard = guarded and not guard_choice
        if guarded and msg.get("_ruling_release") is not None:
            defer_if_working = True
        # `closed_by` names the caller; an operator connection carries no seat
        # stream id, so fall back to its authenticated principal.
        closed_by = caller_stream_id or str(auth.get("operator_principal") or "")
        attribution = {
            "actor_kind": actor_kind,
            "closed_by": closed_by,
            "auth_kind": auth_kind,
            "peer": f"{auth.get('connection_client') or 'unknown'}/"
                    f"{auth.get('transport') or 'unknown'}",
            "request_id": str(msg.get("request_id") or ""),
            "defer_if_working": defer_if_working,
        }
        if manager_generation is not None:
            # Bind the request to the observed target generation. Initially
            # offline peers record retirement intent, never claimed death.
            expected_generation = manager_generation
        fd_instruction = bool(manager_generation is not None and self.sessions.assistant.front_desk_mode
                              and self.sessions.assistant.manager_request_code(msg) is None)
        # A parent may no longer skip the check with `operator_override`. A
        # forced legacy manager close is unguarded and keeps today's check.
        operator_override = (fd_instruction and forced) or (
            bool(msg.get("operator_override")) and operator_authenticated and manager_generation is None)
        requires_idle = requires_idle or manager_generation is not None or busy_guard
        # `Sessions` records "ran" only once its probe actually runs.
        attribution["busy_check"] = "forced" if forced else "skipped"
        admission_state: dict[str, bool] = {}
        close = functools.partial(
            self.sessions.close,
            host,
            name,
            str(msg.get("reason") or ""),
            expected_generation=expected_generation,
            close_kind=close_kind,
            explicit_request=True,
            requires_idle=requires_idle,
            operator_override=operator_override,
            operator_confirm=msg.get("operator_confirm") is True
            and manager_generation is None,
            defer_if_working=defer_if_working,
            audit_deferred=not retry_self_close,
            allow_absent_pane=bool(direct_self and auth.get("session_generation") and not requires_idle),
            attribution=attribution,
            front_desk_override=fd_instruction,
            guarded=guarded,
            operator_guard=guarded or direct_self,
            admission_guard=(
                (lambda row: self._seat_close_admission(auth, caller_stream_id, target_stream_id, row))
                if manager_generation is None and auth.get('token_verified')
                else None if manager_generation is None
                else lambda row: self._manager_close_admission(msg, host, name, row, manager_generation, auth,
                                                                admission_state=admission_state)
            ),
        )
        if manager_generation is None:
            result = await close()
        else:
            # The grant cannot change between the manager's admission, the kill
            # and its audit; a concurrent revoke/transfer waits for this close.
            # Once the lock is held the close and its outcome audit finish
            # together; a cancelled caller sees it only after the outcome row.
            async with self.sessions.assistant.authority_lock:
                result = await _finish_despite_cancel(self._manager_close_locked(
                    close, msg, auth, target_stream_id, manager_generation, admission_state))
        # A working pane refused via `defer_if_working` is an explicit,
        # non-error deferral (not a kill, not a generic failure) — intercept it
        # before the `already_closed` read below.
        if result.get("deferred"):
            generation = auth.get("session_generation")
            intent_saved = bool(direct_self and generation and not retry_self_close)
            if intent_saved:
                key = SELF_CLOSE_INTENT_PREFIX + json.dumps([target_stream_id, generation])
                await self.store.put(key, json.dumps({
                    "request_id": attribution["request_id"], "reason": str(msg.get("reason") or ""),
                }))
            return {
                "type": "close.deferred", "ok": False, "host": host,
                "session_name": name, "deferred": True,
                "reason": result.get("reason"), "session": result.get("session"),
                **({"intent_saved": True} if intent_saved else {}),
                **_claim_wire_fields(claim_verified, claim_mismatch),
            }
        # The close ladder replaced `close.degraded` (2026-08-05 ruling): a kill
        # that could not be verified is now either recovered to `close.ok`
        # (SIGKILL/carcass) or an honest `close.failed` with the row left open —
        # local (no deliverable signal) and remote (`ssh_unreachable`) alike.
        if busy_guard and result.get("fenced"):
            raise VerbError(
                "operator_waiting" if result.get("fence_cause") == "operator_waiting" else "session_working",
                f"{result.get('reason')} To close it anyway, repeat the close with --force.",
                host=host, session_name=name,
                **{k: result[k] for k in (
                    "fence_cause", "capture_liveness", "working", "working_label", "retry_when") if k in result},
            )
        if result.get("failed"):
            return {
                "type": "close.failed", "ok": False, "host": host, "session_name": name,
                "error_code": "close_failed", "error": result.get("reason"),
                "reason": result.get("reason"), "session": result.get("session"),
                **{k: result[k] for k in (
                    "fenced", "fence_cause", "capture_liveness", "working",
                    "working_label", "retry_when") if k in result},
            }
        # `already_closed` is still a non-error reply: a repeated close succeeds.
        kind = "close.already_closed" if result["already_closed"] else "close.ok"
        if result.get("reap_status") == "deferred_host_offline" and not result.get("replayed"):
            deferred = await self.store.get_deferred_reap(target_stream_id)
            if deferred:
                await self.sessions.surface_offline_close(self.notify, deferred)
        return {
            "type": kind, "ok": True, "host": host, "session_name": name,
            "already_closed": result["already_closed"], "session": result.get("session"),
            "reap_status": result.get("reap_status", "unknown"),
            "warnings": result.get("warnings", []),
            **_claim_wire_fields(claim_verified, claim_mismatch),
        }

    def _on_proven_turn_trigger(self, stream_id: str) -> None:
        self._self_close_turn_ended(stream_id)
        if self._turn_end_closing or stream_id in self._thread_status_turns:
            return
        ledger = getattr(self, "thread_ledger", None)
        seat = self.sessions.get(stream_id)
        if not ledger or not ledger.available or not seat or not seat.get("session_generation"):
            return
        observed_start = self.sessions.consume_status_turn_start(stream_id, seat["session_generation"])
        if observed_start is None:
            return
        try:
            task = asyncio.get_running_loop().create_task(ledger.proven_turn_ended(stream_id, seat["session_generation"],
                observed_start, time.time()))
        except RuntimeError:
            return
        self._thread_status_turns[stream_id] = task
        task.add_done_callback(lambda _task: self._thread_status_turns.pop(stream_id, None))

    def _self_close_turn_ended(self, stream_id: str) -> None:
        """Run a stream's saved self-close as its turn ends; the sweep stays the backup."""
        if self._turn_end_closing or stream_id in self._turn_end_closes:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._retry_stream_self_close(stream_id))
        except RuntimeError:  # no loop (synchronous caller): the sweep handles it
            return
        self._turn_end_closes[stream_id] = task
        task.add_done_callback(lambda _task: self._turn_end_closes.pop(stream_id, None))

    async def _retry_stream_self_close(self, stream_id: str) -> None:
        try:
            intents = await self.store.self_close_intents()
            for key, value in intents:
                try:
                    intent_stream = json.loads(key.removeprefix(SELF_CLOSE_INTENT_PREFIX))[0]
                except (ValueError, TypeError, LookupError, RecursionError):
                    continue  # the sweep settles a malformed key
                if intent_stream == stream_id:
                    await self._retry_self_close_intent(key, value)
            await self._retry_archive_closes(stream_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("turn-end self-close retry failed")

    async def _retry_archive_closes(self, stream_id: str | None = None) -> None:
        """Close agents whose thread was archived while they were busy."""
        ledger = getattr(self, "thread_ledger", None)
        if ledger and ledger.available:
            await ledger.retry_archive_closes(stream_id)

    async def _retry_self_close_intent(self, key: str, value: str) -> None:
        try:
            parts = json.loads(key.removeprefix(SELF_CLOSE_INTENT_PREFIX))
            if not isinstance(parts, list) or not all(isinstance(part, str) and part for part in parts):
                raise ValueError("invalid self-close intent key")
            stream_id, generation = parts
            host, name = stream_id.split(":", 1)
            if not host or not name:
                raise ValueError("invalid self-close stream ID")
        except (ValueError, RecursionError):
            await self.store.settle_self_close_intent(key, value)
            return
        actor = (stream_id, generation)
        try:
            await self.store.require_current_actor(*actor)
            actor_reset = host_transfer.actor_context.set(actor)
            try:
                async with self.host_transfer.actor_lock(actor):
                    await self.store.require_current_actor(*actor)
                    if await self.store.get(key) != value:
                        return  # a racing retry already settled or replaced this intent
                    intent = json.loads(value)
                    reply = await self._on_close({
                        "type": "close", "host": host, "session_name": name,
                        "request_id": intent["request_id"], "reason": intent["reason"],
                        "expected_generation": generation, "defer_if_working": True,
                        "_auth_context": {"token_verified": True, "stream_id": stream_id,
                                          "session_generation": generation},
                    }, retry_self_close=True)
            finally:
                host_transfer.actor_context.reset(actor_reset)
        except (VerbError, host_transfer.TransferError) as exc:
            reply = {"type": "close.error", "error_code": exc.code, "error": str(exc)}
        except Exception:  # recovery settles an unexpected route error
            log.exception("deferred self-close replay failed")
            reply = {"type": "close.error", "error_code": "internal_error"}
        code = reply.get("error_code")
        if reply["type"] == "close.deferred" or code in {"authority_prepared", "work_observation_changed"}:
            return
        if reply["type"] in {"close.ruling_refused", "close.ruling_release_blocked"}:
            code = reply["type"]
        refusal = f"{code}: {reply.get('error') or reply.get('reason') or code}" if code else None
        await self.store.settle_self_close_intent(key, value, refusal=refusal)

    async def _seat_close_admission(self, auth, caller, target, row):
        # Runs after acquiring the target lifecycle and graph locks, directly
        # before termination. Admission-time parentage is only an observation.
        if (row or {}).get('status') == 'closed':
            return  # Receipt-only repeat; no termination or authority effect.
        try:
            generation = auth.get('session_generation')
            if not generation:  # legacy daemon-internal calls have no socket generation
                current = await self.store.fetch_session(*caller.split(':', 1))
                generation = (current or {}).get('session_generation')
            await self.store.require_current_actor(caller, generation)
        except host_transfer.TransferError as exc:
            raise VerbError(exc.code, str(exc)) from exc
        if caller != target and (row or {}).get('parent_stream_id') != caller:
            raise VerbError('close_unauthorized', 'caller no longer owns this child')

    async def _manager_close_locked(
        self, close: Callable[[], Awaitable[dict[str, Any]]], msg: dict[str, Any], auth: dict[str, Any],
        target_stream_id: str, generation: str, admission_state: dict[str, bool],
    ) -> dict[str, Any]:
        try:
            result = await close()
        except Exception as exc:
            if admission_state.get("admitted"):
                try:
                    await self._manager_audit("close", msg, auth, target_stream_id, generation,
                        result="error", refusal_code=str(getattr(exc, "code", "close_exception"))[:200])
                except Exception:
                    log.exception("manager close outcome audit failed after admitted exception")
            raise
        if result.get("replayed"):
            return result
        closed_now = not (result.get("failed") or result.get("deferred")
                          or result.get("already_closed") or result.get("stale_generation"))
        await self._manager_audit(
            "close", msg, auth, target_stream_id, generation,
            result="applied" if closed_now else "refused",
            refusal_code=None if closed_now else str(result.get("reason") or "close_not_applied")[:200],
        )
        return result

    async def _manager_audit(self, action: str, msg: dict[str, Any], auth: dict[str, Any],
                             target: str, generation: str | None, *, result: str,
                             refusal_code: str | None = None, actor_kind: str | None = None) -> str | None:
        """Audit a lifecycle action under the policy revision current at write time.

        Only the server-verified seat identity is recorded, never wire claims.
        """
        actor_kind = actor_kind or self.sessions.assistant.manager_kind
        revision = (await self.store.lifecycle_authority_current())["revision"]
        return await lifecycle_authority.append_audit(
            self.store,
            action=f"manager_{action}", actor_kind=actor_kind,
            actor_identity=str(auth.get("stream_id") or "") or None,
            actor_generation=auth.get("session_generation"), target_stream_id=target,
            target_generation=generation, old_revision=revision, new_revision=revision,
            new_parent_stream_id=(msg.get("new_parent_stream_id") if action == "reparent" else None),
            reason=msg.get("reason"), request_id=msg.get("request_id"),
            result=result, refusal_code=refusal_code,
        )

    @staticmethod
    def _manager_target_generation(target: dict[str, Any] | None) -> str:
        return str((target or {}).get("session_generation") or "") or "unknown"

    async def _manager_lifecycle_fences(
        self, action: str, msg: dict[str, Any], host: str, name: str,
        target: dict[str, Any] | None, auth: dict[str, Any], expected_generation: str,
    ) -> None:
        """Check manager authority, target generation and child preservation."""
        sid = f"{host}:{name}"
        generation = str((target or {}).get("session_generation") or "") or None
        code = None
        if not await self.sessions.assistant.manager_holds(auth):
            code = "authority_holder_required"
        elif target is None:
            code = "lifecycle_target_unavailable"
        elif generation != expected_generation:
            code = "lifecycle_generation_mismatch"
        elif action == "close" and target.get("status") == "closed":
            return  # Receipt only; Sessions keeps generation-fenced repeat semantics.
        if code is None:
            desk_close = action == "close" and self.sessions.assistant.front_desk_mode
            children = [] if desk_close else await self.sessions._live_children(sid)
            pending = await self.sessions._pending_child_spawns(sid)
            code = await self.sessions.assistant.manager_fences(
                target, generation, msg, children=children, pending_spawns=pending,
                allow_unavailable=action == "close", allow_protected=desk_close)
        if code is not None:
            await self._manager_audit(action, msg, auth, sid, generation, result="refused", refusal_code=code)
            raise VerbError(code, f"manager {action} refused: {code}")

    async def _manager_close_admission(
        self, msg: dict[str, Any], host: str, name: str, row: dict[str, Any] | None,
        expected_generation: str, auth: dict[str, Any], *, admission_state: dict[str, bool],
    ) -> None:
        await self._manager_lifecycle_fences("close", msg, host, name, row, auth, expected_generation)
        if (row or {}).get("status") == "closed":
            return
        hook = self.store.front_desk_close_custody
        if (self.sessions.assistant.front_desk_mode
                and (not callable(hook) or inspect.iscoroutinefunction(hook))):
            await self._manager_audit("close", msg, auth, f"{host}:{name}", expected_generation,
                                      result="refused", refusal_code="close_custody_unavailable")
            raise VerbError("close_custody_unavailable", "front-desk close custody hook unavailable")
        # Durable attribution precedes the effect: an audit failure refuses the close.
        code = await self._manager_audit("close", msg, auth, f"{host}:{name}", expected_generation,
                                         result="admitted")
        if code:
            raise VerbError(code, f"manager close refused: {code}")
        admission_state["admitted"] = True

    async def _on_assistant_lifecycle(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Inspect lifecycle authority or request designation or revocation."""
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        action = str(msg.get("action") or "")
        if action == "inspect":
            if not (auth.get("operator_authenticated") or auth.get("token_verified") or (auth.get("peer_loopback") and auth.get("local_admin_verified"))):
                raise VerbError("authentication_required", "lifecycle inspect requires an authenticated caller")
            reply = {"type": "assistant.lifecycle.ok", "action": "inspect",
                     "effective": await self.store.lifecycle_authority_effective(),
                     "grant": await self.store.lifecycle_authority_current(),
                     "audit": await self.store.lifecycle_authority_audit_rows(limit=20)}
            target = str(msg.get("target_stream_id") or "").strip()
            if ":" in target:
                reply["target"] = await self.store.lifecycle_authority_target(
                    target, self.sessions.assistant.role)
            return reply
        if action == "transfer":
            raise VerbError("authority_transfer_disabled", "Use a phone-approved designation to change holders")
        if action not in lifecycle_authority.ACTIONS:
            raise VerbError("invalid_request", "action must be designate, revoke or inspect")
        if msg.get("emergency"):
            if action != "revoke" or not auth.get("peer_loopback") or not auth.get("local_admin_verified"):
                raise VerbError("emergency_local_only", "Emergency revoke requires the local admin token on loopback")
            if msg.get('retire_fd_generation') is True:
                if auth.get('token_verified'):
                    raise VerbError('emergency_local_only','Use the independently authenticated local-admin channel')
                composite = self._composite_for_message(msg)
                if composite is None:
                    raise VerbError('transfer_composite_unavailable','FD composite is required')
                msg = {**msg,'_transfer_binding':{'name':composite.env_config.name,'env_binding':composite._env_binding()}}
                from contextlib import AsyncExitStack
                async with AsyncExitStack() as stack:
                    await stack.enter_async_context(self.host_transfer.actor_lock((msg.get('target_stream_id'),msg.get('target_generation'))))
                    await stack.enter_async_context(self.sessions.assistant.authority_lock)
                    await stack.enter_async_context(self.sessions._graph_lock)
                    try:
                        receipt = await _finish_despite_cancel(self.store.lifecycle_authority_mutate(msg,
                            {**auth,'operator_authenticated':True,'operator_principal':'operator:local-admin',
                             'token_verified':False,'_emergency_verified':True}, self.sessions.assistant.role))
                    except lifecycle_authority.AuthorityError as exc:
                        raise VerbError(exc.code, str(exc)) from exc
                return {'type':'assistant.lifecycle.ok','action':action,'receipt':receipt}
            try:
                async with self.sessions.assistant.authority_lock:
                    receipt = await _finish_despite_cancel(self.store.lifecycle_authority_mutate(
                        msg, {**auth, "operator_authenticated": True,
                              "operator_principal": "operator:local-admin", "token_verified": False,
                              "_emergency_verified": True}, self.sessions.assistant.role))
            except lifecycle_authority.AuthorityError as exc:
                raise VerbError(exc.code, str(exc)) from exc
            return {"type": "assistant.lifecycle.ok", "action": action, "receipt": receipt}
        if msg.get('retire_fd_generation') is True:
            raise VerbError('emergency_local_only','FD retirement requires authenticated local-admin emergency revoke')
        # Cached socket trust never authorizes a lifecycle effect.
        result = await self._on_consent({**msg, "type": "consent.request", "action": f"lifecycle.{action}"})
        return {**result, "type": "assistant.lifecycle.ok", "action": action}

    async def _on_consent(self, msg: dict[str, Any]) -> dict[str, Any]:
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        verb = str(msg.get("type") or "")
        msg = {**msg, "_daemon_host": self.local_host,
            '_online_mobile_credentials': [trust.credential_id for peer,trust in self._connection_trust.items()
                if trust.client_kind == 'pentacle-mobile' and self._operator_authenticated(peer)
                and self._client_identities.get(peer) == 'pentacle-mobile'] }
        async def finish() -> dict[str, Any]:
            if verb == "consent.approve":
                result = await self.store.consent_approve_and_mutate(
                    msg, auth, self.operator_credential_registry, self.sessions.assistant.role)
            else:
                result = await self.store.consent_operation(
                    verb, msg, auth, self.operator_credential_registry, self.sessions.assistant.role)
            if result.get('intent') or result.get('offer'):
                await self._publish_consent()
            if auth.get('connection_client') != 'pentacle-mobile' or auth.get('token_verified'):
                if result.get('intent'): result['intent'].pop('audience_key_ids', None)
                result.pop('challenge', None)
            return {"type": f"{verb}.ok", **result}
        try:
            async with self.sessions.assistant.authority_lock:
                # Store submission is a completion boundary. Cancellation must
                # not release authority_lock while its worker can still commit.
                return await _finish_despite_cancel(finish())
        except (consent.ConsentError, lifecycle_authority.AuthorityError) as exc:
            if getattr(exc, 'security_notice', None): await self._publish_consent()
            raise VerbError(exc.code, str(exc)) from exc

    async def _consent_notifications_for_msg(self, msg):
        websocket = msg.get('_client_websocket')
        auth = await self._auth_context(websocket, {}) if websocket is not None else msg.get('_auth_context', {})
        return await self.store.consent_notifications(auth, self.operator_credential_registry)

    async def _publish_consent(self):
        for websocket in tuple(self._clients):
            if 'notification' in self._client_exclude_event_types.get(websocket, ()):
                continue
            records = await self._consent_notifications_for_msg({'_client_websocket': websocket})
            sent = self._consent_sent.setdefault(websocket, {})
            present = {record['notification_id'] for record in records}
            for stale in set(sent) - present:
                sent.pop(stale, None)
            for record in records:
                identity = record['notification_id']
                digest = json.dumps(record, sort_keys=True, separators=(',', ':'))
                if sent.get(identity) != digest:
                    self._enqueue(websocket, 'notification', _encode_frame({'type': 'notification', 'notification': record}))
                    sent[identity] = digest
        await asyncio.sleep(0)

    async def start_consent(self) -> asyncio.Task:
        """Advertise enrollment only after every consent startup dependency works."""
        await self.store.consent_notifications()  # Store worker and consent tables are ready.
        await asyncio.to_thread(self.operator_credential_registry.load)
        await asyncio.to_thread(local_admin.initialize)
        self._consent_expiry_task = asyncio.create_task(self.consent_expiry_loop(), name="consent-expiry")
        return self._consent_expiry_task

    async def consent_expiry_loop(self) -> None:
        # Each timer's probe runs on the feature reader before authority_lock is taken, never under it.
        # Only a clear no within the bound skips the writer step, which asks the same probe again.
        # The loop keeps at most one probe outstanding: while a stalled one is pending, every timer is
        # unknown and runs its writer step without a read. Leaving the loop cancels that probe.
        probe_bound_s = 2.0
        outstanding: asyncio.Future | None = None

        async def has_work(probe) -> bool:
            nonlocal outstanding
            if outstanding is not None and not outstanding.done():
                return True
            read = outstanding = asyncio.ensure_future(self.store.read_feature(probe))
            read.add_done_callback(lambda done: done.cancelled() or done.exception())
            try:
                return await asyncio.wait_for(asyncio.shield(read), probe_bound_s) is not False
            except Exception:
                return True

        try:
            while True:
                await asyncio.sleep(1)
                try:
                    expired, jobs = [], []
                    if await has_work(self.store.consent_expire_probe):
                        async with self.sessions.assistant.authority_lock:
                            expired = await _finish_despite_cancel(self.store.consent_expire(self.operator_credential_registry, self.sessions.assistant.role))
                    if expired:
                        await self._publish_consent()
                    # Transport occurs outside authority_lock; no remote I/O holds admission.
                    if await has_work(self.store.consent_push_due_probe):
                        async with self.sessions.assistant.authority_lock:
                            jobs = await _finish_despite_cancel(self.store.consent_push_due(self.operator_credential_registry, self.sessions.assistant.role))
                    import consent_push
                    for job in jobs:
                        outcome = await consent_push.send(job)
                        await self.store.consent_push_finish(job, outcome)
                except Exception:
                    log.exception("consent expiry failed", extra={"subsystem": "consent", "bug_ref": "mobile_faceid_privileged_consent_2026_09"})
        finally:
            if outstanding is not None:
                outstanding.cancel()

    @staticmethod
    def _log_close_unauthorized(auth: dict[str, Any]) -> None:
        client_kind = str(auth.get("connection_client") or "unknown")
        if client_kind not in operator_auth.CLIENT_KINDS:
            client_kind = "unknown"
        transport = str(auth.get("transport") or "unknown")
        if transport not in {"legacy", "v2"}:
            transport = "unknown"
        log.warning(
            "close_unauthorized client_kind=%s transport=%s operator_trusted=%s",
            client_kind,
            transport,
            bool(auth.get("operator_trusted")),
        )
