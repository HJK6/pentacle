"""One desk task for every open thread that has nobody to answer or nothing left to discuss."""

from contextlib import ExitStack
from datetime import datetime, timezone
from functools import cached_property, partial
import hashlib
import json
import shlex
from time import time
import uuid

from account_store import AccountStore
import agent_stop
from store_assistant_binding import _seat_conn
from store_lifecycle_authority import configured, front_desk_principal
import store_work_lanes
import thread_direct
import thread_leads
import thread_public_append
import thread_registry
import thread_discussion
import thread_remaining
import thread_replace
import thread_review as review
import thread_review_events
import thread_subscription
import thread_tags as tags
import work_lane_vacancy


# -- the one task of a thread --------------------------------------------------
#
# An open task can have several causes. A discussion decision settles only its own cause.

LOSS, DONE, FINISH, ENDED, FILING = "loss", "done", "finish", "ended", "filing"
COLUMNS = dict(task_id="TEXT", task_reasons="TEXT", task_due_at="TEXT", task_end="TEXT", finish_intent="TEXT",
               judgment="TEXT", early_input="TEXT", hold_frontier="TEXT")
#: An open task is told again after this long, and after a failed delivery after that long.
REMIND_S, RETRY_S = 300, 30
#: A finish or a replacement on its way is no reason to remind. A finish that still waits after this long is.
WAITING_S = 3600


def initialize(conn):
    have = {row[1] for row in conn.execute("PRAGMA table_info(v2_thread_review_jobs)")}
    if "judgment" not in have and {"task_due_at", "finish_intent"} <= have:
        conn.execute("UPDATE v2_thread_review_jobs SET task_due_at=NULL WHERE finish_intent IS NULL")
    for name, kind in COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE v2_thread_review_jobs ADD COLUMN {name} {kind}")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_task_open ON v2_thread_review_jobs(thread_id)
        WHERE task_id IS NOT NULL AND task_end IS NULL""")
    # Earlier assessments could keep a discussion open for background work. Recheck once
    # on upgrade, leaving holds, receipts and the retry time of a pending finish intact.
    conn.execute("""UPDATE v2_thread_review_jobs SET task_due_at=NULL
        WHERE finish_intent IS NULL AND task_due_at IS NOT NULL
        AND (judgment IS NOT NULL OR json_extract(task_end,'$.kind') IN ('ready','reviewed'))
        AND json_extract(judgment,'$.discussion_only') IS NULL""")
    thread_registry.lifecycle.mark_start(conn)


def open_task(conn, thread_id):
    return conn.execute("""SELECT thread_id,task_id,task_reasons,task_due_at,finish_intent FROM v2_thread_review_jobs
        WHERE thread_id=? AND task_id IS NOT NULL AND task_end IS NULL""", (thread_id,)).fetchone()


def _causes(task):
    return {item["cause"]: item for item in json.loads(task["task_reasons"])}


def require_task(conn, thread_id, reason, *, intent=None, **facts):
    """In the caller's transaction: the ID of the thread's one open task, with this cause added to it.

    `intent` is a finish that has to wait. The regular check repeats it at its `retry_at`."""
    task = open_task(conn, thread_id)
    causes = _causes(task) if task else {}
    waited = json.loads(task["finish_intent"] or "{}") if task else {}
    if intent and intent["actor"]["role"] == "operator":
        causes.pop(ENDED, None)
    fresh = intent is not None and intent["request_id"] != waited.get("request_id")
    if reason == DONE and DONE in causes and causes[DONE].get("input") == facts.get("input"):
        return task["task_id"]
    if reason not in causes or fresh or facts:
        try:
            lead = thread_leads.current_assignment(conn, thread_id)
        except thread_leads.ThreadLeadError:
            lead = None
        causes[reason] = {"cause": reason, "at": tags.timestamp(), "assignment": lead and lead["assignment_sequence"], **facts}
    identity = task["task_id"] if task else "task-" + uuid.uuid4().hex
    stored = json.dumps(intent, sort_keys=True) if intent is not None else task and task["finish_intent"]
    due_at = task and task["task_due_at"]
    if intent is not None:  # What ends without an event of its own is looked at with every reminder.
        due_at = intent.get("retry_at") or tags.timestamp(datetime.fromtimestamp(time() + REMIND_S, timezone.utc))
    # A new row must not wake the rolling review, whose rows start dirty.
    conn.execute("""INSERT INTO v2_thread_review_jobs(thread_id,dirty,task_id,task_reasons,task_due_at,finish_intent)
        VALUES (?,0,?,?,?,?) ON CONFLICT(thread_id) DO UPDATE SET task_id=excluded.task_id,task_end=NULL,
        task_reasons=excluded.task_reasons,task_due_at=excluded.task_due_at,finish_intent=excluded.finish_intent""",
        (thread_id, identity, json.dumps(list(causes.values()), sort_keys=True), due_at, stored))
    return identity


def asked(conn, intent):
    """What the operator asked for themselves with this finish, and when. Called while its task is open."""
    if intent["actor"]["role"] == "operator":
        kind = "approval" if "answer" in intent else "Delete"
        return f"{kind} of {_causes(open_task(conn, intent['thread_id']))[FINISH]['at']}"


def ended(conn, intent, code):
    """What the operator asked for themselves never ends without the desk hearing of it."""
    thread = intent["thread_id"]
    if not (deleted := asked(conn, intent)):
        return
    title = conn.execute("""SELECT title FROM v2_thread_events WHERE thread_id=? AND operation IN ('opened','renamed')
        ORDER BY sequence DESC LIMIT 1""", (thread,)).fetchone()[0]
    _name(conn, thread_registry.canonical_thread_id(conn, thread), [dict(deleted=deleted, title=title, refused=code)])


def _name(conn, thread, items):
    task = open_task(conn, thread)
    before = _causes(task).get(ENDED, {}).get("asked", []) if task else []
    require_task(conn, thread, ENDED, asked=[*before, *(item for item in items if item not in before)])


def merged(conn, thread, survivor):
    """Nobody sees the task of a thread that is part of another one, so what it says of the operator's Delete moves."""
    task = open_task(conn, thread)
    if task and (cause := _causes(task).get(ENDED)):
        _name(conn, survivor, cause["asked"])


