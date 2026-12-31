"""Hand a Home message marked with one thread to that thread's lead.

The mark, its outcome and every copy are recorded here. The duty itself stays in
v2_thread_lead_deliveries, so the existing copy, reply and return paths carry it.
"""

from hashlib import sha256
import json
import logging
import sqlite3
import time

from retention import RetentionError
import thread_home
import thread_leads as leads
import thread_registry
import thread_replace
import thread_reply_duty as duty
import thread_subscription as subscriptions
import thread_tags as tags

log = logging.getLogger(__name__)
READ = "home.routes"
TAKE_BACK = "thread.take-back"
DIRECT_REPLY = "home_direct_reply_v1"
# Ledger writes that can change the state on a message.
CHANGES = frozenset({TAKE_BACK, "thread.reply", "thread.lead.set"})
RULING = "thread.home.route.ruling"
DESK_REASONS = frozenset({"operations", "cross_lane_ruling", "lead_unreachable"})
TAKE_BACK_REASONS = frozenset({"wrong_mark", "lead_unreachable", "cross_lane_ruling"})
CASE = "home-route-case:"
WITHDRAWN = "home-route-withdrawn:"
ISSUE_POST = "home-issue:"
WAIT_S = 300
LIMIT_S = 1800
# Capture reports a turn's start in whole seconds, so it can differ from its own input's timestamp.
START_SLACK_S = 2
# The events that show whether a copy began a turn or joined a running one.
TURN_EVENTS = """(json_extract(event_json,'$.kind') IN ('USER','TELL','ASSIST_TEXT','TOOL_USE','TOOL_RESULT')
    OR json_extract(event_json,'$.raw.subtype') IN ('provider-turn-error','provider-turn-control'))"""
# One open duty: admitted by a mark, not returned and without a final.
OPEN = f"""FROM v2_home_route_marks m JOIN v2_thread_lead_deliveries d USING(stream_id,message_id)
    WHERE m.admitted_at IS NOT NULL AND {duty.HELD}"""


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_home_route_marks (
        stream_id TEXT NOT NULL, message_id TEXT NOT NULL,
        mode TEXT NOT NULL, answer TEXT NOT NULL, answer_reason TEXT, set_by TEXT NOT NULL,
        outcome TEXT NOT NULL, decided_at TEXT NOT NULL, admitted_at TEXT, return_note TEXT,
        state TEXT, state_revision INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(stream_id,message_id))""")
    if "handover_json" not in {r[1] for r in conn.execute("PRAGMA table_info(v2_home_route_marks)")}:
        conn.execute("ALTER TABLE v2_home_route_marks ADD COLUMN handover_json TEXT")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_home_route_marks_live
        ON v2_home_route_marks(stream_id) WHERE state IS NOT NULL AND state<>'answered'""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_home_route_copies (
        sequence INTEGER PRIMARY KEY, notice_id TEXT NOT NULL UNIQUE,
        stream_id TEXT NOT NULL, message_id TEXT NOT NULL, thread_id TEXT NOT NULL,
        lead_stream_id TEXT NOT NULL, lead_generation TEXT NOT NULL,
        duty INTEGER NOT NULL, sent_at TEXT NOT NULL)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_home_route_copies_message
        ON v2_home_route_copies(stream_id,message_id,sequence)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_home_route_cases (
        stream_id TEXT NOT NULL, message_id TEXT NOT NULL, opened_at TEXT NOT NULL,
        causes_json TEXT NOT NULL, notice_id TEXT, PRIMARY KEY(stream_id,message_id))""")


def mode(conn):
    return tags.setting(conn, tags.HOME_ROUTE)


def native_mode(conn):
    """New Home decisions use the ordinary registered Chat path."""
    return mode(conn) == "on"


def one_way(conn):
    """Protected Home with the hand-over on. A thread starts with its lead, and only the lead speaks in it."""
    return bool(_installed(conn)) and native_mode(conn) and tags.setting(conn, tags.PROTECTED_HOME) == "on"


LEAD_SPEAKS = "thread_lead_speaks: this thread has a lead, who answers there and whose result reaches Home by itself"


def speaking_lead(conn, identity):
    """The thread's lead while it can still write."""
    import thread_leads
    lead = thread_leads.current_lead(conn, identity)
    return None if thread_leads.gone(conn, lead) else lead


def leave_to_lead(conn, identity, way_out=""):
    """Nothing the desk publishes is shown in a thread that has a lead."""
    # A merged thread's old ID leads to the thread it is in, and a deferred thread comes back with its lead.
    lead = one_way(conn) and leads.retained_lead(conn, thread_registry.canonical_thread_id(conn, identity))
    if lead and not leads.gone(conn, lead):
        raise ValueError(LEAD_SPEAKS + way_out)


def admits(value, set_by):
    """Whether this mode hands over a mark. In `observe` only the operator's own choice of a line does."""
    return value == "on" or value == "observe" and set_by == "service"


def _installed(conn):
    # Core routing also runs before the ledger initializes and after it failed to.
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE name='v2_home_route_marks'").fetchone()


def saved(conn, stream, message):
    return _installed(conn) and conn.execute(
        "SELECT * FROM v2_home_route_marks WHERE stream_id=? AND message_id=?", (stream, message)).fetchone()


def marked(conn, stream, message):
    """Whether this message's duty, open or closed, was admitted by a mark."""
    row = saved(conn, stream, message)
    return bool(row and row["admitted_at"])


def open_duty(conn, stream, message):
    from store_routing import _member_finalized_conn

    row = _installed(conn) and conn.execute(
        f"SELECT m.*,d.thread_id,d.lead_stream_id,d.lead_generation,d.notice_id {OPEN} "
        "AND m.stream_id=? AND m.message_id=?", (stream, message)).fetchone()
    return row if row and not _member_finalized_conn(conn, stream, message) else None


def open_duties(conn, stream):
    """Indexed by the live state, so a quiet chat costs one empty probe."""
    if not _installed(conn):
        return []
    rows = conn.execute("""SELECT message_id FROM v2_home_route_marks
        WHERE stream_id=? AND state IS NOT NULL AND state<>'answered' ORDER BY admitted_at,rowid""", (stream,)).fetchall()
    return [row for row in (open_duty(conn, stream, key) for key, in rows) if row]


def exclude_open(conn):
    """Predicate for routing queries with a route aliased to r. A final ends the row's other predicates."""
    if not _installed(conn):
        return ""
    return f""" AND NOT EXISTS (SELECT 1 {OPEN} AND m.stream_id=r.stream_id AND m.message_id=r.input_identity) """


def ids_of(conn, stream, message):
    row = conn.execute("SELECT thread_ids_json FROM v2_assistant_thread_links WHERE stream_id=? AND message_id=?",
                       (stream, message)).fetchone()
    return json.loads(row[0]) if row else []


