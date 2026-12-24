"""event_push.py — the `event.push` verb: per-host satellite ingest sink.

A stateless per-host satellite agent (`satellite.py`) tails that host's local
provider transcripts and pushes normalized wire events here over one outbound
WebSocket. This verb is the coordinator-side ingest sink that replaces both v1's
per-session SSH tail pipes (the remote-tail wedge) and v2's never-built "remote
host runs its own daemon" deferral, so linux-workstation/workstation session chat reaches
`session_event_tail` (and therefore mobile) with the same exactly-once
guarantee as local ingest.

REUSES THE LOCAL-INGEST FLOOR (nothing new about dedupe):
  - `store.append_session_event`'s INSERT OR IGNORE is the single writer, keyed
    on `event_key` (content hash) AND the durable `identity` unique index.
  - `chat.event` is broadcast ONLY on a real insert, so a satellite replay
    (restart rescans from offset 0) never re-broadcasts. This is the exact
    accept-order lifted in `ingest.py` — the satellite is just a remote source
    feeding the same store.
  - Identity is recomputed HERE from the payload via `ingest._identity_key`, not
    trusted from the wire, so dedupe is version-independent of the satellite.

VERSION GATE + DEPLOY-OWNED PIN: every push carries the satellite's git SHA +
wire schema version. The deploy procedure stages a full SHA in the durable
`event_push.target_sha` key. There is no implicit daemon-HEAD default: an exact
match ingests, while any unequal SHA is told to update to the target. coordinator only
names a SHA; code only ever comes from git origin (the satellite never runs
coordinator-supplied code).

AUTH: a bearer push-secret, loaded in process (`push_keys.py`) from the SSM
parameter or owner-only file that kv `event_push.key_refs` names (references
only, never values), verified constant-time BEFORE any insert/broadcast — the
same authenticate-before-side-effect ordering as the fleet stream_token verbs
(`ledger.ingest`), adapted for a host-level, multi-session agent that is not
itself a registered session. Fail-closed: with no secret configured coordinator refuses
every push (`event_push_unconfigured`) rather than accept unauthenticated bytes.
While kv `event_push.hold` exists (the key switch), every push is refused
(`event_push_held`) before any key load or side effect.

LOOP RULE / kill switch: `--disable-event-push-ingest` (main.py) makes this verb
return `event.push.error` `ingest_disabled`; the satellite backs off and keeps
its offsets so nothing is lost while ingest is off.
"""
from __future__ import annotations

import chat_recovery

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

from usage_admission import iso_ms
from store_usage import is_store_contention

from ingest import (_identity_key, broadcast_assistant_mirror, codex_source_pane_pid, mirror_fates_for,
                    report_broadcast_failure, validate_event_payload)
from machine_stats import WIRE_VERSION as STATS_WIRE_VERSION, validate_machine_stats
from message_envelopes import annotate_message_envelope
from store import (ENTRY_DROPPED, EVENT_PUSH_HOLD_KEY, EVENT_PUSH_KEY_REFS_KEY,
                   EVENT_PUSH_LITERAL_HOST_PREFIX, EVENT_PUSH_LITERAL_SECRET_KEY)
from tell_proof import is_native_input_event

log = logging.getLogger("chat_streamd_v2.event_push")

#: Wire schema version of the normalized payloads the satellite sends. Bumped
#: only when the on-the-wire event shape changes incompatibly; the ack echoes
#: the server's supported version so a too-old/too-new satellite is visible.
#: 2 adds held unfenced usage spans, loss records and clock samples
#: (docs/usage_accounting.md § Unfenced spans); a v1 frame is admitted exactly
#: as before.
WIRE_VERSION = 2

#: Hard cap on events accepted in a single push, so one oversized batch cannot
#: monopolize the store thread (loop rule 2, sink side). The satellite's per-pass
#: cap keeps it well under this; a batch over the cap is rejected, not truncated.
MAX_BATCH = 2000

_FULL_GIT_SHA = re.compile(r"[0-9a-fA-F]{40}\Z")
#: After a key fails to load, wait this long before asking its store again.
KEY_RETRY_S = 30.0
#: How long a checked reference row (and the absence of retired sources) is reused.
KEY_STATE_TTL_S = 5.0


_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_USAGE_REQUIRED_FIELDS = frozenset({
    "stream_id", "provider", "session_generation", "source_pane_pid",
    "native_session_id", "source_file_identity_digest", "records",
})
_USAGE_FORBIDDEN_KEYS = frozenset({
    "collection_host", "prompt", "path", "file_path", "source_path",
    "credential", "credentials", "secret", "token",
})

Broadcast = Callable[[dict[str, Any]], Awaitable[None]]


