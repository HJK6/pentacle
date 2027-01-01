"""v2 routing-integrity observation and alerting."""

from __future__ import annotations

from contextlib import asynccontextmanager
import functools
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

SERVICES_ROOT = str(Path(__file__).resolve().parents[1])
if SERVICES_ROOT not in sys.path:
    sys.path.insert(0, SERVICES_ROOT)

from _shared.spawn_profiles import canonical_model, register_known_ids
import agent_stop
from context_adapters import (
    _CLAUDE_MODEL_WINDOWS,
    ContextReading,
    context_fields,
    parse_claude_context,
    parse_codex_context_reading,
)
from inventory import InventoryEmitter
from store_routing import advance_hook_position, read_hook_position
from store_specs import normalize_spec_ids, session_row_conn

register_known_ids("claude", _CLAUDE_MODEL_WINDOWS)

log = logging.getLogger("chat_streamd_v2.routing_integrity")


MAX_CLAUDE_TUPLE_CACHE = 1024
ROUTING_PAGE_LIMIT = 64
CONSUMER = "routing_integrity"
#: The Claude runs with stored events after their position. A closed one only for CLOSED_S, or the first pass would read
#: every run there ever was. idx_session_event_tail_stream_event answers the last part for each.
BEHIND = """SELECT s.host || ':' || s.session_name FROM sessions s LEFT JOIN v2_hook_positions p ON p.consumer=?
    AND p.stream_id=s.host || ':' || s.session_name AND p.session_created_at=s.created_at
    WHERE s.provider='claude' AND (s.status='open' OR s.closed_at>=?) AND EXISTS (SELECT 1 FROM session_event_tail t
    WHERE t.stream_id=s.host || ':' || s.session_name AND t.session_created_at=s.created_at
    AND t.event_id>COALESCE(p.position,0))"""
CLOSED_S = 24 * 3600


async def overlay_inventory_episode(store: Any, sid: str, row: dict[str, Any]) -> None:
    """Show an open routing mismatch on an inventory row rebuilt from the store."""
    episode = await store.routing_integrity_episode(sid)
    if isinstance(episode, dict) and episode.get("stop_cause"):
        row.update(agent_stop.overlay(None if episode.get("lifted_at") else episode))
    elif isinstance(episode, dict):
        row.update({
            "requested_model": episode.get("requested_model"),
            "requested_effort": episode.get("requested_effort"),
            "effective_model": episode.get("effective_model"),
            "effective_effort": episode.get("effective_effort"),
            "routing_integrity": "mismatch",
            "routing_integrity_reason": episode.get("reason"),
            "routing_integrity_event_id": episode.get("episode_id"),
            "routing_integrity_updated_at": episode.get("updated_at"),
        })


def _canonical_or_self(provider: str, model: str) -> str:
    try:
        return canonical_model(provider, model)
    except Exception:  # noqa: BLE001 - an unknown observed label is evidence, not a crash
        return model


def _tuple_value(value: object) -> str:
    return str(value or "").strip().lower()


def _claude_raw(event: dict[str, Any]) -> dict[str, Any] | None:
    """The raw block of a main-thread Claude assistant event, else None."""
    raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
    if (str(event.get("provider") or "").lower() != "claude" or raw.get("is_sidechain")
            or str(event.get("kind") or "") not in {"ASSIST_TEXT", "ASSIST"}):
        return None
    return raw


def _claude_refusal(event: dict[str, Any]) -> dict[str, Any] | None:
    """The raw block with which a main-thread Claude turn was refused. It can be of any kind, also reasoning."""
    raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
    refused = str(event.get("provider") or "").lower() == "claude" and raw.get("stop_reason") == "refusal"
    return raw if refused and not raw.get("is_sidechain") else None


def _returning(value: Any):
    async def write(*_args: Any, **_kwargs: Any) -> Any:
        return value
    return write


