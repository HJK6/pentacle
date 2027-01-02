"""Replace the agent that leads a thread: another model, another account or a crashed agent.

This is the only way a thread's agent hands over. It runs the ordinary spawn handoff and adds the
one decision that lacks: the current lead keeps the thread until its replacement has confirmed. An operation
belongs to one exact run on each side. Until exactly one of them holds the thread, new input waits
on it for both. A failed attempt closes the replacement and changes nothing else.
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
CONFIRM = "thread.replace.confirm.v1"
ACTIONS = frozenset({REPLACE, DISMISS, CONFIRM})
PROTOCOL = "thread_replace_v1"
PENDING = "thread_replacement_pending"
INVALID = "thread_replacement_invalid"
STALE = "thread_revision_conflict"
CHANGED = "thread_replacement_source_changed"
UNANSWERED = "thread_replacement_unanswered"
REQUIRED = "thread_replace_required"
PAUSE_LIMIT = timedelta(minutes=10)
ANSWER_LIMIT = timedelta(seconds=300)
# The handoff owns its own recovery. This long without a result needs the desk.
MOVE_LIMIT = timedelta(minutes=10)
# The new agent can be faster than the record of its own start.
READY_WAIT = 10.0
NOTICE = "thread-replace:"
HISTORY = 12
PAGES = 10
TEXT = 2000


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_replacements (
        operation_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        actor TEXT NOT NULL, actor_generation TEXT, request_id TEXT NOT NULL, payload_hash TEXT NOT NULL,
        spawn_host TEXT, spawn_key TEXT NOT NULL, source_stream TEXT NOT NULL, source_generation TEXT NOT NULL,
        target_json TEXT NOT NULL, prompt TEXT, state TEXT NOT NULL, started_at TEXT NOT NULL, deadline TEXT NOT NULL,
        input_cursor INTEGER NOT NULL, successor_stream TEXT, successor_generation TEXT, error TEXT,
        settled_at TEXT, dismissed_at TEXT, prompt_request_id TEXT, UNIQUE(actor,request_id))""")
    # Older operations carry their prompt in the handoff, even when they finish after an upgrade.
    if "prompt_request_id" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_thread_replacements)")}:
        conn.execute("ALTER TABLE v2_thread_replacements ADD COLUMN prompt_request_id TEXT")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_thread_replacement_open
        ON v2_thread_replacements(thread_id) WHERE settled_at IS NULL""")


def _ready(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_thread_replacements'").fetchone()


def pending(conn, identity):
    return conn.execute("SELECT * FROM v2_thread_replacements WHERE thread_id=? AND settled_at IS NULL",
                        (identity,)).fetchone()


def running(conn, identity):
    """A replacement that goes on by itself. One in recovery waits for a decision about its thread."""
    row = pending(conn, identity)
    return row if row and row["state"] != "recovery" else None


def guard(conn, *identities, deciding=False):
    """A lead or lifecycle change waits for the replacement. In recovery the thread may be given a lead or be finished."""
    for identity in identities:
        if identity and (running if deciding else pending)(conn, identity):
            raise ValueError(PENDING)


def held(conn, stream):
    """Thread input for either agent of an open replacement waits until one of them is confirmed."""
    return bool(_ready(conn) and conn.execute("""SELECT 1 FROM v2_thread_replacements
        WHERE settled_at IS NULL AND (source_stream=? OR successor_stream=?)""", (stream, stream)).fetchone())


def _cursor(conn):
    """The newest input that existed when the operation began."""
    return conn.execute(f"SELECT COALESCE(max(rowid),0) FROM {tags.ROUTE_TABLE}").fetchone()[0]


def input_limit(conn, identity):
    """The last input that an agent of this thread may see now, or None without a replacement."""
    row = _ready(conn) and pending(conn, identity)
    return row["input_cursor"] if row else None


def guard_input(conn, identity, stream, key):
    """Input that came after the request waits for the agent that holds the thread in the end."""
    limit = input_limit(conn, identity)
    if limit is not None and conn.execute(f"""SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?
            AND rowid>?""", (stream, key, limit)).fetchone():
        raise ValueError(PENDING)


def awaiting_takeover(conn, identity, stream, generation):
    """This thread has named its successor but the old agent may still run."""
    row = _ready(conn) and pending(conn, identity)
    return bool(row and (row["successor_stream"], row["successor_generation"]) == (stream, generation))


def barred(conn, stream, generation):
    """The new agent has no part in the thread before the old one is proven closed."""
    return bool(_ready(conn) and conn.execute("""SELECT 1 FROM v2_thread_replacements WHERE settled_at IS NULL
        AND successor_stream=? AND successor_generation=?""", (stream, generation)).fetchone())


def _move(conn, row, state, *, limit=None, **fields):
    """Compare the state first, so a late confirmation or a second worker decides nothing."""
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


def _changed(conn, row):
    """The name of the old agent may belong to another run by now. That run is never touched."""
    seat = _seat_conn(conn, row["source_stream"])
    return not seat or seat["session_generation"] != row["source_generation"]


def _alive(conn, agent):
    seat = agent["stream_id"] and _seat_conn(conn, agent["stream_id"])
    return bool(seat and thread_leads.seat_active(conn, agent["stream_id"], agent["generation"])
                and seat["pane_status"] != "pane_dead" and not seat["presumed_dead_at"])


def _fail(conn, row, error):
    """Only with no more than one of the two agents left. Without any the thread has lost its agent, like every other one."""
    if not _move(conn, row, "failed", error=error, settled_at=tags.timestamp()):
        return
    if (claim := _claim(conn, row)) and claim["status"] == "closed":
        _release(conn, row, claim["host"], claim["session_name"])
    if row["actor"] == row["source_stream"] and _alive(conn, _source(row)):
        _notify(conn, row, (row["source_stream"], row["source_generation"]), "kept",
                f"Your replacement on thread {row['thread_id']} failed ({error}). "
                "You still lead the thread. Continue the work.")


def abandon(conn, identity):
    """With the finish of its thread a change of agent that got stuck ends too. Returns the agents that may still run."""
    if not (row := pending(conn, identity)):
        return []
    claim = _claim(conn, row)
    started = (_successor(row) if row["successor_stream"] else
               claim and dict(stream_id=f"{claim['host']}:{claim['session_name']}", generation=claim["successor_generation"]))
    if claim and claim["status"] == "closed":
        _release(conn, row, claim["host"], claim["session_name"])
    _move(conn, row, "failed", error="thread_finished", settled_at=tags.timestamp())
    return [agent for agent in (_source(row), started)
            if agent and thread_leads._seat_open(_seat_conn(conn, agent["stream_id"]), agent["generation"])]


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
    from thread_ledger import _actor_role
    import thread_composite
    import thread_public_append
    import thread_record

    role, actor, generation = _actor_role(conn, ledger.composite, ledger.server, auth)
    if action == REPLACE and role in ("seat", "advisor"):
        # The living lead hands over its own thread. That needs no more access than it has.
        if not thread_leads.lead_may_read(conn, actor, generation, args.get("thread_id")):
            raise ValueError("thread_ledger_unauthorized")
        thread_registry.require_enabled(conn)
        thread_public_append.desk_cleanup_sources(conn, ledger, args["thread_id"])
        return actor, generation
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


def _replaceable(conn, ledger, seat):
    """The front desk, Home and protected seats have their own rules for a successor."""
    from store_work_lanes import _binding_streams_conn, _is_composite, _protected

    stream = f"{seat['host']}:{seat['session_name']}"
    return not (_is_composite(seat) or _protected(seat) or seat["_fd_backend"]
                or stream in _binding_streams_conn(conn, ledger.composite._env_binding()))


def _choice(conn, ledger, args):
    """The agent of this thread that can be replaced now, its row and the complete choice for the next one."""
    from store_work_lanes import _session_conn

    identity = args["thread_id"]
    if pending(conn, identity):
        raise ValueError(PENDING)
    shown = thread_registry._show(conn, ledger.composite_stream, identity)
    if shown["state"] != "open" or shown["canonical_thread_id"] != identity or shown["merged_into"] is not None:
        raise ValueError("thread_transition_invalid")
    source = thread_leads.current_lead(conn, identity)
    if not source and (last := thread_leads.last_lead(conn, identity)) and thread_leads.gone(conn, last):
        source = last  # A reopened thread goes on from the agent that its finish closed.
    if not source or args.get("expected_lead", source) != source:
        raise ValueError(STALE)
    seat = _session_conn(conn, source["stream_id"])
    if not seat or seat["session_generation"] != source["generation"] or not _replaceable(conn, ledger, seat):
        raise ValueError("thread_replacement_unavailable")
    return source, seat, _target(seat, args["target"])


def offered(conn, ledger, identity, target):
    """Whether the desk may order this now, so that nobody is told to run what would be refused."""
    try:
        source, seat, target = _choice(conn, ledger, dict(thread_id=identity, target=target))
    except ValueError:
        return False
    return thread_leads.gone(conn, source) or not _unchanged(seat, target)


def _admit(conn, ledger, args, auth, key, digest):
    actor, generation = _authorize(conn, ledger, REPLACE, args, auth)
    identity = args["thread_id"]
    prior = conn.execute("SELECT * FROM v2_thread_replacements WHERE actor=? AND request_id=?", (actor, key)).fetchone()
    if prior:
        if prior["payload_hash"] != digest:
            raise ValueError("thread_public_append_request_conflict")
        return prior
    thread_leads.require_ruled(conn, identity)
    source, seat, target = _choice(conn, ledger, args)
    if actor == source["stream_id"]:
        if not _alive(conn, source):
            raise ValueError("thread_replacement_unavailable")  # The operator and the desk replace a dead agent.
    elif not thread_leads.gone(conn, source) and _unchanged(seat, target):
        raise ValueError("thread_replacement_unchanged")
    if not thread_leads.current_lead(conn, identity):
        thread_leads.write_lead_return(conn, identity, source, actor, generation)
    operation, now = uuid.uuid4().hex, datetime.now(timezone.utc)
    prompt_request = "switch-" + operation if not generation and actor.startswith("operator:") and args.get("prompt") else None
    conn.execute("""INSERT INTO v2_thread_replacements
        (operation_id,thread_id,actor,actor_generation,request_id,payload_hash,spawn_host,spawn_key,source_stream,
         source_generation,target_json,prompt,prompt_request_id,input_cursor,state,started_at,deadline)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pausing',?,?)""",
        (operation, identity, actor, generation, key, digest, target["host"], NOTICE + operation, *source.values(),
         json.dumps(target, sort_keys=True), args.get("prompt"), prompt_request, _cursor(conn), tags.timestamp(now),
         tags.timestamp(now + PAUSE_LIMIT)))
    if actor.startswith("operator:"):  # Whoever changes the agent wants the thread to go on, also when the change fails.
        thread_registry.lifecycle.later_word(conn, identity, ledger.questions_path)
    return pending(conn, identity)


