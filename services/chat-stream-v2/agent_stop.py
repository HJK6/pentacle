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
#: The code of a refusal that people report.
REPORTED = "reported"
#: A thread with a refusal that nobody has cleared gets no other agent, and the refused agent never comes back.
UNRULED, NO_RESUME = "thread_refusal_unruled", "agent_refused_no_resume"
#: What the desk decides about a refusal, and what its audit says of that.
CLEAN, REFUSED, OTHER_WORK = "clean", "refused", "no"
RULED, SAME_WORK, ASKED = "agent_stop_ruled", "agent_stop_same_work", "agent_stop_ask_operator"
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

    async def check_resume(self, store: Any, native: str, stream_id: str = "", generation: str | None = None) -> None:
        await store.read(lambda conn: self.require_resumable(conn, native, stream_id, generation))

    @staticmethod
    def require_resumable(conn, native: str, stream_id: str = "", generation: str | None = None) -> None:
        """An agent whose provider refused a turn is never resumed, whatever the ruling was."""
        if incident := refused_run(conn, native, stream_id, generation):
            raise _refuse(NO_RESUME, "The provider refused a turn of this agent, so it is never resumed. "
                          f"After the ruling on {incident} its thread gets a new agent.")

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
        return (f"The provider refused a turn of this agent, or its lead reported one. It is "
                f"{'closed' if stop.get('closed') else 'stopped'}. Its thread gets no other agent before the front desk has ruled.")
    return (f"This agent worked on {stop['effective_model']}/{stop['effective_effort'] or 'unknown'} "
            f"instead of {stop['requested_model']}/{stop['requested_effort'] or 'unknown'}. It is stopped. "
            "The front desk can lift the stop or replace the agent.")


def command(incident: str) -> str:
    return f"agent-orch agent-stop rule --incident {incident} --result clean|refused --evidence REF"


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


def unruled(conn, thread_id: str) -> list[dict[str, Any]]:
    """The refusals of this thread, or of one merged into it, that no ruling has cleared."""
    from thread_registry import thread_source_ids

    waiting = [_placed(conn, item) for item in refusals(conn).values() if item["holds"] and not item["cleared_at"]]
    threads = thread_source_ids(conn, thread_id) if waiting else ()
    return [item for item in waiting if item["thread_id"] in threads]


def native_of(session: dict[str, Any]) -> str:
    """The conversation of this run as its provider names it."""
    if session.get("provider") != "codex":
        return str(session.get("claude_session_id") or "")
    binding = session.get("observer_binding") or {}
    binding = json.loads(binding) if isinstance(binding, str) else binding
    return str((binding.get("transcript") or {}).get("session_id") or "")


def refused_run(conn, native: str, stream_id: str = "", generation: str | None = None, *,
                holding: bool = False, run_started_at: str | None = None) -> str | None:
    """The incident of this run. Its conversation names it, and its agent does when that has changed.

    With `holding` only one that can hold a thread, not one that an earlier version has closed."""
    for key, item in refusals(conn).items():
        if not (native and item["native_session_id"] == native
                or generation and (item["stream_id"], item["generation"]) == (stream_id, generation)):
            continue
        if holding and not item["holds"]:
            continue
        if run_started_at:
            # The service timestamps both the old stop and the start of this run.
            # A stop before the run cannot be another block from the same turn, also when it was ruled clean.
            from thread_tags import instant
            try:
                if instant(item["refused_at"]) < instant(run_started_at):
                    continue
            except (ValueError, OverflowError):
                continue
        return key
    return None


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


def _earlier(conn, found: dict[str, dict[str, Any]], incident: str) -> list[str]:
    """The refusals before this one on its thread."""
    from thread_registry import thread_source_ids

    thread, keys = found[incident]["thread_id"], list(found)
    threads = thread_source_ids(conn, thread) if thread else ()
    return [key for key in keys[:keys.index(incident)] if found[key]["thread_id"] in threads]


def _later(asked_at: str, refused_at: str) -> str:
    """An earlier version can have written the refusal in another form. One that cannot be read is never older."""
    from thread_tags import instant

    try:
        asked = instant(asked_at)
    except (ValueError, OverflowError):
        return asked_at  # Proof verification must fail on an unreadable question.
    try:
        return refused_at if instant(refused_at) > asked else asked_at
    except (ValueError, OverflowError):
        return refused_at


def _asks_operator(item: dict[str, Any]) -> bool:
    return bool(item["rejected_at"] or item["same_work"])


