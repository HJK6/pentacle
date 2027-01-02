"""spawnctl.py - spawn, await-spawn, receipt-confirmed brief delivery.

Contract (v2_design.md module table):
  owns: spawn/await-spawn, receipt-confirmed brief delivery, crash-intent
        identity and settlement.
  notes: **boot-readiness gate only** (B1: provider CLI up and accepting input,
         else the brief lands in a shell) - distinct from turn-idleness
         watching, which stays banned (ledger req 1). Explicit receipt event;
         no evidence-tuple machinery.

Binding requirements:
  - Human-equivalent injection (ledger req 1): send straight into the pane and
    let the provider CLI's own input queue handle an active turn. One atomic
    bracketed-paste + Enter, no stray control sequences, no multi-chunk sends.
    Receipt = observed echo in the pane/transcript. Daemon-side
    wait-for-idle/readiness gating is BANNED.
  - B6 urgent interrupt: sender-chosen `--urgent` = one Escape then the
    message. The sender decides; no daemon turn-heuristics.
  - B3: the spawn envelope carries the declared env + caller identity; the
    `_validate_environment`-style boot check stays.
  - The spawn receipt echoes the effective model/profile at launch (arm (a) of
    the removed Codex runtime guard).
  - Reserved stream-id fencing is enforced via `sessions.py` (ledger req 4).

**No autonomous agent-spawning remediation** (spec constraint 3): nothing here
may be triggered by a daemon-internal failure signal.

"""

from __future__ import annotations

from copy import deepcopy
from store_qa import QaError

import sys
from pathlib import Path

# `_shared` is the fleet-wide module beside this service; put the services root
# on sys.path BEFORE importing it so a fresh `import spawnctl` works without a
# caller-provided PYTHONPATH (test_public_host_configuration imports it fresh).
SERVICES_ROOT = str(Path(__file__).resolve().parents[1])
if SERVICES_ROOT not in sys.path:  # `_shared` is the fleet-wide module, never a v2 copy
    sys.path.insert(0, SERVICES_ROOT)

from _shared.spawn_objective import derived_objective, resolve_objective
from _shared.wip_cap import check_lead_spawn
from _shared.specs_service import spec_resolution_view, SpecResolutionUnavailable  # noqa: E402

import assistant_restore
import qa_dispatch
import store_lifecycle_authority as lifecycle_authority

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
import tmux_transport
import spawn_creation
import handoff as handoffs
import hashlib
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Awaitable, Callable, NamedTuple

from boot_ready import (
    CLAUDE_QUESTIONS,
    CODEX_SIGN_IN_REQUIRED,
    NEEDS_PERSON,
    codex_sign_in_visible,
    start_help,
    CODEX_RESET_BLOCKED,
    READY_PREDICATES,
    SUBMIT_PREDICATES,
    claude_tui_readiness,
    codex_reset_interstitial_visible,
    codex_tui_readiness,
    redacted_boot_screen,
)
from prockill import ProcessTableUnavailable, canonical_start, process_records, process_tree
from session_names import is_ephemeral_probe_session
from commit_wake import reply_scope
from sessions import VerbError
from seat_token_telemetry import SeatTokenTelemetry
from submission_events import (
    DurableUserEventProof,
    EventProof,
    EventWatermark,
    PROOF_FAST_WAIT_S,
    PROOF_TERMINAL_BOUND_S,
    SPAWN_SUBMISSION_PROOF_BOUND_S,
    REMOTE_EVENT_LOOKUP_BOUND_S,
)
from v2_runtime import iso_now

import launch
from cursor_admission import cursor_refusal


from _shared.spawn_profiles import (  # noqa: E402
    HANDOFF_TUPLE_FIELDS,
    SpawnProfileError,
    boot_limits,
    resolve_handoff,
    require_spawnable,
    resolve_fresh_spawn,
    resolve_spawn,
    validate_v2,
)
from store_specs import EXPLICIT_GRANTS  # noqa: E402
from work_attendance import CARRIED_KEYS, grant_class, settle_spawn_grants_conn, successor_grants_conn  # noqa: E402
from store import FeatureReadTimeout, StoreReadBusy, STREAM_TOKEN_HASH_VERSION, UNASSIGNED, carried_assignment, effective_assignment, normalize_spec_binding_provenance, normalize_spec_ids, spec_binding_source, SpecInputsUnavailable  # noqa: E402

log = logging.getLogger("chat_streamd_v2.spawnctl")

RESERVATION_TTL_S = 180.0
#: Shutdown bound for in-flight admitted spawns to write their interruption
#: outcome and release intent ownership while the store is still running.
# The drain's cap inside the daemon's one shutdown budget (shutdown_budget.py).
SHUTDOWN_SPAWN_DRAIN_S = 5.0
RESERVED_LIFECYCLE_ACTORS = frozenset({"daemon:scheduler"})
BOOT_READY_HARD_DEADLINE_S = 180.0
CREATION_PROBE_TIMEOUT_S = BOOT_READY_HARD_DEADLINE_S
# Remote proof performs capture, transcript, and liveness reads over SSH. Give
# those serialized transports three local receipt windows without adding a
# deployment knob; the Enter retry remains bounded to one attempt.
REMOTE_RECEIPT_TIMEOUT_FACTOR = 3.0

RESUME_PRESERVED_FIELDS = (
    "parent_stream_id", "handoff_from_stream_id", "role", "phase",
    "visibility", "spec_id", "spec_ids", "spec_resolution",
    "qualified_spec_ids", "spec_binding_provenance", "assigned_spec_id", "opened_by_host_id",
    "self_close_on_completion", "no_watch", "title", "objective",
    "objective_source", "harness_run_id", "claude_session_lineage",
)

class _DeliveredCodexResume(Exception):
    """Return a delivered operation from target resolution without starting admission."""

    def __init__(self, reply: dict[str, Any]):
        super().__init__()
        self.reply = reply


# The target host owns both the rollout and its device/inode namespace. A boot may
# renumber st_dev, never the inode: the rollout must lie on its account root's volume.
_CODEX_RESUME_PROBE = r"""
import json, os, stat, sys
from pathlib import Path

root, path = map(Path, sys.argv[1:3])
expected, inode = sys.argv[3:]
def probe():
    if not (root.is_absolute() and root == root.resolve() and path.is_relative_to(root)
            and path == path.resolve() and path.name.endswith("-" + expected + ".jsonl")):
        return "foreign", ""
    if not path.is_file():
        return "missing", ""
    candidates = root.glob("*/*/*/rollout-*-" + expected + ".jsonl")
    if list(candidates) != [path]:
        return "foreign", ""
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, str(info.st_ino)) != (root.stat().st_dev, inode):
            return "foreign", ""
        header = json.loads(handle.readline(1024 * 1024))
    meta = header.get("payload", {})
    if header.get("type") != "session_meta" or (meta.get("id") or meta.get("session_id")) != expected:
        return "foreign", ""
    cwd = meta.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return "invalid", ""
    return "ok", cwd

try:
    print(json.dumps(probe()))
except (OSError, ValueError, TypeError, AttributeError):
    sys.exit(1)
"""


_REMOTE_RESUME_PROBE = r"""
import glob, json, os, sys
projects_root, expected = sys.argv[1:3]
root = os.path.realpath(projects_root)
candidates = []
for candidate in glob.glob(os.path.join(root, '*', expected + '.jsonl')):
    path = os.path.realpath(candidate)
    try:
        inside = os.path.commonpath((root, path)) == root
    except ValueError:
        inside = False
    if inside and os.path.isfile(path):
        candidates.append(path)
result = {'state': 'missing', 'path': '', 'cwd': ''}
if len(candidates) > 1:
    result['state'] = 'ambiguous'
elif len(candidates) == 1:
    path = candidates[0]
    result.update({'state': 'foreign', 'path': path})
    try:
        identity_seen = False
        identity_valid = True
        resume_cwd = ''
        with open(path, 'r', encoding='utf-8') as handle:
            for _ in range(64):
                line = handle.readline(1048577)
                if not line or len(line) > 1048576:
                    break
                try:
                    record = json.loads(line)
                except (TypeError, ValueError):
                    continue
                identity = str(record.get('sessionId') or record.get('session_id') or '')
                if identity:
                    identity_seen = True
                    if identity != expected:
                        identity_valid = False
                        break
                record_cwd = str(record.get('cwd') or '')
                if not resume_cwd and identity == expected and os.path.isabs(record_cwd):
                    resume_cwd = os.path.realpath(record_cwd)
        if identity_seen and identity_valid and resume_cwd:
            slug = resume_cwd.replace('/', '-').replace('_', '-').replace('.', '-')
            bound_dir = os.path.realpath(os.path.join(root, slug))
            if os.path.dirname(path) == bound_dir:
                result.update({'state': 'ok', 'cwd': resume_cwd})
    except OSError:
        result['state'] = 'probe_failed'
print(json.dumps(result, separators=(',', ':')))
"""


class BootReadyOutcome(NamedTuple):
    ready: bool
    elapsed_s: float
    polls: int
    reason: str | None = None


def _boot_not_ready(message: str, observation: list[str], readiness_reason: str | None = None) -> VerbError:
    pane_text = observation[0] if observation else ""
    extra = {"readiness_reason": readiness_reason} if readiness_reason else {}
    return VerbError("boot_not_ready", message, last_screen=redacted_boot_screen(pane_text), **extra)


class TranscriptInconclusive(Exception):
    """The adoption expiry observation could not enumerate the provider
    transcript (ps or lsof failed before its allowance ran out): no evidence
    either way, so the observation is an error, never "no transcript"."""


def _enumeration_ran(tool: str, rc: int, stderr: str) -> bool:
    """The allowlist: an enumeration provably ran only on exit 0, or on lsof's
    documented no-match exit 1 with no diagnostic. Anything else (127, ssh
    255, any other exit, stderr diagnostics) could not enumerate."""
    return rc == 0 or (tool == "lsof" and rc == 1 and not stderr.strip())


class SpawnQueueTimeout(VerbError):
    """A Codex boot permit did not become available within its fixed budget."""

    def __init__(self, host: str, timeout_s: float) -> None:
        super().__init__("spawn_queue_timeout", f"Codex boot queue on {host} exceeded {timeout_s}s")
# Prompt-bearing spawns get one bounded second chance for boot/transport
# failures. A confirmed prompt submit failure is terminal after its Enter-only
# retry: starting another pane would duplicate the provider-side operation.
# A value of two means at most two total boot cycles.
PROMPT_SPAWN_RETRY_ATTEMPTS = 2
#: Rollback pane-kill retry budget. A single best-effort `kill-session` can time
#: out under the very load that slowed the boot, orphaning the pane we created
#: (3 codex orphans observed on the boot_not_ready flap). Retry+verify so a
#: transient tmux stall never strands a live TUI; a pane that survives every
#: attempt is left to the SessionReconciler (v2 never SIGKILLs blind).
ROLLBACK_KILL_ATTEMPTS = 3
ROLLBACK_KILL_RETRY_S = 0.3
# Stable, non-secret marker emitted by the remote-host Claude launch shim when its
# SSM/keychain prerequisite cannot establish an auth context.  This is a
# public SpawnCtl outcome code, not a shim-internal vocabulary.
AUTH_CONTEXT_FAILURE_MARKER = "provider_auth_context_unavailable:"
# Lane 5's remote-host shim uses this exact, non-secret artifact only for its
# failure prelude.  Its path never includes the raw stream id: a session name
# is operator-controlled text, so the agreed SHA-256 derivation is part of the
# cross-host contract, not an implementation detail.
AUTH_CONTEXT_MARKER_HOST = os.environ.get("PENTACLE_AUTH_CONTEXT_MARKER_HOST", "").strip()
AUTH_CONTEXT_MARKER_DIR = "/tmp/pentacle-auth-context"
AUTH_CONTEXT_MARKER_BYTES = b"provider_auth_context_unavailable\n"
AUTH_CONTEXT_MARKER_READ_BYTES = 64
AUTH_CONTEXT_MARKER_TIMEOUT_S = 5.0
#: How long a real-provider brief must stay PROVEN-unsubmitted (viewport shows
#: it in the active draft, or the transcript is located but lacks it) before the
#: receipt retries Enter once. Long enough that a healthy submit's in-flight
#: transcript write / viewport repaint lands first; short enough to recover the
#: race well inside tmux_transport.RECEIPT_TIMEOUT_S without duplicating the prompt body.
RESUBMIT_GRACE_S = 2.0
#: How long adoption re-checks for a provider transcript to appear before it
#: rules the agent never started (QA #16 FINAL / determinism item (a)). A live
#: pane that never creates a session log inside this window is `agent_never_started`.
ADOPTION_BOOT_DEADLINE_S = 20.0
NATIVE_TRUST_POLL_S = 2.0
#: The least time any adoption Store lookup is offered. A shorter grant would
#: time out a healthy read and look like an unreachable Store.
ADOPTION_MIN_EVENT_LOOKUP_S = 0.25
#: Stuck-detector allowance for the one transcript observation taken at boot
#: expiry, matching the per-command bound of the remote transcript probe.
ADOPTION_EXPIRY_TRANSCRIPT_OBSERVATION_S = 3.0
#: The creation-nonce environment variable injected into every spawned pane
#: (spec §D1). Readable off the live pane's process environment from the instant
#: the pane exists — the identity signal that survives the F1 crash window.
PANE_NONCE_ENV = "PENTACLE_SPAWN_NONCE"
#: Kept well under the narrowest pane we expect to meet (40 columns) so a
#: needle can never be longer than a single unwrapped row.

#: Path fragments of the provider CLIs' durable session logs (QA #16 ruling
#: upgrade). A submitted brief is a user message here — evidence that never
#: scrolls off or repaints, unlike a pane capture.
#:   claude: ~/.claude/projects/<project>/<session>.jsonl
#:   codex:  ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
class _PreparingQaStore:
    """Defer only this spawn's commission to its existing intent transaction."""
    def __init__(self, store):
        self.store = store

    def __getattr__(self, name):
        return getattr(self.store, name)

    async def qa_admit(self, **kwargs):
        prepared = await self.store.qa_admit(**kwargs, prepare_only=True)
        def commit(conn):
            try:
                return prepared(conn)
            except QaError as exc:
                raise VerbError(exc.code, str(exc), **exc.extra) from exc
        return commit


def _launch_payload(msg: dict[str, Any]) -> dict[str, Any]:
    """Keep routing bookkeeping out of the frozen payload checked at selection and admission."""
    if msg.get("_routing_comparison"):
        return {k: v for k, v in msg.items() if k not in {"_routing_comparison", "_routing_wire"}}
    if msg.get("_verified_continuation") is True and msg.get("_routing_continuity") is True:
        return {k: v for k, v in msg.items()
                if k not in {"_verified_continuation", "_routing_continuity", "_routing_wire"}}
    return msg


def _replay_eligible(recorded: dict[str, Any] | None) -> bool:
    """A key's record that an exact retry replays: the store's live/retained rule."""
    if recorded is None:
        return False
    prior = recorded["row"]
    return (recorded["kind"] == "terminal" or float(prior.get("expires_at") or 0) >= time.time()
            or bool(prior.get("tmux_created")) or prior.get("payload") is not None)


def authority_restore_request(msg: dict[str, Any]) -> bool:
    """The daemon's own authority restore (assistant_authority_restore.AuthorityRestore.step).

    It replaces a lost ruling authority; it neither starts nor adds work, so the
    lead WIP cap and parent spec inheritance do not apply. Wire ingress drops every
    `_` field and derives `_auth_context` from the connection (server._dispatch_inner),
    so only an in-process, service-authenticated restore can carry the mark."""
    auth = msg.get("_auth_context") or {}
    return bool(auth.get("service_authenticated") is True
                and auth.get("service_actor") == assistant_restore.SERVICE_ACTOR
                and msg.get("_authority_restore") is True)


def new_work_commission(msg: dict[str, Any], *, resume: bool) -> bool:
    """A2/R5: a token-verified agent commissioning new work, by operation only.

    Handoffs, resumes, host transfers, daemon fires and recovery keep continuity
    and are not new commissions; lane-linked execution still checks ownership.
    Operator chats without a seat token and anonymous
    loopback spawns (a known local bypass) are independent work. Seat operator
    elevation does not exempt a token-verified caller. Text is never inspected."""
    auth = msg.get("_auth_context") or {}
    if resume or msg.get("handoff") or msg.get("handoff_from_stream_id"):
        return False
    if auth.get("service_authenticated") or auth.get("ruled_release"):
        return False
    return bool(auth.get("token_verified"))


def front_desk_commission(msg: dict[str, Any], composite) -> bool:
    """The same current direct-primary stream/generation test on both entries."""
    auth = msg.get("_auth_context") or {}
    return bool(composite is not None and composite.enabled and composite.config.direct_primary
                and new_work_commission(msg, resume=msg.get("resume_session_id") is not None)
                and (auth.get("stream_id"), auth.get("session_generation")) ==
                    (composite.config.direct_primary_stream_id, composite.config.direct_primary_generation))


def front_desk_exemption(msg: dict[str, Any], composite) -> str | None:
    if not front_desk_commission(msg, composite):
        return None
    if str(msg.get("role") or "").lower() == "planner":
        return "planner"
    if not SpawnCtl._prompt_requested(msg) and not str(msg.get("command") or "").strip():
        return "promptless"
    return None


class _SpecBinding(dict):
    """Local checked-source evidence; never serialized into public bindings.

    ``spec_view`` is the sealed identity snapshot the binding resolved from and
    ``small_read`` the one small-item read made from it for this commission.
    """
    source_checks = ()
    spec_view = None
    small_read = None
    grant_reads = None


def _stored_option(conn: sqlite3.Connection, host: str, name: str) -> Any:
    row = conn.execute("SELECT no_connectors FROM sessions WHERE host=? AND session_name=?", (host, name)).fetchone()
    return row[0] if row is not None else 0


def _option_on(value: Any, stream_id: str) -> bool:
    """A stored `no_connectors` counts only as exactly 0 or 1 (or its decoded boolean)."""
    if type(value) in (bool, int) and value in (0, 1):
        return bool(value)
    raise VerbError("no_connectors_unreadable",
                    f"the stored no_connectors value of {stream_id} cannot be read; the start is refused")


def _needs_objective(msg: dict[str, Any]) -> bool:
    obj = msg.get("objective")
    return obj is None or (isinstance(obj, str) and not obj.strip())


def _one_spelling(msg: dict[str, Any]) -> dict[str, Any]:
    """The checked session id and the trimmed predecessor id, for every later reader of the request."""
    changed: dict[str, Any] = {}
    source = msg.get("handoff_from_stream_id")
    if isinstance(source, str) and source != source.strip():
        changed["handoff_from_stream_id"] = source.strip()
    if msg.get("resume_session_id") is not None:
        try:
            resumed = SpawnCtl._canonical_resume_id(msg["resume_session_id"])
        except VerbError:
            resumed = msg["resume_session_id"]  # refused at the resume, as before
        if resumed != msg["resume_session_id"]:
            changed["resume_session_id"] = resumed
    return {**msg, **changed} if changed else msg


