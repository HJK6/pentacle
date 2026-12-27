"""Start the standard operator Chat with an empty transcript and bind it to a thread."""
import asyncio
from contextlib import asynccontextmanager
import json
import hashlib
import logging

import desk_stamp
from store_assistant_binding import _seat_conn
from store_lifecycle_authority import front_desk_spec
from store_work_lanes import _validate_chat_pointer_conn
import thread_direct
import thread_leads
import thread_record
import thread_resume
import thread_registry as registry
import thread_start
import thread_tags as tags

log = logging.getLogger(__name__)
SPAWN = "thread.spawn"
DESK_CHAT = "desk-chat-"
CHOICES = {"host", "provider", "model", "effort", "catalog_version", "resolution_source"}
# The one private title follow-up for a Plus lead.
PLUS_TITLE = "thread_plus_title"


# Every Chat a thread's inputs can come from, with the receipts it may claim. A replaced lead's Chat
# keeps the ones that came before its replacement.
SERVED = """(SELECT c.*,f.position AS floor,NULL AS ceiling FROM v2_thread_chats c
        JOIN v2_thread_filing_state f ON f.subject_stream=c.stream_id AND f.subject_id=c.thread_id
        AND f.source IN ('desk_chat_started','plus_started')
    UNION ALL SELECT * FROM v2_thread_former_chats)"""


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_chats (
        thread_id TEXT PRIMARY KEY REFERENCES v2_threads(thread_id),
        spawn_key TEXT NOT NULL UNIQUE, stream_id TEXT NOT NULL, generation TEXT NOT NULL,
        UNIQUE(stream_id, generation))""")
    # Each time a lead's Chat gave way, with the receipts from that time. Its turns stay in the thread's history.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_former_chats (
        thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id), spawn_key TEXT NOT NULL,
        stream_id TEXT NOT NULL, generation TEXT NOT NULL, floor INTEGER NOT NULL, ceiling INTEGER NOT NULL,
        PRIMARY KEY(thread_id,stream_id,generation,ceiling))""")
    # A tracked Plus thread's first-message title digest. Without a row (older threads) a copy stays provisional.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_title_origins (
        thread_id TEXT PRIMARY KEY REFERENCES v2_threads(thread_id),
        stream_id TEXT NOT NULL, generation TEXT NOT NULL, digest TEXT)""")


def _digest(title):
    return hashlib.sha256(title.strip().encode()).hexdigest()


def record_origin(conn, stream, generation, title):
    """Before the provisional session title lands, so a missed follow cannot make it a choice."""
    with conn:
        conn.execute("UPDATE v2_thread_title_origins SET digest=? WHERE stream_id=? AND generation=?",
                     (_digest(title), stream, generation))


def _first_copy(conn, identity, stream, generation, title):
    """Only the exact Plus binding's recorded first-message title, or any copy of an untracked thread."""
    row = conn.execute("SELECT stream_id,generation,digest FROM v2_thread_title_origins WHERE thread_id=?",
                       (identity,)).fetchone()
    return row is None or (tuple(row) == (stream, generation, _digest(title)))


def _visible_lead(conn, parent, identity, binding):
    if not binding or binding != thread_leads.current_lead(conn, identity):
        return False
    return (visible_seat(conn, parent, binding)
            and thread_leads.lead_may_read(conn, binding["stream_id"], binding["generation"], identity))


def visible_seat(conn, parent, binding):
    """Check the Chat itself independently of current or retained assignment."""
    sid, generation = binding["stream_id"], binding["generation"]
    try:
        # Reuse Chat's visibility, generation and protected-seat checks.
        _validate_chat_pointer_conn(conn, parent, binding, None)
    except ValueError:
        return False
    return (not thread_direct.membership(conn, sid)
            and not thread_leads.handoff_in_flight(conn, sid, generation)
            and thread_leads.seat_active(conn, sid, generation))


def _plus_opening(conn, identity):
    # Plus is the operator's atomic open + initial lead, never a desk registration.
    return conn.execute("""SELECT c.*, o.sequence, o.created_at, o.actor,
        l.lead_generation AS initial_generation FROM v2_thread_chats c
        JOIN v2_thread_events o ON o.thread_id=c.thread_id AND o.operation='opened'
        JOIN v2_thread_events a ON a.thread_id=c.thread_id AND a.sequence=o.sequence+1
        JOIN v2_thread_lead_events l ON l.sequence=a.sequence
        WHERE c.thread_id=? AND c.spawn_key GLOB 'thread-chat-*' AND length(c.spawn_key)=76
          AND substr(c.spawn_key,13) NOT GLOB '*[^a-f0-9]*'
          AND o.actor GLOB 'operator:?*' AND o.actor_generation IS NULL
          AND a.operation='lead_set' AND a.actor=o.actor AND a.actor_generation IS NULL
          AND l.previous_stream_id IS NULL AND l.previous_generation IS NULL
          AND l.lead_stream_id=c.stream_id""", (identity,)).fetchone()


def _plus(conn, identity):
    row = _plus_opening(conn, identity)
    if row and thread_resume.continues(conn, identity, row["stream_id"], row["sequence"] + 1,
                                       row["initial_generation"], row["generation"]):
        return row


def _human_operator(actor) -> bool | None:
    """None means the desk map could not be read. Only True grants input."""
    if not isinstance(actor, str) or not actor.startswith("operator:") or not actor.removeprefix("operator:"):
        return False
    label, available = desk_stamp.principal_label(actor)
    return label is None if available else None


