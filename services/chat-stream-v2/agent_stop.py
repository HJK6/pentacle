"""One stop per agent, asked at the three places where work has an effect.

A key (`Tmux.run`), a process start (`Tmux.new_session`) and an accepted report
(`Store.put_report`) each check under the lock of the agent. Whoever stores a stop
holds the same lock until memory knows it. The lock is always the last one taken."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import json
import logging
import time
from typing import Any

import agent_refusals
from agent_refusals import MODEL, REFUSAL
from sessions import VerbError

log = logging.getLogger("chat_streamd_v2.agent_stop")
STOPPED = "agent_stopped"
#: In kv: the last row from before the table of refusals that the desk was told of.
RECORDED = "agent_stop.recorded"
#: Answers to a report of an agent. Neither stores anything.
TRY_AGAIN, NOT_ACCEPTED = "report_try_again", "report_not_accepted"
#: The reading positions of the model guard in v2_hook_positions.
READER = "codex_model"
#: Added to v2_routing_integrity, whose row is one incident of one agent.
STOP_COLUMNS = ("stop_cause", "stop_code", "stop_session", "stopped_at", "lifted_at", "lifted_by", "lift_reason")


def _refuse(code: str, text: str, **extra: Any) -> Exception:
    return VerbError(code, text, **extra)


def migrate(conn) -> None:
    have = {row[1] for row in conn.execute("PRAGMA table_info(v2_routing_integrity)")}
    for column in STOP_COLUMNS:
        if column not in have:
            conn.execute(f"ALTER TABLE v2_routing_integrity ADD COLUMN {column} TEXT")
    agent_refusals.migrate(conn)


class Agents:
    """One per store. `Tmux` asks it by stream, so every way in gets the same answer."""

    def __init__(self) -> None:
        self._submit_keys: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._stops: dict[str, dict[str, Any]] = {}
        #: codex_guard.CodexGuard, wired by main. Only a report asks it for a reading.
        self.guard: Any = None

    def load(self, conn) -> None:
        """Before the service types anything."""
        for row in conn.execute("SELECT s.host || ':' || s.session_name AS stream_id, s.submit_key_generation, "
                                "g.generation AS session_generation FROM sessions s "
                                "JOIN v2_session_generations g USING (host, session_name) WHERE s.status='open'"):
            self.opened(dict(row))
        for row in conn.execute("SELECT stream_id FROM v2_routing_integrity").fetchall():
            self.set(row[0], current(conn, row[0]))

    def opened(self, row: dict[str, Any] | None) -> None:
        """Take over a session row after its transaction, at the start of the service or a new session."""
        if row is None:
            return
        stream_id, key = row["stream_id"], row.get("submit_key_generation")
        # An older service can reopen the name without this column. Its agent has only Enter.
        if key and key == row.get("session_generation"):
            self._submit_keys[stream_id] = "F12"
        else:
            self._submit_keys.pop(stream_id, None)

    def submit_key(self, stream_id: str) -> str:
        return self._submit_keys.get(stream_id, "Enter")

    def lock(self, stream_id: str) -> asyncio.Lock:
        return self._locks.setdefault(stream_id, asyncio.Lock())

    async def change(self, stream_id: str, write, then=None) -> Any:
        """Store and take over in one step. `write` is a call of the store that has not started yet and
        returns its result with the stop in force after it. `then` gets the result under the same lock.

        The store commits also when the caller goes away, so memory follows it then as well."""
        from sessions import _finish_despite_cancel

        async def whole():
            async with self.lock(stream_id):
                result, stop = await write
                self.set(stream_id, stop)
                if then is not None:
                    then(result)
            return result
        return await _finish_despite_cancel(whole())

    def set(self, stream_id: str, stop: dict[str, Any] | None) -> None:
        """Only in `change`, or before the service serves."""
        if stop is None:
            self._stops.pop(stream_id, None)
        else:
            self._stops[stream_id] = stop

    def stop(self, stream_id: str) -> dict[str, Any] | None:
        return self._stops.get(stream_id)

    def check(self, stream_id: str) -> None:
        stop = self._stops.get(stream_id)
        if stop is not None:
            raise _refuse(STOPPED, describe(stop), phase="not_started", stopped_stream_id=stream_id,
                          stop_cause=stop["stop_cause"])

    @asynccontextmanager
    async def acting(self, *stream_ids: str):
        """Check and effect in one step, for one agent or for all a start depends on."""
        ordered = sorted(set(filter(None, stream_ids)))
        taken: list[asyncio.Lock] = []
        try:
            for stream_id in ordered:
                lock = self.lock(stream_id)
                await lock.acquire()
                taken.append(lock)
            for stream_id in ordered:
                self.check(stream_id)
            yield
        finally:
            for lock in reversed(taken):
                lock.release()


def describe(stop: dict[str, Any]) -> str:
    if stop["stop_cause"] == REFUSAL:
        cause = "The provider refused a turn of this agent"
    else:
        cause = (f"This agent worked on {stop['effective_model']}/{stop['effective_effort'] or 'unknown'} "
                 f"instead of {stop['requested_model']}/{stop['requested_effort'] or 'unknown'}")
    return f"{cause}. It is stopped. The front desk can lift the stop or replace the agent."


def overlay(stop: dict[str, Any] | None) -> dict[str, Any]:
    """How the session list shows the stop."""
    if stop is None:
        return dict.fromkeys(("routing_integrity", "routing_integrity_reason", "routing_integrity_updated_at",
                              "routing_integrity_event_id"))
    return {"routing_integrity": "mismatch" if stop["stop_cause"] == MODEL else "stopped",
            "routing_integrity_reason": stop["reason"], "routing_integrity_updated_at": stop["updated_at"],
            "routing_integrity_event_id": stop["episode_id"]}


def current(conn, stream_id: str) -> dict[str, Any] | None:
    """The stop in force for this name, or None."""
    row = conn.execute("SELECT * FROM v2_routing_integrity WHERE stream_id=? AND stop_cause IS NOT NULL "
                       "AND lifted_at IS NULL", (stream_id,)).fetchone()
    return None if row is None else dict(row)


def _audit(conn, stop: dict[str, Any], event: str, actor: str, reason: str, at: str, *, once: str = "", **facts: Any) -> bool:
    """False when this row is there already. `once` names what makes it one row, otherwise its cause and time do."""
    metadata = {key: stop.get(key) for key in ("requested_model", "requested_effort", "effective_model",
                                               "effective_effort", "stop_cause", "stop_code", "stop_session")}
    metadata |= {key: stop[key] for key in ("thread_id", "stop_generation") if key in stop} | facts
    digest = hashlib.sha256("\x1f".join((stop["episode_id"], event, once or f"{stop['stop_cause']}\x1f{at}")).encode()).hexdigest()[:24]
    return conn.execute("INSERT OR IGNORE INTO v2_routing_integrity_audit (audit_id,stream_id,episode_id,event_type,actor,"
                        "reason,metadata,created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (f"agent-stop-{digest}", stop["stream_id"], stop["episode_id"], event, actor, reason,
                         json.dumps(metadata, sort_keys=True), at)).rowcount == 1


# -- refusals and their rulings --------------------------------------------


class ThreadNotRead(VerbError, ValueError):
    """Nobody can say now to which thread a refusal belongs, so it can be any."""

    def __init__(self, stream_id: str) -> None:
        super().__init__("agent_stop_thread_not_read", f"The thread of the refused agent {stream_id} cannot be read now. Until "
                         "it can, no thread gets another agent. Nothing was changed. Try again.")


def refusals(conn) -> dict[str, dict[str, Any]]:
    """Every refusal by its incident, the oldest first. It stays after the agent is closed.

    One that an earlier version lifted is left out: that agent was cleared to go on. One in force counts also without a row."""
    found = {row["incident"]: dict(row) for row in conn.execute("SELECT * FROM v2_agent_refusals WHERE lift IS NULL ORDER BY number")}
    return found | {stop["episode_id"]: dict.fromkeys(agent_refusals.OPTIONAL) | agent_refusals.of_stop(stop)
                    for stop in agent_refusals.in_force(conn) if stop["episode_id"] not in found}


def _placed(conn, item: dict[str, Any]) -> dict[str, Any]:
    """With its thread, which is looked up again while it is not known: it was refused before it led, or the look failed."""
    if item["holds"] and not item["thread_id"]:
        item["thread_id"] = _thread(conn, item["stream_id"], later=True, run=item["generation"])
    return item


def incidents(conn) -> dict[str, dict[str, Any]]:
    return {key: _placed(conn, item) for key, item in refusals(conn).items()}


def remember(conn) -> None:
    """In a write: the row of a stop that has none, and the thread of a closed agent once it can be read.

    An open agent can still be given another thread, so its thread is looked up each time."""
    stops = {stop["episode_id"]: stop for stop in agent_refusals.in_force(conn)}
    for stop in stops.values():
        agent_refusals.take(conn, stop)
    for key, item in refusals(conn).items():
        if not item["thread_id"] and key not in stops:
            with suppress(ThreadNotRead):
                if thread := _placed(conn, item)["thread_id"]:
                    _set(conn, item, thread_id=thread)


def tell_recorded(conn) -> None:
    """The desk hears once how many refusals of closed agents the table took in from before it."""
    told = conn.execute("SELECT v FROM kv WHERE k=?", (RECORDED,)).fetchone()
    count, last = conn.execute("SELECT count(*), max(number) FROM v2_agent_refusals WHERE holds=0 AND lift IS NULL AND number>?",
                               (int(told[0]) if told else 0,)).fetchone()
    if count and tell(conn, {"stream_id": "", "episode_id": "", "parent_stream_id": None}, f"{last}\x1f{RECORDED}",
                      "1 refusal from before this version was recorded. It holds up no thread and needs no ruling." if count == 1
                      else f"{count} refusals from before this version were recorded. They hold up no thread and need no ruling."):
        conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (RECORDED, str(last)))


def _thread(conn, stream_id: str, *, last: bool = False, later: bool = False, run: str | None = None) -> str | None:
    """The thread this agent leads, was started to take over, or led last. A stop is never lost because it cannot be read.

    Every incident gets its thread here. `later` looks again when it has none: what cannot be read then is no answer."""
    try:
        import thread_leads

        if later:
            return (thread_leads.last_led(conn, stream_id, run)
                    or thread_leads.taking_over(conn, stream_id, run))
        return (thread_leads.lead_thread_of(conn, stream_id) or (thread_leads.last_led(conn, stream_id) if last else None)
                or thread_leads.taking_over(conn, stream_id))
    except Exception:  # noqa: BLE001
        # A service without the thread ledger can still check the native run.
        if later and conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_thread_lead_events'").fetchone():
            raise ThreadNotRead(stream_id)
        log.exception("thread of a refused agent not read stream=%s", stream_id)
        return None


def _record(conn, stop: dict[str, Any], at: str) -> None:
    agent_refusals.insert(conn, **agent_refusals.of_stop(stop) | {
        "refused_at": at, "generation": stop["stop_generation"], "thread_id": stop["thread_id"]})


def _recipients(conn, stop: dict[str, Any]) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    """The desk, and the open agent that leads the stopped one when it is another."""
    from store_lifecycle_authority import configured, front_desk_principal

    try:
        desk = front_desk_principal(conn, configured(conn))
    except ValueError:  # an unreadable binding names nobody
        desk = None
    lead = conn.execute("SELECT g.generation FROM sessions s JOIN v2_session_generations g USING (host, session_name) "
                        "WHERE s.host || ':' || s.session_name=? AND s.status='open'",
                        (stop.get("parent_stream_id") or "",)).fetchone()
    if lead is not None and stop["parent_stream_id"] in ((desk or {}).get("stream_id"), stop["stream_id"]):
        lead = None
    return (None if not desk or desk["stream_id"] == stop["stream_id"] else (desk["stream_id"], desk["session_generation"]),
            None if lead is None else (stop["parent_stream_id"], lead[0]))


def tell(conn, stop: dict[str, Any], key: str, text: str, *, desk: bool = True) -> bool:
    """Queue one message per recipient in the caller's transaction. True when the desk has its own."""
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn

    to_desk, to_lead = _recipients(conn, stop)
    for stream_id, generation in filter(None, (to_desk if desk else None, to_lead)):
        notice = "agent-stop-" + hashlib.sha256(f"{key}\x1f{stream_id}".encode()).hexdigest()[:24]
        if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (notice,)).fetchone():
            continue
        _insert_outbound_notice_conn(
            conn, notice_id=notice, tell_id=notice, dedupe_key=notice, kind="agent_stop",
            recipient_stream_id=stream_id, source_stream_id=stop["stream_id"], episode_id=stop["episode_id"],
            metadata={"root_generation": generation}, body=ensure_notice_marker(notice, text))
    return desk and to_desk is not None