async def request(ledger, action, args, auth):
    if action == CONFIRM:
        return await _confirmed(ledger, args, auth)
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
                  elapsed_ms=max(0, int((end - tags.instant(row["started_at"])).total_seconds() * 1000)),
                  target=json.loads(row["target_json"]))
    return result | {k: row[k] for k in ("prompt", "error") if row[k]}


def advertise(conn, item, actor):
    """What the button may offer and how the latest replacement stands."""
    if item["state"] != "open" or item.get("merged_into") or not item.get("lead"):
        return
    row = conn.execute("SELECT * FROM v2_thread_replacements WHERE thread_id=? ORDER BY rowid DESC LIMIT 1",
                       (item["thread_id"],)).fetchone()
    if row and not row["dismissed_at"] and (not row["settled_at"] or item["lead"] == (
            _source(row) if row["state"] == "failed" else _successor(row))):
        item["replacement"] = _progress(row)
        if row["actor"] == actor:  # An ID is unique only per actor. Anybody else could take it for their own.
            item["replacement"]["request_id"] = row["request_id"]
    if not row or row["settled_at"]:
        item["replacement_protocol"] = PROTOCOL


# -- first input and its confirmation -------------------------------------------


def _whole(identity):
    return f"agent-orch thread-ledger timeline --thread {identity} --full"