# --- the mark ---------------------------------------------------------------

def answer_fields(spec):
    """The two answer fields of a mark, checked together."""
    answer, reason = spec.get("answer"), spec.get("answer_reason")
    if answer == "leads" and "answer_reason" not in spec or answer == "desk" and reason in DESK_REASONS:
        return {key: spec[key] for key in ("answer", "answer_reason") if key in spec}
    raise ValueError("assistant_mark_answer_invalid")


def require_mark(conn, stream, message, spec, *, unavailable):
    """In observe and on, a first classification names its threads and who answers."""
    if unavailable or mode(conn) == "off" or saved(conn, stream, message):
        return
    if "about_thread_ids" not in spec or "answer" not in spec:
        raise ValueError("assistant_mark_required: give about_thread_ids (may be empty) and answer")


def _route(conn, stream, message):
    from store_routing import _ORDINARY_INPUT
    return conn.execute(f"""SELECT r.* FROM {tags.ROUTE_TABLE} r
        WHERE r.stream_id=? AND r.input_identity=? AND {_ORDINARY_INPUT}""", (stream, message)).fetchone()


def _eligible(conn, stream, thread_id):
    """Returns the open thread's qualifying lead, or the reason there is none."""
    from thread_direct import audience

    thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, thread_id)).fetchone()
    if not thread or thread["state"] != "open":
        return None, "thread_not_open"
    lead = leads.current_lead(conn, thread_id)
    if (not lead or audience(conn, thread_id) is not None
            or not leads.lead_may_read(conn, lead["stream_id"], lead["generation"], thread_id)):
        return None, "no_lead"
    return lead, None


def _select(conn, store, route, ids, answer, reason, *, opening=False):
    """Why the desk answers, or None when the duty may be admitted."""
    if answer == "desk":
        return reason
    if len(ids) != 1:
        return "several" if ids else "none"
    _, blocked = _eligible(conn, route["stream_id"], ids[0])
    if blocked:
        return blocked
    if tags.setting(conn, tags.LEAD_MODE) != "on":
        return "mode"
    return duty.admission(conn, route, classified=True, store=store, marked=True, opening=opening)[1]


def _record(conn, route, answer, reason, outcome, set_by, now):
    conn.execute("""INSERT INTO v2_home_route_marks
        (stream_id,message_id,mode,answer,answer_reason,set_by,outcome,decided_at) VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(stream_id,message_id) DO UPDATE SET mode=excluded.mode,answer=excluded.answer,
            answer_reason=excluded.answer_reason,set_by=excluded.set_by,outcome=excluded.outcome,
            decided_at=excluded.decided_at""",
        (route["stream_id"], route["input_identity"], mode(conn), answer, reason, set_by, outcome, now))


def decide(conn, store, stream, message, ids, answer, reason, *, set_by, opening=False):
    """Record the outcome of a saved mark and admit the duty it selected where the mode allows it."""
    route = _route(conn, stream, message)
    if route is None:
        raise ValueError("assistant_classify_dispatch_state_invalid")
    outcome = _select(conn, store, route, ids, answer, reason, opening=opening) or "lead"
    # The desk must keep the opening in its pass so it can acknowledge it and link the planner's final.
    if opening and ids and outcome in ("lead", "several"):
        outcome = "new_discussion"
    now = tags.timestamp()
    _record(conn, route, answer, reason, outcome, set_by, now)
    if outcome == "lead" and admits(mode(conn), set_by):
        lead, _ = _eligible(conn, stream, ids[0])
        conn.execute("""UPDATE v2_home_route_marks SET admitted_at=?,state='waiting',state_revision=1
            WHERE stream_id=? AND message_id=?""", (now, stream, message))
        notice = _copy(conn, route, ids[0], lead, now, holds=True)
        conn.execute("""INSERT INTO v2_thread_lead_deliveries
            (stream_id,message_id,thread_id,decided_at,lead_stream_id,lead_generation,notice_id,duty)
            VALUES (?,?,?,?,?,?,?,'lead')""",
            (stream, message, ids[0], now, lead["stream_id"], lead["generation"], notice))
        duty.project_turn(conn, route)
        return
    if tags.setting(conn, tags.LEAD_MODE) == "on":
        for identity in ids:
            lead, _ = _eligible(conn, stream, identity)
            if lead and not conn.execute("""SELECT 1 FROM v2_home_route_copies WHERE stream_id=? AND message_id=?
                    AND thread_id=? AND lead_stream_id=?""", (stream, message, identity, lead["stream_id"])).fetchone():
                _copy(conn, route, identity, lead, now, holds=False)


def classify(conn, store, stream, message, spec):
    """Apply the desk's mark inside its classification. A preset or returned one may be left out.

    Only the first mark decides who answers."""
    from store_routing import _about_revision, _about_source, _save_about, initial_about

    if "places" in spec:
        import home_handover
        home_handover.admit(conn, stream, message, spec)
        return
    if mode(conn) == "off":
        if "about_thread_ids" in spec:
            initial_about(conn, stream, message, spec["about_thread_ids"], allow_same=True)
        return
    prior = saved(conn, stream, message)
    sequence = _about_source(conn, stream, message)
    revision, before = _about_revision(conn, stream, message, sequence)
    if prior is None:
        # A label corrected before this first pass already has a revision.
        _save_about(conn, stream, message, sequence, spec["about_thread_ids"], revision + 1)
        decide(conn, store, stream, message, spec["about_thread_ids"], spec["answer"], spec.get("answer_reason"),
               set_by="desk", opening=spec.get("home_decision", {}).get("kind") == "new_discussion")
        return
    ids = spec.get("about_thread_ids", before)
    answer, reason = ((spec["answer"], spec.get("answer_reason")) if "answer" in spec
                      else (prior["answer"], prior["answer_reason"]))
    if (ids, answer, reason) == (before, prior["answer"], prior["answer_reason"]):
        return
    if ids != before:
        _save_about(conn, stream, message, sequence, ids, revision + 1)
    _store_answer(conn, stream, message, answer, reason)


def _store_answer(conn, stream, message, answer, reason):
    conn.execute("""UPDATE v2_home_route_marks SET answer=?,answer_reason=?,set_by='desk'
        WHERE stream_id=? AND message_id=?""", (answer, reason, stream, message))