def _ignore(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _ignore_async(*_args: Any, **_kwargs: Any) -> None:
    return None


@dataclass
class SpawnCtlHooks:
    """Facts spawn control just recorded; `main.attach_spawnctl_reactions` attaches
    the reactions. Each runs at its stage with the caller's await and handling."""
    on_spawn_refused: Callable[..., Awaitable[None]] = _ignore_async  # (exc, msg, host, name, role)
    on_token_staged: Callable[..., None] = _ignore  # (stream_id=, operation=)
    on_native_delivery_failed: Callable[..., Awaitable[None]] = _ignore_async
    on_authority_carried: Callable[..., Awaitable[None]] = _ignore_async  # (moved, successor, scheduled)
    #: (conn, message, now, *, host, session_name) -> the admitted canary or None, run inside the
    #: admitting store txn. Unwired, no upgrade canary is admitted under a hold.
    upgrade_canary_admits: Callable[..., Any] | None = None


class SpawnCtl:
    """spawn / await_spawn + receipt-confirmed brief delivery."""

    def __init__(
        self, store: Any, sessions: Any, tmux: tmux_transport.Tmux | None = None,
        default_command: str = "", machine: "launch.LocalMachine | None" = None,
        hosts: Any = None, prompt_blobs: Any = None, specs: Any = None,
        token_telemetry: SeatTokenTelemetry | None = None,
        owner_instance_id: str = "",
        submission_proof: Any = None,
    ) -> None:
        self.store = store
        self.sessions = sessions
        self.window_schedule = None
        #: QuestionGuard (question_guard.py), wired by main.
        self.question_guard = None
        #: StartThreads (start_threads.py), wired by main.
        self.start_threads = None
        #: thread_replace.Gate, wired by main.
        self.thread_gate = None
        self.assistant_model = None
        self.tmux = tmux or tmux_transport.Tmux(
            host=getattr(sessions, "local_host", ""), agents=getattr(store, "agents", None))
        self.default_command = default_command
        #: Durable ownership token (spec §D3/INV-2): this daemon instance's
        #: `DaemonLifecycle.instance_id`, stamped onto every reservation this
        #: run claims. Adoption is owner-gated — a reconcile pass adopts only a
        #: reservation whose owner is NOT this live instance, so it can never
        #: race a finishing in-process spawn (the durable replacement for the
        #: rejected candidate's in-memory `_active_spawn_keys` fence). Empty in
        #: the unit suite, where no concurrent SessionReconciler exists.
        self.instance_id = owner_instance_id
        #: Local machine profile for the tuple-path launch-command + env
        #: construction (item 1). None only for the explicit-`command` path
        #: (the smoke tier); a tuple spawn without it is `spawn_launch_unavailable`.
        self.machine = machine
        #: The probe pool + transport seam. When present, a spawn whose `host`
        #: is a peer is fenced behind `ensure_reachable` and driven over that
        #: peer's `tmux_for`. None keeps v2 localhost-only (the unit suite).
        self.hosts = hosts
        self.submission_proof = submission_proof or DurableUserEventProof(
            store, local_host=str(getattr(sessions, "local_host", "")),
        )
        #: BlobStore is injected by main.py so large `--initial-prompt-file`
        #: uploads are dereferenced before the spawn reservation is settled.
        self.prompt_blobs = prompt_blobs
        #: The shared shared-memory catalog is read-only here. Spawn owns
        #: binding validation, while catalog ownership remains with the lifted
        #: specs subsystem.
        self.specs = specs
        self.token_telemetry = token_telemetry or SeatTokenTelemetry()
        self.hooks = SpawnCtlHooks()
        self.commissioner_claim = None
        self.home_launch = None
        self.commissioner_refusal = None
        # Per-reserved-stream submit-key count used to make failure evidence
        # truthful. Stream reservations prevent two live confirmations from
        # sharing a key on this controller.
        self._submission_attempts: dict[str, int] = {}
        self._submission_proof_failures: dict[str, str] = {}
        self._native_trust_entered: set[str] = set()
        #: A disconnected requester must not cancel the daemon's spawn
        #: obligation. The task remains owned here until it records a terminal
        #: delivered/failed outcome and cleans up any pane it created.
        self.routing_operator_registry = None
        self._background_spawns: set[asyncio.Task[Any]] = set()
        # Spawn tasks between persisting the pre-paste watermark and the paste.
        self._delivery_critical: set[asyncio.Task[Any] | None] = set()
        # Task-owned source fences cannot be supplied in a client payload.
        self._handoffs: dict[tuple[str, str], handoffs.Operation] = {}
        self._handoff_fences: dict[asyncio.Task[Any], tuple[str, str]] = {}
        self._codex_boot_semaphores: dict[str, asyncio.Semaphore] = {}
        # Serialize the complete admission lifecycle for one native Claude
        # identity. Different idempotency keys must not race into two v2 rows
        # that both run `claude --resume` against the same transcript.
        self._resume_locks: dict[str, asyncio.Lock] = {}
        # Launch and the durable prompt receipt share the same server-owned generation.
        self._codex_resume_generations: dict[asyncio.Task[Any], str] = {}
        #: The existing SpawnCtl is the sole intent owner. This lock serializes
        #: startup, recurring, and test-triggered passes inside one daemon; the
        #: reservation owner CAS below fences an overlapping process.
        self._intent_reconcile_lock = asyncio.Lock()
        #: One actor-local key rotates the single recurring external operation.
        #: It is scheduling state, not a retry queue or durable cursor.
        self._intent_reconcile_cursor = ""

    def _codex_boot_semaphore(self, host: str, cap: int) -> asyncio.Semaphore:
        return self._codex_boot_semaphores.setdefault(host, asyncio.Semaphore(cap))

    def boot_queue_depths(self) -> dict[str, int]:
        return {host: len(semaphore._waiters or ()) for host, semaphore in self._codex_boot_semaphores.items()}

    async def _persist_reset_blocked_spawn(
        self,
        host: str,
        name: str,
        request_id: str,
        open_flds: dict[str, Any],
        brief: str,
        delivery_receipt: dict[str, Any],
        *,
        spawn_generation: str,
        idempotency_key: str,
        payload_hash: str,
        operator_initiated_top_level: bool,
    ) -> dict[str, Any]:
        """Persist a Codex reset block while preserving the live pane.

        A reset offer is neither a normal boot timeout nor a delivery failure:
        the pane is still addressable, but no daemon-originated input may be
        sent until an operator resolves the provider decision.  Keep the same
        reservation/intent as the recovery handle and write the typed state to
        every read path used after a daemon restart.
        """
        receipt = {
            **delivery_receipt,
            "state": "blocked",
            "delivery_status": "blocked",
            "failure_code": CODEX_RESET_BLOCKED,
            "readiness_reason": CODEX_RESET_BLOCKED,
            "bootstrap_state": CODEX_RESET_BLOCKED,
            "submission_confirmed": False,
            "delivery_failed_at": iso_now(),
        }
        current = await self.store.fetch_session(host, name)
        expected_created_at = str((current or {}).get("created_at") or "")
        row = await self.store.update_session(
            host,
            name,
            expected_generation=expected_created_at,
            bootstrap_state=CODEX_RESET_BLOCKED,
            pane_status="pane_alive",
        )
        if row is not None:
            self.sessions.apply_durable(
                f"{host}:{name}",
                bootstrap_state=CODEX_RESET_BLOCKED,
                pane_status="pane_alive",
            )
        await self.store.record_spawn_intent(
            host,
            name,
            {
                "open_fields": open_flds,
                "brief": brief,
                "delivery_receipt": receipt,
                "readiness_state": CODEX_RESET_BLOCKED,
                "operator_initiated_top_level": operator_initiated_top_level,
            }, request_id=request_id,
        )
        await self.store.set_spawn_outcome(
            host,
            name,
            "failed",
            request_id=request_id,
            reason=CODEX_RESET_BLOCKED,
            delivery_evidence=CODEX_RESET_BLOCKED,
            delivery_receipt=receipt,
            effective_model=open_flds.get("effective_model"),
            effective_effort=open_flds.get("effective_effort"),
            idempotency_key=idempotency_key or None,
            request_payload_hash=payload_hash or None,
            readiness_timed_out=False,
        )
        return receipt

    async def _resolve_spec_binding(
        self, msg: dict[str, Any], host: str, name: str,
    ) -> dict[str, Any]:
        """Resolve and materialize the binding before reserving or creating a pane."""
        explicit = normalize_spec_ids(msg.get("spec_ids"), msg.get("spec_id"))
        auth = msg.get("_auth_context") or {}
        composite = getattr(getattr(self.sessions, "assistant", None), "front_desk", None)
        # Only daemon-owned release context may consume the frozen exemption.
        exempt = (msg.get("assignment_exempt") if auth.get("ruled_release")
                  else front_desk_exemption(msg, composite))
        unassigned = not explicit and exempt in {"planner", "promptless"}
        if any(not tmux_transport.SPEC_ID_RE.fullmatch(spec_id) for spec_id in explicit):
            raise VerbError("invalid_spec_id", "spec_id must match <repo>__<topic>")

        inherited = False
        source_id = str(
            msg.get("handoff_from_stream_id") or msg.get("parent_stream_id") or ""
        ).strip()
        source_row: dict[str, Any] = {}
        if source_id and ":" in source_id:
            source_host, source_name = source_id.split(":", 1)
            source_row = await self.store.fetch_session(source_host, source_name) or {}
            if not explicit and not authority_restore_request(msg) and not (
                    (msg.get('_auth_context') or {}).get('service_authenticated')
                    and (msg.get('_auth_context') or {}).get('service_actor') == assistant_restore.SERVICE_ACTOR
                    and msg.get('_advisor_session') is True):
                explicit = normalize_spec_ids(source_row.get("spec_ids"), source_row.get("spec_id"))
                inherited = bool(explicit)

        if not explicit:
            return {
                "spec_id": None,
                "spec_ids": [],
                "spec_resolution": None,
                "qualified_spec_ids": [],
                "spec_binding_provenance": [],
                # A handoff/resume successor keeps its predecessor's assignment (R1).
                "assigned_spec_id": UNASSIGNED if unassigned else (carried_assignment(source_row) if msg.get("handoff_from_stream_id") else None),
            }

        resolver = getattr(self.specs, "resolution_for", None) if self.specs is not None else None
        if not callable(resolver):
            raise VerbError(
                "spec_unresolved",
                "requested spec-id cannot be resolved: catalog unavailable; "
                "live work/ tree unavailable; catalog may be stale; regenerate the catalog "
                "after Syncthing converges",
                spec_id=explicit[0], spec_resolution=None,
            )
        # The whole-tree walk runs once, off the event loop; every id below
        # resolves from that one snapshot.
        source_bindings = normalize_spec_binding_provenance(
            source_row.get("spec_binding_provenance"), spec_ids=source_row.get("spec_ids"),
        ) if inherited else ()
        try:
            if qa_dispatch.classified(msg, msg):
                ids = (*explicit, *(binding["spec_id"] for binding in source_bindings),
                       effective_assignment(source_row) if inherited else None)
                view = await spec_resolution_view(self.specs, ids=ids, admission=True)
            else:
                view = await spec_resolution_view(self.specs)
        except SpecResolutionUnavailable:
            raise VerbError("spec_unavailable", "fresh spec identity is unavailable") from None
        if source_row:
            current_source = await self.store.fetch_session(source_host, source_name)
            if spec_binding_source(current_source) != spec_binding_source(source_row):
                raise VerbError("spec_source_changed", "source lifecycle or spec binding changed")
        resolver = getattr(view, "resolution_for", resolver)
        spawn_resolver = getattr(view, "resolve_for_spawn", None)
        canonicalizer = getattr(view, "canonical_spec_identity", None)
        canonical_explicit: list[str] = []
        for spec_id in explicit:
            details = spawn_resolver(spec_id) if callable(spawn_resolver) else None
            if isinstance(details, dict):
                resolution = details.get("resolution")
                catalog_resolution = details.get("catalog_resolution")
                tree_resolution = details.get("tree_resolution")
                resolution_source = str(details.get("source") or "work_tree")
                candidates = list(details.get("tree_candidates") or [])
            else:
                resolution = resolver(spec_id)
                catalog_resolution = resolution
                tree_resolution = None
                resolution_source = "catalog"
                candidates = []
            if resolution != "resolved":
                lookup = (
                    f"catalog={catalog_resolution or 'unknown'}, "
                    f"live work/ tree={tree_resolution or 'unavailable'}"
                )
                candidate_hint = f"; live candidates: {', '.join(candidates)}" if candidates else ""
                raise VerbError(
                    "spec_unresolved",
                    f"spec-id {spec_id} unresolved after both lookups ({lookup}){candidate_hint}; "
                    "catalog may be stale; regenerate the catalog after Syncthing converges",
                    spec_id=spec_id,
                    spec_resolution=resolution,
                    spec_catalog_resolution=catalog_resolution,
                    spec_tree_resolution=tree_resolution,
                    spec_resolution_source=resolution_source,
                    spec_candidates=candidates,
                )
            canonical_spec_id = (
                str(details.get("canonical_spec_id") or "") if isinstance(details, dict) else ""
            )
            if not canonical_spec_id and callable(canonicalizer):
                canonical_spec_id = str(canonicalizer(spec_id) or "")
            if not canonical_spec_id:
                raise VerbError(
                    "spec_unresolved",
                    f"spec-id {spec_id} resolved without a canonical document identity",
                    spec_id=spec_id,
                    spec_resolution="canonical_identity_missing",
                    spec_resolution_source=resolution_source,
                    spec_candidates=candidates,
                )
            if canonical_spec_id not in canonical_explicit:
                canonical_explicit.append(canonical_spec_id)

        explicit = canonical_explicit

        granted_at = iso_now()

        def source_identity(value: str | None) -> str | None:
            if not callable(canonicalizer):
                return None
            try:
                identity = canonicalizer(value)
            except Exception:
                return None
            normalized = str(identity or "").strip()
            return normalized or None

        # Grant reads stay pending here and settle in the caller: on the writer for a spawn, under
        # whatever locks its path holds, and in record_spawn_intent's transaction again.
        pending: list[tuple[int, str, str]] = []

        def carried(source_binding, spec_id, index):
            """True succession keeps a held grant's kind, original grantor and the class proved
            against the predecessor, so a self-attachment stays one. The release right moves only
            as far as the predecessor generation's own eligibility, judged on its role history."""
            pending.append((index, "carry", source_binding["spec_id"]))
            return {
                **{key: source_binding[key] for key in CARRIED_KEYS if key in source_binding},
                "spec_id": spec_id,
                "grantor_class": grant_class(source_row, source_binding),
                "carried_from": source_id,
                "carried_generation": str(source_row.get("session_generation") or ""),
                "release_withheld": "unsettled",  # fails closed until settled
            }

        held = normalize_spec_binding_provenance(
            source_row.get("spec_binding_provenance"), spec_ids=source_row.get("spec_ids"),
        ) if msg.get("handoff_from_stream_id") and source_row else ()
        if inherited:
            provenance: list[dict[str, str]] = []
            for spec_id in explicit:
                source_binding = next(
                    (
                        binding for binding in source_bindings
                        if source_identity(binding["spec_id"]) == spec_id
                    ),
                    None,
                )
                if source_binding is None:
                    continue
                if msg.get("handoff_from_stream_id") and source_binding["provenance"] in EXPLICIT_GRANTS:
                    provenance.append(carried(source_binding, spec_id, len(provenance)))
                    continue
                provenance.append({
                    "spec_id": spec_id,
                    "provenance": (
                        "handoff_inherited"
                        if msg.get("handoff_from_stream_id")
                        else "parent_inherited"
                    ),
                    "granting_principal": source_id,
                    "granted_at": granted_at,
                })
            if len(provenance) != len(explicit):
                missing = next(
                    spec_id for spec_id in explicit
                    if not any(binding["spec_id"] == spec_id for binding in provenance)
                )
                raise VerbError(
                    "spec_unresolved",
                    f"inherited spec-id {missing} has no qualified source binding",
                    spec_id=missing, spec_resolution="source_binding_missing",
                )
        else:
            # The grantor is the authenticated caller, never a request field. A handoff naming a
            # subset of its predecessor's items carries each held grant rather than minting one.
            provenance = []
            for spec_id in explicit:
                source_binding = next((binding for binding in held if binding["provenance"] in EXPLICIT_GRANTS
                                       and source_identity(binding["spec_id"]) == spec_id), None)
                if source_binding is not None:
                    provenance.append(carried(source_binding, spec_id, len(provenance)))
                    continue
                pending.append((len(provenance), "grant", spec_id))
                provenance.append({
                    "spec_id": spec_id,
                    "provenance": "spawn_explicit",
                    "granting_principal": "unauthenticated",  # fails closed until settled
                    "granted_at": granted_at,
                    "grantor_class": "unauthenticated",
                    "grantee_role": str(msg.get("role") or ""),
                })

        auth = msg.get("_auth_context") or {}
        if auth.get("service_authenticated") and auth.get("service_actor") == "daemon:scheduler":
            # Only the scheduler's authenticated, receipt-checked projection can
            # distinguish original explicit recovery selection from owner fallback.
            # No public request field or retained schedule provenance is proof.
            composite = getattr(getattr(self.sessions, "assistant", None), "front_desk", None)
            configured = composite.env_config.rebind_authorized_spec_ids if composite else frozenset()
            proved = auth.get("configured_recovery_explicit_spec_ids")
            proved = set(proved) if isinstance(proved, list) and all(isinstance(s, str) for s in proved) else set()
            for entry in provenance:
                if entry["spec_id"] in configured and entry["spec_id"] not in proved:
                    entry["provenance"] = "handoff_inherited" if msg.get("handoff_from_stream_id") else "parent_inherited"

        # The work assignment is the first explicit spec; an inherited binding carries the
        # source seat's assignment, never an arbitrary tag from its portfolio.
        if inherited and msg.get("handoff_from_stream_id") and carried_assignment(source_row) == UNASSIGNED:
            assigned = UNASSIGNED  # an explicitly unassigned seat's successor stays unassigned (A6)
        elif inherited:
            source_assignment = effective_assignment(source_row)
            assigned = next((spec_id for spec_id in explicit
                             if source_identity(spec_id) == source_identity(source_assignment)), None)
        else:
            # A handoff (including a scheduled one carrying the owner's ids) keeps its
            # predecessor's assignment when that spec is among them (R1/R4).
            carried = carried_assignment(source_row) if msg.get("handoff_from_stream_id") else None
            assigned = carried if carried == UNASSIGNED or carried in explicit else explicit[0]
        binding = _SpecBinding({
            "spec_id": explicit[0],
            "spec_ids": explicit,
            "spec_resolution": "resolved",
            "qualified_spec_ids": [binding["spec_id"] for binding in provenance],
            "spec_binding_provenance": provenance,
            "assigned_spec_id": UNASSIGNED if unassigned else assigned,
        })
        if source_row:
            binding.source_checks = ((source_id, spec_binding_source(source_row)),)
        if pending:
            binding.grant_reads = {
                "items": pending, "auth": msg.get("_auth_context") or {}, "grantee": f"{host}:{name}",
                "spawn_parent": str(msg.get("parent_stream_id") or "") or None,
                "source": source_id, "source_generation": source_row.get("session_generation"),
                "source_role": source_row.get("role")}
        binding.spec_view = view
        return binding

    async def _small_assigned_item(self, msg: dict[str, Any], binding: dict[str, Any]) -> str | None:
        """Read the actual spec, including a distinct QA target, before launch.

        A resolved binding reads only its target file(s) from the identity
        snapshot it already captured (no second board scan), and answers a
        repeat call for the same commission from that one read. A bare binding
        (the schedule insert's) reads through a fresh resolver on the registry's
        own root; a registry with no root is refused, never read from the
        process-wide memory root.
        """
        from _shared.spec_reader import SpecReader
        from yaml import YAMLError
        from work_item_admission import small_tag, small_item_message
        spec_id = binding.get("assigned_spec_id") or None
        qa = qa_dispatch.classified(msg, {"role": msg.get("role"), "phase": msg.get("phase")})
        ids = tuple(dict.fromkeys(value for value in (spec_id, msg.get("qa_spec_id") if qa else None) if value))
        memo = getattr(binding, "small_read", None)
        if memo is not None and memo[0] == ids:
            small = memo[1]
        else:
            view = getattr(binding, "spec_view", None)
            root = getattr(self.specs, "memory_root", None)
            def read():
                if callable(getattr(view, "read_spec_text", None)):
                    return {identity: small_tag(view.read_spec_text(identity)) for identity in ids}
                if root is None:
                    raise ValueError("spec_root_unavailable")
                reader = SpecReader(root, identity_only=True)
                return {identity: small_tag(reader.read(identity)[3]) for identity in ids}
            try:
                if ids and qa and getattr(view, "admission_seal", None) is not None:
                    small = await spec_resolution_view(self.specs, admission=True, tag_view=view, read_tags=read)
                else:
                    small = await asyncio.to_thread(read) if ids else {}
            except (ValueError, OSError, UnicodeError, YAMLError):
                raise VerbError("spec_unavailable", "Restore readable canonical spec content before resubmitting.") from None
            if isinstance(binding, _SpecBinding):
                binding.small_read = (ids, small)
        if qa and any(small.values()):
            identity = next(identity for identity, value in small.items() if value)
            raise VerbError("work_small_item_limit", small_item_message(identity))
        return spec_id if small.get(spec_id) else None

    async def _work_link_refusal(self, msg: dict[str, Any], binding: dict[str, Any]) -> VerbError | None:
        """Request-time assignment/lane checks and the first small-item check."""
        from work_item_admission import small_item_occupied_conn, small_item_message, work_item_not_started
        from work_attendance import WORKING_STATUSES

        composite = getattr(getattr(self.sessions, "assistant", None), "front_desk", None)
        fd = front_desk_commission(msg, composite)
        exempt = front_desk_exemption(msg, composite)
        spec_id = binding.get("assigned_spec_id") or None
        if fd and not exempt:
            explicit = any(entry.get("spec_id") == spec_id and entry.get("provenance") == "spawn_explicit"
                           for entry in binding.get("spec_binding_provenance", []))
            if not explicit:
                return VerbError("work_assignment_required",
                    "Name this commission's own work item with --spec-id. A front desk commission does not inherit "
                    "the front desk's item. If no item fits, create a small one first.")
        supporting = (bool(msg.get("parent_stream_id"))
                      and msg.get("role") in {None, "", "worker", "evaluator", "planner", "reviewer-advisory"}
                      and not qa_dispatch.classified(msg, {"role": msg.get("role"), "phase": msg.get("phase")}))
        if not spec_id and not exempt and (fd or not supporting):
            source_id = str(msg.get("parent_stream_id") or "")
            source = await self.store.fetch_session(*source_id.split(":", 1)) if ":" in source_id else None
            carried = len(normalize_spec_ids((source or {}).get("spec_ids"), (source or {}).get("spec_id")))
            return VerbError("work_assignment_required",
                "a managed commission needs one assigned spec: pass --spec-id naming this commission's spec"
                + (f"; {source_id} carries {carried} specs and no assignment" if source_id else ""))
        if isinstance(binding, _SpecBinding):
            explicit_items = [entry["spec_id"] for entry in binding.get("spec_binding_provenance", [])
                              if entry["provenance"] == "spawn_explicit"]
            items = dict.fromkeys([spec_id, *explicit_items] if spec_id else explicit_items)
            for identity in items:
                try:
                    status = binding.spec_view.read_spec_status(identity)
                except (AttributeError, ValueError):
                    return VerbError("spec_unresolved", f"{identity} is not a resolved spec", spec_id=identity)
                if status not in WORKING_STATUSES:
                    return work_item_not_started(identity, status)
        if fd and not exempt:
            membership = await self.store.work_item_lane_membership(spec_id)
            if membership["available"] is False:
                log.warning("work index unavailable; skipping lane membership for %s", spec_id)
            elif not membership["lane_ids"]:
                return VerbError("work_lane_membership_required",
                                 f"{spec_id} is in no lane. Give it a goal that carries a lane, then spawn again.")
        try:
            small = await self._small_assigned_item(msg, binding)
        except VerbError as exc:
            return exc
        if small:
            own = (msg.get("host") or self.sessions.local_host, msg.get("session_name"), msg.get("request_id"))
            occupied = await self.store.submit(lambda conn: small_item_occupied_conn(conn, small, own_reservation=own))
            if occupied:
                return VerbError("work_small_item_limit", small_item_message(small))
        if (fd and not exempt and self._prompt_requested(msg) and msg.get("role") in {None, "", "worker"}
                and msg.get("phase") not in {"analysis", "planning", "review", "spec", "qa"}
                and not qa_dispatch.classified(msg, {"role": msg.get("role"), "phase": msg.get("phase")})):
            from work_attendance import commission_ownership_conn
            from sessions import LEAD_CLOSE_REFRESH_TIMEOUT_S
            deadline = time.monotonic() + LEAD_CLOSE_REFRESH_TIMEOUT_S
            outcome = await self.store.submit(lambda conn: commission_ownership_conn(
                conn, spec_id, msg["_auth_context"], bool(small), deadline))
            if outcome == "owner_required":
                return VerbError("work_owner_required",
                    f"Resubmit this commission with --role lead --spec-id {spec_id}.")
            if outcome:
                log.warning("Admitting commission for %s: %s", spec_id, outcome)
        return None

    @staticmethod
    def _refusal_qa_row(msg, role):
        """The QA-relevant open-row fields at selection: role and phase.

        Equivalent for classification to ``open_flds`` in ``_spawn_impl``, whose
        spec binding carries only spec fields and whose overrides add only role
        among the classified keys (pinned by a test).
        """
        return {**tmux_transport.open_fields(msg), "role": role}

    def _provisioning_form(self, msg, role):
        """Only a new promptless, commandless lead can be provisioned."""
        return (role in {"lead", "nexus"} and not self._prompt_requested(msg)
                and not msg.get("resume_session_id") and not msg.get("handoff_from_stream_id")
                and not str(msg.get("command") or "").strip())

    def _provisioning_applies(self, msg, binding, role):
        """``_lane_admission`` decides provisioning only for an assigned binding."""
        return bool(effective_assignment(binding)) and self._provisioning_form(msg, role)

    async def _lane_admission(self, msg, binding, role, *, scheduling=False, question_refusal=None):
        """The same guard covers new work, supporting work, resume and scheduled fire.

        Given the question's refusal already, it never admits: it raises that refusal,
        after the lane's own when both refuse."""
        # A guarded start waits on its question whatever its lane binding, so this
        # runs before the unassigned return (spec_pentacle__chat_answer_dependency_2026_12).
        if question_refusal is None:
            try:
                await self._question_admission(msg)
            except VerbError as exc:
                question_refusal = exc
        spec = effective_assignment(binding)
        if not spec:
            if question_refusal:
                raise question_refusal
            if msg.get("provision_only"):
                raise VerbError("work_assignment_required", "Provision a lane lead with its --spec-id")
            return
        # Provision only: a verified current FD may create an ordinary lead
        # without any task input. Binding and activation remain explicit ops.
        may_provision = self._provisioning_form(msg, role)
        auth = (msg.get("_auth_context") or {}) if may_provision else {}
        execution_spec = None if scheduling or msg.get("provision_only") else spec
        try:
            provision = (may_provision or bool(execution_spec)) and await self.store.lane_provisioning_allowed(
                auth, execution_spec=execution_spec)
        except VerbError as lane_refusal:
            if question_refusal:
                # Both refuse: lane first, question second.
                raise VerbError(lane_refusal.code, str(lane_refusal), **{
                    **question_refusal.extra, **lane_refusal.extra,
                    "reasons": [lane_refusal.code, question_refusal.code]}) from None
            raise
        if question_refusal:
            raise question_refusal
        if msg.get("provision_only") and not provision:
            raise VerbError("work_lane_provisioning_forbidden", "Only the authenticated current FD may provision a promptless dedicated lead")
        return provision

    async def _question_admission(self, msg) -> None:
        """Refuse a guarded direct or scheduled start until its decision of record permits it."""
        guard = getattr(self, "question_guard", None)
        if guard is not None:
            await guard.admit_spawn(msg)
        elif any(msg.get(field) is not None for field in
                 ("question_id", "question_permit_value", "question_confirm_token")):
            raise VerbError("question_guard_unsupported", "this daemon cannot hold a start on a question")

    async def _refuse_before_contact(self, msg, host, local_host, name) -> None:
        """Refuse a start to another machine that local records already refuse, before
        that machine is contacted: lane reason first, question second, as admission
        reports them (spec_pentacle__question_guard_before_reachability_probe_2026_12).

        This check is an extra: a key with a record that can be replayed, or a busy
        or late reader, leaves the start to today's path."""
        key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        if key and _replay_eligible(await self.store.spawn_record_for_key(host, key)):
            return
        guard = getattr(self, "question_guard", None)
        if guard is not None:
            try:
                refusal = await guard.early_refusal(msg)
            except (FeatureReadTimeout, StoreReadBusy):
                return
        else:
            try:
                await self._question_admission(msg)
                return
            except VerbError as exc:
                refusal = exc
        if refusal is None:
            return
        # The guard refuses here only before a permit, so nothing was admitted for
        # this key; a record that appeared meanwhile still takes the full path.
        if key and _replay_eligible(await self.store.spawn_record_for_key(host, key)):
            return
        binding = await self._resolve_spec_binding(msg, host, name)
        await self._lane_admission(msg, binding, msg.get("role"), question_refusal=refusal)

    def require_known_host(self, host: str, local_host: str, what: str) -> None:
        """Today's refusal of a target outside the host pool, before any probe."""
        if host == local_host:
            return
        if self.hosts is None:
            raise VerbError("unsupported_host", "v2 spawn is localhost-only")
        if not self.hosts.known(host):
            raise VerbError("unsupported_host", f"{host} is not a configured peer for v2 {what}")

    async def work_checkpoint_warning(self, msg: dict[str, Any], stream_id: str, view=None) -> dict[str, Any] | None:
        """A5: report the assignment's display deficiencies; never a refusal."""
        if not new_work_commission(msg, resume=False) or ":" not in stream_id:
            return None
        row = await self.store.fetch_session(*stream_id.split(":", 1))
        spec_id = effective_assignment(row)
        if not spec_id:
            return None
        from _shared.work_checkpoint import work_checkpoint
        return await asyncio.to_thread(work_checkpoint, spec_id, root=getattr(self.specs, "memory_root", None),
                                       view=view if hasattr(view, "checkpoint_index") else None)

    def _tmux_for(self, host: str) -> tmux_transport.Tmux:
        """Local tmux, or a peer's ssh-scoped tmux when `hosts` knows it."""
        if self.hosts is not None:
            return self.hosts.tmux_for(host)
        return self.tmux

    @staticmethod
    def _canonical_resume_id(value: object) -> str:
        raw = str(value or "").strip().lower()
        try:
            parsed = str(uuid.UUID(raw))
        except (ValueError, TypeError, AttributeError) as exc:
            raise VerbError(
                "resume_invalid_session_id", "resume_session_id must be a canonical UUID",
            ) from exc
        if raw != parsed:
            raise VerbError(
                "resume_invalid_session_id", "resume_session_id must be a canonical UUID",
            )
        return parsed

    @staticmethod
    def _inspect_resume_transcript_local(
        machine: "launch.LocalMachine", session_id: str,
    ) -> dict[str, str]:
        root = Path(machine.projects_root).resolve()
        candidates: list[Path] = []
        try:
            for candidate in root.glob(f"*/{session_id}.jsonl"):
                path = candidate.resolve()
                try:
                    path.relative_to(root)
                except ValueError:
                    continue
                if path.is_file():
                    candidates.append(path)
        except OSError:
            return {"path": "", "cwd": "", "state": "probe_failed"}
        if not candidates:
            return {"path": "", "cwd": "", "state": "missing"}
        if len(candidates) > 1:
            return {"path": "", "cwd": "", "state": "ambiguous"}
        path = candidates[0]
        result = {"path": str(path), "cwd": "", "state": "foreign"}
        if not path.is_file():
            return result
        try:
            identity_seen = False
            resume_cwd = ""
            with path.open("r", encoding="utf-8") as handle:
                for _ in range(64):
                    line = handle.readline(1_048_577)
                    if not line:
                        break
                    if len(line) > 1_048_576:
                        break
                    try:
                        record = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    identity = str(
                        record.get("sessionId") or record.get("session_id") or ""
                    )
                    if identity:
                        identity_seen = True
                        if identity != session_id:
                            return result
                    record_cwd = str(record.get("cwd") or "")
                    if not resume_cwd and identity == session_id and os.path.isabs(record_cwd):
                        resume_cwd = os.path.realpath(record_cwd)
            if identity_seen and resume_cwd:
                bound_dir = Path(root / launch.slugify_cwd(resume_cwd)).resolve()
                if path.parent == bound_dir:
                    result.update({"state": "ok", "cwd": resume_cwd})
        except OSError:
            result["state"] = "probe_failed"
        return result

    async def _probe_resume_transcript(
        self, host: str, machine: "launch.LocalMachine", session_id: str,
    ) -> tuple[str, str]:
        """Resolve and authenticate the transcript on the requested target host."""
        local_host = str(getattr(self.hosts, "local_host", machine.name) or machine.name)
        if self.hosts is None or host == local_host:
            result = await asyncio.to_thread(
                self._inspect_resume_transcript_local, machine, session_id,
            )
        else:
            rc, output = await self.hosts.run_command(
                host, "python3", "-c", _REMOTE_RESUME_PROBE,
                machine.projects_root, session_id,
                timeout=15.0,
            )
            if rc != 0:
                raise VerbError(
                    "resume_target_probe_failed",
                    f"target-host transcript probe failed on {host}",
                )
            try:
                result = json.loads(output.strip())
            except (TypeError, ValueError) as exc:
                raise VerbError(
                    "resume_target_probe_failed",
                    f"target-host transcript probe returned invalid evidence on {host}",
                ) from exc
        state = str(result.get("state") or "") if isinstance(result, dict) else ""
        path = str(result.get("path") or "") if isinstance(result, dict) else ""
        resume_cwd = str(result.get("cwd") or "") if isinstance(result, dict) else ""
        if state == "missing":
            raise VerbError(
                "resume_transcript_not_found",
                f"resume transcript does not exist on target host {host}",
            )
        if state == "foreign":
            raise VerbError(
                "resume_foreign_target",
                "resume transcript identity does not match resume_session_id",
            )
        if state == "ambiguous":
            raise VerbError(
                "resume_foreign_target",
                "multiple target-host transcripts claim resume_session_id",
            )
        if state != "ok" or not path or not resume_cwd:
            raise VerbError(
                "resume_target_probe_failed",
                f"target-host transcript could not be authenticated on {host}",
            )
        return path, resume_cwd

    async def _codex_resume_target(
        self, msg: dict[str, Any], host: str, tmux: "tmux_transport.Tmux", session_id: str,
    ) -> tuple[str, str, str, dict[str, Any]]:
        # Host reachability and the public resume request shape were checked by
        # the caller. An exact delivered retry can finish here before live-seat admission.
        key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        if key:
            recorded = await self.store.spawn_record_for_key(host, key)
            if recorded and recorded["kind"] == "terminal" and recorded["row"].get("state") == "delivered":
                row = recorded["row"]
                if row.get("request_payload_hash") != self._spawn_payload_hash(msg):
                    raise VerbError("idempotency_key_conflict", "key belongs to a different spawn request")
                generation = (row.get("delivery_receipt") or {}).get("resume_generation")
                request_id = str(row.get("request_id") or key)
                replay = await self._reply_from_replay(host, request_id, "terminal", row, key)
                if not generation or (replay.get("session") or {}).get("session_generation") != generation:
                    raise VerbError("replayed_stream_dead", "the delivered Codex generation is no longer open")
                raise _DeliveredCodexResume(replay)

        def bound_transcript(row):
            binding = (row or {}).get("observer_binding")
            transcript = binding.get("transcript") if isinstance(binding, dict) else None
            return transcript if isinstance(transcript, dict) else {}

        matches = []
        for row in await self.store.list_sessions(status=None):
            if row.get("provider") != "codex":
                continue
            if bound_transcript(row).get("session_id") == session_id:
                matches.append((row["host"], row["session_name"]))
                if len(matches) == 2:
                    break
        if not matches:
            raise VerbError("resume_transcript_not_found", "no retained Codex seat for this session")
        if len(matches) != 1:
            raise VerbError("resume_foreign_target", "multiple seats claim the Codex session")
        matched_host, name = matches[0]
        if matched_host != host:
            raise VerbError("resume_target_host_mismatch", "retained Codex seat belongs to another host")
        prior = await self.store.fetch_session(host, name)
        transcript = bound_transcript(prior)
        if not prior or prior.get("provider") != "codex" or transcript.get("session_id") != session_id:
            raise VerbError("resume_foreign_target", "retained Codex session identity changed")
        account = prior.get("account_binding") or {}
        if (not account.get("alias") or account.get("provider") != "codex" or account.get("host") != host
                or msg.get("account", account["alias"]) != account["alias"]):
            raise VerbError("account_resume_cross_home_forbidden", "resume requires the retained Codex account")
        if prior.get("status") != "closed":
            raise VerbError("resume_session_already_live", "Codex seat must be closed before resume")
        state = await tmux.session_state(name)
        if state == "alive":
            raise VerbError("resume_session_already_live", "Codex seat still has a live pane")
        if state != "gone":
            raise VerbError("resume_target_probe_failed", "could not confirm Codex pane absence")

        file_id = transcript.get("file_id")
        if (prior["observer_binding"].get("generation") != prior["session_generation"] or transcript.get("provider") != "codex"
                or not isinstance(file_id, list) or len(file_id) != 2):
            raise VerbError("resume_foreign_target", "Codex transcript has no matching observer proof")
        path = transcript.get("path")
        root = account.get("transcript_root")
        if (not isinstance(root, str) or not os.path.isabs(root) or not isinstance(path, str)
                or not Path(path).is_relative_to(root)):
            raise VerbError("account_resume_cross_home_forbidden", "rollout is outside the retained account")

        args = ("-c", _CODEX_RESUME_PROBE, root, path, session_id, str(file_id[1]))
        if self.hosts is None:
            rc, output = await tmux_transport._exec(sys.executable, *args, timeout=15)
        else:
            rc, output = await self.hosts.run_command(host, "python3", *args, timeout=15)
        if rc == 0:
            try:
                state, cwd = json.loads(output)
            except (ValueError, TypeError):
                state, cwd = "invalid", ""
            if state == "ok" and isinstance(cwd, str) and os.path.isabs(cwd):
                return name, path, cwd, prior
            if state == "missing":
                raise VerbError("resume_transcript_not_found", "retained Codex rollout is missing")
            if state == "foreign":
                raise VerbError("resume_foreign_target", "Codex rollout conflicts with retained identity")
        raise VerbError("resume_target_probe_failed", "target-host Codex rollout could not be verified")

    async def _cursor_resume_target(
        self, msg: dict[str, Any], host: str, tmux: "tmux_transport.Tmux", session_id: str,
    ) -> tuple[str, str, str, dict[str, Any]]:
        """Reopen the one closed stream whose current Cursor session id is ``session_id``.

        The stored launch binding supplies the chat and folder. A stream's older
        session ids are not accepted, so only the owning stream can run the chat.
        """
        def refuse(code: str) -> VerbError:
            return VerbError(code, cursor_refusal(code))

        key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        if key:
            recorded = await self.store.spawn_record_for_key(host, key)
            row = (recorded or {}).get("row") or {}
            opened = (await self.store.fetch_session(host, str(row.get("session_name") or ""))
                      if row.get("request_payload_hash") == self._spawn_payload_hash(msg) else None)
            if opened and opened.get("status") == "open":
                # A retry of the same resume returns the seat it opened while
                # that seat is open; once closed again, this id is an older one.
                raise _DeliveredCodexResume(await self._reply_from_replay(
                    host, str(row.get("request_id") or key), recorded["kind"], row, key))
        if host != self.sessions.local_host:
            raise refuse("cursor_remote_unsupported")
        matches = [row for row in await self.store.list_sessions(status=None)
                   if row.get("provider") == "cursor" and row.get("claude_session_id") == session_id]
        if len(matches) != 1 or matches[0].get("host") != host:
            raise refuse("cursor_resume_not_found")
        prior = matches[0]
        stored = prior.get("observer_binding")
        binding = stored.get("cursor") if isinstance(stored, dict) else None
        try:
            if (not isinstance(binding, dict) or binding.get("session_id") != session_id
                    or str(uuid.UUID(str(binding.get("chat_id")))) != binding.get("chat_id")
                    or not os.path.isabs(str(binding.get("cwd") or ""))):
                raise ValueError()
        except ValueError:
            raise refuse("cursor_resume_not_found") from None
        name = str(prior["session_name"])
        if prior.get("status") != "closed" or await tmux.session_state(name) != "gone":
            raise refuse("cursor_resume_still_open")
        if msg.get("cwd") is not None and os.path.realpath(str(msg["cwd"])) != binding["cwd"]:
            raise refuse("cursor_resume_cwd_mismatch")
        return name, "", binding["cwd"], prior

    async def _resolve_resume_target(
        self, msg: dict[str, Any], host: str, tmux: "tmux_transport.Tmux",
    ) -> tuple[str, str, str, dict[str, Any] | None]:
        session_id = self._canonical_resume_id(msg.get("resume_session_id"))
        provider = str(msg.get("provider") or "").strip()
        if provider not in {"claude", "codex", "cursor"}:
            raise VerbError("resume_unsupported_provider", "only Claude, Codex and Cursor sessions can resume")
        if str(msg.get("command") or "").strip():
            raise VerbError(
                "resume_requires_native_launch",
                "resume cannot override the supported native launcher",
            )
        if any(
            msg.get(field)
            for field in ("handoff", "handoff_from_stream_id", "parent_stream_id")
        ):
            raise VerbError(
                "resume_conflicts_with_lineage",
                "resume cannot set parent or handoff lineage",
            )
        if str(msg.get("session_name") or "").strip():
            raise VerbError(
                "resume_conflicts_with_identity",
                "resume resolves its lifecycle row; session_name cannot be supplied",
            )

        await self.store.agents.check_resume(self.store, session_id)
        if provider == "codex":
            return await self._codex_resume_target(msg, host, tmux, session_id)
        if provider == "cursor":
            return await self._cursor_resume_target(msg, host, tmux, session_id)

        matches = await self.store.sessions_for_claude_session_id(session_id)
        local_matches = [row for row in matches if str(row.get("host") or "") == host]
        if any(str(row.get("host") or "") != host for row in matches):
            raise VerbError(
                "resume_target_host_mismatch",
                "retained Claude session identity belongs to a different host",
            )
        if len(local_matches) > 1:
            raise VerbError(
                "resume_foreign_target",
                "multiple retained rows claim the same Claude session identity",
            )
        prior = local_matches[0] if local_matches else None
        if prior is not None and str(prior.get("provider") or "") != "claude":
            raise VerbError(
                "resume_foreign_target", "retained row is not a Claude lifecycle",
            )
        if prior is not None:
            await self.store.agents.check_resume(self.store, session_id, prior["stream_id"], prior["session_generation"])
        prior_open = prior is not None and str(prior.get("status") or "") == "open"

        machine = self._launch_machine(host, "claude")
        if machine is None:
            raise VerbError(
                "spawn_launch_unavailable", "no target-host Claude launch profile",
            )
        if prior and prior.get("account_binding"):
            from dataclasses import replace
            account = prior["account_binding"]
            if account.get("host") != host or account.get("provider") != "claude":
                raise VerbError("account_resume_cross_home_forbidden", "retained account binding conflicts")
            machine = replace(machine, projects_root=account["transcript_root"])
        transcript_path, resume_cwd = await self._probe_resume_transcript(
            host, machine, session_id,
        )
        # When retention no longer has the lifecycle row, derive one stable
        # stream id from the full native identity. The ordinary durable
        # stream-name reservation then collapses concurrent daemon processes as
        # well as this instance's in-memory identity lock.
        name = (
            str(prior.get("session_name") or "")
            if prior else f"v2-resume-{session_id}"
        )
        if prior_open:
            await self._close_open_prior_if_pane_gone(host, name, prior, tmux)
            # The owned close changes only lifecycle status in the captured
            # binding tuple; do not adopt concurrent binding edits by refetch.
            prior = {**prior, "status": "closed"}
        elif prior is not None and await tmux.has_session(name):
            raise VerbError(
                "resume_session_already_live", "Claude session still has a live pane",
            )
        return name, transcript_path, resume_cwd, prior

    async def _close_open_prior_if_pane_gone(
        self, host: str, name: str, prior: dict[str, Any], tmux: "tmux_transport.Tmux",
    ) -> None:
        """Retire an open row whose pane a fresh probe proves gone (host reboot).

        Only an affirmative ``gone`` is death proof; a live pane, lost contact,
        a live spawn reservation or a protected seat keep the row open and
        refuse. The close is the reconciler's own CAS, so history and the
        generation fence are unchanged and the resume opens a new generation.
        """
        refusal = VerbError(
            "resume_session_already_live", "Claude session is already open",
        )
        if await tmux.session_state(name) != "gone":
            raise refusal
        now = iso_now()
        closed = await self.sessions.mark_reconciled_dead(
            host, name, presumed_dead_at=now, closed_at=now,
            expected_generation=str(prior.get("session_generation") or ""),
        )
        if closed is None:
            raise refusal
        await self.store.upsert_session_reap(
            f"{host}:{name}", reap_status="unknown", survivors=[],
            attempts=0, updated_at=now,
        )

    async def _brief_from_message(self, msg: dict[str, Any]) -> str:
        inline_keys = ("prompt", "brief", "initial_prompt")
        inline_present = any(key in msg and msg.get(key) is not None for key in inline_keys)
        blob_sha = str(msg.get("initial_prompt_blob_sha") or "").strip()
        if inline_present and blob_sha:
            raise VerbError("bad_request", "initial_prompt and initial_prompt_blob_sha are mutually exclusive")
        if blob_sha:
            if self.prompt_blobs is None:
                raise VerbError("prompt_blob_unavailable", "v2 prompt blob transport is not configured")
            try:
                return await self.prompt_blobs.read_prompt(blob_sha)
            except ValueError as exc:
                raise VerbError("prompt_blob_unavailable", str(exc)) from exc
        for key in inline_keys:
            if key in msg and msg.get(key) is not None:
                return str(msg.get(key))
        return ""

    @staticmethod
    def _prompt_requested(msg: dict[str, Any]) -> bool:
        """Server-authoritative prompt intent: did this spawn request an initial
        prompt? True iff a prompt blob sha is present OR an inline
        prompt/brief/initial_prompt carries a non-empty value. An empty-string
        inline value is NOT a request — it matches `_brief_from_message` /
        `_prepare_brief` (empty text -> not_requested). Evaluated on the raw
        message BEFORE staging so a failure before `_prepare_brief` still records
        a truthful `requested` receipt instead of `not_requested`.
        rpc_delivery_determinism lane."""
        if str(msg.get("initial_prompt_blob_sha") or "").strip():
            return True
        return any(
            key in msg and msg.get(key) is not None and str(msg.get(key))
            for key in ("prompt", "brief", "initial_prompt")
        )

    @staticmethod
    def _compose_spawn_brief(text: str, *, parent_stream_id: str, spawn_id: str) -> str:
        """Stamp the complete CLI composition before computing any staged path."""
        if not text or not parent_stream_id:
            return text
        from comms import _peer_delivery_envelope
        return _peer_delivery_envelope(parent_stream_id, "send", spawn_id, text)

    async def _prepare_brief(
        self,
        text: str,
        tmux: tmux_transport.Tmux,
        *,
        stage_host: str,
        delivery_receipt: dict[str, Any],
        native_initial_prompt: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Stage a native Codex prompt or bound the legacy paste wire text."""
        generation = self._codex_resume_generations.get(asyncio.current_task())
        resume_fields = {"resume_generation": generation} if generation else {}
        if not text:
            return "", {"state": "not_requested", **resume_fields}
        from claude_jsonl_norm import strip_peer_delivery_envelope
        payload = strip_peer_delivery_envelope(text)
        header = text[:len(text) - len(payload)]
        data = text.encode("utf-8")
        size = len(data)
        if size < tmux_transport.INITIAL_PROMPT_STAGE_THRESHOLD_BYTES:
            if not native_initial_prompt:
                receipt = {
                    **resume_fields,
                    "transport": "direct",
                    "prompt_sha256": hashlib.sha256(data).hexdigest(),
                    "prompt_size_bytes": size,
                }
                delivery_receipt.clear()
                delivery_receipt.update(receipt)
                return text, delivery_receipt
        path, digest, data = tmux_transport._prompt_stage_path(
            text if native_initial_prompt else payload
        )
        receipt = delivery_receipt
        receipt.update({
            **resume_fields,
            "transport": "native_argv" if native_initial_prompt else "staged",
            "stage_host": stage_host,
            "stage_path": str(path),
            "stage_status": "pending",
            "prompt_sha256": digest,
            "prompt_size_bytes": len(data),
        })
        if native_initial_prompt:
            receipt["native_delivery"] = "staged_file_to_argv"
        try:
            await tmux.stage_text(str(path), data)
        except VerbError as exc:
            receipt.update({
                "state": "failed",
                "delivery_status": "failed",
                "failure_code": exc.code,
                "failure_reason": str(exc),
                "delivery_failed_at": iso_now(),
            })
            raise
        except Exception as exc:  # noqa: BLE001 - normalize the handoff error
            receipt.update({
                "state": "failed",
                "delivery_status": "failed",
                "failure_code": "prompt_stage_failed",
                "failure_reason": str(exc),
                "delivery_failed_at": iso_now(),
            })
            raise VerbError("prompt_stage_failed", str(exc)) from exc
        receipt.update({"stage_status": "written", "stage_written_at": iso_now()})
        if native_initial_prompt:
            return text, receipt
        pointer = f"Read {path} and follow the complete prompt exactly."
        pointer = header + pointer
        tmux_transport.assert_injectable(pointer, "staged prompt pointer")
        receipt["pointer"] = pointer
        return pointer, delivery_receipt

    async def _connectors_off(
        self, msg: dict[str, Any], host: str, name: str, fields: dict[str, Any],
        *, rows: tuple[dict[str, Any] | None, ...] = (), own: Any = 0,
    ) -> bool:
        """The one rule for `--no-connectors`: on when the request asks for it or
        any source has it (the seat's own row, its parent, its predecessor, the
        calling seat, the resumed native session). `rows` are the sources this
        start already read, `own` is the stored value of its own name, and a live
        seat's row is in memory, so an ordinary start reads nothing more. An unreadable value refuses the start,
        and so does a seat that cannot run with the option. Runs before the
        claim, so a refusal leaves nothing behind."""
        requested = msg.get("no_connectors")
        if requested is not None and not isinstance(requested, bool):
            raise VerbError("no_connectors_unreadable", "no_connectors must be true or false")
        auth = msg.get("_auth_context") or {}
        known = {str(row["stream_id"]): row for row in rows if row and row.get("stream_id")}
        named = (str(value or "").strip() for value in (
            fields.get("parent_stream_id"), msg.get("parent_stream_id"), msg.get("handoff_from_stream_id"),
            auth.get("stream_id") if auth.get("token_verified") or auth.get("service_authenticated") else None))
        off = _option_on(own, f"{host}:{name}") or requested is True
        for stream_id in sorted({*known, *(value for value in named if ":" in value)}):
            row = (known.get(stream_id) or self.sessions.live_row(stream_id)
                   or await self.store.fetch_session(*stream_id.split(":", 1)))
            if row is not None:
                off = _option_on(row.get("no_connectors"), stream_id) or off
        resumed = msg.get("resume_session_id")
        if resumed is not None and not off and not known:
            # A retained row carries this answer (`sessions_for_claude_session_id`).
            try:
                off = await self.store.read_feature(lambda conn: conn.execute(
                    "SELECT 1 FROM v2_no_connectors_transcripts WHERE claude_session_id=?", (resumed,),
                ).fetchone() is not None)
            except Exception as exc:  # noqa: BLE001 - an unanswered read never means "with connectors"
                raise VerbError("no_connectors_unreadable",
                                "could not read whether this session started without connectors; the start is refused") from exc
        if not off:
            return False
        policy = getattr(self.sessions, "assistant", None)
        seat = {**fields, "host": host}
        if (msg.get("_advisor_session") or authority_restore_request(msg)
                or str(fields.get("role") or "").lower() == "advisor"
                or (policy is not None and (policy.protects(seat) or policy.is_daff_backend(seat)
                                            or policy.is_front_desk_seat(f"{host}:{name}", seat)))):
            raise VerbError("no_connectors_protected_seat",
                            "the assistant seat, the front desk and advisors cannot start without connectors")
        if str(msg.get("command") or "").strip():
            raise VerbError("no_connectors_requires_native_launch",
                            "a raw command cannot start without connectors; name provider claude")
        self._require_claude_without_connectors(msg.get("provider"), routed="routing" in msg or bool(msg.get("handoff")))
        return True

    @staticmethod
    def _require_claude_without_connectors(provider: Any, *, routed: bool = False) -> None:
        if str(provider or "").strip() == "claude" or (routed and not provider):
            return
        raise VerbError("no_connectors_unsupported_provider",
                        f"only Claude seats can start without connectors, not {provider or 'a raw command'}; "
                        "a seat without connectors can start only Claude seats")

    async def _require_connector_locks(self, host: str, account_binding: Any) -> None:
        """Refuse a Claude Code older than the one the locks were measured on."""
        observed = getattr(account_binding, "version", None)
        if account_binding is None:
            machine = self._launch_machine(host, "claude")
            if machine is None:
                raise VerbError("spawn_launch_unavailable", "no target-host Claude launch profile")
            parts = [launch._resolve_local_executable(launch._shell_executable(machine.claude_bin)), "--version"]
            rc, output = await (tmux_transport._exec(*parts, timeout=15.0) if self.hosts is None
                                else self.hosts.run_command(host, *parts, timeout=15.0))
            observed = output.strip() if rc == 0 else None
        found = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?: \(Claude Code\))?", str(observed or ""), re.ASCII)
        if found is None or tuple(map(int, found.groups())) < launch.NO_CONNECTORS_MIN_VERSION:
            needed = ".".join(map(str, launch.NO_CONNECTORS_MIN_VERSION))
            raise VerbError("no_connectors_claude_too_old",
                            f"starting without connectors needs Claude Code {needed} or newer on {host}; "
                            f"found {observed if found else 'an unreadable version'}")

    @staticmethod
    def _name_still_ordinary(check: Any, host: str, name: str) -> Any:
        """The step before the claim's insert, for a start under a given name: a seat
        without connectors may have used the name since the decision."""
        def checked(conn: sqlite3.Connection, now: float) -> Any:
            if _stored_option(conn, host, name) != 0:
                raise VerbError("stream_id_unavailable",
                                f"{host}:{name} was used by a seat without connectors meanwhile; "
                                "nothing was started, try again")
            return check(conn, now) if check is not None else None
        return checked

    def _not_refused(self, check: Any, resumed: Any, source: str | None) -> Any:
        """The same step: the provider may have refused this run, or the work of its thread, since the decision."""
        def checked(conn: sqlite3.Connection, now: float) -> Any:
            if resumed:
                self.store.agents.require_resumable(conn, *resumed)
            if source and self.thread_gate is not None:
                self.thread_gate.require_ruled(conn, source)
            return check(conn, now) if check is not None else None
        return checked

    def _launch_machine(self, host: str, provider: str | None = None) -> "launch.LocalMachine | None":
        """Resolve the PATH-bearing profile for the actual target host."""
        machine = self.machine
        peer = getattr(self.hosts, "peers", {}).get(host) if self.hosts is not None else None
        if peer is not None:
            try:
                machine = (
                    launch.raw_command_machine_from_config(peer)
                    if provider is None
                    else launch.machine_from_config(peer, provider=provider)
                )
            except ValueError as exc:
                code = str(exc).split(":", 1)[0]
                if provider == "cursor" and (code.startswith("cursor_") or code in {"provider_executable_missing", "resume_unsupported_provider"}):
                    raise VerbError(code, cursor_refusal(code)) from exc
                raise VerbError("spawn_launch_unavailable", str(exc)) from exc
        return machine

    async def _stage_launch_token(
        self,
        plan: launch.LaunchPlan,
        *,
        host: str,
        name: str,
        provider: str,
        transport: "tmux_transport.Tmux | None" = None,
    ) -> None:
        """Write the launch token before the pane exists, without argv data."""
        tmux = transport or tmux_transport._ACTIVE_LAUNCH_TMUX.get()
        if tmux is None:
            # Direct resolution tests intentionally exercise pure command
            # construction. A real spawn always sets this context first.
            return
        stager = getattr(tmux, "stage_text", None)
        if not callable(stager):
            raise VerbError(
                "token_stage_failed",
                "target transport cannot stage the private stream token",
            )
        try:
            await stager(plan.stream_token_file, plan.stream_token.encode("utf-8"))
        except Exception as exc:  # never expose transport/token/command bytes
            raise VerbError("token_stage_failed", "private stream token could not be staged") from exc
        self.hooks.on_token_staged(stream_id=f"{host}:{name}", operation=f"spawn:{provider}")

    @staticmethod
    def _envelope_command(command: str, machine: "launch.LocalMachine | None") -> str:
        prefix = launch.agent_orch_path_export(machine)
        return f"{prefix}{command}" if prefix else command

    async def _session_state_for_wait(self, name: str, tmux: "tmux_transport.Tmux") -> str:
        """Read liveness; only explicit ``gone`` permits cleanup."""
        try:
            value = await tmux.session_state(name)
            return value if value in {"alive", "gone"} else "unknown"
        except VerbError as exc:
            if exc.code == "tmux_timeout":
                return "unknown"
            raise
        except Exception:  # noqa: BLE001 - liveness is inconclusive, never death
            return "unknown"

    async def _admitted_live_pane(
        self, host: str, name: str, tmux: "tmux_transport.Tmux", *, expected_generation: str = "",
    ) -> bool:
        """Protect a successor lifecycle; the current spawn may roll itself back."""
        row = await self.store.fetch_session(host, name)
        if (
            not isinstance(row, dict)
            or row.get("status") != "open"
        ):
            return False
        row_generation = str(row.get("session_generation") or "")
        if expected_generation:
            if row_generation == expected_generation:
                return False
            if row_generation:
                return await self._session_state_for_wait(name, tmux) != "gone"
        if not row.get("spec_id"):
            return False
        return await self._session_state_for_wait(name, tmux) != "gone"

    async def _current_spawn_pane_verified_alive(
        self, host: str, name: str, tmux: "tmux_transport.Tmux", *, expected_generation: str,
    ) -> bool:
        """Prove the admitted generation still owns the live tmux pane process."""
        row = await self.store.fetch_session(host, name)
        if (
            not isinstance(row, dict)
            or row.get("status") != "open"
            or str(row.get("session_generation") or "") != expected_generation
        ):
            return False
        stored_pid = str(row.get("pane_pid") or "")
        identity_reader = getattr(tmux, "pane_identity", None)
        if not stored_pid or not callable(identity_reader):
            return False
        try:
            identity = await identity_reader(name)
        except Exception:  # noqa: BLE001 - transport ambiguity is not live proof
            return False
        return bool(
            isinstance(identity, dict)
            and identity.get("pane_pid") == stored_pid
            and identity.get("session_name") == name
        )

    async def _wait_for_created_session(self, name: str, tmux: "tmux_transport.Tmux") -> str:
        """Return alive, gone, or unknown after a timed-out ``new-session``."""
        deadline = time.monotonic() + CREATION_PROBE_TIMEOUT_S
        while True:
            state = await self._session_state_for_wait(name, tmux)
            if state == "alive":
                return "alive"
            if state == "gone":
                return "gone"
            if time.monotonic() >= deadline:
                return "unknown"
            await asyncio.sleep(tmux_transport.POLL_INTERVAL_S)

    # -- observation (bounded polls, never turn-watching) -------------------

    async def _await_provider_ready(
        self, name: str, provider: str, tmux: "tmux_transport.Tmux",
        *, absolute_deadline: float | None = None, observation: list[str] | None = None,
    ) -> "BootReadyOutcome":
        """Poll readiness against one absolute deadline."""
        predicate = READY_PREDICATES[provider]
        start = time.monotonic()
        deadline = float(absolute_deadline) if absolute_deadline is not None else start + BOOT_READY_HARD_DEADLINE_S
        polls = 0
        final_probe = False

        def _outcome(ready: bool, *, reason: str | None = None) -> "BootReadyOutcome":
            return BootReadyOutcome(ready, time.monotonic() - start, polls, reason)

        while True:
            polls += 1
            pane_text = ""
            try:
                pane_text = await tmux.capture(name)
            except VerbError as exc:
                if exc.code != "tmux_timeout":
                    raise
                # A capture timeout is transport ambiguity, not a dead pane.
            now = time.monotonic()
            if pane_text:
                if observation is not None:
                    observation[:] = [pane_text]
                if provider == "claude":
                    readiness = claude_tui_readiness(pane_text)
                    if readiness in CLAUDE_QUESTIONS:
                        return _outcome(False, reason=readiness)
                    if readiness == "ready":
                        return _outcome(True)
                elif provider == "codex" and codex_tui_readiness(pane_text) == CODEX_RESET_BLOCKED:
                    return _outcome(False, reason=CODEX_RESET_BLOCKED)
                elif predicate(pane_text):
                    return _outcome(True)
            if await self._session_state_for_wait(name, tmux) == "gone":
                return _outcome(False, reason="pane_exited")
            if now >= deadline:
                if final_probe:
                    return _outcome(False, reason="timeout")
                final_probe = True
                continue
            await asyncio.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

    @staticmethod
    def _auth_context_marker_path(name: str) -> str:
        """Return lane 5's bounded, injection-safe remote-host marker path."""
        stream_id = f"{AUTH_CONTEXT_MARKER_HOST}:{name}"
        digest = hashlib.sha256(stream_id.encode("utf-8")).hexdigest()
        return f"{AUTH_CONTEXT_MARKER_DIR}/{digest}.code"

    @staticmethod
    def _uses_auth_context_marker(host: str, provider: str) -> bool:
        return bool(AUTH_CONTEXT_MARKER_HOST) and host == AUTH_CONTEXT_MARKER_HOST and provider == "claude"

    async def _clear_auth_context_marker(self, host: str, name: str, provider: str) -> bool:
        """Fence one remote-host Claude launch against a marker from an earlier retry.

        The shim pre-clears too, but that is insufficient: a launch can fail
        before the shim starts.  A successful clear immediately before *every*
        ``tmux.new_session`` is therefore the only authority to accept a later
        marker.  ``Hosts.run_command`` keeps this SSH operation off the daemon
        event loop.  Any transport failure is intentionally indistinguishable
        from generic ``boot_not_ready`` to callers.
        """
        if not self._uses_auth_context_marker(host, provider):
            return True
        if self.hosts is None:
            return False
        try:
            rc, _out = await self.hosts.run_command(
                host,
                "/bin/rm",
                "-f",
                "--",
                self._auth_context_marker_path(name),
                timeout=AUTH_CONTEXT_MARKER_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - absence is not auth evidence
            log.warning("auth-context marker clear failed for %s:%s", host, name)
            return False
        if rc == 0:
            return True
        log.warning("auth-context marker clear returned nonzero for %s:%s", host, name)
        return False

    async def _auth_context_marker_observed(self, host: str, name: str, provider: str) -> bool:
        """Read only the exact lane-5 marker after a fenced remote-host boot failure.

        A missing, unreadable, oversized/truncated, or malformed artifact is
        deliberately not evidence of authentication loss.  It falls through to
        the existing generic boot failure without exposing marker contents.
        """
        if not self._uses_auth_context_marker(host, provider) or self.hosts is None:
            return False
        try:
            rc, out = await self.hosts.run_command(
                host,
                "/usr/bin/head",
                "-c",
                str(AUTH_CONTEXT_MARKER_READ_BYTES),
                self._auth_context_marker_path(name),
                timeout=AUTH_CONTEXT_MARKER_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - missing transport is generic boot failure
            log.warning("auth-context marker read failed for %s:%s", host, name)
            return False
        if rc == 0 and out == AUTH_CONTEXT_MARKER_BYTES.decode("ascii"):
            return True
        if rc != 0:
            log.info("auth-context marker absent or unreadable for %s:%s", host, name)
        else:
            log.warning("auth-context marker bytes invalid for %s:%s", host, name)
        return False

    async def _await_marker(
        self, name: str, marker: str, timeout: float, *, since: str | None = None,
        tmux: tmux_transport.Tmux | None = None, reset_guard: bool = False,
        absolute_deadline: float | None = None,
        observation: list[str] | None = None,
    ) -> bool:
        """Poll a boot or receipt marker; `since` excludes an old matching echo."""
        tmux = tmux or self.tmux
        needle = tmux_transport.collapse_ws(marker)
        anchor = tmux_transport.collapse_ws(since) if since is not None else None
        if anchor is not None and needle and needle not in anchor:
            anchor = None
        timeout = max(0.01, float(timeout))
        deadline = time.monotonic() + timeout
        if absolute_deadline is not None:
            deadline = min(deadline, float(absolute_deadline))
        previous = ""
        while True:
            raw_capture = ""
            try:
                raw_capture = await tmux.capture(name)
            except VerbError as exc:
                if exc.code != "tmux_timeout":
                    raise
            if observation is not None and raw_capture:
                observation[:] = [raw_capture]
            if reset_guard and raw_capture and codex_reset_interstitial_visible(raw_capture):
                raise VerbError(
                    CODEX_RESET_BLOCKED,
                    "Codex TUI displayed a usage-limit reset offer; automated input is blocked until a verified operator resolves it",
                    readiness_reason=CODEX_RESET_BLOCKED,
                    reset_blocked=True,
                    retryable=False,
                    nonretryable=True,
                    pane_preserved=True,
                    startup_input_blocked=True,
                    do_not_retry=True,
                )
            now = time.monotonic()
            cap = tmux_transport.collapse_ws(raw_capture)
            changed = bool(cap) and cap != previous
            if changed:
                previous = cap
                deadline = max(deadline, now + timeout)
                if absolute_deadline is not None:
                    deadline = min(deadline, float(absolute_deadline))
            haystack = tmux_transport.new_since(anchor, cap) if anchor is not None else cap
            if needle and needle in haystack:
                return True
            if await self._session_state_for_wait(name, tmux) == "gone":
                return False
            if now >= deadline and (absolute_deadline is not None or not changed):
                return False
            await asyncio.sleep(min(
                tmux_transport.POLL_INTERVAL_S,
                max(0.0, deadline - time.monotonic()),
            ))

    async def _confirm_brief_delivery(
        self, name: str, brief: str, before: str, provider: str, tmux: tmux_transport.Tmux,
        *, host: str | None = None, watermark: EventWatermark | None = None,
        absolute_deadline: float | None = None, proof_timeout_s: float | None = None,
    ) -> bool:
        """Receipt for a freshly pasted spawn brief. A confirmed receipt means
        the brief was SUBMITTED, not merely pasted — a `spawn.ok` that returned
        on a pane echo of an *unsubmitted* draft (Enter lost to the paste→submit
        buffer race) is the racy initial-prompt loss: `spawn.ok` with an idle
        pane and nothing delivered.

        Explicit-`command` path (no provider TUI — the smoke stub, a
        line-oriented CLI): the process echoes ONLY a submitted line, so the
        anchored pane echo IS submission proof. Keep the fast echo receipt
        (578a6d7a anchored semantics; remote tells use `_await_marker` directly
        and are untouched). Provider and remote-spawn paths use only the exact
        durable post-watermark USER event."""
        authoritative_host = host or self.sessions.local_host
        if provider not in SUBMIT_PREDICATES and authoritative_host == self.sessions.local_host:
            needle = tmux_transport.collapse_ws(tmux_transport.receipt_needle(brief))
            return await self._await_marker(name, needle, tmux_transport.RECEIPT_TIMEOUT_S, since=before, tmux=tmux)
        return await self._confirm_submission(
            name, brief, before, provider, tmux, host=host, watermark=watermark,
            absolute_deadline=absolute_deadline, proof_timeout_s=proof_timeout_s,
        )

    async def _watermark_before_action(
        self, stream_id: str, *, absolute_deadline: float | None = None,
    ) -> EventWatermark:
        """Take a bounded pre-action watermark when the proof supports it.

        Older injected proof doubles only expose ``watermark()``; retain that
        seam while the production proof uses its retry-capable API.
        """
        waiter = getattr(self.submission_proof, "wait_for_watermark", None)
        if callable(waiter):
            kwargs: dict[str, Any] = {"timeout_s": PROOF_FAST_WAIT_S}
            if absolute_deadline is not None:
                kwargs["absolute_deadline"] = absolute_deadline
            return await waiter(stream_id, **kwargs)
        return await self.submission_proof.watermark(stream_id)

    @staticmethod
    def _spawn_fenced_watermark(watermark: EventWatermark) -> EventWatermark:
        """Boundary for proving a spawn's own brief when the pre-paste read failed.

        A spawn's seat is a brand-new, generation-fenced stream, so the only USER
        event that can carry its brief is the spawn's own paste. When the Store
        was unreadable before the paste (restart or load), boundary 0 inside that
        fence loses nothing; the receipt keeps the original unreachable record.
        """
        if watermark.state == "reachable":
            return watermark
        return EventWatermark(watermark.stream_id, 0, "reachable")

    async def _confirm_submission(
        self, name: str, brief: str, before: str, provider: str, tmux: tmux_transport.Tmux,
        *, host: str | None = None, watermark: EventWatermark | None = None,
        absolute_deadline: float | None = None, proof_timeout_s: float | None = None,
    ) -> bool:
        """Confirm only through the exact durable post-watermark USER event."""
        del before, provider, tmux
        stream_id = f"{host or self.sessions.local_host}:{name}"
        watermark = watermark or await self.submission_proof.watermark(stream_id)
        proof_timeout = (
            PROOF_TERMINAL_BOUND_S
            if proof_timeout_s is None else max(0.0, float(proof_timeout_s))
        )
        if absolute_deadline is not None:
            proof_timeout = min(
                proof_timeout,
                max(0.0, float(absolute_deadline) - time.monotonic()),
            )
        if proof_timeout <= 0:
            self._submission_proof_failures[stream_id] = (
                "readiness_deadline_expired_before_submission_proof"
            )
            return False
        observed: EventProof = await self.submission_proof.wait(
            stream_id,
            expected_text=brief,
            watermark=watermark,
            timeout_s=proof_timeout,
        )
        if observed.proven:
            self._submission_proof_failures.pop(stream_id, None)
            return True
        self._submission_proof_failures[stream_id] = observed.reason or "submission_proof_pending"
        return False

    async def _confirm_native_initial_prompt(
        self, stream_id: str, text: str, *, absolute_deadline: float | None = None,
    ) -> EventProof:
        """Use first-event ingest as the sole native-delivery confirmation."""
        timeout_s = SPAWN_SUBMISSION_PROOF_BOUND_S
        if absolute_deadline is not None:
            timeout_s = min(timeout_s, max(0.0, absolute_deadline - time.monotonic()))
        waiter = getattr(self.submission_proof, "wait_for_initial_user_event", None)
        if not callable(waiter):
            return EventProof(
                "unreachable", stream_id, 0,
                reason="initial_event_proof_unavailable",
            )
        proof = asyncio.create_task(waiter(stream_id, expected_text=text, timeout_s=timeout_s))
        host, name = self.sessions.split(stream_id)
        tmux = self._tmux_for(host)

        signed_out = False

        async def recover_dialog():
            from boot_ready import codex_trust_dialog_visible
            nonlocal signed_out
            while not proof.done():
                try:
                    pane = await tmux.capture(name)
                    if codex_sign_in_visible(pane):
                        signed_out = True
                        proof.cancel()
                        return
                    if (not proof.done() and stream_id not in self._native_trust_entered
                            and not codex_reset_interstitial_visible(pane)
                            and codex_trust_dialog_visible(pane)):
                        # Mark before input: ambiguity never authorizes a second Enter.
                        self._native_trust_entered.add(stream_id)
                        log.warning("native trust_dialog recovery stream=%s action=single_enter", stream_id)
                        await tmux.answer_first_trust(name)
                except Exception:
                    log.debug("native proof pane recovery unavailable stream=%s", stream_id, exc_info=True)
                await asyncio.sleep(NATIVE_TRUST_POLL_S)

        recovery = asyncio.create_task(recover_dialog())
        try:
            return await proof
        except asyncio.CancelledError:
            if not signed_out:
                raise
            return EventProof("pending", stream_id, 0, reason=CODEX_SIGN_IN_REQUIRED)
        finally:
            recovery.cancel()
            if not proof.done():
                proof.cancel()
            await asyncio.gather(recovery, proof, return_exceptions=True)

    async def _notice_native_delivery_failure(self, host, name, request_id, parent_id, code, pane):
        from boot_ready import codex_trust_dialog_visible
        classification = ("reset_interstitial" if codex_reset_interstitial_visible(pane)
                          else "trust_dialog" if codex_trust_dialog_visible(pane) else "silent")
        log.warning("native_initial_prompt_delivery_failed stream=%s key=%s failure_code=%s pane=%s",
                    f"{host}:{name}", request_id, code, classification)
        await self.hooks.on_native_delivery_failed(host, name, request_id, parent_id, code, classification)

    # -- spawn -------------------------------------------------------------

    async def drain_background_spawns(self, timeout_s: float = SHUTDOWN_SPAWN_DRAIN_S) -> dict[str, int]:
        """Graceful-shutdown handoff for admitted spawns (restart continuity).

        Requester disconnects never cancel a spawn, so at shutdown its task is
        still running. Cancel it while the store is running so the interruption
        path persists its durable handoff (retained intent, `indeterminate`
        outcome for an admitted row, owner released for the next instance)
        instead of losing those writes to "store is not running" at loop
        teardown. Never touches panes."""
        pending = [task for task in self._background_spawns if not task.done()]
        deadline = time.monotonic() + timeout_s
        # Let a spawn finish an in-progress watermark-to-paste step, using at most
        # half the budget: cancelling between them strands a live pane that
        # adoption must not paste. The cancellation wait gets what remains of
        # the same deadline.
        settle_deadline = time.monotonic() + timeout_s / 2
        while (
            any(task in self._delivery_critical and not task.done() for task in pending)
            and time.monotonic() < settle_deadline
        ):
            await asyncio.sleep(0.02)
        for task in pending:
            task.cancel()
        unfinished: set[asyncio.Task[Any]] = set()
        if pending:
            remaining = max(0.0, deadline - time.monotonic())
            _done, unfinished = await asyncio.wait(pending, timeout=remaining)
        if pending:
            log.info("drained in-flight spawns at shutdown: cancelled=%d unfinished=%d",
                     len(pending), len(unfinished))
        return {"cancelled": len(pending), "unfinished": len(unfinished)}

    @staticmethod
    def _finish_background_spawn(task: asyncio.Task[Any], pending: set[asyncio.Task[Any]]) -> None:
        pending.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except VerbError:
            pass
        except Exception:  # noqa: BLE001 - the terminal outcome is already durable
            log.exception("background spawn obligation failed after requester disconnect")

    async def _publish_spawn_state(
        self, host: str, name: str, state: str, *, queue_handle: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        async with self.sessions._lifecycle_lock(host, name):
            row = await self.store.update_session(host, name, bootstrap_state=state)
            if row is not None:
                projection = {"bootstrap_state": state, "queue_handle": queue_handle}
                if reason is not None:
                    projection["reason"] = reason
                self.sessions.apply_durable(
                    f"{host}:{name}", **projection,
                )
        if row is not None:
            if emit_if_changed := getattr(getattr(self.sessions, "_inventory_emitter", None), "emit_if_changed", None):
                await emit_if_changed(immediate=True)

    @staticmethod
    def _unknown_prompt_fields(receipt: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(receipt, dict) or receipt.get("failure_code") != "spawn_delivery_unknown" or receipt.get("state") != "indeterminate":
            return {}
        return {
            "seat_admission_committed": True,
            "prompt_submission_status": "unknown",
            "action_status": "unknown",
            "confirmation_status": "pending",
            "confirmation_pending": True,
            "do_not_respawn": True,
            "retry_guidance": (
                "Prompt submission is unknown. Inspect or await the original seat; do not retry the prompt. "
                "Use the existing authorized close flow before explicitly requesting a new seat. "
                "Closing does not undo provider work."
            ),
        }

    @staticmethod
    def _starting_spawn_reply(
        host: str, name: str, request_id: str, reason: str,
        delivery_receipt: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        receipt = dict(delivery_receipt or {})
        receipt.setdefault("state", receipt.get("delivery_status") or ("pending" if receipt else "not_requested"))
        stream_id = f"{host}:{name}"
        return {
            "type": "spawn.ok", "ok": True, "request_id": request_id,
            "stream_id": stream_id, "state": "starting", "reason": reason,
            "session": {
                "stream_id": stream_id, "host": host, "session_name": name,
                "state": "starting",
                "bootstrap_state": receipt.get("bootstrap_state", "starting"),
            },
            "initial_prompt_delivery": receipt,
            **SpawnCtl._unknown_prompt_fields(receipt),
        }

    async def _replay_retired_handoff(self, msg: dict[str, Any], local_host: str,
                                      owner: dict[str, Any]) -> dict[str, Any]:
        """A retired protected source reads back only its own handoff receipt.

        No snapshot, admission, reservation, transfer or authority revival: a
        missing, foreign or altered receipt fails closed.
        """
        host = str(msg.get("host") or local_host).strip()
        key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        if not key:
            raise VerbError("assistant_handoff_receipt_unavailable", "a receipt replay needs its idempotency key")

        async def verify(payload):
            try:
                await self.store.retired_assistant_handoff_receipt(
                    host, key, owner, lifecycle_authority.logical_payload_hash(payload))
            except lifecycle_authority.AuthorityError as exc:
                raise VerbError(exc.code, str(exc)) from exc

        try:
            await verify(msg)
        except VerbError as exc:
            # Only a matching owner and key reach the payload comparison.
            # Do not dereference an uploaded prompt before that check.
            if exc.code != "idempotency_key_conflict" or not _needs_objective(msg):
                raise
            try:
                brief = await self._brief_from_message(msg)
            except VerbError:
                raise exc from None
            await verify({**msg, "objective": derived_objective(brief, msg.get("title"))})
        record = await self.store.spawn_record_for_key(host, key)
        if record is None:
            raise VerbError("assistant_handoff_receipt_unavailable", "no stored outcome for this handoff")
        reply = await self._reply_from_replay(
            host, str(msg.get("request_id") or ""), record["kind"], record["row"], key,
            dead_is_error=False)
        reply["do_not_respawn"] = True
        return reply

    def _check_fresh_model(self, msg: dict[str, Any], host: str, *, continuation: tuple[str, str, str] | None = None) -> None:
        """Only trusted Python callers supply a tuple from their durable record.

        No payload field or service-auth label grants continuation. Handoffs are
        checked separately against their stored source by _resolve_handoff.
        """
        provider, model = msg.get("provider"), msg.get("model")
        try:
            if continuation is not None:
                expected = resolve_spawn(provider=continuation[0], model=continuation[1],
                                         effort=continuation[2], host=host)
                actual = resolve_spawn(provider=provider, model=model, effort=msg.get("effort"), host=host)
                keys = ("provider", "model", "effort")
                if any(expected[key] != actual[key] for key in keys):
                    raise VerbError("continuation_tuple_mismatch", "continuation must preserve the stored provider/model/effort")
            elif not msg.get("handoff") and provider and model:
                require_spawnable(provider, model)
        except SpawnProfileError as exc:
            raise VerbError(exc.code, str(exc)) from exc

    @reply_scope
    async def spawn(self, msg: dict[str, Any], local_host: str, *, continuation: tuple[str, str, str] | None = None) -> dict[str, Any]:
        """Keep the durable spawn obligation running after request cancellation."""
        from provider_accounts import AccountError, reject_overrides
        msg = _one_spelling(msg)
        try:
            reject_overrides(msg, allow_account=True)
        except AccountError as exc:
            raise VerbError(str(exc), str(exc), **exc.context) from None
        retired = (msg.get("_auth_context") or {}).get("retired_handoff_owner")
        if retired:
            # This existing path verifies the exact stored receipt and cannot
            # launch, mutate a default or revive the retired caller's authority.
            return await self._replay_retired_handoff(msg, local_host, retired)
        self._check_fresh_model(msg, str(msg.get("host") or local_host), continuation=continuation)
        if "account" in msg:
            try:
                runtime = getattr(self, "account_runtime", None)
                if runtime is None: raise AccountError("account_feature_off")
                await runtime.authorize_choice(msg)
            except AccountError as exc:
                raise VerbError(str(exc), exc.detail, **exc.context) from None
        # Objectives are required only for parented child spawns (roster projection);
        # a top-level/handoff spawn derives one, and the brief is read only then.
        supported, parent = msg.get("objective_supported"), msg.get("parent_stream_id")
        obj = msg.get("objective")
        brief = await self._brief_from_message(msg) if _needs_objective(msg) else ""
        objective, objective_source, error = resolve_objective(
            obj, objective_supported=supported, parent_stream_id=parent,
            brief=brief, title=msg.get("title"), objective_source=msg.get("objective_source"),
        )
        if error:
            raise VerbError(error, error)
        auth = msg.get("_auth_context") or {}
        if (auth.get("service_authenticated") and auth.get("service_actor") == "daemon:scheduler"
                and msg.get("objective_source") == "derived"):
            objective_source = "derived"
        # Caller-supplied provenance cannot relabel a resolved objective.
        msg = {**deepcopy(msg), "objective": objective, "objective_source": objective_source}
        if "no_watch" in msg and not isinstance(msg["no_watch"], bool):
            raise VerbError("invalid_request", "no_watch must be boolean")
        if continuation is not None:
            msg["_verified_continuation"] = True
        admission: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        from store_host_transfer import actor_context
        auth = msg.get('_auth_context') or {}
        context = None
        if auth.get('token_verified'):
            from store_host_transfer import TransferError
            state = await self.store.transfer_authority_state(auth.get('stream_id'), auth.get('session_generation'))
            if state:
                raise TransferError('authority_' + state)
        # A second live call must be able to observe a published handoff
        # while the first call still holds the actor lock.
        host = str(msg.get("host") or local_host).strip()
        key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        if msg.get("handoff") and (host, key) in self._handoffs:
            record = await self.store.spawn_record_for_key(host, key)
            if record and record["kind"] == "terminal" and record["row"]["state"] == "delivered":
                row = record["row"]
                (msg.get("_auth_context") or {}).pop("wip_decision", None)
                if self._spawn_payload_hash(msg) != row.get("request_payload_hash"):
                    raise VerbError("idempotency_key_conflict", "key belongs to a different spawn request")
                return await self._reply_from_replay(host, str(msg.get("request_id") or ""),
                    "terminal", row, key, dead_is_error=False)
        if auth.get('token_verified'):
            context = actor_context.set((auth.get('stream_id'), auth.get('session_generation')))
        try:
            # Shutdown may have drained all starts while we checked the assistant's authority.
            if msg.get("_assistant_model") and (refusal := self.assistant_model.startup_refusal()):
                raise refusal
            task = asyncio.create_task(self._spawn_effect_guarded(msg, local_host, admission=admission))
            # Only this external request's own effect task may spend its decision.
            from account_runtime import transfer_ingress
            transfer_ingress("spawn", task)
        finally:
            if context is not None:
                actor_context.reset(context)
        self._background_spawns.add(task)
        def finish(done: asyncio.Task[Any]) -> None:
            self._finish_background_spawn(done, self._background_spawns)
            if admission.done():
                return
            try:
                admission.set_result(done.result())
            except BaseException as exc:  # propagate pre-admission rejection to dispatch
                admission.set_exception(exc)

        task.add_done_callback(finish)
        reply = await asyncio.shield(admission)
        # Keyed initial replies carry the truthful admitted enumeration too (AC9).
        idempotency_key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        if (
            idempotency_key and isinstance(reply, dict)
            and "admitted_count" not in reply
            and reply.get("type") == "spawn.ok"
        ):
            host = str(msg.get("host") or local_host).strip()
            reply.update(await self._admitted_for_key(host, idempotency_key))
        if isinstance(reply, dict) and reply.get("type") == "spawn.ok":
            session = reply.get("session") or {}
            if not msg.get("handoff") and qa_dispatch.classified(msg, session):
                stream = str(reply.get("stream_id") or "")
                generation = session.get("session_generation")
                if not generation and ":" in stream:
                    try:
                        current = await self.store.fetch_session(*stream.split(":", 1))
                        generation = (current or {}).get("session_generation")
                    except Exception:
                        pass
                warning = await qa_dispatch.scope_warning(self.store, stream, generation)
                if warning:
                    reply.setdefault("warnings", []).append(warning)
            checkpoint = await self.work_checkpoint_warning(msg, str(reply.get("stream_id") or ""))
            if checkpoint is not None:
                reply["work_checkpoint"] = checkpoint
        return reply

    async def _spawn_effect_guarded(self, msg, local_host, *, admission=None):
        """The detached obligation owns the lease through outcome and cleanup.

        Its waiting RPC must not hold this same lock: losing that request does
        not cancel the durable launch, and retirement must drain the launch.
        """
        from store_host_transfer import actor_context
        actor = actor_context.get()
        lock_factory = getattr(self.sessions, 'actor_effect_lock', None)
        reset = actor_context.set(actor)
        try:
            if actor and all(actor) and lock_factory is not None:
                fence = lock_factory(actor)
                # A plain launch holds the command side only, so the seat's reply to the
                # operator does not wait for a boot. A handoff or resume changes a seat's
                # generation and a protected role its authority: those keep the whole fence.
                protected = getattr(getattr(self.sessions, "assistant", None), "roles", ())
                if not (msg.get("handoff") or msg.get("handoff_from_stream_id")
                        or msg.get("resume_session_id") is not None
                        or isinstance(msg.get("role"), str) and msg["role"] in protected):
                    fence = getattr(fence, "commands", fence)
                async with fence:
                    await self.store.require_current_actor(*actor)
                    return await self._spawn_guarded(msg, local_host, admission=admission)
            return await self._spawn_guarded(msg, local_host, admission=admission)
        finally:
            actor_context.reset(reset)

    @reply_scope
    async def _spawn_guarded(
        self,
        msg: dict[str, Any],
        local_host: str,
        *,
        admission: asyncio.Future[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        policy = getattr(self.sessions, "assistant", None)
        if policy is None:
            return await self._spawn_resume_guarded(msg, local_host, admission=admission)
        async with policy.spawn(msg, str(msg.get("host") or local_host).strip()):
            source_id = str(msg.get("handoff_from_stream_id") or "")
            auth = msg.get("_auth_context") or {}
            source = (await self.store.fetch_session(*source_id.split(":", 1))
                      if ":" in source_id else None)
            if (msg.get("handoff") and auth.get("service_actor") == "daemon:scheduler"
                    and (policy.protects(source) or (policy.role and msg.get("role") == policy.role))):
                # Protected spawn serialization is already held. Take authority
                # before lifecycle, then retain both through boot and retirement.
                host, name = source_id.split(":", 1)
                async with policy.authority_lock, self.sessions._lifecycle_lock(host, name):
                    source = await self.store.fetch_session(host, name)
                    generation = self._scheduled_handoff_generation(msg, source, policy)
                    task = asyncio.current_task()
                    self._handoff_fences[task] = (source_id, generation)
                    try:
                        return await self._spawn_resume_guarded(msg, local_host, admission=admission)
                    finally:
                        self._handoff_fences.pop(task, None)
            return await self._spawn_resume_guarded(msg, local_host, admission=admission)

    async def _spawn_resume_guarded(
        self,
        msg: dict[str, Any],
        local_host: str,
        *,
        admission: asyncio.Future[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Serialize one native session identity through complete admission.

        The ordinary stream-name reservation cannot protect a purged-row resume:
        two requests could otherwise mint different v2 names for one transcript.
        Holding this process-local lock until the first request has either opened
        its row or released its failed reservation makes the second request
        re-resolve against durable lifecycle state.
        """
        raw_resume = msg.get("resume_session_id")
        if raw_resume is None:
            return await self._spawn_impl(msg, local_host, admission=admission)
        session_id = self._canonical_resume_id(raw_resume)
        host = str(msg.get("host") or local_host).strip()
        lock = self._resume_locks.setdefault(f"{host}:{session_id}", asyncio.Lock())
        async with lock:
            if str(msg.get("provider") or "").strip() == "cursor":
                try:
                    return await self._spawn_impl(msg, local_host, admission=admission)
                except _DeliveredCodexResume as delivered:
                    return delivered.reply
            if str(msg.get("provider") or "").strip() != "codex":
                return await self._spawn_impl(msg, local_host, admission=admission)
            generation = assistant_restore.service_session_generation(msg) or uuid.uuid4().hex
            task = asyncio.current_task()
            self._codex_resume_generations[task] = generation
            try:
                return await self._spawn_impl(msg, local_host, admission=admission)
            except _DeliveredCodexResume as delivered:
                return delivered.reply
            finally:
                self._codex_resume_generations.pop(task)

    async def admit_schedule(
        self, msg: dict[str, Any], local_host: str, *, admission_name: str
    ) -> dict[str, Any]:
        policy = getattr(self.sessions, "assistant", None)
        if policy is None:
            return await self._admit_schedule(msg, local_host, admission_name=admission_name)
        async with policy.spawn(msg, str(msg.get("host") or local_host).strip()):
            return await self._admit_schedule(msg, local_host, admission_name=admission_name)

    async def _admit_schedule(
        self, msg: dict[str, Any], local_host: str, *, admission_name: str
    ) -> dict[str, Any]:
        """Run the read-only portion of immediate-spawn admission.

        Scheduling freezes this measured result; it must not reserve a stream,
        stage a token, create a pane, or otherwise begin dispatch.
        """
        host = str(msg.get("host") or local_host).strip()
        if host != local_host and str(msg.get("provider") or "").strip() == "cursor":
            # Refused first, as an immediate start does, so no host answer can hide the sentence.
            raise VerbError("cursor_remote_unsupported", cursor_refusal("cursor_remote_unsupported"))
        # Everything up to the lane check is local, so a refused insert never
        # contacts the target; an unknown target is still refused first.
        self.require_known_host(host, local_host, "schedule.insert")
        brief = await self._brief_from_message(msg)
        if brief:
            tmux_transport.assert_injectable(brief, "brief")
        # Reject retired explicit requests before consulting Settings, as immediate spawn does.
        self._check_fresh_model(msg, host)
        model_routing = self.store.model_routing.launch
        binding = await self._resolve_spec_binding(msg, host, admission_name)
        msg = await model_routing.prepare(self, msg, host, schedule=True, binding=binding)
        self._check_fresh_model(msg, host)
        if getattr(binding, "grant_reads", None):
            # Admission only records the grants; the fired spawn settles them again on the writer.
            binding["spec_binding_provenance"] = await self.store.read_feature(
                lambda conn: settle_spawn_grants_conn(conn, binding["spec_binding_provenance"], binding.grant_reads))
        if self.start_threads is not None and self.start_threads._commission(msg):
            await self.store.read_feature(lambda conn: self.start_threads.check_claim(conn, msg, binding), slow=True)
        await self._lane_admission(msg, binding, msg.get("role"), scheduling=True)
        if host != local_host:
            await self.hosts.ensure_reachable(host, "schedule.insert")
        provider = str(msg.get("provider") or "").strip()
        requested_model = msg.get("model")
        requested_effort = msg.get("effort")
        try:
            if msg.get("handoff"):
                resolved = await self._resolve_handoff(msg, host, name=admission_name)
            elif msg.get("schema") is not None:
                resolved = validate_v2(
                    schema=str(msg["schema"]), provider=provider,
                    model=str(requested_model or ""), effort=str(requested_effort or ""),
                    host=host, spawn_profile=str(msg.get("spawn_profile") or ""),
                    catalog_version=str(msg.get("catalog_version") or ""),
                    resolution_source=str(msg.get("resolution_source") or ""),
                )
            else:
                resolved = resolve_spawn(
                    provider=provider or None, model=requested_model,
                    effort=requested_effort, host=host, legacy=True,
                )
        except SpawnProfileError as exc:
            raise VerbError(exc.code, str(exc)) from exc
        resolved_provider = str(resolved["provider"])
        account_msg = await self._retain_handoff_account(msg)
        runtime = getattr(self, "account_runtime", None)
        if resolved_provider == "cursor":
            # The same refusals, in the same order, as an immediate start.
            if host != local_host:
                raise VerbError("cursor_remote_unsupported", cursor_refusal("cursor_remote_unsupported"))
            if "account" in account_msg:
                raise VerbError("cursor_named_accounts_unsupported",
                                cursor_refusal("cursor_named_accounts_unsupported"))
        if "account" in account_msg:
            if runtime is None:
                raise VerbError("account_feature_off", "named accounts are unavailable")
            from provider_accounts import AccountError
            try:
                if resolved_provider in {"cursor", "gemini"}:
                    raise AccountError(f"{resolved_provider}_named_accounts_unsupported")
                await runtime.choose_launch(host=host, provider=resolved_provider,
                    model=resolved["model"], effort=resolved["effort"], message=account_msg)
            except AccountError as exc:
                raise VerbError(str(exc), exc.detail, **exc.context) from None
        if not str(msg.get("command") or "").strip() and self._launch_machine(host, resolved_provider) is None:
            raise VerbError("spawn_launch_unavailable", "no target-host machine profile for scheduled spawn")
        qa = await qa_dispatch.admit(self.store, msg,
            row={**binding, "role": resolved.get("role", msg.get("role")), "phase": msg.get("phase")},
            reviewer=f"{host}:{admission_name}", generation="", msg_id=0,
            check_only=True, handoff=bool(msg.get("handoff")))
        return {
            **({"account": account_msg["account"]} if "account" in account_msg else {}),
            **({"routing": msg["routing"]} if "routing" in msg else {}),
            "qa_owner_generation": (qa or {}).get("coordinator_generation"),
            "host": host,
            "role": resolved.get("role", msg.get("role")),
            "requested_provider": msg.get("requested_provider", msg.get("provider")),
            "requested_model": msg.get("requested_model", msg.get("model")),
            "requested_effort": msg.get("requested_effort", msg.get("effort")),
            "resolved_provider": resolved_provider,
            "resolved_model": str(resolved["model"]),
            "resolved_effort": str(resolved["effort"]),
            "spec_binding": binding,
        }

    @staticmethod
    def _spawn_payload_hash(msg: dict[str, Any]) -> str:
        """Content hash of the logical spawn request for same-key conflict
        detection. Excludes the volatile identity fields (`request_id`,
        `idempotency_key`) so a legitimate same-key retry of the SAME request
        matches, while a same-key reuse for a DIFFERENT spawn is a conflict.
        rpc_delivery_determinism lane."""
        # Capability/provenance metadata must not break a pre-hotfix explicit retry.
        msg = msg.get("_routing_wire", msg)
        volatile = {"request_id", "idempotency_key", "objective_supported", "objective_source", "_verified_continuation",
                    "_start_thread", "_thread_operation", "_handoff_source_generation", "_without_advisor"}
        canonical = {k: msg[k] for k in sorted(msg) if k not in volatile}
        if isinstance(canonical.get("_auth_context"), dict):
            canonical["_auth_context"] = {key: value for key, value in canonical["_auth_context"].items()
                                          if key != "configured_recovery_explicit_spec_ids"}
        return hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()

    async def _admitted_for_key(self, host: str, idempotency_key: str) -> dict[str, Any]:
        """Truthful admitted-session enumeration for an idempotency key (AC9): the
        distinct stream ids admitted for this key across reservations + outcomes.
        The atomic claim guarantees exactly one, but the response ENUMERATES so a
        caller can never be told `reconciled` while unreported duplicates exist —
        a success signal that under-reports duplicates is worse than an error.
        rpc_delivery_determinism lane."""
        names = await self.store.admitted_session_names_for_key(host, idempotency_key)
        streams = [f"{host}:{n}" for n in names]
        return {
            "admitted_count": len(streams),
            "admitted_sessions": streams,
            "admitted_scope": "idempotency_key",
            "admitted_set_authoritative": True,
        }

    async def _replayed_seat_dead_reason(
        self, host: str, name: str, session: dict[str, Any] | None,
    ) -> str | None:
        """Why a replayed delivered seat is dead, or None when death is unproved.

        Stored state only selects the candidates (a closed row, or an open row
        observed `pane_dead`); it never proves death, because a close can record
        intent (offline close) and a pane observation can be stale. Death is a
        fresh `session_state` of `gone`; `alive` and `unreachable` are not."""
        if session is None:
            durable = await self.store.fetch_session(host, name)
            if durable is None or str(durable.get("status") or "") == "open":
                return None
            reason = "closed"
        elif session.get("pane_status") == "pane_dead":
            reason = "pane_dead"
        else:
            return None
        if await self._tmux_for(host).session_state(name) != "gone":
            return None
        return reason

    async def _reply_from_replay(
        self, host: str, request_id: str, kind: str, row: dict[str, Any],
        idempotency_key: str, *, dead_is_error: bool = True, caller=None,
    ) -> dict[str, Any]:
        """Build the truthful reply for a same-key spawn that the atomic claim
        resolved to an existing session — no second pane. Carries the AC9 admitted
        enumeration. rpc_delivery_determinism lane.

        A delivered seat that a fresh probe proves gone is a typed
        `replayed_stream_dead` error, so the caller passes a new key instead of
        receiving a dead stream id as success. `dead_is_error=False` keeps the
        plain replies for a retired handoff source reading back its receipt."""
        recorded_name = str(row.get("session_name") or "")
        recorded_request_id = str(row.get("request_id") or request_id)
        receipt = row.get("delivery_receipt")
        if not isinstance(receipt, dict):
            receipt = {"state": str(row.get("reason") or "not_requested")}
        admitted = await self._admitted_for_key(host, idempotency_key)
        if receipt.get("model_routing"):
            admitted["model_routing"] = receipt["model_routing"]
        if kind == "terminal":
            state = str(row.get("state"))
            if state == "delivered":
                operation = receipt.get("handoff")
                if operation and handoffs.unfinished(operation) and caller:
                    auth = caller.get("_auth_context") or {}
                    expected = operation.get("authorization") or {}
                    if (operation.get("kind") in ("self", "parent") and auth.get("token_verified")
                            and (auth.get("stream_id"), auth.get("session_generation"))
                            == (expected.get("actor"), expected.get("generation"))
                            and self._spawn_payload_hash(caller) == row.get("request_payload_hash")):
                        operation = await handoffs.recover(self, operation, caller=True)
                        receipt = {**receipt, "handoff": operation}
                if operation:
                    # A dead successor is a manual handoff stop. Never advise
                    # respawning it under a new request.
                    dead_is_error = False
                # A terminal DELIVERED outcome with a still-live row is the clean
                # replay: same spawn.ok, same stream id, no new pane.
                session = self.sessions.get(f"{host}:{recorded_name}")
                if operation and (not session or session.get("status") != "open"
                                  or session.get("session_generation") != operation.get("successor_generation")):
                    return {"type": "spawn.ok", "ok": True, "request_id": recorded_request_id,
                            "stream_id": f"{host}:{recorded_name}", "replayed": True,
                            "do_not_respawn": True, "handoff": operation,
                            "initial_prompt_delivery": receipt, **admitted}
                if dead_is_error:
                    dead_reason = await self._replayed_seat_dead_reason(host, recorded_name, session)
                    if dead_reason is not None:
                        raise VerbError(
                            "replayed_stream_dead",
                            f"spawn for this idempotency_key was delivered to {host}:{recorded_name}, "
                            f"which is dead ({dead_reason}); pass a new idempotency_key to start a fresh seat",
                            replayed=True,
                            dead_reason=dead_reason,
                            stream_id=f"{host}:{recorded_name}",
                            spawn_request_id=recorded_request_id,
                            **admitted,
                        )
                if session is not None:
                    return {
                        "type": "spawn.ok", "ok": True,
                        "stream_id": f"{host}:{recorded_name}",
                        "session": session,
                        "initial_prompt_delivery": receipt,
                        **({"handoff": receipt["handoff"]} if "handoff" in receipt else {}),
                        "replayed": True,
                        **admitted,
                    }
                # Delivered, but the row is gone (retention purge, or a later
                # close) — NOT a failure. Point the caller at the durable request
                # id to reconcile; never mint a second pane, never fake a failure.
                reply = self._starting_spawn_reply(
                    host, recorded_name, recorded_request_id,
                    "replayed_delivered_no_live_row", receipt,
                )
                reply.update(admitted)
                return reply
            if state == "indeterminate" and await self._reservation_retained(host, recorded_name, recorded_request_id):
                # An interrupted/unproven spawn whose recovery handle is still
                # retained is being reconciled, not failed: replay it as the
                # same in-flight starting handle (no second pane).
                reply = self._starting_spawn_reply(
                    host, recorded_name, recorded_request_id,
                    "reconciling_interrupted_spawn", receipt,
                )
                reply.update(admitted)
                return reply
            # Cancellation or unresolved non-delivered outcomes retain their
            # existing result. Failed outcomes are eligible for a new claim.
            recorded_reason = str(row.get("reason") or "spawn_failed")
            code = recorded_reason.split(":", 1)[0].strip() or "spawn_failed"
            raise VerbError(
                code,
                f"replayed terminal {state} spawn for idempotency_key: {recorded_reason}",
                replayed=True,
                outcome_class="failed",
                initial_prompt_delivery=receipt,
                stream_id=f"{host}:{recorded_name}",
                spawn_request_id=recorded_request_id,
                **admitted,
            )
        # In-flight duplicate still creating its pane: do NOT mint a second pane;
        # return the existing durable starting handle.
        reply = self._starting_spawn_reply(
            host, recorded_name, recorded_request_id,
            "duplicate_in_flight_same_idempotency_key", receipt,
        )
        reply.update(admitted)
        return reply

    async def _reservation_retained(self, host: str, name: str, request_id: str) -> bool:
        return any(
            (res.get("host"), res.get("session_name"), str(res.get("request_id") or "")) == (host, name, request_id)
            for res in await self.store.reservations(include_expired=True)
        )

    @staticmethod
    def _frozen_reason(host: str, hold: dict[str, Any] | None) -> str:
        reason = (hold or {}).get("reason")
        return (
            f"spawn admission is frozen on {host}"
            + (f": {reason}" if reason else "")
        )

    @staticmethod
    def _untracked_pane_error(host: str, name: str) -> VerbError:
        return VerbError(
            "stream_id_unavailable",
            f"{host}:{name} already has a live tmux session with no open row; "
            "v2 never kills a pane it did not create",
        )

    async def _spawn_impl(
        self,
        msg: dict[str, Any],
        local_host: str,
        *,
        admission: asyncio.Future[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        host = str(msg.get("host") or local_host).strip()
        raw_resume_session_id = msg.get("resume_session_id")
        own_option: Any = 0
        if raw_resume_session_id is None:
            given_name = str(msg.get("session_name") or "").strip()
            name = given_name or f"v2-{uuid.uuid4().hex[:8]}"
            # Preserve the fresh-spawn rejection point: reserved actors fail
            # before transport or controller state is consulted.
            if f"{host}:{name}" in RESERVED_LIFECYCLE_ACTORS:
                raise VerbError("reserved_actor", "daemon lifecycle actor ids cannot be registered")
            from store_host_transfer import reserved_target
            # Only a given name can have a row already.
            reserved, own_option = await self.store.submit(lambda c: (
                reserved_target(c, f'{host}:{name}'), _stored_option(c, host, name) if given_name else 0))
            if reserved and (msg.get('_auth_context') or {}).get('service_actor') != 'daemon:host-transfer':
                raise VerbError('transfer_target_reserved', 'migration owns this destination identity')
        # Remote spawn is fenced BEFORE anything is reserved or created: an
        # offline peer fails fast (`host_offline`) via one bounded SSH probe, so
        # a dead host costs nothing and never stalls (spec item 2). Without a
        # `hosts` pool v2 stays localhost-only.
        if host != local_host:
            if str(msg.get("provider") or "").strip() == "cursor":
                # Refused before the peer probe, so an offline peer cannot hide the sentence.
                raise VerbError("cursor_remote_unsupported", cursor_refusal("cursor_remote_unsupported"))
            if self.hosts is None:
                raise VerbError("unsupported_host", "v2 spawn is localhost-only in this increment")
            if raw_resume_session_id is None:
                # A resume's lane needs its old seat, confirmed on the target: today's order.
                self.require_known_host(host, local_host, "spawn")
                await self._refuse_before_contact(msg, host, local_host, name)
            await self.hosts.ensure_reachable(host, "spawn")
        tmux = self._tmux_for(host)
        resume_session_id = (
            self._canonical_resume_id(raw_resume_session_id)
            if raw_resume_session_id is not None else None
        )
        resume_jsonl_path = ""
        resume_cwd = ""
        resume_prior_row: dict[str, Any] | None = None
        if resume_session_id is not None:
            name, resume_jsonl_path, resume_cwd, resume_prior_row = (
                await self._resolve_resume_target(msg, host, tmux)
            )
        if f"{host}:{name}" in RESERVED_LIFECYCLE_ACTORS:
            raise VerbError("reserved_actor", "daemon lifecycle actor ids cannot be registered")
        # Scheduled spawn/handoff (`--at`/`--delay`) is OUT of scope in v2. The CLI
        # sends those as `schedule.insert` (already `unsupported_in_v2` by dispatch
        # fall-through); reject any scheduling field on the spawn path too so the
        # contract is explicit rather than silent.
        if any(msg.get(k) for k in ("at", "delay", "fires_at_utc", "scheduled")):
            raise VerbError("unsupported_in_v2", "scheduled spawn/handoff is not supported in v2")
        cwd = msg.get("cwd")
        if cwd is not None:
            if not isinstance(cwd, str) or not cwd or not Path(cwd).is_absolute():
                raise VerbError("invalid_cwd", "cwd must be an absolute path")
            try:
                cwd_is_directory = await tmux.cwd_exists(cwd)
            except VerbError:
                raise
            except Exception as exc:  # noqa: BLE001 - target transport is a typed gate
                raise VerbError("cwd_validation_failed", str(exc)) from exc
            if not cwd_is_directory:
                raise VerbError(
                    "invalid_cwd",
                    f"cwd is not an existing directory on target host {host}: {cwd}",
                )
        request_id = str(msg.get("request_id") or f"spawn-{uuid.uuid4().hex}")
        # Atomic claim below collapses concurrent same-key fires to one admission.
        idempotency_key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        override = (msg.get("_auth_context") or {}).pop("wip_decision", None)
        payload_hash = self._spawn_payload_hash(msg) if idempotency_key else ""
        # Daemon-side admission freeze (deploy window): refuse only a NEW claim
        # with `spawn_frozen` while a TTL'd hold is set (BEFORE any reservation/
        # pane). A retry whose key ALREADY has an admitted seat must still replay
        # that seat during a hold -- otherwise an interrupted caller's retry is
        # wrongly refused mid-freeze and the idempotency guarantee breaks. The
        # hold self-expires, so an abandoned freeze never wedges admission.
        hold = await self.store.get_spawn_admission_hold(host)
        qualification = None
        upgrade_canary = None
        provider_hint = str(msg.get("provider") or "").strip() or None
        if hold is not None and hold.get("provider") is not None and hold["provider"] != provider_hint:
            # A provider-scoped hold is decided in the claim txn on the resolved provider.
            hold = None
        canary_admits = self.hooks.upgrade_canary_admits
        if hold is not None and msg.get("_provider_cli_upgrade_canary") and canary_admits is not None:
            if await self.store.submit(lambda conn: canary_admits(
                    conn, msg, time.time(), host=host, session_name=str(msg.get("session_name") or ""))) is not None:
                upgrade_canary = msg
                hold = None
        if hold is not None:
            import qualification_admission
            if idempotency_key and str(hold.get("reason")).startswith(qualification_admission.HOLD_PREFIX):
                permitted = await self.store.submit(lambda conn: qualification_admission.active_cell(conn, msg, time.time()))
                if permitted is not None:
                    qualification = msg
            already = (
                await self._admitted_for_key(host, idempotency_key)
                if idempotency_key else {"admitted_count": 0}
            )
            if qualification is None and not already.get("admitted_count"):
                raise VerbError(
                    "spawn_frozen",
                    f"spawn admission is frozen on {host}"
                    + (f": {hold['reason']}" if hold.get("reason") else ""),
                )
        # Accept CLI `initial_prompt`, smoke `prompt`/`brief`, and staged blobs.
        text = await self._brief_from_message(msg)
        if msg.get("handoff") and self.thread_gate is not None:
            text = await self.thread_gate.first_input(msg.get("handoff_from_stream_id"), msg.get("_thread_operation"), text)
        full_brief = self._compose_spawn_brief(
            text,
            parent_stream_id=str(msg.get("parent_stream_id") or ""),
            spawn_id=request_id,
        )
        ready_marker = str(msg.get("ready_marker") or "READY")
        # Checked BEFORE anything is reserved or created: a hostile brief must
        # cost nothing, not leave a pane behind for the cleanup path to kill.
        if full_brief:
            tmux_transport.assert_injectable(full_brief, "brief")

        # Binding resolution is a precondition of spawn success. Do it before
        # launch resolution and reservation so an explicit but unknown item can
        # never produce a pane, intent, or misleading spawn.ok.
        spec_binding = await self._resolve_spec_binding(msg, host, name)
        if getattr(spec_binding, "grant_reads", None):
            spec_binding["spec_binding_provenance"] = await self.store.submit(
                lambda conn: settle_spawn_grants_conn(
                    conn, spec_binding["spec_binding_provenance"], spec_binding.grant_reads))
        # Native resume preserves its retained assignment below. Guard that
        # same source, rather than the fresh request's often-empty spec tags.
        execution_binding = resume_prior_row if resume_prior_row is not None else spec_binding
        policy = getattr(self.sessions, "assistant", None)
        # Resolve presentation only after the original wire hash is frozen. The
        # same decision feeds launch, retained intent and first open; replay uses
        # the already admitted artifact below rather than updating its row.
        visibility_fields = {**tmux_transport.open_fields(msg), **spec_binding}
        if resume_prior_row is not None:
            visibility_fields.update({key: resume_prior_row[key] for key in RESUME_PRESERVED_FIELDS
                                      if key in resume_prior_row and key != "visibility"})
        effective_visibility = msg.get("visibility")
        source_id = str(msg.get("handoff_from_stream_id") or "")
        predecessor = (await self.store.fetch_session(*source_id.split(":", 1))
                       if ":" in source_id else None)
        if predecessor is not None and not visibility_fields.get("role"):
            visibility_fields["role"] = predecessor.get("role")
        if effective_visibility is None:
            prior = resume_prior_row if resume_prior_row is not None else predecessor
            effective_visibility = (prior.get("visibility") or "default") if prior is not None else visibility_fields["visibility"]
        visibility_fields["visibility"] = effective_visibility
        if policy is not None and policy.is_front_desk_seat(
            f"{host}:{name}", visibility_fields,
        ):
            effective_visibility = "hidden"
        if policy is not None and policy.is_daff_backend({"host": host, **visibility_fields}):
            effective_visibility = "hidden"
        connectors_off = await self._connectors_off(
            msg, host, name, visibility_fields, rows=(resume_prior_row, predecessor), own=own_option)

        # Resolve provider tuples before reservation; explicit commands still win.
        # The deterministic staged path is safe to put in a launcher command
        # before the reservation exists; the file itself is written only after
        # that reservation succeeds.
        native_prompt_path = (
            str(tmux_transport._prompt_stage_path(full_brief)[0])
            if full_brief and not str(msg.get("command") or "").strip()
            else ""
        )
        resume_generation = (resume_prior_row or {}).get("session_generation")
        resume_source = (f"{host}:{name}", resume_generation) if resume_generation else None
        async def recorded_reply(*, require_hash=False) -> dict[str, Any] | None:
            # Mirror the store's live/retained replay eligibility. A lookup
            # never creates or revives a claim before new admission passes U2.
            if not idempotency_key:
                return None
            recorded = await self.store.spawn_record_for_key(host, idempotency_key)
            if not _replay_eligible(recorded):
                return None
            prior = recorded["row"]
            old_hash = str(prior.get("request_payload_hash") or "")
            if require_hash and not (old_hash and payload_hash):
                return None
            if old_hash and payload_hash and old_hash != payload_hash:
                raise VerbError(
                    "idempotency_key_conflict",
                    f"idempotency_key already bound to a different spawn payload on {host}",
                )
            return await self._reply_from_replay(
                host, request_id, recorded["kind"], prior, idempotency_key, caller=msg,
            )

        model_routing = self.store.model_routing.launch
        # Exact retries retain their admitted tuple even across policy edits.
        # Caller and explicit account authority have already been checked.
        routed = "routing" in msg or msg.get("handoff")
        # Manual clients send a literal tuple. Only an exact, authenticated
        # retry can read its previous result before today's policy is applied.
        if routed or model_routing.manual_request(msg):
            if replay := await recorded_reply(require_hash=not routed):
                return replay
        msg = await model_routing.prepare(
            self, msg, host, binding=execution_binding,
            front_desk=bool(policy and policy.is_front_desk_seat(f"{host}:{name}", visibility_fields)),
            continuity=bool(msg.get("_verified_continuation") or resume_prior_row is not None
                            or qualification is not None or upgrade_canary is not None))
        if msg.get("_model_routing") and msg["_model_routing"]["outcome"] == "selected":
            self._check_fresh_model(msg, host)
        launch_msg = {
            **_launch_payload(msg),
            "visibility": effective_visibility,
            **({"_native_initial_prompt_path": native_prompt_path} if native_prompt_path else {}),
            **({"_connectors_off": True} if connectors_off else {}),
            **({"_resume_jsonl_path": resume_jsonl_path} if resume_jsonl_path else {}),
            **({"_resume_cwd": resume_cwd} if resume_cwd else {}),
            "_defer_launch_token_stage": True,
            **({"_account_resume_binding": resume_prior_row.get("account_binding")} if resume_prior_row else {}),
            **({"_account_resume_source": resume_source} if resume_source else {}),
            **({"_cursor_resume": (resume_prior_row.get("observer_binding") or {}).get("cursor")}
               if resume_prior_row and resume_prior_row.get("provider") == "cursor" else {}),
        }
        # Older clients send only resolved values. Preserve their literal choice.
        if (resume_prior_row and provider_hint == "codex"
                and msg.get("requested_model", msg.get("model")) is None):
            launch_msg["_codex_resume_settings"] = (
                resume_prior_row.get("effective_model"), resume_prior_row.get("effective_effort"))
        # Cap decisions do not relaunch or invalidate a known admitted receipt.
        # A pending intent with no account admission still runs current checks.
        if idempotency_key:
            retained=await self.store.spawn_record_for_key(host,idempotency_key)
            if retained:
                prior=retained['row']
                payload=prior.get('payload') or {}
                if isinstance(payload,str): payload=json.loads(payload)
                generation=(payload.get('open_fields') or {}).get('session_generation')
                admitted=bool(prior.get('tmux_created') or (retained['kind']=='terminal' and prior.get('state')=='delivered'))
                if generation and not admitted:
                    admitted=await self.store.submit(lambda c:c.execute('SELECT 1 FROM kv WHERE k=?',
                        (f"provider_cli.admission:{host}:{prior['session_name']}:{generation}",)).fetchone() is not None)
                if admitted: launch_msg['_account_admitted_replay']=True
        launch_context = tmux_transport._ACTIVE_LAUNCH_TMUX.set(tmux)
        try:
            command, resolution, open_overrides = await self._resolve_launch(launch_msg, host, name)
            selected = msg.get("_model_routing")
            if selected and selected["outcome"] == "selected" and any(
                    (resolution.get("actual_launch_tuple") or {}).get(k) != selected[k] for k in model_routing.PAIR):
                raise VerbError("routing_identity_mismatch", "Launch command differs from the selected tuple")
        except VerbError as exc:
            await model_routing.refused(self, msg, exc, name=name)
            raise
        finally:
            tmux_transport._ACTIVE_LAUNCH_TMUX.reset(launch_context)
        admission_provider = str(open_overrides.get("provider")
                                 or (resolution.get("resolved_launch_tuple") or {}).get("provider") or "") or None
        if msg.get("_provider_cli_upgrade_canary"):
            upgrade_canary = msg
        deferred_launch_plan = resolution.pop("_deferred_launch_plan", None)
        if msg.get("_model_routing"):
            resolution["model_routing"] = msg["_model_routing"]
        if resume_prior_row is not None:
            resolution["_resumed_stream"] = f"{host}:{name}"
        if resume_source:
            resolution["_account_resume_source"] = resume_source
            resolution["_resume_cwd"] = resume_cwd
            msg["_routing_qa_predecessor"] = dict(stream_id=resume_source[0], generation=resume_source[1])
        if launch_msg.get("_pool_spawn_override"):
            resolution["pool_override"]={**launch_msg["_pool_spawn_override"],
                                         "payload_hash":self._spawn_payload_hash(msg)}

        if replay := await recorded_reply():
            return replay
        if self.start_threads is not None:
            if refusal := await self.start_threads.refusal(msg):
                raise refusal
            if start_thread := self.start_threads.record(msg):
                msg = {**msg, "_start_thread": start_thread}
        if msg.get("handoff") and (msg.get("_auth_context") or {}).get("token_verified"):
            refusal = await self.sessions.may_mutate_seat(msg["_auth_context"], predecessor)
            if refusal:
                raise VerbError(refusal, "Handoff requires the current owner, parent or lifecycle manager")
        if msg.get("handoff") and await handoffs.ledger_blocks_handoff(self):
            raise VerbError("thread_ledger_unavailable",
                            "Handoff needs the thread ledger. Retry after a healthy restart.", retryable=True)
        commissioner_options = {}
        if (open_overrides.get("role", msg.get("role")) == "lead" and spec_binding.get("spec_id")
                and not authority_restore_request(msg)):
            decision = await asyncio.to_thread(
                check_lead_spawn, getattr(self.specs, "memory_root", None), spec_binding["spec_id"],
            )
            if decision["error_code"]:
                # A same-key caller may have claimed while the tree was read.
                # Resolve that recorded operation before returning a refusal;
                # when none exists, this final read is the refusal boundary.
                if replay := await recorded_reply():
                    return replay
                if decision["error_code"] == "wip_cap_exceeded" and override and idempotency_key:
                    def record(conn):
                        if not lifecycle_authority.record_wip_claim(conn, override, f"{host}:{name}",
                                                                    spec_binding["spec_id"], idempotency_key):
                            raise VerbError("wip_override_denied", "Front desk authority changed.")
                    commissioner_options["on_claim"] = record
                else:
                    raise VerbError(decision["error_code"], decision["message"], wip=decision)
        work_role = open_overrides.get("role", msg.get("role"))
        if new_work_commission(msg, resume=resume_session_id is not None):
            refusal = await self._work_link_refusal({**msg, "role": work_role}, spec_binding)
            if refusal is not None:
                # As above: a same-key caller may have been admitted meanwhile.
                if replay := await recorded_reply():
                    return replay
                raise refusal

        provision = await self._lane_admission(msg, execution_binding, work_role)

        # Reserve the stream and its creation identity before any pane exists.
        # The existing atomic claim still decides concurrent NEW same-key fires.
        nonce = uuid.uuid4().hex
        restore_generation = assistant_restore.service_session_generation(msg)
        # A handoff reserves its one successor, generation included, in the
        # claim below; the seat opens under exactly that generation.
        spawn_generation = str(restore_generation or open_overrides.get("session_generation") or uuid.uuid4().hex)
        handoff_source = (str(msg.get("handoff_from_stream_id") or "").strip() or None) if msg.get("handoff") else None
        source_auth = msg.get("_auth_context") or {}
        handoff_auth_generation = (str(source_auth.get("session_generation") or "") or None
                                   if source_auth.get("token_verified") and source_auth.get("stream_id") == handoff_source
                                   else msg.get("_handoff_source_generation"))
        if not provision and (assigned := effective_assignment(execution_binding)):
            commissioner_options["execution_spec"] = assigned
        if self.commissioner_claim is not None:
            commissioner_options["commissioner_check"] = self.commissioner_claim(
                {**msg, "_commission_binding": spec_binding}, restore_generation=restore_generation,
                target_role=visibility_fields.get("role"),
            )
        if raw_resume_session_id is None and given_name and not connectors_off:
            commissioner_options["commissioner_check"] = self._name_still_ordinary(
                commissioner_options.get("commissioner_check"), host, name)
        if resume_session_id is not None or handoff_source:
            resumed = resume_session_id and (resume_session_id, f"{host}:{name}", resume_generation)
            commissioner_options["commissioner_check"] = self._not_refused(
                commissioner_options.get("commissioner_check"), resumed, handoff_source)
        # A claim interrupted after its commit and before it returns may hold
        # this fresh nonce's row. The settle matches that nonce, so a refused or
        # replayed claim, which wrote no row with it, is never touched.
        try:
            if idempotency_key or handoff_source:
                # Atomic check+claim: exactly one concurrent same-key caller wins
                # `claimed`; the rest `replay` the winner's session (no second pane).
                # A handoff, keyed or not, also claims its source generation here.
                claim = await self.store.atomic_claim_or_replay(
                    host, name, idempotency_key=idempotency_key,
                    request_payload_hash=payload_hash, ttl_s=RESERVATION_TTL_S,
                    request_id=request_id, nonce=nonce, owner_instance_id=self.instance_id,
                    refuse_if_held=True,
                    **({"qualification_message": qualification} if qualification is not None else {}),
                    admission_provider=admission_provider, upgrade_canary=upgrade_canary,
                    upgrade_canary_admits=canary_admits,
                    handoff_source=handoff_source, handoff_source_generation=handoff_auth_generation,
                    successor_generation=spawn_generation,
                    **commissioner_options,
                )
                status = claim["status"]
                if status == "replacement_unproved":
                    log.warning("handoff replacement unproved host=%s key=%s earlier=%s source=%s",
                                host, idempotency_key, claim["key"], msg.get("handoff_from_stream_id"))
                    raise VerbError(
                        "handoff_replacement_unproved",
                        "An earlier attempt of this handoff may have created a seat; no replacement launches",
                        earlier_key=claim["key"], earlier_successor=claim["successor"],
                        next_action=("The source stays open on its current account. Do not retry. "
                                     "Escalate to the release owner, who disposes of the earlier attempt."),
                    )
                if status == "source_stale":
                    raise VerbError("stale_owner_generation", "Handoff source generation changed")
                if status == "replay":
                    return await self._reply_from_replay(
                        host, request_id, claim["kind"], claim["row"], idempotency_key, caller=msg
                    )
                if status == "conflict":
                    raise VerbError(
                        "idempotency_key_conflict",
                        f"idempotency_key already bound to a different spawn payload on {host}",
                    )
                # The hold is enforced INSIDE the atomic claim (QA cycle-3 astra-[3]),
                # so a freeze set after the pre-check above cannot slip a new seat in.
                if status == "frozen":
                    raise VerbError("spawn_frozen", self._frozen_reason(host, hold))
                if status != "claimed":
                    raise VerbError("stream_id_unavailable", f"{host}:{name} is live or already reserved")
                if idempotency_key:
                    await self._record_protected_handoff(msg, host, name, idempotency_key)
            elif not await self.store.reserve_stream_id(
                host, name, ttl_s=RESERVATION_TTL_S, request_id=request_id,
                nonce=nonce, owner_instance_id=self.instance_id, refuse_if_held=True,
                admission_provider=admission_provider, upgrade_canary=upgrade_canary,
                upgrade_canary_admits=canary_admits,
                **commissioner_options,
            ):
                # Keyless NEW admission: the reservation is refused in-txn if held; a
                # sticky hold re-read only picks the error (spawn_frozen vs unavailable).
                from store import hold_applies
                held_now = await self.store.get_spawn_admission_hold(host)
                if held_now is not None and hold_applies(held_now, admission_provider):
                    raise VerbError("spawn_frozen", self._frozen_reason(host, None))
                raise VerbError("stream_id_unavailable", f"{host}:{name} is live or already reserved")
        except BaseException as exc:
            await self._settle_unresolved_spawn(host, name, request_id, nonce)
            refusal = exc
            if self.commissioner_refusal is not None and await self.commissioner_refusal(
                exc, tmux=tmux, host=host, name=name, request_id=request_id,
            ):
                refusal = self._untracked_pane_error(host, name)
            if isinstance(refusal, VerbError) and msg.get("_routing_comparison"):
                await model_routing.refused(self, msg, refusal, selected=open_overrides, name=name)
            if refusal is not exc:
                raise refusal from None
            raise

        # A reservation does not prove tmux ownership; never kill an ambiguous pane.
        # The persisted open-row columns: v1's base fields, then the resolved
        # tuple overrides (provider + canonical model/effort + session identity).
        open_flds = {**tmux_transport.open_fields(msg), **spec_binding, **open_overrides}
        if resume_prior_row is not None:
            # A resume creates a new lifecycle generation but retains the prior
            # conversation's descriptive identity. Never copy timestamps,
            # process/boot evidence, status, token material, or generation.
            for field in RESUME_PRESERVED_FIELDS:
                if field in resume_prior_row:
                    open_flds[field] = resume_prior_row[field]
            # The new generation holds each grant with only the release right the prior one had;
            # the prior role history and transfers are judged before the reopen retires them.
            prior_generation = resume_prior_row.get("session_generation")
            if resume_prior_row.get("spec_binding_provenance"):
                open_flds["spec_binding_provenance"] = await self.store.submit(
                    lambda conn: successor_grants_conn(
                        conn, f"{host}:{name}", prior_generation,
                        normalize_spec_binding_provenance(resume_prior_row.get("spec_binding_provenance"),
                                                          spec_ids=resume_prior_row.get("spec_ids")),
                        resume_prior_row.get("role")))
        open_flds["visibility"] = effective_visibility
        if connectors_off:
            open_flds["no_connectors"] = True
        # Fence this spawn's lifecycle to a generation IT owns. Both boot-failure
        # cleanup closes below pass it as `expected_generation`, so a cleanup can
        # only ever close the row THIS spawn created — never a newer same-name
        # lifecycle that legitimately reused the name after a confirmed close
        # (the live-row VANISH class: a stray close landing on a live successor).
        # The daemon's own assistant restore names the generation of the seat
        # it resumes, so it can later recognise that exact seat as its own.
        open_flds["session_generation"] = spawn_generation
        if launch.CODEX_SUBMIT_KEY_CONFIG in command:
            open_flds["submit_key_generation"] = spawn_generation
        open_flds.setdefault("bootstrap_state", "starting")
        created: list[bool] = [False]
        # Creation uncertainty retains intent but never authorizes a blind kill.
        creation_uncertain: list[bool] = [False]
        boot_semaphore: asyncio.Semaphore | None = None
        keep_reservation = False
        intent_recorded = False
        # An exit without a confirmed disposition: the in-memory flag may lag a
        # committed intent, so teardown settles through the Store instead.
        unresolved = False
        # Set on entry to the ordinary confirmed-failure write: an escape from
        # there on keeps the base teardown, so a committed failure frees the name.
        failure_recording = False
        handoff_key = (host, idempotency_key or request_id)
        # Preserve prompt intent across failures before `_prepare_brief`.
        delivery_receipt: dict[str, Any] = {
            "state": "requested" if self._prompt_requested(msg) else "not_requested"
        }
        try:
            policy = getattr(self.sessions, "assistant", None)
            if msg.get("handoff"):
                protected = policy and policy.protects(predecessor)
                pending = handoffs.pending(msg, predecessor, f"{host}:{name}", spawn_generation,
                    daemon=self.sessions.local_host, request_id=request_id, key=handoff_key[1],
                    payload_hash=payload_hash or self._spawn_payload_hash(msg),
                    grant=await self.store.lifecycle_authority_current() if protected else None)
                if (msg.get("_assistant_model") and source_auth.get("operator_authenticated") is True
                        and "_assistant_restart_revision" in msg):
                    pending["authorization"]["assistant_restart_revision"] = msg["_assistant_restart_revision"]
                if pending["kind"] == "manager":
                    pending["authorization"]["manager"] = await self.store.lifecycle_authority_effective()
                self._handoffs[handoff_key] = handoffs.Operation(self, pending)
            if policy is not None and policy.protects(open_flds):
                await policy.available(
                    host, excluding=f"{host}:{name}",
                    predecessor=str(msg.get("handoff_from_stream_id") or "") if msg.get("handoff") else "",
                )
            prepared_qa = await qa_dispatch.admit(_PreparingQaStore(self.store), msg, row=open_flds, reviewer=f"{host}:{name}",
                                    generation=spawn_generation, msg_id=0,
                                    handoff=bool(msg.get("handoff") and open_flds.get("handoff_from_stream_id")))
            if await tmux.has_session(name):
                raise self._untracked_pane_error(host, name)
            if isinstance(deferred_launch_plan, launch.LaunchPlan):
                await self._stage_launch_token(
                    deferred_launch_plan,
                    host=host,
                    name=name,
                    provider=str((resolution.get("resolved_launch_tuple") or {}).get("provider") or ""),
                    transport=tmux,
                )
            # Persist intent before creation so restart reconciliation can recover it.
            provider = str((resolution.get("resolved_launch_tuple") or {}).get("provider") or "")
            native_initial_prompt = bool(
                full_brief
                and provider == "codex"
                and launch.NATIVE_INITIAL_PROMPT_LAUNCHER in command
            )
            brief, delivery_receipt = await self._prepare_brief(
                full_brief,
                tmux,
                stage_host=host,
                delivery_receipt=delivery_receipt,
                native_initial_prompt=native_initial_prompt,
            )
            if resume_generation and provider in {"claude", "codex"} and resume_generation != spawn_generation:
                # _resolve_resume_target verified the retained provider conversation.
                # Bind both ends to this outcome, including a resume with no brief.
                delivery_receipt.update(resume_previous_generation=resume_generation,
                                        resume_generation=spawn_generation)
            if native_initial_prompt and self.instance_id:
                delivery_receipt["spawn_daemon_instance_id"] = self.instance_id
            # Graph admission ends before boot. A winning parent close makes
            # this request refuse before a pane; a winning intent blocks close.
            # The tag read stays out of the graph lock; the claim itself is the
            # store transaction in record_spawn_intent.
            small_claim = None
            claim_context = {**msg, "_auth_context": {**(msg.get("_auth_context") or {}), "ruled_release": False}}
            if new_work_commission(claim_context, resume=resume_session_id is not None):
                small_claim = await self._small_assigned_item({**msg, "role": work_role}, spec_binding)
            async with self.sessions._graph_lock:
                lane_provisioning = await self._lane_admission(msg, execution_binding, work_role)
                parent_normalization = None
                parent_id = str(open_flds.get("parent_stream_id") or "")
                if parent_id:
                    parent = await self.store.fetch_session(*self.sessions.split(parent_id))
                    if parent is None or parent.get("status") != "open":
                        if not (restore_generation and resume_prior_row is not None):
                            raise VerbError("spawn_parent_closed", f"{parent_id} is not an open parent")
                        parent_normalization = {
                            "previous_parent": parent_id, "reason": "missing" if parent is None else "closed",
                            "stream_id": f"{host}:{name}", "spawn_key": request_id,
                            "previous_generation": resume_prior_row.get("session_generation"),
                            "new_generation": spawn_generation, "actor": assistant_restore.SERVICE_ACTOR,
                        }
                        open_flds["parent_stream_id"] = None
                recorded = await self.store.record_spawn_intent(
                    host, name,
                    {
                        "open_fields": open_flds,
                        "brief": brief,
                        "lane_provisioning": bool(lane_provisioning),
                        "delivery_receipt": delivery_receipt,
                        **({"assistant_restart": True} if "_assistant_restart_revision" in msg else {}),
                        **({"start_thread": msg["_start_thread"]} if msg.get("_start_thread") else {}),
                        **({spawn_creation.KEY: spawn_creation.initial()}
                           if host != self.sessions.local_host else {}),
                        "operator_initiated_top_level": (
                            not open_flds.get("parent_stream_id")
                            and not open_flds.get("handoff_from_stream_id")
                            and bool((msg.get("_auth_context") or {}).get("operator_authenticated"))
                        ),
                        **({"parent_closed_resume_top_level": parent_normalization} if parent_normalization else {}),
                    }, request_id=request_id, nonce=nonce,
                    expected_spec_sources=(
                        *getattr(spec_binding, "source_checks", ()),
                        *((((f"{host}:{name}", spec_binding_source(resume_prior_row)),)) if resume_prior_row is not None else ()),
                    ),
                    prepared_qa=model_routing.admission(
                        msg, {**open_flds, "stream_id": f"{host}:{name}"}, prepared_qa),
                    # Check fresh grant decisions only for the binding actually opened.
                    # A retained resume checks its source and prior rights via resumed_from.
                    grant_reads=getattr(execution_binding, "grant_reads", None),
                    resumed_from=((f"{host}:{name}", resume_prior_row.get("session_generation"))
                                  if resume_prior_row is not None else None),
                    small_item_spec_id=small_claim,
                    lane_admission={"provisioning": bool(lane_provisioning),
                                    "provisioning_auth": msg.get("_auth_context") or {}},
                )
            if not recorded:
                raise VerbError("spawn_fence_lost", "spawn intent reservation expired or was cancelled")
            # From here the reservation carries a durable spawn intent — the
            # recovery handle a mid-spawn crash or cancellation is settled from
            # (INV-3). It must never be blind-released on a teardown.
            intent_recorded = True
            if parent_normalization:
                log.info("assistant restore normalized preserved parent stream=%s parent=%s reason=%s",
                         f"{host}:{name}", parent_id, parent_normalization["reason"],
                         extra={"subsystem": "assistant_restore", "bug_ref": "assistant_restore_closed_parent_2026_10"})
            total_attempts = (
                1 if native_initial_prompt
                else (PROMPT_SPAWN_RETRY_ATTEMPTS if full_brief else 1)
            )
            for attempt in range(total_attempts):
                created[0] = False
                try:
                    if not await self._clear_auth_context_marker(host, name, provider):
                        raise _boot_not_ready(
                            "Claude boot could not establish the auth-context clear fence", [],
                        )
                    if provider == "codex":
                        if boot_semaphore is None:
                            boot_semaphore = await self._acquire_codex_boot_permit(
                                host,
                                name,
                                request_id,
                                open_flds,
                                idempotency_key=idempotency_key,
                                payload_hash=payload_hash,
                                admission=admission,
                            )
                    reply = await self._spawn_fenced(
                        host, name, request_id, command, brief, ready_marker, msg, created,
                        creation_uncertain, open_flds, resolution, tmux, delivery_receipt,
                        nonce, admission=admission, attempt=attempt, total_attempts=total_attempts,
                    )
                    if reply.get("type") == "spawn.cancelled":
                        keep_reservation = True
                        for res in await self.store.reservations(include_expired=True):
                            if (res["host"], res["session_name"], res.get("request_id")) == (host, name, request_id):
                                await self._cleanup_cancelled_spawn(res)
                        return reply
                    if reply.get("type") == "spawn.ok" and reply.get("state") == "starting":
                        keep_reservation = True
                        return reply
                except Exception as exc:
                    retryable = isinstance(exc, VerbError) and exc.code in {
                        "boot_not_ready", "tmux_timeout",
                    }
                    if isinstance(exc, VerbError) and exc.code == "boot_not_ready":
                        log.warning(
                            "boot_not_ready %s screen for %s:%s attempt %d/%d: %r",
                            exc.extra.get("readiness_reason", "unknown"), host, name, attempt + 1, total_attempts,
                            exc.extra.get("last_screen", "[unavailable]"),
                        )
                    if isinstance(exc, VerbError) and exc.code == CODEX_RESET_BLOCKED:
                        # A reset offer is terminal for this readiness attempt.
                        # Do not enter the ordinary admitted-live retry branch:
                        # retrying would create another provider-side decision
                        # point and its cleanup would be authorized to kill the
                        # pane that must remain available to the operator.
                        raise
                    if (
                        full_brief and created[0]
                        and await self._admitted_live_pane(
                            host, name, tmux, expected_generation=spawn_generation,
                        )
                    ):
                        reason = getattr(exc, "code", "spawn_failed")
                        receipt = dict(delivery_receipt)
                        receipt.update({
                            "state": "indeterminate",
                            "failure_code": str(reason),
                            "failure_reason": str(exc),
                            "delivery_failed_at": iso_now(),
                        })
                        await self.store.set_spawn_outcome(
                            host,
                            name,
                            "indeterminate",
                            request_id=request_id,
                            reason=f"spawn_retry_abandoned_after_admission: {reason}",
                            delivery_evidence="admitted_live_pane_preserved",
                            delivery_receipt=receipt,
                            effective_model=open_flds.get("effective_model"),
                            effective_effort=open_flds.get("effective_effort"),
                            idempotency_key=idempotency_key or None,
                            request_payload_hash=payload_hash or None,
                        )
                        keep_reservation = True
                        return self._starting_spawn_reply(host, name, request_id, str(reason), receipt)
                    if not (full_brief and retryable and attempt + 1 < total_attempts):
                        raise
                    # Every boot/transport retry starts from a clean pane. If
                    # the pane cannot be proven gone, do not risk a duplicate.
                    if created[0] and not await self._rollback_kill(
                        host, name, tmux, expected_generation=spawn_generation,
                    ):
                        # The pane may still exist, but transport ambiguity
                        # means it is not ours to declare dead. Keep the
                        # reservation marked as orphan evidence and let boot
                        # reconciliation settle delivered-or-rolled-back.
                        keep_reservation = True
                        try:
                            await self.store.mark_tmux_created(host, name, request_id=request_id)
                        except Exception:  # noqa: BLE001 - the intent is already durable
                            log.exception("could not mark rollback-unconfirmed pane %s:%s", host, name)
                        return self._starting_spawn_reply(
                            host, name, request_id, f"{exc.code}: rollback unconfirmed", delivery_receipt
                        )
                    if await self._session_state_for_wait(name, tmux) == "gone":
                        if await self.store.fetch_session(host, name):
                            await self.sessions.mark_closed(
                                host, name, reason=f"{exc.code}: {exc}",
                                expected_generation=spawn_generation,
                                close_kind="spawn_rollback",
                            )
                    created[0] = False
                    await asyncio.sleep(0.25 * (attempt + 1))
                    continue
                # Admission is complete; partial post-steps must preserve the
                # live successor and replay honestly, never enter spawn rollback.
                if msg.get("handoff"):
                    try:
                        disposition = await self._finish_handoff({**msg, "request_id": request_id}, f"{host}:{name}")
                    except Exception:
                        log.exception("Handoff interrupted after delivery for %s:%s", host, name)
                        disposition = {**self._handoffs[handoff_key].receipt, "state": "indeterminate",
                                       "stage": "receipt", "error_code": "handoff_receipt_unconfirmed"}
                    reply["initial_prompt_delivery"]["handoff"] = disposition
                    reply["handoff"] = disposition
                return reply
            raise RuntimeError("prompt spawn retry loop exhausted without an outcome")
        except Exception as exc:
            try:
                # Daemon settlement is scoped below to this intent/request and its
                # created generation. A retired initiator cannot disable rollback.
                from store_host_transfer import actor_context
                actor_context.set(None)
                if isinstance(exc, SpecInputsUnavailable):
                    exc = VerbError("spec_source_changed", "source lifecycle or spec binding changed")
                reason = getattr(exc, "code", None) or "spawn_failed"
                if isinstance(exc, VerbError) and (msg.get("_model_routing") or msg.get("_routing_comparison")):
                    try:
                        if refused := await model_routing.refused(self, msg, exc, selected=open_overrides, name=name):
                            delivery_receipt["model_routing"] = refused
                    except Exception:
                        log.exception("Cannot record routing refusal on %s:%s", host, name)
                if await self.store.spawn_cancelled(host, name, request_id):
                    keep_reservation = intent_recorded
                    if not created[0] and not creation_uncertain[0]:
                        for res in await self.store.reservations(include_expired=True):
                            if (res["host"], res["session_name"], res.get("request_id")) == (host, name, request_id):
                                await self._cleanup_cancelled_spawn(res)
                    return {
                        "type": "spawn.cancelled", "ok": False, "state": "cancelled",
                        "stream_id": f"{host}:{name}", "request_id": request_id,
                    }
                if (delivery_receipt.get("transport") == "native_argv"
                        and reason in {"native_initial_prompt_delivery_failed", CODEX_RESET_BLOCKED}):
                    pane = str(getattr(exc, "extra", {}).get("pane_capture") or "")
                    if not pane:
                        try:
                            pane = await tmux.capture(name)
                        except Exception:
                            pane = ""
                    await self._notice_native_delivery_failure(host, name, request_id,
                        str(open_flds.get("parent_stream_id") or ""), reason, pane)
                account = open_flds.get("account_binding")
                if isinstance(exc, VerbError) and isinstance(account, dict):
                    exc.extra.update(host=host, provider=account["provider"], account=account["alias"])
                outcome_fields: dict[str, Any] = {}
                if reason == CODEX_RESET_BLOCKED:
                    # The provider pane is intentionally left OPEN and alive.  The
                    # operator must resolve the interstitial directly; this daemon
                    # records the block but never pastes, presses Enter, retries,
                    # reconciles, adopts, or kills this pane on that signal.
                    keep_reservation = True
                    blocked_receipt = {
                        **delivery_receipt,
                        "state": "blocked",
                        "delivery_status": "blocked",
                        "failure_code": CODEX_RESET_BLOCKED,
                        "readiness_reason": CODEX_RESET_BLOCKED,
                        "bootstrap_state": CODEX_RESET_BLOCKED,
                        "submission_confirmed": False,
                    }
                    try:
                        blocked_receipt = await self._persist_reset_blocked_spawn(
                            host,
                            name,
                            request_id,
                            open_flds,
                            brief,
                            delivery_receipt,
                            spawn_generation=spawn_generation,
                            idempotency_key=idempotency_key,
                            payload_hash=payload_hash,
                            operator_initiated_top_level=(
                                not open_flds.get("parent_stream_id")
                                and not open_flds.get("handoff_from_stream_id")
                                and bool((msg.get("_auth_context") or {}).get("operator_authenticated"))
                            ),
                        )
                    except Exception:  # noqa: BLE001 - never authorize cleanup on a write failure
                        log.exception("could not persist reset-blocked spawn for %s:%s", host, name)
                    if isinstance(exc, VerbError):
                        exc.extra.update({
                            "readiness_reason": CODEX_RESET_BLOCKED,
                            "reset_blocked": True,
                            "retryable": False,
                            "nonretryable": True,
                            "pane_preserved": True,
                            "stream_id": f"{host}:{name}",
                            "initial_prompt_delivery": blocked_receipt,
                        })
                    raise
                if creation_uncertain[0] and not created[0]:
                    # `tmux new-session` timed out and its follow-up liveness probe
                    # remained inconclusive.  We cannot prove a pane exists, and so
                    # cannot kill it; equally, we must not release the only durable
                    # handle if recording its pane evidence fails.  The intent was
                    # written before the launch attempt and is enough for the
                    # existing reconciler to settle it later. The requester gets a
                    # typed pre-admission error, never an unowned success handle.
                    keep_reservation = True
                    try:
                        await self.store.mark_tmux_created(host, name, request_id=request_id)
                    except Exception:  # noqa: BLE001 - retain the already-durable intent
                        log.exception("could not mark creation-uncertain pane %s:%s", host, name)
                    raise VerbError(
                        "spawn_launch_unconfirmed",
                        f"{reason}: creation unconfirmed before durable admission",
                    )
                # DATA-only (rpc_delivery_determinism lane, outcome-matrix ownership):
                # attach a truthful failed receipt on ANY prompt-requested failure,
                # including one raised BEFORE staging (no transport yet) — not only the
                # direct/staged paths. This closes the missing-receipt gap where a
                # prompt-bearing spawn that hit the live-pane collision recorded no
                # receipt at all. It does NOT change kill/confirm SEMANTICS:
                # `_rollback_kill`, `mark_closed` conditions, and confirm timeouts below
                # are untouched (lane 2 surface).
                prompt_involved = (
                    delivery_receipt.get("transport") in {"direct", "staged", "native_argv"}
                    or delivery_receipt.get("state") not in (None, "not_requested")
                )
                if prompt_involved:
                    if delivery_receipt.get("state") != "delivered":
                        delivery_receipt = {
                            **delivery_receipt,
                            "state": "failed",
                            "delivery_status": "failed",
                            "failure_code": reason,
                            "failure_reason": str(exc),
                            "delivery_failed_at": iso_now(),
                        }
                    outcome_fields = {
                        "delivery_evidence": "failed",
                        "delivery_receipt": delivery_receipt,
                    }
                if reason == "boot_not_ready" and isinstance(exc, VerbError):
                    delivery_receipt = {
                        **delivery_receipt,
                        "last_screen": exc.extra.get("last_screen", "[unavailable]"),
                        **{k: exc.extra[k] for k in ("readiness_reason",) if k in exc.extra},
                    }
                    outcome_fields["delivery_receipt"] = delivery_receipt
                # Admission owns the pane, but a missing proof is not proof that it
                # failed. Preserve its handle until a definitive observation arrives.
                proof_preserved = False
                proof_preservation_basis = "identity-matched pane remains alive"
                if reason in {
                    "prompt_delivery_failed",
                    "native_initial_prompt_delivery_failed",
                    "boot_binding_indeterminate",
                } and created[0]:
                    if str(open_flds.get("provider") or "") == "codex":
                        # A Codex pane that is alive OR of ambiguous liveness keeps
                        # its handle: rolling one back on an inconclusive probe kills
                        # real work. This is the retained ownership rule, previously
                        # keyed on attestation presence only because the manifest was
                        # mandatory and therefore always present for Codex.
                        pane_state = await self._session_state_for_wait(name, tmux)
                        proof_preserved = pane_state != "gone"
                        proof_preservation_basis = (
                            "codex pane remains alive or liveness is ambiguous"
                        )
                    else:
                        proof_preserved = await self._current_spawn_pane_verified_alive(
                            host, name, tmux, expected_generation=spawn_generation,
                        )
                if proof_preserved:
                    keep_reservation = True
                    proof_pending_reason = (
                        str(exc)
                        if reason in {
                            "boot_binding_indeterminate",
                            "native_initial_prompt_delivery_failed",
                        }
                        else str(
                            delivery_receipt.get("proof_watermark_reason")
                            or self._submission_proof_failures.pop(f"{host}:{name}", "")
                            or "prompt_delivery_unproven"
                        )
                    )
                    delivery_receipt = {
                        **delivery_receipt,
                        "state": "indeterminate",
                        "delivery_status": "indeterminate",
                        "bootstrap_state": "starting",
                        "proof_state": (
                            "unreachable"
                            if delivery_receipt.get("proof_watermark_state") == "unreachable"
                            else "pending"
                        ),
                        "proof_watermark": delivery_receipt.get("proof_watermark"),
                        "proof_watermark_state": delivery_receipt.get("proof_watermark_state"),
                        "proof_watermark_reason": delivery_receipt.get("proof_watermark_reason"),
                        "failure_code": reason,
                        "failure_reason": str(exc),
                        "delivery_failed_at": iso_now(),
                    }
                    async with self.sessions._lifecycle_lock(host, name):
                        current_row = await self.store.fetch_session(host, name)
                        current_created_at = ""
                        if (
                            isinstance(current_row, dict)
                            and str(current_row.get("session_generation") or "") == spawn_generation
                        ):
                            current_created_at = str(current_row.get("created_at") or "")
                        row = await self.store.update_session(
                            host, name,
                            expected_generation=current_created_at,
                            bootstrap_state="starting",
                        )
                    if row is None:
                        return self._starting_spawn_reply(
                            host, name, request_id,
                            "prompt_delivery_failed: lifecycle advanced",
                            delivery_receipt,
                        )
                    failure_reason = f"{proof_pending_reason}: {proof_preservation_basis}"
                    await self.store.set_spawn_outcome(
                        host, name, "indeterminate", request_id=request_id,
                        reason=failure_reason,
                        delivery_evidence="live_pane_unproven",
                        delivery_receipt=delivery_receipt,
                        effective_model=open_flds.get("effective_model"),
                        effective_effort=open_flds.get("effective_effort"),
                        idempotency_key=idempotency_key or None,
                        request_payload_hash=payload_hash or None,
                    )
                    await self._publish_spawn_state(host, name, "starting")
                    return self._starting_spawn_reply(
                        host, name, request_id, proof_pending_reason, delivery_receipt,
                    )
                # Cleanup is scoped to the pane THIS spawn created — tracked
                # explicitly, never inferred from the name. Best-effort: a remote
                # kill that itself times out must not mask the original failure nor
                # skip recording the outcome (SessionReconciler re-collects a stray pane).
                row = None
                pane_gone = False
                if created[0]:
                    rolled_back = await self._rollback_kill(
                        host, name, tmux, expected_generation=spawn_generation,
                    )
                    if not rolled_back:
                        keep_reservation = True
                        try:
                            await self.store.mark_tmux_created(host, name, request_id=request_id)
                        except Exception:  # noqa: BLE001 - retain the already-durable intent
                            log.exception("could not mark rollback-unconfirmed pane %s:%s", host, name)
                        return self._starting_spawn_reply(
                            host, name, request_id, f"{reason}: rollback unconfirmed", delivery_receipt
                        )
                    # Admission now precedes readiness and delivery, so every
                    # confirmed rollback can have an OPEN row to settle. Close it,
                    # but ONLY on a CONFIRMED death: the tri-state `session_state`
                    # tells "gone" (tmux exit 1) apart from "unreachable" (a dropped
                    # ssh reads as no-pane), so a remote kill racing an ssh blip never
                    # marks a row closed over a live remote pane (the
                    # `row_closed_tree_alive` cascade the close ladder forbids).
                    pane_gone = await tmux.session_state(name) == "gone"
                elif admission is not None and admission.done():
                    row = await self.store.fetch_session(host, name)
                # Key the FAILED outcome (DATA-only) so a same-key retry finds this
                # terminal failure after the reservation is released and replays it
                # truthfully (Outcome Matrix class B) instead of minting a new pane.
                failure_reason = f"{reason}: {exc}"
                failure_recording = True
                await self.store.set_spawn_outcome(
                    host, name, "failed", request_id=request_id, reason=failure_reason,
                    idempotency_key=idempotency_key or None,
                    request_payload_hash=payload_hash or None,
                    # Defect 2 (spawn_outcomes coverage/semantics spec): `boot_not_ready`
                    # is the bounded readiness poll timing out, not a boot verdict --
                    # admission already happened. Flag it so a consumer can tell this
                    # apart from a genuine boot/registration failure without parsing
                    # `reason` prose (AC3).
                    readiness_timed_out=(reason == "boot_not_ready"
                                         and delivery_receipt.get("readiness_reason") != "pane_exited"),
                    **outcome_fields,
                )
                await self._publish_spawn_state(
                    host, name, "failed", reason=failure_reason,
                )
                if created[0] and pane_gone and await self.store.fetch_session(host, name):
                    # Rollback has only confirmed the tmux pane is gone. It has
                    # not captured the process/boot identity needed to prove an
                    # empty tree, so leave a durable unknown for the closed
                    # survivor reconciler instead of silently recording reaped.
                    await self.sessions.mark_closed(
                        host, name, reason=failure_reason,
                        reap_status="unknown", survivors=[],
                        expected_generation=spawn_generation,
                        close_kind="spawn_rollback",
                    )
                elif (
                    isinstance(row, dict)
                    and str(row.get("session_generation") or "") == spawn_generation
                ):
                    await self.sessions.mark_closed(
                        host, name, reason=failure_reason,
                        expected_generation=spawn_generation,
                        close_kind="spawn_rollback",
                    )
                    if emit_if_changed := getattr(
                        getattr(self.sessions, "_inventory_emitter", None), "emit_if_changed", None,
                    ):
                        await emit_if_changed(immediate=True)
                if (
                    isinstance(exc, VerbError)
                    and exc.code == AUTH_CONTEXT_FAILURE_MARKER.removesuffix(":")
                    and isinstance(outcome_fields.get("delivery_receipt"), dict)
                ):
                    # `Server._dispatch` exposes VerbError extras in `spawn.error`.
                    # Preserve the prompt-bearing receipt in the same public
                    # envelope where the terminal outcome records it.
                    exc.extra.setdefault(
                        "initial_prompt_delivery", outcome_fields["delivery_receipt"]
                    )
                raise exc
            except BaseException as escaped:
                # A cancel or Store failure inside this cleanup leaves the
                # disposition unconfirmed; only its own deliberate raises are.
                if not failure_recording and escaped is not exc and not (
                    isinstance(escaped, VerbError) and escaped.code == "spawn_launch_unconfirmed"
                ):
                    unresolved = True
                raise
        except BaseException:
            # INV-3: `asyncio.CancelledError` (and any other `BaseException`) is
            # NOT a confirmed terminal outcome — it bypasses the `except
            # Exception` cleanup above. Once a durable spawn intent exists, a
            # teardown must RETAIN the reservation + intent as the recovery
            # handle: the shielded spawn task can leave a live pane whose only
            # addressable record is this reservation. Never blind-release it.
            if intent_recorded:
                keep_reservation = True
            # A false `intent_recorded` does not prove the write did not commit.
            unresolved = True
            # Defect 1 (spawn_outcomes coverage/semantics spec): a bare
            # BaseException (asyncio.CancelledError, etc.) skips the `except
            # Exception` outcome write above entirely. If admission already
            # happened (a `sessions` row exists), that leaves a live,
            # row-admitted session with NO forensic record it was ever spawned
            # -- invisible to anything auditing spawns through this table
            # (repro: an admitted session with zero `v2_spawn_outcomes` rows,
            # unbounded). This is a coverage floor, not the final truth: a
            # later reconciliation pass (once one applies to this reservation)
            # still overwrites it with a definite `delivered`/`failed`
            # (`state` here is neither, so the recurring reconciler's
            # already-resolved check does not treat this as settled).
            # Best-effort -- a write failure here must never mask the real
            # interruption being re-raised.
            try:
                if await self.store.fetch_session(host, name):
                    await self.store.set_spawn_outcome(
                        host, name, "indeterminate", request_id=request_id,
                        reason="spawn_interrupted: request cancelled after "
                               "admission; boot/delivery outcome unresolved",
                        idempotency_key=idempotency_key or None,
                        request_payload_hash=payload_hash or None,
                    )
            except Exception:  # noqa: BLE001 - never mask the original interruption
                log.exception(
                    "could not record interrupted-spawn outcome for %s:%s", host, name
                )
            raise
        finally:
            if msg.get("handoff"):
                self._handoffs.pop(handoff_key, None)
            if boot_semaphore is not None:
                boot_semaphore.release()
            # The id is released on BOTH paths: on success the sessions row is
            # authoritative, on a confirmed failure the id becomes reusable at
            # once, and on an indeterminate remote outcome (or a mid-spawn
            # cancellation) the reservation is retained as the durable
            # reconciliation handle. Without a confirmed disposition the Store
            # settles this spawn's own claim from the committed row.
            if unresolved:
                await self._settle_unresolved_spawn(
                    host, name, request_id, nonce,
                    hand_off_cancelled=keep_reservation and intent_recorded and bool(self.instance_id),
                )
            elif not keep_reservation:
                await self._release_spawn_reservation(host, name, request_id)
            elif intent_recorded and self.instance_id:
                # Durable-only adoptability: once this in-process obligation
                # has finished while retaining its recovery handle, clear the
                # owner as the final teardown act. The existing CAS prevents a
                # later generation from being altered by a stale finisher.
                await self.store.restore_spawn_intent_owner(
                    host, name, request_id=request_id,
                    owner_instance_id=self.instance_id, prior_owner="",
                )

    async def _rollback_kill(
        self, host: str, name: str, tmux: "tmux_transport.Tmux", *,
        expected_generation: str | None = None,
    ) -> bool:
        """Kill the pane THIS spawn created, persistently. A single best-effort
        `kill-session` can time out under the same load that caused the slow boot
        (the tmux command queues behind a saturated host and raises
        `tmux_timeout`), which orphaned live codex TUIs on the boot_not_ready
        flap. Retry with verification so a transient tmux stall cannot strand the
        pane; if it outlives every attempt, log and leave it to the
        SessionReconciler — v2 never escalates to a blind SIGKILL.

        Resolve and kill the tmux pane id, not the reusable session name. The
        durable generation and stored pane pid are rechecked immediately before
        each destructive call. A newer lifecycle or ambiguous identity is a
        preserve outcome, never authorization to kill."""
        for attempt in range(ROLLBACK_KILL_ATTEMPTS):
            row = await self.store.fetch_session(host, name)
            if expected_generation:
                if (
                    not isinstance(row, dict)
                    or row.get("status") != "open"
                    or str(row.get("session_generation") or "") != expected_generation
                ):
                    return False
            # An explicit tmux absence is already a confirmed rollback. Do this
            # before resolving a pane identity so a proof-only failure can never
            # issue a destructive kill after the pane has already exited.
            try:
                if await tmux.session_state(name) == "gone":
                    return True
            except Exception:  # noqa: BLE001 - ambiguity remains non-destructive
                pass
            identity: dict[str, str] | None = None
            identity_reader = getattr(tmux, "pane_identity", None)
            if callable(identity_reader):
                try:
                    identity = await identity_reader(name)
                except Exception:  # noqa: BLE001 - ambiguity preserves the pane
                    identity = None
                if identity is None:
                    # A provider that exited between admission and rollback
                    # leaves no pane identity to kill. Only explicit tmux
                    # absence is a successful rollback; alive/unreachable is
                    # still ambiguity and preserves the durable handle.
                    try:
                        return await tmux.session_state(name) == "gone"
                    except Exception:  # noqa: BLE001
                        return False
                stored_pid = str((row or {}).get("pane_pid") or "")
                if (
                    (expected_generation and not stored_pid)
                    or (stored_pid and identity.get("pane_pid") != stored_pid)
                ):
                    return False
                # Close the DB->tmux check/use gap as far as the two authorities
                # permit. The pane-id kill below closes the remaining tmux name
                # reuse gap: a vanished old id cannot resolve to its successor.
                if expected_generation:
                    current = await self.store.fetch_session(host, name)
                    if (
                        not isinstance(current, dict)
                        or current.get("status") != "open"
                        or str(current.get("session_generation") or "") != expected_generation
                        or not str(current.get("pane_pid") or "")
                        or str(current.get("pane_pid")) != identity.get("pane_pid")
                    ):
                        return False
            try:
                pane_killer = getattr(tmux, "kill_pane", None)
                if identity is not None and callable(pane_killer):
                    await pane_killer(identity["pane_id"])
                else:
                    # Compatibility for test/transport doubles without the
                    # identity API. Production tmux_transport.Tmux always takes the pane-id path.
                    await tmux.kill_session(name)
            except Exception:  # noqa: BLE001
                log.warning(
                    "rollback kill attempt %d/%d failed for %s:%s",
                    attempt + 1, ROLLBACK_KILL_ATTEMPTS, host, name,
                )
            try:
                if identity is not None and callable(identity_reader):
                    current_identity = await identity_reader(name)
                    if (
                        current_identity is None
                        or current_identity.get("pane_id") != identity.get("pane_id")
                    ):
                        return True
                elif await tmux.session_state(name) == "gone":
                    return True
            except Exception:  # noqa: BLE001
                pass  # can't confirm death this cycle; retry the kill
            if attempt + 1 < ROLLBACK_KILL_ATTEMPTS:
                await asyncio.sleep(ROLLBACK_KILL_RETRY_S)
        log.error(
            "rollback could not confirm pane death for %s:%s after %d attempts "
            "(orphan; SessionReconciler will reconcile)",
            host, name, ROLLBACK_KILL_ATTEMPTS,
        )
        return False

    async def _acquire_codex_boot_permit(
        self,
        host: str,
        name: str,
        request_id: str,
        open_flds: dict[str, Any],
        *,
        idempotency_key: str,
        payload_hash: str,
        admission: asyncio.Future[dict[str, Any]] | None,
    ) -> asyncio.Semaphore:
        """Persist a queue handle before exposing it, then await FIFO admission."""
        cap, timeout_s = boot_limits(host)
        stream_id = f"{host}:{name}"

        async def write_queued() -> None:
            handle = {"request_id": request_id, "host": host}
            receipt = {
                "state": "queued",
                "delivery_status": "queued",
                "queue_handle": handle,
            }
            written = await self.store.set_spawn_outcome(
                host,
                name,
                "queued",
                request_id=request_id,
                reason="awaiting_codex_boot_permit",
                delivery_evidence="queued",
                delivery_receipt=receipt,
                effective_model=open_flds.get("effective_model"),
                effective_effort=open_flds.get("effective_effort"),
                idempotency_key=idempotency_key or None,
                request_payload_hash=payload_hash or None,
            )
            if written is False:
                raise VerbError("spawn_fence_lost", "cancelled spawn cannot enter the boot queue")
            if self.sessions.get(stream_id) is None:
                session = await self.sessions.open(
                    host, name, **{**open_flds, "bootstrap_state": "queued"}, fence=request_id,
                )
                open_flds["created_at"] = session["created_at"]
            await self._publish_spawn_state(host, name, "queued", queue_handle=handle)
            if admission is not None and not admission.done():
                admission.set_result({
                    "type": "spawn.ok",
                    "ok": True,
                    "request_id": request_id,
                    "spawn_request_id": request_id,
                    "stream_id": stream_id,
                    "state": "queued",
                    "queue_handle": handle,
                })

        async def write_admitted() -> None:
            handle = {"request_id": request_id, "host": host}
            written = await self.store.set_spawn_outcome(
                host,
                name,
                "admitted",
                request_id=request_id,
                reason="codex_boot_permit_admitted",
                delivery_evidence="queue_admitted",
                delivery_receipt={
                    "state": "admitted",
                    "delivery_status": "pending",
                    "queue_handle": handle,
                },
                effective_model=open_flds.get("effective_model"),
                effective_effort=open_flds.get("effective_effort"),
                idempotency_key=idempotency_key or None,
                request_payload_hash=payload_hash or None,
            )
            if written is False:
                raise VerbError("spawn_fence_lost", "cancelled spawn cannot leave the boot queue")
            await self._publish_spawn_state(host, name, "starting")

        semaphore = self._codex_boot_semaphore(host, cap)
        queued = semaphore.locked()
        permit = asyncio.create_task(semaphore.acquire())
        try:
            if queued:
                await write_queued()
            await asyncio.wait_for(permit, timeout_s)
            if queued:
                await write_admitted()
        except TimeoutError as exc:
            raise SpawnQueueTimeout(host, timeout_s) from exc
        except BaseException:
            if permit.done() and not permit.cancelled():
                if permit.exception() is None:
                    semaphore.release()
            else:
                permit.cancel()
            raise
        return semaphore

    async def _depends_on(self, msg: dict[str, Any], resumed: str) -> tuple[str, ...]:
        """The agents whose stop also stops this start: a resumed one, the owner of a timed start and the
        source of a handoff, unless the desk or the operator orders the replacement."""
        auth = msg.get("_auth_context") or {}
        caller, generation = str(auth.get("stream_id") or ""), auth.get("session_generation")
        found = [resumed]
        if auth.get("service_actor") == "daemon:scheduler":
            found.append(caller)
        source = str(msg.get("handoff_from_stream_id") or "") if msg.get("handoff") else ""
        if source:
            ordered = auth.get("operator_authenticated") or (auth.get("token_verified") and caller != source
                and await self.store.lifecycle_authority_holder(caller, generation))
            if not ordered:
                found.append(source)
        return tuple(dict.fromkeys(filter(None, found)))

    async def _spawn_fenced(
        self, host: str, name: str, request_id: str, command: str,
        brief: str, ready_marker: str, msg: dict[str, Any], created: list[bool],
        creation_uncertain: list[bool], open_flds: dict[str, Any],
        resolution: dict[str, Any], tmux: tmux_transport.Tmux,
        delivery_receipt: dict[str, Any], nonce: str = "",
        *, admission: asyncio.Future[dict[str, Any]] | None = None,
        attempt: int = 0, total_attempts: int = 1,
    ) -> dict[str, Any]:
        if not await self.store.owns_spawn_intent(host, name, request_id, nonce):
            raise VerbError("spawn_fence_lost", "spawn no longer owns its creation intent")
        # Keep the retained generation private while preserving it for a retry.
        resolution = dict(resolution)
        resume_source = resolution.pop("_account_resume_source", None)
        resume_cwd = resolution.pop("_resume_cwd", None)
        resumed = resolution.pop("_resumed_stream", "")
        provider = str((resolution.get("resolved_launch_tuple") or {}).get("provider") or "")
        promptless_codex = provider == "codex" and not brief
        if provider == "codex":
            # An explicitly reused name is a fresh pane, with its own Enter budget.
            self._native_trust_entered.discard(f"{host}:{name}")
        account_runtime = getattr(self, "account_runtime", None)
        rules_warning = None
        if account_runtime is not None and not open_flds.get("account_binding"):
            if (msg.get("command") or not provider) and await account_runtime.enrolled(host):
                raise VerbError("managed_command_forbidden","retained managed enrollment forbids raw commands")
            if await account_runtime.enrolled(host,provider):
                raise VerbError("provider_cli_pin_unavailable","a retained managed launch requires a current verified binding")
        if account_runtime is not None and open_flds.get("account_binding"):
            from provider_accounts import AccountError
            try:
                override=resolution.get("pool_override")
                if override and override["payload_hash"]!=self._spawn_payload_hash(msg):
                    raise AccountError("account_pool_override_stale")
                admission_message = {
                    **_launch_payload(msg), **({"_pool_spawn_override": override} if override else {}),
                    **({"_account_resume_source": resume_source} if resume_source else {}),
                }
                rules_warning = await account_runtime.admit_launch({**open_flds, "host":host, "stream_id":f"{host}:{name}"},
                    message=admission_message, new_effect=True)
            except AccountError as exc:
                raise VerbError(str(exc), exc.detail, **exc.context) from None
        if provider == "codex" and not str(msg.get("command") or "").strip():
            machine = self._launch_machine(host, provider)
            if machine is not None:
                selected_home = (open_flds.get("account_binding") or {}).get("home")
                await tmux.pretrust_codex_cwd(str(resume_cwd or msg.get("cwd") or machine.codex_cwd),
                    **({"code_home": selected_home} if selected_home else {}))
        creation_attempt = ""
        if host != self.sessions.local_host:
            creation_attempt = uuid.uuid4().hex
            if not await self.store.issue_remote_creation(
                host, name, request_id=request_id, nonce=nonce,
                owner_instance_id=self.instance_id, attempt_id=creation_attempt,
            ):
                raise VerbError("spawn_fence_lost", "remote creation issuance lost request ownership")
        model_routing = self.store.model_routing.launch
        routing_row = {**open_flds, "stream_id": f"{host}:{name}"}
        await model_routing.effect(self, msg, routing_row)
        auth = msg.get("_auth_context") or {}
        if auth.get("service_authenticated") and auth.get("service_actor") == "daemon:home-discussion":
            # The boot permit can be queued long after the initial capacity claim.
            if self.home_launch is None:
                raise VerbError("home_discussion_unavailable", "Home admission is unavailable")
            await self.home_launch(msg)
        creation_succeeded = False
        try:
            # Inject the creation nonce into the pane's environment (spec §D1) so
            # the pane is born carrying its identity — adoptable by a restart
            # even in the crash window before `mark_tmux_created`.
            depends_on = await self._depends_on(msg, resumed)
            await tmux.new_session(
                name, command, cwd=msg.get("cwd") or None,
                env={PANE_NONCE_ENV: nonce} if nonce else None,
                **({"depends_on": depends_on} if depends_on else {}),
            )
            creation_succeeded = True
        except VerbError as exc:
            if exc.code != "tmux_timeout":
                raise
            creation_state = await self._wait_for_created_session(name, tmux)
            if creation_state == "gone":
                raise
            if creation_state == "unknown":
                # Conservatively mark the reservation as pane evidence. It is
                # TTL-exempt and startup reconciliation can adopt a live pane
                # or release the intent after tmux explicitly says gone. The pane
                # identity is captured best-effort — the nonce in the pane's env
                # is the primary adoption signal if the pid read is inconclusive.
                creation_uncertain[0] = True
                await self._commit_pane_bound(host, name, request_id, tmux, nonce=nonce)
                raise VerbError(
                    "spawn_launch_unconfirmed",
                    "tmux creation could not be confirmed before durable admission",
                )
            # The command timed out after tmux created the pane. Treat the
            # positive liveness read as creation evidence and continue the same
            # boot+delivery obligation instead of returning a false negative.
        created[0] = True  # from here on, and only here on, cleanup may kill it
        if creation_attempt and creation_succeeded:
            try:
                await self.store.acknowledge_remote_creation(
                    host, name, request_id=request_id, nonce=nonce,
                    owner_instance_id=self.instance_id, attempt_id=creation_attempt,
                )
            except Exception:  # failed persistence leaves the attempt unknown
                log.exception("remote creation acknowledgement not persisted host=%s name=%s", host, name)
        release_deadline = (
            time.monotonic() + BOOT_READY_HARD_DEADLINE_S
            if provider == "codex" else None
        )
        # The immutable cancellation fence and request/nonce ownership are
        # checked in the same transaction as binding, including restart adoption.
        if not await self._commit_pane_bound(host, name, request_id, tmux, nonce=nonce):
            gone = await self._kill_uncommitted_pane(host, name, tmux, nonce=nonce)
            created[0] = False
            if not await self.store.spawn_cancelled(host, name, request_id):
                creation_uncertain[0] = not gone
                raise VerbError("spawn_fence_lost", "pane bind lost request ownership")
            return {
                "type": "spawn.cancelled", "ok": False, "state": "cancelled",
                "stream_id": f"{host}:{name}", "request_id": request_id,
            }

        # Admission is deliberately independent of boot readiness and initial
        # prompt receipt.  From the moment `new-session` has returned and we
        # have durable positive pane evidence, every external verb needs an
        # addressable session row.  A later, *confirmed* rollback closes this
        # row; an ambiguous rollback returns `spawn.ok` with state `starting` and the
        # row still OPEN for inspect/tell/close and periodic reconciliation.
        # Never infer pane death from a readiness or delivery failure.
        # Pane identity enriches reconciliation but is not an admission
        # precondition: the bind CAS already records it best-effort and
        # a transport that can prove `new-session` but cannot read its pid must
        # still leave the new pane addressable.
        try:
            pane_pid = await tmux.pane_pid(name)
        except Exception:  # noqa: BLE001 - identity capture is best-effort
            pane_pid = ""
        session = await self.sessions.open(
            host, name, **open_flds,
            pane_pid=pane_pid,
            pane_status="pane_alive",
            fence=request_id,
        )
        if admission is not None and msg.get("schema") == "SpawnRequestV2" and not admission.done():
            accepted = self._starting_spawn_reply(host, name, request_id, "admitted", delivery_receipt)
            accepted["session"].update(session | resolution)
            if rules_warning:
                accepted["warnings"] = [rules_warning]
            idempotency_key = str(msg.get("idempotency_key") or request_id).strip()
            if idempotency_key:
                accepted.update(await self._admitted_for_key(host, idempotency_key))
            admission.set_result(accepted)

        # B1 boot-readiness: the provider CLI must be up and accepting input,
        # else the brief lands in a shell. This is the ONLY pre-send gate.
        # A REAL provider CLI never prints a marker string — a tuple-path spawn
        # (resolution names the provider) is gated on that provider's lifted v1
        # pane predicate instead (boot_ready.py; cutover-day canary finding).
        # An explicit `ready_marker`/`command` spawn keeps the marker path (the
        # smoke tier's stub prints "READY").
        native_initial_prompt = (
            provider == "codex"
            and str(delivery_receipt.get("transport") or "") == "native_argv"
        )
        boot_observation: list[str] = []
        if native_initial_prompt:
            # Native argv delivery begins while Codex is booting, so an idle
            # composer is neither expected nor useful. First USER-event ingest
            # below proves both process startup and delivery.
            pass
        elif provider in READY_PREDICATES and not msg.get("ready_marker"):
            outcome = await self._await_provider_ready(
                name, provider, tmux, absolute_deadline=release_deadline, observation=boot_observation,
            )
            if not outcome.ready:
                if outcome.reason in CLAUDE_QUESTIONS:
                    machine = self._launch_machine(host, provider)
                    folder = resume_cwd or msg.get("cwd") or (machine.codex_cwd if machine is not None else "")
                    raise VerbError(outcome.reason, start_help(outcome.reason, host, str(folder)))
                if await self._auth_context_marker_observed(host, name, provider):
                    raise VerbError(
                        AUTH_CONTEXT_FAILURE_MARKER.removesuffix(":"),
                        "provider authentication context unavailable before Claude boot",
                    )
                if outcome.reason == CODEX_RESET_BLOCKED:
                    raise VerbError(
                        CODEX_RESET_BLOCKED,
                        "Codex TUI displayed a usage-limit reset offer; automated input is blocked until a verified operator resolves it",
                        readiness_reason=CODEX_RESET_BLOCKED,
                        reset_blocked=True,
                        retryable=False,
                        nonretryable=True,
                        pane_preserved=True,
                        startup_input_blocked=True,
                        do_not_retry=True,
                    )
                raise _boot_not_ready(
                    f"{provider} TUI not ready after {outcome.elapsed_s:.1f}s "
                    f"(budget {BOOT_READY_HARD_DEADLINE_S:.0f}s; {outcome.polls} polls; "
                    f"attempt {attempt + 1}/{total_attempts})",
                    boot_observation, outcome.reason,
                )
        elif not await self._await_marker(
            name,
            ready_marker,
            BOOT_READY_HARD_DEADLINE_S,
            tmux=tmux,
            reset_guard=provider == "codex",
            absolute_deadline=release_deadline,
            observation=boot_observation,
        ):
            raise _boot_not_ready(
                f"no '{ready_marker}' within {BOOT_READY_HARD_DEADLINE_S:.0f}s",
                boot_observation,
            )

        receipt = dict(delivery_receipt)
        native_prompt_text = brief if native_initial_prompt else ""
        if native_initial_prompt:
            observed = await self._confirm_native_initial_prompt(
                f"{host}:{name}", native_prompt_text, absolute_deadline=release_deadline,
            )
            if not observed.proven:
                if observed.reason == CODEX_SIGN_IN_REQUIRED:
                    raise VerbError(CODEX_SIGN_IN_REQUIRED, start_help(CODEX_SIGN_IN_REQUIRED, host, ""))
                pane_capture = await tmux.capture(name)
                if codex_reset_interstitial_visible(pane_capture):
                    raise VerbError(
                        CODEX_RESET_BLOCKED,
                        "Codex TUI displayed a usage-limit reset offer; automated input is blocked",
                        readiness_reason=CODEX_RESET_BLOCKED,
                        reset_blocked=True,
                        retryable=False,
                        nonretryable=True,
                        pane_preserved=True,
                        startup_input_blocked=True,
                    )
                raise VerbError(
                    "native_initial_prompt_delivery_failed",
                    "native initial prompt first USER event was not confirmed: "
                    f"{observed.reason or observed.state}",
                    bootstrap_state="failed",
                    delivery_reason=observed.reason or observed.state,
                    submission_attempts=0,
                    pane_capture=pane_capture[-4000:],
                )
            receipt.update({
                "state": "delivered",
                "delivery_status": "delivered",
                "to_stream_id": f"{host}:{name}",
                "native_prompt_submitted_at": iso_now(),
                "delivery_ack_at": iso_now(),
            })
            delivery_receipt.update(receipt)
            # The prompt is already inside Codex. Clearing this local variable
            # prevents every paste/watermark/needle branch below from running.
            brief = ""

        if provider == "codex" and promptless_codex:
            try:
                current_pid = await tmux.pane_pid(name)
                readable, current_nonce = await self._tmux_nonce(name, tmux)
            except Exception:  # noqa: BLE001 - identity proof fails closed
                current_pid, readable, current_nonce = "", False, ""
            if (
                not nonce
                or str(current_pid or "") != str(pane_pid or "")
                or not readable
                or current_nonce != nonce
            ):
                raise _boot_not_ready("Codex promptless pane identity is not verified", boot_observation)

        # Delivery is a readiness-confirmed *advisory* event, not admission.
        # If it fails, the outer handler closes the already-addressable row
        # only after a confirmed rollback; otherwise the row remains open for
        # durable reconciliation.
        if brief:
            before = await tmux.capture(name)  # anchor the receipt (QA #15)
            stream_id = f"{host}:{name}"
            watermark = None
            # Watermark-to-paste is the one window a shutdown drain must not cut:
            # once the intent carries the pre-paste watermark, adoption may never
            # paste again, so the paste has to land (S3/S2 restart continuity).
            delivery_task = asyncio.current_task()
            self._delivery_critical.add(delivery_task)
            try:
                if provider in SUBMIT_PREDICATES or host != self.sessions.local_host:
                    watermark = await self._watermark_before_action(
                        stream_id, absolute_deadline=release_deadline,
                    )
                    proof_watermark_fields = {
                        "proof_watermark": watermark.daemon_seq,
                        "proof_watermark_state": watermark.state,
                        **({"proof_watermark_reason": watermark.reason} if watermark.reason else {}),
                    }
                    receipt.update(proof_watermark_fields)
                    delivery_receipt.update(proof_watermark_fields)
                    # The reservation intent is the crash-window recovery handle.
                    # Refresh its receipt before the paste so adoption can use the
                    # exact pre-action boundary even if the daemon dies before the
                    # indeterminate outcome row is written.  This is deliberately
                    # an update of the existing intent, not a new admission.
                    await self.store.record_spawn_intent(
                        host, name,
                        {
                            "open_fields": open_flds,
                            "brief": brief,
                            "delivery_receipt": delivery_receipt,
                            "operator_initiated_top_level": (
                                not open_flds.get("parent_stream_id")
                                and not open_flds.get("handoff_from_stream_id")
                                and bool((msg.get("_auth_context") or {}).get("operator_authenticated"))
                            ),
                        }, request_id=request_id, nonce=nonce,
                    )
                submission_deadline = release_deadline or (
                    time.monotonic() + SPAWN_SUBMISSION_PROOF_BOUND_S
                )
                initial_proof_timeout_s = SPAWN_SUBMISSION_PROOF_BOUND_S
                input_runtime=getattr(self,"account_runtime",None)
                async with (input_runtime.input_guard({**open_flds,"host":host,"stream_id":stream_id},phase="admitted_spawn")
                            if input_runtime is not None else nullcontext()):
                    await model_routing.effect(self, msg, {**routing_row, **session}, delivery=True)
                    await tmux.paste(name, brief)
            finally:
                self._delivery_critical.discard(delivery_task)
            self._submission_attempts[stream_id] = 1
            confirm_watermark = (
                self._spawn_fenced_watermark(watermark) if watermark is not None else None
            )
            try:
                if host == self.sessions.local_host:
                    observed = await self._confirm_brief_delivery(
                        name, brief, before, provider, tmux,
                        watermark=confirm_watermark,
                        absolute_deadline=submission_deadline,
                        proof_timeout_s=initial_proof_timeout_s,
                    )
                else:
                    observed = await self._confirm_brief_delivery(
                        name, brief, before, provider, tmux, host=host,
                        watermark=confirm_watermark,
                        absolute_deadline=submission_deadline,
                        proof_timeout_s=initial_proof_timeout_s,
                    )
            finally:
                submission_attempts = self._submission_attempts.pop(stream_id, 1)
            if not observed:
                proof_reason = self._submission_proof_failures.pop(stream_id, "")
                detail = "brief submission not confirmed"
                if proof_reason:
                    detail = f"{detail}: {proof_reason}"
                pane_capture = await tmux.capture(name)
                if provider == "codex" and codex_reset_interstitial_visible(pane_capture):
                    raise VerbError(
                        CODEX_RESET_BLOCKED,
                        "Codex TUI displayed a usage-limit reset offer; automated input is blocked",
                        readiness_reason=CODEX_RESET_BLOCKED,
                        reset_blocked=True,
                        retryable=False,
                        nonretryable=True,
                        pane_preserved=True,
                        startup_input_blocked=True,
                    )
                raise VerbError(
                    "prompt_delivery_failed",
                    detail,
                    bootstrap_state="unsubmitted",
                    submission_attempts=submission_attempts,
                    pane_capture=pane_capture[-4000:],
                )
            receipt.update({
                "state": "delivered",
                "delivery_status": "delivered",
                "to_stream_id": f"{host}:{name}",
                "pointer_submitted_at": iso_now(),
                "delivery_ack_at": iso_now(),
            })
            delivery_receipt.update(receipt)

        # `confirmed` when a brief's echo was seen in this same live spawn,
        # `not_requested` when there was none. The adoption path (QA #16) records
        # `transcript`/`resubmitted` instead; keeping the field on every delivered
        # outcome lets `await_spawn` consumers key on it uniformly.
        evidence = (
            "native_argv" if receipt.get("transport") == "native_argv"
            else ("staged_pointer" if receipt.get("transport") == "staged"
                  else ("confirmed" if brief else "not_requested"))
        )
        # Persist the idempotency key on the DELIVERED outcome so a later same-key
        # re-fire replays this session instead of minting a duplicate pane
        # (rpc_delivery_determinism lane). Derived from `msg` here since this
        # runs inside `_spawn_fenced`.
        decision = await model_routing.accepted(self, msg, routing_row)
        if decision:
            resolution["model_routing"] = receipt["model_routing"] = decision
        _idem_key = str(msg.get("idempotency_key") or request_id).strip()
        if msg.get("handoff"):
            _idem_key = _idem_key or request_id
            operation = self._handoffs[host, _idem_key]
            operation.receipt["authorization"]["account_binding"] = handoffs.binding_digest(
                open_flds.get("account_binding"))
            receipt["handoff"] = operation.receipt
        await self.store.set_spawn_outcome(
            host, name, "delivered", request_id=request_id,
            reason=receipt["state"], delivery_evidence=evidence,
            delivery_receipt=receipt,
            effective_model=open_flds.get("effective_model"),
            effective_effort=open_flds.get("effective_effort"),
            idempotency_key=_idem_key or None,
            request_payload_hash=(self._spawn_payload_hash(msg) if _idem_key else None),
            start_thread=msg.get("_start_thread"),
        )
        if self.start_threads is not None:
            await self.start_threads.settled(host, name, msg.get("_start_thread"))
        # `resolution` carries the byte-parity launch-tuple fields (v1
        # daemon_worker_boot: spawn_profile / catalog_version / resolution_source
        # / requested_/resolved_/actual_launch_tuple). Empty for the explicit-
        # command path (no provider to resolve).
        #
        # AUTHORITATIVE IDENTIFIER (naming contract): the top-level `stream_id`
        # (`f"{host}:{name}"`, where `name` is the minted `v2-<hash>` or the
        # caller-supplied `session_name`) is the ONLY string a consumer passes
        # back to `inspect`/`tell`/`close`. `inspect` exact-matches the stored
        # `session_name` (sessions.resolve) — it does not strip a provider/host
        # prefix or translate conventions. v2 rows are `v2-<hash>`; v1-adopted
        # rows keep their `claude-<host>-<hash>` name. The daemon NEVER emits or
        # accepts a reconstructed `claude-<host>-<hash>` name for a v2 row — a
        # consumer that rebuilds one from `session.session_name` + a provider/host
        # of its own will get `unknown_session`. Read `stream_id`; do not synthesize.
        reply = {
            "type": "spawn.ok", "ok": True, "stream_id": f"{host}:{name}",
            "state": "ready",
            **({"model_routing": decision} if decision else {}),
            "session": {**session, **resolution, "state": "ready", "bootstrap_state": "ready"},
            "initial_prompt_delivery": receipt,
            **({"warnings": [rules_warning]} if rules_warning else {}),
        }
        # AC9 truthful reconcile: enumerate every session admitted for this key so
        # a success can never under-report duplicates. The atomic claim guarantees
        # exactly one.
        if _idem_key:
            reply.update(await self._admitted_for_key(host, _idem_key))
        await self._publish_spawn_state(host, name, "ready")
        return reply

    # -- resolution layer (item 1: server-side provider resolution) ----------

    async def _resolve_launch(
        self, msg: dict[str, Any], host: str, name: str
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Turn the real CLI spawn payload into `(command, resolution, overrides)`.

        `resolution` is the byte-parity launch-tuple metadata for `spawn.ok`;
        `overrides` are the resolved columns to persist on the open row. Both are
        empty on the explicit-`command`, no-provider path (the smoke tier), while
        that command still receives the target-host PATH envelope.
        """
        explicit = str(msg.get("command") or "").strip()
        provider = str(msg.get("provider") or "").strip()
        handoff = bool(msg.get("handoff"))
        account_runtime = getattr(self, "account_runtime", None)
        if explicit and account_runtime is not None and (account_runtime.manages(host) or await account_runtime.enrolled(host) or "account" in msg):
            raise VerbError("managed_command_forbidden", "managed launches require a native provider tuple")

        # Captured BEFORE resolution: v1 passes the model/effort FLAG to the CLI
        # only when the client explicitly sent it (else the CLI default, which the
        # profile is defined to match). The launch tuple still records the
        # resolved canonical value either way.
        requested_model = msg.get("model")
        requested_effort = msg.get("effort")

        if not provider and not handoff:
            if msg.get("_connectors_off") is True:
                self._require_claude_without_connectors(provider)  # a raw command carries no lock
            if account_runtime is not None:
                managed = await account_runtime.run(lambda ledger: ledger.conn.execute(
                    "SELECT 1 FROM v2_account_bindings WHERE host=? LIMIT 1", (host,)).fetchone() is not None)
                if managed or account_runtime.manages(host):
                    raise VerbError("managed_command_forbidden", "managed admissions require an explicit native provider tuple")
            command = explicit or self.default_command
            if not command:
                raise VerbError("bad_request", "provider (or command) is required")
            return self._envelope_command(command, self._launch_machine(host)), {}, {}

        schema = msg.get("schema")
        try:
            if handoff:
                # The successor's tuple comes ENTIRELY from `resolve_handoff`
                # against the retiring stream (item 2). A bare `--handoff` with no
                # --model or --role inherits the source effective tuple; the real
                # CLI resolves this client-side and sends the same inherited tuple, which
                # re-resolves to the identical result here.
                resolved = await self._resolve_handoff(msg, host, name=name)
            elif schema is not None:
                resolved = validate_v2(
                    schema=str(schema), provider=provider,
                    model=str(requested_model or ""), effort=str(requested_effort or ""),
                    host=host, spawn_profile=str(msg.get("spawn_profile") or ""),
                    catalog_version=str(msg.get("catalog_version") or ""),
                    resolution_source=str(msg.get("resolution_source") or ""),
                )
            else:
                resolved = resolve_spawn(
                    provider=provider or None, model=requested_model,
                    effort=requested_effort, host=host, legacy=True,
                )
        except SpawnProfileError as exc:
            raise VerbError(exc.code, str(exc)) from exc

        if retained := msg.pop("_codex_resume_settings", None):
            # Validate the wire tuple above, then use the verified seat for admission and launch.
            model, effort = retained
            override = msg.get("requested_effort", requested_effort if "requested_model" not in msg else None)
            guidance = "Cannot resume with these Codex settings. Give --model and --effort explicitly."
            settings = retained if override is None else (*retained, override)
            if not all(isinstance(value, str) and value.strip() for value in settings):
                raise VerbError("resume_model_unavailable", guidance)
            try:
                resolved = resolve_fresh_spawn(provider="codex", model=model, effort=effort, host=host)
                if override is not None:
                    resolved = resolve_spawn(provider="codex", model=model, effort=override, host=host)
            except SpawnProfileError as exc:
                raise VerbError(exc.code, guidance) from exc

        provider = resolved["provider"]
        model = resolved["model"]
        effort = resolved["effort"]
        connectors_off = msg.get("_connectors_off") is True
        if connectors_off:
            self._require_claude_without_connectors(provider)
        account_binding = None
        selection_request = msg
        msg = await self._retain_handoff_account(msg)
        if provider == "cursor":
            if host != self.sessions.local_host:
                raise VerbError("cursor_remote_unsupported", cursor_refusal("cursor_remote_unsupported"))
            if "account" in msg or msg.get("_account_resume_binding"):
                raise VerbError("cursor_named_accounts_unsupported", cursor_refusal("cursor_named_accounts_unsupported"))
        if provider == "gemini" and ("account" in msg or msg.get("_account_resume_binding")):
            raise VerbError("gemini_named_accounts_unsupported", "Gemini uses the local sign-in")
        if account_runtime is None and ("account" in msg or (provider == "codex" and msg.get("_account_resume_binding"))):
            raise VerbError("account_feature_off", "named accounts are unavailable")
        if account_runtime is not None and provider != "cursor":
            from provider_accounts import AccountError
            try:
                route = msg.get("_model_routing") or {}
                selection = route.get("proposed_account") if route.get("outcome") == "selected" else None
                account_binding = await account_runtime.choose_launch(host=host, provider=provider, model=model,
                    effort=effort, message=msg, **({"routed_alias": selection["alias"]} if selection else {}))
            except AccountError as exc:
                await self.hooks.on_spawn_refused(exc, msg, host, name, resolved.get("role", msg.get("role")))
                refusal = VerbError(str(exc), exc.detail, **exc.context)
                refusal.routing_attempt = dict(provider=provider, model=model, effort=effort,
                                               **getattr(exc, "attempted_account", {}))
                raise refusal from None
            if override := msg.get("_pool_spawn_override"):
                selection_request["_pool_spawn_override"] = override
        if account_binding is not None and handoff and not self._prompt_requested(msg):
            raise VerbError("account_handoff_checkpoint_required", "Prepare the conversation checkpoint before the requested handoff")
        if connectors_off:
            await self._require_connector_locks(host, account_binding)
        role = resolved.get("role", msg.get("role"))
        # Explicit-only flags (v1 `launch_model = model if requested_model is not
        # None`): a profile-default spawn passes no flag and the CLI uses its own
        # default. A handoff always launches the successor on the inherited tuple,
        # so its flags are always passed even when the client sent no --model.
        launch_model = model if (requested_model is not None or handoff) else None
        launch_effort = effort if (requested_effort is not None or handoff) else None
        if account_binding is not None:
            launch_model, launch_effort = model, effort
        cursor_resume = msg.get("_cursor_resume") if provider == "cursor" else None
        if provider == "cursor":
            # The REPL always names its model: an explicit request, else the
            # resolved host or profile default, else on resume the stored one.
            # The CLI always fills in a model, so it also sends requested_model
            # (null when --model was omitted) to say whether one was chosen.
            chosen = msg.get("requested_model", requested_model) is not None
            if cursor_resume and not chosen:
                model = str(cursor_resume.get("model") or "auto")
            launch_model = model or "auto"

        session_id = jsonl_path = token_hash = ""
        deferred_launch_plan: launch.LaunchPlan | None = None
        if explicit:
            # Tests may resolve a tuple AND pin the command (stub launch). Honor
            # the command but still stamp the resolved tuple fields.
            command = self._envelope_command(explicit, self._launch_machine(host, provider))
        else:
            # A remote tuple spawn builds its launch from the TARGET host's
            # machines.json profile — the local stopgap's paths are wrong on a
            # peer (cutover-day remote-canary finding: local-host claude
            # command shipped to remote-host → boot_not_ready).
            machine = self._launch_machine(host, provider)
            if machine is None:
                raise VerbError("spawn_launch_unavailable",
                                "no local machine profile configured for tuple-path spawn")
            try:
                import functools
                build_plan = functools.partial(launch.build_launch,
                    machine, provider=provider, tmux_session=name,
                    launch_model=launch_model, launch_effort=launch_effort,
                    operator_facing=tmux_transport.open_fields(msg)["visibility"] == "default",
                    initial_prompt_file=(
                        str(msg.get("_native_initial_prompt_path") or "")
                        if provider == "codex" and not explicit else None
                    ),
                    resume_session_id=(
                        str(msg.get("resume_session_id") or "") or None
                    ),
                    resume_jsonl_path=(
                        str(msg.get("_resume_jsonl_path") or "") or None
                    ),
                    resume_cwd=(
                        str(msg.get("_resume_cwd") or "") or None
                    ),
                    cwd=(
                        str(msg.get("cwd") or "") or None
                    ),
                    account_binding=account_binding,
                    **({"cursor_resume": cursor_resume} if cursor_resume else {}),
                    peer_helper=(
                        executors.get(host)
                        if host != self.sessions.local_host and account_runtime is not None
                        and isinstance(executors := account_runtime.policy.get("executors"), dict) else None
                    ),
                    no_connectors=connectors_off,
                    handoff=handoff,
                    memory_root=(getattr(self.specs, "memory_root", None)
                                 if host == self.sessions.local_host else None),
                )
                plan = await asyncio.to_thread(build_plan) if provider == "cursor" else build_plan()
            except ValueError as exc:
                code = str(exc).split(":", 1)[0]
                if provider == "cursor" and (code.startswith("cursor_") or code in {"provider_executable_missing", "resume_unsupported_provider"}):
                    raise VerbError(code, cursor_refusal(code)) from exc
                raise VerbError("spawn_launch_unavailable", str(exc)) from exc
            if msg.get("_defer_launch_token_stage"):
                deferred_launch_plan = plan
            else:
                await self._stage_launch_token(
                    plan,
                    host=host,
                    name=name,
                    provider=provider,
                )
            token_hash = hashlib.sha256(plan.stream_token.encode("utf-8")).hexdigest()
            command, session_id, jsonl_path = plan.command, plan.session_id, plan.jsonl_path

        tuple_fields = {"provider": provider, "model": model, "effort": effort}
        resolution = {
            "spawn_profile": resolved["spawn_profile"],
            "catalog_version": resolved["catalog_version"],
            "resolution_source": resolved["resolution_source"],
            "requested_launch_tuple": dict(tuple_fields),
            "resolved_launch_tuple": dict(tuple_fields),
            "actual_launch_tuple": dict(tuple_fields),
        }
        if not explicit and deferred_launch_plan is not None:
            resolution["_deferred_launch_plan"] = deferred_launch_plan
        if resolved.get("_handoff_model_change_warning"):
            resolution["handoff_model_change_warning"] = resolved["_handoff_model_change_warning"]
        overrides: dict[str, Any] = {
            "role": role,
            "provider": provider,
            "requested_model": model,
            "requested_effort": effort,
            "effective_model": model,
            "effective_effort": effort,
        }
        if not explicit:
            configured = plan.cursor_binding["python"] if provider == "cursor" else machine.claude_bin if provider == "claude" else (machine.gemini_bin if provider == "gemini" else machine.codex_bin)
            parts = launch._command_parts(configured)
            overrides["observer_binding"] = {
                "executable": launch._resolve_local_executable(parts[0]) if parts else "",
            }
        if not explicit and provider == "cursor":
            overrides["observer_binding"]["cursor"] = plan.cursor_binding
        if account_binding is not None:
            overrides["account_binding"] = account_binding.public()
            resolution["account_binding"] = account_binding.public()
            overrides["observer_binding"]["executable"] = account_binding.observer
        resume_generation = self._codex_resume_generations.get(asyncio.current_task())
        if resume_generation:
            overrides["session_generation"] = resume_generation
        if session_id:
            overrides["claude_session_id"] = session_id
        if jsonl_path:
            overrides["jsonl_path"] = jsonl_path
        if token_hash:
            overrides["token_hash"] = token_hash
            overrides["token_hash_version"] = STREAM_TOKEN_HASH_VERSION
        return command, resolution, overrides

    # -- handoff (item 2: spawn --handoff minimal contract) ------------------

    async def _resolve_handoff(
        self, msg: dict[str, Any], host: str, *, name: str | None = None
    ) -> dict[str, Any]:
        """The successor inherits the retiring stream's effective (provider,
        model, effort, role) via `resolve_handoff` (`source_effective` inheritance,
        `missing_effective: reject` — see `_handoff_policy()`). The RAW requested
        provider/model/effort/role are the target overrides: a field absent from the
        wire (a bare `--handoff`) is None and inherits the source; an explicit
        value changes the tuple. A changed tuple warns and proceeds;
        `--confirm-model-change` suppresses only that warning. Legacy override
        objects remain input-compatible as request metadata."""
        handoff_from = str(msg.get("handoff_from_stream_id") or "").strip()
        if not handoff_from or ":" not in handoff_from:
            raise VerbError("handoff_source_unknown", "handoff_from_stream_id is required")
        src_host, src_name = handoff_from.split(":", 1)
        source_row = await self.store.fetch_session(src_host, src_name) or {}
        try:
            hr = resolve_handoff(
                source_provider=source_row.get("provider"),
                source_model=source_row.get("effective_model"),
                source_effort=source_row.get("effective_effort"),
                source_role=source_row.get("role"),
                provider=(str(msg.get("provider") or "").strip() or None),
                model=msg.get("model"),
                effort=msg.get("effort"),
                role=msg.get("role"),
                host=host,
            )
        except SpawnProfileError as exc:
            raise VerbError(exc.code, str(exc)) from exc
        resolved = dict(hr.spawn)
        if not hr.changed:
            return resolved

        # HandoffResolution is the policy boundary shared with agent-orch. Do
        # not duplicate an approval-era decision here: the actual SpawnCtl/RPC
        # path must execute the deployment-owned warn-and-proceed contract that
        # resolved this tuple. A malformed or stale resolution fails closed
        # rather than silently restoring the retired confirmation gate.
        policy = hr.policy
        if policy.get("tuple_change") != "warn_and_proceed":
            raise VerbError(
                "handoff_policy_invalid",
                "handoff tuple-change policy must be warn_and_proceed",
            )
        if (
            msg.get("confirm_model_change") is True
            and policy.get("confirmation_flag_effect") == "suppress_warning"
        ):
            return resolved

        warning = {
            "changed_fields": list(hr.changed_fields),
            "source_tuple": hr.source,
            "requested_tuple": {
                field: hr.spawn[field] for field in HANDOFF_TUPLE_FIELDS
            },
        }
        log.warning(
            "handoff model-change warning: source_seat=%s target_seat=%s "
            "changed_fields=%s source_tuple=%s requested_tuple=%s",
            handoff_from,
            f"{host}:{name}" if name else host,
            ",".join(hr.changed_fields),
            warning["source_tuple"],
            warning["requested_tuple"],
        )
        resolved["_handoff_model_change_warning"] = warning
        return resolved

    async def _retain_handoff_account(self, msg):
        if ("account" in msg or not msg.get("handoff")
                or (msg.get("_model_routing") or {}).get("outcome") == "selected"):
            return msg
        source_id = str(msg.get("handoff_from_stream_id") or "")
        source = await self.store.fetch_session(*source_id.split(":", 1)) if ":" in source_id else None
        alias = ((source or {}).get("account_binding") or {}).get("alias")
        if not alias or msg.get("_assistant_model") and msg["provider"] != source["provider"]:
            return msg
        return {**msg, "account": alias, "_account_carried": True}

    async def _record_protected_handoff(self, msg: dict[str, Any], host: str, name: str, key: str) -> None:
        """Bind a protected source's own handoff to its generation and token."""
        policy = getattr(self.sessions, "assistant", None)
        source_id = str(msg.get("handoff_from_stream_id") or "").strip()
        auth = msg.get("_auth_context") or {}
        if (policy is None or not msg.get("handoff") or ":" not in source_id
                or not auth.get("token_verified") or auth.get("stream_id") != source_id):
            return
        source = await self.store.fetch_session(*source_id.split(":", 1))
        if not policy.protects(source) or not source.get("token_hash"):
            return
        await self.store.record_assistant_handoff_receipt(
            host, key, source_id, str(auth.get("session_generation") or ""),
            str(source["token_hash"]), lifecycle_authority.logical_payload_hash(msg.get("_routing_wire", msg)), name)

    @staticmethod
    def _scheduled_handoff_generation(msg, source, policy):
        """Require the immutable admitting generation for protected schedules."""
        auth = msg.get("_auth_context") or {}
        source_id = str(msg.get("handoff_from_stream_id") or "")
        if (auth.get("service_actor") != "daemon:scheduler" or policy is None
                or not (policy.protects(source) or (policy.role and msg.get("role") == policy.role))):
            return None
        generation = auth.get("session_generation")
        if (not generation or not auth.get("token_verified")
                or auth.get("stream_id") != source_id or not source
                or source.get("status") != "open"
                or source.get("session_generation") != generation):
            raise VerbError("stale_owner_generation", "Scheduled handoff owner generation changed or is unbound")
        return str(generation)

    async def _finish_handoff(self, msg: dict[str, Any], successor_stream_id: str) -> dict[str, Any]:
        """Complete an admitted spawn, or a direct lifecycle transition."""
        source_id = str(msg.get("handoff_from_stream_id") or "").strip()
        host, name = self.sessions.split(successor_stream_id)
        key = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
        operation = self._handoffs.get((host, key or msg.get("request_id")))
        if operation is None:
            if ":" not in source_id:
                return {"state": "incomplete", "stage": "source", "error_code": "handoff_source_unknown"}
            source = await self.store.fetch_session(*self.sessions.split(source_id))
            target = await self.store.fetch_session(host, name)
            operation = handoffs.Operation(self, {
                "predecessor": source_id, "successor": successor_stream_id,
                "source_generation": (source or {}).get("session_generation"),
                "successor_generation": (target or {}).get("session_generation"),
                "kind": "scheduled" if (msg.get("_auth_context") or {}).get("service_actor") == "daemon:scheduler" else "direct",
                "reparent_children": bool(msg.get("reparent_children", True)),
                "steps": {}, "children_moved": 0, "prompts_moved": 0,
            })
        return await operation.run(msg)

    # -- reservation identity probes (spec §D1) ------------------------------

    async def _pane_started_at(self, pane_pid: str, *, host: str = "") -> str:
        """A pane's printed process start (not a portable birth token).
        Corroborates `pane_pid` at adoption (spec
        §D1). Empty when unreadable — the match then rests on `pane_pid` alone."""
        if not pane_pid or not str(pane_pid).isdigit():
            return ""
        if host and host != self.sessions.local_host and self.hosts is not None:
            try:
                rc, out = await self.hosts.run_command(
                    host, "ps", "-o", "lstart=", "-p", str(pane_pid), timeout=10.0,
                )
            except Exception:  # noqa: BLE001 - remote identity is best-effort
                return ""
            return canonical_start(out) if rc == 0 else ""
        from prockill import process_record
        record = await process_record(str(pane_pid))
        return canonical_start(record.get("start_id")) if record else ""

    async def _commit_pane_bound(
        self, host: str, name: str, request_id: str, tmux: tmux_transport.Tmux,
        *, nonce: str | None = None,
    ) -> bool:
        """Capture pane identity and atomically bind the original request and nonce.

        A cancelled, missing, or replaced reservation cannot admit the pane."""
        pane_pid = ""
        started_at = ""
        birth = None
        try:
            pane_pid = await tmux.pane_pid(name)
            if pane_pid and host != self.sessions.local_host and self.hosts is not None:
                started_at = await self._pane_started_at(pane_pid, host=host)
            elif pane_pid:
                from prockill import process_record
                if record := await process_record(pane_pid):
                    started_at = record["start_id"]
                    birth = record.get("birth")
        except Exception:  # noqa: BLE001 - identity is best-effort corroboration
            pass
        return await self.store.commit_tmux_created_fenced(
            host, name, request_id=request_id, nonce=nonce,
            pane_pid=pane_pid, pane_started_at=started_at,
            **({"pane_birth": birth} if birth is not None else {}),
        )

    async def _kill_uncommitted_pane(
        self, host: str, name: str, tmux: tmux_transport.Tmux, *, nonce: str = "",
    ) -> bool:
        """Verify teardown of a pane created before a rejected bind.

        Production transports verify the creation nonce and kill a stable pane
        id. An unconfirmed kill retains the durable reservation for reconciliation."""
        for _ in range(ROLLBACK_KILL_ATTEMPTS):
            try:
                if await tmux.session_state(name) == "gone":
                    return True
            except Exception:  # noqa: BLE001 - ambiguity stays non-destructive
                pass
            try:
                identity_reader = getattr(tmux, "pane_identity", None)
                identity = await identity_reader(name) if callable(identity_reader) else None
                if nonce and callable(getattr(tmux, "run", None)):
                    readable, observed = await self._tmux_nonce(name, tmux)
                    if not readable or observed != nonce:
                        return False
                if callable(identity_reader):
                    if not identity or not identity.get("pane_id"):
                        return False
                    await tmux.kill_pane(identity["pane_id"])
                else:
                    await tmux.kill_session(name)
            except Exception:  # noqa: BLE001 - a transient tmux stall must not strand us
                pass
        try:
            gone = await tmux.session_state(name) == "gone"
        except Exception:  # noqa: BLE001
            gone = False
        if not gone:
            log.warning(
                "cancelled spawn %s:%s: pane teardown unconfirmed, left to reconciler",
                host, name,
            )
        return gone

    async def _tmux_nonce(self, name: str, tmux: tmux_transport.Tmux) -> tuple[bool, str]:
        """Read the nonce from the target session's own tmux environment."""
        try:
            rc, out = await tmux.run(
                "show-environment", "-t", tmux_transport._target(name), PANE_NONCE_ENV,
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001 - transport ambiguity defers
            return (False, "")
        prefix = f"{PANE_NONCE_ENV}="
        line = next((item for item in out.splitlines() if item.startswith(prefix)), "")
        if rc == 0 and line:
            return (True, line[len(prefix):])
        return (False, "")

    async def _settle_identity_alive(
        self, res: dict[str, Any], host: str, name: str, request_id: str,
        past_deadline: bool, tmux: tmux_transport.Tmux,
    ) -> str:
        """Bind a LIVE same-name pane to its reservation (spec A1 three-way, A2).

        Returns ``"adopt"`` (our pane — caller persists the row and delivers),
        ``"released"`` (terminalized — foreign or nonce-less; the pane is NEVER
        killed), or ``"deferred"`` (retained for a later pass). The nonce path
        is explicit: **match → adopt; read-and-differs → terminalize foreign;
        unreadable → defer to the bounded deadline**."""
        outcome_identity = self._reconcile_outcome_identity(res)
        res_nonce = str(res.get("nonce") or "")
        if res_nonce:
            readable, pane_nonce = await self._tmux_nonce(name, tmux)
            if not readable:
                # A1: an unreadable tmux probe is NOT a mismatch. Defer; a
                # transient transport failure must never destroy a live spawn's
                # recovery handle. INV-5 bounds the deferral.
                if past_deadline:
                    await self.store.set_spawn_outcome(
                        host, name, "failed", request_id=request_id,
                        reason="spawn_identity_unverifiable: pane nonce unreadable past deadline",
                        **outcome_identity,
                    )
                    return "quarantined"
                log.info("deferred unreadable-nonce spawn intent host=%s name=%s", host, name)
                return "deferred"
            if pane_nonce != res_nonce:
                # A1: read-and-differs -> FOREIGN. Never adopt, never deliver the
                # brief, never kill the pane (ambiguous liveness -> never kill).
                await self.store.set_spawn_outcome(
                    host, name, "failed", request_id=request_id,
                    reason="foreign_pane: nonce mismatch",
                    **outcome_identity,
                )
                await self.store.release_stream_id_fenced(host, name, request_id)
                return "released"
            return "adopt"
        await self.store.set_spawn_outcome(
            host, name, "failed", request_id=request_id,
            reason="boot_not_ready", delivery_evidence="failed",
            **outcome_identity,
        )
        await self.store.release_stream_id_fenced(host, name, request_id)
        return "released"

    @staticmethod
    def _reconcile_outcome_identity(reservation: dict[str, Any]) -> dict[str, str | None]:
        """Carry a reconciled reservation's existing same-key identity into
        its terminal outcome.

        The atomic initial claim already owns admission.  This is only the
        data-completeness bridge that makes a terminal decision made later by
        the existing reconciler replayable through that same claim.
        """
        return {
            "idempotency_key": str(reservation.get("idempotency_key") or "") or None,
            "request_payload_hash": (
                str(reservation.get("request_payload_hash") or "") or None
            ),
        }

    @staticmethod
    def _reset_blocked_recorded(
        intent: dict[str, Any] | None,
        outcome: dict[str, Any] | None,
        session: dict[str, Any] | None,
    ) -> bool:
        """Recognize the durable reset block without reading or touching tmux."""
        return any(
            isinstance(value, dict)
            and (
                value.get("readiness_state") == CODEX_RESET_BLOCKED
                or value.get("readiness_reason") == CODEX_RESET_BLOCKED
                or value.get("bootstrap_state") == CODEX_RESET_BLOCKED
                or value.get("reason") == CODEX_RESET_BLOCKED
                or value.get("delivery_evidence") == CODEX_RESET_BLOCKED
            )
            for value in (intent, outcome, session)
        )

    async def _reset_blocked_spawn_recorded(
        self, host: str, name: str, intent: dict[str, Any] | None = None,
    ) -> bool:
        """Return true when restart reconciliation must preserve this pane."""
        if self._reset_blocked_recorded(intent, None, None):
            return True
        session = await self.store.fetch_session(host, name)
        # A current non-reset session wins over a stale name-keyed outcome from
        # an older lifecycle.  Reset outcomes predate generation-keyed outcome
        # storage, so checking them first could defer a fresh spawn forever.
        if session is not None:
            return self._reset_blocked_recorded(None, None, session)
        outcome = await self.store.get_spawn_outcome(host, name)
        return self._reset_blocked_recorded(None, outcome, None)

    # -- boot reconciliation of interrupted spawns (QA #5) -------------------

    async def _release_spawn_reservation(
        self, host: str, name: str, request_id: str,
    ) -> bool:
        return await self.store.release_stream_id_fenced(host, name, request_id)

    async def _settle_unresolved_spawn(
        self, host: str, name: str, request_id: str, nonce: str, *,
        hand_off_cancelled: bool = False,
    ) -> None:
        """Settle an interrupted spawn's own claim; never fall back.

        `hand_off_cancelled` says this teardown would have handed off its
        retained intent, which then holds even under a tombstone.
        If the settle fails or is itself cancelled, its outcome is unknown: no
        delete, pane action or outcome is invented, the original interruption
        propagates, and a distinct instance reconciles the surviving row."""
        try:
            await self.store.settle_spawn_claim(
                host, name, request_id=request_id, nonce=nonce,
                owner_instance_id=self.instance_id, hand_off_cancelled=hand_off_cancelled,
            )
        except Exception:  # noqa: BLE001 - never mask the original interruption
            log.exception("could not settle interrupted spawn claim %s:%s", host, name)

    async def reconcile_spawn_intents(
        self, *, limit: int | None = None, recurring: bool = False,
    ) -> dict[str, int]:
        """Resolve the spawn intents a crashed daemon left behind.

        A spawn writes its intent, creates the pane, then persists the session
        row; a death in between leaves a live pane no row points at — invisible
        to `sessions.refresh()` and to every verb. Each surviving intent is
        settled the only way the design allows:

          pane alive -> ADOPT   finish persisting the row; the pane keeps running
                       or ROLLBACK if registration itself fails
          pane gone  -> RELEASE drop the reservation, record the failed spawn

        Normal adoption never kills a pane. A registration failure is different:
        the reservation is the spawn's ownership fence and the pane has no
        addressable session row, so a confirmed rollback is required to avoid
        burning an invisible provider seat. Ambiguous rollback liveness retains
        the intent for a later reconciliation pass.

        Delivered handoffs share that rotation. Their pending delivery receipt
        authorizes custody recovery only, never another launch or adoption.
        Startup retains the existing full local pass. The existing
        SessionReconciler also calls this with ``recurring=True, limit=1``;
        positive host evidence and one actor-local rotation keep that pass both
        cheap and fair without another scheduler or retry queue.
        """
        async with self._intent_reconcile_lock:
            return await self._reconcile_spawn_intents_locked(limit=limit, recurring=recurring)

    async def _reconcile_spawn_intents_locked(
        self, *, limit: int | None, recurring: bool,
    ) -> dict[str, int]:
        adopted = released = 0
        reservations = await self.store.reservations(include_expired=True)
        actionable: list[dict[str, Any]] = []
        for res in reservations:
            host = str(res.get("host") or "")
            owner = str(res.get("owner_instance_id") or "")
            if self.instance_id and owner == self.instance_id:
                continue
            name = str(res.get("session_name") or "")
            request_id = str(res.get("request_id") or "").strip()
            outcome = await self.store.get_spawn_outcome(host, name)
            outcome_request_id = str((outcome or {}).get("request_id") or "").strip()
            # `indeterminate` is the interruption/unproven handle, retained for
            # exactly this pass (see the BaseException path in `_spawn_impl`):
            # it is settled only once a later reconciliation records delivered
            # or failed.
            if (
                request_id
                and outcome_request_id == request_id
                and str((outcome or {}).get("state") or "") in {"delivered", "failed"}
            ):
                if float(res.get("expires_at") or 0.0) < time.time():
                    released += int(
                        await self._release_spawn_reservation(host, name, request_id)
                    )
                continue
            if recurring:
                intent = tmux_transport._intent(res.get("payload"))
                session = await self.store.fetch_session(host, name)
                if self._reset_blocked_recorded(
                    intent,
                    outcome if session is None else None,
                    session,
                ):
                    continue
                if host != self.sessions.local_host:
                    configured = self.hosts is not None and host in getattr(self.hosts, "peers", {})
                    if configured and not self.hosts.is_online(host):
                        continue
            actionable.append(res)
        # Rotate delivered work and undelivered intents together. A recurring
        # pass still admits at most one operation. Never enter adoption or
        # rollback for an existing delivery.
        pending = await self.store.read_feature(
            lambda conn: list(handoffs.candidates(conn, self.sessions.local_host)))
        for row, receipt in pending:
            if not handoffs.proved(row, receipt):
                if not recurring:
                    legacy = {**receipt, "host": row["host"], "request_id": row["request_id"],
                              "key": row["idempotency_key"]}
                    handoffs.log_stop(handoffs.manual(legacy, "receipt", "handoff_proof_missing"))
                continue
            if (row["host"], receipt["key"]) not in self._handoffs:
                actionable.append({**row, "handoff": receipt})
        actionable.sort(key=lambda row: (str(row.get("host") or ""), str(row.get("session_name") or "")))
        if recurring and actionable and self._intent_reconcile_cursor:
            cursor = self._intent_reconcile_cursor
            split = next(
                (i for i, row in enumerate(actionable)
                 if f"{row.get('host')}:{row.get('session_name')}" > cursor),
                0,
            )
            actionable = actionable[split:] + actionable[:split]
        if limit is not None and limit > 0:
            actionable = actionable[:limit]

        for res in actionable:
            host, name = str(res["host"]), str(res["session_name"])
            request_id = str(res.get("request_id") or "")
            prior_owner = str(res.get("owner_instance_id") or "")
            if recurring:
                self._intent_reconcile_cursor = f"{host}:{name}"
            if res.get("handoff"):
                await handoffs.recover(self, res["handoff"])
                continue
            claimed = False
            if self.instance_id:
                claimed = await self.store.claim_spawn_intent(
                    host, name, request_id=request_id, prior_owner=prior_owner,
                    owner_instance_id=self.instance_id,
                )
                if not claimed:
                    continue
            try:
                disposition = await self._reconcile_one_spawn_intent(res)
            finally:
                if claimed:
                    await self.store.restore_spawn_intent_owner(
                        host, name, request_id=request_id,
                        owner_instance_id=self.instance_id, prior_owner=prior_owner,
                    )
            if disposition == "adopted":
                adopted += 1
            elif disposition == "released":
                released += 1
        if adopted or released:
            log.info("reconciled spawn intents: adopted=%d released=%d", adopted, released)
        return {"adopted": adopted, "released": released}

    async def _cleanup_cancelled_spawn(self, res: dict[str, Any]) -> str:
        """Consume a retained cancellation obligation only after confirmed cleanup.

        Unknown/offline/foreign identity keeps the handle for the existing
        recurring reconciler. Cancellation never authorizes adopting or briefing.
        """
        host, name = str(res["host"]), str(res["session_name"])
        request_id = str(res.get("request_id") or "")
        tmux = self.tmux
        if host != self.sessions.local_host:
            if (self.hosts is None or host not in getattr(self.hosts, "peers", {})
                    or not self.hosts.is_online(host)):
                return "deferred"
            tmux = self.hosts.tmux_for(host)
        state = await self._session_state_for_wait(name, tmux)
        if state == "alive":
            nonce = str(res.get("nonce") or "")
            if nonce:
                readable, observed = await self._tmux_nonce(name, tmux)
                if not readable or observed != nonce:
                    return "deferred"
            else:
                # Older rows can establish ownership with persisted process
                # identity; a name alone never grants destructive authority.
                pid = str(res.get("pane_pid") or "")
                if not pid or pid != str(await tmux.pane_pid(name)):
                    return "deferred"
                started = canonical_start(res.get("pane_started_at"))
                if not started or started != await self._pane_started_at(pid, host=host):
                    return "deferred"
            if not await self._kill_uncommitted_pane(host, name, tmux, nonce=nonce):
                return "deferred"
        elif state != "gone":
            return "deferred"
        row = await self.store.fetch_session(host, name)
        generation = (tmux_transport._intent(res.get("payload")).get("open_fields") or {}).get(
            "session_generation"
        )
        if row and row.get("status") == "open" and generation == row.get("session_generation"):
            await self.sessions.mark_closed(
                host, name, reason="cancelled_before_bind", expected_generation=generation,
                close_kind="spawn_rollback",
            )
        if host != self.sessions.local_host:
            owner = self.instance_id or str(res.get("owner_instance_id") or "")
            nonce = str(res.get("nonce") or "")
            witness = await self.store.cancelled_creation_snapshot(
                host, name, request_id=request_id, nonce=nonce, owner_instance_id=owner,
            )
            if witness is None or await self._session_state_for_wait(name, tmux) != "gone":
                return "deferred"
            released = await self.store.release_cancelled_remote_creation(
                host, name, request_id=request_id, nonce=nonce, owner_instance_id=owner,
                observed_witness=witness,
            )
            return "released" if released else "deferred"
        await self.store.release_stream_id_fenced(host, name, request_id, cleanup_confirmed=True)
        return "released"

    async def _reconcile_one_spawn_intent(self, res: dict[str, Any]) -> str:
        host, name = str(res["host"]), str(res["session_name"])
        request_id = str(res.get("request_id") or "")
        if await self.store.spawn_cancelled(host, name, request_id):
            return await self._cleanup_cancelled_spawn(res)
        outcome_identity = self._reconcile_outcome_identity(res)
        intent = tmux_transport._intent(res.get("payload"))
        queued_outcome = await self.store.get_spawn_outcome(host, name)
        if (queued_outcome and queued_outcome.get("request_id") == request_id
                and (queued_outcome.get("delivery_receipt") or {}).get("failure_code")
                # Outcomes recorded before S2 removed the approval-prompt refusal.
                == "provider_prompt_waiting"):
            await self.store.release_stream_id_fenced(host, name, request_id)
            return "released"
        if str((queued_outcome or {}).get("state") or "") == "queued":
            # The runtime FIFO is intentionally not replayed after a daemon
            # restart. No pane has been created, so fail the durable handle and
            # let the client resubmit rather than silently hanging it forever.
            await self.store.set_spawn_outcome(
                host,
                name,
                "failed",
                request_id=request_id,
                reason="spawn_queue_evicted",
                delivery_evidence="queue_evicted",
                delivery_receipt={
                    "state": "evicted",
                    "delivery_status": "failed",
                    "queue_handle": (
                        queued_outcome.get("delivery_receipt", {}).get("queue_handle")
                        if isinstance(queued_outcome.get("delivery_receipt"), dict) else None
                    ),
                },
                **outcome_identity,
            )
            row = await self.store.fetch_session(host, name)
            if isinstance(row, dict) and str(row.get("status") or "") == "open":
                await self._publish_spawn_state(
                    host, name, "failed", reason="spawn_queue_evicted",
                )
                await self.sessions.mark_closed(
                    host, name, reason="spawn_queue_evicted",
                    expected_generation=str(row.get("session_generation") or "") or None,
                    close_kind="spawn_rollback",
                )
                if emit_if_changed := getattr(
                    getattr(self.sessions, "_inventory_emitter", None), "emit_if_changed", None,
                ):
                    await emit_if_changed(immediate=True)
            await self.store.release_stream_id_fenced(host, name, request_id)
            return "released"
        if await self._reset_blocked_spawn_recorded(host, name, intent):
            # The pane remains the operator's recovery surface.  Do not even
            # run the liveness/identity adoption path: it can eventually call
            # `_settle_adoption`, whose only automatic recovery is input.
            log.info("preserving reset-blocked spawn intent host=%s name=%s", host, name)
            return "deferred"
        past_deadline = float(res.get("expires_at") or 0.0) < time.time()
        if is_ephemeral_probe_session(name):
            await self.store.set_spawn_outcome(
                host, name, "failed", request_id=request_id,
                reason="ephemeral probe session is never adopted",
                **outcome_identity,
            )
            await self.store.release_stream_id_fenced(host, name, request_id)
            return "released"

        tmux = self.tmux
        if host != self.sessions.local_host:
            configured = self.hosts is not None and host in getattr(self.hosts, "peers", {})
            if configured:
                # No positive reachability means no transport attempt and no
                # blind deadline release: the reservation remains the only safe
                # handle for a pane that may still be live.
                if not self.hosts.is_online(host):
                    log.info("deferred remote spawn intent host=%s name=%s", host, name)
                    return "deferred"
                tmux = self.hosts.tmux_for(host)
            else:
                if not int(res.get("tmux_created") or 0) and res.get("payload") is not None:
                    if past_deadline:
                        await self.store.set_spawn_outcome(
                            host, name, "failed", request_id=request_id,
                            reason="spawn_identity_unverifiable: host no longer matches --local-host past deadline",
                            **outcome_identity,
                        )
                        await self.store.release_stream_id_fenced(host, name, request_id)
                        return "released"
                    return "deferred"
                await self.store.set_spawn_outcome(
                    host, name, "failed", request_id=request_id,
                    reason="spawn_interrupted: reservation host no longer matches --local-host",
                    **outcome_identity,
                )
                await self.store.release_stream_id_fenced(host, name, request_id)
                return "released"

        state = await self._session_state_for_wait(name, tmux)
        if state == "alive":
            gate = await self._settle_identity_alive(
                res, host, name, request_id, past_deadline, tmux,
            )
            if gate in {"released", "quarantined"}:
                return gate
            if gate == "deferred":
                return gate
            disposition = await self._adopt_interrupted_spawn(
                host, name, request_id, intent, tmux,
                reservation=res,
                **outcome_identity,
            )
            if disposition in {"adopted", "released"}:
                await self.store.release_stream_id_fenced(host, name, request_id)
            return disposition
        if state == "gone":
            await self.store.set_spawn_outcome(
                host, name, "failed", request_id=request_id,
                reason=(
                    "spawn_interrupted: daemon restarted before spawn intent was persisted"
                    if res.get("payload") is None else
                    "spawn_interrupted: daemon restarted before the session row was persisted"
                ),
                **outcome_identity,
            )
            await self.store.release_stream_id_fenced(host, name, request_id)
            return "released"
        log.info("deferred indeterminate spawn intent host=%s name=%s", host, name)
        return "deferred"

    async def _adopt_interrupted_spawn(
        self, host: str, name: str, request_id: str, intent: dict[str, Any], tmux: tmux_transport.Tmux,
        *, idempotency_key: str | None = None, request_payload_hash: str | None = None,
        reservation: dict[str, Any] | None = None,
    ) -> str:
        deferred = await self.store.get_deferred_reap(f"{host}:{name}")
        if deferred is not None and (
            not deferred["done_at"]
            or not (intent.get("open_fields") or {}).get("session_generation")
            or (intent.get("open_fields") or {}).get("session_generation") == deferred["generation"]
        ):
            # Retain the tombstone even after completion: a stale interrupted
            # spawn must not resurrect the closed generation or brief its pane.
            return "deferred"
        if reservation is None:
            reservations = [r for r in await self.store.reservations(include_expired=True)
                            if r["host"] == host and r["session_name"] == name
                            and str(r.get("request_id") or "") == request_id]
            if not reservations:
                return "deferred"
            reservation = reservations[0]
        if not await self._commit_pane_bound(
            host, name, request_id, tmux, nonce=str(reservation.get("nonce") or ""),
        ):
            if await self.store.spawn_cancelled(host, name, request_id):
                return await self._cleanup_cancelled_spawn(reservation)
            return "deferred"
        if await self._reset_blocked_spawn_recorded(host, name, intent):
            # Adoption includes prompt reconciliation on the live-pane path.
            # A reset offer is explicitly outside that recovery contract, so
            # retain the reservation and leave the pane untouched.
            log.info("skipping adoption for reset-blocked pane %s:%s", host, name)
            return "deferred"
        row = await self.store.fetch_session(host, name)
        expected_generation = str((intent.get("open_fields") or {}).get("session_generation") or "")
        invalidated = None
        if row and expected_generation and row.get("session_generation") != expected_generation:
            invalidated = "spawn_generation_changed"
        elif row and row.get("status") == "closed" and row.get("close_kind"):
            invalidated = "spawn_target_closed"
        if (invalidated == "spawn_generation_changed" and row
                and row.get("status") == "closed" and not row.get("close_kind")):
            # A retained dead row cannot authorize replacing its generation.
            # Retire only this request's exact nonce pane, keeping the prior
            # row intact. An explicit close or an open successor stays on the
            # existing refusal path below.
            async with self.sessions._lifecycle_lock(host, name):
                current = await self.store.fetch_session(host, name)
                if (not current or current.get("status") != "closed"
                        or current.get("close_kind")
                        or current.get("session_generation") != row.get("session_generation")):
                    return "deferred"
                nonce = str(reservation.get("nonce") or "")
                if not nonce or not await self.store.owns_spawn_intent(host, name, request_id, nonce):
                    return "deferred"
                cleaned = await self._kill_uncommitted_pane(host, name, tmux, nonce=nonce)
                await self.store.set_spawn_outcome(
                    host, name, "failed" if cleaned else "indeterminate", request_id=request_id,
                    reason=("spawn_generation_changed: owned pre-admission pane cleaned"
                            if cleaned else "spawn_generation_changed: owned pane cleanup unknown"),
                    delivery_evidence="pane_cleanup_confirmed" if cleaned else "pane_cleanup_unknown",
                    idempotency_key=idempotency_key, request_payload_hash=request_payload_hash,
                )
                return "released" if cleaned else "deferred"
        if invalidated:
            await self.store.set_spawn_outcome(
                host, name, "failed", request_id=request_id, reason=invalidated,
                idempotency_key=idempotency_key, request_payload_hash=request_payload_hash,
            )
            return "adopted"  # Retire this stale intent; never touch the current pane.
        authority = getattr(self.store, "transfer_authority_state", None)
        if expected_generation and callable(authority) and await authority(f"{host}:{name}", expected_generation):
            return "deferred"
        if row is None or str(row.get("status") or "") != "open":
            try:
                # `"open_fields" not in intent` means the persisted intent
                # itself could not be read back (`tmux_transport._intent()` on a missing or
                # unparseable `payload`) — distinct from a genuinely-fielded
                # intent whose `open_fields` happen to be empty/None. Admitting
                # a row in the former case would silently register a
                # wrong-tuple, unbriefed seat as if it faithfully reflected
                # the original request (spawn param-drop registration).
                if "open_fields" not in intent:
                    raise VerbError(
                        "spawn_intent_unreadable",
                        f"persisted spawn intent for {host}:{name} could not be read; "
                        "refusing to admit a defaulted registration",
                    )
                adopted_fields = dict(intent["open_fields"])
                objective, source, error = resolve_objective(
                    adopted_fields.get("objective"), objective_supported=False,
                    parent_stream_id=adopted_fields.get("parent_stream_id"),
                    brief=str(intent.get("brief") or ""), title=adopted_fields.get("title"))
                if error:
                    raise VerbError(error, error)
                adopted_fields.update(objective=objective, objective_source=source)
                adopted_fields["visibility"] = tmux_transport.open_fields(adopted_fields)["visibility"]
                await self.sessions.open(
                    host, name, **adopted_fields,
                    pane_pid=await tmux.pane_pid(name),
                    pane_status="pane_alive",
                    fence=request_id,
                )
            except Exception as exc:  # noqa: BLE001 - registration must fail closed
                # The pane is already live and the row write is the only step
                # that makes it addressable. The durable reservation fences this
                # pane to this spawn, so a confirmed rollback is safer than
                # leaving an invisible Claude/Codex seat burning a provider slot.
                log.exception("session registration failed during adoption for %s", f"{host}:{name}")
                rolled_back = await self._rollback_kill(host, name, tmux)
                if not rolled_back:
                    # Transport ambiguity means we cannot claim the pane is
                    # gone. Keep the intent and reservation so a later boot can
                    # retry registration; never release a live orphan blind.
                    await self.store.mark_tmux_created(host, name, request_id=request_id)
                    log.error("deferred registration rollback for %s:%s", host, name)
                    return "deferred"
                # `Sessions.open` normally either writes and caches or raises
                # before the insert. Keep the residual case safe too: a cache
                # failure after the store commit must not leave an OPEN row over
                # the pane we just confirmed dead.
                try:
                    if await self.store.fetch_session(host, name):
                        await self.sessions.mark_closed(
                            host, name,
                            reason=f"session registration failed after pane creation: {exc}",
                            reap_status="unknown",
                            survivors=[],
                            close_kind="spawn_rollback",
                        )
                except Exception:  # noqa: BLE001 - rollback already confirmed
                    log.exception("could not close partial registration row for %s:%s", host, name)
                try:
                    await self.store.set_spawn_outcome(
                        host, name, "failed", request_id=request_id,
                        delivery_evidence="registration_failed",
                        reason=exc.code if isinstance(exc, VerbError) and exc.code.startswith("objective_") else f"session registration failed after pane creation: {exc}",
                        idempotency_key=idempotency_key,
                        request_payload_hash=request_payload_hash,
                    )
                except Exception:  # noqa: BLE001 - pane rollback already confirmed
                    log.exception("could not persist registration-failure outcome for %s:%s", host, name)
                return "released"
        # `await_spawn` must never pend forever on a spawn nobody will finish.
        # `_settle_adoption` reconciles the live pane to a definite outcome:
        # delivered, failed, or indeterminate. Only a dead pane is failed by
        # the caller before we are ever reached.
        brief = str(intent.get("brief") or "")
        receipt = intent.get("delivery_receipt")
        try:
            prior = await self.store.get_spawn_outcome(host, name)
            if (isinstance(prior, dict) and str(prior.get("request_id") or "") == request_id
                    and isinstance(prior.get("delivery_receipt"), dict)):
                prior_receipt = prior["delivery_receipt"]
                if prior_receipt.get("transport") == "native_argv":
                    receipt = {**(receipt if isinstance(receipt, dict) else {}), **prior_receipt}
                elif (not isinstance(receipt, dict) or receipt.get("proof_watermark_state") != "reachable") and (
                    prior.get("state") == "indeterminate" and prior_receipt.get("proof_watermark_state") == "reachable"
                ):
                    receipt = prior_receipt
        except Exception:
            log.debug("adoption prior receipt unavailable stream=%s", f"{host}:{name}", exc_info=True)
        try:
            state, evidence, reason = await self._settle_adoption(
                host, name, brief, tmux,
                delivery_receipt=receipt if isinstance(receipt, dict) else None,
                resume={"request_id": request_id, "nonce": str((reservation or {}).get("nonce") or ""),
                        "intent": intent, "expires_at": float((reservation or {}).get("expires_at") or 0.0),
                        "owner_instance_id": (reservation or {}).get("owner_instance_id")},
            )
        except Exception:  # noqa: BLE001 - one bad intent never aborts the boot pass
            # Preserve the reservation: a definite failure could release the
            # only durable handle while the remote pane is still live.
            log.exception("adoption reconcile failed for %s", name)
            return "deferred"
        current = await self.store.fetch_session(host, name)
        if (current is None or current.get("status") != "open"
                or (expected_generation and current.get("session_generation") != expected_generation)):
            return "deferred"
        if not brief:
            receipt = dict(receipt) if isinstance(receipt, dict) else {}
            receipt.update({"state": "not_requested", "delivery_status": "not_requested"})
            if (state in {"delivered", "failed"}
                    and str(current.get("provider") or "") in READY_PREDICATES
                    and current.get("bootstrap_state") in {"starting", "unproven"}):
                async with self.sessions._lifecycle_lock(host, name):
                    ready_row = await self.store.fetch_session(host, name)
                    if (not ready_row or ready_row.get("status") != "open"
                            or ready_row.get("session_generation") != current.get("session_generation")):
                        return "deferred"
                    bootstrap = "ready" if state == "delivered" else "failed"
                    updated = await self.store.update_session(
                        host, name, expected_generation=str(ready_row.get("created_at") or ""),
                        bootstrap_state=bootstrap,
                    )
                    if updated is None:
                        return "deferred"
                    self.sessions.apply_durable(f"{host}:{name}", bootstrap_state=bootstrap)
                    receipt["bootstrap_state"] = bootstrap
        if state == "delivered" and brief:
            async with self.sessions._lifecycle_lock(host, name):
                current = await self.store.fetch_session(host, name)
                if isinstance(current, dict):
                    created_at = str(current.get("created_at") or "")
                    updated = await self.store.update_session(
                        host,
                        name,
                        expected_generation=created_at,
                        bootstrap_state="started",
                    )
                    if updated is not None:
                        self.sessions.apply_durable(
                            f"{host}:{name}", bootstrap_state="started",
                        )
        if state == "indeterminate":
            # An authoritative Store outage is not a no-submission result. Keep
            # the existing reservation and receipt so the next reconcile can
            # retry the same post-watermark proof without admitting or pasting
            # another pane.
            receipt = dict(receipt) if isinstance(receipt, dict) else {}
            receipt.update({
                "state": "indeterminate",
                "delivery_status": "indeterminate",
                "bootstrap_state": "starting",
                "proof_state": (
                    "unreachable"
                    if "unreachable" in reason or "timeout" in reason
                    else "pending"
                ),
                "proof_watermark": receipt.get("proof_watermark"),
                "proof_watermark_state": receipt.get("proof_watermark_state"),
                "proof_watermark_reason": receipt.get("proof_watermark_reason"),
                "failure_code": (
                    "spawn_delivery_unknown" if reason.startswith("spawn_delivery_unknown")
                    else receipt.get("failure_code") or "native_initial_prompt_delivery_unproven"
                ),
                "failure_reason": receipt.get("failure_reason") or reason,
                "delivery_failed_at": receipt.get("delivery_failed_at") or iso_now(),
            })
            async with self.sessions._lifecycle_lock(host, name):
                current = await self.store.fetch_session(host, name)
                if isinstance(current, dict) and str(current.get("status") or "") == "open":
                    updated = await self.store.update_session(
                        host,
                        name,
                        expected_generation=str(current.get("created_at") or ""),
                        bootstrap_state="starting",
                    )
                    if updated is not None:
                        self.sessions.apply_durable(
                            f"{host}:{name}", bootstrap_state="starting",
                        )
            if not brief:
                # Delivery was never requested; uncertainty concerns bootstrap.
                receipt.update({"state": "not_requested", "delivery_status": "not_requested",
                                "failure_code": "boot_not_ready", "failure_reason": reason})
                receipt.pop("delivery_failed_at", None)
            await self.store.set_spawn_outcome(
                host, name, "indeterminate", request_id=request_id,
                delivery_evidence=evidence, reason=reason,
                idempotency_key=idempotency_key,
                request_payload_hash=request_payload_hash,
                delivery_receipt=receipt,
            )
            return "deferred"
        if isinstance(receipt, dict) and state == "delivered" and receipt.get("delivery_failed_at"):
            receipt = {**receipt, "delivered_late_at": iso_now()}
        if isinstance(receipt, dict) and state == "delivered":
            receipt = {
                **receipt,
                "state": "delivered",
                "delivery_status": "delivered",
                "to_stream_id": f"{host}:{name}",
                "delivery_ack_at": iso_now(),
            }
        if not brief and isinstance(receipt, dict):
            receipt.update({"state": "not_requested", "delivery_status": "not_requested"})
            receipt.pop("delivery_ack_at", None)
            receipt.pop("delivered_late_at", None)
        await self.store.set_spawn_outcome(
            host, name, state, request_id=request_id,
            delivery_evidence=evidence, reason=reason,
            idempotency_key=idempotency_key,
            request_payload_hash=request_payload_hash,
            **({"delivery_receipt": receipt} if isinstance(receipt, dict) else {}),
            start_thread=intent.get("start_thread"),
        )
        if state == "delivered" and self.start_threads is not None:
            await self.start_threads.settled(host, name, intent.get("start_thread"))
        return "adopted"

    def _adoption_receipt_watermark(
        self, stream_id: str, delivery_receipt: dict[str, Any] | None,
    ) -> EventWatermark | None:
        """The adoption proof boundary a receipt supports, or None when the
        receipt is transcript-only."""
        if not isinstance(delivery_receipt, dict):
            return None
        watermark_state = str(delivery_receipt.get("proof_watermark_state") or "")
        if watermark_state not in {"reachable", "unreachable"}:
            return None
        try:
            watermark = EventWatermark(
                stream_id,
                int(delivery_receipt.get("proof_watermark")),
                watermark_state,
                str(delivery_receipt.get("proof_watermark_reason") or ""),
            )
        except (TypeError, ValueError):
            return None
        # A pre-paste read that failed leaves the spawn's own fence as boundary.
        return self._spawn_fenced_watermark(watermark)

    async def _adoption_event_proof(
        self,
        stream_id: str,
        brief: str,
        delivery_receipt: dict[str, Any] | None,
        *,
        timeout_s: float,
    ) -> EventProof | None:
        """Use the pre-admission coordinator Store watermark as adoption authority.

        A delivery receipt with a reachable pre-action watermark is the only
        safe boundary for post-restart proof (an unreadable pre-paste watermark
        falls back to the spawn's own generation fence).  Do not take a fresh watermark
        here: doing so could turn a USER event from this spawn into the
        boundary and erase the very evidence adoption is meant to recover.
        Old test doubles may expose only ``watermark()``; those remain
        transcript-only and fail closed when lsof cannot find a file.
        """
        watermark = self._adoption_receipt_watermark(stream_id, delivery_receipt)
        if watermark is None:
            return None
        lookup = getattr(self.submission_proof, "lookup", None)
        if not callable(lookup):
            return EventProof(
                "unreachable", stream_id, watermark.daemon_seq,
                reason="event_store_unavailable",
            )
        bounded_timeout = min(REMOTE_EVENT_LOOKUP_BOUND_S, float(timeout_s))
        if bounded_timeout <= 0:
            return EventProof(
                "unreachable", stream_id, watermark.daemon_seq,
                reason="event_store_deadline_expired",
            )
        try:
            observed = await asyncio.wait_for(
                lookup(
                    stream_id,
                    expected_text=brief,
                    watermark=watermark,
                    timeout_s=bounded_timeout,
                ),
                timeout=bounded_timeout,
            )
        except asyncio.TimeoutError:
            return EventProof(
                "unreachable", stream_id, watermark.daemon_seq,
                reason="event_store_timeout",
            )
        except Exception:  # noqa: BLE001 - durable proof remains fail-closed
            log.exception("adoption event proof read failed for %s", stream_id)
            return EventProof(
                "unreachable", stream_id, watermark.daemon_seq,
                reason="event_store_unreachable",
            )
        if isinstance(observed, EventProof):
            return observed
        return EventProof(
            "unreachable", stream_id, watermark.daemon_seq,
            reason="event_store_invalid_response",
        )

    async def _bounded_adoption_transcript_status(
        self, name: str, needle: str, *, host: str | None, tmux: tmux_transport.Tmux,
        deadline: float | None = None, allowance_s: float | None = None,
    ) -> str:
        """Run the advisory transcript probe inside the adoption deadline.

        With ``allowance_s`` the probe gets that full allowance measured from
        this invocation and its source is always invoked; an observation that
        did not finish inside that allowance, or an enumeration that did not
        provably run, raises TranscriptInconclusive. Otherwise it runs
        to the absolute ``deadline``; a deadline already spent returns
        ``unobserved`` without invoking the source.

        The fallback invocation preserves injected transcript doubles that
        predate the absolute-deadline and inconclusive keywords.  The outer
        wait still bounds those doubles to the same deadline.
        """
        allowance: asyncio.Timeout | None = None
        if allowance_s is not None:
            remaining = float(allowance_s)
            deadline = time.monotonic() + remaining
        else:
            remaining = float(deadline) - time.monotonic()
            if remaining <= 0:
                return "unobserved"
        keywords: dict[str, Any] = {"absolute_deadline": deadline}
        if allowance_s is not None:
            keywords["inconclusive_raises"] = True
        try:
            while True:
                try:
                    probe = self._transcript_status(name, needle, host=host, tmux=tmux, **keywords)
                    break
                except TypeError as exc:
                    rejected = next((key for key in keywords if key in str(exc)), None)
                    if rejected is None:
                        raise
                    del keywords[rejected]
            async with asyncio.timeout(remaining) as allowance:
                return await probe
        except TimeoutError:
            # Only this wrapper's own allowance elapsing means no transcript;
            # a TimeoutError raised by the source is the source's error. An
            # expiry observation that did not finish never ran to completion.
            if allowance is not None and allowance.expired():
                if allowance_s is not None:
                    raise TranscriptInconclusive("the expiry observation did not finish inside its allowance")
                return "no_transcript"
            raise

    _ADOPTION_DELIVERED_EVENT = (
        "delivered",
        "event_store",
        "adopted_after_restart: exact post-watermark USER event present in generation-fenced Store",
    )

    # Terminal results of the post-paste loop, by decision code.
    _ADOPTION_RESULTS = {
        "D_EVENT": _ADOPTION_DELIVERED_EVENT,
        "D_TRANSCRIPT": ("delivered", "transcript", "adopted_after_restart: brief present in provider transcript"),
        "F_ABSENT": ("failed", "transcript_absent",
                     "adopted_after_restart: transcript located without brief; daemon does not re-paste"),
        "F_DIED_DELIVERY": ("failed", "pane_died_during_boot", "adopted pane died before delivery was proved"),
        "F_DIED_TRANSCRIPT": ("failed", "pane_died_during_boot", "adopted pane died before its transcript appeared"),
        "F_NEVER": ("failed", "agent_never_started", "boot deadline expired with no provider transcript ever created"),
        "I_SDU": ("indeterminate", "live_pane_unproven",
                  "spawn_delivery_unknown: saved pre-paste watermark; no affirmative prompt delivery proof"),
        "I_LIVENESS": ("indeterminate", "live_pane_unproven",
                       "pane_liveness_unknown: adoption reconciliation deferred"),
    }

    @staticmethod
    def _saved_prepaste_watermark(receipt: dict[str, Any] | None) -> bool:
        """A direct/staged receipt whose pre-paste watermark was saved: the
        paste may have happened, so missing proof is never a failure."""
        return bool(
            isinstance(receipt, dict)
            and receipt.get("transport") in {"direct", "staged"}
            and receipt.get("proof_watermark_state") == "reachable"
        )

    @staticmethod
    def _decide_adoption(transcript: str, pane: str, store: str, saved_watermark: bool,
                         expiry_pass: bool) -> str:
        """One proof-capable adoption pass, decided from its observations alone.

        ``transcript`` is found/absent/none/error, ``pane`` alive/gone/unknown,
        ``store`` (the gate sample) proven/pending/unavailable. Returns a
        result code, ``RAISE`` or ``CONTINUE``; the rules are amendment D's
        table, first match wins. Pure: no I/O, clock or logging."""
        if store == "proven":
            return "D_EVENT"
        if transcript == "found":
            return "D_TRANSCRIPT"
        if transcript == "error":
            return "RAISE"
        if saved_watermark:
            if store == "unavailable":
                return "I_SDU"
            if transcript == "absent" or expiry_pass:
                return "F_DIED_DELIVERY" if pane == "gone" else "I_SDU"
            return "F_DIED_TRANSCRIPT" if pane == "gone" else "CONTINUE"
        if store == "unavailable":
            return "I_STORE"
        if pane == "unknown":
            return "I_LIVENESS" if expiry_pass else "CONTINUE"
        if transcript == "absent":
            return "F_ABSENT"
        if pane == "gone":
            return "F_DIED_TRANSCRIPT"
        return "F_NEVER" if expiry_pass else "CONTINUE"

    @staticmethod
    def _decide_transcript_only_adoption(transcript: str, pane: str, saved_watermark: bool,
                                         expired_before_pane: bool, expired_after_pane: bool) -> str:
        """One transcript-only adoption pass, as on the pre-gate loop: the
        saved-watermark guard reads the clock before the liveness read, the
        boot deadline after it. Pure, like ``_decide_adoption``."""
        if transcript == "found":
            return "D_TRANSCRIPT"
        if transcript == "error":
            return "RAISE"
        if saved_watermark:
            if transcript == "absent" or expired_before_pane:
                return "F_DIED_DELIVERY" if pane == "gone" else "I_SDU"
            if pane == "gone":
                return "F_DIED_TRANSCRIPT"
            return "I_SDU" if expired_after_pane else "CONTINUE"
        if transcript == "absent":
            return "F_ABSENT"
        if pane == "gone":
            return "F_DIED_TRANSCRIPT"
        if expired_after_pane:
            return "F_NEVER" if pane == "alive" else "I_LIVENESS"
        return "CONTINUE"

    async def _adoption_pane_state(self, name: str, tmux: tmux_transport.Tmux) -> str:
        """Tri-state pane liveness for adoption: any error is unknown."""
        try:
            return await self._session_state_for_wait(name, tmux)
        except Exception:  # noqa: BLE001 - an unreadable pane is neither alive nor dead
            return "unknown"

    async def _settle_adoption(
        self, host: str, name: str, brief: str, tmux: tmux_transport.Tmux,
        *, delivery_receipt: dict[str, Any] | None = None,
        resume: dict[str, Any] | None = None,
    ) -> tuple[str, str, str]:
        """QA #16 FINAL reconcile for an adopted LIVE pane. Returns
        `(state, delivery_evidence, reason)`; state is `delivered`, `failed`, or
        `indeterminate`. Claude's unavailable authoritative Store is
        indeterminate, not proof of no submission. A saved direct/staged
        pre-paste watermark also makes missing proof indeterminate: neither an
        absent transcript nor a deadline proves the physical input did not happen.
        Legacy intents without this watermark retain their historical outcomes:

          generation-fenced USER event after the saved watermark
                                      -> delivered/event_store
          transcript needle present  -> delivered/transcript   (submitted pre-crash)
          transcript located, absent  -> failed/transcript_absent
          no transcript located yet   -> the CLI is still booting; re-check until it
                                          appears. Boot deadline with no transcript
                                          EVER created -> failed/agent_never_started
                                          (a live pane whose agent never started).

        All file/process probes run off the event loop; boot-path only."""
        session = await self.store.fetch_session(host, name)
        if self._reset_blocked_recorded(None, None, session):
            # This defensive guard also covers direct callers of the adoption
            # settle seam.  The normal reconcile path returns earlier.
            return (
                "indeterminate",
                CODEX_RESET_BLOCKED,
                CODEX_RESET_BLOCKED,
            )
        if (not brief and session
                and str(session.get("provider") or "") in READY_PREDICATES
                and session.get("bootstrap_state") in {"starting", "unproven"}):
            # No initial input is a delivery fact, not a provider-ready signal.
            # Reuse the normal bounded observer without sending any input.
            ready = await self._await_provider_ready(
                name, str(session["provider"]), tmux,
                absolute_deadline=time.monotonic() + ADOPTION_BOOT_DEADLINE_S,
            )
            if ready.ready:
                if await self._session_state_for_wait(name, tmux) == "gone":
                    return "failed", "pane_died_during_boot", "promptless adopted pane died after readiness observation"
                request_id = str((resume or {}).get("request_id") or "")
                nonce = str((resume or {}).get("nonce") or "")
                readable, observed_nonce = await self._tmux_nonce(name, tmux)
                if (not request_id or not nonce or not readable or observed_nonce != nonce
                        or not await self.store.owns_spawn_intent(host, name, request_id, nonce)
                        or not await self._current_spawn_pane_verified_alive(
                            host, name, tmux, expected_generation=str(session.get("session_generation") or ""),
                        )
                        or str(await tmux.pane_pid(name)) != str(session.get("pane_pid") or "")):
                    return ("indeterminate", "provider_identity_unproven",
                            "adopted_after_restart: promptless readiness pane identity is unverified")
            if not ready.ready:
                if await self._session_state_for_wait(name, tmux) == "gone":
                    return "failed", "pane_died_during_boot", "promptless adopted pane died before readiness"
                return ("indeterminate", "provider_booting",
                        "adopted_after_restart: promptless provider readiness unknown"
                        + (f": {ready.reason}" if ready.reason else ""))
        if not brief:
            return "delivered", "not_requested", "adopted_after_restart: no brief to deliver"
        provider = str((session or {}).get("provider") or "")
        stream_id = f"{host}:{name}"
        if isinstance(delivery_receipt, dict) and (
            str(delivery_receipt.get("transport") or "") == "native_argv"
        ):
            observed = await self._confirm_native_initial_prompt(
                stream_id, brief,
                absolute_deadline=(
                    time.monotonic() + SPAWN_SUBMISSION_PROOF_BOUND_S
                ),
            )
            if observed.proven:
                return (
                    "delivered",
                    "native_argv",
                    ("adopted_after_restart" if (
                        self.instance_id
                        and (delivery_receipt.get("spawn_daemon_instance_id") or (resume or {}).get("owner_instance_id"))
                        and (delivery_receipt.get("spawn_daemon_instance_id") or (resume or {}).get("owner_instance_id")) != self.instance_id
                    ) else "late_first_user_event") + ": first USER event proves native argv delivery",
                )
            return (
                "indeterminate",
                "live_pane_unproven",
                "native_initial_prompt_delivery_failed: "
                f"{observed.reason or observed.state}",
            )
        if provider == "codex" and not self._saved_prepaste_watermark(delivery_receipt):
            # Existing staged Codex intents predate the native route. They may
            # never be re-pasted or Enter-recovered after a restart.
            return (
                "indeterminate",
                "live_pane_unproven",
                "legacy Codex initial prompt lacks native first-event proof",
            )
        if (
            resume is not None
            and provider in READY_PREDICATES
            and self._brief_never_pasted(delivery_receipt)
            and time.time() <= float(resume.get("expires_at") or 0.0) + BOOT_READY_HARD_DEADLINE_S
        ):
            final, delivery_receipt = await self._paste_unpasted_adopted_brief(
                host, name, brief, provider, tmux, receipt=delivery_receipt or {}, resume=resume,
            )
            if final is not None:
                return final
            # Fall through: the one paste is proved exactly like any post-paste
            # adoption (post-watermark USER event, else the transcript needle).
        needle = tmux_transport.receipt_needle(brief)
        deadline = time.monotonic() + ADOPTION_BOOT_DEADLINE_S
        transcript_host = host if host != self.sessions.local_host else None
        # Classify from the receipt that enters the loop, after any recovery paste.
        saved_watermark = self._saved_prepaste_watermark(delivery_receipt)
        proof_capable = self._adoption_receipt_watermark(stream_id, delivery_receipt) is not None
        # Affirmative transcript evidence from a window pass that crossed expiry.
        crossed: str | None = None
        crossed_error: Exception | None = None
        while True:
            # Each pass observes in a fixed order, then decides once from what
            # it saw. Only a proven early lookup or a crossing leaves early.
            now = time.monotonic()
            expiry_pass = proof_capable and now >= deadline
            if proof_capable and not expiry_pass and deadline - now >= ADOPTION_MIN_EVENT_LOOKUP_S:
                # The fast positive path, for a proof-capable receipt only:
                # any other answer is discarded.
                early = await self._adoption_event_proof(
                    stream_id, brief, delivery_receipt,
                    timeout_s=min(REMOTE_EVENT_LOOKUP_BOUND_S, deadline - now),
                )
                if early is not None and early.proven:
                    return self._ADOPTION_DELIVERED_EVENT
            transcript_error: Exception | None = None
            try:
                if expiry_pass:
                    # One real observation with its own allowance from invocation.
                    status = await self._bounded_adoption_transcript_status(
                        name, needle, host=transcript_host, tmux=tmux,
                        allowance_s=ADOPTION_EXPIRY_TRANSCRIPT_OBSERVATION_S,
                    )
                else:
                    # The provider probe is advisory and runs through expiry.
                    status = await self._bounded_adoption_transcript_status(
                        name, needle, host=transcript_host, tmux=tmux, deadline=deadline,
                    )
                transcript = status if status in {"found", "absent"} else "none"
            except Exception as exc:  # noqa: BLE001 - decided below, after the Store gate
                transcript_error, transcript = exc, "error"
            if expiry_pass and crossed is not None:
                # The crossed observation still counts: found wins, then the
                # first captured error.
                if transcript != "found" and crossed == "found":
                    transcript = "found"
                elif transcript != "found" and crossed == "error":
                    transcript, transcript_error = "error", crossed_error
            expired_before_pane = time.monotonic() >= deadline
            pane = await self._adoption_pane_state(name, tmux)
            sample: EventProof | None = None
            if not proof_capable:
                decision = self._decide_transcript_only_adoption(
                    transcript, pane, saved_watermark, expired_before_pane, time.monotonic() >= deadline,
                )
            else:
                # The terminal gate: one sample with its own full grant, after
                # this pass's transcript and pane observations. A window pass
                # takes it only while its clock read is before the deadline.
                if expiry_pass or time.monotonic() < deadline:
                    sample = await self._adoption_event_proof(
                        stream_id, brief, delivery_receipt, timeout_s=ADOPTION_MIN_EVENT_LOOKUP_S,
                    )
                store = ("proven" if sample is not None and sample.proven
                         else "pending" if sample is not None and sample.state == "pending"
                         else "unavailable")
                if not expiry_pass and store != "proven" and time.monotonic() >= deadline:
                    # This pass crossed expiry, before or during its sample:
                    # decide nothing from it. The expiry pass observes again;
                    # only this pass's transcript evidence is carried over.
                    if transcript in {"found", "error"}:
                        crossed, crossed_error = transcript, transcript_error
                    continue
                decision = self._decide_adoption(transcript, pane, store, saved_watermark, expiry_pass)
            if decision == "CONTINUE":
                await asyncio.sleep(min(tmux_transport.POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                continue
            if decision == "RAISE" and transcript_error is not None:
                raise transcript_error
            if decision == "F_NEVER":
                log.warning("adoption: %s never created a provider transcript; agent_never_started", name)
            if decision == "I_STORE":
                return (
                    "indeterminate",
                    "live_pane_unproven",
                    f"{(sample.reason if sample is not None else '') or 'event_store_unreachable'}: "
                    "adoption reconciliation deferred",
                )
            return self._ADOPTION_RESULTS[decision]

    @staticmethod
    def _brief_never_pasted(receipt: dict[str, Any] | None) -> bool:
        """True only when the intent proves no paste was ever attempted.

        `_spawn_fenced` persists the pre-paste proof watermark into the intent
        before every provider paste, so a pasted-transport intent without one
        is a spawn interrupted before delivery (restart stage S2)."""
        return (
            isinstance(receipt, dict)
            and str(receipt.get("transport") or "") in {"staged", "direct"}
            and "proof_watermark_state" not in receipt
            and str(receipt.get("state") or "") not in {"delivered", "indeterminate"}
        )

    async def _paste_unpasted_adopted_brief(
        self, host: str, name: str, brief: str, provider: str, tmux: tmux_transport.Tmux,
        *, receipt: dict[str, Any], resume: dict[str, Any],
    ) -> tuple[tuple[str, str, str] | None, dict[str, Any]]:
        """Make the interrupted spawn's one paste on its adopted pane.

        Returns `(final, receipt)`: a final settle tuple when no paste is made,
        else `None` and the re-fenced receipt for the post-paste proof. The
        intent is re-fenced with the pre-paste watermark first, so a crash after
        this point is the post-paste case adoption proves and never re-pastes."""
        stream_id = f"{host}:{name}"
        ready = await self._await_provider_ready(
            name, provider, tmux, absolute_deadline=time.monotonic() + ADOPTION_BOOT_DEADLINE_S,
        )
        if not ready.ready:
            if not await tmux.has_session(name):
                return ("failed", "pane_died_during_boot", "adopted pane died before its brief was delivered"), receipt
            return (
                "indeterminate", "provider_booting",
                "adopted_unpasted_brief: provider not ready yet; a later reconcile delivers it",
            ), receipt
        watermark = await self._watermark_before_action(stream_id)
        receipt = {
            **receipt,
            "proof_watermark": watermark.daemon_seq,
            "proof_watermark_state": watermark.state,
            **({"proof_watermark_reason": watermark.reason} if watermark.reason else {}),
            "resumed_after_restart": True,
        }
        intent = {**dict(resume.get("intent") or {}), "delivery_receipt": receipt}
        if not await self.store.record_spawn_intent(
            host, name, intent, request_id=str(resume.get("request_id") or ""),
            nonce=str(resume.get("nonce") or ""),
        ):
            return ("indeterminate", "live_pane_unproven", "spawn_fence_lost before resumed delivery"), receipt
        input_runtime=getattr(self,"account_runtime",None)
        async with (input_runtime.input_guard(await self.store.fetch_session(host,name) or {},phase="admitted_spawn")
                    if input_runtime is not None else nullcontext()):
            await tmux.paste(name, brief)
        log.info("adoption pasted the never-delivered brief once for %s", stream_id)
        return None, receipt

    async def _transcript_status(
        self, name: str, needle: str, *, host: str | None = None,
        tmux: tmux_transport.Tmux | None = None, absolute_deadline: float | None = None,
        inconclusive_raises: bool = False,
    ) -> str:
        """Where the brief stands in the provider's durable session log:

          found         -> `needle` is in a `.jsonl` an agent process holds open
                           (submitted, durable — never scrolls off / repaints)
          absent        -> a transcript IS located but `needle` is not in it
                           (proof the brief was never submitted)
          no_transcript -> no provider `.jsonl` is located (CLI still booting, or
                           a non-agent pane)

        pane pid -> process tree (the agent CLI descends from the pane shell) ->
        the open `.jsonl` (lsof) -> a worker-thread tail read. Every step degrades
        to `no_transcript` rather than raising (QA #16 ruling). With
        `inconclusive_raises` (the adoption expiry observation only), a ps or
        lsof enumeration that did not provably run (`_enumeration_ran`) before
        `absolute_deadline` raises TranscriptInconclusive instead."""
        if not needle:
            return "no_transcript"
        target_tmux = tmux or self.tmux
        pane_pid = await target_tmux.pane_pid(name)
        if not pane_pid:
            return "no_transcript"
        if host and host != self.sessions.local_host:
            return await self._remote_transcript_status(
                host, pane_pid, needle, absolute_deadline=absolute_deadline,
                inconclusive_raises=inconclusive_raises,
            )
        if inconclusive_raises:
            try:
                pids = await process_tree(pane_pid, strict=True)
            except ProcessTableUnavailable as exc:
                raise TranscriptInconclusive("ps could not enumerate the pane's process tree") from exc
            paths = await self._open_transcripts(pids, strict=True)
        else:
            paths = await self._open_transcripts(await process_tree(pane_pid))
        if not paths:
            return "no_transcript"
        loop = asyncio.get_running_loop()
        found = await loop.run_in_executor(None, tmux_transport._search_transcripts, paths, needle)
        return "found" if found else "absent"

    async def _remote_transcript_status(
        self, host: str, pane_pid: str, needle: str, *,
        absolute_deadline: float | None = None, inconclusive_raises: bool = False,
    ) -> str:
        """Read remote provider transcript evidence through the Hosts seam."""
        if self.hosts is None:
            return "no_transcript"

        def not_enumerated(step: str) -> str:
            if inconclusive_raises:
                raise TranscriptInconclusive(f"remote {step} did not enumerate to completion")
            return "no_transcript"

        async def run_bounded(*args: str) -> tuple[int, str, str] | None:
            remaining = (
                absolute_deadline - time.monotonic()
                if absolute_deadline is not None else REMOTE_EVENT_LOOKUP_BOUND_S
            )
            if remaining <= 0:
                return None
            timeout = min(REMOTE_EVENT_LOOKUP_BOUND_S, remaining)
            checked = {"checked": True} if inconclusive_raises else {}
            try:
                result = await asyncio.wait_for(
                    self.hosts.run_command(host, *args, timeout=timeout, **checked),
                    timeout=timeout,
                )
            except Exception:  # noqa: BLE001 - remote evidence is fail-closed
                return None
            # (rc, output) folds stderr away; checked runs add it.
            return (result[0], result[1], result[2] if len(result) > 2 else "")

        result = await run_bounded("ps", "-eo", "pid=,ppid=")
        if result is None or result[0] != 0:
            return not_enumerated("ps")
        _rc, ps_out, _err = result
        children: dict[str, list[str]] = {}
        for line in ps_out.splitlines():
            fields = line.split()
            if len(fields) >= 2:
                children.setdefault(fields[1], []).append(fields[0])
        pids: list[str] = []
        pending = [str(pane_pid)]
        while pending:
            pid = pending.pop()
            if pid in pids:
                continue
            pids.append(pid)
            pending.extend(children.get(pid, []))
        result = await run_bounded("lsof", "-nP", "-p", ",".join(pids), "-Fn")
        if result is None or (inconclusive_raises and not _enumeration_ran("lsof", result[0], result[2])):
            return not_enumerated("lsof")
        _lsof_rc, lsof_out, _err = result
        paths = sorted({
            line[1:] for line in lsof_out.splitlines()
            if line.startswith("n") and line[1:].endswith(".jsonl")
            and any(frag in line for frag in tmux_transport.TRANSCRIPT_DIRS)
        })
        if not paths:
            return "no_transcript"
        result = await run_bounded("tail", "-c", str(tmux_transport.MAX_TRANSCRIPT_BYTES), *paths)
        if result is None:
            return "no_transcript"
        tail_rc, tail_out, _err = result
        if tail_rc != 0 and not tail_out:
            return "no_transcript"
        return "found" if needle in tmux_transport.collapse_ws(tail_out) else "absent"

    @staticmethod
    async def _open_transcripts(pids: list[str], *, strict: bool = False) -> list[str]:
        """The provider `.jsonl` logs those pids hold open, per lsof. `-Fn`
        prints one `n<path>` field per open file; keep the transcript ones.
        lsof exits non-zero when some pid has no files — parse stdout anyway.
        With `strict`, an lsof that did not provably run (`_enumeration_ran`)
        raises TranscriptInconclusive instead."""
        if not pids:
            return []
        argv = ("lsof", "-nP", "-p", ",".join(pids), "-Fn")
        if not strict:
            _rc, out = await tmux_transport._exec(*argv)
        else:
            try:
                rc, out, err = await tmux_transport._exec_checked(*argv)
            except (OSError, TimeoutError) as exc:
                raise TranscriptInconclusive(f"lsof could not run: {type(exc).__name__}") from exc
            if not _enumeration_ran("lsof", rc, err):
                raise TranscriptInconclusive(f"lsof exited {rc} without enumerating")
        paths = {
            line[1:] for line in out.splitlines()
            if line.startswith("n") and line[1:].endswith(".jsonl")
            and any(frag in line for frag in tmux_transport.TRANSCRIPT_DIRS)
        }
        return sorted(paths)

    # -- await_spawn (answers from the durable store, never from transport) --

    async def set_spawn_freeze(
        self, host: str, *, reason: str = "", ttl_s: float = 900.0
    ) -> dict[str, Any]:
        """Freeze admission on `host` for `ttl_s` seconds (deploy window). New
        spawns are refused with `spawn_frozen` until cleared or expiry."""
        runtime=getattr(self,"account_runtime",None)
        if runtime is not None:
            from provider_cli_maintenance import legacy
            return await legacy(runtime,host,reason=reason,ttl=float(ttl_s))
        held_until = time.time() + float(ttl_s)
        await self.store.set_spawn_admission_hold(host, held_until=held_until, reason=reason)
        return {
            "type": "spawn_freeze.ok", "ok": True, "host": host,
            "held_until": held_until, "reason": reason or None,
        }

    async def clear_spawn_freeze(self, host: str) -> dict[str, Any]:
        runtime=getattr(self,"account_runtime",None)
        if runtime is not None:
            from provider_cli_maintenance import legacy
            return await legacy(runtime,host,clear=True)
        await self.store.clear_spawn_admission_hold(host)
        return {"type": "spawn_freeze.ok", "ok": True, "host": host, "held_until": None, "reason": None}

    async def _resolve_spawn_target(self, host: str, target: str) -> dict[str, Any]:
        """Resolve a cancel/status target (an idempotency_key OR a request_id)
        to candidate session names, live reservations, and outcome rows."""
        target = str(target or "").strip()
        names: list[str] = []
        if target:
            names = list(await self.store.admitted_session_names_for_key(host, target))
        reservations = [
            r for r in await self.store.reservations(include_expired=True)
            if str(r.get("host")) == host
            and (r.get("idempotency_key") == target or r.get("request_id") == target)
        ]
        for r in reservations:
            if r["session_name"] not in names:
                names.append(r["session_name"])
        # `tombstones` are the REQUEST/KEY-scoped cancellation records for THIS
        # target (QA cycle-3 astra-[1]); `outcomes` also folds in name-keyed rows
        # which, after a name is REUSED by a different request, may belong to a
        # DIFFERENT request. Cancellation decisions must use `tombstones`, never
        # a stray name-keyed outcome, so a reused-name new request is cancelled
        # via its own CAS instead of short-circuiting on the prior request's row.
        tombstones = await self.store.spawn_cancellations(host, target)
        outcomes = list(tombstones)
        seen = {str(oc["session_name"]) for oc in outcomes}
        for name in sorted(seen):
            if name not in names:
                names.append(name)
        for name in names:
            if name in seen:
                continue
            oc = await self.store.get_spawn_outcome(host, name)
            if oc is not None:
                outcomes.append(oc)
                seen.add(name)
        # Host-scope the request-id lookup (QA cycle-3 astra-[2]): a request id is
        # only per-host unique, so never import another host's row sharing the id.
        by_rid = await self.store.get_spawn_outcome_by_request_id(target, host=host)
        if by_rid is not None and str(by_rid.get("session_name")) not in seen:
            outcomes.append(by_rid)
            if by_rid.get("session_name") not in names:
                names.append(str(by_rid.get("session_name")))
        return {
            "names": names, "reservations": reservations,
            "outcomes": outcomes, "tombstones": tombstones,
        }

    async def spawn_cancel(self, msg: dict[str, Any], local_host: str) -> dict[str, Any]:
        """Cancel a request before pane bind; retain intent until cleanup is confirmed.

        The store transaction arbitrates cancellation against both normal and
        reconciler binding. A bound seat returns cancel_after_bind with its id."""
        host = str(msg.get("host") or local_host).strip()
        target = str(
            msg.get("target") or msg.get("idempotency_key") or msg.get("request_id") or ""
        ).strip()
        if not target:
            raise VerbError("bad_request", "spawn cancel requires a key or request_id target")
        resolved = await self._resolve_spawn_target(host, target)
        # Idempotent re-cancel: only THIS request/key's own tombstone short-circuits
        # (QA cycle-3 astra-[1]); a name-keyed outcome from a different request that
        # reused the name must NOT report success without cancelling the live request.
        for oc in resolved["tombstones"]:
            if str(oc.get("state")) == "cancelled":
                return {
                    "type": "spawn_cancel.ok", "ok": True, "state": "cancelled",
                    "stream_id": f"{host}:{oc.get('session_name')}",
                }
        for name in resolved["names"]:
            session = await self.store.fetch_session(host, name)
            if (session is not None and str(session.get("status")) == "open"
                    and not any(r["session_name"] == name for r in resolved["reservations"])):
                return {
                    "type": "spawn_cancel.error", "ok": False,
                    "error_code": "cancel_after_bind", "stream_id": f"{host}:{name}",
                    "error": f"spawn already bound to {host}:{name}; close it instead",
                }
        if resolved["reservations"]:
            res = resolved["reservations"][0]
            name = res["session_name"]
            # Bind and cancel share one store transaction boundary. A winning
            # cancel leaves the intent as a cleanup handle, never an adoption permit.
            result = await self.store.cancel_reservation_fenced(
                host, name, str(res.get("request_id") or "")
            )
            if result["status"] == "cancelled":
                return {
                    "type": "spawn_cancel.ok", "ok": True, "state": "cancelled",
                    "stream_id": f"{host}:{name}",
                }
            if result["status"] == "already_bound":
                return {
                    "type": "spawn_cancel.error", "ok": False,
                    "error_code": "cancel_after_bind", "stream_id": f"{host}:{name}",
                    "error": f"spawn already bound to {host}:{name}; close it instead",
                }
            # no_reservation: it was released/bound between resolve and CAS; fall
            # through to the outcome-based resolution below.
        for oc in resolved["tombstones"]:
            if str(oc.get("state")) == "cancelled":
                return {
                    "type": "spawn_cancel.ok", "ok": True, "state": "cancelled",
                    "stream_id": f"{host}:{oc.get('session_name')}",
                }
        if resolved["outcomes"]:
            oc = resolved["outcomes"][0]
            return {
                "type": "spawn_cancel.error", "ok": False, "error_code": "cancel_after_bind",
                "stream_id": f"{host}:{oc.get('session_name')}",
                "error": f"spawn already terminal ({oc.get('state')}); nothing to cancel",
            }
        return {
            "type": "spawn_cancel.error", "ok": False, "error_code": "not_found",
            "error": f"no pending or bound spawn for target on {host}",
        }

    @staticmethod
    def _public_outcome_failure(outcome):
        """Expose bounded QA explanations; other failures expose their safe code.

        QA messages originate in the fixed validation vocabulary. Arbitrary
        transport exceptions can contain commands or credentials, so do not
        newly expose that prose through the status projection.
        """
        reason = str(outcome.get("reason") or "")
        candidate = reason.split(":", 1)[0].strip()
        failed = outcome.get("state") == "failed"
        code = candidate if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", candidate) else ("spawn_failed" if failed else None)
        safe = " ".join(reason.split())[:1024] if code and code.startswith("qa_") else code
        return {"reason": safe, "error_code": code if failed else None}

    async def spawn_status(self, msg: dict[str, Any], local_host: str) -> dict[str, Any]:
        """List the outcome/reservation rows for an idempotency key or request
        id so a caller can find the seat before retrying, plus any active hold."""
        host = str(msg.get("host") or local_host).strip()
        target = str(
            msg.get("target") or msg.get("idempotency_key") or msg.get("request_id") or ""
        ).strip()
        resolved = await self._resolve_spawn_target(host, target)
        outcomes = [
            {
                "stream_id": f"{host}:{oc.get('session_name')}" if oc.get("session_name") else None,
                "state": oc.get("state"),
                "request_id": oc.get("request_id"),
                "idempotency_key": oc.get("idempotency_key"),
                "request_payload_hash": oc.get("request_payload_hash"),
                "updated_at": oc.get("updated_at"),
                **self._public_outcome_failure(oc),
                **({"model_routing": oc["delivery_receipt"]["model_routing"]}
                   if isinstance(oc.get("delivery_receipt"), dict) and "model_routing" in oc["delivery_receipt"] else {}),
                **self._unknown_prompt_fields(oc.get("delivery_receipt")),
                **({"handoff": oc["delivery_receipt"]["handoff"]}
                   if isinstance(oc.get("delivery_receipt"), dict) and "handoff" in oc["delivery_receipt"] else {}),
            }
            for oc in resolved["outcomes"]
        ]
        reservations = [
            {
                "stream_id": f"{host}:{r.get('session_name')}",
                "request_id": r.get("request_id"),
                "idempotency_key": r.get("idempotency_key"),
                "expires_at": r.get("expires_at"),
                **({"cleanup": spawn_creation.cleanup_status(r.get("payload"))}
                   if host != self.sessions.local_host and any(
                       oc.get("state") == "cancelled" and oc.get("request_id") == r.get("request_id")
                       for oc in resolved["tombstones"]
                   ) else {}),
            }
            for r in resolved["reservations"]
        ]
        hold = await self.store.get_spawn_admission_hold(host)
        return {
            "type": "spawn_status.ok", "ok": True,
            "found": bool(outcomes or reservations),
            "outcomes": outcomes,
            "reservations": reservations,
            "hold": (
                {"reason": hold.get("reason"), "held_until": hold.get("held_until"),
                 **({"provider": hold["provider"]} if hold.get("provider") else {})}
                if hold else None
            ),
        }

    async def await_spawn(self, msg: dict[str, Any]) -> dict[str, Any]:
        request_id = str(msg.get("spawn_request_id") or "").strip()
        stream_id = str(msg.get("stream_id") or msg.get("to_stream_id") or "").strip()
        if stream_id or msg.get("host") or msg.get("session_name"):
            host, name = await self.sessions.resolve(msg)
            stream_id = f"{host}:{name}"
            outcome = await self.store.get_spawn_outcome(host, name)
        elif request_id:
            # The request id is the only identity retained by a caller whose
            # spawn reply was lost. Resolve terminal state directly from the
            # outcome row; requiring a stream id here defeats this command's
            # purpose and was the live `bad_request` failure.
            outcome = await self.store.get_spawn_outcome_by_request_id(request_id)
            if outcome is None:
                return {
                    "type": "await_spawn.ok",
                    "ok": True,
                    "state": "starting",
                    "stream_id": None,
                    "spawn_request_id": request_id,
                }
            host = str(outcome.get("host") or "")
            name = str(outcome.get("session_name") or "")
            stream_id = f"{host}:{name}" if host and name else ""
        else:
            # Preserve the established structured bad_request for callers that
            # supplied neither a stream target nor a spawn request identity.
            host, name = await self.sessions.resolve(msg)
            stream_id = f"{host}:{name}"
            outcome = await self.store.get_spawn_outcome(host, name)
        if outcome is None:
            return {"type": "await_spawn.ok", "ok": True, "state": "starting", "stream_id": stream_id}
        state = str(outcome["state"])
        if state == "delivered":
            state = "ready"
        elif state in {"admitted", "indeterminate"}:
            state = "starting"
        base = {
            "stream_id": stream_id,
            "session": self.sessions.get(stream_id) or await self.store.fetch_session(host, name),
            "state": state,
            # How delivery was established: `confirmed` / `not_requested` on a
            # fresh spawn; `transcript` / `resubmitted` when a live pane was
            # adopted after a restart; `agent_never_started` on a failed adoption
            # whose provider never came up (QA #16 FINAL / determinism item (a)).
            "delivery_evidence": outcome.get("delivery_evidence"),
        }
        if isinstance(outcome.get("delivery_receipt"), dict):
            base["initial_prompt_delivery"] = outcome["delivery_receipt"]
            if "model_routing" in outcome["delivery_receipt"]:
                base["model_routing"] = outcome["delivery_receipt"]["model_routing"]
            if "handoff" in outcome["delivery_receipt"]:
                base["handoff"] = outcome["delivery_receipt"]["handoff"]
        queue_handle = (
            outcome["delivery_receipt"].get("queue_handle")
            if isinstance(outcome.get("delivery_receipt"), dict) else None
        )
        if outcome["state"] in {"queued", "admitted"}:
            return {
                "type": "await_spawn.ok",
                "ok": True,
                **base,
                "queue_handle": queue_handle,
            }
        if outcome["state"] == "delivered":
            return {"type": "await_spawn.ok", "ok": True, **base}
        if (
            outcome.get("reason") == CODEX_RESET_BLOCKED
            or outcome.get("delivery_evidence") == CODEX_RESET_BLOCKED
        ):
            return {
                "type": "await_spawn.error",
                "ok": False,
                "error_code": CODEX_RESET_BLOCKED,
                "error": "Codex TUI reset offer requires a verified operator action",
                "retryable": False,
                "nonretryable": True,
                "pane_preserved": True,
                "readiness_reason": CODEX_RESET_BLOCKED,
                **base,
            }
        if outcome["state"] == "indeterminate":
            spawn_request_id = str(outcome.get("request_id") or request_id).strip()
            return {
                "type": "await_spawn.ok",
                "ok": True,
                **base,
                "pending_reconcile": True,
                "action_status": "committed",
                "confirmation_status": "pending",
                **({} if self._unknown_prompt_fields(outcome.get("delivery_receipt")) else {"action_committed": True}),
                "confirmation_pending": True,
                "do_not_respawn": True,
                "reconcile": "await_spawn",
                "reconcile_command": (
                    f"agent-orch await-spawn --request-id {spawn_request_id} --timeout 30"
                    if spawn_request_id else
                    f"agent-orch await-spawn --stream-id {stream_id} --timeout 30"
                ),
                "retry_guidance": (
                    "Action is committed; confirmation is pending. DO NOT RESPAWN; "
                    "reconcile through await_spawn."
                ),
                **self._unknown_prompt_fields(outcome.get("delivery_receipt")),
            }
        error_code = str(outcome.get("reason") or "").split(":", 1)[0]
        if error_code not in {"spawn_queue_timeout", "spawn_queue_evicted", *NEEDS_PERSON}:
            error_code = "spawn_failed"
        return {"type": "await_spawn.error", "ok": False, "error_code": error_code,
                "error": outcome.get("reason") or "spawn failed", **base}
