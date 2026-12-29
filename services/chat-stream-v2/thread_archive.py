"""Archive a thread for the operator: the one finish, then the normal close of its own agent.

The finish and the record of the exact agent are one transaction. The record drives the close, so an
agent that is still busy, or a daemon that stops in between, is taken up again by the sweep."""

import asyncio
import logging
import sqlite3

import thread_leads as leads
import thread_lifecycle
import thread_replace
import thread_start
import thread_tags as tags
from thread_direct import audience
from thread_record import ENVELOPE

ARCHIVE = "thread.archive.v1"
PROTOCOL = "thread_archive_v1"
PREFIX = "archive:"
REASON = "Archived by the operator"
FINISHED = "Its thread was finished"
#: The client waits ten seconds. A close that takes longer goes on and is reported as closing.
CLOSE_WAIT_S = 5.0
log = logging.getLogger(__name__)
OTHER_WORK = "thread_agent_other_work"
UNREAD = "thread_ledger_source_unavailable"

PENDING = "A message on this thread still waits for its answer."
QUESTION = "A question on this thread still waits for the operator's answer."
PROMISE = "Something promised on this thread is still open."
CHANGING = "This thread is changing its agent. Try again when that is done."
WORDS = {
    "thread_pending_reply": PENDING, "thread_question_pending": QUESTION, "home_discussion_answer_required": QUESTION,
    "thread_question_required": QUESTION, "thread_promise_pending": PROMISE, "thread_commitment_pending": PROMISE,
    "thread_replacement_pending": CHANGING, "thread_lead_handoff_in_flight": CHANGING,
    "thread_revision_conflict": "This thread changed. Read it again before archiving it.",
    "thread_accountable_lane_open": "Open work still depends on this thread.",
    "thread_report_pending": "A report on this thread still waits for review.",
    "thread_feedback_pending": "Feedback on this thread is not settled yet.",
    "thread_show_first": "The operator has not seen the result of this thread yet.",
    "thread_review_busy": "A review of this thread is being saved. Try again in a moment.",
    "thread_close_unsettled": "The assistant has not settled every point of this thread yet.",
    "thread_ledger_source_unavailable": "The record of this thread cannot be read right now. Try again in a moment.",
    "thread_merged": "This thread was combined into another one.",
}


def words(code):
    return WORDS.get(code, "This thread cannot be archived now. Nothing changed.")