def _ignore(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _ignore_async(*_args: Any, **_kwargs: Any) -> None:
    return None


@dataclass
class EventPushHooks:
    """Facts the sink just established; `main.attach_event_push_reactions` attaches
    the reactions. Each runs at its stage with the sink's await and handling."""
    on_activity_admitted: Callable[..., None] = _ignore  # (stream_id, *, generation, now_ms)
    on_event_appended: Callable[[dict[str, Any]], Awaitable[None]] = _ignore_async
    on_batch_broadcast: Callable[[list[str]], Awaitable[None]] = _ignore_async  # lifecycle-proven stream ids
    on_pin_verdict: Callable[[str | None, str | None, bool], Awaitable[None]] = _ignore_async
    on_child_usage: Callable[[dict, str], Any] = _ignore


class EventPush:
    """The `event.push` ingest sink.

    Its durable inputs are the pin and secret read from kv.
    """

    def __init__(
        self,
        store: Any,
        broadcast: Broadcast,
        alerts: Any,
        *,
        recent_limit: int,
        enabled: bool = True,
        routing_integrity: Any = None,
        presence: Any = None,
        sessions: Any = None,
        inventory_emitter: Any = None,
        daemon_sha: str = "",
        host_stats_handler: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        host_secrets: Mapping[str, str] | None = None,
        provenance: Any = None,
        keys: Any = None,
    ) -> None:
        self.store = store
        self.broadcast = broadcast
        self.alerts = alerts
        self.recent_limit = recent_limit
        self.enabled = enabled
        self.routing_integrity = routing_integrity
        self.presence = presence
        self.sessions = sessions
        self.inventory_emitter = inventory_emitter
        self.daemon_sha = daemon_sha.strip()
        self.host_stats_handler = host_stats_handler
        #: In-process injection for tests and embedders; production names keys in kv.
        self.host_secrets = {
            str(host): str(secret) for host, secret in (host_secrets or {}).items()
            if str(host) and str(secret)
        }
        #: The key loader, wired by main (`push_keys`); without it every push is refused.
        self.keys = keys
        self._key_state: tuple[float, dict[str, Any] | None] | None = None
        self._key_refs_row: str | None = None
        self._resolved_keys: dict[str, str] = {}
        self._key_failures: dict[str, float] = {}
        self._key_problem_logged: str | None = None
        self._key_held = False
        self._key_row_seen: str | None = None
        self._key_reported: tuple[Any, ...] | None = None
        #: The last key-state line's facts (names and booleans only).
        self.key_report: dict[str, Any] = {}
        #: `usage_provenance.ProvenanceSink`; metadata only, never token admission.
        self.provenance = provenance
        self.hooks = EventPushHooks()
        # A rejected tail cannot offer an event proving that its row opened
        # again.  Keep its observed lifecycle only until that transition, then
        # return the stream in an ack for the satellite to unfreeze.  This is
        # also the log-dedup state, so recovery deliberately re-arms a later
        # independent drop instead of suppressing it for the daemon lifetime.
        self._dropped_admissions: dict[tuple[str, str], tuple[str, str]] = {}
        #: Loss-record ordering (AC10 Target State 2a precondition). The server
        #: serves each WS request in its own task, so after a satellite ack
        #: timeout a later frame can reach the store before an earlier one.
        #: Loss upserts run under one per-host lock and only for a request id
        #: above the highest already applied for that satellite process; a
        #: stale frame's losses are neither stored nor acked (the satellite
        #: keeps and re-sends them).
        self._loss_locks: dict[str, asyncio.Lock] = {}
        self._loss_high_water: dict[tuple[str, int, str], int] = {}

    def wire_handlers(self) -> dict[str, Callable[[dict], Awaitable[dict]]]:
        return {"event.push": self.handle_push, "host.stats": self.handle_host_stats}

    async def handle_host_stats(self, msg: dict) -> dict:
        """Authenticate one satellite sample, then hand it to the daemon owner."""
        rid = msg.get("request_id")

        def err(code: str, *, version: dict | None = None) -> dict:
            reply = {"type": "host.stats.error", "request_id": rid, "error": code}
            if version is not None:
                reply["version"] = version
            return reply

        if not self.enabled:
            return err("ingest_disabled")
        if await self._held():
            return err("event_push_held")
        secret = await self._secret()
        if not secret:
            return err("event_push_unconfigured")
        if not hmac.compare_digest(str(msg.get("push_secret") or ""), secret):
            return err("unauthorized")
        host = str(msg.get("host") or "")
        if not host:
            return err("bad_stats")
        if msg.get("wire_version") != STATS_WIRE_VERSION:
            return err("unsupported_version")
        version = await self._version_verdict(host, str(msg.get("satellite_sha") or ""))
        if version["status"] != "ok":
            return err("satellite_version_mismatch", version=version)
        stats = validate_machine_stats(msg.get("stats"), host)
        if stats is None:
            return err("bad_stats")
        if self.host_stats_handler is None:
            return err("host_stats_unconfigured")
        await self.host_stats_handler(host, stats)
        reply = {
            "type": "host.stats.ok",
            "request_id": rid,
            "version": version,
            "wire_version": STATS_WIRE_VERSION,
            # Additive clock evidence for the wire-v2 timestamp classifier.
            "server_now": iso_ms(time.time()),
        }
        try:
            fences = await self._usage_fences(host)
        except Exception as exc:  # noqa: BLE001 - stats remains available if usage projection fails
            log.warning("usage fence projection failed host=%s: %s", host, exc)
            fences = None
        if fences is not None:
            # Always sent, including `[]`, so a satellite drops the fence of a
            # row that closed (an omitted list leaves its last fences in place).
            reply["usage_fences"] = fences
        return reply

    # -- config -------------------------------------------------------------

    async def _secret(self) -> str | None:
        refs = await self._key_refs()
        return None if refs is None else await self._resolve_key(refs["secret"], "bearer")

    async def _host_secret(self, host: str) -> str | None:
        """Resolve the per-host proof secret without accepting a caller secret."""
        value = self.host_secrets.get(host)
        if value:
            return value
        refs = await self._key_refs()
        ref = None if refs is None else refs["host_secret"].get(host)
        return None if ref is None else await self._resolve_key(ref, f"host proof ({host})")

    async def _key_refs(self) -> dict[str, Any] | None:
        """The current reference row, or None (admission refused) with one clear log line.

        Retired sources are refused, never used: a value variable in this process's
        environment or a literal kv row. The message names the source, never a value.
        """
        now = time.monotonic()
        if self._key_state is not None and now - self._key_state[0] < KEY_STATE_TTL_S:
            return self._key_state[1]
        refs = await self._check_key_state()
        self._key_state = (now, refs)
        fingerprint = (self._key_row_seen, self._key_held, refs is not None)
        if fingerprint != self._key_reported:
            self._key_reported = fingerprint
            await self._report_key_state(refs)
        return refs

    async def _held(self) -> bool:
        """Read on every push, never from the key-state cache: a hold set now refuses the next push."""
        held = await self.store.get(EVENT_PUSH_HOLD_KEY) is not None
        if held != self._key_held:
            self._key_state = None  # report the change through the key-state line
        await self._key_refs()
        return held

    async def report_key_state(self) -> dict[str, Any]:
        """Check now (start, or on demand) and log the key-state line; see `_report_key_state`."""
        self._key_state = None
        self._key_reported = None
        await self._key_refs()
        return self.key_report

    async def _report_key_state(self, refs: dict[str, Any] | None) -> None:
        """One log line, names and booleans only, whenever the row, hold or validity changes:
        each referenced key loaded or unreadable here, through the admission path. The key
        switch's `open` reads it as this daemon's own proof before it lifts the hold."""
        status: dict[str, str] = {"bearer": "unconfigured"}
        if refs is not None:
            status["bearer"] = "loaded" if await self._resolve_key(refs["secret"], "bearer") else "unreadable"
            for host, ref in sorted(refs["host_secret"].items()):
                loaded = await self._resolve_key(ref, f"host proof ({host})")
                status[f"host.{host}"] = "loaded" if loaded else "unreadable"
        digest = self.keys.refs_digest(self._key_row_seen) if self.keys is not None else "none"
        ok = refs is not None and all(v == "loaded" for v in status.values())
        self.key_report = {"pid": os.getpid(), "refs": digest, "held": self._key_held, **status}
        (log.info if ok else log.error)(
            "event.push keys: pid=%d refs=%s held=%s %s", os.getpid(), digest,
            "yes" if self._key_held else "no", " ".join(f"{k}={v}" for k, v in status.items()))

    async def _check_key_state(self) -> dict[str, Any] | None:
        self._key_held = await self.store.get(EVENT_PUSH_HOLD_KEY) is not None
        if self.keys is None:
            self._key_problem("event.push refused: no key loader wired")
            return None
        row = await self.store.get(EVENT_PUSH_KEY_REFS_KEY)
        self._key_row_seen = row
        refs = self.keys.parse_refs_row(row)
        names = [EVENT_PUSH_LITERAL_SECRET_KEY,
                 *(EVENT_PUSH_LITERAL_HOST_PREFIX + h for h in sorted((refs or {}).get("host_secret", {})))]
        literals = [k for k in names if await self.store.get(k) is not None]
        env = self.keys.literal_env_names()
        if env or literals:
            self._key_problem(
                "event.push refused: retired key source present (%s); remove it and name the keys "
                "in kv %s" % (", ".join([f"env {n}" for n in env] + [f"kv {k}" for k in literals]),
                              EVENT_PUSH_KEY_REFS_KEY))
            return None
        if refs is None:
            self._key_problem(
                "event.push refused: no valid key reference row (kv %s)" % EVENT_PUSH_KEY_REFS_KEY)
            return None
        if row != self._key_refs_row:
            # A switched row retires the values it no longer names from this process.
            named = {refs["secret"], *refs["host_secret"].values()}
            self._resolved_keys = {r: v for r, v in self._resolved_keys.items() if r in named}
            self._key_failures.clear()
            self._key_refs_row = row
        self._key_problem(None)
        return refs

    async def _resolve_key(self, ref: str, role: str) -> str | None:
        value = self._resolved_keys.get(ref)
        if value:
            return value
        failed_at = self._key_failures.get(ref)
        if failed_at is not None and time.monotonic() - failed_at < KEY_RETRY_S:
            return None
        try:
            value = await asyncio.to_thread(self.keys.load, ref, role=role)
        except self.keys.PushKeyError as exc:
            self._key_failures[ref] = time.monotonic()
            log.error("event.push refused: %s", exc)
            return None
        self._key_failures.pop(ref, None)
        self._resolved_keys[ref] = value
        return value

    def _key_problem(self, message: str | None) -> None:
        if message is not None and message != self._key_problem_logged:
            log.error("%s", message)
        self._key_problem_logged = message

    @staticmethod
    def _host_proof_message(host: str, satellite_sha: str, satellite_pid: int) -> bytes:
        return f"event.push.v1\0{host}\0{satellite_sha}\0{satellite_pid}".encode("utf-8")

    async def _authenticate_source_host(self, msg: dict[str, Any]) -> str | None:
        """Verify the host identity before runtime, event or usage side effects."""
        host = str(msg.get("host") or "").strip()
        proof = msg.get("source_host_proof")
        satellite_sha = str(msg.get("satellite_sha") or "")
        satellite_pid = msg.get("satellite_pid")
        if (
            not host
            or not isinstance(proof, str)
            or _FULL_GIT_SHA.fullmatch(satellite_sha) is None
            or type(satellite_pid) is not int
            or satellite_pid <= 0
            or re.fullmatch(r"[0-9a-f]{64}", proof) is None
        ):
            return None
        secret = await self._host_secret(host)
        if not secret:
            return None
        expected = hmac.new(
            secret.encode("utf-8"),
            self._host_proof_message(host, satellite_sha, satellite_pid),
            hashlib.sha256,
        ).hexdigest()
        return host if hmac.compare_digest(proof, expected) else None

    @classmethod
    def _validate_usage_item(cls, item: Any, *, authenticated_host: str) -> str | None:
        if not isinstance(item, dict) or set(item) != _USAGE_REQUIRED_FIELDS:
            return "bad_usage"
        stream_id = str(item.get("stream_id") or "")
        provider = item.get("provider")
        generation = item.get("session_generation")
        source_pid = item.get("source_pane_pid")
        native_id = item.get("native_session_id")
        digest = item.get("source_file_identity_digest")
        records = item.get("records")
        if (
            not stream_id.startswith(f"{authenticated_host}:")
            or stream_id.removeprefix(f"{authenticated_host}:") == ""
            or provider not in {"codex", "claude"}
            or not isinstance(generation, str) or not generation
            or not isinstance(source_pid, str) or not source_pid
            or not isinstance(native_id, str) or not native_id
            or not isinstance(digest, str) or _HEX64.fullmatch(digest) is None
            or not isinstance(records, list) or not records
        ):
            return "bad_usage"
        def contains_forbidden(value: Any) -> bool:
            if isinstance(value, dict):
                return bool(set(value) & _USAGE_FORBIDDEN_KEYS) or any(
                    contains_forbidden(child) for child in value.values()
                )
            if isinstance(value, list):
                return any(contains_forbidden(child) for child in value)
            return False
        if contains_forbidden(records):
            return "bad_usage"
        return None

    async def _usage_fences(self, host: str) -> list[dict[str, str]]:
        """Return current coordinator-issued usage fences to a satellite."""
        rows = await self.store.list_open_usage_fence_rows(host)
        fences: list[dict[str, str]] = []
        for row in rows:
            if row.get("host") != host or row.get("provider") not in {"codex", "claude"}:
                continue
            fences.append({
                "stream_id": str(row.get("stream_id") or ""),
                "session_generation": str(row.get("session_generation") or ""),
                "provider": str(row.get("provider") or ""),
                "source_pane_pid": str(row.get("pane_pid") or ""),
                "session_created_at": str(row.get("created_at") or ""),
                **({"account_binding": row["account_binding"]} if row.get("account_binding") else {}),
            })
        return [fence for fence in fences if all(fence.values())]

    @staticmethod
    def _is_v2_frame(msg: dict) -> bool:
        version = msg.get("wire_version")
        return type(version) is int and version >= 2

    def _v2_timing(self, msg: dict) -> dict[str, Any] | None:
        """Fenced items of a v2 frame carrying ``clock`` use the v2 classifier.

        A frame without ``clock`` (every v1 satellite) keeps legacy admission
        exactly; a v2 satellite omits it only while it has not seen a v2
        daemon, i.e. while it is behaving as a v1 satellite.
        """
        if not self._is_v2_frame(msg) or "clock" not in msg:
            return None
        return {"clock": msg.get("clock"), "receipt_now": time.time()}

    async def _project_usage(self, accepted_usage: list[dict[str, Any]]) -> bool:
        """Apply durable usage snapshots to the live in-memory rows."""
        usage_projected = False
        if self.sessions is None:
            return False
        for accepted in accepted_usage:
            snapshot = accepted.get("snapshot")
            stream_id = accepted.get("stream_id")
            if (
                not isinstance(snapshot, dict)
                or not isinstance(stream_id, str)
                or snapshot.get("stream_id") != stream_id
                or not isinstance(snapshot.get("session_generation"), str)
            ):
                continue
            if self.sessions.apply_durable(
                stream_id,
                expected_generation=snapshot["session_generation"],
                usage=snapshot,
            ) is not None:
                usage_projected = True
        return usage_projected

    def _losses_in_order(self, msg: dict, host: str) -> bool:
        """True when this frame is newer than any applied for its process."""
        pid, rid = msg.get("satellite_pid"), msg.get("request_id")
        incarnation = msg.get("satellite_incarnation")
        if type(pid) is not int or type(rid) is not int:
            return True
        # An exec restart (auto-update) keeps the PID but restarts request ids;
        # the incarnation token makes it a new ordering domain.
        key = (host, pid, incarnation if isinstance(incarnation, str) else "")
        if rid <= self._loss_high_water.get(key, -1):
            return False
        self._loss_high_water.pop(key, None)
        self._loss_high_water[key] = rid
        while len(self._loss_high_water) > 4096:  # bounded: oldest domains first
            self._loss_high_water.pop(next(iter(self._loss_high_water)))
        return True

    async def _record_unfenced(self, msg: dict, *, authenticated_host: str) -> dict[str, Any]:
        """Held spans and loss records of one v2 frame, committed before the ack."""
        empty = {"recorded": [], "rejected": [], "losses_recorded": [], "losses_conflict": [],
                 "counts": {"recorded": 0, "replayed": 0}}
        entries = msg.get("usage_unfenced")
        losses = msg.get("usage_unfenced_losses")
        if entries is None and losses is None:
            return empty
        lock = self._loss_locks.setdefault(authenticated_host, asyncio.Lock())
        async with lock:
            apply_losses = self._losses_in_order(msg, authenticated_host)
            try:
                outcome = await self.store.record_unfenced(
                    authenticated_host, entries if isinstance(entries, list) else [],
                    losses if apply_losses else None,
                    clock=msg.get("clock"), receipt_now=time.time(),
                )
            except Exception as exc:  # noqa: BLE001 - nothing committed; every record is retried
                if not is_store_contention(exc):
                    log.warning("event.push unfenced usage failed host=%s: %s", authenticated_host, exc)
                    raise
                # Nothing committed and no loss is acked; the satellite re-sends
                # all of it in a later (higher request id) frame.
                retry = [
                    {"key": entry["key"], "seq": record.get("seq"), "reason": "retry", "transient": True}
                    for entry in (entries if isinstance(entries, list) else [])
                    if isinstance(entry, dict) and isinstance(entry.get("key"), str)
                    for record in (entry.get("records") or []) if isinstance(record, dict)
                ]
                return {**empty, "rejected": retry}
        projected = False
        if self.sessions is not None:
            for stream_id, generation in outcome.get("touched") or ():
                host, _, name = stream_id.partition(":")
                row = await self.store.fetch_session(host, name)
                if (
                    isinstance(row, dict) and row.get("status") == "open"
                    and str(row.get("session_generation") or "") == generation
                    and isinstance(row.get("usage"), dict)
                ):
                    projected = await self._project_usage([
                        {"stream_id": stream_id, "snapshot": row["usage"]},
                    ]) or projected
        return {**outcome, "_projected": projected}

    async def _record_remote_usage(
        self, usage: Any, *, authenticated_host: str, timing: dict[str, Any] | None = None,
    ) -> tuple[int, int, list[dict[str, Any]], list[dict[str, Any]]]:
        """Admit usage items independently, keeping request ids correlation-only.

        With ``timing`` (a wire-v2 frame) each credited item may also carry
        record-level refusals; they are appended to the rejected list with the
        record ``index`` and ``terminal``/``transient`` so a v2 satellite never
        mistakes them for an item-level rejection that blocks its offset.
        """
        if not isinstance(usage, list) or len(usage) > MAX_BATCH:
            return 0, 0, [], []
        recorded = replayed = 0
        rejected: list[dict[str, str]] = []
        accepted_items: list[dict[str, Any]] = []
        for item in usage:
            invalid = self._validate_usage_item(item, authenticated_host=authenticated_host)
            stream_id = str(item.get("stream_id") or "") if isinstance(item, dict) else ""
            if invalid is not None:
                rejected.append({"stream_id": stream_id, "reason": invalid})
                continue
            host, _, session_name = stream_id.partition(":")
            row = await self.store.fetch_session(host, session_name)
            if row is None or row.get("status") != "open":
                rejected.append({"stream_id": stream_id, "reason": "session_not_open"})
                continue
            if row.get("host") != authenticated_host:
                rejected.append({"stream_id": stream_id, "reason": "unauthorized_source_host"})
                continue
            if row.get("provider") != item["provider"]:
                rejected.append({"stream_id": stream_id, "reason": "provider_mismatch"})
                continue
            if str(row.get("session_generation") or "") != item["session_generation"]:
                rejected.append({"stream_id": stream_id, "reason": "generation_mismatch"})
                continue
            if str(row.get("pane_pid") or "") != item["source_pane_pid"]:
                rejected.append({"stream_id": stream_id, "reason": "pane_pid_mismatch"})
                continue
            outcome = await self.store.record_usage_checked(
                row, item["records"],
                native_session_id=item["native_session_id"],
                collection_host=authenticated_host,
                source_file_identity_digest=item["source_file_identity_digest"],
                **({"timing": timing} if timing is not None else {}),
            )
            if not outcome.get("accepted"):
                rejected.append({"stream_id": stream_id, "reason": str(outcome.get("reason") or "usage_rejected")})
                continue
            for refusal in outcome.get("refused") or ():
                rejected.append({
                    "stream_id": stream_id, "reason": refusal["reason"], "index": refusal["index"],
                    "record_key": refusal["record_key"], "transient": refusal["transient"],
                })
            if outcome.get("recorded"):
                recorded += 1
            elif outcome.get("replayed"):
                replayed += 1
            accepted_items.append({
                "stream_id": stream_id,
                "snapshot": outcome.get("snapshot"),
                "recorded": bool(outcome.get("recorded")),
                "replayed": bool(outcome.get("replayed")),
                "source_file_identity_digest": item["source_file_identity_digest"],
                "request_id": None,
            })
        return recorded, replayed, rejected, accepted_items

    async def _target_sha(self) -> str | None:
        pinned = await self.store.get("event_push.target_sha")
        return pinned.strip() if pinned else None

    def set_daemon_sha(self, daemon_sha: str) -> None:
        """Record the one boot-time checkout SHA captured by ``main`` off-loop."""
        self.daemon_sha = daemon_sha.strip()

    # -- verb ------------------------------------------------------------------

    async def handle_push(self, msg: dict) -> dict:
        rid = msg.get("request_id")

        def err(code: str, *, version: dict | None = None) -> dict:
            reply = {"type": "event.push.error", "request_id": rid, "error": code}
            target_sha = version.get("target_sha") if isinstance(version, dict) else None
            if (
                code in {"codex_identity_unproven", "satellite_version_mismatch"}
                and isinstance(target_sha, str)
                and _FULL_GIT_SHA.fullmatch(target_sha) is not None
            ):
                reply["version"] = version
            return reply

        if not self.enabled:
            # Kill switch: refuse without side effects. The satellite keeps its
            # in-memory offsets and backs off, so nothing is lost or duplicated.
            return err("ingest_disabled")
        if await self._held():
            # Key switch in progress: refuse before any key load or side effect.
            return err("event_push_held")

        # AUTH before any side effect (fleet authenticate-before-write order).
        secret = await self._secret()
        if not secret:
            log.error(
                "event.push refused: no push secret loaded "
                "(name the keys in kv %s)" % EVENT_PUSH_KEY_REFS_KEY
            )
            return err("event_push_unconfigured")
        presented = str(msg.get("push_secret") or "")
        if not hmac.compare_digest(presented, secret):
            return err("unauthorized")

        host = str(msg.get("host") or "")
        # New satellites prove the source host on every event.push. Legacy
        # event-only callers remain compatible until they send a usage item;
        # a supplied proof is never optional or ignored.
        source_proof_required = (
            "chat_sources" in msg or "chat_recovery" in msg
            or "chat_recovery_pending" in msg or "chat_recovery_gaps" in msg
            or "usage" in msg or "usage_provenance" in msg
            or "usage_child" in msg
            or "usage_unfenced" in msg or "usage_unfenced_losses" in msg
            or msg.get("source_host_proof") is not None
        )
        if source_proof_required:
            authenticated_source_host = await self._authenticate_source_host(msg)
            if authenticated_source_host is None:
                return err("unauthorized_source_host")
        else:
            authenticated_source_host = host
        if "usage" in msg and not isinstance(msg.get("usage"), list):
            return err("bad_usage")

        events = msg.get("events")
        if not isinstance(events, list):
            return err("bad_batch")
        if len(events) > MAX_BATCH:
            return err("batch_too_large")
        inventory = self._inventory(msg, host=str(msg.get("host") or ""))
        if inventory is False:
            return err("bad_inventory")
        frozen_streams = self._frozen_streams(msg, host=str(msg.get("host") or ""))
        if frozen_streams is False:
            return err("bad_frozen_streams")

        for field in ("chat_sources", "chat_recovery"):
            block = msg.get(field, [])
            if (not isinstance(block, list) or len(block) > chat_recovery.MAX_SOURCES
                    or any(not isinstance(item, dict) for item in block)):
                return err("bad_" + field)

        satellite_sha = str(msg.get("satellite_sha") or "")
        version = await self._version_verdict(host, satellite_sha)
        stale = version["status"] != "ok"
        satellite_pid = msg.get("satellite_pid")
        incarnation = msg.get("satellite_incarnation")
        incarnation = incarnation if isinstance(incarnation, str) and 0 < len(incarnation) <= 128 else ""
        generation = await self.store.begin_satellite_push(
            host, satellite_sha, satellite_pid, incarnation, version_ok=not stale,
        )
        if stale:
            return err("satellite_version_mismatch", version=version)

        # A missing field comes from a satellite predating this recovery
        # handshake.  It cannot consume `reopened`, so retain its existing
        # admission state rather than mistaking the absence for an ack.
        if frozen_streams is None:
            reopened: list[str] = []
        else:
            self._forget_unfrozen_drops(host, frozen_streams)
            reopened = await self._reopened_drops(host, frozen_streams)
        new_drops: set[tuple[str, str]] = set()
        entries: list[dict[str, Any]] = []
        codex_proofs: dict[str, str] = {}
        dropped: list[dict[str, str]] = []

        def drop(stream_id: str, reason: str = "codex_identity_unproven") -> None:
            record = {"stream_id": stream_id, "reason": reason}
            if record not in dropped:
                dropped.append(record)
            key = (stream_id, reason)
            if key not in self._dropped_admissions:
                self._dropped_admissions[key] = ("", "")
                new_drops.add(key)
                log.warning("event.push dropped stream=%s reason=%s", stream_id, reason)

        invalid_recovery_tokens: set[str] = set()
        invalid_recovery_streams: set[str] = set()

        def drop_historical(stream_id, reason, token):
            if isinstance(token, str):
                invalid_recovery_tokens.add(token)
            invalid_recovery_streams.add(stream_id)
            dropped.append({'stream_id': stream_id, 'reason': reason,
                            'checkpoint_id': token if isinstance(token, str) else 'unproven'})

        historical_events: dict[str, list[dict]] = {}
        for payload in events:
            invalid = validate_event_payload(payload, host)
            if invalid is not None:
                if isinstance(payload, dict) and "recovery_id" in payload:
                    drop_historical(str(payload.get("stream_id") or ""), invalid, payload.get('recovery_id'))
                    continue
                return err(invalid)
            assert isinstance(payload, dict)  # narrowed by _validate_event_payload
            stream_id = str(payload["stream_id"])
            provider = str(payload["provider"])
            wire_payload = dict(payload)
            recovery_id = wire_payload.pop("recovery_id", None)
            transcript_offset = wire_payload.pop("transcript_offset", None)
            if "recovery_id" in payload:
                if not isinstance(recovery_id, str):
                    drop_historical(stream_id, "recovery_identity_unproven", recovery_id)
                    continue
                if (not isinstance(payload.get('kind'), str) or not payload['kind']
                        or not isinstance(payload.get('text'), str)):
                    drop_historical(stream_id, "recovery_envelope_invalid", recovery_id)
                    continue
                wire_payload.pop("source_pane_pid", None)
                historical_events.setdefault(recovery_id, []).append({
                    "event": wire_payload, "identity": _identity_key(payload),
                    "offset": transcript_offset,
                })
                continue
            raw = payload.get("raw")
            binding = payload.get("session_id") if provider == "claude" and isinstance(raw, dict) and payload.get("session_id") == raw.get("source_session_identity") else None
            if provider == "codex":
                source_pid = codex_source_pane_pid(payload.get("source_pane_pid"))
                if source_pid is None:
                    drop(stream_id)
                    continue
                prior_pid = codex_proofs.get(stream_id)
                if prior_pid is not None and prior_pid != source_pid:
                    drop(stream_id)
                    continue
                codex_proofs[stream_id] = source_pid
                # Source proof is only an in-flight admission field.  It is
                # deliberately not persisted in the normalized transcript row.
                wire_payload.pop("source_pane_pid", None)
            entries.append({
                "stream_id": stream_id,
                "event": wire_payload,
                "identity": _identity_key(payload),
                "lifecycle": provider == "codex",
                "claude_binding": binding,
            })

        snapshots: dict[str, dict[str, str]] = {}
        for stream_id, source_pid in codex_proofs.items():
            lifecycle = await self.store.fetch_open_session_lifecycle(
                stream_id, pane_pid=source_pid,
            )
            if lifecycle is None:
                drop(stream_id)
                continue
            snapshots[stream_id] = lifecycle
        entries = [
            entry for entry in entries
            if entry["lifecycle"] is not True or entry["stream_id"] in snapshots
        ]
        for entry in entries:
            entry["lifecycle"] = snapshots.get(entry["stream_id"])

        # The whole batch has passed admission. Stamp the existing event from
        # the current durable receipt projection, then apply the local-ingest
        # envelope registry to Claude events before persistence and broadcast.
        # Identity was computed from the source above; annotation is additive.
        try:
            expanded = []
            for entry in entries:
                segments = [entry["event"]]
                if is_native_input_event(entry["event"]):
                    segments = await self.store.prepare_native_input_events(segments)
                expanded.extend({**entry, "event": segment, "identity": _identity_key(segment)} for segment in segments)
            entries = expanded
            for entry in entries:
                entry["event"] = await self.store.stamp_event_with_send_receipt(entry["event"])
                if entry["event"].get("provider") == "claude":
                    entry["event"] = annotate_message_envelope(entry["event"])
        except Exception as exc:  # noqa: BLE001 - fail closed before durable append
            log.warning("event.push receipt stamp failed host=%s: %s", host, exc)
            return err("ingest_failed")

        # One transaction repeats the open pane/generation predicate for every
        # admitted append.  A close/reopen or pane replacement is that one
        # entry's verdict; a storage fault still rolls the complete batch back
        # before anything can broadcast.
        fates: list = []
        try:
            sequences = await self.store.append_session_events_lifecycle_cas(
                entries, limit=self.recent_limit, mirror_fates=fates,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed before broadcast
            log.warning("event.push durable batch failed host=%s: %s", host, exc)
            return err("ingest_failed")
        if sequences is None:
            return err("lifecycle_changed")

        # A predicate miss drops only its own entry.  Rejecting the batch here
        # let ONE closed-row-but-alive pane stop every session on its host from
        # ingesting; reporting it as a drop instead stops just that stream's
        # tail (the behaviour admission drops already established) and lets the
        # host's other streams land.
        admitted: list[tuple[dict[str, Any], int | None, Any]] = []
        for entry, seq, fate in zip(entries, sequences, mirror_fates_for(fates, sequences)):
            if seq is ENTRY_DROPPED:
                drop(entry["stream_id"], "lifecycle_changed")
                continue
            admitted.append((entry, seq, fate))
        entries = [entry for entry, _, _ in admitted]
        sequences = [seq for _, seq, _ in admitted]
        fates = [fate for _, _, fate in admitted]

        # A new event that passed the durable lifecycle CAS is genuine session
        # activity. Rejected, pre-admission, lifecycle-raced, and replayed
        # events never reach this point with a new sequence, so they cannot
        # refresh the in-memory session activity overlay. RemotePresence owns
        # that overlay when enabled; updating its cache here prevents the next
        # working heartbeat from restoring its earlier activity seed.
        admitted_at_ms = int(time.time() * 1000)
        for entry, seq in zip(entries, sequences):
            if entry["claude_binding"] and self.sessions is not None:
                host, _, name = entry["stream_id"].partition(":")
                row = await self.store.fetch_session(host, name)
                if row is not None:
                    self.sessions.apply_durable(entry["stream_id"], claude_session_id=row["claude_session_id"], claude_session_lineage=row["claude_session_lineage"])
            lifecycle = entry["lifecycle"]
            if seq is None:
                continue
            if lifecycle is None:
                continue
            if self.presence is not None:
                self.hooks.on_activity_admitted(
                    entry["stream_id"],
                    generation=lifecycle["generation"],
                    now_ms=admitted_at_ms,
                )
            elif self.sessions is not None:
                last_activity = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(admitted_at_ms / 1000),
                )
                self.sessions.apply_live(entry["stream_id"], last_activity=last_activity)

        for entry in entries:
            try:
                await self.hooks.on_event_appended(entry["event"])
            except Exception as exc:  # noqa: BLE001 - existing best-effort observer
                log.warning("routing-integrity remote observation failed sid=%s: %s", entry["stream_id"], exc)

        # Broadcast only after every submitted append has committed.  A replay
        # remains durable but has a None sequence and therefore never replays a
        # live frame.
        inserted_events = [
            {**entry["event"], "daemon_seq": seq}
            for entry, seq in zip(entries, sequences)
            if seq is not None
        ]
        inserted_fates = [fate for fate, seq in zip(fates, sequences) if seq is not None]
        projected_index, mirror_failed = 0, []
        try:
            projected = await self.store.project_session_events(inserted_events)
            for entry, seq, fate in zip(entries, sequences, fates):
                if seq is not None:
                    if self.sessions is not None:
                        lifecycle = entry["lifecycle"]
                        self.sessions.apply_genuine_activity_event(
                            entry["stream_id"], projected[projected_index],
                            expected_generation=lifecycle["generation"] if lifecycle else None,
                        )
                    await self.broadcast({
                        "type": "chat.event",
                        "event": projected[projected_index],
                    })
                    await broadcast_assistant_mirror(self.store, self.broadcast, seq, sessions=self.sessions,
                                                     failed=mirror_failed, fate=fate)
                    projected_index += 1
        except Exception as exc:  # noqa: BLE001 - never acknowledge a failed push
            log.warning("event.push broadcast failed host=%s: %s", host, exc)
            await report_broadcast_failure(self.broadcast, inserted_events[projected_index:] + mirror_failed, "event_push",
                                           self.store, inserted_fates[projected_index:] + [None] * len(mirror_failed))
            return err("ingest_failed")
        await self.hooks.on_batch_broadcast(list(snapshots))
        inserted = sum(seq is not None for seq in sequences)
        if inserted and self.inventory_emitter is not None:
            try:
                await self.inventory_emitter.emit_if_changed()
            except Exception as exc:  # noqa: BLE001 - never acknowledge a failed fanout
                log.warning("event.push inventory broadcast failed host=%s: %s", host, exc)
                return err("ingest_failed")

        recovery_batches = []
        seen_recovery = set()
        for batch in msg.get("chat_recovery", []):
            token = batch.get("checkpoint_id")
            if not isinstance(token, str) or token in seen_recovery:
                drop_historical(str(batch.get("stream_id") or ""), "recovery_identity_unproven", token)
                continue
            seen_recovery.add(token)
            recovery_batches.append({**batch, "entries": historical_events.get(token, [])})
        for token in historical_events.keys() - seen_recovery:
            for entry in historical_events[token]:
                drop_historical(entry["event"]["stream_id"], "recovery_identity_unproven", token)
        # A rejected envelope is not an empty transcript span. Refuse its
        # entire source batch before any range/cursor writes, including when
        # every event was rejected or its token was malformed.
        for batch in recovery_batches:
            batch['_envelope_invalid'] = (
                batch['checkpoint_id'] in invalid_recovery_tokens
                or batch.get('stream_id') in invalid_recovery_streams
            )
        recovery_results = await self.store.append_chat_recovery(authenticated_source_host, recovery_batches)
        for result in recovery_results:
            if result["status"] not in {"pending", "drained"}:
                drop_historical(str(result.get('stream_id') or ''), result['status'], result.get('checkpoint_id'))
        dropped_ids = {item["stream_id"] for item in dropped if 'checkpoint_id' not in item}
        source_results = await self.store.bind_chat_checkpoints(authenticated_source_host, [
            source for source in msg.get("chat_sources", [])
            if source.get("stream_id") not in dropped_ids
        ])

        usage_recorded = usage_replayed = 0
        usage_rejected: list[dict[str, str]] = []
        if "usage" in msg:
            usage_recorded, usage_replayed, usage_rejected, accepted_usage = await self._record_remote_usage(
                msg.get("usage"), authenticated_host=authenticated_source_host,
                timing=self._v2_timing(msg),
            )
            usage_projected = await self._project_usage(accepted_usage)
            if usage_projected and self.inventory_emitter is not None:
                try:
                    await self.inventory_emitter.emit_if_changed()
                except Exception as exc:  # noqa: BLE001 - never acknowledge a failed fanout
                    log.warning("event.push usage inventory broadcast failed host=%s: %s", host, exc)
                    return err("ingest_failed")

        unfenced_ack: dict[str, Any] | None = None
        if self._is_v2_frame(msg):
            unfenced_ack = await self._record_unfenced(msg, authenticated_host=authenticated_source_host)
            if unfenced_ack.pop("_projected", False) and self.inventory_emitter is not None:
                try:
                    await self.inventory_emitter.emit_if_changed()
                except Exception as exc:  # noqa: BLE001 - never acknowledge a failed fanout
                    log.warning("event.push unfenced inventory broadcast failed host=%s: %s", host, exc)
                    return err("ingest_failed")
        # Provenance runs after usage so this push's ledger rows can match.
        # It never touches token totals, and its failure is reported in its own
        # ack block rather than failing the already-durable events and usage.
        provenance_ack = None
        if "usage_provenance" in msg:
            if self.provenance is None:
                provenance_ack = {"error": "provenance_unconfigured"}
            else:
                try:
                    provenance_ack = await self.provenance.admit(
                        authenticated_source_host, msg.get("usage_provenance"),
                    )
                except Exception as exc:  # noqa: BLE001 - satellite retries the batch
                    log.warning("event.push provenance failed host=%s: %s", host, exc)
                    provenance_ack = {"error": "provenance_failed"}

        pending = msg.get("chat_recovery_pending")
        gaps = msg.get("chat_recovery_gaps")
        recovery_measured = (type(pending) is int and pending >= 0 and isinstance(gaps, list))
        await self.store.finish_satellite_push(
            host, generation,
            useful=inserted + sum(result.get("inserted", 0) for result in recovery_results),
            recovery_pending=max(pending, sum(result['status'] != 'drained' for result in recovery_results))
                if recovery_measured else None,
            recovery_gaps=[*gaps, *[
                {'stream_id': result.get('stream_id'), 'reason': result['status']}
                for result in [*recovery_results, *source_results]
                if result['status'] not in {'bound', 'drained', 'pending'}
            ], *[{'stream_id': item['stream_id'], 'reason': item['reason']}
                 for item in dropped if 'checkpoint_id' in item]] if recovery_measured else None,
        )

        # High-water marks: echo the per-file offsets this batch reached so the
        # satellite advances its in-memory offset ONLY after a durable accept.
        # A dropped ack tells the satellite to stop its stale stream tail; failed
        # acks leave offsets unmoved, preserving at-least-once delivery.
        await self._remember_drops(new_drops)
        high_water = msg.get("high_water") if isinstance(msg.get("high_water"), dict) else {}
        reply = {
            "type": "event.push.ok",
            "request_id": rid,
            "accepted": len(entries),
            "dropped": dropped,
            "reopened": reopened,
            "inserted": inserted + sum(result.get("inserted", 0) for result in recovery_results),
            "chat_bindings": source_results,
            "chat_recovery": recovery_results,
            "high_water": high_water,
            "version": version,
            "wire_version": WIRE_VERSION,
            "stale": stale,
            "usage_recorded": usage_recorded,
            "usage_replayed": usage_replayed,
            "usage_rejected": usage_rejected,
        }
        if provenance_ack is not None:
            reply["usage_provenance"] = provenance_ack
        if unfenced_ack is not None:
            # Present on every v2 ack, so a v2 satellite knows this daemon
            # admits held spans; its absence (a v1 daemon) clears that flag.
            reply["usage_unfenced"] = {
                "recorded": unfenced_ack["recorded"], "rejected": unfenced_ack["rejected"],
            }
            reply["losses_recorded"] = unfenced_ack["losses_recorded"]
            reply["losses_conflict"] = unfenced_ack["losses_conflict"]
            reply["usage_recorded"] += unfenced_ack["counts"]["recorded"]
            reply["usage_replayed"] += unfenced_ack["counts"]["replayed"]
        # Offer only after all parent awaits. The feature hook is synchronous
        # and schedules independent work; it can never hold the parent ACK.
        if 'usage_child' in msg:
            try:
                child_ack = self.hooks.on_child_usage(msg, authenticated_source_host)
                if child_ack is not None:
                    reply['usage_child'] = child_ack
            except Exception as exc:
                log.warning('child usage offer failed host=%s: %s', host, type(exc).__name__)
                reply['usage_child'] = {'version': 1, 'error': 'child_failed'}
        return reply

    async def _stream_lifecycle_state(self, stream_id: str) -> tuple[str, str]:
        """Return the durable status and generation for one source stream."""
        host, separator, session_name = str(stream_id or "").partition(":")
        if not separator or not host or not session_name:
            return "missing", ""
        row = await self.store.fetch_session(host, session_name)
        if row is None:
            return "missing", ""
        return (
            str(row.get("status") or "missing"),
            str(row.get("session_generation") or ""),
        )

    async def _reopened_drops(
        self,
        host: str,
        frozen_streams: frozenset[str],
    ) -> list[str]:
        """Return frozen local streams whose rejected lifecycle was replaced.

        An initially-open stream can also be dropped (for example for an
        unproven Codex identity), so a merely open row is insufficient.  A
        closed/missing row opening, or an open generation changing, is the
        durable reopen transition that makes a retry safe.
        """
        resumed: set[str] = set()
        for (stream_id, _reason), prior in tuple(self._dropped_admissions.items()):
            stream_host, separator, _name = stream_id.partition(":")
            if (
                not separator
                or stream_host != host
                or stream_id not in frozen_streams
            ):
                continue
            try:
                current = await self._stream_lifecycle_state(stream_id)
            except Exception as exc:  # noqa: BLE001 - recovery hint must not reject ingest
                log.warning("event.push reopen probe failed stream=%s: %s", stream_id, exc)
                continue
            prior_status, prior_generation = prior
            if current[0] == "open" and (
                prior_status != "open" or current[1] != prior_generation
            ):
                resumed.add(stream_id)
        return sorted(resumed)

    def _forget_unfrozen_drops(
        self,
        host: str,
        frozen_streams: frozenset[str],
    ) -> None:
        """Retire recovery/log-dedup state after the satellite saw an ack."""
        for key in tuple(self._dropped_admissions):
            stream_id, _reason = key
            stream_host, separator, _name = stream_id.partition(":")
            if separator and stream_host == host and stream_id not in frozen_streams:
                self._dropped_admissions.pop(key, None)

    async def _remember_drops(self, drops: set[tuple[str, str]]) -> None:
        """Capture the lifecycle that must change before a tail may retry."""
        for key in drops:
            try:
                self._dropped_admissions[key] = await self._stream_lifecycle_state(key[0])
            except Exception as exc:  # noqa: BLE001 - preserve the conservative freeze
                log.warning("event.push drop lifecycle probe failed stream=%s: %s", key[0], exc)

    @staticmethod
    def _inventory(msg: dict, *, host: str) -> frozenset[str] | None | bool:
        """Validate an optional authenticated host inventory.

        Absence proves an inconclusive discovery and must never close a row. A
        list, including `[]` for tmux's explicit no-server result, is a bounded
        authoritative host snapshot after the existing frame authentication.
        """
        if "inventory" not in msg:
            return None
        inventory = msg.get("inventory")
        if (
            not host
            or not isinstance(inventory, list)
            or len(inventory) > MAX_BATCH
            or any(not isinstance(name, str) or not name for name in inventory)
        ):
            return False
        return frozenset(inventory)

    @staticmethod
    def _frozen_streams(msg: dict, *, host: str) -> frozenset[str] | None | bool:
        """Validate the frozen-tail recovery acknowledgement from one host."""
        if "frozen_streams" not in msg:
            return None
        streams = msg.get("frozen_streams")
        if (
            not host
            or not isinstance(streams, list)
            or len(streams) > MAX_BATCH
            or any(
                not isinstance(stream_id, str)
                or not stream_id
                or not stream_id.startswith(f"{host}:")
                or stream_id.removeprefix(f"{host}:") == ""
                for stream_id in streams
            )
        ):
            return False
        return frozenset(streams)

    async def _version_verdict(self, host: str, satellite_sha: str) -> dict:
        """Accept the deploy-owned pin; alert only on an authenticated rejection."""
        target = await self._target_sha()
        mismatch = bool(target and satellite_sha != target)
        if host and _FULL_GIT_SHA.fullmatch(self.daemon_sha):
            await self.hooks.on_pin_verdict(host, target, mismatch)
        return {"status": "update_required" if mismatch else "ok", "target_sha": target}

    async def check_pin_drift(self) -> bool:
        """Separate daemon/satellite releases are expected; clear on pin convergence."""
        if _FULL_GIT_SHA.fullmatch(self.daemon_sha) and await self._target_sha() == self.daemon_sha:
            await self.hooks.on_pin_verdict(None, self.daemon_sha, False)
        return False