def correct(conn, ledger, stream, message, ids, spec):
    """Follow a corrected mark. The caller has checked the desk and saves the link itself."""
    prior = saved(conn, stream, message)
    if prior is None:
        return
    if prior["handover_json"]:
        raise ValueError("home_places_conflict")
    answer, reason = ((spec["answer"], spec.get("answer_reason")) if "answer" in spec
                      else (prior["answer"], prior["answer_reason"]))
    current = open_duty(conn, stream, message)
    if current is None:
        _store_answer(conn, stream, message, answer, reason)
        return
    same_thread = ids == [current["thread_id"]]
    if same_thread and answer == "leads":
        return
    if _acknowledged(conn, stream, message):
        raise ValueError("thread_duty_acknowledged")
    route = _route(conn, stream, message)
    _store_answer(conn, stream, message, answer, reason)
    if not admits(mode(conn), "desk") or _select(conn, ledger.store, route, ids, answer, reason) is not None:
        give_back(conn, ledger, stream, message, reason if same_thread else "wrong_mark")
        return
    lead, _ = _eligible(conn, stream, ids[0])
    _move(conn, route, current, ids[0], lead)


def line_thread(conn, stream, message):
    """The one proven thread a chat line shows, whether its lead or the desk wrote it."""
    from assistant_thread_origins import _publication

    row = message.startswith("publication:") and conn.execute(
        f"SELECT event_id FROM {tags.PUBLICATION_TABLE} WHERE stream_id=? AND publication_key=?",
        (stream, message.removeprefix("publication:"))).fetchone()
    if not row:
        return None
    try:
        origin = _publication(conn, stream, message, row[0])
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, sqlite3.Error, RetentionError):
        return None
    return origin["thread_id"] if origin else None


def landed(conn, store, route):
    """A direct reply to a thread's line gets its mark as it lands, before the desk's pass."""
    from store_routing import initial_about

    stream, message = route["stream_id"], route["input_identity"]
    if not route["reply_to_message_id"] or not _installed(conn):
        return False
    admission = json.loads(route["route_json"] or "{}")
    if not admission.get("home_reply") or saved(conn, stream, message):
        return False
    conn.execute("SAVEPOINT home_reply_mark")
    try:
        thread = admission.get("home_reply_thread_id")
        if "home_reply_thread_id" not in admission:  # Already queued before the upgrade.
            thread = line_thread(conn, stream, route["reply_to_message_id"])
        if thread is not None:
            initial_about(conn, stream, message, [thread])
            if mode(conn) != "off" and not native_mode(conn):
                decide(conn, store, stream, message, [thread], "leads", None, set_by="service")
        return thread is not None
    except Exception:  # The input has landed. Without a mark it is an ordinary message for the desk.
        conn.execute("ROLLBACK TO home_reply_mark")
        log.warning("subsystem=thread_home_route action=reply_mark_failed message=%s", message, exc_info=True)
        return False
    finally:
        conn.execute("RELEASE home_reply_mark")


# --- copies and moves -------------------------------------------------------

def _copy(conn, route, thread_id, lead, now, *, holds, acknowledged=False):
    from message_summaries import rule
    from send_metadata import message_reference, summary_request_block, voice_context_dispatch_block, voice_context_from_route
    from thread_lead_delivery import PREFIX, copy_text

    stream, message = route["stream_id"], route["input_identity"]
    count = conn.execute("SELECT count(*) FROM v2_home_route_copies WHERE stream_id=? AND message_id=?",
                         (stream, message)).fetchone()[0]
    notice = PREFIX + sha256(json.dumps([stream, message, count]).encode()).hexdigest()
    conn.execute("""INSERT INTO v2_home_route_copies
        (notice_id,stream_id,message_id,thread_id,lead_stream_id,lead_generation,duty,sent_at) VALUES (?,?,?,?,?,?,?,?)""",
        (notice, stream, message, thread_id, lead["stream_id"], lead["generation"], int(holds), now))
    thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, thread_id)).fetchone()
    block = summary_request_block(route["body"], message_reference(stream, message), rule(conn, stream)) if holds else ""
    mark = saved(conn, stream, message)
    post_key = None
    if (not holds and mark and mark["outcome"] == "new_discussion" and mark["mode"] == "on"
            and tags.setting(conn, tags.LEAD_PUBLISH_MODE) != "off"):
        post_key = ISSUE_POST + notice
    text = copy_text(route, thread, "lead" if holds else "assistant", block, marked=True, post_key=post_key)
    if acknowledged:
        text += "\nAn earlier lead already acknowledged this message. Send only the final."
    # Ordinary multi-thread copies have the same text-only scope as a single ordinary copy.
    if mark:
        text += voice_context_dispatch_block(voice_context_from_route(dict(route)))
    subscriptions.notify(conn, notice, ("operator_message", stream, message), (lead["stream_id"], lead["generation"]),
                         text, kind="thread_delivery", event=("operator_message", ""), path="thread_lead",
                         attachments=json.loads(route["attachments_json"] or "[]") if mark else [])
    return notice


def place_files(conn, *, row, owner, paths, release=False):
    """Freeze the staged paths in the copy, so every retry and proof uses the same text."""
    from store_routing import _outbound_notice_digest

    body, metadata = f"{row['body']}\nFiles: {', '.join(paths)}", json.loads(row["metadata"])
    del metadata["attachments"]
    metadata = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
    digest = _outbound_notice_digest(row["kind"], row["dedupe_key"], row["recipient_stream_id"], row["tell_id"], body,
                                     metadata, row["source_stream_id"] or "", row["episode_id"] or "")
    with conn:
        # The periodic worker freezes and releases in one transaction. Staging
        # alone spends no delivery attempt, even if the daemon now restarts.
        ready = (", attempts=max(0,attempts-1), lease_owner=NULL, lease_until=NULL, next_attempt_at=0"
                 if release else "")
        placed = conn.execute(f"""UPDATE v2_outbound_notices SET body=?,metadata=?,payload_digest=?{ready}
            WHERE notice_id=? AND lease_owner=? AND delivered_at IS NULL AND terminal_at IS NULL RETURNING *""",
            (body, metadata, digest, row["notice_id"], owner)).fetchone()
    if placed is None:
        raise RuntimeError("outbound notice claim lost")
    return dict(placed)


_HANDOVERS = """FROM v2_thread_lead_deliveries d JOIN v2_home_route_marks m USING(stream_id,message_id)
    WHERE m.admitted_at IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM v2_thread_lead_returns b WHERE b.stream_id=d.stream_id AND b.message_id=d.message_id)"""


def handed_over(conn, parameter):
    """Selects the messages a thread's lead holds or answered. They keep the Home tag, so no tag finds them."""
    return _installed(conn) and f"""SELECT 'operator_message' AS subject_kind,d.stream_id AS subject_stream,
            d.message_id AS subject_id {_HANDOVERS} AND d.thread_id IN ({parameter})"""


def handover_thread(conn, subject):
    """Reverse lookup for a status source. This does not grant access to the thread."""
    if subject[0] == "operator_message" and _installed(conn):
        row = conn.execute(f"SELECT d.thread_id {_HANDOVERS} AND d.stream_id=? AND d.message_id=?",
                           subject[1:]).fetchone()
        if row:
            return row[0]