def _end(conn, thread_id, kind, **facts):
    conn.execute("""UPDATE v2_thread_review_jobs SET task_end=?,task_due_at=NULL,finish_intent=NULL
        WHERE thread_id=? AND task_id IS NOT NULL AND task_end IS NULL""",
        (json.dumps({"kind": kind, "at": tags.timestamp(), **facts}, sort_keys=True), thread_id))


def _drop(conn, task, *reasons, kind="resumed", **facts):
    """These causes no longer hold. Without another one the task has ended. A finish on its way goes on."""
    causes = {name: item for name, item in _causes(task).items() if name not in reasons}
    if causes:
        conn.execute("UPDATE v2_thread_review_jobs SET task_reasons=? WHERE thread_id=?",
                     (json.dumps(list(causes.values()), sort_keys=True), task["thread_id"]))
    else:
        _end(conn, task["thread_id"], kind, **facts)


def finish_task(conn, thread_id, finish_sequence):
    """In the transaction of a finish: end the task with its receipt."""
    _end(conn, thread_id, "finished", sequence=finish_sequence)


def _ready_key(task, lead):
    # One word of the desk covers one incident and one exact run in one assignment.
    facts = [task["task_id"], task["thread_id"], lead["assignment_sequence"], lead["stream_id"], lead["generation"]]
    return "ready-" + hashlib.sha256(json.dumps(facts).encode()).hexdigest()[:20]


def due(conn, ledger, desk):
    """The open tasks this desk sees, each with the `ready_key` it may confirm."""
    if desk != (thread_subscription._desk_recipient(conn, ledger.composite) or (None,))[0]:
        return []
    scan, items = Scan(conn, ledger), []
    for row in conn.execute(thread_registry.CURRENT, (ledger.composite_stream,)).fetchall():
        task = open_task(conn, row["thread_id"]) if row["state"] == "open" else None
        standing = task and scan.standing(row["thread_id"])
        if not standing:
            continue
        lead, problem = standing
        task = scan.present(task)
        if not task:
            continue
        ready = _ready_key(task, lead) if lead and not problem and not set(_causes(task)) <= {DONE, FILING} else None
        items.append(dict(thread_id=row["thread_id"], title=row["title"], task_id=task["task_id"],
                          reasons=list(_causes(task)), since=min(c["at"] for c in _causes(task).values()),
                          retry_at=task["task_due_at"], lead=lead and dict(lead), ready_key=ready,
                          text=_body(scan, task, lead, problem)))
    return items


def confirm_ready(conn, thread_id, stream, key, reference, desk):
    """The desk's word that this agent has read the thread. It ends the task and assigns nobody."""
    row = conn.execute("SELECT task_id,task_end FROM v2_thread_review_jobs WHERE thread_id=?", (thread_id,)).fetchone()
    receipt = dict(by=list(desk), stream=stream, key=key, reference=reference)
    ended = json.loads(row["task_end"]) if row and row["task_end"] else {}
    if ended.get("kind") == "ready" and all(ended.get(name) == value for name, value in receipt.items()):
        return dict(thread_id=thread_id, task_id=row["task_id"], state="ready")
    task, lead = open_task(conn, thread_id), thread_leads.current_assignment(conn, thread_id)
    if (not task or not lead or lead["stream_id"] != stream or key != _ready_key(task, lead)
            or not thread_leads.qualifies(conn, thread_id) or agent_stop.current(conn, stream)):
        raise ValueError("thread_ready_stale")
    told = conn.execute("SELECT reply,created_at FROM v2_tell_deliveries WHERE tell_id=?", (reference,)).fetchone()
    delivery = (json.loads(told["reply"]).get("delivery") or {}) if told else {}
    assigned = conn.execute("SELECT created_at FROM v2_thread_events WHERE sequence=?",
                            (lead["assignment_sequence"],)).fetchone()[0]
    causes = _causes(task)
    # A finish that waits was decided for the thread, whoever leads it. It ends by itself or by a new decision.
    ending = [name for name in causes if name not in (DONE, FILING) and (name != FINISH or not task["finish_intent"])]
    since = max(tags.instant(at) for at in (assigned, *(causes[name]["at"] for name in ending)))
    # The agent's own message to this desk proves both that it runs and that it can answer.
    if ((delivery.get("from_stream_id"), delivery.get("to_stream_id")) != (stream, desk[0])
            or told["created_at"] < since.timestamp()):
        raise ValueError("thread_ready_reference_invalid")
    receipt["staffing_only"] = True
    _drop(conn, task, *ending, kind="ready", **receipt)
    return dict(thread_id=thread_id, task_id=task["task_id"], state="ready")