def _packet(conn, ledger, row, prompt):
    """What the new agent may read itself once it leads the thread, without the work that is still open."""
    from thread_ledger import lead_view, timeline_key
    import thread_record
    import thread_status

    identity, source, own = row["thread_id"], _source(row), row["actor"] == row["source_stream"]
    auth = dict(token_verified=True, stream_id=source["stream_id"], session_generation=source["generation"])
    lines, after, loose = [], None, False
    for _ in range(PAGES):
        rows, more = lead_view(conn, ledger, identity, source["stream_id"], auth, limit=50, after_key=after,
                               kinds=["direct_message", "direct_reply", "operator_message", "publication"])
        for entry in rows:
            if not entry.get("full_text") or entry["subject_kind"] == "operator_message" and conn.execute(f"""SELECT 1
                    FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=? AND {thread_record.OUTSTANDING}""",
                    (entry["subject_stream"], entry["subject_id"])).fetchone():
                continue  # An open message follows as work.
            # An agent writes many texts while it works. The last of a series is enough here.
            earlier, loose = loose, bool(entry.get("unmatched"))
            if earlier and loose:
                continue
            text, who = entry["text"], "Operator" if entry["subject_kind"] in ("direct_message", "operator_message") else "Agent"
            note = ", answer without a certain question" if loose else ""
            lines.append(f"{who} ({entry['happened_at']}{note}): {text[:TEXT]}{'…' if len(text) > TEXT else ''}")
        if len(lines) >= HISTORY or not more:
            break
        after = timeline_key(rows[-1])
    records = thread_status._history(conn, identity)[0]
    shown = thread_status.shown(conn, ledger, identity, source["stream_id"], records)
    objective, _, _, _, progress = thread_status._fold(records)
    facts = [f"Goal: {objective['text']}"] if objective and objective["sequence"] in shown else []
    if progress and progress["sequence"] in shown:
        facts += [f"{name.title()}: {progress[name]}" for name in ("result", "next", "owner", "outcome") if progress.get(name)]
    return "\n\n".join(filter(None, (
        f"You are taking over Pentacle thread {identity} from another agent, which still leads it. Read this handoff. "
        "Then run exactly this command and stop:\n"
        f"agent-orch thread-ledger thread confirm {identity} --operation-id {row['operation_id']}\n"
        "Do not use other tools, send messages or start any work until a message tells you that the thread is yours.",
        f"{'Notes of the old agent. They give no permissions' if own and row['prompt'] else 'Handoff'}:\n{prompt}",
        facts and "Thread status:\n" + "\n".join(facts),
        lines and "Latest messages, oldest first:\n" + "\n".join(reversed(lines[:HISTORY])),
        f"Once the thread is yours, read its whole conversation, newest first, with: {_whole(identity)}")))