# Reads what `exchanges` found, in the shape of `handed_over`.
EXCHANGES = """SELECT json_extract(value,'$[0]') AS subject_kind,json_extract(value,'$[1]') AS subject_stream,
            json_extract(value,'$[2]') AS subject_id FROM json_each(?)"""


def _linked_question(threads):
    """A link cannot override a different holder or a withdrawal of this thread."""
    return f"""linked.message_id NOT GLOB 'publication:*'
              AND NOT EXISTS (SELECT 1 FROM v2_thread_lead_deliveries d WHERE d.stream_id=linked.stream_id
                  AND d.message_id=linked.message_id AND d.thread_id NOT IN ({threads}) AND {duty.HELD})
              AND NOT EXISTS (SELECT 1 FROM v2_thread_lead_returns b WHERE b.stream_id=linked.stream_id
                  AND b.message_id=linked.message_id AND b.reason='wrong_mark'
                  AND json_array(b.thread_id)=linked.thread_ids_json)"""


def answer_sources(conn, stream, message, sequence):
    """Read the exact parent links for one answer, never the whole conversation."""
    return conn.execute(f"""SELECT p.reply_to_message_id,linked.event_id
        FROM {tags.PUBLICATION_TABLE} p
        LEFT JOIN v2_assistant_thread_links linked ON linked.stream_id=:stream
            AND p.stream_id=linked.stream_id AND p.reply_to_message_id=linked.message_id
            AND {_linked_question("SELECT value FROM json_each(linked.thread_ids_json)")}
        WHERE p.event_id=:sequence AND (p.merged_into_event_id IS NOT NULL OR {thread_home.HOME_PUBLICATION})
          AND NOT EXISTS (
            SELECT 1 FROM v2_assistant_thread_links WHERE stream_id=:stream AND message_id=:message)""",
        dict(stream=stream, message=message, sequence=sequence)).fetchall()


def exchanges(conn, sources):
    """The Home messages on a thread's page for the operator and the desk, with the desk's answers.

    Beside what `handed_over` selects, a message belongs to the one thread its saved link names. The link follows
    a correction, the thread of a duty does not. An answer without a label of its own must not show words
    about another subject, so each message it answers has to belong."""
    threads = "SELECT value FROM json_each(:sources)"
    # CROSS JOIN and the materialized sets fix the order: from the thread's few messages to their answers, by index.
    return [tuple(row) for row in conn.execute(f"""WITH linked AS MATERIALIZED (
            SELECT l.stream_id,l.message_id,l.thread_ids_json FROM v2_assistant_thread_links l
            WHERE l.thread_ids_json IN (SELECT json_array(value) FROM json_each(:sources))
              AND NOT EXISTS (SELECT 1 FROM v2_home_route_marks m WHERE m.stream_id=l.stream_id
                              AND m.message_id=l.message_id AND m.handover_json IS NOT NULL)
        ), question AS MATERIALIZED (
            SELECT subject_stream AS stream_id,subject_id AS message_id FROM ({handed_over(conn, threads)})
            UNION
            SELECT stream_id,message_id FROM linked WHERE {_linked_question(threads)})
        SELECT 'operator_message',stream_id,message_id FROM question
        UNION
        SELECT 'publication',stream_id,substr(message_id,length('publication:')+1) FROM linked
            WHERE message_id GLOB 'publication:*'
        UNION
        SELECT 'publication',p.stream_id,p.publication_key FROM question
            CROSS JOIN {tags.PUBLICATION_TABLE} r ON r.stream_id=question.stream_id
                AND r.reply_to_message_id=question.message_id
            CROSS JOIN {tags.PUBLICATION_TABLE} p ON p.event_id=r.event_id AND p.merged_into_event_id IS NULL
            WHERE {thread_home.HOME_PUBLICATION}
              AND NOT EXISTS (SELECT 1 FROM v2_assistant_thread_links l WHERE l.stream_id=p.stream_id
                  AND l.message_id='publication:'||p.publication_key)
              AND NOT EXISTS (SELECT 1 FROM {tags.PUBLICATION_TABLE} a WHERE a.event_id=p.event_id
                  AND a.reply_to_message_id IS NOT NULL
                  AND (a.stream_id,a.reply_to_message_id) NOT IN (SELECT stream_id,message_id FROM question))""",
        {"sources": sources})]


def copy_of(conn, notice_id):
    return _installed(conn) and conn.execute(
        "SELECT * FROM v2_home_route_copies WHERE notice_id=?", (notice_id,)).fetchone()