def _owed(conn, thread):
    """How many answers the thread still owes. Doubtful ones count. What passed to the desk at an earlier finish does not."""
    from thread_native import _open_inputs
    from thread_record import pending_rows
    import thread_duties

    sources = thread_registry.thread_source_ids(conn, thread)
    stream = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (thread,)).fetchone()[0]
    found = [(kind, key, chat) for kind, chat, key in _open_inputs(conn, thread)]
    found += [("operator_message", row["input_request_id"], None) for row in pending_rows(conn, sources, 0, -1)]
    return sum(not any(thread_duties.taken(conn, stream, source, *item) for source in sources) for item in found)


def _last_answer(scan, thread, lead):
    """Only the visible chat of this thread or its confirmed replacement, during this assignment."""
    import thread_chat
    from thread_turn_boundary import FINAL

    if not lead:
        return
    conn = scan.conn
    stream, generation = lead["stream_id"], lead["generation"]
    try:
        binding = dict(stream_id=stream, generation=generation)
        if not thread_chat._visible_lead(conn, scan.ledger.composite_stream, thread, binding):
            return
        seat = _seat_conn(conn, stream)
        if not conn.execute("""SELECT 1 FROM v2_thread_chats WHERE thread_id=? AND stream_id=? AND generation=?""",
                            (thread, stream, generation)).fetchone():
            # The spawn key names the replacement. Never scan completed handoffs.
            spawn = conn.execute("SELECT idempotency_key FROM v2_spawn_outcomes WHERE host=? AND session_name=?",
                                 (seat["host"], seat["session_name"])).fetchone()
            if not spawn or not (spawn[0] or "").startswith(thread_replace.NOTICE):
                return
            operation = spawn[0].removeprefix(thread_replace.NOTICE)
            if not conn.execute("""SELECT 1 FROM v2_thread_replacements WHERE operation_id=? AND thread_id=?
                    AND successor_stream=? AND successor_generation=? AND state='complete'""",
                    (operation, thread, stream, generation)).fetchone():
                return
        # A handoff can put the latest answer beyond the filed timeline. Bound the lookup to the recent tail.
        row = conn.execute(f"""SELECT event_json FROM (
                SELECT event_id,event_ts,event_json FROM session_event_tail WHERE stream_id=? AND session_created_at=?
                ORDER BY event_id DESC LIMIT 64)
            WHERE julianday(event_ts) >= (SELECT julianday(created_at) FROM v2_thread_events WHERE sequence=?)
            AND {FINAL} AND coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0 ORDER BY event_id DESC LIMIT 1""",
            (stream, seat["created_at"], lead["assignment_sequence"])).fetchone()
        if row and (text := json.loads(row[0]).get("text")):
            return thread_remaining.excerpt(text)
    except thread_remaining.status.SOURCE_ERRORS:
        return None


