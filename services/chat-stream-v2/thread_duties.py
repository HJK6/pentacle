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


def filing(conn, stream, thread):
    """Only a finished source can keep its own filing through a merge."""
    from thread_lifecycle import details

    row = open_item(conn, stream, thread, "file:" + thread)
    if not row:
        return None
    current = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, thread)).fetchone()
    if not current or current["state"] != "finished":
        return None
    _, sequence = registry.thread_membership(conn, thread)
    if sequence and (details(conn, sequence) or {}).get("source_state") != "finished":
        return None
    return row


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
    """One row per unresolved source. A second finish brings the first row up to date."""
    prior = open_item(conn, stream, thread, item.work)
    now = tags.instant(tags.timestamp())
    due = None if item.waits else (prior["due_at"] if prior else None) or tags.timestamp(now + CHECK)
    if prior:  # It says what is open now, which can be more than at the first finish.
        conn.execute("UPDATE v2_assistant_owed SET label=?,source_ids=?,due_at=? WHERE owed_id=?",
                     (item.text, json.dumps(item.ids), due, prior["owed_id"]))
        return prior["owed_id"]
    owed, stamp = "owed-" + uuid.uuid4().hex[:12], tags.timestamp(now)
    conn.execute("""INSERT INTO v2_assistant_owed(owed_id,stream_id,label,source_kind,source_id,source_ids,due_at,
        actor_stream_id,actor_generation,created_at,source_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (owed, stream, item.text, SOURCE, f"{thread}:{item.work}", json.dumps(item.ids),
         due, owner["stream_id"] or "", owner["generation"] or "", stamp, stamp))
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


def _reported(facts, title):
    """What the desk does for each open report: answer its comments, or wait for the operator's decision."""
    found = {}
    for item in facts:
        named = item["title"] or item["asset_id"]
        work = report_work_id(item["stream_id"], item["asset_id"], item["revision"])
        if item["kind"] == "comments":
            found[work] = Left(work, label(f"Answer the comments on the report {named}", title),
                               "thread_report_pending", ids=tuple(item["comments"]))
        else:
            found.setdefault(work, Left(work, label(f"Follow up when the operator has decided on the report {named}", title),
                                        "thread_report_pending", waits=True))
    return found


def messages(conn, thread, title):
    """The operator's messages of this thread that nobody has answered. Proven answers are credited first."""
    import thread_native
    from thread_record import pending_rows

    sources = registry.thread_source_ids(conn, thread)
    _, unanswered = thread_native.credit(conn, thread)
    # The planner got the idea as its first message. That is the same words and not a second duty.
    unanswered -= {("direct_message", row["target"], row["send_key"]) for row in _openings(conn, sources)}
    for kind, stream, key in sorted(unanswered):
        yield Left(work_id(kind, key, stream), label(f"Answer the message: {_words(conn, kind, stream, key)}", title),
                   "thread_pending_reply", ids=(key,))
    for row in pending_rows(conn, sources, 0, -1):
        words = _words(conn, "operator_message", row["stream_id"], row["input_request_id"])
        words = f"Decide on the message held after a refusal: {words}" if row["error_code"] == HELD else f"Answer the message: {words}"
        yield Left(work_id("operator_message", row["input_request_id"]), label(words, title), "thread_pending_reply",
                   ids=(row["input_request_id"],))


def take_messages(conn, ledger, thread, title):
    """A lead has said its last words. What they do not answer is the desk's at once, however long the finish waits."""
    if left := list(messages(conn, thread, title)):
        owner = ledger.composite.owed.binding(conn)
        for item in left:
            take(conn, ledger.composite_stream, thread, item, owner)


def gather(conn, ledger, thread, review, *, owner_decision):
    """Everything in this thread that has no end yet, one entry per source."""
    from thread_organization import waiting
    from thread_review_events import job

    identity, title = thread["thread_id"], thread["title"]
    sources = registry.thread_source_ids(conn, identity)
    left = {}

    def add(work, text, refusal, **fields):
        left.setdefault(work, Left(work, label(text, title), refusal, **fields))

    left.update(_reported(review["reports"], title))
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
    for row in _openings(conn, sources):
        add("home:" + row["input_id"], "Give the first answer to the idea in the main chat", "home_discussion_answer_required")
    for item in messages(conn, identity, title):
        left.setdefault(item.work, item)
    # Only the close check can become a follow-up. A failed read of the
    # work itself, or a refusal anywhere else, still aborts the finish.
    try:
        ids = _unsaved(conn, ledger, identity, {split_message(work) for work in left})
    except ValueError as exc:
        gap = {thread_composite.UNAUTHORIZED: "opening proof", enforcement.UNAVAILABLE: "closing evidence",
               "thread_review_no_desk": "no_desk"}.get(str(exc))
        if owner_decision is None or not gap or exc.__cause__ is not None:
            raise
        owner_decision["review_gap"] = gap
        if gap != "no_desk":
            add("review:" + identity, "Check missing " + gap + " and record the outcome", str(exc))
    else:
        if ids:
            add("file:" + identity, "Save what the thread says about " + (
                "one message or point" if len(ids) == 1 else f"{len(ids)} messages and points"),
                "thread_close_unsettled", ids=ids)
    row = job(conn, identity)
    if row and row["question_needed"]:
        add("ask:" + (row["question_source"] or identity), f"Ask the operator: {row['question_needed']}", "thread_question_required")
    if row and row["feedback"]:
        said = conn.execute("SELECT json_extract(answer_json,'$.custom_text') FROM v2_thread_review_answers WHERE request_id=?",
                            (row["feedback"],)).fetchone()
        add("feedback:" + row["feedback"], "Act on the operator's feedback about closing" + (
            f": {said[0]}" if said and said[0] else ""), "thread_feedback_pending", ids=(row["feedback"],))
    # What the operator wrote for a new agent that never read it.
    for row in conn.execute("""SELECT operation_id,prompt FROM v2_thread_replacements r WHERE thread_id IN (SELECT value FROM json_each(?))
            AND actor LIKE 'operator:%' AND prompt<>'' AND dismissed_at IS NULL AND state<>'complete' AND NOT EXISTS (
                SELECT 1 FROM v2_thread_replacements d WHERE d.thread_id=r.thread_id AND d.prompt=r.prompt AND d.state='complete')
            ORDER BY rowid""", (json.dumps(sources),)):
        if not passed(conn, ledger.composite_stream, identity, work := "swap:" + row["operation_id"]):
            add(work, f"Act on what the operator wrote for a new agent: {row['prompt']}", "thread_replacement_pending",
                ids=(row["operation_id"],))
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

    if not _checked(conn, identity) or not enforcement.enabled(conn):
        return False
    if not ledger.composite.enabled or not ledger.composite.owed.binding(conn)["stream_id"]:
        raise ValueError("thread_review_no_desk")
    return enforcement.scoped(conn, ledger, identity, STATES, filing=True)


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


class Filing(NamedTuple):
    messages: set  # exact subject triples still to save
    points: set  # original or newly produced points still to file


def filing_work(conn, ledger, thread, row):
    """Prove every ID against this origin. A vanished tag is not a completed filing."""
    from thread_points import visible
    from thread_status import SOURCE_FIELDS, _history, _rows

    owner = desk(conn, ledger)
    if not owner or not _counted(conn, ledger, thread):
        raise ValueError(enforcement.UNAVAILABLE)
    actor = owner["stream_id"]
    original = ids(row)
    if not isinstance(original, list) or not original or not all(isinstance(i, str) and i for i in original):
        raise ValueError(enforcement.UNAVAILABLE)
    wanted = set(original)
    start = enforcement.activation(conn)
    found = {}
    rows = _rows(conn, thread, actor, kinds=enforcement.COVERAGE_KINDS, own=True)
    enforcement.require_records(conn, thread, actor, [r for r in rows if r["subject_kind"] in enforcement.INPUT_KINDS])
    for entry in rows:
        key = entry["subject_id"]
        if key in wanted and start and enforcement._eligible(conn, ledger, thread, actor, entry, start, strict=True):
            if key in found:
                raise ValueError(enforcement.UNAVAILABLE)
            found[key] = tuple(entry[field] for field in SOURCE_FIELDS)
    records, _ = _history(conn, thread)
    seen = visible(conn, ledger, thread, actor, records, strict=True)
    numbers = {p["id"] for p in seen}
    if wanted - found.keys() - numbers or found.keys() & numbers:
        raise ValueError(enforcement.UNAVAILABLE)
    subjects = set(found.values())
    pending = enforcement.pending(conn, ledger, thread, actor, records, states=STATES, filing=True,
                                  subjects=subjects, limit=None, strict=True) if subjects else []
    # Before the merge, the desk may save a message as a point or split a point.
    # Follow each visible replacement until every current part has its own home.
    by_number = {p["point"]: p for p in seen}
    remaining = [p["point"] for p in seen if p["id"] in wanted or any(
        tuple(source[f] for f in SOURCE_FIELDS) in subjects for source in p["sources"])]
    checked, unfiled = set(), set()
    while remaining:
        number = remaining.pop()
        if number in checked:
            continue
        checked.add(number)
        point = by_number[number]
        if "replaced_by" in point:
            remaining.extend(point["replaced_by"])
        elif point["home"] is None:
            unfiled.add(number)
    return Filing({tuple(m["source"][field] for field in SOURCE_FIELDS) for m in pending}, unfiled)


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


def ids(row):
    """The original IDs an item stands for, read from its row or from a shown item."""
    return row["source_ids"] if isinstance(row["source_ids"], list) else json.loads(row["source_ids"])


def command(conn, row):
    """What the desk runs to settle this item, one command on each line. Words in capitals are for the desk to fill in."""
    thread, work = split(row["source_id"])
    kind, _, key = work.partition(":")
    ledger = "agent-orch thread-ledger thread"
    if kind == "message":
        stream, request = json.loads(key)
        return f"{ledger} answer {thread} {shlex.quote(request)} --stream {stream} --message TEXT"
    if kind == "request":
        route = thread_composite.route(conn, key)
        if route and route["error_code"] == HELD:
            return ("agent-orch agent-stop list\n"
                    "agent-orch agent-stop lift AGENT --cause refusal --reason WHY")
        return (f"{ledger} pending-replies {thread} --json\n"
                f"{ledger} answer {thread} {shlex.quote(key)} --assignment-sequence NUMBER "
                f"--dispatch-id {route['dispatch_id'] if route else 'DISPATCH'} --message TEXT")
    if kind == "file":
        return (f"{ledger} status {thread} --json\n"
                f"{ledger} update {thread} --key KEY < CHANGES.json")
    if kind == "question":
        return f"agent-orch prompt status {shlex.quote(key)}"
    if kind == "report":
        stream, asset, revision = json.loads(key)
        report = f"{shlex.quote(asset)} --session {stream}"
        if row["due_at"] is None:
            return f"agent-orch asset get {report}"
        return "\n".join([f"agent-orch asset review {report}", *(
            f"agent-orch asset comments resolve {shlex.quote(asset)} {shlex.quote(comment)} --session {stream} "
            f"--expected-revision {revision} --note WHAT" for comment in ids(row))])
    if kind == "home":
        dispatch = conn.execute("SELECT dispatch_id FROM v2_home_discussions WHERE input_id=?", (key,)).fetchone()
        return store_routing.pending_replies_command(row["stream_id"], dispatch[0] if dispatch else "DISPATCH")
    if kind == "lane":
        lane = conn.execute("SELECT version FROM v2_assistant_composite_lanes WHERE lane_id=?", (key,)).fetchone()
        change = f"--composite-stream-id {row['stream_id']} --expected-version {lane[0] if lane else 0} --request-id KEY"
        return (f"agent-orch work-lane show {key} --composite-stream-id {row['stream_id']}\n"
                f"agent-orch work-lane set-state {key} --to done --reason WHY --outcome RESULT {change}\n"
                f"agent-orch work-lane bind-thread {key} THREAD {change}")
    said = ""
    if kind == "swap":  # The label may hold only the beginning.
        prompt = conn.execute("SELECT prompt FROM v2_thread_replacements WHERE operation_id=?", (key,)).fetchone()
        said = f"# {' '.join(prompt[0].split())}\n" if prompt else ""
    return f'{said}agent-orch assistant owed close {row["owed_id"]} --void --reason "WHAT YOU DID ABOUT IT"'


def settle(conn, row, reference):
    """Only the item that was looked at. A finish since then may have added to it."""
    conn.execute("""UPDATE v2_assistant_owed SET state='closed',closed_at=?,closed_kind='delivered',closed_ref=?
        WHERE owed_id=? AND state='open' AND source_ids=? AND label=?""",
                 (tags.timestamp(), reference, row["owed_id"], row["source_ids"], row["label"]))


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
        reports = await reviews(assets, sources, assignments)

    def look(conn):
        done, changed = [], []
        for row in rows(conn, stream):
            thread, work = split(row["source_id"])
            if work.startswith("report:"):
                if reports is not None:
                    title = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, thread)).fetchone()["title"]
                    item = _reported(reports, title).get(work)
                    if not item:
                        done.append((dict(row), work))
                    elif (item.text, list(item.ids)) != (row["label"], ids(row)):
                        changed.append((thread, item))
                continue
            try:
                if _settled(conn, ledger, thread, work, row):
                    done.append((dict(row), work))
            except enforcement.SOURCE_ERRORS:
                continue
        return done, changed

    def write(conn):
        with conn:
            for row, work in done:
                if work.startswith("file:"):
                    # Acquire the SQLite writer before reading the current audience, history and filing.
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    thread, _ = split(row["source_id"])
                    try:
                        if not _settled(conn, ledger, thread, work, row):
                            continue
                    except enforcement.SOURCE_ERRORS:
                        continue
                settle(conn, row, work)
            for thread, item in changed:  # The desk has answered the comments, or the operator has sent some.
                if open_item(conn, stream, thread, item.work):
                    take(conn, stream, thread, item, None)

    # Looking can take a while for a long thread, so the writer only gets what has ended.
    done, changed = await ledger.store.read_history(look)
    if done or changed:
        await ledger.write(write)


def _settled(conn, ledger, thread, work, row):
    kind, _, key = work.partition(":")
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
        work_left = filing_work(conn, ledger, thread, row)
        return not work_left.messages and not work_left.points
    if kind == "lane":
        lane = conn.execute("SELECT work_state,accountable_thread_id FROM v2_assistant_composite_lanes WHERE lane_id=?",
                            (key,)).fetchone()
        return lane is None or lane["accountable_thread_id"] is not None or lane["work_state"] not in OPEN_WORK_STATES
    return False  # Only the desk can say that it acted on an operator's words.
