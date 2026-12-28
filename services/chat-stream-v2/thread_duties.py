"""What a finished thread still owes. The desk owns each item from the finish until its own source is settled.

An item is a row of the desk's one list, v2_assistant_owed, with source kind `thread`. Its source ID names the
thread and the original work: a message, a question, a report publication or a work lane. The original stays
where it is, so a card keeps its revision and its open parts. A return of the thread does not take an item back."""

import asyncio
from datetime import timedelta
import json
import shlex
from typing import NamedTuple
import uuid

from _shared.assets_store import report_work_id
import store_routing
from store_work_lanes import OPEN_WORK_STATES, release_accountable_thread_conn
import thread_composite
import thread_registry as registry
import thread_status_enforcement as enforcement
import thread_tags as tags
import thread_work

SOURCE = "thread"
#: A thing the desk has to do itself is due this soon. One that waits for the operator has no time of its own.
CHECK = timedelta(minutes=5)
LABEL_MAX = 160
STATES = ("open", "parked", "finished")


def desk(conn, ledger):
    """The bound desk seat, or None while it cannot take anything."""
    composite = ledger.composite
    if not composite or not composite.enabled:
        return None
    bound = composite.owed.binding(conn)
    try:
        store_routing._assistant_actor_conn(conn, bound["stream_id"], bound["generation"])
    except ValueError:
        return None
    return {"stream_id": bound["stream_id"], "generation": bound["generation"]}


def rows(conn, stream, thread=None):
    """The open items, of one thread or of all."""
    found = conn.execute("SELECT * FROM v2_assistant_owed WHERE stream_id=? AND source_kind=? AND state='open' "
                         "ORDER BY created_at,owed_id", (stream, SOURCE)).fetchall()
    return [row for row in found if thread in (None, split(row["source_id"])[0])]


def split(source_id):
    thread, _, work = source_id.partition(":")
    return thread, work


def work_id(kind, key, stream=None):
    """The name of one original. `kind` and `key` are its subject kind and ID. A direct message needs its stream."""
    if kind == "direct_message":
        return "message:" + json.dumps([stream, key], separators=(",", ":"))
    return {"operator_message": "request", "question": "question"}[kind] + ":" + key


def card_report(envelope):
    """The report a question is only the card of. The two are one piece of work."""
    card = envelope.get("card") if isinstance(envelope, dict) else None
    report = card.get("report") if isinstance(card, dict) and card.get("subkind") == "report" else None
    return report and report_work_id(report["stream_id"], report["asset_id"], report["revision"])


def of(item):
    """The name of the work behind a stored question or report, for whoever asks who has it."""
    from thread_assets import work_id as stored

    return card_report(item.get("envelope")) or stored(item)


def taken(conn, stream, thread, kind, key, subject_stream=None):
    """Whether this passed to the desk when the thread was finished, settled since or not."""
    return passed(conn, stream, thread, work_id(kind, key, subject_stream))


def passed(conn, stream, thread, work):
    return conn.execute("SELECT 1 FROM v2_assistant_owed WHERE stream_id=? AND source_kind=? AND source_id=? LIMIT 1",
                        (stream, SOURCE, f"{thread}:{work}")).fetchone() is not None


def handed_over(conn, stream, request):
    """Whether a finish gave this message of an agent's own chat to the desk. The agent may leave without answering it."""
    return conn.execute("SELECT 1 FROM v2_assistant_owed WHERE source_kind=? AND substr(source_id,instr(source_id,':')+1)=? "
                        "LIMIT 1", (SOURCE, work_id("direct_message", request, stream))).fetchone() is not None


def is_item(conn, stream, owed):
    return conn.execute("SELECT 1 FROM v2_assistant_owed WHERE stream_id=? AND owed_id=? AND source_kind=?",
                        (stream, owed, SOURCE)).fetchone() is not None


def lane_held(conn, stream, lane_id):
    """The desk follows this lane itself since its thread was finished, so the lane needs no thread."""
    return any(split(row["source_id"])[1] == "lane:" + lane_id for row in rows(conn, stream))


def open_item(conn, stream, thread, work):
    return conn.execute("SELECT * FROM v2_assistant_owed WHERE stream_id=? AND source_kind=? AND source_id=? "
                        "AND state='open'", (stream, SOURCE, f"{thread}:{work}")).fetchone()


def responsible(conn, ledger, thread, kind, key, stream=None):
    """Who answers, saves and gets what happens to this now, or None while nobody can."""
    return holder(conn, ledger, thread, work_id(kind, key, stream))


