"""Replace the agent that leads a thread: another model, another account or a crashed agent.

Every caller ends in the ordinary spawn handoff. This module adds the one decision that a
handoff lacks: the current lead keeps the thread until its replacement has answered. Until then
new input is held on the thread. A failed attempt closes the replacement and changes nothing else.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import uuid

from _shared.spawn_profiles import CATALOG_VERSION, SCHEMA_VERSION, SpawnProfileError, require_spawnable, validate_v2
import handoff as handoffs
from store_assistant_binding import _seat_conn
import thread_direct
import thread_leads
import thread_registry
import thread_subscription
import thread_tags as tags

log = logging.getLogger(__name__)
REPLACE = "thread.replace.v1"
DISMISS = "thread.replace.dismiss.v1"
ACTIONS = frozenset({REPLACE, DISMISS})
PROTOCOL = "thread_replace_v1"
PENDING = "thread_replacement_pending"
INVALID = "thread_replacement_invalid"
STALE = "thread_revision_conflict"
PAUSE_LIMIT = timedelta(minutes=10)
ANSWER_LIMIT = timedelta(seconds=300)
# The handoff owns its own recovery. This long without a result needs the desk.
MOVE_LIMIT = timedelta(minutes=10)
NOTICE = "thread-replace:"
HISTORY = 12
TEXT = 2000


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_replacements (
        operation_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        actor TEXT NOT NULL, actor_generation TEXT, request_id TEXT NOT NULL, payload_hash TEXT NOT NULL,
        spawn_host TEXT, spawn_key TEXT NOT NULL, source_stream TEXT NOT NULL, source_generation TEXT NOT NULL,
        target_json TEXT, prompt TEXT, state TEXT NOT NULL, started_at TEXT NOT NULL, deadline TEXT NOT NULL,
        successor_stream TEXT, successor_generation TEXT, answer_event INTEGER, error TEXT,
        settled_at TEXT, dismissed_at TEXT, UNIQUE(actor,request_id))""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_thread_replacement_open
        ON v2_thread_replacements(thread_id) WHERE settled_at IS NULL""")


