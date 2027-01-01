"""The thread owns its history: each text of the agent that led it is filed once, with its assignment and exact run.

Filing decides eligibility while the evidence exists. A read only takes stored rows and can still withhold them."""
from contextlib import closing
from datetime import timedelta
import hashlib
from itertools import islice
import json
import re
import sqlite3

from retention import RetentionError
from store_work_lanes import _binding_streams_conn, _is_composite, _protected
import thread_chat
import thread_direct
import thread_leads
import thread_tags as tags
import thread_turn_boundary as boundary

PAGE = 500
# Events of a run can be saved late. After this long without one its period is complete.
SETTLED = "-1 hour"
NEAR = timedelta(seconds=2)
FROM_BIRTH = "thread_turns_from_birth"
SPOKEN = """CASE WHEN json_valid(event_json) THEN json_extract(event_json,'$.kind')='ASSIST_TEXT'
    AND COALESCE(json_extract(event_json,'$.raw.is_sidechain'),0)=0
    AND trim(COALESCE(json_extract(event_json,'$.text'),''))<>'' END"""
# The live Chat hides these last lines by the same rule (privateTurns.ts). A test compares both files.
START_REPLY = "Nothing new."
LAST_LINE = re.compile(r"nothing new|next update in [0-9]{1,5} minutes?|that was the complete result")
PRIVATE_NOTICE = re.compile(r"\[pentacle-notice:(?:thread_status_reminder:|plus-lane-|plus-title-|home-question:)")
TURN_START = f"""CASE WHEN json_valid(event_json) THEN {boundary.INPUT} OR {boundary.FINAL}
    OR json_extract(event_json,'$.raw.subtype')='synthetic-user'
    AND ltrim(json_extract(event_json,'$.text'),char(9,10,13,32)) GLOB '<task-notification>*' END"""


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_turn_periods (
        assignment_sequence INTEGER PRIMARY KEY REFERENCES v2_thread_events(sequence),
        thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id), stream_id TEXT NOT NULL, generation TEXT NOT NULL,
        birth TEXT, cursor INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'open',
        filed INTEGER NOT NULL DEFAULT 0, withheld INTEGER NOT NULL DEFAULT 0, unproven INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_turns (
        event_id INTEGER PRIMARY KEY,
        assignment_sequence INTEGER NOT NULL REFERENCES v2_thread_turn_periods(assignment_sequence),
        thread_id TEXT NOT NULL, stream_id TEXT NOT NULL, happened_at TEXT NOT NULL, opening_words TEXT NOT NULL,
        session_created_at TEXT NOT NULL, written_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_thread_turns_page ON v2_thread_turns(assignment_sequence,happened_at)")
    # Periods that were read from the thread's record on are read once more, from the start of the run.
    if conn.execute("INSERT OR IGNORE INTO v2_thread_filing_state(source) VALUES (?)", (FROM_BIRTH,)).rowcount:
        for period in conn.execute("""SELECT p.* FROM v2_thread_turn_periods p
                JOIN v2_home_discussions d USING(assignment_sequence) WHERE p.state<>'unproven'""").fetchall():
            if _run(conn, period):
                conn.execute("UPDATE v2_thread_turn_periods SET cursor=0,withheld=0,state='open' WHERE assignment_sequence=?",
                             (period["assignment_sequence"],))
    # A run is marked in the transaction that hides it or gives it a role, and keeps the mark for good. Its birth
    # names it, because a new run rewrites the same row. Which roles are protected is the reader's question.
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='v2_run_marks'").fetchone():
        return
    conn.execute("""CREATE TABLE v2_run_marks (stream_id TEXT NOT NULL, birth TEXT NOT NULL, mark TEXT NOT NULL,
        PRIMARY KEY(stream_id,birth,mark)) WITHOUT ROWID""")
    mark = """INSERT OR IGNORE INTO v2_run_marks
        SELECT {0}host||':'||{0}session_name,{0}created_at,'hidden' {1} COALESCE({0}visibility,'default') NOT IN ('default','visible')
        UNION ALL SELECT {0}host||':'||{0}session_name,{0}created_at,'role:'||{0}role {1} COALESCE({0}role,'')<>''"""
    for name, event in (("opened", "INSERT"), ("changed", "UPDATE OF visibility,role,created_at")):
        conn.execute(f"CREATE TRIGGER v2_run_marks_{name} AFTER {event} ON sessions BEGIN {mark.format('NEW.', 'WHERE')}; END")
    # An older run has only its last state. A change before this table existed left no record.
    conn.execute(mark.format("", "FROM sessions WHERE"))


def release_staging(conn, stream, birth, *, shown=True):
    """A new thread's agent starts hidden and is shown with its first message. That start hides nothing it says there.

    'staged' stays, so this happens once. Whoever hides the run later marks it again."""
    conn.execute("INSERT OR IGNORE INTO v2_run_marks VALUES (?,?,'staged')", (stream, birth))
    if shown:
        conn.execute("DELETE FROM v2_run_marks WHERE stream_id=? AND birth=? AND mark='hidden'", (stream, birth))


def _staged_before(conn):
    """Agents shown with their thread before the start left its mark behind, and whether their last state was visible."""
    found = []
    for stream, birth in conn.execute("""SELECT target,birth FROM v2_home_discussions d WHERE thread_id IS NOT NULL
            AND EXISTS (SELECT 1 FROM v2_run_marks WHERE stream_id=d.target AND birth=d.birth AND mark='hidden')
            AND NOT EXISTS (SELECT 1 FROM v2_run_marks WHERE stream_id=d.target AND birth=d.birth AND mark='staged')
            """).fetchall():
        seat, _ = thread_chat.session_row(conn, stream)
        found.append((stream, birth, bool(seat) and seat["created_at"] == birth and seat["visibility"] in ("default", "visible")))
    return found


def _vetoed(conn, stream, birth):
    """What the operator may not read from this run, whatever became of it or took its name later."""
    marks = {row[0] for row in conn.execute("SELECT mark FROM v2_run_marks WHERE stream_id=? AND birth=?", (stream, birth))}
    return bool("hidden" in marks or any(_protected({"role": mark[5:]}) for mark in marks if mark.startswith("role:"))
                or _is_composite({"stream_id": stream}) or stream in _binding_streams_conn(conn, None)
                or thread_direct.reserved_name(stream) or thread_direct.membership(conn, stream) is not None)


def readable(conn, identity, stream, generation, birth, *, live_too=False):
    """The live Chat shows its own transcript to the operator. A lead has only the thread."""
    lead = thread_leads.current_lead(conn, identity)
    live = (lead == dict(stream_id=stream, generation=generation) and thread_leads.seat_active(conn, stream, generation)
            and conn.execute("SELECT 1 FROM v2_thread_chats WHERE thread_id=? AND stream_id=? AND generation=?",
                             (identity, stream, generation)).fetchone())
    return (live_too or not live) and not _vetoed(conn, stream, birth)


# -- filing --------------------------------------------------------------------


def _periods(conn, parent):
    """Assignments that have no record yet, of threads that the operator opened with Plus or through the main chat."""
    return [row[:4] for row in conn.execute("""SELECT e.sequence,e.thread_id,l.lead_stream_id,l.lead_generation,
            EXISTS (SELECT 1 FROM v2_home_discussions d WHERE d.thread_id=e.thread_id) AS home
        FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence) JOIN v2_threads t USING(thread_id)
        WHERE t.stream_id=? AND e.operation='lead_set' AND l.lead_stream_id<>'' AND l.lead_generation<>''
          AND NOT EXISTS (SELECT 1 FROM v2_thread_turn_periods p WHERE p.assignment_sequence=e.sequence)
          AND (home OR EXISTS (SELECT 1 FROM (SELECT thread_id,spawn_key FROM v2_thread_chats
              UNION ALL SELECT thread_id,spawn_key FROM v2_thread_former_chats) c
              WHERE c.thread_id=e.thread_id AND c.spawn_key GLOB 'thread-chat-*'))
        ORDER BY e.sequence""", (parent,)) if row["home"] or thread_chat.operator_opened(conn, row["thread_id"])]


def _start(conn, sequence):
    """A thread from the main chat is recorded after its agent got the first message. That run began only for this thread."""
    return conn.execute("""SELECT COALESCE(d.birth,e.created_at) FROM v2_thread_events e
        LEFT JOIN v2_home_discussions d ON d.thread_id=e.thread_id AND d.assignment_sequence=e.sequence
        WHERE e.sequence=?""", (sequence,)).fetchone()[0]


def _run(conn, period):
    """The run's birth, end and seat, or None when they can no longer be proved."""
    stream, generation = period["stream_id"], period["generation"]
    seat, _ = thread_chat.session_row(conn, stream)
    if not seat or seat["session_generation"] != generation or not seat["created_at"]:
        return None
    runs = conn.execute("""SELECT generation,created_at,closed_at FROM v2_session_generation_history
        WHERE host=? AND session_name=?""", stream.split(":", 1)).fetchall()
    # Events carry only the seat's birth in full seconds. Another run born that close cannot be told apart.
    birth = tags.instant(seat["created_at"])
    if any(r["generation"] != generation and abs(tags.instant(r["created_at"]) - birth) < NEAR for r in runs):
        return None
    closed = next((r["closed_at"] for r in runs if r["generation"] == generation), None) or seat["closed_at"]
    after = conn.execute(f"""SELECT b.created_at FROM v2_thread_events b LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
        WHERE b.thread_id=? AND b.sequence>? AND {thread_leads.BINDING_DECISION} ORDER BY b.sequence LIMIT 1""",
        (period["thread_id"], period["assignment_sequence"])).fetchone()
    start = _start(conn, period["assignment_sequence"])
    ends = [tags.instant(end) for end in (closed, after and after[0]) if end]
    return seat, tags.instant(start), min(ends, default=None)


def _events(conn, period, birth, limit):
    """Saved texts after the cursor. The archive keeps the event ID, so a copy in both places is one event."""
    found = {}
    for table in ["main.session_event_tail", *filter(None, [tags.archived_event_table(conn)])]:
        for row in conn.execute(f"""SELECT event_id,event_ts,event_json,session_created_at,stream_id FROM {table} WHERE stream_id=?
                AND session_created_at=? AND event_id>? AND {SPOKEN} ORDER BY event_id LIMIT ?""",
                (period["stream_id"], birth, period["cursor"], limit)):
            found.setdefault(row["event_id"], row)
    return [found[key] for key in sorted(found)][:limit]


def _fixed(text):
    return LAST_LINE.fullmatch(" ".join(re.sub(r"[*_`>\"“”]", "", text).split()).rstrip(".!").lower())


def _thread_start(conn, row, event):
    """Only the first input of this run can be the start, and only with the very text that the desk's receipt says was delivered."""
    from store import _nonempty_client_binding
    from tell_proof import delivery_wire
    wire = delivery_wire(event)
    if not isinstance(wire, str) or _nonempty_client_binding(event):
        return False
    started = conn.execute("""SELECT json_extract(o.delivery_receipt,'$.transport') AS transport,
              json_extract(o.delivery_receipt,'$.pointer') AS pointer,
              json_extract(o.delivery_receipt,'$.prompt_sha256') AS digest
            FROM v2_spawn_outcomes o JOIN v2_start_threads USING(host,session_name,request_id)
            JOIN sessions s USING(host,session_name)
            WHERE o.host=? AND o.session_name=? AND s.created_at=? AND o.state='delivered'
              AND front_desk=1 AND thread_id IS NOT NULL""",
            (*row["stream_id"].split(":", 1), row["session_created_at"])).fetchone()
    if not started or not (wire == started["pointer"] if started["transport"] == "staged" else
                           started["transport"] in ("direct", "native_argv")
                           and hashlib.sha256(wire.encode()).hexdigest() == started["digest"]):
        return False
    with closing(boundary.events(conn, row["stream_id"], row["session_created_at"], boundary.INPUT, 1,
                                 through=row["event_id"] - 1)) as previous:
        return next(previous, None) is None


def _private_last_line(conn, row):
    """Check the final line against what began its turn, both for display and for filing."""
    event = json.loads(row["event_json"])
    if not _fixed(event["text"]) or not tags.is_turn_final(event):
        return False
    woken = False
    with closing(boundary.events(conn, row["stream_id"], row["session_created_at"], TURN_START, PAGE,
                                 through=row["event_id"] - 1)) as earlier:
        for found in earlier:
            start = json.loads(found["event_json"])
            if start["kind"] in ("USER", "TELL"):
                if event["text"] == START_REPLY and not event.get("attachments") and _thread_start(conn, found, start):
                    return True
                if start["kind"] != "USER" or not PRIVATE_NOTICE.match(start.get("text") or ""):
                    return False
                # A notice may still be waiting for delivery proof. Only exempt a verified operator input.
                from tell_proof import input_origin
                return input_origin(conn, start, found["event_id"], indexed_tells=True)["kind"] != "operator"
            if start["kind"] == "ASSIST_TEXT":
                return woken
            woken = True
    return False


def mark_private_line(conn, event):
    """Mark the start and final line independently so a page may begin inside the turn."""
    from store import _nonempty_client_binding
    text = event.get("text")
    # What an app sent is a person's own.
    start = event.get("kind") in ("USER", "TELL") and not _nonempty_client_binding(event)
    if not start and (event.get("kind") != "ASSIST_TEXT" or not isinstance(text, str) or len(text) > 80 or not _fixed(text)):
        return event
    try:
        row = tags.bound_event(conn, event.get("daemon_seq"))
        # A long text may be shortened on its way out. The saved one is compared.
        if not row or not (_thread_start(conn, row, json.loads(row["event_json"])) if start else _private_last_line(conn, row)):
            return event
    except (RetentionError, sqlite3.Error, ValueError):
        return event  # The mark is only a hint. A lost archive must not stop the message.
    mark = "private_thread_start" if start else "private_last_line"
    return {**event, "raw": {**(event.get("raw") or {}), mark: True}}


def _file(conn, period):
    """File one page and move the cursor in the same transaction. True asks for another page."""
    run = _run(conn, period)
    if run is None:
        # Without a known birth these are the texts of the whole name. Which run each belongs to cannot be proved.
        count = conn.execute(f"""SELECT count(*) FROM main.session_event_tail WHERE stream_id=? AND event_id>?
            AND session_created_at=COALESCE(?,session_created_at) AND {SPOKEN}""",
            (period["stream_id"], period["cursor"], period["birth"])).fetchone()[0]
        conn.execute("UPDATE v2_thread_turn_periods SET state=?,unproven=? WHERE assignment_sequence=?",
                     ("done" if period["birth"] and not count else "unproven", count, period["assignment_sequence"]))
        return False
    seat, start, end = run
    newest = max(period["cursor"], _newest(conn, period, seat["created_at"]))
    events = _events(conn, period, seat["created_at"], PAGE)
    # A run that retention moved away before the marks existed still has its last state.
    hidden = (_vetoed(conn, period["stream_id"], seat["created_at"]) or _protected(dict(seat))
              or seat["visibility"] not in ("default", "visible"))
    withheld, now = 0, tags.timestamp()
    for event in events:
        try:
            when = tags.instant(event["event_ts"])
        except (TypeError, ValueError):
            withheld += 1
            continue
        if when < start or end is not None and when >= end:
            continue
        if hidden:
            withheld += 1
            continue
        if _private_last_line(conn, event):
            continue
        words = " ".join(json.loads(event["event_json"])["text"].split())[:160]
        conn.execute("INSERT OR IGNORE INTO v2_thread_turns VALUES (?,?,?,?,?,?,?,?)", (
            event["event_id"], period["assignment_sequence"], period["thread_id"], period["stream_id"], tags.timestamp(when),
            words, event["session_created_at"], now))
    more = len(events) == PAGE
    cursor = events[-1]["event_id"] if more else newest
    conn.execute("""UPDATE v2_thread_turn_periods SET birth=?,cursor=?,withheld=withheld+?,state=?,
        filed=(SELECT count(*) FROM v2_thread_turns t WHERE t.assignment_sequence=v2_thread_turn_periods.assignment_sequence)
        WHERE assignment_sequence=?""", (seat["created_at"], cursor, withheld, "open" if more or not _over(conn, end) else "done",
                                         period["assignment_sequence"]))
    return more


def _newest(conn, period, birth):
    return max(conn.execute(f"SELECT max(event_id) FROM {table} WHERE stream_id=? AND session_created_at=?",
                            (period["stream_id"], birth)).fetchone()[0] or 0
               for table in ["main.session_event_tail", *filter(None, [tags.archived_event_table(conn)])])


def _due(conn, period):
    """Whether a period has something to file or to settle, without reading a text."""
    run = _run(conn, period)
    if run is None or not period["cursor"]:
        return True
    seat, _, end = run
    return _over(conn, end) or conn.execute("""SELECT 1 FROM main.session_event_tail WHERE stream_id=?
        AND session_created_at=? AND event_id>? LIMIT 1""",
        (period["stream_id"], seat["created_at"], period["cursor"])).fetchone() is not None


def _over(conn, end):
    return end is not None and bool(conn.execute("SELECT julianday(?)<julianday('now',?)",
                                                 (tags.timestamp(end), SETTLED)).fetchone()[0])


def _open(conn):
    return conn.execute("SELECT * FROM v2_thread_turn_periods WHERE state='open' ORDER BY assignment_sequence").fetchall()


async def tick(ledger):
    """The backfill is this same step from the start of each period. The event's own ID makes a repeat harmless."""
    parent = ledger.composite_stream

    def due(conn):
        return (_periods(conn, parent),
                [period["assignment_sequence"] for period in _open(conn) if _due(conn, period)], _staged_before(conn))

    def release(conn):
        for stream, birth, shown in _staged_before(conn):
            release_staging(conn, stream, birth, shown=shown)

    def register(conn):
        conn.executemany("""INSERT OR IGNORE INTO v2_thread_turn_periods(assignment_sequence,thread_id,stream_id,generation)
            VALUES (?,?,?,?)""", map(tuple, _periods(conn, parent)))

    def page(conn, sequence):
        period = conn.execute("SELECT * FROM v2_thread_turn_periods WHERE assignment_sequence=? AND state='open'",
                              (sequence,)).fetchone()
        return bool(period) and _file(conn, period)

    async def write(step, *args):
        def operation(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return step(conn, *args)
        return await ledger.write(operation, settle_on_cancel=True)

    fresh, waiting, staged = await ledger.store.read_feature(due)
    if staged:
        await write(release)
    if fresh:
        await write(register)
        _, waiting, _ = await ledger.store.read_feature(due)
    for sequence in waiting:
        # One page of one period at a time, so a long history never holds the writer.
        while await write(page, sequence):
            pass


def audit(conn):
    """Totals only, for every caller. A run, thread or lead named here would tell what a read withholds."""
    return dict(conn.execute("""SELECT COALESCE(sum(filed),0) AS filed,COALESCE(sum(withheld),0) AS withheld,
        COALESCE(sum(unproven),0) AS unproven FROM v2_thread_turn_periods""").fetchone())


# -- the operator's read ---------------------------------------------------------


class Turns:
    """The caller has proved the operator and the audience of every member."""

    def __init__(self, conn, members, *, live_too=False):
        self.conn = conn
        self.members = json.dumps(sorted(members))
        periods = conn.execute("""SELECT assignment_sequence,thread_id,stream_id,generation,birth FROM v2_thread_turn_periods
            WHERE birth IS NOT NULL AND thread_id IN (SELECT value FROM json_each(?))""", (self.members,)).fetchall()
        self.runs = {p["assignment_sequence"]: (p["stream_id"], p["generation"]) for p in periods
                     if readable(conn, p["thread_id"], p["stream_id"], p["generation"], p["birth"], live_too=live_too)}
        self.allowed = json.dumps(list(self.runs))

    def rows(self, limit, *, before=None, after_key=None, lead=None):
        """One exact page in the timeline's own order and key. An ordinary filing of the same answer replaces its turn,
        and so does a post, which the thread shows by itself.

        For a lead the page has only the turns of others and marks them as answers without a certain question."""
        allowed = self.allowed if lead is None else json.dumps([key for key, run in self.runs.items() if run != lead])
        mark = {} if lead is None else {"unmatched": True}
        where, params = "", []
        if before is not None:
            where, params = " AND t.happened_at<?", [before]
        if after_key is not None:
            happened, *subject = after_key
            where += """ AND (t.happened_at<? OR (t.happened_at=?
                AND (CAST(t.event_id AS TEXT),'direct_reply',t.stream_id)>(?,?,?)))"""
            params += [happened, happened, *subject]
        return [_row(row) | mark for row in self.conn.execute(f"""SELECT t.* FROM v2_thread_turns t
            WHERE t.assignment_sequence IN (SELECT value FROM json_each(?)) {where}
              AND NOT EXISTS (SELECT 1 FROM v2_thread_tags g WHERE g.subject_kind='direct_reply' AND g.target_kind='thread'
                AND g.subject_stream=t.stream_id AND g.subject_id=CAST(t.event_id AS TEXT))
              AND NOT EXISTS (SELECT 1 FROM v2_thread_public_appends a WHERE a.reply_event_id=t.event_id)
              AND NOT EXISTS (SELECT 1 FROM {tags.PUBLICATION_TABLE} p WHERE p.event_id=t.event_id)
            ORDER BY t.happened_at DESC,CAST(t.event_id AS TEXT),t.stream_id LIMIT ?""",
            (allowed, *params, limit))]

    def text(self, row):
        """The saved text of a filed turn, also after its answer was filed the ordinary way."""
        if row["subject_kind"] == "direct_reply" and row["subject_id"].isdecimal() and self.conn.execute(
                """SELECT 1 FROM v2_thread_turns WHERE event_id=? AND stream_id=?
                AND assignment_sequence IN (SELECT value FROM json_each(?))""",
                (int(row["subject_id"]), row["subject_stream"], self.allowed)).fetchone():
            event = tags.bound_event(self.conn, int(row["subject_id"]))
            if event and event["stream_id"] == row["subject_stream"]:
                return json.loads(event["event_json"]).get("text")


def _row(turn):
    return dict(subject_kind="direct_reply", subject_stream=turn["stream_id"], subject_id=str(turn["event_id"]),
                entry_kind="direct_reply", happened_at=turn["happened_at"], author=turn["stream_id"],
                opening_words=turn["opening_words"], detail="", source_missing=False, written_at=turn["written_at"],
                pointer={"event_id": turn["event_id"], "session_created_at": turn["session_created_at"]})


def merged(stored, turns, limit):
    """Both pages are complete up to their limit, so their first rows together are the next page."""
    rows = sorted([*stored, *turns], key=lambda row: (row["subject_id"], row["subject_kind"], row["subject_stream"]))
    return list(islice(sorted(rows, key=lambda row: row["happened_at"], reverse=True), limit))