def _body(scan, task, lead, problem, *, retry=False, told=False):
    """Which thread, why, what it owes, and the commands ready to copy. Each one is accepted as things stand now."""
    conn = scan.conn
    thread, causes, ledger = task["thread_id"], _causes(task), "agent-orch thread-ledger thread"
    title = conn.execute("""SELECT title FROM v2_thread_events WHERE thread_id=? AND operation IN ('opened','renamed')
        ORDER BY sequence DESC LIMIT 1""", (thread,)).fetchone()[0]
    why = [problem] if problem else ["It has a new agent that has not told you yet that it has read the thread."] * (LOSS in causes)
    assess = DONE in causes and thread_review_events.enabled(conn)
    if DONE in causes and FILING not in causes:
        if retry:
            why.append("The same discussion check is still pending.")
        why.append("Read the latest operator exchange and the current agent's answer, including any handoff. "
                   "The timeline may end before a change of agent. "
                   "Keep open for a reply, decision or requested follow-up here, including a result the operator "
                   "will bring back. Respect requests to wait or preview. "
                   "Finish the thread when the conversation is over. "
                   "Before the quiet hour, only a clear request of the operator to close it, in the main chat or in the thread, ends it. Words about a "
                   "question do not, such as \"one short answer from each of you please, then it's done\". "
                   "If its last answer is less than an hour old, first keep it open until an hour after that answer "
                   "with thread place --keep-open-until. "
                   "A promised update or work still running is no reason to keep the thread open. "
                   "Before finishing, make sure continuing work has an owner. Send progress and promised updates in the main chat.")
        if assess:
            why.append("To keep open, use thread place with review kind open. "
                       "Say who owes what. Include the duty ID if one applies.")
    if DONE in causes:
        why += _unwritten(conn, thread, causes[DONE].get("input")) + thread_remaining.unconfirmed(
            conn, scan.ledger, thread, context=FILING not in causes)
    intent = json.loads(task["finish_intent"] or "{}")
    if FINISH in causes:
        words = thread_registry.lifecycle
        if intent:
            why.append(words.wait_words(intent["wait_code"], intent["retry_at"]))
        elif ENDED not in causes:
            why.append("A finish that waited no longer fits. " + words.refused_words(causes[FINISH].get("refused")))
    if ENDED in causes:
        why += [f"The operator's {item['deleted']} for \"{item['title']}\" ended without closing it. "
                + thread_registry.lifecycle.refused_words(item["refused"]) for item in causes[ENDED]["asked"]]
    if FILING in causes and not told:
        waiting = ", ".join(causes[FILING]["answers"])
        why.append(f"An answer the operator gave on a card is not filed in this thread yet: {waiting}. Until it is, "
                   "do not judge or finish the thread. It is checked again once the answer is filed.")
    owed = _owed(conn, thread)
    lines = [f'"{title}" needs you.', *why]
    if DONE in causes and FILING not in causes:
        if owed:
            lines.append(f"Messages marked waiting: {owed}. Check whether a reply is actually due.")
        if answer := _last_answer(scan, thread, lead):
            lines.append(f"Latest answer from {lead['stream_id']}: {answer}")
        elif lead:
            lines.append(f"Check the current agent's conversation with {lead['stream_id']} before deciding.")
    else:
        lines.append(f"You owe {owed} answer{'' if owed == 1 else 's'} there." if owed else "No answer is owed there.")
    if owed and thread_leads.gone(conn, lead):  # Until there is an agent the desk may answer itself.
        lines += ["To read them and answer yourself:", f"{ledger} pending-replies {thread} --json"]
    if set(causes) == {FILING}:
        return "\n".join(lines)
    if lead and not problem:
        if LOSS in causes or (not intent and not assess):
            lines += [f"To go on with {lead['stream_id']}, let it read the thread and tell you so. Then:",
                      f"{ledger} lead set {thread} --stream {lead['stream_id']} --ready-for {_ready_key(task, lead)} --reference TELL_ID"]
    else:
        lines += _new_agent(scan, task)
    if FILING in causes:
        return "\n".join(lines)
    revision = thread_registry.revision(conn, thread, scan.ledger.questions_path)
    return "\n".join([*lines, "Finishing transfers any remaining duties to you.",
                      f'{ledger} finish {thread} --expected-revision {revision} --reason "ONE LINE FOR THE OPERATOR"'])


def _unwritten(conn, thread, key):
    """Whether the check counts from the opening, and whether its chat is empty. Any doubt means it is not."""
    if not key or key[0] != "thread_event":
        return []
    import thread_chat

    try:
        chat = thread_chat._plus_opening(conn, thread)
        empty = chat is not None and not any(table and conn.execute(f"""SELECT 1 FROM {table} WHERE stream_id=?
            AND json_extract(event_json,'$.kind') IN ('USER','TELL','ASSIST_TEXT') LIMIT 1""", (chat["stream_id"],)).fetchone()
            for table in ("main.session_event_tail", tags.archived_event_table(conn)))
    except thread_remaining.status.SOURCE_ERRORS:
        empty = False
    if empty:
        return ["Nobody has written in this chat since it opened. It can be finished without asking its agent."]
    return ["The operator has not written in this thread since it opened."]