def plus_operator(conn, identity, actor) -> bool | None:
    # The opener and sender may be different credentials of the same operator.
    # Authentication and receipt ownership stay bound to the sending device.
    return _human_operator(actor) and _plus(conn, identity) is not None


def history_chat(conn, identity, stream):
    """The Chat whose filed turns a thread shows, opened by the operator or registered by the desk.

    The filer alone decides which turns belong to a registered Chat. Its intake position moves
    when a lead returns, so it says nothing about turns filed before."""
    chat = _plus(conn, identity) or conn.execute("""SELECT * FROM v2_thread_chats
        WHERE thread_id=? AND spawn_key=?""", (identity, DESK_CHAT + identity)).fetchone()
    if chat and chat["stream_id"] == stream:
        return chat
    return conn.execute("""SELECT * FROM v2_thread_former_chats
        WHERE thread_id=? AND stream_id=? ORDER BY rowid DESC LIMIT 1""", (identity, stream)).fetchone()


def session_row(conn, stream):
    """The stream's session and whether it was read from the archive. A live row always wins."""
    row = _seat_conn(conn, stream)
    if row is not None or not tags.archived_event_table(conn) or not conn.execute(
            "SELECT 1 FROM receipt_archive.sqlite_schema WHERE name='sessions'").fetchone():
        return row, False
    # Retention moves the closed session but leaves the generation index on the writer.
    return conn.execute("""SELECT s.*,g.generation AS session_generation
        FROM receipt_archive.sessions s JOIN main.v2_session_generations g USING(host,session_name)
        WHERE g.host=? AND g.session_name=?""", stream.split(":", 1)).fetchone(), True


def placeholder(title):
    from sessions import _title_is_untitled
    return _title_is_untitled(title) or str(title).startswith("New chat · ")


def plus_lead(conn, ledger, identity):
    """The exact Plus binding while it still visibly leads its open thread."""
    chat = _plus(conn, identity)
    if not chat:
        return None
    binding = dict(stream_id=chat["stream_id"], generation=chat["generation"])
    current = registry._show(conn, ledger.composite_stream, identity)
    if (current["state"] != "open" or current["merged_into"] is not None
            or not _visible_lead(conn, ledger.composite_stream, identity, binding)):
        return None
    return binding


def plus_thread(conn, ledger, stream, generation):
    row = conn.execute("SELECT thread_id FROM v2_thread_chats WHERE stream_id=? AND generation=?",
                       (stream, generation)).fetchone()
    if row and plus_lead(conn, ledger, row[0]) == dict(stream_id=stream, generation=generation):
        return row[0]


def _named(conn, identity):
    return conn.execute("""SELECT sequence,operation,title,actor,actor_generation FROM v2_thread_events
        WHERE thread_id=? AND operation IN ('opened','renamed') ORDER BY sequence DESC LIMIT 1""",
        (identity,)).fetchone()


def needs_title(conn, identity):
    """Only the opening placeholder may be replaced by a first copy."""
    row = _named(conn, identity)
    return bool(row and row["operation"] == "opened" and placeholder(row["title"]))


def _provisional(conn, identity, named):
    return bool(named and named["operation"] == "renamed" and conn.execute("""SELECT 1 FROM v2_thread_filing_state
        WHERE source='plus_provisional' AND subject_id=? AND position=?""", (identity, named["sequence"])).fetchone())


def title_missing(conn, identity):
    """For reminders: the placeholder or the daemon's provisional first-message copy is not a chosen name."""
    return needs_title(conn, identity) or _provisional(conn, identity, _named(conn, identity))


def thread_title(conn, identity):
    named = _named(conn, identity)
    return named["title"] if named else None