def _review(conn, incident: str) -> str:
    """What the desk does about a refusal. A stop is never lost because this cannot be read in full."""
    try:
        before = _earlier(conn, incidents(conn), incident)
    except Exception:  # noqa: BLE001
        log.exception("earlier refusals not read incident=%s", incident)
        before = []
    same = (f" This thread had an earlier refusal: {', '.join(before)}. Add --same-work INCIDENT or --same-work no to say "
            "whether this was the same work.") if before else ""
    return f"Assign an independent reviewer now. Do not ask the operator. Then run {command(incident)}{same}"


def listed(conn) -> list[dict[str, Any]]:
    """The stops in force, and the refusals of closed agents that still wait for their ruling."""
    found = incidents(conn)
    stops = [dict(row) for row in conn.execute("SELECT * FROM v2_routing_integrity WHERE stop_cause IS NOT NULL "
                                               "AND lifted_at IS NULL ORDER BY stream_id")]
    kept = {stop["episode_id"] for stop in stops}
    # One from before this version was judged by hand and holds nothing up.
    stops += [{"stream_id": item["stream_id"], "episode_id": key, "stop_cause": REFUSAL, "stop_code": item["code"],
               "stopped_at": item["refused_at"]} for key, item in found.items()
              if key not in kept and item["holds"] and not item["cleared_at"]]
    for stop in stops:
        if stop["stop_cause"] == REFUSAL:
            key = stop["episode_id"]
            item = found[key]
            stop.update(incident=key, thread_id=item["thread_id"], closed=key not in kept,
                        ruling=CLEAN if item["cleared_at"] else REFUSED if item["rejected_at"] else None,
                        ask_operator=_asks_operator(item) and not item["cleared_at"], earlier=_earlier(conn, found, key))
    return stops


def _record(conn, stop: dict[str, Any], at: str) -> None:
    agent_refusals.insert(conn, **agent_refusals.of_stop(stop) | {
        "refused_at": at, "generation": stop["stop_generation"], "thread_id": stop["thread_id"]})


def report(conn, session: dict[str, Any], actor: str, reason: str, at: str) -> str:
    """A refusal that the desk or the lead has read. The same run has one incident, however often it is reported.

    An earlier version can have resumed a run after its refusal. What is reported now is then a new one."""
    stream_id, native = session["stream_id"], native_of(session)
    if known := refused_run(conn, native, stream_id, session["session_generation"], holding=True,
                            run_started_at=session["created_at"]):
        return known
    seen = dict(code=REPORTED, native=native, model=session["effective_model"], effort=session["effective_effort"], at=at)
    if session["status"] == "open":
        return store_stop(conn, session, REFUSAL, **seen, actor=actor, words=reason)["episode_id"]
    return store_closed(conn, session, **seen, actor=actor, words=reason)


def store_closed(conn, session: dict[str, Any], *, code: str | None, native: str, model: str | None, effort: str | None,
                 at: str, actor: str = "daemon:agent_stop", words: str | None = None) -> str:
    """A refusal of an agent that is closed by now. There is nothing left to stop, but its thread is held."""
    stream_id = f"{session['host']}:{session['session_name']}"
    stop = _incident(session, REFUSAL, code=code, native=native, model=model, effort=effort, at=at) | {
        "closed": True, "thread_id": _thread(conn, stream_id, last=True), "stop_generation": session["session_generation"]}
    _audit(conn, stop, "agent_stopped", actor, words or stop["reason"], at)
    _record(conn, stop, at)
    tell(conn, stop, f"{stop['episode_id']}\x1f{REFUSAL}", (f"A refusal of agent {stream_id} was reported" if words else
         f"A refusal of the closed agent {stream_id} was noticed") + f" at {at}. {describe(stop)}", to_desk=_review(conn, stop["episode_id"]))
    return stop["episode_id"]


def _set(conn, item: dict[str, Any], *also: str, **fields: Any) -> None:
    """A ruling changes only the state it was made for. What it sets, and what it names `also`, is still empty then."""
    if conn.execute(f"UPDATE v2_agent_refusals SET {','.join(f'{name}=?' for name in fields)} WHERE incident=?"
                    + "".join(f" AND {name} IS NULL" for name in (*fields, *also)),
                    (*fields.values(), item["incident"])).rowcount != 1:
        raise _refuse("agent_stop_changed", "Another ruling came first. See agent-orch agent-stop list")
    item |= fields