def _new_agent(scan, task):
    """How the thread gets another agent now. The model stays as it was ordered."""
    conn, thread, ledger = scan.conn, task["thread_id"], "agent-orch thread-ledger thread"
    lead = thread_leads.current_lead(conn, thread) or thread_leads.last_lead(conn, thread)
    change = thread_replace.pending(conn, thread)
    if change and change["state"] != "recovery":
        return ["A new agent is on its way."]
    stop = lead and agent_stop.current(conn, lead["stream_id"])
    if stop and stop["stop_cause"] == agent_stop.REFUSAL:
        return ["Nobody gets its work before you have judged what was refused:", "agent-orch agent-stop list"]
    target = {} if not stop else dict(model=stop["requested_model"], effort=stop["requested_effort"])
    lines = []
    if lead and (account := scan.account(lead)):
        alias = scan.spare(lead)
        if alias:
            target["account"] = alias
        else:
            lines, lead = [f"{account} No other account of the same provider is free now."], None
    if lead and all(target.values()) and thread_replace.offered(conn, scan.ledger, thread, target):
        # Each attempt is a request of its own. The same command twice is one attempt.
        tried = conn.execute("SELECT count(*) FROM v2_thread_replacements WHERE thread_id=?", (thread,)).fetchone()[0]
        choice = "".join(f" --{name} {shlex.quote(value)}" for name, value in target.items())
        return ["For a new agent, which reads the thread first:",
                f"{ledger} replace {thread} --request-id {task['task_id']}-{tried + 1}{choice}"]
    if change:
        lines.append("Its last change of agent got stuck. Close the agent that must not lead it.")
    return [*lines, "To give it to an agent that is free, which reads the thread first:", f"{ledger} lead set {thread} --stream AGENT"]


async def retry(ledger):
    """Try each finish again that had to wait. When the thread has changed since, the desk decides again."""
    def waiting(conn):
        return conn.execute(
            """SELECT thread_id,task_id,finish_intent,task_due_at FROM v2_thread_review_jobs WHERE task_id IS NOT NULL
            AND task_end IS NULL AND finish_intent IS NOT NULL AND task_due_at<=?""",
            (tags.timestamp(datetime.fromtimestamp(time(), timezone.utc)),)).fetchall()

    for read in await ledger.store.read_feature(waiting):
        thread, intent = read["thread_id"], json.loads(read["finish_intent"])
        try:
            await thread_registry.lifecycle.repeat(ledger, intent)
        except ValueError as exc:
            def give_back(conn, code=str(exc).partition(":")[0]):
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    task = open_task(conn, thread)
                    if not task or any(task[name] != read[name] for name in ("task_id", "finish_intent", "task_due_at")):
                        return  # Another word came in between. This check says nothing about it.
                    thread_registry.lifecycle.refuse(conn, intent, code)
                    ended(conn, intent, code)
                    causes = _causes(open_task(conn, thread))
                    causes[FINISH].update(refused=code, at=tags.timestamp())
                    conn.execute("UPDATE v2_thread_review_jobs SET finish_intent=NULL,task_due_at=NULL,task_reasons=? "
                                 "WHERE thread_id=?", (json.dumps(list(causes.values()), sort_keys=True), thread))
                    if thread_registry.canonical_thread_id(conn, thread) != thread:
                        _end(conn, thread, "merged")  # Nobody sees the task of a thread that is part of another one.
            await ledger.write(give_back)


def lead_exit(conn, stream, generation):
    """The open thread this agent would leave without anyone. Asked before every unforced close."""
    if not thread_replace._ready(conn) or front_desk_principal(conn, configured(conn)) is None:
        return None  # Without an assistant nobody could take the thread over.
    identity = thread_leads.lead_thread_of(conn, stream)
    if (not identity or thread_leads.current_lead(conn, identity) != dict(stream_id=stream, generation=generation)
            or thread_direct.audience(conn, identity) is not None or thread_replace.pending(conn, identity)
            or agent_stop.current(conn, stream)  # Its thread has lost it already.
            or (task := open_task(conn, identity)) and task["finish_intent"]  # Its last words are stored and the desk has the rest.
            or conn.execute("SELECT 1 FROM v2_assistant_home_threads WHERE thread_id=?", (identity,)).fetchone()):
        return None
    return identity