def store_stop(conn, session: dict[str, Any], cause: str, *, code: str | None, native: str,
               model: str | None, effort: str | None, at: str, listed: bool = False) -> dict[str, Any]:
    """In the caller's transaction and under the agent's lock: the stop and its message.

    A later difference only updates what was seen. A refusal replaces the cause `model`, never the
    other way round. With `listed`, or while there is no desk, its message is left to `tell_list`."""
    stream_id = f"{session['host']}:{session['session_name']}"
    stop = current(conn, stream_id)
    if stop is not None:
        conn.execute("UPDATE v2_routing_integrity SET effective_model=COALESCE(?,effective_model), "
                     "effective_effort=COALESCE(?,effective_effort), updated_at=? WHERE stream_id=?", (model, effort, at, stream_id))
        if not (cause == REFUSAL and stop["stop_cause"] == MODEL):
            return current(conn, stream_id)
        conn.execute("UPDATE v2_routing_integrity SET stop_cause=?, stop_code=?, reason=?, notified_at=NULL "
                     "WHERE stream_id=?", (cause, code, f"refused:{code}", stream_id))
    else:
        # A lifted stop or a plain notice about this agent ends here. Its audit stays.
        prior = conn.execute("SELECT episode_id FROM v2_routing_integrity WHERE stream_id=?", (stream_id,)).fetchone()
        material = "\x1f".join((stream_id, session["created_at"], cause, at, prior[0] if prior else ""))
        reason = (f"refused:{code}" if cause == REFUSAL else
                  f"requested={session['requested_model']}/{session['requested_effort']};effective={model}/{effort}")
        conn.execute("DELETE FROM v2_routing_integrity WHERE stream_id=?", (stream_id,))
        values = {
            "stream_id": stream_id, "host": session["host"], "session_name": session["session_name"],
            "provider": session["provider"] or "", "episode_id": "agent-stop-" + hashlib.sha256(material.encode()).hexdigest()[:24],
            "requested_model": session["requested_model"], "requested_effort": session["requested_effort"],
            "effective_model": model, "effective_effort": effort, "reason": reason,
            "first_observed_at": at, "updated_at": at, "parent_stream_id": session["parent_stream_id"],
            "stop_cause": cause, "stop_code": code, "stop_session": native, "stopped_at": at,
        }
        conn.execute(f"INSERT INTO v2_routing_integrity ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                     tuple(values.values()))
    stop = current(conn, stream_id)
    belongs = {"thread_id": _thread(conn, stream_id), "stop_generation": session.get("session_generation")} if cause == REFUSAL else {}
    _audit(conn, stop | belongs, "agent_stopped", "daemon:agent_stop", stop["reason"], at)
    if cause == REFUSAL:
        _record(conn, stop | belongs, at)
    if tell(conn, stop, f"{stop['episode_id']}\x1f{cause}", f"Agent {stream_id} was stopped at {at}. {describe(stop)}",
            desk=not listed):
        conn.execute("UPDATE v2_routing_integrity SET notified_at=? WHERE stream_id=?", (at, stream_id))
    return current(conn, stream_id)


def tell_list(conn, at: str) -> int:
    """One message to the desk for every stop it has not heard of, as after the start of the service."""
    stops = [dict(row) for row in conn.execute(
        "SELECT * FROM v2_routing_integrity WHERE stop_cause IS NOT NULL AND lifted_at IS NULL "
        "AND notified_at IS NULL ORDER BY stream_id")]
    if not stops:
        return 0
    lines = "\n".join(f"- {stop['stream_id']}: {describe(stop)}" for stop in stops)
    key = "\x1f".join(f"{stop['episode_id']}:{stop['stop_cause']}" for stop in stops)
    desk = {**stops[0], "stream_id": "", "parent_stream_id": None}
    if tell(conn, desk, key, f"{len(stops)} agents are stopped.\n{lines}"):
        conn.executemany("UPDATE v2_routing_integrity SET notified_at=? WHERE stream_id=?",
                         [(at, stop["stream_id"]) for stop in stops])
    return len(stops)


def lift(conn, stream_id: str, actor: str, reason: str, at: str) -> dict[str, Any] | None:
    """Only for a caller already proven to be the desk. The order stays, so the next wrong turn stops again."""
    stop = current(conn, stream_id)
    if stop is None:
        return None
    conn.execute("UPDATE v2_routing_integrity SET lifted_at=?, lifted_by=?, lift_reason=? WHERE stream_id=?",
                 (at, actor, reason, stream_id))
    _audit(conn, stop, "agent_stop_lifted", actor, reason, at)
    return stop


def try_again(reason: str) -> Exception:
    return _refuse(TRY_AGAIN, f"The service cannot read yet what this agent wrote ({reason}). Nothing is stored. "
                   "Run the same report command again in one minute.", reason=reason)


def gate_report(conn, stream_id: str, run: dict[str, Any] | None, proof: dict[str, Any] | None) -> None:
    """The check of `Store.put_report`, in its transaction and under the agent's lock.

    `run` is the session row the report is stored for, `proof` what `CodexGuard.before_report` has read.
    It counts only for the run that filed the report and the same transcript."""
    stop = current(conn, stream_id)
    if stop is not None:
        raise _refuse(NOT_ACCEPTED, f"This report is not accepted. {describe(stop)} After that, file it again.",
                      reason="stopped:" + stop["stop_cause"])
    if proof is None:
        return
    if run is not None and run["session_generation"] != proof["generation"]:
        raise try_again("agent_restarted")
    if "source" in proof:
        if run is None or run["status"] != "open":
            raise try_again("agent_not_open")
        state = json.loads(conn.execute("SELECT state_json FROM v2_hook_positions WHERE consumer=? AND stream_id=? "
                                        "AND session_created_at=?", (READER, stream_id, run["created_at"])).fetchone()[0])
        if state["changed"] or state["source"] != proof["source"]:
            raise changed()


def changed() -> Exception:
    return _refuse(NOT_ACCEPTED, "This report is not accepted and not stored. The transcript of this agent was cut or "
                   "replaced, so nobody can check what it ran on. Tell your lead with agent-orch tell. The agent has to "
                   "be replaced.", reason="transcript_changed")


def stamp() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1_000_000) % 1_000_000:06d}Z"