def _withdraw_unsent(conn, notice_id, reason):
    return conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?,lease_owner=NULL,lease_until=NULL
        WHERE notice_id=? AND delivered_at IS NULL AND terminal_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=v2_outbound_notices.tell_id)""",
        (tags.timestamp(), reason, notice_id)).rowcount == 1


def withdraw_issue_posts(conn, stream, message):
    """Revoke the order even if a lead already received it. A later edit cannot resurrect the old key."""
    if not conn.execute("""UPDATE v2_home_route_marks SET outcome='discussion_withdrawn'
            WHERE stream_id=? AND message_id=? AND outcome='new_discussion'""", (stream, message)).rowcount:
        return
    for notice, in conn.execute("""SELECT notice_id FROM v2_home_route_copies
            WHERE stream_id=? AND message_id=? AND duty=0""", (stream, message)):
        _withdraw_unsent(conn, notice, "discussion_withdrawn")


def issue_answered(conn, stream, message, thread_id):
    """The unique thread and notice key follows a post across Home, the thread ledger and native Chat."""
    return conn.execute("""SELECT 1 FROM v2_home_route_copies c JOIN v2_assistant_composite_publications p
        ON p.publication_key=? || c.notice_id AND p.publish_kind='prose'
        WHERE c.stream_id=? AND c.message_id=? AND c.thread_id=? AND c.duty=0""",
        (f"thread-post:{thread_id}:{ISSUE_POST}", stream, message, thread_id)).fetchone() is not None


def has_issue_post(conn, stream, message, thread_id):
    """Only a live order for the current lead counts. An information copy alone does not."""
    lead, _ = _eligible(conn, stream, thread_id)
    if not lead or tags.setting(conn, tags.LEAD_PUBLISH_MODE) == "off":
        return False
    return conn.execute("""SELECT 1 FROM v2_home_route_copies c JOIN v2_outbound_notices n USING(notice_id)
        WHERE c.stream_id=? AND c.message_id=? AND c.thread_id=? AND c.duty=0
        AND c.lead_stream_id=? AND c.lead_generation=? AND n.recipient_stream_id=c.lead_stream_id
        AND n.terminal_at IS NULL AND instr(n.body, ? || c.notice_id)>0""",
        (stream, message, thread_id, lead["stream_id"], lead["generation"], ISSUE_POST)).fetchone() is not None


def require_issue_post(conn, stream, thread_id, key, lead):
    """Fence a printed issue post against the corrected decision in the publication transaction."""
    if not key.startswith(ISSUE_POST):
        return
    row = copy_of(conn, key.removeprefix(ISSUE_POST))
    if (not row or row["duty"] or (row["stream_id"], row["thread_id"]) != (stream, thread_id)
            or (row["lead_stream_id"], row["lead_generation"]) != (lead["stream_id"], lead["generation"])):
        raise ValueError("thread_reply_superseded")
    message = row["message_id"]
    mark = saved(conn, stream, message)
    if (not mark or mark["outcome"] != "new_discussion" or mark["mode"] != "on"
            or thread_id not in ids_of(conn, stream, message)
            or not conn.execute("""SELECT 1 FROM v2_home_discussions
                WHERE stream_id=? AND input_id=? AND stopped IS NULL""", (stream, message)).fetchone()):
        raise ValueError("thread_reply_superseded")


def _move(conn, route, current, thread_id, lead, *, tell_previous=True):
    stream, message = route["stream_id"], route["input_identity"]
    old = current["notice_id"]
    if not _withdraw_unsent(conn, old, "duty_moved") and tell_previous:
        subscriptions.notify(conn, WITHDRAWN + old, ("operator_message", stream, message),
                             (current["lead_stream_id"], current["lead_generation"]),
                             f"Message {message} belongs to another thread. You no longer answer it.",
                             kind="thread_delivery", event=("operator_message", "withdrawn"))
    notice = _copy(conn, route, thread_id, lead, tags.timestamp(), holds=True,
                   acknowledged=_acknowledged(conn, stream, message))
    conn.execute("""UPDATE v2_thread_lead_deliveries SET thread_id=?,lead_stream_id=?,lead_generation=?,notice_id=?
        WHERE stream_id=? AND message_id=?""",
        (thread_id, lead["stream_id"], lead["generation"], notice, stream, message))


def follow_copy(conn, copy, lead):
    """An unsent copy for information goes to a lead's next seat as a new copy, with its files staged there."""
    conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='lead_moved',lease_owner=NULL,lease_until=NULL
        WHERE notice_id=? AND delivered_at IS NULL AND terminal_at IS NULL""", (tags.timestamp(), copy["notice_id"]))
    if not copy["duty"] and (route := _route(conn, copy["stream_id"], copy["message_id"])):
        _copy(conn, route, copy["thread_id"], lead, tags.timestamp(), holds=False)


def follow_lead(conn, thread_id, stream_id, generation):
    """Transfer a duty when the lead can take it, after the ownership notice on replacement."""
    if thread_replace.awaiting_takeover(conn, thread_id, stream_id, generation):
        return
    owner = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (thread_id,)).fetchone()
    for current in open_duties(conn, owner[0]) if owner else ():
        if (current["thread_id"] == thread_id
                and (current["lead_stream_id"], current["lead_generation"]) != (stream_id, generation)):
            route = _route(conn, owner[0], current["message_id"])
            if route:
                _move(conn, route, current, thread_id, {"stream_id": stream_id, "generation": generation},
                      tell_previous=False)


# --- the end of a duty ------------------------------------------------------

def _acknowledged(conn, stream, message):
    from store_routing import _member_answered_conn
    return _member_answered_conn(conn, stream, message)


def settle(conn, stream, message):
    """A closed duty needs neither its undelivered copy nor its case's wake."""
    row = conn.execute("""SELECT d.notice_id,c.notice_id FROM v2_thread_lead_deliveries d
        LEFT JOIN v2_home_route_cases c USING(stream_id,message_id) WHERE d.stream_id=? AND d.message_id=?""",
        (stream, message)).fetchone()
    for notice in filter(None, row or ()):
        _withdraw_unsent(conn, notice, "duty_closed")


def follow_desk(conn, ledger, route):
    """The route of a returning message at the bound desk seat, or None while that seat is not live.

    A lead can hold a message for longer than the desk keeps its seat."""
    from store_host_transfer import successor
    from store_routing import _original_owner

    owner, binding = successor(conn, *_original_owner(route)), ledger.composite.owed.binding(conn)
    desk = binding["stream_id"], binding["generation"]
    if not leads.seat_active(conn, *desk):
        return None
    if desk == owner:
        return route
    conn.execute(f"""UPDATE {tags.ROUTE_TABLE} SET route_target=?,route_target_generation=?,
        route_json=json_remove(route_json,'$.carry') WHERE route_id=?""", (*desk, route["route_id"]))
    return conn.execute(f"SELECT * FROM {tags.ROUTE_TABLE} WHERE route_id=?", (route["route_id"],)).fetchone()


def give_back(conn, ledger, stream, message, reason, *, note=None):
    """Only for a duty a mark admitted. Any other one keeps its own return."""
    if open_duty(conn, stream, message) is None:
        raise ValueError("thread_duty_not_open")
    if note is not None:
        conn.execute("UPDATE v2_home_route_marks SET return_note=? WHERE stream_id=? AND message_id=?",
                     (note, stream, message))
    if not duty.give_back(conn, ledger, stream, message, reason, note=note):
        raise ValueError("thread_desk_unavailable")


def hand_back(conn, ledger, writer, message, reason):
    """The current lead returns the message with its own words."""
    if not isinstance(message, str) or not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValueError("thread_reply_invalid: reason")
    stream = ledger.composite_stream
    current = open_duty(conn, stream, message)
    if current is None:
        raise ValueError("thread_duty_not_open")
    if not leads.lead_may_read(conn, writer["stream_id"], writer["generation"], current["thread_id"]):
        raise ValueError("thread_lead_unverified")
    thread_replace.guard_input(conn, current["thread_id"], stream, message)
    give_back(conn, ledger, stream, message, "handed_back", note=reason.strip())
    return {"message_id": message, "state": "returned", "text": f"{message} returned to {duty.assistant_title()}."}


def take_back(conn, ledger, args, actor, generation):
    from store_routing import require_about_desk

    message, reason = args.get("message_id"), args.get("reason")
    if not isinstance(message, str) or not message or reason not in TAKE_BACK_REASONS:
        raise ValueError("thread_take_back_invalid")
    require_about_desk(conn, ledger, actor, generation)
    import home_handover
    if "thread_id" in args:
        import home_results
        identity = args["thread_id"]
        home_results.take_back(conn, ledger, message, identity, reason)
        return {"message_id": message, "thread_id": identity, "state": "returned", "reason": reason,
                "text": f"The result for {message} in thread {identity} is yours again ({reason})."}
    if not home_handover.withdraw(conn, ledger, message, reason):
        give_back(conn, ledger, ledger.composite_stream, message, reason)
    return {"message_id": message, "state": "returned", "reason": reason, "text": f"{message} is yours again ({reason})."}