def follow_title(conn, ledger, stream, generation, chosen=None):
    """Copy the lead's durable title until someone chooses one. The first-message copy stays provisional.

    `chosen` is the title an explicit rename committed. It applies only while the seat still has it."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # Read the title under the write lock: a cached or earlier title can never land late.
        seat = _seat_conn(conn, stream)
        identity = plus_thread(conn, ledger, stream, generation)
        named = identity and _named(conn, identity)
        if (not named or not seat or seat["session_generation"] != generation
                or not seat["title"] or placeholder(seat["title"])):
            return None
        title = seat["title"].strip()
        explicit = chosen is not None
        if explicit and title != chosen.strip():
            return None  # A later title replaced this choice. Its own follow decides.
        upgrade = _provisional(conn, identity, named)
        if not needs_title(conn, identity) and not upgrade:
            return None
        if upgrade and title == named["title"]:
            if explicit:
                # Choosing the provisional text names the thread. The rename itself would be a no-op.
                conn.execute("""DELETE FROM v2_thread_filing_state WHERE source='plus_provisional'
                    AND subject_id=?""", (identity,))
            return None
        first = not explicit and _first_copy(conn, identity, stream, generation, title)
        # Only the daemon copy writes a rename as the lead, and only a provisional copy is marked.
        result = registry.request(conn, ledger.composite_stream, "thread.rename",
                                  {"thread_id": identity, "title": title}, stream, generation)
        if first:
            # An untracked thread may be copied provisionally again. The marker follows its latest copy.
            conn.execute("""INSERT OR REPLACE INTO v2_thread_filing_state(source,subject_stream,subject_id,position)
                VALUES ('plus_provisional',?,?,?)""", (stream, identity, _named(conn, identity)["sequence"]))
        return result


async def follow(ledger, stream, *, chosen=None):
    """After a session title, give its Plus thread that name while nobody has chosen one.

    `chosen` is the (generation, title) an explicit rename committed."""
    if chosen is not None:
        generation, title = chosen
    else:
        sessions = getattr(ledger.server, "sessions", None)
        row = sessions.get(stream) if sessions is not None else None
        generation, title = row and row.get("session_generation"), None
    if not ledger.available or not generation:
        return None
    try:
        return await ledger.write(lambda conn: follow_title(conn, ledger, stream, generation, title))
    except ValueError:
        return None
    except Exception:  # noqa: BLE001 - a title copy never fails its caller; the nudge pass repairs it
        log.warning("plus title follow failed stream=%s", stream, exc_info=True)
        return None


TITLE_STALE = "title_nudge_stale"


# Pending, delivered, or ended with a possible-input receipt: a failure before input stays eligible.
REMINDED = """(n.delivered_at IS NOT NULL OR n.terminal_at IS NULL
    OR EXISTS (SELECT 1 FROM v2_tell_deliveries d WHERE d.tell_id=n.tell_id))"""


def plus_title_reminded(conn, stream, generation):
    """A Plus title reminder for this lead generation may have reached the pane."""
    return conn.execute(f"""SELECT 1 FROM v2_outbound_notices n WHERE n.kind=? AND n.recipient_stream_id=?
        AND json_extract(n.metadata,'$.recipient_generation')=? AND {REMINDED}""",
        (PLUS_TITLE, stream, generation)).fetchone() is not None


def check_title_input(owner, conn, tell_id, delivery):
    """Pre-input fence for an ordinary title reminder, committed with its tell reservation."""
    from sessions import VerbError

    notice = conn.execute("SELECT lease_owner,delivered_at,terminal_at FROM v2_outbound_notices WHERE tell_id=?",
                          (tell_id,)).fetchone()
    if (not notice or notice["lease_owner"] != owner or notice["delivered_at"] or notice["terminal_at"]
            or plus_title_reminded(conn, delivery["to_stream_id"], delivery["notification_answer_generation"])):
        raise VerbError(TITLE_STALE, TITLE_STALE, phase="not_started")


def check_prompt_input(ledger, owner, conn, tell_id, delivery):
    """Pre-input fence for the Plus title prompt: still this lead and still no chosen name."""
    from sessions import VerbError
    import thread_organization as organization

    notice = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (tell_id,)).fetchone()
    if notice is not None and notice["kind"] == organization.LANE_NOTICE:
        return organization.check_lane_input(ledger, owner, conn, tell_id, delivery)
    meta = json.loads(notice["metadata"]) if notice else {}
    lead = dict(stream_id=delivery["to_stream_id"], generation=delivery["notification_answer_generation"])
    identity = meta.get("thread_id")
    if (not notice or notice["lease_owner"] != owner or notice["delivered_at"] or notice["terminal_at"]
            or (notice["recipient_stream_id"], meta.get("recipient_generation")) != tuple(lead.values())
            or plus_lead(conn, ledger, identity) != lead or not title_missing(conn, identity)):
        raise VerbError(organization.PROMPT_STALE, organization.PROMPT_STALE, phase="not_started")


def filing_hint(conn, ledger, stream, generation):
    """The thread and filing sequence a current Plus lead needs to file its own unfiled thread."""
    import thread_organization as organization

    identity = plus_thread(conn, ledger, stream, generation)
    if not identity or organization._lane_lead(conn, ledger, identity, "plus") != dict(
            stream_id=stream, generation=generation):
        return None
    return {"thread_id": identity, "filing_sequence": organization.filing(conn, identity)["sequence"]}


def title_text(identity):
    return (f"Private daemon reminder: Pentacle thread {identity} has no chosen name yet. "
            "Set a succinct durable goal (two or three words, five at most) and the thread takes it:\n"
            'agent-orch title "<succinct durable goal>"')


def lane_text(identity):
    return (f"Private daemon reminder: Pentacle thread {identity} has no lane. List lane_choices:\n"
            f"agent-orch thread-ledger thread show {identity} --include-context --json\n"
            "If one fits, file it. Otherwise leave it unfiled. Do not guess:\n"
            f"agent-orch thread-ledger thread file {identity} --expected-filing 0 --home-lane LANE_ID")


def _closed(conn, chat):
    from store import DEATH_EVIDENCE
    old, _ = session_row(conn, chat["stream_id"])
    if (not old or old["session_generation"] != chat["generation"] or old["status"] != "closed"
            or not old["closed_at"] or old["visibility"] not in {"default", "visible"}):
        return
    history = conn.execute("""SELECT death_evidence FROM v2_session_generation_history
        WHERE host=? AND session_name=? AND generation=?""", (*chat["stream_id"].split(":", 1), chat["generation"])).fetchone()
    if (old["presumed_dead_fired_at"] == old["closed_at"] == old["dead_open_closed_at"]
            or history and history[0] in DEATH_EVIDENCE):
        return old


def closed_source(conn, identity):
    """A confirmed close ends the Chat view. Its history stays readable without a successor."""
    chat = _plus(conn, identity)
    return bool(chat and not thread_direct.membership(conn, chat["stream_id"]) and _closed(conn, chat))


def _live_lead(conn, parent, identity, binding):
    row = _seat_conn(conn, binding["stream_id"])
    return (row and row["provider"] in {"claude", "codex"} and row["pane_status"] == "pane_alive"
            and not row["offline_since_ts"] and not row["presumed_dead_at"]
            and _visible_lead(conn, parent, identity, binding))


def record_manual_change(conn, item, previous, *, sequence=None, probe=False):
    """Record the exact desk transfer once the original generation has confirmed closure."""
    tid, lead = item["thread_id"], item["lead"]
    if sequence is not None:
        lead = thread_resume.successor(conn, tid, sequence, lead)
    chat = _plus(conn, tid)
    if (not chat or previous != dict(stream_id=chat["stream_id"], generation=chat["generation"])
            or not lead or lead["stream_id"] == previous["stream_id"] or not _live_lead(conn, item["stream_id"], tid, lead)
            or not (old := _closed(conn, chat))):
        return
    assignment = thread_leads.current_assignment(conn, tid)
    if not assignment:
        return
    if probe:
        return True
    conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state
        (source,subject_stream,subject_id,position,happened_at) VALUES ('plus_change',?,?,?,?)""",
        (chat["stream_id"], tid, sequence or assignment["assignment_sequence"], old["closed_at"]))
    from thread_filing import file_interrupted
    file_interrupted(conn, chat, old)


