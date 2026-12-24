"""One authoritative post-watermark USER-event submission proof.

Pane text, transcript discovery, queue chrome, and acknowledgement fields are
advisory.  A submitted body is proven only by a generation-fenced durable USER
event from the stream's authoritative Store.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import re
import time
from typing import Any


# Measured production evidence: remote no-proof baseline 2.25s. Product and
# harness import these exact bounds.
PROOF_FAST_WAIT_S = 2.25
REMOTE_EVENT_LOOKUP_BOUND_S = 3.0
PROOF_TERMINAL_BOUND_S = 20.0
# A newly admitted pane gets a larger one-shot budget for its initial USER
# event: the 2026-09-03 production burst reached a 106.4s ingest tail.
# Keep the general proof bound above short so hard submit failures and outbound
# notice classification do not inherit the spawn-only tail allowance.
SPAWN_SUBMISSION_PROOF_BOUND_S = 120.0
PROOF_POLL_S = 0.25
#: A poll waits this long for the history reader, then asks the writer.
PROOF_READER_WAIT_S = 0.1
#: The last part of a wait for proof asks the writer only.
PROOF_WRITER_RESERVE_S = 0.5

# The single non-fatal wire status for a durably-committed action (paste left
# the composer, no active draft) whose async USER-event proof has not yet
# landed inside the proof window.  It is exit-0 / do_not_resubmit and reconciles
# asynchronously (promote_tell_delivery / outbound-notice retry).  Writers emit
# COMMITTED_PENDING_PROOF; readers also accept the legacy pre-rename statuses,
# which denoted the identical committed-but-late-proof state.
COMMITTED_PENDING_PROOF = "committed_pending_proof"
COMMITTED_PENDING_PROOF_STATUSES = frozenset(
    {COMMITTED_PENDING_PROOF, "proof_pending", "proof_unavailable"}
)
# A lane ruling request answered before delivery: a supersession, not a failure.
RULING_NOT_PENDING = "ruling request no longer pending"

_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def normalize_submission_text(text: object) -> str:
    cleaned = _ANSI_RE.sub("", str(text or "")).replace("\r", "\n").replace("\u00a0", " ")
    lines = [line.rstrip() for line in cleaned.split("\n")]
    return re.sub(r"\s+", " ", "\n".join(lines).strip()).strip()


def provider_text_digest(text: object) -> str:
    """Bind proof to normalized provider content without retaining staged paths."""
    return hashlib.sha256(normalize_submission_text(text).encode("utf-8")).hexdigest()


def submission_text_matches(event: dict[str, Any], expected_text: str) -> bool:
    """Compare ingest display text; projected captions retain digest authority.

    Provider envelopes are removed once at source-authenticated ingress, never
    by this predicate from arbitrary submission/operator text.
    """
    if "provider_text_digest" in event:
        digest = event["provider_text_digest"]
        return (
            isinstance(digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
            and digest == provider_text_digest(expected_text)
        )
    if event.get("kind") == "TELL":
        wire = (event.get("raw") or {}).get("peer_wire_text")
        if isinstance(wire, str) and normalize_submission_text(wire) == normalize_submission_text(expected_text):
            return True
    return normalize_submission_text(event.get("text")) == normalize_submission_text(expected_text)


def system_submission_matches(event: dict[str, Any], expected_text: str) -> bool:
    """Only reserved SYSTEM context can settle its normalized submitted body."""
    from claude_jsonl_norm import is_reserved_seat_injection
    text = event.get("text")
    return (
        event.get("kind") == "SYSTEM"
        and isinstance(text, str)
        and is_reserved_seat_injection(text)
        and normalize_submission_text(text) == normalize_submission_text(expected_text)
        and ("provider_text_digest" not in event
             or event["provider_text_digest"] == provider_text_digest(expected_text))
    )


async def proof_tail(
    store: Any, stream_id: str, *, final: bool, ends: Callable[[list[dict[str, Any]]], bool], **args: Any,
) -> list[dict[str, Any]]:
    """Post-watermark rows, always the writer's.

    A row committed a moment later can take a match away, so the history reader
    only says whether the writer is worth asking: when its rows would end the
    wait (`ends`). Otherwise there is nothing yet. A `final` read skips it."""
    read = None if final else getattr(store, "read_session_event_tail_for_proof", None)
    if read is not None:
        hint = await read(stream_id, wait_s=PROOF_READER_WAIT_S, **args)
        if hint is not None and not ends(hint):
            return []
    return await store.fetch_session_event_tail_for_proof(stream_id, **args)


@dataclass(frozen=True)
class EventWatermark:
    stream_id: str
    daemon_seq: int
    state: str
    reason: str = ""


@dataclass(frozen=True)
class EventProof:
    state: str
    stream_id: str
    watermark: int
    event_id: int | None = None
    event_ts: str | None = None
    reason: str = ""

    @property
    def proven(self) -> bool:
        return self.state == "proven"

    def audit_fields(self) -> dict[str, Any]:
        return {
            "proof_state": self.state,
            "proof_watermark": self.watermark,
            **({"proof_event_id": self.event_id} if self.event_id is not None else {}),
            **({"proof_event_at": self.event_ts} if self.event_ts else {}),
            **({"proof_reason": self.reason} if self.reason else {}),
        }


def _ends_wait(proof: EventProof) -> bool:
    """A later row can still bring the initial prompt after unrelated ones."""
    return proof.state not in {"pending", "unreachable"} and proof.reason != "initial_user_event_mismatch"


class DurableUserEventProof:
    #: `commit_wake.ProofWake` from local ingest, wired by main; None polls only.
    proof_wake: Any = None

    def __init__(self, store: Any, *, local_host: str) -> None:
        self.store = store
        self.local_host = str(local_host or "")

    @staticmethod
    def _seq(event: dict[str, Any]) -> int:
        try:
            return max(0, int(event.get("daemon_seq") or 0))
        except (TypeError, ValueError):
            return 0

    async def _read(
        self, stream_id: str, *, after: int | None, timeout_s: float | None = None, final: bool = True,
        ends: Callable[[Any], bool] = bool,
    ) -> tuple[str, Any, str]:
        if timeout_s is not None and float(timeout_s) <= 0:
            return "unreachable", [], "event_store_deadline_expired"
        host, separator, _name = str(stream_id or "").partition(":")
        if not separator or not host:
            return "unreachable", [], "invalid_stream_id"
        # The satellites do not run a Store.  Their normalized provider events
        # are pushed to coordinator, where both reads join each row to
        # the current `sessions.created_at` generation.  That deployed Store is
        # the sole confirmation authority for local *and* remote stream IDs.
        try:
            read = (
                self.store.fetch_session_event_watermark(stream_id)
                if after is None else proof_tail(
                    self.store, stream_id, final=final, ends=ends, limit=500, after_daemon_seq=after,
                )
            )
            result = await (
                asyncio.wait_for(read, timeout=max(0.001, float(timeout_s)))
                if timeout_s is not None else read
            )
        except asyncio.TimeoutError:
            return "unreachable", [], "event_store_timeout"
        except RuntimeError as exc:
            return "unreachable", [], str(exc)
        except Exception as exc:  # noqa: BLE001 - proof failure remains pending
            return "unreachable", [], f"event_store_error:{exc}"
        return "reachable", result, ""

    async def _events(
        self, stream_id: str, *, after: int, decide: Callable[[list[dict]], EventProof],
        timeout_s: float | None = None, final: bool = True,
    ) -> EventProof:
        """What `decide` makes of the rows after `after`."""
        def rows(events: Any) -> list[dict]:
            # UI projection can expose an unproven native TELL as literal USER.
            # That display choice must not promote its transport proof eligibility.
            return (
                [
                    {**event, "kind": "TELL"}
                    if event.get("kind") == "USER" and isinstance(event.get("raw"), dict)
                       and event["raw"].get("input_source_kind") == "TELL" else event
                    for event in events
                    if isinstance(event, dict) and self._seq(event) > after
                ]
                if isinstance(events, list) else []
            )
        state, events, reason = await self._read(
            stream_id, after=after, timeout_s=timeout_s, final=final,
            ends=lambda events: _ends_wait(decide(rows(events))))
        if state != "reachable":
            return EventProof("unreachable", stream_id, after, reason=reason)
        return decide(rows(events))

    async def watermark(self, stream_id: str) -> EventWatermark:
        """Take one watermark snapshot.

        This deliberately remains one-shot: callers and tests use it when a
        single pre-action read is the contract.  Retry-capable action paths use
        :meth:`wait_for_watermark` below.
        """
        return await self._watermark(stream_id)

    async def _watermark(self, stream_id: str, *, timeout_s: float | None = None) -> EventWatermark:
        state, sequence, reason = await self._read(stream_id, after=None, timeout_s=timeout_s)
        if state != "reachable":
            return EventWatermark(stream_id, 0, "unreachable", reason)
        return EventWatermark(stream_id, sequence, "reachable")

    async def wait_for_watermark(
        self,
        stream_id: str,
        *,
        timeout_s: float = PROOF_FAST_WAIT_S,
        absolute_deadline: float | None = None,
    ) -> EventWatermark:
        """Retry the pre-action snapshot inside one absolute deadline.

        A watermark is captured before the side effect.  A transient read
        failure therefore gets a small bounded recovery window, but the
        operation never extends its deadline or fabricates a watermark after
        the action.  Every retry passes the remaining budget to the reader.
        """
        start = time.monotonic()
        deadline = start + max(0.0, float(timeout_s))
        if absolute_deadline is not None:
            deadline = min(deadline, float(absolute_deadline))
        last = EventWatermark(stream_id, 0, "unreachable", "watermark_deadline_expired")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return last
            last = await self._watermark(stream_id, timeout_s=remaining)
            if last.state == "reachable":
                return last
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return last
            await asyncio.sleep(min(PROOF_POLL_S, remaining))

    async def lookup(
        self,
        stream_id: str,
        *,
        expected_text: str,
        watermark: EventWatermark,
        timeout_s: float | None = None,
        final: bool = True,
    ) -> EventProof:
        if watermark.stream_id != stream_id:
            return EventProof("unreachable", stream_id, watermark.daemon_seq, reason="watermark_stream_mismatch")
        if watermark.state != "reachable":
            return EventProof(
                "unreachable", stream_id, watermark.daemon_seq,
                reason=watermark.reason or "event_watermark_unreachable",
            )
        return await self._events(
            stream_id, after=watermark.daemon_seq, timeout_s=timeout_s, final=final,
            decide=lambda events: self._decide(events, stream_id, expected_text, watermark),
        )

    def _decide(
        self, events: list[dict], stream_id: str, expected_text: str, watermark: EventWatermark,
    ) -> EventProof:
        system_matches = [event for event in events
            if self._seq(event) > watermark.daemon_seq
            and str(event.get("stream_id") or stream_id) == stream_id
            and system_submission_matches(event, expected_text)]
        if len(system_matches) > 1:
            return EventProof("rejected", stream_id, watermark.daemon_seq,
                              reason="system_event_not_exactly_once")
        if system_matches:
            event = system_matches[0]
            return EventProof("proven", stream_id, watermark.daemon_seq,
                              event_id=self._seq(event),
                              event_ts=str(event.get("timestamp") or "") or None)
        for event in events:
            event_id = self._seq(event)
            if (
                event_id > watermark.daemon_seq
                and str(event.get("stream_id") or stream_id) == stream_id
                and (
                    event.get("kind") == "USER" or (
                        event.get("kind") == "TELL"
                        and isinstance((event.get("raw") or {}).get("peer_wire_text"), str)
                    )
                )
                and submission_text_matches(event, expected_text)
            ):
                return EventProof(
                    "proven",
                    stream_id,
                    watermark.daemon_seq,
                    event_id=event_id,
                    event_ts=str(event.get("timestamp") or "") or None,
                )
        return EventProof("pending", stream_id, watermark.daemon_seq)

    async def wait(
        self,
        stream_id: str,
        *,
        expected_text: str,
        watermark: EventWatermark,
        timeout_s: float,
    ) -> EventProof:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        observed = EventProof("pending", stream_id, watermark.daemon_seq)
        if watermark.state != "reachable":
            return await self.lookup(
                stream_id,
                expected_text=expected_text,
                watermark=watermark,
            )
        # The commit signal is only a faster wake; the poll stays the fallback.
        wake = self.proof_wake
        seen = wake.subscribe(stream_id) if wake is not None else None
        final = True
        try:
            while True:
                remaining = deadline - time.monotonic()
                # Only the writer's answer may leave the prompt unproved.
                if remaining <= 0 and final:
                    return observed
                final = remaining <= PROOF_WRITER_RESERVE_S
                observed = await self.lookup(
                    stream_id,
                    expected_text=expected_text,
                    watermark=watermark,
                    timeout_s=remaining if remaining > 0 else PROOF_WRITER_RESERVE_S,
                    final=final,
                )
                if _ends_wait(observed):
                    return observed
                if time.monotonic() >= deadline and final:
                    return observed
                step = min(PROOF_POLL_S, max(0.0, deadline - time.monotonic()))
                if seen is None:
                    await asyncio.sleep(step)
                else:
                    seen = await wake.wait(stream_id, seen, step)
        finally:
            if seen is not None:
                wake.unsubscribe(stream_id)

    async def wait_for_initial_user_event(
        self, stream_id: str, *, expected_text: str, timeout_s: float,
    ) -> EventProof:
        """Confirm a native initial prompt from exactly one matching USER or TELL event.

        A newly admitted stream has a generation-fenced event tail, so native
        argv delivery needs no pre-action watermark, pane needle, or paste
        recovery. The complete staged prompt must occur exactly once; unrelated
        provider-injected USER context does not participate in that proof.
        """
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        observed = EventProof("pending", stream_id, 0)
        final = True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 and final:
                return observed
            final = remaining <= PROOF_WRITER_RESERVE_S
            observed = await self._events(
                stream_id, after=0, timeout_s=remaining if remaining > 0 else PROOF_WRITER_RESERVE_S, final=final,
                decide=lambda events: self._decide_initial(events, stream_id, expected_text),
            )
            if _ends_wait(observed):
                return observed
            await asyncio.sleep(min(PROOF_POLL_S, max(0.0, deadline - time.monotonic())))

    def _decide_initial(self, events: list[dict], stream_id: str, expected_text: str) -> EventProof:
        # Native argv delivery is a literal payload contract. Unlike the legacy
        # post-paste proof, it must not normalize whitespace, line endings, or
        # any other bytes before confirming Codex's first USER event.
        user_events = [
            event for event in events
            if str(event.get("stream_id") or stream_id) == stream_id
            and str(event.get("kind") or "") in {"USER", "TELL"}
        ]
        if user_events:
            matching_events = [
                event for event in user_events
                if (
                    (event.get("raw") or {}).get("peer_wire_text")
                    if event.get("kind") == "TELL" else event.get("text")
                ) == expected_text
            ]
            if not matching_events:
                first = user_events[0]
                return EventProof(
                    "rejected", stream_id, 0,
                    event_id=self._seq(first),
                    event_ts=str(first.get("timestamp") or "") or None,
                    reason="initial_user_event_mismatch",
                )
            elif len(matching_events) != 1:
                first = matching_events[0]
                return EventProof(
                    "rejected", stream_id, 0,
                    event_id=self._seq(first),
                    event_ts=str(first.get("timestamp") or "") or None,
                    reason="initial_user_event_not_exactly_once",
                )
            else:
                first = matching_events[0]
                return EventProof(
                    "proven", stream_id, 0,
                    event_id=self._seq(first),
                    event_ts=str(first.get("timestamp") or "") or None,
                )
        else:
            return EventProof("pending", stream_id, 0)