def _ready(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_thread_replacements'").fetchone()


def pending(conn, identity):
    return conn.execute("SELECT * FROM v2_thread_replacements WHERE thread_id=? AND settled_at IS NULL",
                        (identity,)).fetchone()


def guard(conn, *identities, assigning=False):
    """A lead or lifecycle change waits for the replacement. In recovery the thread may be given a lead."""
    for identity in identities:
        row = identity and pending(conn, identity)
        if row and not (assigning and row["state"] == "recovery"):
            raise ValueError(PENDING)


def held(conn, stream):
    """Thread input for either agent of an open replacement waits until one of them is confirmed."""
    return bool(_ready(conn) and conn.execute("""SELECT 1 FROM v2_thread_replacements
        WHERE settled_at IS NULL AND (source_stream=? OR successor_stream=?)""", (stream, stream)).fetchone())


def _move(conn, row, state, *, limit=None, **fields):
    """Compare the state first, so a late answer or a second worker decides nothing."""
    if limit:
        fields["deadline"] = tags.timestamp(datetime.now(timezone.utc) + limit)
    sets = "".join(f",{name}=?" for name in fields)
    return conn.execute(f"""UPDATE v2_thread_replacements SET state=?{sets}
        WHERE operation_id=? AND state=? AND settled_at IS NULL""",
        (state, *fields.values(), row["operation_id"], row["state"])).rowcount == 1


def _notify(conn, row, recipient, part, text):
    if recipient and recipient[0]:
        thread_subscription.notify(conn, NOTICE + row["operation_id"] + ":" + part,
                                   ("thread_event", "", str(_sequence(conn, row))), recipient, text,
                                   kind="thread_delivery", event=("thread_event", ""), path="thread_replace")


def _sequence(conn, row):
    return conn.execute("SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?", (row["thread_id"],)).fetchone()[0]


def _source(row):
    return dict(stream_id=row["source_stream"], generation=row["source_generation"])


def _successor(row):
    return dict(stream_id=row["successor_stream"], generation=row["successor_generation"])


def _alive(conn, agent):
    seat = agent["stream_id"] and _seat_conn(conn, agent["stream_id"])
    return bool(seat and thread_leads.seat_active(conn, agent["stream_id"], agent["generation"])
                and seat["pane_status"] != "pane_dead" and not seat["presumed_dead_at"])


def _fail(conn, row, error):
    """Only with the replacement absent or proven closed. The thread never left its lead."""
    if not _move(conn, row, "failed", error=error, settled_at=tags.timestamp()):
        return
    if row["actor"] == "daemon" and _alive(conn, _source(row)):
        _notify(conn, row, (row["source_stream"], row["source_generation"]), "kept",
                f"Your replacement on thread {row['thread_id']} did not start ({error}) and is closed. "
                "You still lead the thread. Continue the work.")


# -- admission ---------------------------------------------------------------


def _validate(args):
    import thread_chat
    import thread_record

    fields = set(args) - thread_record.ENVELOPE
    target, lead = args.get("target"), args.get("expected_lead")
    if (not {"target"} <= fields <= {"expected_lead", "target", "prompt"}
            or "expected_lead" in args and (not isinstance(lead, dict) or set(lead) != {"stream_id", "generation"})
            or not isinstance(target, dict) or not set(target) <= thread_chat.CHOICES | {"account"}
            or any(not isinstance(v, str) or not v.strip() for v in (args.get("thread_id"), *target.values(), *(lead or {}).values()))
            or not isinstance(args.get("prompt", ""), str)):
        raise ValueError(INVALID)
    if args.get("prompt"):
        thread_direct._input(args["prompt"])
    key = thread_direct._key(args.get("request_id"))
    payload = json.dumps([args["thread_id"], lead, target, args.get("prompt")], sort_keys=True)
    return key, hashlib.sha256(payload.encode()).hexdigest()


def _authorize(conn, ledger, action, args, auth):
    import thread_composite
    import thread_record

    role, actor, generation = ledger._authorize(conn, action, auth)
    if role == "operator":
        thread_record.operator(ledger, auth)
    elif role != "desk":
        raise ValueError("thread_ledger_unauthorized")
    thread_registry.require_enabled(conn)
    thread_composite._sources(conn, ledger, args.get("thread_id"))
    return actor, generation


def _target(seat, target):
    """The complete choice. A field that is not given stays as the current agent has it."""
    if "catalog_version" not in target:
        target = dict(target, catalog_version=CATALOG_VERSION, resolution_source="explicit_override")
    current = dict(host=seat["host"], provider=seat["provider"], model=seat["effective_model"], effort=seat["effective_effort"])
    target = {k: v for k, v in current.items() if v} | target
    try:
        validate_v2(schema=SCHEMA_VERSION, spawn_profile="desktop_manual",
                    **{k: v for k, v in target.items() if k != "account"})
        require_spawnable(target["provider"], target["model"])
    except TypeError as exc:
        raise ValueError(INVALID) from exc  # The current agent's own model is not recorded.
    except SpawnProfileError as exc:
        raise ValueError(exc.code) from exc
    return target


def _unchanged(seat, target):
    current = tuple(seat[k] for k in ("host", "provider", "effective_model", "effective_effort"))
    alias = json.loads(seat["account_binding"] or "{}").get("alias")
    return (current == tuple(target[k] for k in ("host", "provider", "model", "effort"))
            and target.get("account") in (None, alias))


def _admit(conn, ledger, args, auth, key, digest):
    from store_work_lanes import _binding_streams_conn, _is_composite, _protected, _session_conn

    actor, generation = _authorize(conn, ledger, REPLACE, args, auth)
    identity = args["thread_id"]
    prior = conn.execute("SELECT * FROM v2_thread_replacements WHERE actor=? AND request_id=?", (actor, key)).fetchone()
    if prior:
        if prior["payload_hash"] != digest:
            raise ValueError("thread_public_append_request_conflict")
        return prior
    if pending(conn, identity):
        raise ValueError(PENDING)
    shown = thread_registry._show(conn, ledger.composite_stream, identity)
    if shown["state"] != "open" or shown["canonical_thread_id"] != identity or shown["merged_into"] is not None:
        raise ValueError("thread_transition_invalid")
    source = thread_leads.current_lead(conn, identity)
    if not source or args.get("expected_lead", source) != source:
        raise ValueError(STALE)
    seat = _session_conn(conn, source["stream_id"])
    if (not seat or seat["session_generation"] != source["generation"] or _is_composite(seat) or _protected(seat)
            or seat["_fd_backend"] or source["stream_id"] in _binding_streams_conn(conn, ledger.composite._env_binding())):
        raise ValueError("thread_replacement_unavailable")
    target = _target(seat, args["target"])
    if _alive(conn, source) and _unchanged(seat, target):
        raise ValueError("thread_replacement_unchanged")
    operation, now = uuid.uuid4().hex, datetime.now(timezone.utc)
    conn.execute("""INSERT INTO v2_thread_replacements
        (operation_id,thread_id,actor,actor_generation,request_id,payload_hash,spawn_host,spawn_key,source_stream,
         source_generation,target_json,prompt,state,started_at,deadline) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pausing',?,?)""",
        (operation, identity, actor, generation, key, digest, target["host"], NOTICE + operation, *source.values(),
         json.dumps(target, sort_keys=True), args.get("prompt"), tags.timestamp(now), tags.timestamp(now + PAUSE_LIMIT)))
    return pending(conn, identity)


async def request(ledger, action, args, auth):
    if action == REPLACE:
        key, digest = _validate(args)

    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if action == REPLACE:
                row = _admit(conn, ledger, args, auth, key, digest)
            else:
                _authorize(conn, ledger, action, args, auth)
                conn.execute("""UPDATE v2_thread_replacements SET dismissed_at=? WHERE operation_id=? AND thread_id=?
                    AND state='failed'""", (tags.timestamp(), args.get("operation_id"), args["thread_id"]))
                row = conn.execute("SELECT * FROM v2_thread_replacements WHERE operation_id=? AND thread_id=?",
                                   (args.get("operation_id"), args["thread_id"])).fetchone()
                if not row:
                    raise ValueError(INVALID)
            return dict(thread_id=row["thread_id"], replacement=_progress(row))

    result = await ledger.write(write, settle_on_cancel=True)
    start(ledger, result["replacement"]["operation_id"])
    return result


def _progress(row):
    end = tags.instant(row["settled_at"]) if row["settled_at"] else datetime.now(timezone.utc)
    result = dict(operation_id=row["operation_id"], state=row["state"], started_at=row["started_at"],
                  elapsed_ms=max(0, int((end - tags.instant(row["started_at"])).total_seconds() * 1000)))
    if row["target_json"]:
        result["target"] = json.loads(row["target_json"])
    return result | {k: row[k] for k in ("prompt", "error") if row[k]}


def advertise(conn, item):
    """What the button may offer and how the latest replacement stands."""
    if item["state"] != "open" or item.get("merged_into") or not item.get("lead"):
        return
    row = conn.execute("SELECT * FROM v2_thread_replacements WHERE thread_id=? ORDER BY rowid DESC LIMIT 1",
                       (item["thread_id"],)).fetchone()
    if row and not row["dismissed_at"] and (not row["settled_at"] or item["lead"] == (
            _source(row) if row["state"] == "failed" else _successor(row))):
        item["replacement"] = _progress(row)
    if not row or row["settled_at"]:
        item["replacement_protocol"] = PROTOCOL


# -- first input and its answer -----------------------------------------------


def _text(conn, row):
    kind, stream, key = row["subject_kind"], row["subject_stream"], row["subject_id"]
    if kind == "direct_message":
        receipt = tags.receipt_rows(conn, key, stream).fetchone()
        return receipt and receipt["display_text"]
    if kind == "direct_reply":
        event = tags.bound_event(conn, int(key))
        return event and json.loads(event["event_json"]).get("text")
    if kind == "publication":
        return tags.publication_text(conn, stream, key)
    entry = tags.resolve(conn, kind, key, stream)
    return entry and entry.text


def _whole(identity):
    return f"agent-orch thread-ledger timeline --thread {identity} --full"


def _packet(conn, identity, source, prompt):
    from thread_ledger import timeline_rows
    import thread_status

    lines = []
    for row in reversed(timeline_rows(conn, ("thread", identity), limit=HISTORY, actor=source, work=True,
                                      kinds=["direct_message", "direct_reply", "operator_message", "publication"])):
        text = _text(conn, row) or row["opening_words"]
        who = "Operator" if row["subject_kind"] in ("direct_message", "operator_message") else "Agent"
        lines.append(f"{who} ({row['happened_at']}): {text[:TEXT]}{'…' if len(text) > TEXT else ''}")
    objective, _, _, _, progress = thread_status._fold(thread_status._history(conn, identity)[0])
    facts = [f"Goal: {objective['text']}"] if objective else []
    if progress:
        facts += [f"{name.title()}: {progress[name]}" for name in ("result", "next", "owner", "outcome") if progress.get(name)]
    return "\n\n".join(filter(None, (
        f"You are taking over Pentacle thread {identity} from another agent, which still leads it. Read this handoff, "
        "answer with one short line that starts with Ready, and stop. Do not use tools, send messages or start any work "
        "until a message tells you that the thread is yours.",
        prompt and f"Handoff:\n{prompt}",
        facts and "Thread status:\n" + "\n".join(facts),
        lines and "Latest messages, oldest first:\n" + "\n".join(lines),
        f"Once the thread is yours, read its whole conversation, newest first, with: {_whole(identity)}")))


def _led_thread(conn, stream, generation):
    if "thread" not in tags.routing_kinds(conn):
        return None
    identity = thread_leads.lead_thread_of(conn, stream)
    if (not identity or thread_leads.retained_lead(conn, identity)["generation"] != generation
            or thread_direct.audience(conn, identity)):
        return None  # An ordinary seat, or a direct conversation that a handoff refuses itself.
    return identity


def _answer(conn, row):
    """The first final answer to the handoff itself, from the exact new session."""
    from thread_filing import first_native_final

    asked = conn.execute("""SELECT event_id FROM v2_handoff_prompt_events WHERE stream_id=? AND generation=?
        ORDER BY event_id LIMIT 1""", (row["successor_stream"], row["successor_generation"])).fetchone()
    source = asked and tags.bound_event(conn, asked[0])
    final = source and first_native_final(conn, source, tags.archived_event_table(conn))
    if not final:
        return None
    event = json.loads(final["event_json"])
    model = str((event.get("raw") or {}).get("model") or "")
    wanted = _seat_conn(conn, row["successor_stream"])["effective_model"] or ""
    # A provider writes its own errors as an answer from no model.
    if not (event.get("text") or "").strip() or model and wanted and model.split("[")[0] != wanted.split("[")[0]:
        raise ValueError("thread_replacement_answer_invalid")
    return final["event_id"]


# -- the handoff's gate -------------------------------------------------------


class Gate:
    """What an ordinary spawn handoff asks before a thread's lead changes."""

    def __init__(self, ledger):
        self.ledger = ledger

    async def first_input(self, stream, key, prompt):
        """The successor of a thread's lead first acknowledges the handoff and changes nothing."""
        if not prompt or not stream or not self.ledger.available:
            return prompt

        def read(conn):
            source = _seat_conn(conn, stream)
            identity = source and _led_thread(conn, stream, source["session_generation"])
            if not identity:
                return prompt
            row = pending(conn, identity)
            if row and row["spawn_key"] != key:
                from sessions import VerbError
                raise VerbError(PENDING, "This thread is already changing its agent", retryable=True)
            return _packet(conn, identity, stream, prompt)

        return await self.ledger.store.read_feature(read, slow=True)

    async def decided(self, receipt):
        """None: an ordinary handoff. False: the replacement has not answered yet. True: move the thread."""
        if not self.ledger.available or "revision" not in receipt:
            return None
        successor = receipt["successor"], receipt["successor_generation"]

        def check(conn):
            row = conn.execute("""SELECT * FROM v2_thread_replacements WHERE successor_stream=?
                AND successor_generation=?""", successor).fetchone()
            if row:
                return row["state"] in ("moving", "complete")
            identity = _led_thread(conn, receipt["predecessor"], receipt["source_generation"])
            if not identity:
                return None
            row = pending(conn, identity)
            if row is None:
                operation, now = uuid.uuid4().hex, tags.timestamp()
                conn.execute("""INSERT INTO v2_thread_replacements
                    (operation_id,thread_id,actor,request_id,payload_hash,spawn_host,spawn_key,source_stream,
                     source_generation,state,started_at,deadline) VALUES (?,?,'daemon',?,?,?,?,?,?,'starting',?,?)""",
                    (operation, identity, operation, receipt["payload_hash"], receipt["host"], receipt["key"],
                     receipt["predecessor"], receipt["source_generation"], now, now))
                row = pending(conn, identity)
            if (row["spawn_key"], row["state"]) != (receipt["key"], "starting"):
                raise handoffs.Stop(PENDING)
            _move(conn, row, "confirming", limit=ANSWER_LIMIT, successor_stream=successor[0], successor_generation=successor[1])
            return False

        return await _write(self.ledger, check)


# -- the one worker -----------------------------------------------------------


def start(ledger, operation):
    running = ledger.__dict__.setdefault("_replacements", {})
    if operation not in running:
        task = running[operation] = asyncio.create_task(_run(ledger, operation))
        task.add_done_callback(lambda _: running.pop(operation, None))


async def tick(ledger):
    """Resume every open replacement, also after a restart. Deadlines are stored, so none is extended."""
    for (operation,) in await ledger.store.read_feature(lambda conn: conn.execute(
            "SELECT operation_id FROM v2_thread_replacements WHERE settled_at IS NULL").fetchall()):
        start(ledger, operation)


async def _run(ledger, operation):
    try:
        while (row := await ledger.store.read_feature(lambda conn: conn.execute(
                "SELECT * FROM v2_thread_replacements WHERE operation_id=? AND settled_at IS NULL",
                (operation,)).fetchone())):
            if await STEPS[row["state"]](ledger, row) is False:
                await asyncio.sleep(0.5 if row["state"] != "recovery" else 5)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the stored state is unchanged; the next tick resumes it
        log.exception("subsystem=thread_replace operation=%s action=step_failed", operation)


async def _write(ledger, step):
    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return step(conn)
    return await ledger.write(write, settle_on_cancel=True)


def _late(row):
    return datetime.now(timezone.utc) >= tags.instant(row["deadline"])


async def _pause(ledger, row):
    """Let the current turn end. An agent that is gone has none."""
    from close_waiting import unanswered

    def busy(conn):
        live = ledger.server.sessions.get(row["source_stream"]) or {}
        return (_alive(conn, _source(row))
                and (live.get("working") or unanswered(conn, row["source_stream"], row["source_generation"])))

    if await _write(ledger, busy):
        return await _write(ledger, lambda conn: _fail(conn, row, "thread_replacement_busy")) if _late(row) else False
    if ledger.filing is not None:
        # The turn that just ended belongs in the handoff, which reads the filed thread.
        await ledger.filing.tick()
    return await _write(ledger, lambda conn: False if busy(conn) else _move(conn, row, "starting", limit=PAUSE_LIMIT) and None)


def _actor(ledger, row):
    if row["actor_generation"]:
        # The desk's own seat. The daemon carries out its stored decision, also for an agent that is gone.
        return dict(token_verified=True, stream_id=row["actor"], session_generation=row["actor_generation"],
                    service_authenticated=True)
    record = ledger.server.operator_credential_registry.load().credentials.get(row["actor"].removeprefix("operator:"))
    if not record or record.get("revoked_at") or record.get("scope"):
        raise ValueError("thread_ledger_unauthorized")
    return dict(operator_authenticated=True, operator_principal=row["actor"])


def _claim(conn, row):
    """What the spawn's own claim and outcome prove. A refusal before the claim started nothing."""
    return conn.execute("""SELECT h.host,h.session_name,h.successor_generation,o.state,o.reason,s.status
        FROM v2_handoff_successors h LEFT JOIN v2_spawn_outcomes o USING(host,session_name)
        LEFT JOIN sessions s USING(host,session_name) WHERE h.source_stream_id=? AND h.source_generation=?
        AND h.idempotency_key=?""", (row["source_stream"], row["source_generation"], row["spawn_key"])).fetchone()


def _release(conn, row, host, name):
    """This attempt moved nothing and its seat is gone. The same source may be replaced again."""
    conn.execute("DELETE FROM v2_handoff_successors WHERE source_stream_id=? AND source_generation=? AND host=? "
                 "AND session_name=?", (row["source_stream"], row["source_generation"], host, name))


async def _start(ledger, row):
    """The key makes this start happen once. `decided` stores its successor and ends this state."""
    from sessions import VerbError

    def check(conn, error=None):
        claim = _claim(conn, row)
        if claim and claim["state"] == "failed" and claim["status"] != "open":
            _release(conn, row, claim["host"], claim["session_name"])
            return _fail(conn, row, (claim["reason"] or "spawn_failed").partition(":")[0])
        if not claim and error:
            return _fail(conn, row, error)
        return "claimed" if claim or not row["target_json"] else "free"

    found = await _write(ledger, check)
    if found is None:
        return
    if found == "claimed":
        if _late(row):
            await _recover(ledger, row, "thread_replacement_start_unconfirmed")
        return False
    try:
        await ledger.server.spawnctl.spawn({
            "type": "spawn", "schema": SCHEMA_VERSION, "spawn_profile": "desktop_manual", **json.loads(row["target_json"]),
            "handoff": True, "handoff_from_stream_id": row["source_stream"], "confirm_model_change": True,
            "request_id": row["spawn_key"], "idempotency_key": row["spawn_key"],
            "initial_prompt": row["prompt"] or "Continue this conversation. Wait for the operator if nothing is open.",
            "_auth_context": _actor(ledger, row)}, ledger.server.sessions.local_host)
    except (VerbError, ValueError) as exc:
        error = getattr(exc, "code", str(exc))
        await _write(ledger, lambda conn: check(conn, error))
    return False


async def _confirm(ledger, row):
    def check(conn):
        try:
            answer = _answer(conn, row) if _alive(conn, _successor(row)) else 0
        except ValueError:
            answer = 0
        if answer:
            return _move(conn, row, "moving", limit=MOVE_LIMIT, answer_event=answer) and None
        if answer is None and not _late(row):
            return False
        return _move(conn, row, "closing", limit=MOVE_LIMIT) and None

    return await _write(ledger, check)


async def _close(ledger, row):
    """No answer in time. From here a late one changes nothing."""
    host, name = row["successor_stream"].split(":", 1)
    sessions = ledger.server.sessions
    await sessions.close(host, name, "thread_replacement_unanswered", close_kind="spawn_rollback",
                         expected_generation=row["successor_generation"])

    def settle(conn):
        seat = _seat_conn(conn, row["successor_stream"])
        if not seat or seat["session_generation"] != row["successor_generation"] or seat["status"] != "closed":
            return False
        outcome = conn.execute("SELECT delivery_receipt FROM v2_spawn_outcomes WHERE host=? AND session_name=?",
                               (host, name)).fetchone()
        receipt = json.loads(outcome[0] or "{}").get("handoff") if outcome else None
        if receipt and handoffs.unfinished(receipt):
            handoffs.advance_conn(conn, receipt, state="cancelled", stage="confirm", recovery="complete",
                                  error_code="thread_replacement_unanswered")
        _release(conn, row, host, name)
        _fail(conn, row, "thread_replacement_unanswered")

    if await _write(ledger, settle) is False:
        if _late(row):
            await _recover(ledger, row, "thread_replacement_close_unconfirmed")
        return False


async def _finish(ledger, row):
    """The decision is final. Run the handoff to its end and release the held input."""
    ctl = ledger.server.spawnctl
    outcome = await ledger.store.get_spawn_outcome(*row["successor_stream"].split(":", 1))
    receipt = handoffs.public(outcome) if outcome else None
    if receipt and receipt["state"] != "complete":
        receipt = await handoffs.recover(ctl, receipt)
    if receipt and receipt["state"] == "complete":
        return await _write(ledger, lambda conn: _settle(conn, row) or None)
    if not receipt or receipt.get("recovery") == "manual" or _late(row):
        await _recover(ledger, row, (receipt or {}).get("error_code") or "thread_replacement_move_unconfirmed")
    return False


def _settle(conn, row):
    """Read ownership from the records alone. None settles nothing."""
    lead, source, successor = thread_leads.current_lead(conn, row["thread_id"]), _source(row), _successor(row)
    if lead == successor and _alive(conn, successor) and not _alive(conn, source):
        if _move(conn, row, "complete", error=None, settled_at=tags.timestamp()):
            import thread_chat
            thread_chat.file_replaced(conn, row["thread_id"])
            _notify(conn, row, tuple(successor.values()), "yours",
                    f"Thread {row['thread_id']} is yours now. Continue from the handoff. Waiting messages follow this one. "
                    f"Read the whole conversation with {_whole(row['thread_id'])} "
                    f"and its status with agent-orch thread-ledger thread status {row['thread_id']} --json")
        return True
    if lead == source and _alive(conn, source) and not _alive(conn, successor):
        _fail(conn, row, row["error"] or "thread_replacement_failed")
        return True
    if lead not in (source, successor) and lead and _alive(conn, lead):
        _fail(conn, row, "thread_replacement_superseded")
        return True


async def _recover(ledger, row, error):
    """Ownership is uncertain. Keep holding input and ask the desk once."""
    def hold(conn):
        if _move(conn, row, "recovery", error=error):
            desk = thread_subscription._desk_recipient(conn, ledger.composite, filing_required=False)
            _notify(conn, row, desk, "recovery",
                    f"Thread {row['thread_id']} could not finish changing its agent ({error}). Its new messages wait. "
                    f"Previous agent {row['source_stream']}, new agent {row['successor_stream'] or 'not recorded'}. "
                    f"Check both with agent-orch spawn-status {row['spawn_key']} --host {row['spawn_host']}, close the one "
                    "that must not lead and set the thread's lead. The waiting messages then go to that lead.")
    await _write(ledger, hold)


async def _check(ledger, row):
    return await _write(ledger, lambda conn: _settle(conn, row) or False)


STEPS = dict(pausing=_pause, starting=_start, confirming=_confirm, closing=_close, moving=_finish, recovery=_check)