def reconcile_manual_change(conn, parent, after, through, limit, *, probe):
    """Revisit one page of assignments, including transfers from before an upgrade.

    Only the desk writes a lead_set with an actor generation. Operator assignments
    and automatic handoffs have none. Never carry a grant from the probe to the writer.
    """
    end = conn.execute("""SELECT max(sequence) FROM (SELECT sequence FROM v2_thread_lead_events
        WHERE sequence>? AND sequence<=? ORDER BY sequence LIMIT ?)""", (after, through, limit)).fetchone()[0]
    if end is None:
        return 0, False
    resumed = thread_resume.reconcile(conn, parent, after, end, probe=probe)
    if resumed:
        return resumed, True
    row = conn.execute("""SELECT l.sequence,c.thread_id,c.stream_id,c.generation,l.lead_stream_id,l.lead_generation
        FROM v2_thread_lead_events l JOIN v2_thread_events e USING(sequence)
        JOIN v2_threads t USING(thread_id) JOIN v2_thread_chats c USING(thread_id)
        WHERE l.sequence>? AND l.sequence<=? AND t.stream_id=? AND c.spawn_key GLOB 'thread-chat-*'
          AND e.operation='lead_set' AND e.actor_generation<>''
          AND l.previous_stream_id=c.stream_id AND l.previous_generation=c.generation
          AND l.lead_stream_id<>c.stream_id
          AND NOT EXISTS (SELECT 1 FROM v2_thread_filing_state WHERE source='plus_change'
                          AND subject_stream=c.stream_id AND subject_id=c.thread_id)
        ORDER BY l.sequence LIMIT 1""", (after, end, parent)).fetchone()
    if not row:
        return end, False
    sequence, tid, sid, generation, stream, successor = row
    if thread_direct.membership(conn, sid) or thread_direct.audience(conn, tid) is not None:
        return sequence, False
    item = dict(thread_id=tid, stream_id=parent, lead=dict(stream_id=stream, generation=successor))
    return sequence, record_manual_change(conn, item, dict(stream_id=sid, generation=generation),
                                          sequence=sequence, probe=probe)


def _desk_decisions(conn, composite, changes):
    """Walk successful rebinds back from the live pair to each assignment's exact time."""
    from store_assistant_binding import RESTORE_ACTOR

    def holder(binding):
        stream, generation, revision = binding["stream_id"], binding["generation"], binding["revision"]
        if not stream or not generation or type(revision) is not int or revision < 0:
            raise ValueError("incomplete desk binding")
        return stream, generation, revision

    name = composite.config.name
    pair = holder(composite.owed.binding(conn))
    if any(b[0] < a[0] for a, b in zip(changes, changes[1:])):
        return False

    # A daemon restore has no binding_name. Only the exact episode can supply it.
    audits = conn.execute("""SELECT a.created_at,a.binding_name,a.actor_stream_id,a.actor_generation,
            a.old_binding_json,a.new_binding_json,r.stream_id AS restored_stream,
            r.generation AS old_generation,r.last_generation AS new_generation,
            r.expected_revision AS restored_revision,
            count(*) OVER (PARTITION BY CASE WHEN json_valid(a.new_binding_json)
                THEN json_extract(a.new_binding_json,'$.revision') END) AS revision_count
        FROM v2_assistant_rebind_audit a LEFT JOIN v2_assistant_restore_episode r
          ON a.binding_name IS NULL AND a.request_id='assistant-restore:' || r.episode_id
        WHERE a.outcome='ok' AND (a.binding_name=? OR (a.binding_name IS NULL AND r.name=?))
        ORDER BY a.audit_id DESC""", (name, name))
    upper = None
    for audit in audits:
        boundary = tags.instant(audit["created_at"])
        if upper is not None and boundary >= upper:
            return False
        new = holder(json.loads(audit["new_binding_json"]))
        old = holder(json.loads(audit["old_binding_json"]))
        # The oldest required revision can have a second record beyond the end of the walk.
        if audit["revision_count"] != 1 or new != pair or new[2] != old[2] + 1:
            return False
        if audit["binding_name"] is None and (
                audit["actor_stream_id"] != RESTORE_ACTOR or audit["actor_generation"] != old[1]
                or new[0] != old[0] or new[1] == old[1]
                or (audit["restored_stream"], audit["old_generation"], audit["restored_revision"]) != old
                or audit["new_generation"] != new[1]):
            return False
        # Only a strictly later event belongs to this interval. Never guess a tie.
        while changes and changes[-1][0] > boundary:
            if changes.pop()[1:] != pair[:2]:
                return False
        if not changes:
            return True
        if changes[-1][0] == boundary:
            return False
        pair, upper = old, boundary
    return pair[2] == 0 and all(change[1:] == pair[:2] for change in changes)


