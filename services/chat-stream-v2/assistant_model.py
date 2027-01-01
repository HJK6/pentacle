"""The owner gives the assistant another model.

One successor starts with the saved instructions and a handover. The chat moves to it as the first step of the
managed handoff (handoff.py), so a start that fails leaves the present assistant untouched. New messages wait in
their order meanwhile. Messages that the old assistant left unanswered follow the chat in the same transaction, and
the worker delivers them before any newer one, also after a restart.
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
from provider_accounts import AccountError
from sessions import VerbError
from v2_runtime import primary_assistant_name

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
AFTER = "binding", "lanes", "tells"


class AssistantModel:
    def __init__(self, server):
        self.server, self.store, self.sessions = server, server.store, server.sessions
        self.composite, self.ctl = server.assistant_composite, server.spawnctl
        self.ctl.assistant_model = self
        self.change = None
        self._task = None
        self._unsettled = True
        self._told, self._owed = None, set()
        self._clear = None  # The assistant for whom no moved message waits. Only another change moves more.
        self._waits = False  # A moved message still waits. tick wakes the worker for it.
        if self.composite is not None:
            self.composite.assistant_model = self

    # -- the verb ---------------------------------------------------------------

    def startup_refusal(self):
        if self.server.stopping or not self.server.spawn_ready.is_set():
            return VerbError(UNCONFIRMED, phase="not_started")

    async def request(self, msg, auth):
        """Without a choice the present model. With one the change starts and its state is read the same way."""
        operator = auth.get("operator_authenticated") is True and auth.get("operator_authority_source") != "stream_token"
        if not (operator or auth.get("token_verified")):
            raise VerbError("assistant_model_unauthorized", "assistant.model requires authenticated access")
        if msg.get("choice") is not None and (refusal := self.startup_refusal()):
            raise refusal
        binding, seat = await self._bound()
        # The assistant itself may order it too, because its owner can ask for it in the chat.
        own = auth.get("token_verified") is True and (auth.get("stream_id"), auth.get("session_generation")) == (
            binding["stream_id"], binding["generation"])
        if msg.get("choice") is not None:
            if not (operator or own):
                raise VerbError("assistant_model_unauthorized", "Only the owner or the assistant changes this model")
            await self._begin(binding, seat, self._target(msg["choice"], seat["host"]), auth, operator)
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

    async def _begin(self, binding, seat, target, auth, operator):
        if self._joined(target):
            return
        # A saved model is not evidence that the pane survived a computer restart.
        restart = False
        if (operator and seat["status"] == "open" and seat["host"] == self.sessions.local_host
                and self.sessions.assistant.role and seat["role"] == self.sessions.assistant.role
                and self.composite.input_death_proof):
            restart, health, _, _ = await self.composite.input_death_proof(binding["stream_id"], binding["generation"])
            if self._joined(target):  # A concurrent change must not be cleared by the live-model shortcut.
                return
            if not restart and health != "healthy":
                raise VerbError(UNAVAILABLE, "The assistant is not running")
        if _tuple(seat) == target and not restart:
            await self._confirm_current(binding)
            if self._joined(target):
                return
            self.change = None
            return
        if seat["status"] != "open" or seat.get("presumed_dead_at") or seat.get("bootstrap_state") != "ready":
            raise VerbError(UNAVAILABLE, "The assistant is not running")
        kept = ("operator_authenticated", "operator_principal") if operator else ()
        owner = {key: auth[key] for key in (*kept, "token_verified", "stream_id", "session_generation") if key in auth}
        if not operator:
            owner["service_authenticated"] = True  # The service carries the order out after the assistant's turn.
        if restart:
            seat = dict(seat, _restart=True)
        await self._known_before(binding, seat, target, owner)
        if self._joined(target):  # Another order came first meanwhile.
            return
        if refusal := self.startup_refusal():
            raise refusal
        self.change = dict(state="starting" if restart else "waiting", target=target,
                           began=time.monotonic(), ended=None)
        self._task = asyncio.create_task(self._run(binding, seat, target, owner), name="assistant-model")

    async def _confirm_current(self, binding):
        """A live pane can be either side of an interrupted change. Leave recovery to its owner."""
        seat = binding["stream_id"], binding["generation"]

        def pending(conn):
            # Before delivery the reservation is the only evidence of a start.
            if conn.execute("""SELECT 1 FROM v2_handoff_successors JOIN v2_stream_reservations USING(host,session_name)
                               WHERE source_stream_id=? AND source_generation=?""", seat).fetchone():
                return True
            for _, receipt in handoffs.candidates(conn, self.sessions.local_host):
                if seat in ((receipt.get("predecessor"), receipt.get("source_generation")),
                            (receipt.get("successor"), receipt.get("successor_generation"))):
                    return True
            return False

        try:
            if await self.store.read_feature(pending):
                raise VerbError(UNCONFIRMED)
            current = await self.composite.binding()
        except (ValueError, TimeoutError) as exc:
            raise VerbError(UNCONFIRMED) from exc
        if any(current[k] != binding[k] for k in ("stream_id", "generation", "revision")):
            raise VerbError(UNCONFIRMED)

    def _joined(self, target):
        if self._task is None or self._task.done():
            return False
        if self.change["target"] != target:
            raise VerbError(CHANGING, "The model of the assistant is already changing")
        return True

    async def _known_before(self, binding, seat, target, owner):
        """What can be known before the change is refused in the answer to the order. Nothing starts here."""
        await self._setup(seat)
        runtime = getattr(self.ctl, "account_runtime", None)
        if runtime is None or target["provider"] == "cursor":
            return
        order = await self.ctl._retain_handoff_account(self._order(binding, seat, target, owner, "assistant-model:check"))
        try:
            await runtime.choose_launch(host=seat["host"], **target, message=order)
        except AccountError as exc:
            raise VerbError(str(exc), exc.detail, **exc.context) from exc

    async def _setup(self, seat):
        restart = seat.get("_restart")
        folder = self.ctl.machine.cwd if restart else await self.sessions.tmux.session_path(seat["session_name"])
        if not folder:
            raise VerbError(UNAVAILABLE, "The assistant is not running")
        receipt = Path(folder) / "assistant-receipt.json"
        if not receipt.is_file() or (restart and receipt.is_symlink()):
            if restart:
                raise VerbError(UNAVAILABLE, "The assistant is not running")
            return folder, None
        try:
            setup = json.loads(receipt.read_text(encoding="utf-8"))
            if restart:
                # The receipt names the installation. A later durable binding can already be a successor.
                env = self.composite._env_binding()
                if (setup["protected_role_verified"] is not True or setup["bootstrap_state"] != "ready"
                        or setup["physical_host"] != seat["host"]
                        or setup["composite_stream_id"] != self.composite.config.stream_id
                        or setup["backend_stream_id"] != env["stream_id"]
                        or setup["backend_generation"] != env["generation"]
                        or Path(setup["private_workspace"]).resolve() != Path(folder).resolve()):
                    raise VerbError(UNAVAILABLE, "The assistant is not running")
            text = Path(setup["instructions_file"]).read_text(encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise VerbError("assistant_instructions_unavailable", "The saved instructions cannot be read") from exc
        if not text.strip():
            raise VerbError("assistant_instructions_unavailable", "The saved instructions are empty")
        return folder, text

    @staticmethod
    def _order(binding, seat, target, owner, key):
        return {"type": "spawn", "host": seat["host"], **target, "role": seat["role"], "title": seat["title"],
                "handoff": True, "handoff_from_stream_id": binding["stream_id"], "confirm_model_change": True,
                "_handoff_source_generation": binding["generation"], "_assistant_model": True,
                "request_id": key, "idempotency_key": key, "_auth_context": owner}

    # -- one change ---------------------------------------------------------------

    async def _run(self, binding, seat, target, owner):
        try:
            # The one worker that hands messages to the assistant waits for this lock, so new ones keep their order.
            async with self.composite._worker_lock:
                if not seat.get("_restart"):
                    await self._idle(binding)
                self.change["state"] = "starting"
                await self._replace(binding, seat, target, owner)
            self._end("complete")
        except asyncio.CancelledError:
            raise
        except VerbError as exc:
            self._unsettled = exc.code == UNCONFIRMED
            log.warning("assistant model change failed source=%s code=%s", binding["stream_id"], exc.code)
            self._end("failed", error=exc.code)
        except Exception:  # noqa: BLE001 - the present assistant keeps the chat unless the handoff moved it
            self._unsettled = True
            log.exception("assistant model change failed source=%s", binding["stream_id"])
            await self._failed(binding)
        finally:
            self.composite.wake_route_worker()

    async def _failed(self, binding):
        """Only the binding says who has the chat now."""
        try:
            now = await self.composite.binding()
        except Exception:  # noqa: BLE001 - nobody can say it at the moment
            log.exception("assistant binding unreadable")
            now = {}
        if (now.get("stream_id"), now.get("generation")) == (binding["stream_id"], binding["generation"]):
            self._end("failed", error=FAILED)
        elif now and {key: now["effective_" + key] for key in self.change["target"]} == self.change["target"]:
            self._end("complete")
        else:
            self._end("failed", error=UNCONFIRMED)

    async def _holder(self):
        binding = await self.composite.binding()
        return binding["stream_id"], binding["generation"]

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
        folder, instructions = await self._setup(seat)
        self.change["instructions"] = instructions is not None
        key = "assistant-model:" + uuid.uuid4().hex
        claim_of = dict(source_stream=source, source_generation=generation, spawn_key=key)
        refused = None
        order = self._order(binding, seat, target, owner, key)
        order.update(cwd=folder, initial_prompt=await self._first_input(instructions, same_model=_tuple(seat) == target))
        if seat.get("_restart"):
            await self._absent(source, generation)
            order["_assistant_restart_revision"] = binding["revision"]
        # A deferred handoff may still finish on a periodic pass after the startup gate opened.
        if await self._tidy():
            raise VerbError(UNCONFIRMED)
        current = await self.composite.binding()
        if any(current[k] != binding[k] for k in ("stream_id", "generation", "revision")):
            raise VerbError(CHANGING, "Another agent took the assistant over")
        if self.server.stopping:
            raise VerbError(UNCONFIRMED)
        try:
            await self.ctl.spawn(order, self.sessions.local_host)
        except VerbError as exc:
            if exc.code == UNCONFIRMED and exc.extra.get("phase") == "not_started":
                raise  # No claim to look up while the store shuts down.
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
                if receipt["state"] == "complete":
                    return
                if receipt.get("recovery") == "manual":
                    if not await self._close(claim_of, claim, successor, receipt):
                        # The chat has its new assistant. Only the rest of the old one is left for the owner.
                        self.change["left_open"] = source
                        return
                    raise VerbError(receipt.get("error_code") or FAILED, "The new assistant could not take over")
            if time.monotonic() >= end:
                raise VerbError(UNCONFIRMED, f"The start of {successor} is not confirmed")
            await asyncio.sleep(0.5)

    async def tick(self):
        """Repeat what failed after the chat moved. After a restart: a start that the stop cut off has no owner any
        more. The present assistant keeps the chat."""
        if self._task is not None and not self._task.done():
            return
        if self._owed:
            await self._settle()
        if self._waits:
            self.composite.wake_route_worker()
        if self._unsettled:
            self._unsettled = await self._tidy()

    async def _tidy(self):
        """Clean up an abandoned successor. True while either side of a handoff still settles."""
        def arriving(conn):
            # The binding can already name the successor before its reservation and handoff clear.
            seat = binding["stream_id"].split(":", 1)
            return conn.execute("SELECT 1 FROM v2_stream_reservations WHERE host=? AND session_name=? "
                                "UNION ALL SELECT 1 FROM v2_spawn_outcomes WHERE host=? AND session_name=? AND "
                                + handoffs.PENDING_SQL, (*seat, *seat)).fetchone() is not None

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
                if await self._close(claim_of, claim, successor, receipt or {}):
                    log.info("assistant model change ended by a restart successor=%s", successor)
            else:
                await self._release(claim_of, claim)
        return waiting or await self.store.read_feature(arriving)

    async def _release(self, claim_of, claim):
        """This attempt moved nothing and its seat is gone. The same assistant may be replaced again."""
        def write(conn):
            with conn:
                thread_replace._release(conn, claim_of, claim["host"], claim["session_name"])
        await self.store.submit(write)

    async def _close(self, claim_of, claim, successor, receipt):
        """False when this agent has the chat. The assistant is never closed, whatever its receipt says."""
        if await self._holder() == (successor, claim["successor_generation"]):
            return False
        await self.sessions.close(claim["host"], claim["session_name"], receipt.get("error_code") or FAILED,
                                  close_kind="spawn_rollback", expected_generation=claim["successor_generation"])
        seat = await self.store.fetch_session(claim["host"], claim["session_name"])
        if seat and seat["status"] == "open":
            raise VerbError(UNCONFIRMED, f"{successor} could not be closed")
        await self._release(claim_of, claim)
        return True

    # -- what the new assistant knows -----------------------------------------------

    async def _first_input(self, instructions, *, same_model):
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
        model = "" if same_model else " on another model"
        return "\n\n".join(filter(None, (
            instructions,
            f"You are {name}, the assistant of this Pentacle installation, and you take over from an earlier agent{model}. "
            "The chat, its open messages and the follow-ups are yours. Open messages reach you again after this "
            "one. Do not answer the messages below again.",
            lines and "Latest messages of the chat, oldest first:\n" + "\n".join(reversed(lines)),
            "Run agent-orch assistant brief for open promises, questions and work. Then wait for the next message.")))

    # -- the handoff's step -----------------------------------------------------------

    async def _absent(self, source, generation):
        gone, _, _, row = await self.composite.input_death_proof(source, generation)
        if (not gone or not row or row["status"] != "open" or not self.sessions.assistant.role
                or row["role"] != self.sessions.assistant.role):
            raise VerbError(UNAVAILABLE, "The assistant is not running")
        return row

    async def move(self, receipt):
        """Bind the chat to the successor and give it every unanswered message, both or neither. Repeating it changes
        nothing."""
        composite = self.composite
        env, name = composite._env_binding(), composite.env_config.name
        source = receipt["predecessor"], receipt["source_generation"]
        successor = receipt["successor"], receipt["successor_generation"]
        binding = await self.store.get_assistant_binding(env_binding=env, name=name)
        bound = binding["stream_id"], binding["generation"]
        if bound not in (source, successor):
            raise handoffs.Stop("assistant_model_superseded")
        if bound == successor:
            return
        # The durable order survives a stop between successor delivery and this transaction.
        revision = receipt["authorization"].get("assistant_restart_revision")
        observed = None
        if revision is not None:
            if binding["revision"] != revision:
                raise handoffs.Stop("assistant_model_superseded")
            observed = await self._absent(*source)
            await self._setup(dict(observed, _restart=True))
        try:
            done = await self.store.rebind_assistant(
                owner_restart=observed,
                env_binding=env, name=name, actor_stream_id=successor[0], actor_generation=successor[1],
                target_stream_id=successor[0], target_generation=successor[1],
                request_id=receipt["key"], expected_revision=binding["revision"],
                also=lambda conn: store_host_transfer.move_unanswered(
                    conn, receipt["key"], composite.config.stream_id, *source, *successor))
        except ValueError as exc:
            raise handoffs.Stop(str(exc)) from exc
        if done["duplicate"]:  # It moved before and somebody gave the chat back since.
            raise handoffs.Stop("assistant_model_superseded")

    async def moved(self, receipt):
        """After the handoff released its locks: publish the new assistant and wake the worker for what followed the chat."""
        successor = receipt["successor"], receipt["successor_generation"]
        try:
            if await self._holder() != successor:
                return
            if self._told != successor:
                self._told, self._owed = successor, set(AFTER)
        except Exception:  # noqa: BLE001 - what follows tells the present binding, whoever has it
            log.exception("assistant binding unreadable")
            self._owed = set(AFTER)
        await self._settle()

    async def _settle(self):
        """No part that fails holds up another one or the messages. tick repeats it."""
        composite = self.composite
        composite.wake_route_worker()
        steps = dict(zip(AFTER, (self._announce, composite.work_lanes_changed,
                                 lambda: self.server._flush_composite_tells(composite))))
        for name in AFTER:
            if name not in self._owed:
                continue
            try:
                if steps[name] is not None:
                    await steps[name]()
                self._owed.discard(name)
            except Exception:  # noqa: BLE001
                log.exception("assistant model change: %s failed", name)

    async def _announce(self):
        binding = await self.composite.load_binding()
        if self.composite.broadcast is not None:
            await self.composite.broadcast({"type": "assistant.binding.changed", **binding})

    # -- the messages that followed the chat ------------------------------------------

    async def deliver_moved(self):
        """Every message goes out in its place in the chat, whatever its state. Only the worker calls this, before it
        claims, so nobody else has a message in hand. True: the next one in line is in the queue, or nothing waits.
        False: a moved one is first and must wait."""
        # Shutdown cancels the spawn before the worker. Releasing the handoff lock must
        # not start a delivery whose outcome this service can no longer record.
        if self.change and self.change["ended"] is None and self.server.stopping:
            return False
        tried = None
        self._waits = True
        try:
            while True:
                try:
                    binding = await self.composite.binding()
                except ValueError:
                    return True  # A damaged binding. The claimed message reports it.
                route, ahead = await self._next(binding)
                if route is None:
                    self._clear = binding["stream_id"], binding["generation"]
                    self._waits = False
                    return True
                if ahead or route["route_id"] == tried:
                    return ahead == "queued"
                await self.composite._target_generation(binding["stream_id"])  # A dead one waits for its restore.
                if route["delivery_state"] != "intent":  # Only an intent can go back into the queue at an open choice.
                    route = await self.store.update_assistant_composite_route(
                        route["route_id"], routing_state="resolved", delivery_state="intent",
                        expected_dispatch_id=route["dispatch_id"], expected_delivery_state=route["delivery_state"],
                        expected_route_target=binding["stream_id"],
                        expected_route_target_generation=binding["generation"]) or route
                await self.composite.redeliver_carried(route)
                tried = route["route_id"]
        except Exception as exc:  # noqa: BLE001 - the message keeps its place
            log.warning("a moved message still waits for its delivery (%s)", type(exc).__name__)
            return False

    async def moved_before(self, claimed, binding):
        """The last look before a claimed message goes out. An unanswered look counts as an older one that waits."""
        try:
            route, _ = await self._next(binding)
            waits = route is not None and store_host_transfer.place(route) < store_host_transfer.place(claimed)
        except Exception as exc:  # noqa: BLE001 - tick looks again
            log.warning("moved messages unreadable (%s)", type(exc).__name__)
            waits = True
        if waits:
            self._waits = True
        return waits

    async def _next(self, binding):
        """The oldest moved message that waits, and what stands before it: "queued", "claimed" or None."""
        if not binding["stream_id"] or (binding["stream_id"], binding["generation"]) == self._clear:
            return None, None
        config = self.composite.config

        def read(conn):
            moved = store_host_transfer.moved_routes_pending(
                conn, config.stream_id, binding["stream_id"], binding["generation"])
            if not moved:
                return None, None
            route = moved[0]
            # Only what the worker can claim now stands before it, or the two would wait for each other.
            head = self.store._next_assistant_route(
                conn, config.stream_id, time.time(), config.name == primary_assistant_name())
            if head and store_host_transfer.place(head) < store_host_transfer.place(route):
                return route, "queued"
            # A claim of an earlier process goes back into the queue when the recovery of the messages runs.
            claimed = conn.execute(
                "SELECT created_at,route_id FROM v2_assistant_composite_routes WHERE stream_id=? "
                "AND routing_state='classifying' AND lease_owner IS NOT ?",
                (config.stream_id, self.composite._owner)).fetchall()
            return route, "claimed" if any(
                store_host_transfer.place(row) < store_host_transfer.place(route) for row in claimed) else None

        return await self.store.read_feature(read)


def _tuple(seat):
    return dict(provider=seat["provider"], model=seat["effective_model"], effort=seat["effective_effort"])