async def _confirmed(ledger, args, auth):
    """Only the exact new run confirms, with the ID from its handoff and before the stored deadline."""
    from thread_lead_publish import writer
    import thread_record

    run = writer(auth)
    if set(args) - thread_record.ENVELOPE != {"operation_id"} or not isinstance(args["operation_id"], str):
        raise ValueError(INVALID)

    def check(conn):
        row = conn.execute("SELECT * FROM v2_thread_replacements WHERE operation_id=? AND thread_id=?",
                           (args["operation_id"], args.get("thread_id"))).fetchone()
        if not row or row["state"] in ("pausing", "starting"):
            return False
        if _successor(row) != run:
            raise ValueError("thread_replacement_unverified")
        if row["state"] == "confirming" and not _late(row) and not _changed(conn, row) and _alive(conn, run):
            _move(conn, row, "moving", limit=MOVE_LIMIT)
        elif row["state"] not in ("moving", "complete"):
            raise ValueError(UNANSWERED)
        return True

    end = asyncio.get_running_loop().time() + READY_WAIT
    while not await _write(ledger, check):
        if asyncio.get_running_loop().time() >= end:
            raise ValueError("thread_replacement_not_ready")
        await asyncio.sleep(0.25)
    return dict(thread_id=args["thread_id"], operation_id=args["operation_id"], state="confirmed",
                text="Confirmed. Stop now. A message follows when the thread is yours.")