def _reply_successor(conn, ledger, identity, proof, chat):
    """A v2 request belongs to the thread. It never opens the successor's Chat."""
    from store_work_lanes import _binding_streams_conn, _is_composite, _protected, _session_conn

    current = thread_leads.current_assignment(conn, identity)
    if not current:
        return False
    previous = (chat["stream_id"], chat["generation"])
    decisions = []
    sequence = None
    for event in conn.execute(f"""SELECT b.sequence,b.operation,b.actor,b.actor_generation,b.created_at,
            l.previous_stream_id,l.previous_generation,l.lead_stream_id,l.lead_generation
        FROM v2_thread_events b LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
        LEFT JOIN v2_thread_lead_events l USING(sequence)
        WHERE b.thread_id=? AND b.sequence>=? AND {thread_leads.BINDING_DECISION}
        ORDER BY b.sequence""", (identity, proof["position"])):
        sequence = event["sequence"]
        target = event["lead_stream_id"], event["lead_generation"]
        if (event["operation"] != "lead_set" or not all(target)
                or (event["previous_stream_id"], event["previous_generation"]) != previous
                or target[0] in (chat["stream_id"], ledger.composite_stream)
                or thread_direct.reserved_name(target[0]) or thread_direct.membership(conn, target[0])):
            return False
        if event["actor"] == thread_resume.ACTOR:
            if (event["actor_generation"] is not None or target[0] != previous[0]
                    or target[1] == previous[1]):
                return False
        else:
            if not event["actor_generation"] or target[0] == previous[0]:
                return False
            decisions.append((tags.instant(event["created_at"]), event["actor"], event["actor_generation"]))
        previous = target

    sid, generation = previous
    if (len(decisions) < 2 or current != dict(stream_id=sid, generation=generation, assignment_sequence=sequence)
            or not _desk_decisions(conn, ledger.composite, decisions)):
        return False
    row = _session_conn(conn, sid)
    return bool(row and row["provider"] in {"codex", "claude"} and row["pane_status"] == "pane_alive"
                and row["visibility"] in {"default", "visible", "hidden"}
                and not row["offline_since_ts"] and not row["presumed_dead_at"]
                and not _is_composite(row) and not _protected(row) and not row["_fd_backend"]
                and sid not in _binding_streams_conn(conn, ledger.composite._env_binding())
                and not thread_leads.handoff_in_flight(conn, sid, generation)
                and thread_leads.seat_active(conn, sid, generation)
                and thread_leads.lead_may_read(conn, sid, generation, identity))


def manual_source(conn, parent, identity, *, history=False, reply_ledger=None):
    chat = _plus(conn, identity)
    if not chat or thread_direct.membership(conn, chat["stream_id"]):
        return False
    proof = conn.execute("""SELECT f.position,f.happened_at,l.lead_stream_id,l.lead_generation
        FROM v2_thread_filing_state f JOIN v2_thread_lead_events l ON l.sequence=f.position
        JOIN v2_thread_events e ON e.sequence=l.sequence AND e.thread_id=f.subject_id
        WHERE f.source='plus_change' AND f.subject_stream=? AND f.subject_id=?
          AND e.operation='lead_set' AND e.actor_generation IS NOT NULL
          AND l.previous_stream_id=f.subject_stream AND l.previous_generation=?""",
        (chat["stream_id"], identity, chat["generation"])).fetchone()
    if history or not proof:
        return bool(proof)
    # Retention keeps the generation index. A returned pane or reused name invalidates the grant.
    closed = conn.execute("""SELECT 1 FROM v2_session_generations g
        JOIN v2_session_generation_history h USING(host,session_name,generation)
        LEFT JOIN sessions s USING(host,session_name)
        WHERE g.host=? AND g.session_name=? AND g.generation=? AND h.closed_at IS NOT NULL
          AND (s.host IS NULL OR (s.status='closed' AND s.closed_at=? AND s.visibility IN ('default','visible')))""",
        (*chat["stream_id"].split(":", 1), chat["generation"], proof["happened_at"])).fetchone()
    original = dict(stream_id=proof["lead_stream_id"], generation=proof["lead_generation"])
    lead = thread_resume.successor(conn, identity, proof["position"], original)
    if not closed:
        return False
    if lead:
        return _live_lead(conn, parent, identity, lead)
    if reply_ledger is None:
        return False
    try:
        return _reply_successor(conn, reply_ledger, identity, proof, chat)
    except (ValueError, TypeError, KeyError, OverflowError):
        # Incomplete or malformed authority history cannot support a transfer.
        return False