class RoutingIntegrity:
    """Apply one provider observation through the durable v2 state machine."""

    def __init__(
        self,
        store: Any,
        sessions: Any,
        *,
        comms: Any = None,
        notify: Any = None,
        broadcast: Any = None,
        inventory_emitter: InventoryEmitter | None = None,
        assistant_backend_binding: Any = None,
        guidelines: Any = None,
    ) -> None:
        self.store = store
        self.sessions = sessions
        # Kept only for in-process constructor compatibility; R25 never uses
        # comms to route or refuse a live routing-drift observation.
        del comms
        self.notify = notify
        self.broadcast = broadcast
        self.inventory_emitter = inventory_emitter or (
            InventoryEmitter(sessions, broadcast) if callable(broadcast) else None
        )
        # A callable keeps the exception tied to the configured composite
        # backend IDs/generations, rather than changing Codex policy globally.
        self.assistant_backend_binding = assistant_backend_binding
        self.guidelines = guidelines
        self._claude_tuples: dict[str, tuple[str, tuple[str, str]]] = {}

    @asynccontextmanager
    async def _observe_guard(self):
        """Keep the caller's observation sequence inside Store's lock boundary."""
        yield

    async def observe_tuple(
        self,
        host: str,
        session_name: str,
        *,
        provider: str,
        effective: tuple[str, str] | None,
        observed_at: str | None = None,
        expected_generation: str | None = None,
    ) -> dict[str, Any] | None:
        """Compare and persist one effective tuple through its lifecycle boundary."""
        stream_id = f"{host}:{session_name}"
        kwargs = {
            "provider": provider,
            "effective": effective,
            "observed_at": observed_at,
            "expected_generation": expected_generation,
        }
        async with self.store.routing_integrity_lifecycle_lock(stream_id):
            return await self._observe_tuple_locked(host, session_name, **kwargs)

    async def observe_context(
        self,
        host: str,
        session_name: str,
        *,
        provider: str,
        reading: ContextReading,
        observed_at: str | None = None,
        expected_generation: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist one valid provider-native context measurement.

        This reuses the routing observer's lifecycle lock and session row: v2
        already has the columns and inspect/status-card projection, so no new
        protocol, queue, or background owner is needed.
        """
        stream_id = f"{host}:{session_name}"
        async with self.store.routing_integrity_lifecycle_lock(stream_id):
            return await self._observe_context_locked(
                host,
                session_name,
                provider=provider,
                reading=reading,
                observed_at=observed_at,
                expected_generation=expected_generation,
            )

    async def _observe_context_locked(
        self,
        host: str,
        session_name: str,
        *,
        provider: str,
        reading: ContextReading,
        observed_at: str | None,
        expected_generation: str | None,
        row: dict[str, Any] | None = None,
        write: Any = None,
    ) -> dict[str, Any] | None:
        async with self._observe_guard():
            row = row if row is not None else await self.store.fetch_session(host, session_name)
            if not isinstance(row, dict) or str(row.get("status") or "open") != "open":
                return None
            generation = str(row.get("created_at") or "")
            if expected_generation is not None and generation != expected_generation:
                return None
            if str(row.get("provider") or "").lower() != provider:
                return None
            try:
                bound = False
                if callable(self.assistant_backend_binding):
                    bound = bool(self.assistant_backend_binding(
                        f"{host}:{session_name}", generation,
                    ))
                tokens, window, level = context_fields(
                    provider, reading, assistant_backend=bound,
                )
            except ValueError:
                return None
            updated_at = str(observed_at or "").strip() or time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
            persisted = await (write or self.store.update_context)(
                host,
                session_name,
                expected_generation=generation,
                context_tokens=tokens,
                model_context_window=window,
                context_level=level,
                context_updated_at=updated_at,
            )
            if persisted is not None:
                stream_id = f"{host}:{session_name}"
                if self.guidelines is not None:
                    incomplete = []
                    await self.guidelines.front_desk(stream=stream_id, generation=row.get("session_generation"),
                                                     previous=row.get("context_tokens"), current=tokens,
                                                     on_incomplete=incomplete.append)
                    if incomplete:
                        persisted = {**persisted, "incomplete_effect": incomplete[0]}
                before = self.sessions.get(stream_id)
                self.sessions.apply_durable(
                    stream_id,
                    context_tokens=persisted.get("context_tokens"),
                    model_context_window=persisted.get("model_context_window"),
                    context_level=persisted.get("context_level"),
                    context_updated_at=persisted.get("context_updated_at"),
                )
                after = self.sessions.get(stream_id)
                if self.inventory_emitter is not None and any(
                    (before or {}).get(field) != (after or {}).get(field)
                    for field in (
                        "context_tokens", "model_context_window",
                        "context_level",
                    )
                ):
                    await self.inventory_emitter.emit_if_changed()
            return persisted

    async def _observe_tuple_locked(
        self,
        host: str,
        session_name: str,
        *,
        provider: str,
        effective: tuple[str, str] | None,
        observed_at: str | None = None,
        expected_generation: str | None = None,
        row: dict[str, Any] | None = None,
        write: Any = None,
    ) -> dict[str, Any] | None:
        """Compare and persist one effective tuple, including an unverified miss."""
        stream_id = f"{host}:{session_name}"
        async with self._observe_guard():
            row = row if row is not None else await self.store.fetch_session(host, session_name)
            if not isinstance(row, dict):
                return None
            generation = str(row.get("created_at") or "")
            if expected_generation is not None and generation != expected_generation:
                return None
            requested_model = _tuple_value(row.get("requested_model"))
            requested_effort = _tuple_value(row.get("requested_effort"))
            effective_model = _tuple_value(effective[0]) if effective else ""
            effective_effort = _tuple_value(effective[1]) if effective else ""

            if not requested_model or not requested_effort:
                integrity = "unverified"
                reason = "requested_model_effort_missing"
            elif not effective_model or not effective_effort:
                integrity = "unverified"
                reason = "effective_model_effort_missing"
            elif (
                _canonical_or_self(provider, requested_model),
                requested_effort,
            ) == (
                _canonical_or_self(provider, effective_model),
                effective_effort,
            ):
                integrity = "verified"
                reason = None
            else:
                integrity = "mismatch"
                reason = (
                    f"requested={requested_model}/{requested_effort};"
                    f"effective={effective_model}/{effective_effort}"
                )

            result = await (write or self.store.apply_routing_integrity)(
                host,
                session_name,
                provider=provider,
                requested_model=requested_model,
                requested_effort=requested_effort,
                effective_model=effective_model or None,
                effective_effort=effective_effort or None,
                integrity=integrity,
                reason=reason,
                observed_at=observed_at,
                expected_generation=generation,
            )
            if not result:
                return None
            if integrity == "mismatch":
                log.error("%s routing integrity mismatch %s:%s %s", provider, host, session_name, reason)
            persisted = result.get("session")
            episode = result.get("episode")
            if isinstance(persisted, dict):
                # The periodic sessions cache is retired.  Keep the live
                # inventory projection alert-only, sourced from the active
                # durable episode rather than from a sampled trust value.
                active_episode = episode if isinstance(episode, dict) else None
                self.sessions.apply_durable(
                    stream_id,
                    effective_model=persisted.get("effective_model"),
                    effective_effort=persisted.get("effective_effort"),
                    routing_integrity=("mismatch" if active_episode is not None else None),
                    routing_integrity_reason=(
                        active_episode.get("reason") if active_episode is not None else None
                    ),
                    routing_integrity_updated_at=(
                        active_episode.get("updated_at") if active_episode is not None else None
                    ),
                    routing_integrity_event_id=(
                        active_episode.get("episode_id") if active_episode is not None else None
                    ),
                )
            if integrity == "mismatch" and isinstance(episode, dict):
                if result.get("should_notify"):
                    notified = await self._notify_episode_locked(
                        episode, reason=reason or "routing_drift_detected"
                    )
                    if notified is False:
                        result["incomplete_effect"] = "routing_notification"
            return result

    async def refresh_for_report(self, stream_id: str) -> bool | None:
        """Refresh Claude's durable event source for a report-write check.

        ``None`` means this observer is not the source for the provider;
        ``False`` means no usable fresh event was available.
        """
        host, session_name = self.sessions.split(stream_id)
        row = await self.store.fetch_session(host, session_name)
        if not isinstance(row, dict):
            return None
        provider = str(row.get("provider") or "").lower()
        if provider != "claude":
            return None
        events = await self.store.fetch_session_event_tail(stream_id, limit=64)
        observed = False
        for payload in events:
            if not isinstance(payload, dict):
                continue
            raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
            has_tuple = (
                str(payload.get("provider") or "").lower() == "claude"
                and str(payload.get("kind") or "") in {"ASSIST_TEXT", "ASSIST"}
                and not raw.get("is_sidechain")
                and bool(_tuple_value(raw.get("model")))
                and bool(_tuple_value(raw.get("effort")))
            )
            if has_tuple:
                observed = True
        if events:
            await self._drain(stream_id)  # Also a refusal whose own wake is still on its way.
        return observed

    async def report_write_snapshot(
        self,
        stream_id: str,
        *,
        fresh_source: bool | None = None,
    ) -> dict[str, Any] | None:
        """Return a tuple-derived integrity decision for one report write.

        The decision is intentionally recomputed from the requested/effective
        tuple. ``routing_integrity`` is a periodic observation and is never
        consulted as the authority for this snapshot.
        """
        host, session_name = self.sessions.split(stream_id)
        row = await self.store.fetch_session(host, session_name)
        if not isinstance(row, dict):
            return None
        provider = str(row.get("provider") or "unknown").lower()
        requested_model = _tuple_value(row.get("requested_model"))
        requested_effort = _tuple_value(row.get("requested_effort"))
        effective_model = _tuple_value(row.get("effective_model"))
        effective_effort = _tuple_value(row.get("effective_effort"))

        if not requested_model or not requested_effort:
            integrity = "unverified"
            reason = "requested_model_effort_missing"
        elif not effective_model or not effective_effort:
            integrity = "unverified"
            reason = "effective_model_effort_missing"
        elif (
            _canonical_or_self(provider, requested_model), requested_effort
        ) == (
            _canonical_or_self(provider, effective_model), effective_effort
        ):
            integrity = "verified"
            reason = None
        else:
            integrity = "mismatch"
            reason = (
                f"requested={requested_model}/{requested_effort};"
                f"effective={effective_model}/{effective_effort}"
            )
        return {
            "stream_id": stream_id,
            "provider": provider,
            "generation": str(row.get("created_at") or ""),
            "session_generation": str(row.get("session_generation") or ""),
            "qualified_spec_ids": normalize_spec_ids(row.get("qualified_spec_ids")),
            "requested_model": requested_model or None,
            "requested_effort": requested_effort or None,
            "effective_model": effective_model or None,
            "effective_effort": effective_effort or None,
            "routing_integrity": integrity,
            "reason": reason,
            "fresh_source": fresh_source,
        }

    async def observe_claude_event(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Wake the stream on an eligible Claude event; durable rows after its saved position are applied."""
        if _claude_raw(payload) is None and _claude_refusal(payload) is None:
            return None
        stream_id = str(payload.get("stream_id") or "")
        if not stream_id or ":" not in stream_id:
            return None
        return await self._drain(stream_id)

    async def catch_up(self) -> None:
        """Read on wherever a position is behind: a failed write leaves it there, and no later event has to come."""
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - CLOSED_S))
        try:
            behind = await self.store.read_feature(lambda conn: [row[0] for row in conn.execute(BEHIND, (CONSUMER, since))])
        except Exception:  # noqa: BLE001 - never stops a start, and the next pass repeats it
            log.exception("routing-integrity positions not read")
            return
        for stream_id in behind:
            try:
                await self._drain(stream_id, closed=True)
            except Exception as exc:  # noqa: BLE001 - the next pass repeats it
                log.warning("routing-integrity reading failed sid=%s: %s", stream_id, exc)

    async def _drain(self, stream_id: str, *, closed: bool = False) -> dict[str, Any] | None:
        """Apply every stored event after the saved position of the current run."""
        host, session_name = stream_id.split(":", 1)
        row = await self.store.fetch_session(host, session_name)
        if not isinstance(row, dict):
            return None
        if str(row.get("status") or "open") != "open":
            # A closed generation is no longer a streamed evidence source. Drop
            # its duplicate-suppression entry so a name reopen cannot inherit it.
            self._claude_tuples.pop(stream_id, None)
            if not closed:
                return None
        async with self.store.routing_integrity_lifecycle_lock(stream_id):
            return await self._advance_locked(host, session_name, str(row.get("created_at") or ""))

    async def _advance_locked(self, host: str, session_name: str, generation: str) -> dict[str, Any] | None:
        """Apply pages after the saved position; each commits its writes, dedup tuple and position."""
        stream_id, outcome = f"{host}:{session_name}", None
        key = (CONSUMER, stream_id, generation)

        def _snapshot(conn):
            episode = conn.execute("SELECT * FROM v2_routing_integrity WHERE stream_id=?", (stream_id,))
            saved, page = read_hook_position(conn, *key, limit=ROUTING_PAGE_LIMIT)
            # A resumed run stores its transcript again. A refusal that an earlier run holds is settled.
            refused = next((raw for seq, event in page if (raw := _claude_refusal(event))
                            and not self.store.recorded_in_other_run_conn(conn, stream_id, generation, seq)), None)
            return saved, page, refused, session_row_conn(conn, host, session_name), episode.fetchone()

        while True:
            saved, page, refused, row, episode = await self.store.submit(_snapshot)
            if row is None or str(row.get("created_at") or "") != generation:
                return outcome
            last = (saved[2] if saved else {}).get("tuple")
            closed = row["status"] != "open"  # Only its refusal still counts.
            plan = []
            for _seq, event in () if closed else page:
                raw = _claude_raw(event)
                if raw is None:
                    continue
                at = str(event.get("timestamp") or "") or None
                context = parse_claude_context(raw)
                if context is not None:
                    plan.append((self._observe_context_locked, self.store.update_context,
                                 {"reading": context, "observed_at": at}))
                effective = [_tuple_value(raw.get("model")), _tuple_value(raw.get("effort"))]
                if all(effective) and effective != last:
                    last = effective
                    plan.append((self._observe_tuple_locked, self.store.apply_routing_integrity,
                                 {"effective": tuple(effective), "observed_at": at}))
            ops, staged = [], []
            for method, store_write, kwargs in plan:
                held: list = []
                await method(host, session_name, provider="claude", expected_generation=generation,
                             row=row, write=functools.partial(store_write, stage=held), **kwargs)
                if held:
                    ops.append(held[0])
                    staged.append((method, kwargs))

            def _commit(conn):
                conn.execute("BEGIN IMMEDIATE")
                with conn:
                    if advance_hook_position(conn, *key, saved, page[-1][0], {"tuple": last}):
                        results = [op(conn) for op in ops]
                        if refused is not None:
                            seen = dict(code="refusal", at=agent_stop.stamp(),
                                        native=str(refused.get("source_session_identity") or ""),
                                        model=refused.get("model") or row["effective_model"],
                                        effort=refused.get("effort") or row["effective_effort"])
                            if not closed:
                                agent_stop.store_stop(conn, row, agent_stop.REFUSAL, **seen)
                            elif not agent_stop.refused_run(conn, seen["native"], stream_id, row["session_generation"],
                                                           run_started_at=row["created_at"]):
                                agent_stop.store_closed(conn, row, **seen)
                        return results
                return None

            if refused is None:
                results = await self.store.submit(_commit) if page else []
            else:
                results = await self.store.agents.change(
                    stream_id, self.store.submit(lambda conn: (_commit(conn), agent_stop.current(conn, stream_id))))
                stop = self.store.agents.stop(stream_id)
                if stop is not None:
                    log.error("agent stopped stream=%s cause=%s reason=%s", stream_id, stop["stop_cause"], stop["reason"])
                    self.sessions.apply_durable(stream_id, **agent_stop.overlay(stop))
            if results is None:
                continue  # The position moved after the snapshot: discard this page and re-read it.
            self._claude_tuples.pop(stream_id, None)
            if last and not closed:
                self._claude_tuples[stream_id] = (generation, tuple(last))
            while len(self._claude_tuples) > MAX_CLAUDE_TUPLE_CACHE:
                self._claude_tuples.pop(next(iter(self._claude_tuples)))
            for (method, kwargs), result in zip(staged, results):
                done = await method(host, session_name, provider="claude", expected_generation=generation,
                                    row=row, write=_returning(result), **kwargs)
                if method == self._observe_context_locked and isinstance(result, dict):
                    row = {**row, "context_tokens": result.get("context_tokens")}
                if isinstance(done, dict):
                    outcome = {**done, "incomplete_effect": (outcome or {}).get("incomplete_effect")
                               or done.get("incomplete_effect")}
            if episode is not None and not episode["notified_at"] and not episode["stop_cause"] and all(
                    method != self._observe_tuple_locked for method, _ in staged):
                # A committed drift whose notice failed retries on the next observation.
                if await self._notify_episode_locked({**dict(episode), "session_generation": generation},
                                                     reason=episode["reason"] or "routing_drift_detected") is False:
                    outcome = {**(outcome or {}), "incomplete_effect": "routing_notification"}
            if len(page) < ROUTING_PAGE_LIMIT:
                return outcome

    async def _notify_episode_locked(self, episode: dict[str, Any], *, reason: str) -> bool | None:
        stream_id = str(episode.get("stream_id") or "")
        expected_generation = str(episode.get("session_generation") or "")
        if expected_generation and ":" in stream_id:
            target_host, target_name = stream_id.split(":", 1)
            target_row = await self.store.fetch_session(target_host, target_name)
            if (
                not isinstance(target_row, dict)
                or str(target_row.get("created_at") or "") != expected_generation
                or str(target_row.get("status") or "") != "open"
            ):
                return
            current_episode = await self.store.routing_integrity_episode(stream_id)
            if (
                not isinstance(current_episode, dict)
                or str(current_episode.get("episode_id") or "")
                != str(episode.get("episode_id") or "")
            ):
                return
        event = {
            "type": "routing_integrity.alert",
            "routing_integrity_event_id": str(episode.get("episode_id") or ""),
            "routing_integrity_state": "mismatch",
            "stream_id": stream_id,
            "provider": str(episode.get("provider") or ""),
            "requested": {
                "model": str(episode.get("requested_model") or ""),
                "effort": str(episode.get("requested_effort") or ""),
            },
            "effective": {
                "model": str(episode.get("effective_model") or ""),
                "effort": str(episode.get("effective_effort") or ""),
            },
            "observed_at": str(episode.get("updated_at") or episode.get("first_observed_at") or ""),
            "reason": reason,
        }
        parent = str(episode.get("parent_stream_id") or "").strip()
        event["recipient_stream_id"] = parent or "operator"
        if self.notify is None:
            return
        try:
            await self.notify.create_internal_notification(
                producer="routing_integrity",
                title="Routing-integrity drift",
                body=json.dumps(event, sort_keys=True),
                severity="warning",
                dedup_key=f"routing_integrity:{event['routing_integrity_event_id']}",
            )
        except Exception:  # noqa: BLE001 - leave the durable episode retryable
            log.exception("routing-integrity alert failed stream=%s", stream_id)
            return False
        marked = await self.store.mark_routing_integrity_notified(
            stream_id,
            str(episode.get("episode_id") or ""),
            expected_generation=expected_generation or None,
        )
        if marked and self.broadcast is not None:
            try:
                await self.broadcast(event)
            except Exception:  # noqa: BLE001 - durable card already exists
                log.exception("routing-integrity alert broadcast failed stream=%s", stream_id)
                return False
