"""Notice when a Codex agent works on another model or effort than ordered, and stop it.

The service follows each transcript with one stored byte position per session. A record that differs
from the order of the session, or a refused turn, stops the agent (agent_stop). That takes a second or
two, and nothing waits for it: input and starts ask only for the stored stop. A report ends work, so it
alone is accepted after a reading made for it."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from typing import Any, Awaitable, Callable
import uuid

import agent_stop
from codex_model_reader import Reading, read_transcript
from sessions import VerbError

log = logging.getLogger("chat_streamd_v2.codex_guard")
CONSUMER = agent_stop.READER
#: How long a report waits for its reading, from its arrival on.
WAIT_S = 10.0
#: A host that is silent this long gives no answer to a report, and later counts as not watched.
SILENT_S = 15.0
UNWATCHED_S = 120.0
UNWATCHED = "codex_guard.unwatched:"
#: Stops found so soon after the start of the service reach the desk in one list.
START_S = 60.0
TICK_S = 5.0
#: The longest reason or reference of a command.
LINE = 200


def _value(value: Any) -> str:
    return str(value or "").strip().lower()


def differs(session: dict[str, Any], model: str | None, effort: str | None) -> bool:
    """One known difference is enough. A value nobody stated is no difference."""
    from routing_integrity import _canonical_or_self

    ordered, wanted = _value(session.get("requested_model")), _value(session.get("requested_effort"))
    return bool(ordered and model and _canonical_or_self("codex", ordered) != _canonical_or_self("codex", _value(model))
                or wanted and effort and wanted != _value(effort))


class CodexGuard:
    def __init__(self, store: Any, sessions: Any, *, local_host: str, claude: Any = None) -> None:
        from routing_integrity import RoutingIntegrity

        #: The observer of Claude agents. Each pass lets it read on where a write failed.
        self.claude = claude or RoutingIntegrity(store, sessions)
        self.store = store
        self.sessions = sessions
        self.local_host = local_host
        self.agents = store.agents
        #: thread_ledger.ThreadLedger, wired by main. Only a ruling asks it, for a message of the operator.
        self.thread_ledger: Any = None
        self._began = time.monotonic()
        self._heard: dict[str, float] = {}
        self._asked: dict[str, dict[str, asyncio.Future]] = {}
        #: One reading per agent at a time, so an older one never comes after a newer one.
        self._reading: dict[str, asyncio.Lock] = {}
        #: True when more was written while the guard was reading.
        self._growing: dict[str, bool] = {}
        self._tasks: set[asyncio.Task] = set()

    async def write(self, step: Callable[[Any], Any]) -> Any:
        """Every step of the guard on the writer: it follows what the guard wrote before."""
        return await self.store.submit(step)

    # -- reading -----------------------------------------------------------

    def _record(self, conn, stream_id: str, generation: str, reading: Reading) -> dict[str, Any] | None:
        """Position, observations, stop and message in one transaction."""
        from store_specs import session_row_conn

        host, _, name = stream_id.partition(":")
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            session = session_row_conn(conn, host, name)
            if (session is None or session["session_generation"] != generation or session.get("provider") != "codex"
                    or session["status"] != "open"):
                return None
            position, state = _place(conn, stream_id, session["created_at"], reading.source)
            if state is None:
                # Nobody has read this file before, so only what it says now counts.
                state = {"source": reading.source, "changed": False, "first": True, "end": 0}
            if state["source"] != reading.source or reading.cut or reading.end < max(position, state["end"]):
                # It proves nothing any more, also when it grows again. What it says now is still noticed.
                log.warning("codex transcript is another file or shorter stream=%s", stream_id)
                position, state = 0, {"source": reading.source, "changed": True, "first": True}
            state["end"], first, items = reading.end, state["first"], []
            if reading.start <= position:
                items = [item for item in reading.items if item["position"] > position]
                items = _latest(items) if first else items
                position, state["first"] = max(position, reading.position), False
            # A resumed run goes on in the same file, but only its own records prove what it runs on.
            if state.get("seen", {}).get("generation") != generation:
                state["seen"] = {"generation": generation}
            now = agent_stop.stamp()
            model, effort = session.get("effective_model"), session.get("effective_effort")
            for item in items:
                refused = item.get("refused")
                if refused is None:
                    model, effort = item["model"] or model, item["effort"] or effort
                    state["seen"] |= {key: item[key] for key in ("model", "effort") if item[key]}
                    if not differs(session, item["model"], item["effort"]):
                        continue
                agent_stop.store_stop(conn, session, agent_stop.REFUSAL if refused else agent_stop.MODEL, code=refused,
                                      native=reading.source["session"], model=model, effort=effort, at=now,
                                      listed=first and time.monotonic() - self._began < START_S)
            if items:
                conn.execute("UPDATE sessions SET effective_model=?, effective_effort=? WHERE host=? AND session_name=?",
                             (model, effort, host, name))
            conn.execute("INSERT INTO v2_hook_positions VALUES (?,?,?,?,1,?,?) ON CONFLICT(consumer,stream_id,"
                         "session_created_at) DO UPDATE SET position=excluded.position, revision=revision+1, "
                         "state_json=excluded.state_json, updated_at=excluded.updated_at",
                         (CONSUMER, stream_id, session["created_at"], position, json.dumps(state, sort_keys=True), now))
        return {"position": position, "source": state["source"], "changed": state["changed"], "items": len(items),
                "seen": {"model", "effort"} <= state["seen"].keys(),
                "stop": agent_stop.current(conn, stream_id), "model": model, "effort": effort, "generation": generation}

    async def _apply(self, stream_id: str, generation: str, reading: Reading) -> dict[str, Any] | None:
        def record(conn):
            return self._record(conn, stream_id, generation, reading), agent_stop.current(conn, stream_id)
        result = await self.agents.change(stream_id, self.write(record))
        if result is not None and result["items"]:
            stop = result["stop"]
            if stop is not None:
                log.error("agent stopped stream=%s cause=%s reason=%s", stream_id, stop["stop_cause"], stop["reason"])
            self.sessions.apply_durable(stream_id, effective_model=result["model"], effective_effort=result["effort"],
                                        **agent_stop.overlay(stop))
        return result

    async def _row(self, stream_id: str) -> dict[str, Any] | None:
        host, _, name = stream_id.partition(":")
        return await self.store.fetch_session(host, name)

    async def _read_local(self, row: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
        """The raw end of the transcript and what is stored now. None when it cannot be read."""
        binding = row.get("observer_binding")
        known = binding.get("transcript") if isinstance(binding, dict) else None
        known = known or ({"path": row["jsonl_path"], "session_id": ""} if row.get("jsonl_path") else None)
        if known is None:
            return None
        stream_id, path, native = row["stream_id"], known["path"], str(known.get("session_id") or "")
        async with self._reading.setdefault(stream_id, asyncio.Lock()):
            start = await self.write(lambda conn: _start(conn, stream_id, row["created_at"]))
            reading = await asyncio.to_thread(read_transcript, path, start, session_id=native)
            if reading is None:
                return None
            result = await self._apply(stream_id, row["session_generation"], reading)
            if result is not None and result["position"] < reading.start:
                reading = await asyncio.to_thread(read_transcript, path, result["position"], session_id=native) or reading
                result = await self._apply(stream_id, row["session_generation"], reading)
        return None if result is None else (reading.end, result)

    # -- a report ------------------------------------------------------------

    async def before_report(self, stream_id: str, report_id: str, caller: str | None = None) -> dict[str, Any] | None:
        """What the agent has written until now is read and judged. Returns the proof for `agent_stop.gate_report`.

        `caller` is the generation that has authenticated itself, so a new run never vouches for an earlier one.
        Without a proof nothing is stored. The agent files the report again, and everything is read again."""
        row = await self._row(stream_id)
        if row is None or await self.store.get_report(report_id) is not None:
            return None
        proof = {"generation": row.get("session_generation")}
        if caller and caller != proof["generation"]:
            raise agent_stop.try_again("agent_restarted")
        if row.get("provider") != "codex":
            return proof
        if row.get("status") != "open":
            raise agent_stop.try_again("agent_not_open")
        waiting = ["transcript_not_read"]
        try:
            async with asyncio.timeout(WAIT_S):
                return proof | {"source": await self._read_all(row, waiting)}
        except TimeoutError:
            raise agent_stop.try_again(waiting[-1]) from None

    async def _read_all(self, row: dict[str, Any], waiting: list[str]) -> dict[str, Any]:
        """The source, once every record that was there at the start of this call is processed and this
        run has named a model and an effort."""
        stream_id, end = row["stream_id"], None
        while True:
            if row["host"] == self.local_host:
                read = await self._read_local(row)
            else:
                read = await self._ask(stream_id)
            if read is not None:
                end, result = read[0] if end is None else end, read[1]
                if result["generation"] != row["session_generation"]:
                    raise agent_stop.try_again("agent_restarted")
                if result["changed"]:
                    raise agent_stop.changed()
                if result["position"] >= end and result["seen"]:
                    return result["source"]
                waiting.append("transcript_partial" if result["position"] < end else "model_not_seen")
            await asyncio.sleep(0.1)
            now = await self._row(stream_id)  # Its transcript can be bound meanwhile.
            if now is None or now.get("session_generation") != row["session_generation"]:
                raise agent_stop.try_again("agent_restarted")
            row = now

    # -- other hosts -------------------------------------------------------

    def heard(self, host: str, within: float = SILENT_S) -> bool:
        return time.monotonic() - self._heard.get(host, float("-inf")) < within

    async def _ask(self, stream_id: str) -> tuple[int, dict[str, Any]]:
        """A fresh sample from the reader of that host."""
        if not self.heard(stream_id.partition(":")[0]):
            raise agent_stop.try_again("host_not_watched")
        nonce, answer = uuid.uuid4().hex, asyncio.get_running_loop().create_future()
        self._asked.setdefault(stream_id, {})[nonce] = answer
        try:
            return await answer
        finally:
            asked = self._asked[stream_id]
            del asked[nonce]
            if not asked:
                del self._asked[stream_id]

    def lost(self, host: str) -> None:
        """Its reader has another version, so it gives no answers until the right one runs."""
        self._heard.pop(host, None)

    async def admit(self, host: str, block: Any) -> dict[str, Any]:
        """The readings of one accepted push of an authenticated host, and the answer to it."""
        self._heard[host] = time.monotonic()
        places = {}
        for item in block if isinstance(block, list) else ():
            stream_id = str(item.get("stream_id") or "")
            if stream_id.partition(":")[0] != host:
                continue
            try:
                place = await self._admit_one(stream_id, item)
            except Exception:  # noqa: BLE001 - one bad reading never blocks the host
                log.exception("codex reading failed stream=%s", stream_id)
                continue
            if place is not None:
                places[stream_id] = place
        asked = {stream_id: list(nonces) for stream_id, nonces in self._asked.items()
                 if stream_id.partition(":")[0] == host}
        return {"places": places, "asked": asked}

    async def _admit_one(self, stream_id: str, item: dict[str, Any]) -> dict[str, Any] | None:
        lifecycle = await self.store.fetch_open_session_lifecycle(stream_id, pane_pid=str(item["source_pane_pid"]))
        if lifecycle is None:
            return None
        reading = Reading(item["source"], item["start"], item["position"], item["end"], item["items"], item["cut"])
        async with self._reading.setdefault(stream_id, asyncio.Lock()):
            result = await self._apply(stream_id, lifecycle["generation"], reading)
        if result is None:
            return None
        for nonce in item["answers"]:
            answer = self._asked.get(stream_id, {}).get(nonce)
            if answer is not None and not answer.done():
                answer.set_result((reading.end, result))
        return {"source": result["source"], "position": result["position"]}

    # -- the desk ----------------------------------------------------------

    def wire_handlers(self) -> dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]:
        return {"agent.stop.list": self.list_stops, "agent.stop.lift": self.lift_stop,
                "agent.stop.report": self.report_stop, "agent.stop.rule": self.rule_stop}

    @staticmethod
    def _desk(conn, message: dict[str, Any]) -> str:
        from store_lifecycle_authority import holder_is

        auth = message.get("_auth_context") or {}
        caller = str(auth.get("stream_id") or "")
        if auth.get("token_verified") is not True or not holder_is(conn, caller, auth.get("session_generation")):
            raise VerbError("agent_stop_desk_only", "Only the front desk can see, rule on and lift stops")
        return caller

    async def list_stops(self, message: dict[str, Any]) -> dict[str, Any]:
        def read(conn):
            self._desk(conn, message)
            return agent_stop.listed(conn)
        return {"type": "agent.stop.list.ok", "request_id": message.get("request_id"),
                "stops": await self.store.read_feature(read)}

    @staticmethod
    def _line(message: dict[str, Any], name: str) -> str:
        text = str(message.get(name) or "").strip()
        if not text:
            raise VerbError(f"agent_stop_{name}_required", f"Add --{name}")
        if len(text) > LINE or not text.isprintable():
            raise VerbError(f"agent_stop_{name}_invalid", f"--{name} is one line of at most {LINE} characters")
        return text

    def _reporter(self, conn, message: dict[str, Any], session: dict[str, Any] | None) -> str:
        """The desk, or the open agent that leads the reported one."""
        from thread_leads import seat_active

        auth = message.get("_auth_context") or {}
        caller = str(auth.get("stream_id") or "")
        if (auth.get("token_verified") is True and session is not None and caller and caller == session["parent_stream_id"]
                and seat_active(conn, caller, auth.get("session_generation"))):
            return caller
        try:
            return self._desk(conn, message)
        except VerbError:
            raise VerbError("agent_stop_report_unauthorized", "Only the front desk and the agent's lead can report it") from None

    async def report_stop(self, message: dict[str, Any]) -> dict[str, Any]:
        """A refusal that no record shows. An agent that is closed already has nothing left to stop."""
        from store_specs import session_row_conn

        stream_id, reason = str(message.get("stream_id") or ""), self._line(message, "reason")

        def store(conn):
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                host, _, name = stream_id.partition(":")
                session = session_row_conn(conn, host, name)
                actor = self._reporter(conn, message, session)
                if session is None:
                    raise VerbError("agent_stop_agent_unknown", f"{stream_id} is not known")
                return agent_stop.report(conn, session, actor, reason, agent_stop.stamp()), agent_stop.current(conn, stream_id)
        incident = await self.agents.change(stream_id, self.write(store))
        if (stop := self.agents.stop(stream_id)) is not None:
            self.sessions.apply_durable(stream_id, **agent_stop.overlay(stop))
        return {"type": "agent.stop.report.ok", "request_id": message.get("request_id"), "stream_id": stream_id,
                "incident": incident, "stopped": stop is not None}

    async def rule_stop(self, message: dict[str, Any]) -> dict[str, Any]:
        incident, result = str(message.get("incident") or ""), message.get("result")
        if result not in (agent_stop.CLEAN, agent_stop.REFUSED):
            raise VerbError("agent_stop_result_invalid", "The result is clean or refused")
        evidence = self._line(message, "evidence")

        def rule(conn):
            def proven(reference, thread, since):
                import thread_tags as tags
                from thread_organization import _operator_reference
                from thread_registry import canonical_thread_id

                try:
                    if self.thread_ledger is None:
                        return False
                    if _operator_reference(conn, self.thread_ledger, reference, actor,
                                           thread_id=thread and canonical_thread_id(conn, thread)):
                        said = tags.resolve(conn, "operator_message", reference) or tags.resolve(conn, "direct_message", reference)
                    else:  # An answer on a card has no message. One that an agent passed on is not the operator's.
                        with tags.open_questions(self.thread_ledger.questions_path) as cards:
                            said = tags.answer_entry(tags.question_row(cards, reference))
                        if said is None or said.author != "operator" or not said.verified_answer:
                            return False
                    return not since or said is not None and tags.instant(said.happened_at) > tags.instant(since)
                except (ValueError, OverflowError, OSError, sqlite3.Error):
                    return False
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                actor = self._desk(conn, message)
                return agent_stop.rule(conn, incident, result, evidence, actor, agent_stop.stamp(),
                                       same_work=message.get("same_work"), operator=message.get("operator"), proven=proven)
        item, error = await self.write(rule)
        if error is not None:
            raise error
        return {"type": "agent.stop.rule.ok", "request_id": message.get("request_id"), "incident": incident, "result": result,
                "stream_id": item["stream_id"], "thread_id": item["thread_id"], "ask_operator": item["ask_operator"]}

    async def lift_stop(self, message: dict[str, Any]) -> dict[str, Any]:
        """Only for a changed model. The desk names the cause it has judged, and a refusal takes its ruling."""
        stream_id, reason = str(message.get("stream_id") or ""), str(message.get("reason") or "").strip()
        if not reason:
            raise VerbError("agent_stop_reason_required", "Say why the stop ends")

        def lift(conn):
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                actor = self._desk(conn, message)
                stop = agent_stop.current(conn, stream_id)
                if stop is None:
                    raise VerbError("agent_not_stopped", f"{stream_id} is not stopped")
                if stop["stop_cause"] != message.get("cause"):
                    raise VerbError("agent_stop_changed", f"The cause is {stop['stop_cause']}")
                if stop["stop_cause"] == agent_stop.REFUSAL:
                    raise VerbError("agent_stop_rule_required",
                                    f"A refusal is not lifted. Rule on it with {agent_stop.command(stop['episode_id'])}")
                return agent_stop.lift(conn, stream_id, actor, reason, agent_stop.stamp()), None
        stop = await self.agents.change(stream_id, self.write(lift))
        self.sessions.apply_durable(stream_id, **agent_stop.overlay(None))
        return {"type": "agent.stop.lift.ok", "request_id": message.get("request_id"), "stream_id": stream_id,
                "cause": stop["stop_cause"], "episode_id": stop["episode_id"]}

    # -- service -----------------------------------------------------------

    def grown(self, stream_id: str) -> None:
        """The reader of this host saw new records. It never waits for the guard."""
        reading, self._growing[stream_id] = stream_id in self._growing, True
        if not reading:
            task = asyncio.create_task(self._follow(stream_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _follow(self, stream_id: str) -> None:
        try:
            while self._growing[stream_id]:
                self._growing[stream_id] = False
                await self.catch_up(stream_id)
        finally:
            del self._growing[stream_id]

    async def catch_up(self, stream_id: str) -> None:
        try:
            row = await self._row(stream_id)
            if row is not None and row.get("provider") == "codex" and row["host"] == self.local_host:
                await self._read_local(row)
        except Exception as exc:  # noqa: BLE001 - the next record repeats this step
            log.warning("codex reading failed stream=%s: %s", stream_id, exc)

    def _open(self, conn) -> list[str]:
        return [row[0] for row in conn.execute(
            "SELECT host || ':' || session_name FROM sessions WHERE status='open' AND provider='codex'")]

    async def catch_up_all(self) -> None:
        for stream_id in await self.write(self._open):
            if stream_id.partition(":")[0] == self.local_host:
                await self.catch_up(stream_id)

    async def run_forever(self) -> None:
        """First what was written while the service was away, then what the desk has not heard of."""
        await self.catch_up_all()
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - the next pass repeats it
                log.exception("codex guard pass failed")
            await asyncio.sleep(TICK_S)

    async def tick(self) -> None:
        await self.claude.catch_up()

        def tell(conn):
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                now = agent_stop.stamp()
                agent_stop.remember(conn)
                agent_stop.tell_recorded(conn)
                agent_stop.tell_list(conn, now)
                hosts = {stream_id.partition(":")[0] for stream_id in self._open(conn)} - {self.local_host}
                told = {row[0].removeprefix(UNWATCHED) for row in conn.execute("SELECT k FROM kv WHERE k GLOB ?", (UNWATCHED + "*",))}
                silent = {host for host in hosts if time.monotonic() - self._began >= UNWATCHED_S
                          and not self.heard(host, UNWATCHED_S)}
                for host in silent - told:
                    if agent_stop.tell(conn, {"stream_id": "", "episode_id": "", "parent_stream_id": None}, f"{host}\x1f{now}",
                                       f"Host {host} is not watched. Its reader is silent or has another version, so a "
                                       "changed model there is not noticed. Its agents go on and get their messages. Their "
                                       "reports wait until the reader answers."):
                        conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", (UNWATCHED + host, now))
                conn.executemany("DELETE FROM kv WHERE k=?", [(UNWATCHED + host,) for host in told if self.heard(host)])
        await self.write(tell)


def _place(conn, stream_id: str, birth: str, source: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
    """How far this file has been read. A resumed or restored session goes on where the earlier one was."""
    row = conn.execute("SELECT position, state_json FROM v2_hook_positions WHERE consumer=? AND stream_id=? "
                       "AND session_created_at=?", (CONSUMER, stream_id, birth)).fetchone() or conn.execute(
        "SELECT position, state_json FROM v2_hook_positions WHERE consumer=? AND json_extract(state_json,'$.source.session')=? "
        "AND json_extract(state_json,'$.source.file')=json(?) ORDER BY updated_at DESC LIMIT 1",
        (CONSUMER, source["session"], json.dumps(source["file"]))).fetchone()
    return (row[0], json.loads(row[1])) if row else (0, None)


def _start(conn, stream_id: str, birth: str) -> int:
    row = conn.execute("SELECT position FROM v2_hook_positions WHERE consumer=? AND stream_id=? AND session_created_at=?",
                       (CONSUMER, stream_id, birth)).fetchone()
    return row[0] if row else 0


def _latest(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What an agent runs on now, and a refusal only when it ended the last turn."""
    model = effort = refused = last = None
    for item in items:
        if "refused" in item:
            refused = item
            continue
        last, model, effort = item, item["model"] or model, item["effort"] or effort
        if item["turn"]:
            refused = None
    return ([{**last, "model": model, "effort": effort}] if last else []) + ([refused] if refused else [])