def register_existing(conn, item, binding):
    """Only the desk's explicit initial filing may register an existing Chat."""
    identity = item["thread_id"]
    if not _visible_lead(conn, item["stream_id"], identity, binding):
        raise ValueError("thread_chat_unavailable")
    key = DESK_CHAT + identity
    sid, generation = binding["stream_id"], binding["generation"]
    prior = conn.execute("""SELECT thread_id,spawn_key,stream_id,generation FROM v2_thread_chats
        WHERE thread_id=? OR (stream_id=? AND generation=?)""", (identity, sid, generation)).fetchall()
    if prior:
        if len(prior) != 1 or tuple(prior[0]) != (identity, key, sid, generation):
            raise ValueError("thread_chat_unavailable")
        return
    conn.execute("INSERT INTO v2_thread_chats VALUES (?,?,?,?)", (identity, key, sid, generation))
    # Start after all prior receipts, even those the asynchronous filer has not read.
    # An exact registration retry returns above and leaves this position unchanged.
    conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,position)
        VALUES ('desk_chat_started',?,?,?) ON CONFLICT(source,subject_stream,subject_id)
        DO UPDATE SET position=excluded.position""", (sid, identity, tags.send_receipt_high_water(conn)))


def register_lead(conn, item):
    """Give the desk's lead its Chat on the thread in the step that sets the lead.

    Best effort: a hidden, private or otherwise registered lead leads without one. A former lead's
    Chat gives way at once and keeps the messages it has already received."""
    identity, lead = item["thread_id"], item["lead"]
    if (item["state"] != "open" or tags.setting(conn, tags.APPEND_V2) != "on"
            or not _visible_lead(conn, item["stream_id"], identity, lead)):
        return
    if conn.execute("SELECT 1 FROM v2_thread_chats WHERE stream_id=? AND generation=?",
                    (lead["stream_id"], lead["generation"])).fetchone():
        return
    prior = conn.execute("SELECT * FROM v2_thread_chats WHERE thread_id=?", (identity,)).fetchone()
    if prior:
        if prior["spawn_key"] != DESK_CHAT + identity:
            return
        conn.execute(f"""INSERT OR IGNORE INTO v2_thread_former_chats
            SELECT thread_id,spawn_key,stream_id,generation,floor,? FROM {SERVED} WHERE thread_id=? AND ceiling IS NULL""",
            (tags.send_receipt_high_water(conn), identity))
        conn.execute("DELETE FROM v2_thread_chats WHERE thread_id=?", (identity,))
    register_existing(conn, item, lead)


def receipt_target(conn, stream, generation, *, request_id=None):
    """A retained desk registration must never collect a former lead's new messages."""
    row = conn.execute("""SELECT c.thread_id,c.spawn_key,t.stream_id FROM v2_thread_chats c
        JOIN v2_threads t USING(thread_id) WHERE c.stream_id=? AND c.generation=?""",
        (stream, generation)).fetchone()
    if not row:
        return None
    if row["spawn_key"].startswith(DESK_CHAT):
        binding = {"stream_id": stream, "generation": generation}
        if not _visible_lead(conn, row["stream_id"], row["thread_id"], binding):
            return None
        if request_id is not None:
            start = conn.execute("""SELECT position FROM v2_thread_filing_state
                WHERE source='desk_chat_started' AND subject_stream=? AND subject_id=?""",
                (stream, row["thread_id"])).fetchone()
            # Use the first receipt, including archived claims. A later landing
            # cannot move an older input into the current assignment.
            first = tags.receipt_rows(conn, request_id, stream).fetchone()
            if not start or not first or first["receipt_rowid"] <= start[0]:
                return None
    return row["thread_id"]


def include_recent_activity(conn, items, sessions):
    """Only the operator's current native Chats can advance visible thread activity."""
    message_time = getattr(sessions, "chat_message_time", None)
    if message_time is None:
        return
    eligible = {item["thread_id"]: item for item in items
                if item["state"] == "open" and item["canonical_thread_id"] == item["thread_id"]
                and not item["merged_into"] and "last_visible_at" in item}
    if not eligible:
        return
    for identity, sid, generation in conn.execute("SELECT thread_id,stream_id,generation FROM v2_thread_chats"):
        item = eligible.get(identity)
        if item is None:
            continue
        stamp = message_time(sid, generation)
        if not stamp:
            continue
        # Compare instants rather than strings with different offsets or precision.
        try:
            when = tags.instant(stamp.strip().replace("z", "Z"))
            if item["last_visible_at"] and when <= tags.instant(item["last_visible_at"]):
                continue
        except (ValueError, OverflowError):
            continue
        if _visible_lead(conn, item["stream_id"], identity, {"stream_id": sid, "generation": generation}):
            item["last_visible_at"] = tags.timestamp(when)


def advertise(conn, item):
    """Only the registered generation can open the native Chat surface."""
    if item["state"] != "open" or item.get("merged_into") or not item["lead_qualifies"]:
        return
    lead = item["lead"]
    if receipt_target(conn, lead["stream_id"], lead["generation"]) == item["thread_id"]:
        item["chat"] = dict(lead)


def advertise_resume(conn, item):
    """Prove the whole registration chain or omit it. A valid suffix is insufficient."""
    tid, lead = item["thread_id"], item["chat"]
    if item.get("canonical_thread_id") != tid:
        return
    chat = _plus_opening(conn, tid)
    if not chat or chat["generation"] == chat["initial_generation"]:
        return
    current = thread_leads.current_assignment(conn, tid)
    if not current or any(current[k] != v for k, v in lead.items()):
        return
    sid = chat["stream_id"]
    previous = thread_resume.predecessors(conn, tid, sid, chat["sequence"] + 1, chat["initial_generation"],
                                          chat["generation"], through=current["assignment_sequence"])
    if not previous:
        return
    generations = [*previous, chat["generation"]]
    if (len(set(generations)) != len(generations) or not all(isinstance(g, str) and g.strip() for g in generations)
            or not thread_resume.same_session(conn, sid, generations)):
        return
    # reconcile() seals each former interval at exactly the next registration's floor.
    start = conn.execute("""SELECT position FROM v2_thread_filing_state
        WHERE source='plus_started' AND subject_stream=? AND subject_id=?""", (sid, tid)).fetchone()
    if not start or not isinstance(start[0], int):
        return
    intervals = {}
    for key, generation, floor, ceiling in conn.execute("""SELECT spawn_key,generation,floor,ceiling
            FROM v2_thread_former_chats WHERE thread_id=? AND stream_id=?""", (tid, sid)):
        if (key != chat["spawn_key"] or generation in intervals or not isinstance(floor, int)
                or not isinstance(ceiling, int) or not 0 <= floor <= ceiling):
            return
        intervals[generation] = (floor, ceiling)
    if len(intervals) != len(previous):
        return
    boundary = start[0]
    for generation in reversed(previous):
        if generation not in intervals or intervals[generation][1] != boundary:
            return
        boundary = intervals[generation][0]
    item["chat_resume"] = dict(lead, thread_id=tid, previous_generation=previous[-1])
    if len(previous) > 1:
        item["chat_resume"]["earlier_generations"] = previous[:-1]