def set_mode(conn, ledger, args, role, actor):
    """Observe and on name the operator's ruling message. A mode returns the open duties it would not admit."""
    if role not in {"desk", "operator"}:
        raise ValueError("thread_ledger_unauthorized")
    value, reference = tags.setting_value(tags.HOME_ROUTE, args.get("value")), args.get("ruling_message_id")
    if value != "off":
        from thread_organization import _operator_reference
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError("thread_home_route_ruling_required")
        if not _operator_reference(conn, ledger, reference, actor):
            raise ValueError("thread_home_route_ruling_unverified")
        conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (RULING, json.dumps(
            {"value": value, "ruling_message_id": reference, "set_by": actor, "set_at": tags.timestamp()})))
    if value != "on":
        import home_handover
        for key in home_handover.outstanding(conn, ledger.composite_stream):
            home_handover.withdraw(conn, ledger, key, "route_off")
    for current in open_duties(conn, ledger.composite_stream):
        if not admits(value, current["set_by"]):
            # The periodic check returns what no desk could take now.
            duty.give_back(conn, ledger, ledger.composite_stream, current["message_id"], "route_off")


def direct_replies(conn, ledger):
    """Offer the Home transport independently of who can answer."""
    return bool(ledger.composite_stream and tags.setting(conn, tags.PROTECTED_HOME) == "on")


async def show_direct_replies(ledger, shown=None):
    """Keep the Home reply flag in sync with the admission settings."""
    if shown is None:
        shown = await ledger.store.read_feature(lambda conn: direct_replies(conn, ledger))
    if shown != ledger.home_direct_reply:
        ledger.home_direct_reply = shown
        if ledger.composite is not None and ledger.composite.sessions is not None:
            await ledger.composite.sessions.emit_inventory(immediate=True)


# --- cases ------------------------------------------------------------------

def landing(conn, notice_id):
    """When the holder's provider took the copy, and its input event, which is earlier than the settled receipt."""
    row = conn.execute("""SELECT n.delivered_at,json_extract(t.reply,'$.delivery.proof_event_id') AS event
        FROM v2_outbound_notices n LEFT JOIN v2_tell_deliveries t ON t.tell_id=n.tell_id AND json_valid(t.reply)
        WHERE n.notice_id=?""", (notice_id,)).fetchone()
    if not row or not row["delivered_at"]:
        return None, None
    at = tags.instant(row["delivered_at"]).timestamp()
    event = tags.bound_event(conn, row["event"]) if type(row["event"]) is int else None
    try:
        at = min(at, tags.instant(event["event_ts"]).timestamp()) if event else at
    except (TypeError, ValueError):
        pass
    return at, event


def _joined(conn, event):
    """Whether this input reached a turn that was already running."""
    if (json.loads(event["event_json"]).get("raw") or {}).get("subtype") == "queued-command":
        return True
    before = conn.execute(f"""SELECT event_json FROM session_event_tail WHERE stream_id=? AND session_created_at=?
        AND event_id<? AND coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0 AND {TURN_EVENTS}
        ORDER BY event_id DESC LIMIT 1""", (event["stream_id"], event["session_created_at"], event["event_id"])).fetchone()
    before = json.loads(before[0]) if before else {}
    return before.get("kind") in {"USER", "TELL", "ASSIST_TEXT", "TOOL_USE", "TOOL_RESULT"} and not tags.is_turn_final(before)


def _own_turn(conn, ledger, current, started):
    """Whether this turn of the holder began with the current copy or after it."""
    at, event = landing(conn, current["notice_id"])
    if at is None or started is None:
        return False
    generation, turns = ledger.duty_holders.get(current["lead_stream_id"], (None, ()))
    turns = turns if generation == current["lead_generation"] else ()
    near = [start for start in (*(turn[0] for turn in turns), started) if abs(start - at) <= START_SLACK_S]
    if not event or not _joined(conn, event):
        # A post-landing start counts even if another follows immediately.
        # Only use rounding slack for an early reading with no better start.
        return started >= at or started >= max(near, default=at)
    if not any(start <= at and (end is None or end > at) for start, end in turns):
        at = min((start for start in near if start > at), default=at)  # The turn it joined, seen a moment late.
    return started > at


def _working(conn, ledger, current):
    started = turn_reader(ledger.composite)(current["lead_stream_id"], current["lead_generation"])
    return _own_turn(conn, ledger, current, started)


def _causes(conn, ledger, current, now):
    stream, message = current["stream_id"], current["message_id"]
    sent = conn.execute("SELECT sent_at FROM v2_home_route_copies WHERE notice_id=?", (current["notice_id"],)).fetchone()
    at, _ = landing(conn, current["notice_id"])
    if at is None:
        if now - tags.instant(sent[0]).timestamp() >= WAIT_S:
            yield "not_landed"
    elif (now - at >= WAIT_S and not _acknowledged(conn, stream, message)
            and not _working(conn, ledger, current)):
        yield "idle"
    if now - tags.instant(current["admitted_at"]).timestamp() >= LIMIT_S:
        yield "limit"


def _saved_case(conn, current):
    """The duty's case and its causes so far."""
    row = conn.execute("SELECT * FROM v2_home_route_cases WHERE stream_id=? AND message_id=?",
                       (current["stream_id"], current["message_id"])).fetchone()
    return row, json.loads(row["causes_json"]) if row else []


def _case(conn, composite, current, new, now):
    """Record these causes for the current copy. The case wakes the desk once, for its first cause.

    Without a live desk the wake waits for one."""
    key = current["stream_id"], current["message_id"]
    row, causes = _saved_case(conn, current)
    known = {(item["cause"], item["copy"]) for item in causes}
    causes += [{"cause": cause, "copy": current["notice_id"], "at": duty.timestamp(now)}
               for cause in new if (cause, current["notice_id"]) not in known]
    if not causes:
        return
    notice = row and row["notice_id"]
    desk = None if notice else _case_desk(conn, composite)
    if desk:
        notice = CASE + sha256(json.dumps(key).encode()).hexdigest()
    conn.execute("""INSERT INTO v2_home_route_cases VALUES (?,?,?,?,?)
        ON CONFLICT(stream_id,message_id) DO UPDATE SET causes_json=excluded.causes_json,notice_id=excluded.notice_id""",
        (*key, causes[0]["at"], json.dumps(causes), notice))
    if desk:
        subscriptions.notify(conn, notice, ("operator_message", *key), desk, _case_text(current, causes[0]["cause"]),
                             kind="thread_delivery", event=("notice", "home_route_case"), path="home_route")


def _case_desk(conn, composite):
    from thread_subscription import _desk_recipient
    return _desk_recipient(conn, composite)