def initialize(conn):
    # agent: NULL while the close is still owed, then closed, kept or none.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_archives (
        request_id TEXT PRIMARY KEY NOT NULL, thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        actor TEXT NOT NULL, expected_revision TEXT NOT NULL,
        lead_stream_id TEXT, lead_generation TEXT, agent TEXT,
        CHECK((lead_stream_id IS NULL) = (lead_generation IS NULL)))""")


def advertise(conn, ledger, item, auth):
    """Offer the request only where it can be admitted. Admission checks everything again."""
    try:
        actor = thread_start._operator(ledger, auth)
        if ledger._authorize(conn, "thread.finish", auth) != ("operator", actor, None):
            return
    except ValueError:
        return
    if (item["state"] == "finished" or item.get("merged_into") or audience(conn, item["thread_id"]) is not None
            or thread_replace.running(conn, item["thread_id"])):
        return
    item["archive_protocol"] = PROTOCOL


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _parse(args):
    lead = args.get("expected_lead")
    if (set(args) - ENVELOPE != {"expected_revision", "expected_lead"}
            or not all(_text(args.get(k)) for k in ("request_id", "thread_id", "expected_revision"))
            or lead is not None and (not isinstance(lead, dict) or set(lead) != {"stream_id", "generation"}
                                     or not all(map(_text, lead.values())))):
        raise ValueError("thread_archive_request_invalid")
    return args["request_id"], args["thread_id"], args["expected_revision"], lead


def record(conn, request, thread, actor, revision, lead):
    """With the finish: the exact run of the agent to stop. Its close can only start after the commit."""
    # A parked thread can retain an agent that nobody was shown. It is not closed here.
    agent = None if lead else "kept" if leads.retained_lead(conn, thread) else "none"
    conn.execute("INSERT INTO v2_thread_archives VALUES (?,?,?,?,?,?,?)",
                 (request.removeprefix(PREFIX), thread, actor, revision, lead and lead["stream_id"],
                  lead and lead["generation"], agent))


async def request(ledger, args, auth):
    actor = thread_start._operator(ledger, auth)
    key, thread, revision, lead = _parse(args)
    target = (thread, actor, revision, lead and lead["stream_id"], lead and lead["generation"])

    def admit(conn):
        """Runs in the transaction of the finish, before it."""
        if thread_start._operator(ledger, auth) != actor:
            raise ValueError("thread_ledger_unauthorized")

    async with ledger.archive_lock:  # A repeat that overtakes the first request waits for its record.
        prior = await ledger.store.read_feature(lambda conn: conn.execute("""SELECT thread_id,actor,expected_revision,
            lead_stream_id,lead_generation FROM v2_thread_archives WHERE request_id=?""", (key,)).fetchone())
        if prior is None:
            result = await thread_lifecycle.close(ledger, {
                "thread_id": thread, "request_id": PREFIX + key, "expected_revision": revision, "expected_lead": lead,
                "reason": REASON, "evidence": REASON}, auth, admit=admit)
            if "wait_code" in result:
                raise ValueError(result["wait_code"])  # The desk has it as a task now, and the finish is tried again.
        elif tuple(prior) != target:
            raise ValueError("thread_request_conflict")
    return {"thread_id": thread, "request_id": key, "state": "finished", "agent": await settle(ledger, key)}


async def settle(ledger, key):
    """Take the close as far as it goes now. One close at a time runs for a request."""
    task = ledger.archive_closes.get(key)
    if task is None:
        task = ledger.archive_closes[key] = asyncio.create_task(_close(ledger, key))
        task.add_done_callback(lambda _: ledger.archive_closes.pop(key, None))
    done, _ = await asyncio.wait({task}, timeout=CLOSE_WAIT_S)
    if not done:
        return "closing"
    try:
        return task.result()
    except Exception:
        log.exception("subsystem=thread_ledger action=archive_close_failed")
        return "closing"  # The thread is finished. The sweep tries the close again.


async def hold(ledger, stream, generation, thread):
    """Why this agent may not be closed now, or None. The request and the close itself both ask here.

    OTHER_WORK keeps the agent for good. Any other code is something that has to end first."""
    from store_work_lanes import qualified_lead_lane_conn
    from work_owed import lead_close_contexts_conn

    sessions, assets = ledger.server.sessions, getattr(getattr(ledger.server, "notify", None), "report_assets", None)

    def read(conn):
        if ledger.questions_path:
            with tags.open_questions(ledger.questions_path) as db:
                # A question on a thread stays with that thread. This one would end with the agent.
                if db.execute("""SELECT 1 FROM agent_questions WHERE producer_stream_id=? AND origin_thread_id IS NULL
                        AND state IN ('open','answered') AND (producer_session_generation IS NULL
                        OR producer_session_generation=?) LIMIT 1""", (stream, generation)).fetchone():
                    return "thread_question_pending"
        if (leads.lead_thread_of(conn, stream) not in (None, thread)
                or qualified_lead_lane_conn(conn, stream, generation)
                or lead_close_contexts_conn(conn, stream, generation)
                or conn.execute("""SELECT 1 FROM v2_assistant_owed WHERE actor_stream_id=? AND actor_generation=?
                    AND state='open' LIMIT 1""", (stream, generation)).fetchone()):
            return OTHER_WORK

    try:
        # A review the operator sent, on its way to this run of the agent.
        if assets and any(item["producer_stream_id"] == stream and not item.get("origin_thread_id")
                          and item["producer_session_generation"] in (None, generation)
                          for item in await assets._call("pending_submits")):
            return "thread_report_pending"
        found = await ledger.write(read)
    except (sqlite3.Error, OSError):
        log.exception("subsystem=thread_ledger action=archive_hold_unread")
        return UNREAD
    if found or not (await sessions._pending_child_spawns(stream) or await sessions._live_children(stream)):
        return found
    return OTHER_WORK


class _Held(Exception):
    pass


async def _close(ledger, key):
    row = await ledger.store.read_feature(lambda conn: conn.execute(
        "SELECT * FROM v2_thread_archives WHERE request_id=?", (key,)).fetchone())
    if row is None:
        return "none"  # The thread was finished before this request.
    if row["agent"]:
        return row["agent"]
    agent = await _close_agent(ledger, row)
    if agent != "closing":
        def record(conn):
            with conn:
                conn.execute("UPDATE v2_thread_archives SET agent=? WHERE request_id=?", (agent, key))
        await ledger.write(record)
    return agent


async def _close_agent(ledger, row):
    from sessions import VerbError

    sessions, stream, generation = ledger.server.sessions, row["lead_stream_id"], row["lead_generation"]

    async def own_agent(seat):
        # Under the lifecycle and graph locks, directly before the close.
        if (seat or {}).get("status") != "open" or seat.get("session_generation") != generation:
            return
        if held := await hold(ledger, stream, generation, None):
            raise _Held(held)

    # Whoever finished the thread closes its agent: the operator, the agent itself or the desk.
    actor = row["actor"]
    kind = "operator" if actor.startswith("operator:") else "self" if actor == stream else sessions.assistant.manager_kind
    try:
        result = await sessions.close(
            *sessions.split(stream), REASON if kind == "operator" else FINISHED, expected_generation=generation, close_kind="operator_close",
            defer_if_working=True, guarded=True, operator_guard=True, admission_guard=own_agent, audit_deferred=False,
            attribution={"actor_kind": kind, "closed_by": actor,
                         "auth_kind": "operator_authenticated" if kind == "operator" else "token_verified",
                         "peer": "thread_archive", "request_id": PREFIX + row["request_id"], "defer_if_working": True})
    except _Held as exc:
        return "kept" if exc.args[0] == OTHER_WORK else "closing"
    except VerbError as exc:
        if exc.code in {"close_protected", "close_live_children", "close_pending_spawn"}:
            return "kept"
        # The second code: this very close went through before, and the name has a new run since.
        if exc.code in {"unknown_session", "lifecycle_generation_mismatch"}:
            return "closed"
        log.info("subsystem=thread_ledger action=archive_close_waits code=%s", exc.code)
        return "closing"
    return "closing" if result.get("deferred") or result.get("failed") else "closed"


async def sweep(ledger, stream=None):
    """Closes still owed, for one agent whose turn just ended or for all of them."""
    keys = await ledger.store.read_feature(lambda conn: [row[0] for row in conn.execute(
        "SELECT request_id FROM v2_thread_archives WHERE agent IS NULL AND (? IS NULL OR lead_stream_id=?)",
        (stream, stream))])
    for key in keys:
        await settle(ledger, key)