async def spawn(ledger, args, auth):
    actor = thread_start._operator(ledger, auth)
    key = thread_direct._key(args.get("request_id"))
    fields = set(args) - (thread_record.ENVELOPE - {"thread_id"})
    if not CHOICES <= fields <= CHOICES | {"account"} or any(
            not isinstance(args[k], str) or not args[k].strip() for k in fields):
        raise ValueError("thread_spawn_invalid")
    if not await ledger.store.read_feature(lambda c: thread_start.available(c, ledger, auth)):
        raise ValueError("thread_spawn_unavailable")
    # A lost response reuses both the daemon's spawn receipt and the thread registration.
    token = "thread-chat-" + hashlib.sha256(f"{actor}/{key}".encode()).hexdigest()
    proof = {k: v for k, v in auth.items() if k != "current_operator"}
    session = await launch(ledger, {k: args[k] for k in fields}, proof, token)

    def bind(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not thread_start.available(conn, ledger, auth):
                raise ValueError("thread_spawn_unavailable")
            return bind_ready(conn, ledger, actor, None, token, session)

    result = await ledger.write(bind, settle_on_cancel=True)
    # A title set before binding is copied now. Later titles follow from rename.
    await follow(ledger, session["stream_id"])
    return result


async def launch(ledger, choices, proof, token):
    result = await ledger.server._on_spawn({
        **choices, "schema": "SpawnRequestV2", "spawn_profile": "desktop_manual",
        "request_id": token, "idempotency_key": token, "_auth_context": proof,
    })
    sid = result.get("stream_id")
    if result.get("type") != "spawn.ok" or not sid:
        raise ValueError("thread_spawn_unavailable")
    # A slow provider can outlive the phone RPC. Keep its key for a safe retry.
    try:
        async with asyncio.timeout(25):
            while result.get("state") in ("starting", "queued"):
                await asyncio.sleep(0.25)
                result = await ledger.server._on_await_spawn({"spawn_request_id": token, "_auth_context": proof})
    except TimeoutError as exc:
        raise ValueError("thread_spawn_pending") from exc
    session = result.get("session") or {}
    generation = session.get("session_generation")
    if (result.get("state", session.get("bootstrap_state")) != "ready" or not generation
            or session.get("status", "open") != "open"
            or result.get("stream_id") != sid or session.get("stream_id") != sid):
        raise ValueError(result.get("error_code") or "thread_spawn_unavailable")
    return session

def bind_ready(conn, ledger, actor, actor_generation, token, session, *, title=None):
    sid, generation = session["stream_id"], session["session_generation"]
    if not thread_leads.seat_active(conn, sid, generation):
        raise ValueError("thread_spawn_unavailable")
    parent = ledger.composite_stream
    prior = conn.execute("SELECT * FROM v2_thread_chats WHERE spawn_key=?", (token,)).fetchone()
    if prior:
        if (prior["stream_id"], prior["generation"]) != (sid, generation):
            raise ValueError("thread_spawn_conflict")
        identity = prior["thread_id"]
        item = registry.request(conn, parent, "thread.show", {"thread_id": identity}, actor, actor_generation)
        if item["state"] != "open" or item.get("merged_into"):
            raise ValueError("thread_spawn_unavailable")
    else:
        if not title:
            title = session.get("display_name") or session.get("title")
            if not title or placeholder(title) or session.get("title_source") == "placeholder":
                title = f"New chat · {session['host']}"
        opened = registry.request(conn, parent, "thread.open", {"title": title}, actor, actor_generation)
        identity = opened["thread_id"]
        registry.request(conn, parent, "thread.lead.set", {"thread_id": identity, "stream": sid},
                         actor, actor_generation, front_desk=front_desk_spec(ledger.composite))
        if actor_generation is not None:
            register_existing(conn, {"thread_id": identity, "stream_id": parent}, dict(stream_id=sid, generation=generation))
        else:
            conn.execute("INSERT INTO v2_thread_chats VALUES (?,?,?,?)", (identity, token, sid, generation))
            conn.execute("INSERT INTO v2_thread_title_origins(thread_id,stream_id,generation) VALUES (?,?,?)",
                         (identity, sid, generation))
            conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,position)
                VALUES ('plus_started',?,?,?)""", (sid, identity, tags.send_receipt_high_water(conn)))
    if not thread_leads.lead_may_read(conn, sid, generation, identity):
        raise ValueError("thread_spawn_unavailable")
    return {"thread_id": identity, "chat": {"stream_id": sid, "generation": generation}}


def send_binding(conn, stream, generation=None, *, actor=None):
    """None means unregistered. A retained, stale registration never grants an ordinary send."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_thread_chats'").fetchone():
        return None
    rows = conn.execute("""SELECT c.*,t.stream_id AS parent FROM v2_thread_chats c
        LEFT JOIN v2_threads t USING(thread_id) WHERE c.stream_id=?""", (stream,)).fetchall()
    if not rows:
        return None
    row = next((r for r in rows if r["generation"] == generation), None) if generation else None
    if row is None and generation is None:
        seat = _seat_conn(conn, stream)
        row = next((r for r in rows if seat and r["generation"] == seat["session_generation"]), None)
    if not row or not row["parent"]:
        raise ValueError("thread_chat_stale")
    identity = row["thread_id"]
    binding = dict(stream_id=stream, generation=row["generation"])
    registry.require_enabled(conn)
    if (tags.setting(conn, tags.FILING) != "on" or not _visible_lead(conn, row["parent"], identity, binding)
            or registry.canonical_thread_id(conn, identity) != identity):
        raise ValueError("thread_chat_stale")
    if (actor is not None and not row["spawn_key"].startswith(DESK_CHAT)
            and not plus_operator(conn, identity, actor)):
        raise ValueError("thread_chat_unauthorized")
    assignment = thread_leads.current_assignment(conn, identity)
    if not assignment or any(assignment[k] != v for k, v in binding.items()):
        raise ValueError("thread_chat_stale")
    return dict(assignment, thread_id=identity, parent=row["parent"], registration=row["spawn_key"])