def rule(conn, incident: str, result: str, evidence: str, actor: str, at: str, *, same_work: str | None,
         operator: str | None, proven) -> tuple[dict[str, Any], Exception | None]:
    """Only for a caller already proven to be the desk. The flagged agent stays stopped, whatever the ruling is.

    An upheld refusal and the same work refused again are a second rejection. It is stored also when the ruling
    itself is refused, so the caller commits first and raises the returned error then."""
    remember(conn)
    found = incidents(conn)
    if (item := found.get(incident)) is None:
        raise _refuse("agent_stop_incident_unknown", f"No refusal has the incident {incident}. See agent-orch agent-stop list")
    stored = item["same_work"]
    if item["cleared_at"] and (result == REFUSED or same_work not in (None, stored or OTHER_WORK)):
        raise _refuse("agent_stop_ruled_clean", "This refusal is ruled clean already" + (
            f", as the same work as {stored}" if stored else "") + ". Its thread may have a new agent")
    if stored and same_work not in (None, stored):
        raise _refuse("agent_stop_changed", f"This refusal is stored as the same work as {stored}, and that stays. "
                      "See agent-orch agent-stop list")
    before = _earlier(conn, found, incident)
    if before and same_work is None:
        raise _refuse("agent_stop_same_work_required", f"This thread had an earlier refusal: {', '.join(before)}. "
                      "Add --same-work INCIDENT or --same-work no")
    if same_work not in (None, OTHER_WORK, *before):
        raise _refuse("agent_stop_same_work_unknown", f"{same_work} is no earlier refusal of this thread")

    def note(item, event, reason, once, **facts):
        return _audit(conn, {"episode_id": item["incident"], "stream_id": item["stream_id"], "stop_cause": REFUSAL, "stop_code": item["code"],
                      "stop_session": item["native_session_id"]}, event, actor, reason, at, once=once, **facts)
    if same_work not in (None, OTHER_WORK) and not stored:
        _set(conn, item, "cleared_at", same_work=same_work)
        note(item, SAME_WORK, evidence, same_work, same_work=same_work)
    if result == REFUSED:
        note(item, RULED, evidence, f"{REFUSED}\x1f{evidence}", result=REFUSED)
        if not item["rejected_at"]:
            _set(conn, item, "cleared_at", rejected_at=at)
    first = item
    if _asks_operator(item):
        while not first["asked_at"] and first["same_work"]:  # The nearest question about this work, or where it began.
            first = dict(conn.execute("SELECT * FROM v2_agent_refusals WHERE incident=?", (first["same_work"],)).fetchone())
        about, text = None, f"Ask the operator: second rejection of the work first refused in incident {first['incident']}."
        if not first["asked_at"]:
            _set(conn, first, asked_at=at)
            about = first
        elif _later(first["asked_at"], item["refused_at"]) != first["asked_at"]:
            about, text = item, (f"Ask the operator again: the work first refused in incident {first['incident']} was refused "
                                 "once more. An answer from before this refusal does not count.")
        if about and not item["cleared_at"] and note(about, ASKED, incident, ASKED):
            tell(conn, {"stream_id": "", "episode_id": about["incident"], "parent_stream_id": None}, f"{about['incident']}\x1f{ASKED}",
                 f"{text} Now it is incident {incident} of agent {item['stream_id']}. Until the operator has answered nobody "
                 "goes on with this work. A clean ruling then needs --operator with the ID of their message, or of the question "
                 "card they answered.")
    error = None
    if result == CLEAN and not item["cleared_at"]:
        since = _later(first["asked_at"], item["refused_at"]) if _asks_operator(item) else None
        if since and not operator:
            error = _refuse("agent_stop_operator_required", "This work was rejected a second time. Ask the operator, then add "
                            "--operator with the ID of their message or of the question card they answered")
        elif operator and not proven(operator, item["thread_id"], since):
            error = _refuse("agent_stop_operator_invalid", f"{operator} is no message of the operator and no card they answered"
                            + (f" since {since}" if since else ""))
        else:
            _set(conn, item, cleared_at=at, evidence=evidence, proof=operator or None)
            note(item, RULED, evidence, CLEAN, result=CLEAN, operator=operator)
    return item | {"ask_operator": _asks_operator(item) and not item["cleared_at"]}, error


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