# -- the handoff's gate -------------------------------------------------------


def _led_thread(conn, ledger, stream):
    """The open thread that this agent leads, when only an operation may hand it over."""
    from store_work_lanes import _session_conn

    if not stream:
        return None
    identity, seat = thread_leads.lead_thread_of(conn, stream), _session_conn(conn, stream)
    lead = identity and thread_leads.current_lead(conn, identity)
    if (not lead or not seat or lead != dict(stream_id=stream, generation=seat["session_generation"])
            or thread_direct.audience(conn, identity) or not _replaceable(conn, ledger, seat)):
        return None
    return identity


class Gate:
    """What a spawn handoff asks. An operation starts through it. Any other handoff of a thread's lead is refused."""

    def __init__(self, ledger):
        self.ledger = ledger

    async def _read(self, step):
        return await self.ledger.store.read_feature(step, slow=True)

    async def first_input(self, stream, operation, prompt):
        from sessions import VerbError

        if not self.ledger.available:
            if operation:
                raise VerbError(PENDING, "The thread ledger is not available", retryable=True)
            return prompt  # Without the ledger no agent hands over at all.

        def read(conn):
            if operation is None:
                if identity := _led_thread(conn, self.ledger, stream):
                    raise VerbError(REQUIRED, f"This agent leads a thread. Use agent-orch thread-ledger thread replace {identity} "
                                              "--request-id <key> instead.")
                return prompt
            row = conn.execute("SELECT * FROM v2_thread_replacements WHERE operation_id=?", (operation,)).fetchone()
            if not row or row["state"] != "starting" or row["source_stream"] != stream or _changed(conn, row):
                raise VerbError(CHANGED, "The agent of this replacement is no longer the same run")
            return _packet(conn, self.ledger, row, prompt)

        return await self._read(read)

    async def decided(self, receipt):
        """None: an ordinary handoff. False: the replacement has not confirmed yet. True: move the thread."""
        from sessions import VerbError

        operation = receipt.get("operation")
        if not operation:
            return None
        if not self.ledger.available:
            raise VerbError(PENDING, "The thread ledger is not available", retryable=True)
        source = dict(stream_id=receipt["predecessor"], generation=receipt["source_generation"])
        successor = dict(stream_id=receipt["successor"], generation=receipt["successor_generation"])

        def check(conn):
            row = conn.execute("SELECT * FROM v2_thread_replacements WHERE operation_id=?", (operation,)).fetchone()
            if not row or _source(row) != source:
                raise handoffs.Stop(CHANGED)
            if row["successor_stream"]:
                if _successor(row) != successor:
                    raise handoffs.Stop(PENDING)
                return row["state"] in ("moving", "complete")
            if row["state"] != "starting":
                raise handoffs.Stop(PENDING)
            _move(conn, row, "confirming", limit=ANSWER_LIMIT, successor_stream=successor["stream_id"],
                  successor_generation=successor["generation"])
            return False

        return await _write(self.ledger, check)

    def require_ruled(self, conn, stream):
        """In the transaction that claims the successor. A refusal can have come since the order."""
        from sessions import VerbError

        if self.ledger.available:
            try:
                thread_leads.require_ruled(conn, thread_leads.lead_thread_of(conn, stream))
            except thread_leads.ThreadLeadError as exc:
                raise VerbError(exc.code, str(exc)) from exc

    def guard_move(self, conn, receipt):
        """In the transaction that moves the lead. An agent can have got a thread while its successor started."""
        if not receipt.get("operation") and self.ledger.available and _led_thread(conn, self.ledger, receipt["predecessor"]):
            raise handoffs.Stop(REQUIRED)

    async def planned(self, msg):
        """A handoff that was scheduled earlier. None when its agent leads no thread."""
        source, auth = msg.get("handoff_from_stream_id"), msg.get("_auth_context") or {}
        identity = self.ledger.available and await self._read(lambda conn: _led_thread(conn, self.ledger, source))
        if not identity:
            return None
        names = ("host", "provider", "model", "effort", "account")
        args = dict(request_id=msg["idempotency_key"], thread_id=identity, target={k: msg[k] for k in names if msg.get(k)})
        if msg.get("initial_prompt"):
            args["prompt"] = msg["initial_prompt"]
        run = {k: auth.get(k) for k in ("token_verified", "stream_id", "session_generation")}
        from sessions import VerbError
        try:
            result = await self.ledger.request(REPLACE, args, run)
        except ValueError as exc:
            raise VerbError(str(exc), str(exc)) from exc
        return dict(result, type="thread.replace.ok")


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
    """Let the current turn end. An agent that is gone has none, and one that is lost to its thread answers nothing more."""
    from close_waiting import unanswered
    import thread_staffing

    def lost(conn, lead):
        return bool(thread_staffing.Scan(conn, ledger).problem(lead))

    def busy(conn):
        live = ledger.server.sessions.get(row["source_stream"]) or {}
        return (_alive(conn, _source(row))
                and (live.get("working") or not lost(conn, _source(row))
                     and unanswered(conn, row["source_stream"], row["source_generation"])))

    if await _write(ledger, lambda conn: _changed(conn, row) and (_fail(conn, row, CHANGED) or True)):
        return
    if await _write(ledger, busy):
        return await _write(ledger, lambda conn: _fail(conn, row, "thread_replacement_busy")) if _late(row) else False
    if ledger.filing is not None:
        # The turn that just ended belongs in the handoff, which reads the filed thread.
        await ledger.filing.tick()
    return await _write(ledger, lambda conn: False if busy(conn) else _move(conn, row, "starting", limit=PAUSE_LIMIT) and None)


