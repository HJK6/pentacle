"""The owner gives the assistant another model.

One successor starts with the saved instructions and a handover. The chat moves to it as the first step of the
managed handoff (handoff.py), so a start that fails leaves the present assistant untouched. New messages wait in
their order meanwhile. Messages that the old assistant left unanswered follow the chat.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import handoff as handoffs
import store_host_transfer
import thread_replace
from _shared.spawn_profiles import SpawnProfileError, resolve_fresh_spawn
from sessions import VerbError

log = logging.getLogger("chat_streamd_v2.assistant_model")
UNAVAILABLE = "assistant_model_unavailable"
BUSY = "assistant_model_busy"
CHANGING = "assistant_model_changing"
UNCONFIRMED = "assistant_model_unconfirmed"
FAILED = "assistant_model_failed"
IDLE_WAIT = timedelta(minutes=10)
START_WAIT = timedelta(minutes=10)
FRESH = timedelta(seconds=60)
MESSAGES, TEXT = 20, 1500


class AssistantModel:
    def __init__(self, server):
        self.server, self.store, self.sessions = server, server.store, server.sessions
        self.composite, self.ctl = server.assistant_composite, server.spawnctl
        self.ctl.assistant_model = self
        self.change = None
        self._task = None
        self._unsettled = True

    # -- the verb ---------------------------------------------------------------

    async def request(self, msg, auth):
        """Without a choice the present model. With one the change starts and its state is read the same way."""
        operator = auth.get("operator_authenticated") is True
        if not (operator or auth.get("token_verified")):
            raise VerbError("assistant_model_unauthorized", "assistant.model requires authenticated access")
        binding, seat = await self._bound()
        # The assistant itself may order it too, because its owner can ask for it in the chat.
        own = not operator and (auth.get("stream_id"), auth.get("session_generation")) == (
            binding["stream_id"], binding["generation"])
        if msg.get("choice") is not None:
            if not (operator or own):
                raise VerbError("assistant_model_unauthorized", "Only the owner or the assistant changes this model")
            self._begin(binding, seat, self._target(msg["choice"], seat["host"]), auth)
        shown = dict(self.change) if self.change else None
        if shown:
            shown["elapsed_ms"] = int(((shown.pop("ended") or time.monotonic()) - shown.pop("began")) * 1000)
        return dict(type="assistant.model.ok", stream_id=binding["stream_id"], **_tuple(seat), change=shown, own=own)

    async def _bound(self):
        composite = self.composite
        if composite is None or not composite.enabled or not composite.config.direct_primary:
            raise VerbError(UNAVAILABLE, "This service has no assistant")
        try:
            binding = await composite.binding()
        except ValueError as exc:
            raise VerbError(UNAVAILABLE, str(exc)) from exc
        host, _, name = binding["stream_id"].partition(":")
        seat = await self.store.fetch_session(host, name)
        if not seat or seat["session_generation"] != binding["generation"]:
            raise VerbError(UNAVAILABLE, "The assistant is not running")
        return binding, seat

    @staticmethod
    def _target(choice, host):
        parts = choice.split("/") if isinstance(choice, str) else []
        if len(parts) != 3 or not all(part and part == part.strip() for part in parts):
            raise VerbError("assistant_model_invalid", "Name provider/model/effort")
        try:
            resolved = resolve_fresh_spawn(provider=parts[0], model=parts[1], effort=parts[2], host=host)
        except SpawnProfileError as exc:
            raise VerbError(exc.code, str(exc)) from exc
        return {key: resolved[key] for key in ("provider", "model", "effort")}

    def _begin(self, binding, seat, target, auth):
        if self._task is not None and not self._task.done():
            if self.change["target"] != target:
                raise VerbError(CHANGING, "The model of the assistant is already changing")
            return
        if _tuple(seat) == target:
            self.change = None
            return
        if seat["status"] != "open" or seat.get("presumed_dead_at") or seat.get("bootstrap_state") != "ready":
            raise VerbError(UNAVAILABLE, "The assistant is not running")
        self.change = dict(state="waiting", target=target, began=time.monotonic(), ended=None)
        owner = {key: auth[key] for key in ("operator_authenticated", "operator_principal", "token_verified", "stream_id",
                                            "session_generation") if key in auth}
        if not owner.get("operator_authenticated"):
            owner["service_authenticated"] = True  # The service carries the order out after the assistant's turn.
        self._task = asyncio.create_task(self._run(binding, seat, target, owner), name="assistant-model")

    # -- one change ---------------------------------------------------------------

    async def _run(self, binding, seat, target, owner):
        try:
            # The one worker that hands messages to the assistant waits for this lock, so new ones keep their order.
            async with self.composite._worker_lock:
                await self._idle(binding)
                self.change["state"] = "starting"
                await self._replace(binding, seat, target, owner)
            self._end("complete")
        except asyncio.CancelledError:
            raise
        except VerbError as exc:
            self._unsettled = exc.code == UNCONFIRMED
            self._end("failed", error=exc.code)
        except Exception:  # noqa: BLE001 - the present assistant keeps the chat unless the handoff moved it
            self._unsettled = True
            log.exception("assistant model change failed source=%s", binding["stream_id"])
            self._end("failed", error=FAILED)
        finally:
            self.composite.wake_route_worker()

    def _end(self, state, **facts):
        self.change.update(facts, state=state, ended=time.monotonic())

    async def _idle(self, binding):
        """Let the current turn end. A message that was just handed over still starts one."""
        source, generation = binding["stream_id"], binding["generation"]
        observer, quiet, end = self.composite.turn_observer, 0, time.monotonic() + IDLE_WAIT.total_seconds()

        def handed_over(conn):
            since = (datetime.now(timezone.utc) - FRESH).isoformat(timespec="microseconds").replace("+00:00", "Z")
            return conn.execute(
                "SELECT 1 FROM v2_assistant_composite_routes WHERE stream_id=? AND route_target=? "
                "AND route_target_generation=? AND routing_state='resolved' "
                "AND delivery_state IN ('intent','committed_pending') AND updated_at>?",
                (self.composite.config.stream_id, source, generation, since)).fetchone()

        while quiet < 3:
            if time.monotonic() >= end:
                raise VerbError(BUSY, "The assistant is still working")
            working = (observer is not None and observer.current_turn_started_ms(source, generation) is not None
                       or (self.sessions.get(source) or {}).get("working"))
            try:
                quiet = 0 if working or await self.store.read_feature(handed_over) else quiet + 1
            except TimeoutError:
                quiet = 0
            await asyncio.sleep(0.5)

    async def _replace(self, binding, seat, target, owner):
        source, generation = binding["stream_id"], binding["generation"]
        if (await self.composite.binding())["generation"] != generation:
            raise VerbError(CHANGING, "Another agent took the assistant over")
        folder = await self.sessions.tmux.session_path(seat["session_name"])
        if not folder:
            raise VerbError(UNAVAILABLE, "The assistant is not running")
        await self._tidy()
        instructions = self._instructions(folder)
        self.change["instructions"] = instructions is not None
        key = "assistant-model:" + uuid.uuid4().hex
        claim_of = dict(source_stream=source, source_generation=generation, spawn_key=key)
        refused = None
        try:
            await self.ctl.spawn({
                "type": "spawn", "host": seat["host"], **target, "role": seat["role"], "cwd": folder,
                "title": seat["title"], "handoff": True, "handoff_from_stream_id": source,
                "confirm_model_change": True, "_handoff_source_generation": generation, "_assistant_model": True,
                "request_id": key, "idempotency_key": key, "_auth_context": owner,
                "initial_prompt": await self._first_input(instructions)}, self.sessions.local_host)
        except VerbError as exc:
            refused = exc
        end = time.monotonic() + START_WAIT.total_seconds()
        while True:
            claim = await self.store.submit(lambda conn: thread_replace._claim(conn, claim_of))
            if claim is None:
                raise refused or VerbError(FAILED, "The start left no record")
            successor = f"{claim['host']}:{claim['session_name']}"
            if claim["state"] == "failed" and claim["status"] != "open":
                await self._release(claim_of, claim)
                raise VerbError((claim["reason"] or "spawn_failed").partition(":")[0], "The new assistant did not start")
            if claim["state"] == "delivered":
                receipt = handoffs.public(await self.store.get_spawn_outcome(claim["host"], claim["session_name"]))
                if handoffs.unfinished(receipt):
                    receipt = await handoffs.recover(self.ctl, receipt)
                moved = receipt["steps"].get("assistant") == "done"
                if receipt["state"] == "complete":
                    return
                if receipt.get("recovery") == "manual":
                    if moved:  # The chat has its new assistant. Only the rest of the old one is left for the owner.
                        self.change["left_open"] = source
                        return
                    await self._close(claim_of, claim, successor, receipt)
                    raise VerbError(receipt.get("error_code") or FAILED, "The new assistant could not take over")
            if time.monotonic() >= end:
                raise VerbError(UNCONFIRMED, f"The start of {successor} is not confirmed")
            await asyncio.sleep(0.5)

    async def tick(self):
        """After a restart: a start that the stop cut off has no owner any more. The present assistant keeps the chat."""
        if self._unsettled and (self._task is None or self._task.done()):
            self._unsettled = await self._tidy()

    async def _tidy(self):
        """Close and forget a successor of the present assistant that never got the chat. True while one still settles."""
        def left(conn):
            return [dict(row) for row in conn.execute("""SELECT h.*, s.status, EXISTS (SELECT 1 FROM v2_stream_reservations r
                WHERE r.host=h.host AND r.session_name=h.session_name) AS starting FROM v2_handoff_successors h
                LEFT JOIN sessions s USING(host,session_name) WHERE h.idempotency_key LIKE 'assistant-model:%'
                AND h.source_stream_id=? AND h.source_generation=?""", (binding["stream_id"], binding["generation"]))]

        waiting, binding = False, await self.composite.binding()
        for claim in await self.store.read_feature(left):
            successor = f"{claim['host']}:{claim['session_name']}"
            outcome = await self.store.get_spawn_outcome(claim["host"], claim["session_name"])
            receipt = handoffs.public(outcome) if outcome else None
            if claim["starting"] or receipt and handoffs.unfinished(receipt):
                waiting = True
                continue
            claim_of = dict(source_stream=claim["source_stream_id"], source_generation=claim["source_generation"])
            if claim["status"] == "open":
                await self._close(claim_of, claim, successor, receipt or {})
                log.info("assistant model change ended by a restart successor=%s", successor)
            else:
                await self._release(claim_of, claim)
        return waiting

    async def _release(self, claim_of, claim):
        """This attempt moved nothing and its seat is gone. The same assistant may be replaced again."""
        def write(conn):
            with conn:
                thread_replace._release(conn, claim_of, claim["host"], claim["session_name"])
        await self.store.submit(write)

    async def _close(self, claim_of, claim, successor, receipt):
        await self.sessions.close(claim["host"], claim["session_name"], receipt.get("error_code") or FAILED,
                                  close_kind="spawn_rollback", expected_generation=claim["successor_generation"])
        seat = await self.store.fetch_session(claim["host"], claim["session_name"])
        if seat and seat["status"] == "open":
            raise VerbError(UNCONFIRMED, f"{successor} could not be closed")
        await self._release(claim_of, claim)

    # -- what the new assistant knows -----------------------------------------------

    @staticmethod
    def _instructions(folder):
        """The file that the setup named, as it is today. None for an assistant that was set up another way."""
        receipt = Path(folder) / "assistant-receipt.json"
        if not receipt.is_file():
            return None
        try:
            text = Path(json.loads(receipt.read_text(encoding="utf-8"))["instructions_file"]).read_text(encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise VerbError("assistant_instructions_unavailable", "The saved instructions cannot be read") from exc
        if not text.strip():
            raise VerbError("assistant_instructions_unavailable", "The saved instructions are empty")
        return text

    async def _first_input(self, instructions):
        stream, name = self.composite.config.stream_id, self.composite.config.title
        open_messages = set(await self.store.read_feature(lambda conn: [row[0] for row in conn.execute(
            "SELECT r.input_identity FROM v2_assistant_composite_routes r WHERE r.stream_id=? AND NOT EXISTS ("
            "SELECT 1 FROM v2_assistant_composite_publications p WHERE p.stream_id=r.stream_id "
            "AND p.reply_to_message_id=r.input_identity)", (stream,))]))
        lines = []
        for event in reversed(await self.store.fetch_session_event_tail(stream, limit=200)):
            raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
            text, kind = str(event.get("text") or "").strip(), event.get("kind")
            if (not text or kind not in ("USER", "ASSIST_TEXT")
                    or kind == "USER" and (raw.get("input_identity") or event.get("message_id")) in open_messages):
                continue  # An open message follows as work.
            lines.append(f"{'Operator' if kind == 'USER' else name} ({event.get('timestamp')}): "
                         f"{text[:TEXT]}{'…' if len(text) > TEXT else ''}")
            if len(lines) == MESSAGES:
                break
        return "\n\n".join(filter(None, (
            instructions,
            f"You are {name}, the assistant of this Pentacle installation, and you take over from an earlier agent on another "
            "model. The chat, its open messages and the follow-ups are yours. Open messages reach you again after this "
            "one. Do not answer the messages below again.",
            lines and "Latest messages of the chat, oldest first:\n" + "\n".join(reversed(lines)),
            "Run agent-orch assistant brief for open promises, questions and work. Then wait for the next message.")))

    # -- the handoff's step -----------------------------------------------------------

    async def move(self, receipt):
        """Bind the chat to the successor and give it every unanswered message. Repeating it changes nothing."""
        composite = self.composite
        env, name = composite._env_binding(), composite.env_config.name
        source = receipt["predecessor"], receipt["source_generation"]
        successor = receipt["successor"], receipt["successor_generation"]
        binding = await self.store.get_assistant_binding(env_binding=env, name=name)
        bound = binding["stream_id"], binding["generation"]
        if bound not in (source, successor):
            raise handoffs.Stop("assistant_model_superseded")
        if bound == source:
            try:
                await self.store.rebind_assistant(
                    env_binding=env, name=name, actor_stream_id=successor[0], actor_generation=successor[1],
                    target_stream_id=successor[0], target_generation=successor[1],
                    request_id=receipt["key"], expected_revision=binding["revision"])
            except ValueError as exc:
                raise handoffs.Stop(str(exc)) from exc

        def carry(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                store_host_transfer.move_unanswered(conn, receipt["key"], composite.config.stream_id, *source, *successor)

        await self.store.submit(carry)

    async def moved(self, receipt):
        """After the handoff released its locks: publish the new assistant and deliver what followed the chat."""
        composite = self.composite
        binding = await composite.load_binding()
        if (binding["stream_id"], binding["generation"]) != (receipt["successor"], receipt["successor_generation"]):
            return
        if composite.broadcast is not None:
            await composite.broadcast({"type": "assistant.binding.changed", **binding})
        if composite.work_lanes_changed is not None:
            await composite.work_lanes_changed()
        await self.server._flush_composite_tells(composite)
        for route in await self.store.submit(lambda conn: store_host_transfer.carried_routes_pending(
                conn, receipt["key"], receipt["successor"], receipt["successor_generation"], composite.config.stream_id)):
            await composite.redeliver_carried(route)
        composite.wake_route_worker()


def _tuple(seat):
    return dict(provider=seat["provider"], model=seat["effective_model"], effort=seat["effective_effort"])