def tell(conn, stop: dict[str, Any], key: str, text: str, *, desk: bool = True, to_desk: str = "") -> bool:
    """Queue one message per recipient in the caller's transaction. True when the desk has its own.

    `to_desk` is what only the desk is told."""
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn

    the_desk, lead = _recipients(conn, stop)
    bodies = [(the_desk, f"{text} {to_desk}".strip())] * desk + [(lead, text)]
    for (stream_id, generation), body in (item for item in bodies if item[0]):
        notice = "agent-stop-" + hashlib.sha256(f"{key}\x1f{stream_id}".encode()).hexdigest()[:24]
        if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (notice,)).fetchone():
            continue
        _insert_outbound_notice_conn(
            conn, notice_id=notice, tell_id=notice, dedupe_key=notice, kind="agent_stop",
            recipient_stream_id=stream_id, source_stream_id=stop["stream_id"], episode_id=stop["episode_id"],
            metadata={"root_generation": generation}, body=ensure_notice_marker(notice, body))
    return desk and the_desk is not None


def _incident(session: dict[str, Any], cause: str, *, code: str | None, native: str, model: str | None, effort: str | None,
              at: str, prior: str = "") -> dict[str, Any]:
    stream_id = f"{session['host']}:{session['session_name']}"
    material = "\x1f".join((stream_id, session["created_at"], cause, at, prior))
    reason = (f"refused:{code}" if cause == REFUSAL else
              f"requested={session['requested_model']}/{session['requested_effort']};effective={model}/{effort}")
    return {
        "stream_id": stream_id, "host": session["host"], "session_name": session["session_name"],
        "provider": session["provider"] or "", "episode_id": "agent-stop-" + hashlib.sha256(material.encode()).hexdigest()[:24],
        "requested_model": session["requested_model"], "requested_effort": session["requested_effort"],
        "effective_model": model, "effective_effort": effort, "reason": reason,
        "first_observed_at": at, "updated_at": at, "parent_stream_id": session["parent_stream_id"],
        "stop_cause": cause, "stop_code": code, "stop_session": native, "stopped_at": at,
    }


def store_stop(conn, session: dict[str, Any], cause: str, *, code: str | None, native: str,
               model: str | None, effort: str | None, at: str, listed: bool = False,
               actor: str = "daemon:agent_stop", words: str | None = None) -> dict[str, Any]:
    """In the caller's transaction and under the agent's lock: the stop and its message.

    A later difference only updates what was seen. A refusal replaces the cause `model`, never the
    other way round. With `listed`, or while there is no desk, its message is left to `tell_list`.
    `actor` and `words` are of a report by hand. The words stand in its audit row only."""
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
        conn.execute("DELETE FROM v2_routing_integrity WHERE stream_id=?", (stream_id,))
        values = _incident(session, cause, code=code, native=native, model=model, effort=effort, at=at, prior=prior[0] if prior else "")
        conn.execute(f"INSERT INTO v2_routing_integrity ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                     tuple(values.values()))
    stop = current(conn, stream_id)
    belongs = {"thread_id": _thread(conn, stream_id), "stop_generation": session.get("session_generation")} if cause == REFUSAL else {}
    _audit(conn, stop | belongs, "agent_stopped", actor, words or stop["reason"], at)
    if cause == REFUSAL:
        _record(conn, stop | belongs, at)
    if tell(conn, stop, f"{stop['episode_id']}\x1f{cause}", f"Agent {stream_id} was stopped at {at}. {describe(stop)}",
            desk=not listed, to_desk=_review(conn, stop["episode_id"]) if cause == REFUSAL else ""):
        conn.execute("UPDATE v2_routing_integrity SET notified_at=? WHERE stream_id=?", (at, stream_id))
    return current(conn, stream_id)


def tell_list(conn, at: str) -> int:
    """One message to the desk for every stop it has not heard of, as after the start of the service."""
    stops = [dict(row) for row in conn.execute(
        "SELECT * FROM v2_routing_integrity WHERE stop_cause IS NOT NULL AND lifted_at IS NULL "
        "AND notified_at IS NULL ORDER BY stream_id")]
    if not stops:
        return 0
    lines = "\n".join(f"- {stop['stream_id']}: {describe(stop)}" + (
        f" {_review(conn, stop['episode_id'])}" if stop["stop_cause"] == REFUSAL else "") for stop in stops)
    # A list of a version without rulings had the same stops and no command. It never takes the place of this one.
    key = "\x1f".join(f"{stop['episode_id']}:{stop['stop_cause']}" + ":ruling" * (stop["stop_cause"] == REFUSAL) for stop in stops)
    desk = {**stops[0], "stream_id": "", "parent_stream_id": None}
    if tell(conn, desk, key, ("1 agent is" if len(stops) == 1 else f"{len(stops)} agents are") + f" stopped.\n{lines}"):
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
        again = " After that, file it again." if stop["stop_cause"] == MODEL else ""
        raise _refuse(NOT_ACCEPTED, f"This report is not accepted. {describe(stop)}{again}",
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