def _case_text(current, cause):
    why = {"not_landed": "has not received it", "idle": "is not working on it",
           "stopped": "stopped without answering it", "limit": "has not answered it in 30 minutes"}[cause]
    message = current["message_id"]
    return (f"Operator message {message} waits. The lead {current['lead_stream_id']} of thread "
            f"{current['thread_id']} {why} ({cause}).\n"
            "Nudge the lead, replace it, or take the message back. This is the only wake for this message.\n"
            f"agent-orch thread-ledger thread take-back {message} --reason lead_unreachable")


def open_cases(conn, stream):
    """Open while the duty is open, so closing a duty closes its case."""
    result = []
    for current in open_duties(conn, stream):
        row = conn.execute("SELECT * FROM v2_home_route_cases WHERE stream_id=? AND message_id=?",
                           (stream, current["message_id"])).fetchone()
        if row:
            result.append({"message_id": current["message_id"], "thread_id": current["thread_id"],
                           "lead": current["lead_stream_id"], "opened_at": row["opened_at"],
                           "causes": [item["cause"] for item in json.loads(row["causes_json"])]})
    return result


def turn_reader(composite):
    observer = getattr(composite, "turn_observer", None)

    def started(stream, generation):
        value = observer.current_turn_started_ms(stream, generation) if observer else None
        return None if value is None else value / 1000
    return started


def _write_checks(conn, ledger, now):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for current in open_duties(conn, ledger.composite_stream):
            _case(conn, ledger.composite, current, list(_causes(conn, ledger, current, now)), now)


async def tick(ledger):
    stream, composite, now = ledger.composite_stream, ledger.composite, time.time()
    for holder in list(ledger.duty_holders):
        if holder in ledger.duty_holders:
            await holder_turn(ledger, holder)

    def due(conn):
        for current in open_duties(conn, stream):
            row, causes = _saved_case(conn, current)
            known = {(item["cause"], item["copy"]) for item in causes}
            if (row and not row["notice_id"] and _case_desk(conn, composite)
                    or any((cause, current["notice_id"]) not in known for cause in _causes(conn, ledger, current, now))):
                return True
        return False

    needs_write, shown = await ledger.store.read_feature(lambda conn: (due(conn), direct_replies(conn, ledger)))
    if needs_write:
        await ledger.write(lambda conn: _write_checks(conn, ledger, now))
    await show_direct_replies(ledger, shown)
    await publish_states(ledger)


async def turn_ended(ledger, stream, generation, started, ended):
    """A holder's turn that began with its copy or after it has ended with the duty still open."""
    def stopped(conn):
        return [current for current in open_duties(conn, ledger.composite_stream)
                if (current["lead_stream_id"], current["lead_generation"]) == (stream, generation)
                and _own_turn(conn, ledger, current, started) and landing(conn, current["notice_id"])[0] <= ended]

    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for current in stopped(conn):
                _case(conn, ledger.composite, current, ["stopped"], time.time())

    if not ledger.available or not ledger.composite_stream:
        return
    try:
        if await ledger.store.read_feature(lambda conn: bool(stopped(conn))):
            await ledger.write(write)
            await publish_states(ledger)
    except Exception:
        log.warning("subsystem=thread_home_route action=turn_end_failed stream=%s", stream, exc_info=True)


async def holder_turn(ledger, stream):
    """Follow a holder's turn in the presence tracker, the one source for its start and its end.

    A later start without an idle moment also ends the turn before it."""
    generation, turns = ledger.duty_holders[stream]
    started = turn_reader(ledger.composite)(stream, generation)
    running = turns[-1] if turns and turns[-1][1] is None else None
    if started == (running and running[0]):
        return False
    if running and started is not None and started < running[0]:
        running[0] = started  # A better reading of the same turn.
        return True
    # Recorded before anything waits, so no later turn or copy can take this end.
    if running:
        running[1] = max(time.time(), running[0]) if started is None else started
    if started is not None:
        turns.append([started, None])
    # The tracker also goes idle when nobody could read the pane for long. Its row then still says working.
    unread = started is None and ((ledger.composite.sessions and ledger.composite.sessions.get(stream)) or {}).get("working")
    if running and not unread:
        await turn_ended(ledger, stream, generation, *running)
    return True


# --- what the operator and the desk see -------------------------------------

def _states(conn, ledger, stream):
    """Changed states only: (message, thread, state or None once returned)."""
    from store_routing import _member_finalized_conn

    if not _installed(conn):
        return []
    changed = []
    for row in conn.execute("""SELECT m.message_id,m.state,d.* FROM v2_home_route_marks m
            JOIN v2_thread_lead_deliveries d USING(stream_id,message_id)
            WHERE m.stream_id=? AND m.state IS NOT NULL AND m.state<>'answered'""", (stream,)).fetchall():
        message = row["message_id"]
        if duty.returned(conn, stream, message):
            state = None
        elif _member_finalized_conn(conn, stream, message):
            state = "answered"
        elif _working(conn, ledger, row):
            state = "working"
        else:
            state = "acknowledged" if _acknowledged(conn, stream, message) else "waiting"
        if state != row["state"]:
            changed.append((message, row["thread_id"], state))
    return changed


async def publish_states(ledger, *, admitted=()):
    """Send one small frame per changed message. No client reloads its history for a state."""
    composite, stream = ledger.composite, ledger.composite_stream
    reader = turn_reader(composite)

    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for message, _, state in _states(conn, ledger, stream):
                conn.execute("""UPDATE v2_home_route_marks SET state=?,state_revision=state_revision+1
                    WHERE stream_id=? AND message_id=?""", (state, stream, message))
                sent.append(message)

    def frames(conn):
        return [state_of(conn, stream, message) for message in dict.fromkeys([*admitted, *sent])]

    def probe(conn):
        holders = {row["lead_stream_id"]: row["lead_generation"] for row in open_duties(conn, stream)}
        return holders, bool(_states(conn, ledger, stream))

    def followed(holder, generation):
        """The seat's turns since it owes an answer. Only `holder_turn` advances a known seat."""
        known = ledger.duty_holders.get(holder)
        if known and known[0] == generation:
            return known
        running = reader(holder, generation)
        return generation, [] if running is None else [[running, None]]

    sent = []
    # Presence wakes this only for these seats, and only when their turn starts or ends.
    holders, changed = await ledger.store.read_feature(probe)
    ledger.duty_holders = {holder: followed(holder, generation) for holder, generation in holders.items()}
    if changed:
        await ledger.write(write)
    if not (admitted or sent) or composite.broadcast is None:
        return
    for frame in await ledger.store.read_feature(frames):
        if frame:
            await composite.broadcast({"type": "message.duty", "stream_id": stream, **frame})