def verify_binding(conn, stream, original, actor):
    if send_binding(conn, stream, actor=actor) != original:
        raise ValueError("thread_chat_stale")


def expected_chat(msg):
    """The thread and agent generation the operator wrote a message for; None without the field."""
    from sessions import VerbError

    if "expected_chat" not in msg:
        return None
    auth = msg.get("_auth_context") or {}
    if not (auth.get("operator_authenticated") and auth.get("operator_principal")):
        raise VerbError("thread_chat_unauthorized", "Only the operator's message can name its thread", phase="not_started")
    value = msg["expected_chat"]
    if (not isinstance(value, dict) or set(value) != {"thread_id", "generation"}
            or any(not isinstance(part, str) or not part.strip() for part in value.values())):
        raise VerbError("bad_request", "expected_chat must name one thread_id and generation", phase="not_started")
    return value


async def ingress(store, stream, actor, generation=None, expected=None):
    from sessions import VerbError

    try:
        binding = await store.read_feature(
            lambda c: send_binding(c, stream, generation or (expected or {}).get("generation"), actor=actor))
        # Without a registration the session is an ordinary Chat, which this message was not written for.
        if expected and (binding is None or any(binding[key] != value for key, value in expected.items())):
            raise ValueError("thread_chat_stale")
        return binding
    except ValueError as exc:
        raise VerbError(str(exc), "The registered Chat assignment changed", phase="not_started") from exc


@asynccontextmanager
async def input_guard(comms, stream, request, actor, original=None, *, queued=False):
    """Under lifecycle and pane locks, keep registration stable through physical input."""
    from sessions import VerbError
    from thread_public_transport import dispatch_barrier

    delivery = getattr(getattr(comms, "hooks", None), "public_delivery", None)
    if queued:
        def read(conn):
            # Ordinary sends require both the original and current bindings to be absent.
            claim = tags.receipt_rows(conn, request, stream).fetchone()
            binding = json.loads(claim["meta_json"] or "{}").get("_registered_chat") if claim else None
            verify_binding(conn, stream, binding, actor)
            return binding
        try:
            original = await comms.store.read_history(read)
        except ValueError as exc:
            raise VerbError(str(exc), "The queued Chat assignment changed", phase="not_started") from exc
        if not original:
            yield
            return
    if not delivery or not delivery._current():
        raise VerbError("thread_chat_stale", "Chat registration unavailable", phase="not_started")
    ledger = delivery.ledger
    key = hashlib.sha256(json.dumps([stream, request]).encode()).hexdigest()

    def acquire(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            verify_binding(conn, stream, original, actor)
            if not conn.execute("""INSERT OR IGNORE INTO v2_chat_send_fences
                    (request_id,thread_id,lead_stream_id,lead_generation) VALUES (?,?,?,?)""",
                    (key, original["thread_id"], stream, original["generation"])).rowcount:
                raise ValueError("thread_chat_busy")

    def release(conn):
        with conn:
            conn.execute("DELETE FROM v2_chat_send_fences WHERE request_id=?", (key,))

    host, name = comms.sessions.split(stream)
    tmux = comms.hosts.tmux_for(host) if comms.hosts is not None else comms.spawnctl.tmux
    with dispatch_barrier(ledger.store.path, chat=(tmux, name)):
        try:
            try:
                await ledger.write(acquire, settle_on_cancel=True)
            except ValueError as exc:
                raise VerbError(str(exc), "Chat assignment unavailable", phase="not_started") from exc
            try:
                yield original if queued else None
            finally:
                await asyncio.shield(ledger.write(release, settle_on_cancel=True))
        except asyncio.CancelledError:
            ledger.schedule_public_fence_recovery()
            raise


def check_operator(comms, auth, chat):
    """The transport can outlive its credential. Call inside the physical input guard."""
    from sessions import VerbError

    delivery = getattr(comms.hooks, "public_delivery", None)
    try:
        if not delivery or not delivery._current():
            raise ValueError("thread_chat_stale")
        ledger = delivery.ledger
        if auth.get("outbound_finisher"):
            # A server-owned voice mandate has no live client connection.
            actor = thread_direct.operator(auth)
            credential = auth.get("credential_id")
            record = ledger.server.operator_credential_registry.load().credentials.get(credential)
            if not record or record.get("revoked_at") or record.get("scope") or actor != "operator:" + credential:
                raise ValueError("credential_revoked")
        else:
            actor = thread_record.operator(ledger, auth)
        if not chat["registration"].startswith(DESK_CHAT) and not _human_operator(actor):
            raise ValueError("thread_chat_unauthorized")
    except (OSError, ValueError) as exc:
        raise VerbError("thread_chat_unauthorized", "Chat credential unavailable", phase="not_started") from exc