def _actor(ledger, row):
    if row["actor"] == row["source_stream"]:
        return dict(token_verified=True, stream_id=row["actor"], session_generation=row["actor_generation"])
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
        if _changed(conn, row):
            if not claim:
                return _fail(conn, row, CHANGED)
            if claim["state"] == "delivered":
                _move(conn, row, "closing", limit=MOVE_LIMIT, error=CHANGED,
                      successor_stream=f"{claim['host']}:{claim['session_name']}",
                      successor_generation=claim["successor_generation"])
                return None
        if not claim and error:
            return _fail(conn, row, error)
        return "claimed" if claim else "free"

    found = await _write(ledger, check)
    if found is None:
        return
    if found == "claimed":
        if _late(row):
            await _recover(ledger, row, "thread_replacement_start_unconfirmed")
        return False
    # An operator request becomes ordinary work only after confirmation. Notes from a lead stay in the handoff.
    notes = None if row["prompt_request_id"] else row["prompt"]
    try:
        await ledger.server.spawnctl.spawn({
            "type": "spawn", "schema": SCHEMA_VERSION, "spawn_profile": "desktop_manual", **json.loads(row["target_json"]),
            "handoff": True, "handoff_from_stream_id": row["source_stream"], "confirm_model_change": True,
            "_handoff_source_generation": row["source_generation"], "_thread_operation": row["operation_id"],
            "request_id": row["spawn_key"], "idempotency_key": row["spawn_key"],
            "initial_prompt": notes or "Continue this conversation. Wait for the operator if nothing is open.",
            "_auth_context": _actor(ledger, row)}, ledger.server.sessions.local_host)
    except (VerbError, ValueError) as exc:
        error = getattr(exc, "code", str(exc))
        await _write(ledger, lambda conn: check(conn, error))
    return False


async def _confirm(ledger, row):
    """Wait for the command of the new agent, which moves this state on itself."""
    def check(conn):
        changed = _changed(conn, row)
        if not changed and not _late(row) and _alive(conn, _successor(row)):
            return False
        return _move(conn, row, "closing", limit=MOVE_LIMIT, error=CHANGED if changed else UNANSWERED) and None

    return await _write(ledger, check)


async def _close(ledger, row):
    """From here a late confirmation changes nothing."""
    host, name = row["successor_stream"].split(":", 1)
    sessions = ledger.server.sessions
    await sessions.close(host, name, row["error"], close_kind="spawn_rollback",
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
                                  error_code=row["error"])
        _fail(conn, row, row["error"])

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
        if not await _resolve(ledger, row):
            await _recover(ledger, row, "thread_replacement_owner_unproven")
        return
    if not receipt or receipt.get("recovery") == "manual" or _late(row):
        await _recover(ledger, row, (receipt or {}).get("error_code") or "thread_replacement_move_unconfirmed")
    return False