def state_of(conn, stream, message):
    row = _installed(conn) and conn.execute("""SELECT m.state,m.state_revision,d.thread_id FROM v2_home_route_marks m
        JOIN v2_thread_lead_deliveries d USING(stream_id,message_id)
        WHERE m.stream_id=? AND m.message_id=? AND m.admitted_at IS NOT NULL""", (stream, message)).fetchone()
    return row and {"message_id": message, "duty": {
        "thread_id": row["thread_id"], "state": row["state"], "revision": row["state_revision"]}}


def pending_view(conn, stream, pending_ids):
    """The desk's pending read: marks still missing, marks already set, leads' messages and open cases."""
    current = mode(conn)
    duties = open_duties(conn, stream)
    if current == "off" and not duties:
        return {}
    marks = {key: saved(conn, stream, key) for key in pending_ids}
    return {"home_route_mode": current,
            "marks_required": [key for key, row in marks.items() if current != "off" and row is None],
            "marks": {key: {"about_thread_ids": ids_of(conn, stream, key), "answer": row["answer"], "set_by": row["set_by"]}
                      for key, row in marks.items() if row},
            "delegated": duty.delegated(conn, stream, [row["message_id"] for row in duties]),
            "open_cases": open_cases(conn, stream)}


def preset(conn, stream):
    """Open duties the service admitted from a direct reply. The desk's pass lists them as delegated."""
    return [row["message_id"] for row in open_duties(conn, stream) if row["set_by"] == "service"]


def day(conn, ledger, args):
    """Every operator message in the period with its mark, answer, copies and case."""
    stream, limit = ledger.composite_stream, args.get("limit", 500)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("thread_limit_invalid")
    try:
        since = tags.timestamp(tags.instant(args["since"]))
        until = tags.timestamp(tags.instant(args["until"])) if args.get("until") else tags.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("thread_period_invalid") from exc
    rows = conn.execute(f"""SELECT * FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND created_at>=? AND created_at<?
        AND actor_stream_id LIKE 'operator:%' AND COALESCE(json_extract(route_json,'$.desk_dispatch'),0)=0
        ORDER BY created_at,rowid LIMIT ?""", (stream, since, until, limit + 1)).fetchall()
    messages = [_message(conn, ledger, route) for route in rows[:limit]]
    counts = {}
    for item in messages:
        outcome = (item["mark"] or {}).get("outcome", "unmarked")
        counts[outcome] = counts.get(outcome, 0) + 1
    ruling = conn.execute("SELECT v FROM kv WHERE k=?", (RULING,)).fetchone()
    lines = [f"{since} to {until}: {len(messages)} messages" + (" (more follow)" if len(rows) > limit else ""),
             ", ".join(f"{key} {value}" for key, value in sorted(counts.items())) or "No messages."]
    return {"home_route_mode": mode(conn), "ruling": json.loads(ruling[0]) if ruling else None,
            "since": since, "until": until, "messages": messages, "counts": counts, "truncated": len(rows) > limit,
            "text": "\n".join([*lines, *map(_line, messages)])}


def _message(conn, ledger, route):
    stream, message = route["stream_id"], route["input_identity"]
    row = saved(conn, stream, message)
    # A reply to several messages names its writer once, on the publication it was merged into.
    replies = conn.execute(f"""SELECT p.created_at,p.canonical_payload_json,p.publish_kind,
            coalesce(w.canonical_payload_json,p.canonical_payload_json) AS written
        FROM {tags.PUBLICATION_TABLE} p LEFT JOIN {tags.PUBLICATION_TABLE} w ON w.stream_id=p.stream_id
            AND w.publication_key=json_extract(p.canonical_payload_json,'$.merged_into_publication_key')
        WHERE p.stream_id=? AND p.reply_to_message_id=? ORDER BY p.created_at,p.event_id""", (stream, message)).fetchall()
    answered = None
    for reply in replies:
        payload = json.loads(reply["canonical_payload_json"])
        if payload.get("response_state") == "final" or reply["publish_kind"] == "result":
            answered = "lead" if "published_by" in json.loads(reply["written"]) else "desk"
            break
    back = duty.returned(conn, stream, message)
    case = _installed(conn) and conn.execute(
        "SELECT * FROM v2_home_route_cases WHERE stream_id=? AND message_id=?", (stream, message)).fetchone()
    copies = [_copy_view(conn, copy) for copy in conn.execute(
        "SELECT * FROM v2_home_route_copies WHERE stream_id=? AND message_id=? ORDER BY sequence", (stream, message))]
    first = (tags.instant(replies[0]["created_at"]) - tags.instant(route["created_at"])).total_seconds() if replies else None
    return {"message_id": message, "sent_at": route["created_at"],
            "mark": row and {"about_thread_ids": ids_of(conn, stream, message), "answer": row["answer"],
                             "answer_reason": row["answer_reason"], "set_by": row["set_by"], "mode": row["mode"],
                             "outcome": row["outcome"], "handed_over": bool(row["admitted_at"])},
            "answered_by": answered, "first_reply_s": first,
            "returned": back and {"reason": back["reason"], "at": back["returned_at"], "note": row and row["return_note"]},
            "copies": copies,
            "case": case and {"opened_at": case["opened_at"], "open": open_duty(conn, stream, message) is not None,
                              "causes": json.loads(case["causes_json"])}}


def _copy_view(conn, copy):
    notice = conn.execute("SELECT delivered_at,terminal_reason FROM v2_outbound_notices WHERE notice_id=?",
                          (copy["notice_id"],)).fetchone()
    return {"thread_id": copy["thread_id"], "holder": copy["lead_stream_id"], "host": copy["lead_stream_id"].split(":")[0],
            "duty": bool(copy["duty"]), "sent_at": copy["sent_at"], "landed_at": notice and notice["delivered_at"],
            "ended": notice and notice["terminal_reason"]}


def _line(item):
    mark = item["mark"]
    parts = [item["sent_at"], item["message_id"],
             "unmarked" if not mark else f"{','.join(mark['about_thread_ids']) or 'no thread'} by {mark['set_by']}",
             "" if not mark else ("handed over" if mark["handed_over"] else "would go to the lead"
                                  if mark["outcome"] == "lead" and mark["mode"] == "observe" else f"desk ({mark['outcome']})"),
             f"answered by {item['answered_by']}" if item["answered_by"] else "no final",
             f"first reply {item['first_reply_s']:.0f}s" if item["first_reply_s"] is not None else "no reply"]
    if item["returned"]:
        parts.append("returned " + item["returned"]["reason"])
    parts += [f"copy {c['holder']} " + (f"landed {c['landed_at']}" if c["landed_at"] else f"not landed ({c['ended'] or 'queued'})")
              for c in item["copies"]]
    if item["case"]:
        parts.append("case " + ",".join(c["cause"] for c in item["case"]["causes"]))
    return " | ".join(filter(None, parts))