def holder(conn, ledger, thread, work, *, origin=None):
    """The current lead, or the desk for a finished thread and for all that passed to it at a finish.

    `origin` is the thread the work was made in, when that one was merged into this."""
    from thread_assets import lead_of

    stream = ledger.composite_stream
    row = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, thread)).fetchone()
    if (row and row["state"] == "finished"
            or any(passed(conn, stream, identity, work) for identity in {thread, origin or thread})):
        return desk(conn, ledger)
    return lead_of(conn, thread)


def label(text, title):
    text = " ".join(f"{text} (finished thread: {title})".split())
    return text if len(text) <= LABEL_MAX else text[:LABEL_MAX - 1].rstrip() + "…"


def take(conn, stream, thread, item, owner):
    """One row per unresolved source. A second finish finds the first row."""
    prior = open_item(conn, stream, thread, item.work)
    if prior:
        return prior["owed_id"]
    now = tags.instant(tags.timestamp())
    owed, stamp = "owed-" + uuid.uuid4().hex[:12], tags.timestamp(now)
    conn.execute("""INSERT INTO v2_assistant_owed(owed_id,stream_id,label,source_kind,source_id,source_ids,due_at,
        actor_stream_id,actor_generation,created_at,source_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (owed, stream, item.text, SOURCE, f"{thread}:{item.work}", json.dumps(item.ids),
         None if item.waits else tags.timestamp(now + CHECK), owner["stream_id"] or "", owner["generation"] or "", stamp, stamp))
    return owed


class Left(NamedTuple):
    """One thing that still waits. `refusal` is what stops the finish where no assistant can take it."""
    work: str
    text: str
    refusal: str
    waits: bool = False  # for the operator, so the desk has nothing to do yet
    ids: tuple = ()


async def review_facts(stack, assets, sources, assignments):
    """The reports of a thread that is about to be finished, held still by the review lock until the commit."""
    if assets is None:
        return {"busy": False, "reports": []}
    # Publish takes lifecycle then review. Never queue here: submit takes
    # review then host transfer, while ask takes host transfer then lifecycle.
    try:
        async with asyncio.timeout(0):
            await stack.enter_async_context(assets._review_lock)
    except TimeoutError:
        return {"busy": True, "reports": []}
    return {"busy": False, "reports": await reviews(assets, sources, assignments)}


def gather(conn, ledger, thread, review, *, final=None, members=None):
    """Everything in this thread that has no end yet, one entry per source. Proven answers are credited first."""
    import thread_native
    from thread_organization import waiting
    from thread_record import pending_rows
    from thread_review_events import job

    identity, title = thread["thread_id"], thread["title"]
    sources = registry.thread_source_ids(conn, identity)
    left = {}

    def add(work, text, refusal, **fields):
        left.setdefault(work, Left(work, label(text, title), refusal, **fields))

    for item in review["reports"]:
        named = item["title"] or item["asset_id"]
        work = report_work_id(item["stream_id"], item["asset_id"], item["revision"])
        if item["kind"] == "comments":
            left.pop(work, None)
            add(work, f"Answer the comments on the report {named}", "thread_report_pending")
        else:
            add(work, f"Follow up when the operator has decided on the report {named}", "thread_report_pending", waits=True)
    if ledger.questions_path:
        with tags.open_questions(ledger.questions_path) as db:
            keys = [work for work, _, _ in thread_work.question_work(conn, db, sources)]
            keys += [work_id("question", key) for key in waiting(conn, identity, ledger.questions_path)]
            for work in dict.fromkeys(keys):
                question = tags.question_row(db, work.partition(":")[2])
                if card_report(json.loads(question["envelope"])) in left:
                    continue
                add(work, f"Follow up on the answer to: {json.loads(question['envelope']).get('title')}",
                    "thread_question_pending", waits=question["state"] == "open")
    openings = _openings(conn, sources)
    for row in openings:
        add("home:" + row["input_id"], "Give the first answer to the idea in the main chat", "home_discussion_answer_required")
    _, unanswered = thread_native.credit(conn, identity, final=final, members=members and {tuple(item) for item in members})
    # The planner got the idea as its first message. That is the same words and not a second duty.
    unanswered -= {("direct_message", row["target"], row["send_key"]) for row in openings}
    for kind, stream, key in sorted(unanswered):
        add(work_id(kind, key, stream), f"Answer the message: {_words(conn, kind, stream, key)}", "thread_pending_reply")
    for row in pending_rows(conn, sources, 0, -1):
        held = row["error_code"] == HELD
        words = _words(conn, "operator_message", row["stream_id"], row["input_request_id"])
        add(work_id("operator_message", row["input_request_id"]),
            f"Decide on the message held after a refusal: {words}" if held else f"Answer the message: {words}",
            "thread_pending_reply")
    if ids := _unsaved(conn, ledger, identity, {split_message(work) for work in left}):
        add("file:" + identity, "Save what the thread says about " + (
            "one message or point" if len(ids) == 1 else f"{len(ids)} messages and points"), "thread_close_unsettled", ids=ids)
    row = job(conn, identity)
    if row and row["question_needed"]:
        add("ask:" + (row["question_source"] or identity), f"Ask the operator: {row['question_needed']}", "thread_question_required")
    if row and row["feedback"]:
        add("feedback:" + row["feedback"], "Act on the operator's feedback about closing", "thread_feedback_pending")
    for lane in _lanes(conn, sources):
        add("lane:" + lane["lane_id"], f"Follow the work of the lane {lane['title'] or lane['lane_id']}", "thread_accountable_lane_open")
    return list(left.values())


#: The hold on a saved request after a provider refused its agent. Only the desk's ruling lifts it.
HELD = "thread_work_security_refused"


def _words(conn, kind, stream, key):
    row = conn.execute("""SELECT opening_words FROM v2_thread_entries
        WHERE subject_kind=? AND subject_stream=? AND subject_id=?""", (kind, stream, key)).fetchone()
    return row[0] if row and row[0].strip() else key


def release_lanes(conn, thread, actor, generation, request):
    """Before the event of the finish. The work goes on with the same executor, and the desk answers for it."""
    for lane in _lanes(conn, [thread]):
        release_accountable_thread_conn(conn, dict(lane), actor, generation, f"thread-finish:{lane['lane_id']}:{request}")


def split_message(work):
    kind, _, key = work.partition(":")
    return json.loads(key)[1] if kind == "message" else key if kind == "request" else None


def _openings(conn, sources):
    return conn.execute("""SELECT * FROM v2_home_discussions WHERE stopped IS NULL AND completed_at IS NULL
        AND thread_id IN (SELECT value FROM json_each(?))""", (json.dumps(sources),)).fetchall()


def _lanes(conn, sources):
    return conn.execute("""SELECT * FROM v2_assistant_composite_lanes WHERE work_state IN ('active','paused','blocked')
        AND accountable_thread_id IN (SELECT value FROM json_each(?))""", (json.dumps(sources),)).fetchall()


def _counted(conn, ledger, identity):
    """Whether this daemon asks for saved messages and filed points at all. Both switches belong to its owner."""
    from thread_review import _checked

    return _checked(conn, identity) and enforcement.scoped(conn, ledger, identity, STATES)


def _unsaved(conn, ledger, identity, open_messages):
    """Messages that were answered but never saved, and points nobody filed. One entry holds them all."""
    import thread_points as points
    from thread_status import _history, _rows

    if not _counted(conn, ledger, identity):
        return ()
    actor = ledger.composite.owed.binding(conn)["stream_id"]
    enforcement.require_records(conn, identity, actor, _rows(conn, identity, actor, kinds=enforcement.INPUT_KINDS, own=True))
    records, _ = _history(conn, identity)
    pending = enforcement.pending(conn, ledger, identity, actor, records, states=STATES, limit=None, strict=True)
    ids = [item["source"]["subject_id"] for item in pending]
    ids += [point["id"] for point in points.open_points(points.visible(conn, ledger, identity, actor, records, strict=True))]
    return tuple(key for key in dict.fromkeys(ids) if key not in open_messages)


def transfer(conn, ledger, thread, left):
    """In the transaction of the finish: what waits is the desk's now. Returns the IDs of its items."""
    from thread_promises import to_desk
    from thread_reply_duty import give_back, show

    stream = ledger.composite_stream
    for source in registry.thread_source_ids(conn, thread):
        # A message from the main chat goes back to the desk's own pending replies there.
        for item in show(conn, stream, source)[0]["held"]:
            give_back(conn, ledger, stream, item["message_id"], "thread_finished")
    for item in left:
        if item.work.startswith("home:"):
            conn.execute("UPDATE v2_home_discussions SET stopped='finished' WHERE input_id=? AND completed_at IS NULL",
                         (item.work.partition(":")[2],))
    conn.execute("""UPDATE v2_thread_review_jobs SET show_first=NULL,question_needed=NULL,question_source=NULL,
        feedback=NULL,suggestion=NULL,deadline=NULL WHERE thread_id=?""", (thread,))
    kept = [owed for source in registry.thread_source_ids(conn, thread) for owed in to_desk(conn, stream, source)]
    owner = ledger.composite.owed.binding(conn) if left else None
    return kept + [take(conn, stream, thread, item, owner) for item in left]


def command(source_id):
    """What the desk runs next for this item, ready to copy."""
    thread, work = split(source_id)
    kind, _, key = work.partition(":")
    ledger = "agent-orch thread-ledger thread"
    if kind == "message":
        stream, request = json.loads(key)
        return f"{ledger} answer {thread} {shlex.quote(request)} --stream {stream} --message TEXT"
    if kind == "request":
        return f"{ledger} pending-replies {thread} --json"
    if kind == "file":
        return f"{ledger} status {thread} --json"
    if kind == "question":
        return f"agent-orch prompt status {shlex.quote(key)}"
    return f"{ledger} show {thread} --json"


def settle(conn, row, reference):
    conn.execute("""UPDATE v2_assistant_owed SET state='closed',closed_at=?,closed_kind='delivered',closed_ref=?
        WHERE owed_id=? AND state='open'""", (tags.timestamp(), reference, row["owed_id"]))


async def reviews(assets, sources, assignments=None):
    """The open work of the reports of these threads, without a card that already settled it."""
    found = await assets._call("thread_report_facts", sources=sources, assignments=assignments)
    result = []
    for item in found:
        if item.pop("card") and await assets.notify._db.call("thread_cards_consumed", [
                (item["thread_id"], item["stream_id"], item["asset_id"], item["revision"])]):
            continue
        result.append(item)
    return result


async def reconcile(ledger):
    """End each item whose original is settled. A source that cannot be read settles nothing."""
    stream = ledger.composite_stream

    def scope(conn):
        items = rows(conn, stream)
        threads = {split(row["source_id"])[0] for row in items if split(row["source_id"])[1].startswith("report:")}
        sources = sorted({source for thread in threads for source in registry.thread_source_ids(conn, thread)})
        return bool(items), sources, thread_work.assignments(conn, sources, "report")

    found, sources, assignments = await ledger.store.read_feature(scope)
    if not found:
        return
    assets, reports = getattr(getattr(ledger.server, "notify", None), "report_assets", None), None
    if sources and assets:
        reports = {report_work_id(item["stream_id"], item["asset_id"], item["revision"])
                   for item in await reviews(assets, sources, assignments)}

    def look(conn):
        done = []
        for row in rows(conn, stream):
            thread, work = split(row["source_id"])
            try:
                if _settled(conn, ledger, thread, work, row, reports):
                    done.append((dict(row), work))
            except enforcement.SOURCE_ERRORS:
                continue
        return done

    def write(conn):
        with conn:
            for row, work in done:
                settle(conn, row, work)

    # Looking can take a while for a long thread, so the writer only gets what has ended.
    if done := await ledger.store.read_history(look):
        await ledger.write(write)


def _settled(conn, ledger, thread, work, row, reports):
    kind, _, key = work.partition(":")
    if kind == "report":
        return reports is not None and work not in reports
    if kind == "question":
        with tags.open_questions(ledger.questions_path) as db:
            question = tags.question_row(db, key)
        return question is not None and question["state"] not in ("open", "answered")
    if kind == "request":
        route = thread_composite.route(conn, key)
        return route is not None and (route["answered_by_event_id"] is not None or route["error_code"] == "dropped")
    if kind == "message":
        reply = conn.execute("""SELECT reply_state FROM v2_thread_filing_state
            WHERE source='reply' AND subject_stream=? AND subject_id=?""", json.loads(key)).fetchone()
        return reply is not None and reply[0] == "filed"  # Any other end is no answer.
    if kind == "home":
        return store_routing._member_finalized_conn(conn, ledger.composite_stream, key)
    if kind == "file":
        return (_counted(conn, ledger, thread)
                and not set(json.loads(row["source_ids"])) & set(_unsaved(conn, ledger, thread, ())))
    if kind == "lane":
        lane = conn.execute("SELECT work_state,accountable_thread_id FROM v2_assistant_composite_lanes WHERE lane_id=?",
                            (key,)).fetchone()
        return lane is None or lane["accountable_thread_id"] is not None or lane["work_state"] not in OPEN_WORK_STATES
    return False  # Only the desk can say that it acted on an operator's words.