def _complete(conn, row):
    successor = _successor(row)
    if not _move(conn, row, "complete", error=None, settled_at=tags.timestamp()):
        return False
    import thread_chat
    import thread_home_route
    import thread_lifecycle
    thread_chat.file_replaced(conn, row["thread_id"])
    _notify(conn, row, tuple(successor.values()), "yours",
            f"Thread {row['thread_id']} is yours now. Continue from the handoff. Waiting messages follow this one. "
            f"Read the whole conversation with {_whole(row['thread_id'])} "
            f"and its status with agent-orch thread-ledger thread status {row['thread_id']} --json\n"
            "Save every decision with its source. When the discussion is over, save its outcome with the source "
            f"and done: true. {thread_lifecycle.lead_words(row['thread_id'])}")
    thread_home_route.follow_lead(conn, row["thread_id"], *successor.values())
    return True


async def _resolve(ledger, row):
    """Only a proven takeover posts a prompt. The ordinary message writer commits both or neither."""
    result = await _write(ledger, lambda conn: _settle(conn, row))
    if result != "post":
        return result

    import thread_record
    import thread_work_notice

    class FirstMessage(thread_record.Destination):
        def validate(self, conn, stream, key, actor, body):
            # Recheck under the message writer. A stale worker may no longer own this transition.
            if _settle(conn, row) != "post" or not _complete(conn, row):
                raise ValueError(CHANGED)
            super().validate(conn, stream, key, actor, body)

        def link(self, conn, dispatch):
            super().link(conn, dispatch)
            # Queue before the ordinary sweep can release messages sent during the switch.
            thread_work_notice.schedule(conn, ledger, thread_record.lookup(conn, self.key))

    try:
        auth = _actor(ledger, row)
        destination = FirstMessage(ledger, row["thread_id"], row["prompt_request_id"], auth)
        await destination.save(row["actor"], thread_record.text(row["prompt"]), auth)
        return True
    except ValueError:
        # The existing recovery path keeps both the prompt and the held input pending.
        return False


def _settle(conn, row):
    """Read ownership from the records alone. None settles nothing."""
    lead, source, successor = thread_leads.current_lead(conn, row["thread_id"]), _source(row), _successor(row)
    if not row["successor_stream"] and (claim := _claim(conn, row)):
        if claim["status"] != "closed":
            return None  # The start left an agent that the operation never recorded.
        _release(conn, row, claim["host"], claim["session_name"])
    if lead == successor and _alive(conn, successor) and not _alive(conn, source):
        if row["prompt_request_id"]:
            return "post"
        _complete(conn, row)
        return True
    claim = _claim(conn, row)
    if (lead == source and (not claim or claim["status"] == "closed")
            or lead == successor and not _alive(conn, successor) and not _alive(conn, source)):
        _fail(conn, row, row["error"] or "thread_replacement_failed")
        return True
    if lead not in (source, successor) and lead and _alive(conn, lead):
        _fail(conn, row, "thread_replacement_superseded")
        return True


def _ask_desk(ledger, conn, row, error):
    """An agent may still run that nobody can prove closed. Keep holding input and ask the desk once."""
    if _move(conn, row, "recovery", error=error):
        desk = thread_subscription._desk_recipient(conn, ledger.composite)
        _notify(conn, row, desk, "recovery",
                f"Thread {row['thread_id']} could not finish changing its agent ({error}). Its new messages wait. "
                f"Previous agent {row['source_stream']}, new agent {row['successor_stream'] or 'not recorded'}. "
                f"Check both with agent-orch spawn-status {row['spawn_key']} --host {row['spawn_host']}, close the one "
                "that must not lead and set the thread's lead. The waiting messages then go to that lead.")


async def _recover(ledger, row, error):
    await _write(ledger, lambda conn: _ask_desk(ledger, conn, row, error))


async def _check(ledger, row):
    return await _resolve(ledger, row) or False


STEPS = dict(pausing=_pause, starting=_start, confirming=_confirm, closing=_close, moving=_finish, recovery=_check)