class Scan:
    """Share account evidence only within one read, write or delivery transaction."""

    def __init__(self, conn, ledger):
        self.conn, self.ledger = conn, ledger

    @cached_property
    def usage(self):
        runtime = getattr(self.ledger.server, "account_runtime", None)
        return AccountStore(self.conn, getattr(runtime, "policy", {}), initialize=False).readback(now=time())

    @cached_property
    def pools(self):
        return {(p["provider"], p["pool_id"]): p for p in self.usage["quota_pools"]}

    def problem(self, lead):
        """A reason confirms loss, False confirms recovery, None proves neither."""
        if not lead:
            return "No lead is assigned."
        target = lead["stream_id"], lead["generation"]
        if agent_stop.current(self.conn, target[0]):
            return "Its agent is stopped and takes no input. Rule on the stop first, see agent-orch agent-stop list."
        seat = _seat_conn(self.conn, target[0]) if thread_leads.seat_active(self.conn, *target) else None
        if not seat or seat["pane_status"] == "pane_dead" or seat.get("presumed_dead_at") or seat.get("offline_since_ts"):
            return "The assigned seat is unavailable."
        if seat["pane_status"] != "pane_alive":
            return None
        return self.account(lead)

    def account(self, lead):
        """What `problem` says of the account alone. It outlives the agent."""
        target = lead["stream_id"], lead["generation"]
        seat = _seat_conn(self.conn, target[0])
        account = self.conn.execute("""SELECT b.active,b.host,b.provider,b.pool_id,b.health
            FROM v2_account_session_bindings s LEFT JOIN v2_account_bindings b USING(binding_key)
            WHERE s.stream_id=? AND s.generation=?""", target).fetchone()
        if not account:
            return False  # A live legacy seat has no account attribution.
        if not account["active"] or account["provider"] != seat["provider"] or account["host"] != seat["host"]:
            return None
        if account["health"] == "auth_unhealthy":
            return "The provider refused the lead's account."
        if account["health"] != "healthy":
            return None
        problem = self._allowance(account["provider"], account["pool_id"])
        if not problem or account["provider"] != "codex":
            return problem
        pool = self.pools["codex", account["pool_id"]]
        if not pool["eligibility"]["eligible"]:
            return problem
        reading, cap = pool["observation"], pool["cap"]
        # Only an explicit lift permits credits for the existing lead. Spare selection stays unchanged.
        if cap and cap["stop_pct"] is None and reading.get("credits_available") is True:
            return False
        if self._answered_since(lead, seat, reading["observed_at"]):
            return False
        return problem

    def _answered_since(self, lead, seat, observed):
        """A final from this run after the meter reading disproves loss of its current assignment."""
        from store import EVENT_ACTIVITY_RANK
        from thread_turn_boundary import FINAL

        if not lead.get("assignment_sequence") or not seat.get("created_at"):
            return False
        return self.conn.execute(f"""SELECT 1 FROM session_event_tail
            WHERE stream_id=? AND session_created_at=? AND recorded_at>?
            AND {EVENT_ACTIVITY_RANK} > max(julianday(?, 'unixepoch'),
                (SELECT julianday(created_at) FROM v2_thread_events WHERE sequence=?))
            AND {EVENT_ACTIVITY_RANK} <= julianday(?, 'unixepoch')
            AND CASE WHEN json_valid(event_json) THEN {FINAL}
                AND json_extract(event_json,'$.raw.transport')='codex-rollout'
                AND coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0
                AND trim(json_extract(event_json,'$.text'))<>'' END LIMIT 1""",
            (lead["stream_id"], seat["created_at"], observed, observed, lead["assignment_sequence"], time())
        ).fetchone() is not None

    def spare(self, lead):
        """Another account of the same provider and host with proven allowance, the freest one first."""
        own = self.conn.execute("""SELECT b.host,b.provider,b.pool_id FROM v2_account_session_bindings s
            JOIN v2_account_bindings b USING(binding_key) WHERE s.stream_id=? AND s.generation=?""",
            (lead["stream_id"], lead["generation"])).fetchone()
        free = []
        for item in self.usage["accounts"]:
            pool = self.pools.get((item["provider"], item["pool_id"]))
            if (item["active"] and item["health"] == "healthy" and (item["host"], item["provider"]) == (own["host"], own["provider"])
                    and item["pool_id"] != own["pool_id"] and pool["eligibility"]["eligible"]
                    and self._allowance(item["provider"], item["pool_id"]) is False):
                free.append((max(window["pct"] for window in pool["observation"]["windows"].values()), item["alias"]))
        return min(free)[1] if free else None

    def _allowance(self, provider, pool_id):
        pool = self.pools.get((provider, pool_id))
        if not pool or not pool["fresh"]:
            return None
        reading = pool["observation"]
        if reading.get("ordinary_usage_allowed") is False:
            return "The provider refused ordinary usage."
        # Model-specific limits and extra billing buckets don't establish
        # that the lead has lost access to ordinary turns.
        if reading.get("ordinary_usage_allowed") is True:
            return False
        limits = [w["pct"] for key, w in reading["windows"].items()
                  if key in {"weekly", "five_hour", "seven_day"} or key.startswith("codex:")]
        if not limits:
            return None
        if 100 in limits:
            return "The lead's account is out of usage."
        return False

    def standing(self, thread):
        """The assignment and what `problem` says of it. None when the desk has no part in this thread."""
        conn, ledger = self.conn, self.ledger
        try:
            if not thread_review_events.visible(conn, ledger, thread):
                return None
            lead = thread_leads.current_assignment(conn, thread)
            problem = self.problem(lead)
            if problem or open_task(conn, thread):
                thread_public_append.desk_cleanup_sources(conn, ledger, thread)
            # A vacant work lane hides the lead that a stop keeps in place.
            hidden = None if lead else thread_leads.current_lead(conn, thread)
        except ValueError:
            return None
        if hidden and agent_stop.current(conn, hidden["stream_id"]):
            problem = self.problem(hidden)
        return lead, problem

    def _quiet(self, thread):
        """Look once when the quiet time of a healthy thread ends. Its row keeps the time of the next look."""
        conn, now = self.conn, datetime.fromtimestamp(time(), timezone.utc)
        row = thread_review_events.job(conn, thread)
        if row and row["task_due_at"] and tags.instant(row["task_due_at"]) > now:
            return
        try:
            desk = thread_review_events.binding(conn, self.ledger)
        except ValueError:
            return
        key, again = thread_remaining.settled(conn, self.ledger, thread, desk[0], now, row)
        if key:
            yield partial(require_task, conn, thread, DONE, input=key)
            if row and row["early_input"]:
                yield partial(conn.execute, "UPDATE v2_thread_review_jobs SET early_input=NULL WHERE thread_id=?", (thread,))
        else:
            yield partial(conn.execute, """INSERT INTO v2_thread_review_jobs(thread_id,dirty,task_due_at) VALUES (?,0,?)
                ON CONFLICT(thread_id) DO UPDATE SET task_due_at=excluded.task_due_at""", (thread, tags.timestamp(again)))

    def _talked(self, task):
        """Return whether the input changed and the time of the latest word."""
        cause = _causes(task)[DONE]
        thread_discussion.require_admission(self.conn, task["thread_id"])
        desk = thread_review_events.binding(self.conn, self.ledger)
        said, key = thread_discussion.clock(self.conn, self.ledger, task["thread_id"], desk[0])
        changed = cause["input"] != key if "input" in cause else said is not None and said > tags.instant(cause["at"])
        return changed, said

    def check_discussion(self, task):
        """Recheck input and reply duties at notice and at the desk's finish under the question reservation."""
        changed, said = self._talked(task)
        if changed:
            raise ValueError("thread_revision_conflict")
        thread = task["thread_id"]
        marks = thread_remaining.reviewable(self.conn, thread, said, datetime.fromtimestamp(time(), timezone.utc))
        thread_registry.lifecycle.check_close(self.conn, thread, self.ledger.questions_path, None, marks=marks)

    def present(self, task):
        """Hide an unproven discussion without hiding a separate staffing or finish duty."""
        causes = _causes(task)
        if DONE not in causes:
            return task
        thread = task["thread_id"]
        try:
            with ExitStack() as readers:
                thread_registry.lifecycle.reserve_discussion(readers, self.ledger)
                self.check_discussion(task)
                if causes[DONE].get("input") and not review._kept_open(review._record(self.conn, thread)):
                    return task
        except thread_remaining.status.SOURCE_ERRORS:
            pass
        del causes[DONE]
        return dict(task, task_reasons=json.dumps(list(causes.values()))) if causes else None

    def notice(self, thread):
        """What the desk has to be told now: one message at the start and then a reminder, never one per input."""
        conn, task = self.conn, open_task(self.conn, thread)
        standing = task and self.standing(thread)
        desk = standing and thread_subscription._desk_recipient(conn, self.ledger.composite)
        moving = thread_replace.pending(conn, thread)
        if not desk or moving and moving["state"] != "recovery":
            return None  # A running replacement has its own deadline and tells the desk how it ended.
        lead, problem = standing
        if self._recovered(task, lead, problem):
            return None
        task = self.present(task)
        if not task:
            return None
        last, number, now = self._last(task), 0, time()
        filing = _causes(task).get(FILING)
        # Only a notice written after this cause began names its answers. An older one of the same task does not count.
        told = bool(filing) and conn.execute("""SELECT 1 FROM v2_outbound_notices WHERE notice_id GLOB ? AND notice_id>?
            AND recipient_stream_id=? AND delivered_at IS NOT NULL LIMIT 1""",
            (self._prefix(task) + "*", filing["after"], desk[0])).fetchone() is not None
        if told and set(_causes(task)) == {FILING}:
            return None  # This desk heard once that these answers wait to be filed. Filing them ends the task.
        intent = json.loads(task["finish_intent"] or "{}")
        if intent and not (intent["wait_code"] in ("thread_kept_open", "thread_show_first") and LOSS in _causes(task)):
            # Someone is finishing it. The desk hears of a finish that was not its own once, and then only while it takes long.
            began = heard = tags.instant(_causes(task)[FINISH]["at"])
            if last and last["delivered_at"]:
                heard = max(began, tags.instant(last["delivered_at"]))
            if (intent["actor"]["role"] == "desk" or heard > began) and now < heard.timestamp() + WAITING_S:
                return None
        if last is None:
            opened = min(tags.instant(item["at"]).timestamp() for item in _causes(task).values())
            lane = store_work_lanes.open_accountable_lane_conn(conn, thread)
            reported = (moving or lane and not store_work_lanes.lane_executor_conn(conn, lane, retained=True)
                    or self._reported(thread, lead))
            if reported and now - opened < REMIND_S:
                return None  # The stuck replacement, the vacant work lane or the service before its update has told the desk.
        else:
            number = int(last["notice_id"].rsplit(":", 1)[1])
            if last["delivered_at"]:
                wait = tags.instant(last["delivered_at"]).timestamp() + REMIND_S
            elif last["terminal_at"]:
                stale = "superseded" in f"{last['terminal_reason']} {last['last_error']}"
                wait = tags.instant(last["terminal_at"]).timestamp() + (0 if stale else RETRY_S)
            else:
                wait = None
            if wait is not None:
                if now < wait:
                    return None
                number += 1
        return f"{self._prefix(task)}{number:06d}", desk, _body(self, task, lead, problem, retry=bool(last and last["delivered_at"]), told=told)

    @staticmethod
    def _prefix(task):
        return f"{work_lane_vacancy.ASSIGNMENT}{task['thread_id']}:{task['task_id']}:"

    def _reported(self, thread, lead):
        """Whether an earlier version of the service told the desk of this very loss. Its notices name the assignment."""
        episode = lead["assignment_sequence"] if lead else self.conn.execute("""SELECT max(sequence) FROM v2_thread_events
            WHERE thread_id=? AND operation IN ('opened','lead_cleared','reopened','merge_undo_open')""", (thread,)).fetchone()[0]
        base = f"{work_lane_vacancy.ASSIGNMENT}{thread}:{episode}"
        return self.conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=? AND delivered_at IS NOT NULL",
                                 (work_lane_vacancy.incident_id(self.conn, base),)).fetchone() is not None

    def _last(self, task):
        return self.conn.execute("""SELECT notice_id,delivered_at,terminal_at,terminal_reason,last_error
            FROM v2_outbound_notices WHERE notice_id GLOB ? ORDER BY notice_id DESC LIMIT 1""",
            (self._prefix(task) + "*",)).fetchone()

    def _recovered(self, task, lead, problem):
        """Nobody missed anything: the very run that was lost is back in its assignment, and what came meanwhile is
        delivered to it. Or a new thread got its first agent before the desk heard of it."""
        causes = _causes(task)
        if problem is not False or LOSS not in causes:
            return False
        lost = causes[LOSS]["assignment"]
        if lost is not None:
            return lead["assignment_sequence"] == lost
        last = self._last(task)
        return not (last and last["delivered_at"]) and self.conn.execute(
            "SELECT count(*) FROM v2_thread_events WHERE thread_id=? AND operation='lead_set'",
            (task["thread_id"],)).fetchone()[0] == 1

    def _filing(self, thread, task):
        """An operator answer that waits to be filed after the quiet hour. Filing it brings back the regular check."""
        conn, now = self.conn, time()
        try:
            desk = thread_review_events.binding(conn, self.ledger)
        except ValueError:
            return
        ids = thread_discussion.unfiled(conn, self.ledger, thread, desk[0], datetime.fromtimestamp(now, timezone.utc))
        cause = task and _causes(task).get(FILING)
        if ids and not (cause and cause["answers"] == ids):
            last = task and self._last(task)  # What the desk was told of this task before these answers were named.
            yield partial(require_task, conn, thread, FILING, answers=ids, after=last["notice_id"] if last else "")
        elif cause and ids == []:  # An uncertain read leaves the task alone.
            yield partial(_drop, conn, task, FILING)

    def changes(self):
        """Steps for the caller's transaction, in order. Each one is applied before the next is asked for."""
        conn = self.conn
        for row in conn.execute(thread_registry.CURRENT, (self.ledger.composite_stream,)).fetchall():
            thread, task = row["thread_id"], open_task(conn, row["thread_id"])
            if row["state"] != "open":
                if task and row["state"] == "finished":
                    yield partial(_end, conn, thread, "closed")
                continue
            standing = self.standing(thread)
            if standing is None:
                continue
            lead, problem = standing
            yield from self._filing(thread, task)
            task = open_task(conn, thread)
            if not task and not problem:
                yield from self._quiet(thread)
            elif task and DONE in _causes(task):
                held = review._kept_open(review._record(conn, thread), datetime.fromtimestamp(time(), timezone.utc))
                try:
                    stale, _ = self._talked(task)
                except thread_remaining.status.SOURCE_ERRORS:
                    stale = False
                if held or stale:
                    cause = _causes(task)[DONE]
                    if held and not stale and cause.get("early") and cause.get("input"):
                        yield partial(conn.execute, "UPDATE v2_thread_review_jobs SET early_input=? WHERE thread_id=?",
                                      (json.dumps(cause["input"]), thread))
                    yield partial(_drop, conn, task, DONE, kind="held" if held else "resumed")
                    task = open_task(conn, thread)
            if problem and not (task and LOSS in _causes(task)):
                yield partial(require_task, conn, thread, LOSS)
            elif task and self._recovered(task, lead, problem):
                yield partial(_drop, conn, task, LOSS, kind="recovered")
            decision = self.notice(thread)
            if decision and not conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (decision[0],)).fetchone():
                yield partial(thread_subscription.notify, conn, decision[0], ("thread_event", "", str(conn.execute(
                    "SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?", (thread,)).fetchone()[0])),
                    *decision[1:], kind="thread_delivery", event=("thread_event", ""), path="thread_work")
