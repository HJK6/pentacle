"""Start the standard operator Chat with an empty transcript and bind it to a thread."""
import asyncio
import hashlib

from store_assistant_binding import _seat_conn
from store_lifecycle_authority import front_desk_spec
from store_work_lanes import _validate_chat_pointer_conn
import thread_direct
import thread_leads
import thread_record
import thread_registry as registry
import thread_start
import thread_tags as tags

SPAWN = "thread.spawn"
DESK_CHAT = "desk-chat-"
CHOICES = {"host", "provider", "model", "effort", "catalog_version", "resolution_source"}


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_chats (
        thread_id TEXT PRIMARY KEY REFERENCES v2_threads(thread_id),
        spawn_key TEXT NOT NULL UNIQUE, stream_id TEXT NOT NULL, generation TEXT NOT NULL,
        UNIQUE(stream_id, generation))""")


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


def _plus(conn, identity):
    # Plus is the operator's atomic open + initial lead, never a desk registration.
    return conn.execute("""SELECT c.*, o.sequence, o.created_at, o.actor FROM v2_thread_chats c
        JOIN v2_thread_events o ON o.thread_id=c.thread_id AND o.operation='opened'
        JOIN v2_thread_events a ON a.thread_id=c.thread_id AND a.sequence=o.sequence+1
        JOIN v2_thread_lead_events l ON l.sequence=a.sequence
        WHERE c.thread_id=? AND c.spawn_key GLOB 'thread-chat-*' AND length(c.spawn_key)=76
          AND substr(c.spawn_key,13) NOT GLOB '*[^a-f0-9]*'
          AND o.actor GLOB 'operator:?*' AND o.actor_generation IS NULL
          AND a.operation='lead_set' AND a.actor=o.actor AND a.actor_generation IS NULL
          AND l.previous_stream_id IS NULL AND l.previous_generation IS NULL
          AND l.lead_stream_id=c.stream_id AND l.lead_generation=c.generation""", (identity,)).fetchone()


def history_chat(conn, identity):
    """The Chat whose filed turns a thread shows, opened by the operator or registered by the desk."""
    return _plus(conn, identity) or conn.execute("""SELECT c.*,f.position AS started FROM v2_thread_chats c
        JOIN v2_thread_filing_state f ON f.source='desk_chat_started'
          AND f.subject_stream=c.stream_id AND f.subject_id=c.thread_id
        WHERE c.thread_id=? AND c.spawn_key=?""", (identity, DESK_CHAT + identity)).fetchone()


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


def record_manual_change(conn, item, previous):
    """Only the authenticated desk writer can witness the order of death and assignment."""
    tid, lead = item["thread_id"], item["lead"]
    chat = _plus(conn, tid)
    if (not chat or previous != dict(stream_id=chat["stream_id"], generation=chat["generation"])
            or not lead or lead["stream_id"] == previous["stream_id"] or not _live_lead(conn, item["stream_id"], tid, lead)
            or not (old := _closed(conn, chat))):
        return
    assignment = thread_leads.current_assignment(conn, tid)
    if not assignment:
        return
    conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state
        (source,subject_stream,subject_id,position,happened_at) VALUES ('plus_change',?,?,?,?)""",
        (chat["stream_id"], tid, assignment["assignment_sequence"], old["closed_at"]))
    from thread_filing import file_interrupted
    file_interrupted(conn, chat, old)


def manual_source(conn, parent, identity, *, history=False):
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
    lead = dict(stream_id=proof["lead_stream_id"], generation=proof["lead_generation"])
    return (closed
            and thread_leads.current_assignment(conn, identity) == dict(lead, assignment_sequence=proof["position"])
            and _live_lead(conn, parent, identity, lead))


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
        VALUES ('desk_chat_started',?,?,?)""", (sid, identity, tags.send_receipt_high_water(conn)))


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
    result = await ledger.server._on_spawn({
        **{k: args[k] for k in fields}, "schema": "SpawnRequestV2", "spawn_profile": "desktop_manual",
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

    def bind(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if (not thread_start.available(conn, ledger, auth)
                    or not thread_leads.seat_active(conn, sid, generation)):
                raise ValueError("thread_spawn_unavailable")
            parent = ledger.composite_stream
            prior = conn.execute("SELECT * FROM v2_thread_chats WHERE spawn_key=?", (token,)).fetchone()
            if prior:
                if (prior["stream_id"], prior["generation"]) != (sid, generation):
                    raise ValueError("thread_spawn_conflict")
                identity = prior["thread_id"]
                item = registry.request(conn, parent, "thread.show", {"thread_id": identity}, actor, None)
                if item["state"] != "open" or item.get("merged_into"):
                    raise ValueError("thread_spawn_unavailable")
            else:
                title = session.get("display_name") or session.get("title") or f"New chat · {session['host']}"
                opened = registry.request(conn, parent, "thread.open", {"title": title}, actor, None)
                identity = opened["thread_id"]
                registry.request(conn, parent, "thread.lead.set", {"thread_id": identity, "stream": sid},
                                 actor, None, front_desk=front_desk_spec(ledger.composite))
                conn.execute("INSERT INTO v2_thread_chats VALUES (?,?,?,?)", (identity, token, sid, generation))
                conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,position)
                    VALUES ('plus_started',?,?,?)""", (sid, identity, tags.send_receipt_high_water(conn)))
            if not thread_leads.lead_may_read(conn, sid, generation, identity):
                raise ValueError("thread_spawn_unavailable")
            return {"thread_id": identity, "chat": {"stream_id": sid, "generation": generation}}

    return await ledger.write(bind, settle_on_cancel=True)
