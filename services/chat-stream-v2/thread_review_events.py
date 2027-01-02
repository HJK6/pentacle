"""Durable review work. Writers mark just the affected threads in their own transaction."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging

import thread_direct
import thread_home
import thread_leads
import thread_registry as registry
import thread_remaining as remaining
import thread_review as review
import thread_status as status
import thread_status_enforcement as coverage
import thread_tags as tags

log = logging.getLogger(__name__)
NOTICE = "thread_review_notice"
OFF_REMINDER = "review_off"
SYSTEM = "system:thread-review"
PAGE = 32


def enabled(conn):
    return tags.setting(conn, tags.ROLLING) == "on"


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_review_jobs (
        thread_id TEXT PRIMARY KEY NOT NULL, version INTEGER NOT NULL DEFAULT 1,
        reason TEXT, dirty INTEGER NOT NULL DEFAULT 1, deadline TEXT, show_first TEXT,
        question_needed TEXT, feedback TEXT, suggestion TEXT, dismissed TEXT,
        question_source TEXT, retry_at TEXT, failures INTEGER NOT NULL DEFAULT 0)""")
    remaining.initialize(conn)
    import thread_staffing
    thread_staffing.initialize(conn)
    # Retain only the opaque cause key, independently of outbox payload retention.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_review_notice_claims (
        notice_id TEXT PRIMARY KEY NOT NULL) WITHOUT ROWID""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_review_due
        ON v2_thread_review_jobs(deadline) WHERE deadline IS NOT NULL""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_review_dirty
        ON v2_thread_review_jobs(dirty) WHERE dirty=1""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_review_pending
        ON v2_thread_review_jobs(reason) WHERE reason IS NOT NULL""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_review_answers (
        request_id TEXT PRIMARY KEY, actor TEXT NOT NULL, thread_id TEXT NOT NULL,
        digest TEXT NOT NULL, question_json TEXT, answer_json TEXT NOT NULL,
        outcome TEXT NOT NULL, reason TEXT NOT NULL, saved_at TEXT NOT NULL, suggestion_version TEXT)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_review_dismissals
        ON v2_thread_review_answers(thread_id,suggestion_version) WHERE outcome='dismissed'""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_review_turns (
        stream TEXT, generation TEXT, started REAL, ended REAL, retry_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(stream,generation,ended))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_review_finals (
        thread_id TEXT, stream TEXT, generation TEXT, subject TEXT, event_id INTEGER,
        retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(thread_id,stream,generation,event_id,subject))""")
    # Keep native sends and activity on the same side of the crash boundary.
    # Nothing here calls another DB or sends a notice on the admission path.
    # Upgrade the registry trigger once. A rename changes the displayed version,
    # but supplies no new evidence for a failed review.
    if conn.execute("""SELECT 1 FROM sqlite_master WHERE type='trigger'
            AND name='v2_rolling_registry' AND sql NOT LIKE '%renamed%'""").fetchone():
        conn.execute("DROP TRIGGER v2_rolling_registry")
    for reason, table, operation, select in (
        ("registry", "v2_thread_events", "INSERT", "SELECT NEW.thread_id"),
        ("opening", "v2_home_discussions", "INSERT", "SELECT NEW.thread_id"),
        ("home", "v2_home_discussions", "UPDATE OF thread_id,completed_at,stopped",
         "SELECT NEW.thread_id UNION SELECT OLD.thread_id"),
        ("lead_reply", "v2_thread_lead_deliveries", "INSERT", "SELECT NEW.thread_id"),
        ("returned", "v2_thread_lead_returns", "INSERT", "SELECT NEW.thread_id"),
        ("assignment", "v2_thread_work_tags", "INSERT", "SELECT NEW.thread_id UNION SELECT NEW.origin"),
        ("placement", "v2_thread_tags", "INSERT", "SELECT NEW.target_id WHERE NEW.target_kind='thread'"),
        ("correction", "v2_thread_tags", "UPDATE OF retired_at",
         "SELECT NEW.target_id WHERE NEW.target_kind='thread' AND NEW.retired_at IS NOT OLD.retired_at"),
        ("saved", "v2_thread_status_batches", "INSERT", "SELECT NEW.thread_id WHERE NEW.last_sequence IS NOT NULL"),
        ("filed", "v2_thread_point_statements", "INSERT", "SELECT NEW.thread_id"),
        ("classification", coverage.TABLE, "INSERT", "SELECT NEW.thread_id WHERE NEW.classification IS NOT NULL"),
        ("coverage", coverage.TABLE, "UPDATE OF classification,missed_at",
         "SELECT NEW.thread_id WHERE NEW.classification IS NOT OLD.classification OR NEW.missed_at IS NOT OLD.missed_at"),
        ("promise", "v2_promise_threads", "INSERT", "SELECT NEW.thread_id"),
        ("promise_move", "v2_promise_threads", "UPDATE", "SELECT NEW.thread_id UNION SELECT OLD.thread_id"),
        ("question", "v2_thread_filing_state", "DELETE",
         """SELECT target_id FROM v2_thread_tags WHERE OLD.source='question_wait' AND subject_kind='question'
            AND subject_id=OLD.subject_id AND target_kind='thread' AND retired_at IS NULL"""),
        ("checkpoint", "v2_assistant_owed", "UPDATE OF state,due_at,due_notice_at",
         "SELECT thread_id FROM v2_promise_threads WHERE owed_id=NEW.owed_id"),
        ("message", tags.ROUTE_TABLE, "INSERT", "SELECT substr(NEW.stream_id,8) WHERE NEW.stream_id GLOB 'thread:*'"),
        ("answered", tags.ROUTE_TABLE, "UPDATE OF answered_by_event_id",
         "SELECT substr(NEW.stream_id,8) WHERE NEW.stream_id GLOB 'thread:*' AND NEW.answered_by_event_id IS NOT OLD.answered_by_event_id"),
        ("native", "v2_thread_public_appends", "INSERT", "SELECT NEW.thread_id"),
        ("chat", "v2_chat_send_fences", "INSERT", "SELECT NEW.thread_id"),
        ("reply", "v2_assistant_composite_publications", "INSERT",
         """SELECT target_id FROM v2_thread_tags WHERE subject_kind='operator_message'
            AND subject_stream=NEW.stream_id AND subject_id=NEW.reply_to_message_id
            AND target_kind='thread' AND retired_at IS NULL
            AND CASE WHEN json_valid(NEW.canonical_payload_json) THEN
                json_extract(NEW.canonical_payload_json,'$.response_state') END='final'"""),
        ("delivery", "v2_outbound_notices", "UPDATE OF terminal_at",
         """SELECT CASE WHEN json_valid(NEW.metadata) THEN json_extract(NEW.metadata,'$.thread_id') END
            WHERE NEW.terminal_at IS NOT NULL
            AND OLD.terminal_at IS NULL AND NEW.kind IN ('thread_status_reminder','thread_review_notice')"""),
        ("lead", "sessions", "UPDATE OF closed_at,offline_since_ts,presumed_dead_at,pane_status",
         """SELECT e.thread_id FROM v2_thread_lead_events l JOIN v2_thread_events e USING(sequence)
            WHERE l.lead_stream_id=NEW.host||':'||NEW.session_name
            AND (OLD.closed_at IS NOT NEW.closed_at OR OLD.offline_since_ts IS NOT NEW.offline_since_ts
                 OR OLD.presumed_dead_at IS NOT NEW.presumed_dead_at OR OLD.pane_status IS NOT NEW.pane_status)
            AND NOT EXISTS(SELECT 1 FROM v2_thread_events n WHERE n.thread_id=e.thread_id
                AND n.sequence>e.sequence AND n.operation IN ('lead_set','lead_cleared','merged','finished','parked'))"""),
        ("lane", "v2_assistant_composite_lanes", "UPDATE OF work_state,accountable_thread_id",
         """SELECT NEW.accountable_thread_id WHERE NEW.accountable_thread_id IS NOT OLD.accountable_thread_id
            UNION SELECT OLD.accountable_thread_id WHERE NEW.accountable_thread_id IS NOT OLD.accountable_thread_id
            UNION SELECT e.thread_id FROM v2_thread_tags t JOIN v2_thread_events e ON e.sequence=CAST(t.subject_id AS INTEGER)
            WHERE t.target_kind='lane' AND t.target_id=NEW.lane_id AND t.subject_kind='thread_event'
              AND t.retired_at IS NULL AND NEW.work_state IS NOT OLD.work_state"""),
    ):
        retry = "retry_at=NULL,failures=0"
        if reason == "registry":
            retry = ("retry_at=CASE WHEN NEW.operation='renamed' THEN retry_at ELSE NULL END,"
                     "failures=CASE WHEN NEW.operation='renamed' THEN failures ELSE 0 END")
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS v2_rolling_{reason} AFTER {operation} ON {table}
            WHEN (SELECT v FROM kv WHERE k='{tags.ROLLING}')='on'
            BEGIN
              INSERT INTO v2_thread_review_jobs(thread_id,reason)
              SELECT thread_id,'{reason}' FROM v2_threads WHERE thread_id IN ({select})
              ON CONFLICT(thread_id) DO UPDATE SET version=version+1,reason=excluded.reason,dirty=1,{retry};
            END""")


def job(conn, identity):
    return conn.execute("SELECT * FROM v2_thread_review_jobs WHERE thread_id=?", (identity,)).fetchone()


def changed(conn, identity, reason):
    conn.execute("""INSERT INTO v2_thread_review_jobs(thread_id,reason) VALUES (?,?)
        ON CONFLICT(thread_id) DO UPDATE SET version=version+1,reason=excluded.reason,
        dirty=1,retry_at=NULL,failures=0""", (identity, reason))


def rebuild_missing(conn, ledger, rows, cutoff):
    """Wake settled jobs once when a rebuild first loses a current operator source."""
    from thread_home_route import handover_thread
    from thread_ledger import _entry_out
    from thread_milestones import _visible

    if not enabled(conn):
        return
    start = coverage.activation(conn)
    if not start:
        return
    since = tags.instant(start["saved_at"]).replace(microsecond=0)
    affected = set()
    for kind, stream, key, _, _, author, _, _, _, missing, _ in rows:
        if not missing or kind not in coverage.INPUT_KINDS or author != "operator":
            continue
        subject = kind, stream, key
        prior = conn.execute(f"""SELECT * FROM v2_thread_entries WHERE {tags.SUBJECT_MATCH}
            AND source_missing=0 AND written_at<=?""", (*subject, cutoff)).fetchone()
        if not prior or tags.instant(prior["happened_at"]) < since:
            continue
        row = _entry_out(prior)
        threads = {key for kind, key in tags.live_tags(conn, subject) if kind == "thread"}
        if kind == "operator_message" and stream.startswith("thread:"):
            threads.add(stream.removeprefix("thread:"))
        if owner := handover_thread(conn, subject):
            threads.add(owner)
        for identity in threads - affected:
            if not visible(conn, ledger, identity) or not _visible(conn, row, None, status_thread=identity):
                continue
            if "tell_rowid" in row["pointer"] and coverage._tell_after_start(conn, identity, row, start) is not None:
                continue
            affected.add(identity)
    for identity in affected:
        changed(conn, identity, "source_missing")


def preview(conn, ledger):
    """A desk-only preview has no claim, notice, placement or permission side effect."""
    handoffs = [dict(row) for row in conn.execute("""SELECT dispatch_id,thread_id FROM v2_home_discussions
        WHERE stream_id=? AND stopped IS NULL AND completed_at IS NULL ORDER BY dispatch_id""",
        (ledger.composite_stream,))]
    rows = conn.execute(registry.CURRENT + " AND " + thread_home.VISIBLE_THREAD +
        " AND NOT EXISTS (SELECT 1 FROM v2_thread_direct_starts p WHERE p.thread_id=t.thread_id) ORDER BY t.thread_id",
        (ledger.composite_stream,))
    identities = [row["thread_id"] for row in rows if row["state"] == "open"]
    membership = dict(open_ids=identities, home_handoffs=handoffs)
    return dict(**membership, open_count=len(identities), home_count=len(handoffs),
                unbound_count=sum(not item["thread_id"] for item in handoffs),
                dependencies={name: tags.setting(conn, name) for name in tags.ROLLING_REQUIRES},
                enabled=enabled(conn), digest=hashlib.sha256(status._json(membership).encode()).hexdigest(),
                text=f"{len(identities)} open, {len(handoffs)} pending Home handoffs")


def _sources_ready(conn, ledger):
    try:
        if not ledger.questions_path or not coverage.activation(conn):
            return False
        with tags.open_questions(ledger.questions_path) as db:
            db.execute("SELECT question_id,state,origin_thread_id FROM agent_questions LIMIT 0")
        return True
    except status.SOURCE_ERRORS:
        # The question store may finish starting after the ledger.
        return False


def _default_ready(conn, ledger):
    from thread_delivery_resolver import desk_binding

    return (coverage.rolling_unset(conn) and ledger.composite_stream
            and all(tags.setting(conn, key) == "on" for key in tags.ROLLING_REQUIRES)
            and desk_binding(conn, ledger.composite) is not None and _sources_ready(conn, ledger))


def start_default(conn, ledger):
    """Choose the default and seed existing work in the same writer transaction."""
    if not _default_ready(conn, ledger):
        return False
    coverage.record_setting(conn, tags.ROLLING, SYSTEM, None, "on", reason="Review prerequisites ready")
    tags.set_setting(conn, tags.ROLLING, "on")
    _reconcile(conn, ledger)
    return True


def _saved_off(conn):
    return conn.execute("SELECT 1 FROM kv WHERE k=? AND v='off'", (tags.ROLLING,)).fetchone() is not None


def _off_record(conn):
    # An optional ruling can audit an already-off value. Keep the original clock.
    return conn.execute("""SELECT * FROM v2_thread_status_setting_audit
        WHERE setting=? AND new_value='off' AND audit_id > (
            SELECT coalesce(max(audit_id), 0) FROM v2_thread_status_setting_audit
            WHERE setting=? AND new_value='on')
        ORDER BY audit_id LIMIT 1""", (tags.ROLLING, tags.ROLLING)).fetchone()


def restore_setting(conn, ledger):
    # Older versions could persist an off without auditing the first explicit choice.
    if _saved_off(conn) and _off_record(conn) is None:
        coverage.record_setting(conn, tags.ROLLING, SYSTEM, None, "off",
                                reason="First seen off. Original reason and time are unknown.")
    start_default(conn, ledger)


def activate(conn, ledger, expected, *, require_preview=True):
    if not _sources_ready(conn, ledger):
        raise ValueError("thread_review_prerequisites")
    return _reconcile(conn, ledger, expected, require_preview=require_preview)


def _reconcile(conn, ledger, expected=None, *, require_preview=False):
    """One pass per real off→on transition. Restart retains the same work and deadlines."""
    plan = preview(conn, ledger)
    if require_preview and expected != plan["digest"]:
        raise ValueError("thread_review_preview_changed")
    for identity in plan["open_ids"]:
        changed(conn, identity, "cutover")
        # A proposed defer has a checkpoint outside the placement record.
        # Keep the wake, while the new job version invalidates the old card.
        schedule(conn, identity, due_at=job(conn, identity)["deadline"])
    return plan["open_count"]


def _next_deadline(conn, identity, due_at=None, after=None):
    record = review._record(conn, identity)
    dates = [due_at]
    if record:
        dates.extend([record["next_check"], record["keep_open_until"]])
    for date in sorted(d for d in dates if d and (not after or tags.instant(d) > after)):
        key = notice_key(identity, "deadline", date)
        if not conn.execute("SELECT 1 FROM v2_thread_review_notice_claims WHERE notice_id=?", (key,)).fetchone():
            return date


def schedule(conn, identity, *, due_at=None, after=None):
    conn.execute("UPDATE v2_thread_review_jobs SET deadline=? WHERE thread_id=?",
                 (_next_deadline(conn, identity, due_at, after), identity))


def home_pending(conn, identity):
    if not identity:
        return False
    lead = thread_leads.current_lead(conn, identity) or {}
    return conn.execute("""SELECT 1 FROM v2_home_discussions WHERE stopped IS NULL AND completed_at IS NULL
        AND (thread_id=? OR (target=? AND target_generation=?)) LIMIT 1""",
        (identity, lead.get("stream_id"), lead.get("generation"))).fetchone() is not None


def guard_home(conn, ledger, sources, *, replacing=False):
    import thread_home_route

    if any(home_pending(conn, source) for source in sources):
        raise ValueError("home_discussion_answer_required")
    if not replacing and any(row["thread_id"] in sources for row in thread_home_route.open_duties(
            conn, ledger.composite_stream)):
        raise ValueError("thread_pending_reply")


def answered_opening(conn, identity):
    """The original planner has finished, even if the desk still owes the main-chat copy."""
    from thread_status_reminders import CURSOR

    lead = thread_leads.current_lead(conn, identity)
    return lead and conn.execute("""SELECT 1 FROM v2_home_discussions d
        JOIN v2_thread_filing_state f ON f.source=? AND f.subject_stream=d.target
            AND f.subject_id=d.target_generation AND f.position>0
        WHERE d.thread_id=? AND d.target=? AND d.target_generation=? AND d.receipt_id IS NOT NULL""",
        (CURSOR, identity, lead["stream_id"], lead["generation"])).fetchone()


def visible(conn, ledger, identity, *, placement=False):
    row = conn.execute(registry.CURRENT + " AND t.thread_id=? AND " + thread_home.VISIBLE_THREAD,
                       (ledger.composite_stream, identity)).fetchone()
    if (row and row["state"] == "open" and thread_direct.audience(conn, identity) is None
            and (not home_pending(conn, identity) or placement and answered_opening(conn, identity))):
        return row


def clear_question(conn, identity):
    conn.execute("""UPDATE v2_thread_review_jobs SET question_needed=NULL,question_source=NULL
        WHERE thread_id=?""", (identity,))


def obligations(conn, ledger, identity, actor, *, marks=()):
    import thread_points
    import thread_reply_duty
    import thread_work

    if not coverage.scoped(conn, ledger, identity, ("open",)) or not coverage.activation(conn):
        raise ValueError(coverage.UNAVAILABLE)
    tags.archived_event_table(conn)
    coverage.require_records(conn, identity, actor, status._rows(
        conn, identity, actor, kinds=coverage.INPUT_KINDS, own=True))
    records, _ = status._history(conn, identity)
    seen = thread_points.visible(conn, ledger, identity, actor, records, strict=True)
    pending = coverage.pending(conn, ledger, identity, actor, records, limit=None, strict=True)
    if marks:
        # The same stale Chat receipt may also be waiting for classification.
        pending = [item for item in pending if tuple(item["source"][k] for k in status.SOURCE_FIELDS) not in marks]
    sources = registry.thread_source_ids(conn, identity)
    held = sum(len(thread_reply_duty.show(conn, ledger.composite_stream, key)[0]["held"]) for key in sources)
    from thread_organization import waiting
    questions = set(waiting(conn, identity, ledger.questions_path))
    with tags.open_questions(ledger.questions_path) as db:
        questions.update(row["question_id"] for _, _, row in thread_work.question_work(conn, db, sources))
    return dict(messages=len(pending), unfiled=len(thread_points.open_points(seen)),
                placement_required=review.placement(conn, identity, seen, records, review._record(conn, identity)) is not None,
                delegated=held, questions=len(questions), hold=review._kept_open(review._record(conn, identity)))


def due(conn, ledger, actor, now):
    import thread_rolling

    items, missed, unknown = [], [], []
    for row in conn.execute("""SELECT * FROM v2_thread_review_jobs
            WHERE reason IS NOT NULL OR deadline<=? OR show_first IS NOT NULL ORDER BY thread_id""", (tags.timestamp(now),)):
        identity = row["thread_id"]
        current = visible(conn, ledger, identity, placement=True)
        if not current:
            continue
        record = review._record(conn, identity)
        deadline = row["deadline"] and tags.instant(row["deadline"]) <= now
        if not deadline and not row["reason"] and (
                review._kept_open(record, now) or thread_rolling._current(conn, ledger, identity, row)):
            continue  # The operator has the card, or asked to keep the thread open.
        item = dict(thread_id=identity, title=current["title"],
                    reason="next_check" if deadline else row["reason"] or "show_first",
                    operator_last_at=None, next_check=record and record["next_check"])
        try:
            item["obligations"] = obligations(conn, ledger, identity, actor)
            missed.extend(dict(thread_id=identity, title=current["title"], **entry)
                          for entry in omissions(conn, ledger, identity, actor))
            if row["feedback"]:
                item["feedback"] = feedback(conn, row["feedback"])
            if row["question_needed"]:
                item["question_needed"] = row["question_needed"]
            if row["show_first"]:
                item["show_first_message_id"] = row["show_first"]
            items.append(item)
        except status.SOURCE_ERRORS:
            unknown.append(item)
    lines = [f"{item['thread_id']} {item['reason']} {item['title']}" for item in items]
    lines.extend(f"{item['thread_id']} missed {item['missing_action']} {item['source']['subject_id']}" for item in missed)
    lines.extend(f"{item['thread_id']} unknown {item['title']}" for item in unknown)
    # Home owns the opening through its exact linked final. Recovery remains
    # dispatch-scoped even for openings without a thread or an assigned seat.
    dispatches = [row[0] for row in conn.execute("""SELECT dispatch_id FROM v2_home_discussions
        WHERE stream_id=? AND completed_at IS NULL AND stopped IS NULL""", (ledger.composite_stream,))]
    lines.extend(f"Home: assistant pending-replies --dispatch-id {key}" for key in dispatches)
    return {"threads": items, "missed": missed, "unknown": unknown, "home_dispatch_ids": dispatches,
            "text": "\n".join(lines) or "No threads are due."}


def feedback(conn, key):
    row = conn.execute("SELECT answer_json FROM v2_thread_review_answers WHERE request_id=?", (key,)).fetchone()
    return dict(request_id=key, **json.loads(row[0]))


def omissions(conn, ledger, identity, actor, *, failed=False):
    condition = ("n.terminal_at IS NOT NULL AND n.delivered_at IS NULL AND c.missed_at IS NULL"
                 if failed else "c.missed_at IS NOT NULL")
    flagged = {tuple(entry) for entry in conn.execute(f"""SELECT c.subject_kind,c.subject_stream,c.subject_id
        FROM {coverage.TABLE} c LEFT JOIN v2_outbound_notices n ON n.notice_id=c.reminder_claim
        WHERE c.thread_id=? AND {condition}""", (identity,))}
    return coverage.pending(conn, ledger, identity, actor, status._history(conn, identity)[0],
                            subjects=flagged, limit=None, strict=True) if flagged else []


def binding(conn, ledger):
    from store_routing import _assistant_actor_conn

    if not ledger.composite or not ledger.composite.enabled:
        raise ValueError(review.UNAUTHORIZED)
    desk = ledger.composite.owed.binding(conn)
    actor, generation = desk.get("stream_id"), desk.get("generation")
    if not actor or not generation:
        raise ValueError(review.UNAUTHORIZED)
    _assistant_actor_conn(conn, actor, generation)
    return actor, generation


def notice_key(identity, kind, cause):
    return NOTICE + ":" + hashlib.sha256(json.dumps([identity, kind, cause], sort_keys=True).encode()).hexdigest()


def _off_problem(conn, now):
    if not _saved_off(conn):
        return None
    row = _off_record(conn)
    if not row:
        return None
    stamp = row["created_at"]
    hours = (now - tags.instant(stamp)) // timedelta(hours=1)
    if hours < 1:
        return None
    # Queue only the current hour. A new off after recovery starts a new series.
    cause = [row["audit_id"], hours]
    if row["actor"] == SYSTEM:
        body = f"{tags.ROLLING} is off. First seen at {stamp}. Original reason and time are unknown."
    else:
        body = f"{tags.ROLLING} has been off since {stamp}. {row['reason']}"
    return cause, body


def _off_target(conn, ledger, key):
    if not conn.execute("SELECT 1 FROM v2_thread_review_notice_claims WHERE notice_id=?", (key,)).fetchone():
        return binding(conn, ledger), None
    # Only a pre-input rejection can release the attempt. A retained claim
    # without its outbox row, or any tell evidence, still fences this hour.
    row = conn.execute("""SELECT * FROM v2_outbound_notices n
        WHERE notice_id=? AND kind=? AND tell_id=notice_id AND dedupe_key=notice_id
        AND terminal_at IS NOT NULL AND delivered_at IS NULL AND lease_owner IS NULL
        AND attempts=1 AND (terminal_reason=? OR json_extract(metadata,'$.terminal_transport_code')='unknown_session')
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=n.tell_id)""",
        (key, NOTICE, NOTICE + "_stale")).fetchone()
    if row:
        recipient = binding(conn, ledger)
        if (row["recipient_stream_id"], json.loads(row["metadata"])["root_generation"]) != recipient:
            return recipient, row


def _queue_off_reminder(conn, ledger, cause, body):
    from store_routing import _outbound_notice_digest

    # Recheck under BEGIN IMMEDIATE and reuse the original hourly claim.
    key = notice_key(None, OFF_REMINDER, cause)
    target = _off_target(conn, ledger, key)
    if not target:
        return
    recipient, row = target
    if not row:
        notice(conn, None, recipient, OFF_REMINDER, cause, body)
        return
    stream, generation = recipient
    meta = json.loads(row["metadata"])
    meta.pop("terminal_transport_code", None)
    meta["root_generation"] = generation
    encoded = json.dumps(meta, sort_keys=True, separators=(",", ":"))
    digest = _outbound_notice_digest(NOTICE, key, stream, key, row["body"], encoded, "", "")
    conn.execute("""UPDATE v2_outbound_notices SET recipient_stream_id=?, metadata=?, payload_digest=?,
        terminal_at=NULL, terminal_reason=NULL, last_error=NULL, next_action=NULL,
        attempts=0, next_attempt_at=0 WHERE notice_id=?""", (stream, encoded, digest, key))


def notice(conn, identity, recipient, kind, cause, body):
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn

    key = notice_key(identity, kind, cause)
    if not conn.execute("INSERT OR IGNORE INTO v2_thread_review_notice_claims(notice_id) VALUES (?)",
                        (key,)).rowcount:
        return
    if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (key,)).fetchone():
        return
    stream, generation = recipient
    text = body if kind == OFF_REMINDER else f"Thread {identity}: {body}"
    _insert_outbound_notice_conn(conn, notice_id=key, kind=NOTICE, dedupe_key=key, tell_id=key,
        recipient_stream_id=stream, body=ensure_notice_marker(key, text),
        metadata={"root_generation": generation, "thread_id": identity, "review": kind, "cause": cause})


def holder(conn, identity):
    from store_assistant_binding import _seat_conn

    lead = thread_leads.current_lead(conn, identity)
    if lead and thread_leads.qualifies(conn, identity):
        seat = _seat_conn(conn, lead["stream_id"])
        if seat and seat["pane_status"] == "pane_alive" and not seat.get("offline_since_ts") and not seat.get("presumed_dead_at"):
            return lead["stream_id"], lead["generation"]


def _pending(conn, ledger, identity, actor):
    return coverage.pending(conn, ledger, identity, actor, status._history(conn, identity)[0],
                            limit=None, strict=True)


def _claim(conn, identity, source):
    return conn.execute(f"""SELECT reminder_claim FROM {coverage.TABLE}
        WHERE thread_id=? AND {tags.SUBJECT_MATCH}""",
        (identity, *(source[key] for key in status.SOURCE_FIELDS))).fetchone()[0]


def _needed(conn, ledger, row, kind, cause, recipient):
    import thread_rolling

    identity = row["thread_id"]
    if not enabled(conn) or not visible(conn, ledger, identity):
        return False
    if kind in {"question", "missing", "feedback", "unowned_feedback"}:
        owner = holder(conn, identity)
        if kind in {"missing", "unowned_feedback"}:
            if owner or recipient != binding(conn, ledger):
                return False
        elif recipient != owner:
            return False
        if kind in {"question", "missing"}:
            return row["question_source"] == cause and not thread_rolling.waiting(conn, ledger, identity)
        return row["feedback"] == cause
    if recipient != binding(conn, ledger):
        return False
    if kind == "missed":
        return any(_claim(conn, identity, item["source"]) == cause
                   for item in omissions(conn, ledger, identity, recipient[0]))
    if kind == "no_lead":
        return remaining.required(conn, ledger, identity, recipient[0], kind, cause)
    if kind == "unowned":
        return (not holder(conn, identity) and any(
            item["source"] == cause for item in _pending(conn, ledger, identity, recipient[0])))
    if kind == "failed":
        return (cause == row["feedback"] or
                remaining.required(conn, ledger, identity, recipient[0], kind, cause) or
                cause == row["question_source"] and not thread_rolling.waiting(conn, ledger, identity) or
                any(_claim(conn, identity, item["source"]) == cause
                    for item in omissions(conn, ledger, identity, recipient[0], failed=True)))
    return kind == "deadline" and row["reason"] == "next_check"


def check_input(ledger, owner, conn, key, delivery):
    """Recheck authority and settlement in the outbox's final send transaction."""
    from sessions import VerbError

    try:
        notice_row = conn.execute("""SELECT metadata FROM v2_outbound_notices WHERE notice_id=? AND kind=?
            AND lease_owner=? AND delivered_at IS NULL AND terminal_at IS NULL""", (key, NOTICE, owner)).fetchone()
        meta = json.loads(notice_row[0])
        recipient = (delivery["to_stream_id"], delivery["notification_answer_generation"])
        if meta["review"] == OFF_REMINDER:
            problem = _off_problem(conn, datetime.now(timezone.utc))
            if (problem and problem[0] == meta["cause"] and key == notice_key(None, OFF_REMINDER, problem[0])
                    and recipient == binding(conn, ledger)):
                return
        elif _needed(conn, ledger, job(conn, meta["thread_id"]), meta["review"], meta["cause"], recipient):
            return
    except status.SOURCE_ERRORS:
        pass
    raise VerbError(NOTICE + "_stale", NOTICE + "_stale", phase="not_started")


def evaluate(conn, ledger, row, now):
    import thread_rolling

    identity = row["thread_id"]
    if not visible(conn, ledger, identity):
        # A finished planner turn needs placement while the main-chat copy
        # is pending. It grants no other review, staffing or close authority.
        reason = None
        if visible(conn, ledger, identity, placement=True) and review.reader_missing(
                conn, ledger, identity, binding(conn, ledger)[0], status._history(conn, identity)[0]):
            reason = "unplaced"
        conn.execute("""UPDATE v2_thread_review_jobs SET dirty=0,reason=?,deadline=NULL,quiet_due=NULL,recap_due=NULL,
            waiting_for_idle=0,suggestion=NULL
            WHERE thread_id=?""", (reason, identity))
        return
    # A recap-only wake refreshes open readers through drain's normal
    # notification. Never claim a reminder or advance the desk checkpoint.
    stamp = tags.timestamp(now)
    if (not row["dirty"] and row["recap_due"] and row["recap_due"] <= stamp
            and not any(due and due <= stamp for due in (row["quiet_due"], row["deadline"]))):
        conn.execute("UPDATE v2_thread_review_jobs SET recap_due=NULL,recap_checked_at=? WHERE thread_id=?",
                     (stamp, identity))
        return
    desk = binding(conn, ledger)
    owner = holder(conn, identity)
    # Parking and pending Home openings disarm timers. On return, recover
    # even an overdue checkpoint from the placement, without replaying it.
    deadline = row["deadline"] or _next_deadline(conn, identity)
    if deadline and tags.instant(deadline) <= now:
        changed(conn, identity, "next_check")
        schedule(conn, identity, after=now)
        notice(conn, identity, desk, "deadline", deadline, "Checkpoint due. Read thread due and recheck custody.")
    elif deadline and not row["deadline"]:
        conn.execute("UPDATE v2_thread_review_jobs SET deadline=? WHERE thread_id=?", (deadline, identity))
    missed = omissions(conn, ledger, identity, desk[0])
    failed = omissions(conn, ledger, identity, desk[0], failed=True)
    for claim in {_claim(conn, identity, item["source"]) for item in failed}:
        notice(conn, identity, desk, "failed", claim, "Reminder delivery failed. Read thread due --json.")
    for claim in {_claim(conn, identity, item["source"]) for item in missed}:
        notice(conn, identity, desk, "missed", claim,
               "Coverage still missing after a reminder. Read thread due --json.")
    if row["question_needed"]:
        if thread_rolling.waiting(conn, ledger, identity):
            clear_question(conn, identity)
        else:
            notice(conn, identity, owner or desk, "question" if owner else "missing",
                   row["question_source"], "Reuse an existing question card. Route a missing decision once "
                   "through the desk or authorized question holder. " + row["question_needed"])
    if row["feedback"]:
        answer = feedback(conn, row["feedback"])
        notice(conn, identity, owner or desk, "feedback" if owner else "unowned_feedback", row["feedback"],
               f"Operator feedback only. No permission granted. Choice: {answer['selections']}. "
               f"Note: {answer['custom_text']}")
    if not owner:
        _pending(conn, ledger, identity, desk[0])  # A source that cannot be read is tried again, with or without a lead.
    remaining.reconcile(conn, ledger, identity, desk, owner, now)
    # A subsequent event can supersede the dirty reason before the worker sees
    # it. Reconcile only the two current lead obligations by their stable keys.
    for kind, cause in (("feedback", row["feedback"]), ("question", row["question_source"])):
        if cause and conn.execute("""SELECT 1 FROM v2_outbound_notices
                WHERE notice_id=? AND terminal_at IS NOT NULL""", (notice_key(identity, kind, cause),)).fetchone():
            if _needed(conn, ledger, job(conn, identity), "failed", cause, desk):
                notice(conn, identity, desk, "failed", cause, "Lead delivery failed. Read thread due --json.")
    # Remember the completed check independently of any later reminder or desk deadline.
    conn.execute("UPDATE v2_thread_review_jobs SET dirty=0,recap_checked_at=? WHERE thread_id=?",
                 (tags.timestamp(now), identity))


async def drain(ledger, now=None):
    """The filing consumer resumes committed work. Only an actual deadline wakes a settled row."""
    now = now or datetime.now(timezone.utc)
    query = """SELECT * FROM v2_thread_review_jobs WHERE (dirty=1 OR deadline<=? OR quiet_due<=? OR recap_due<=?)
        AND (retry_at IS NULL OR retry_at<=?) ORDER BY failures, rowid LIMIT ?"""
    params = (tags.timestamp(now),) * 4 + (PAGE,)

    retry_final = """SELECT rowid,* FROM v2_thread_review_finals WHERE retry_at<=? ORDER BY rowid LIMIT ?"""
    final_params = now.timestamp(), PAGE

    def pending(conn):
        if enabled(conn):
            return (conn.execute(query, params).fetchone() is not None
                    or conn.execute(retry_final, final_params).fetchone() is not None)
        problem = _off_problem(conn, now)
        if not problem:
            return _default_ready(conn, ledger)
        key = notice_key(None, OFF_REMINDER, problem[0])
        return _off_target(conn, ledger, key) is not None

    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not enabled(conn):
                problem = _off_problem(conn, now)
                if problem:
                    _queue_off_reminder(conn, ledger, *problem)
                    return False
                return start_default(conn, ledger)
            from thread_status_reminders import _explicit_final
            for final in conn.execute(retry_final, final_params).fetchall():
                conn.execute("SAVEPOINT resume_final")
                try:
                    _explicit_final(conn, ledger, final["thread_id"], final["stream"], final["generation"],
                                    tuple(json.loads(final["subject"])), final["event_id"])
                    conn.execute("DELETE FROM v2_thread_review_finals WHERE rowid=?", (final["rowid"],))
                except status.SOURCE_ERRORS:
                    conn.execute("ROLLBACK TO resume_final")
                    conn.execute("UPDATE v2_thread_review_finals SET retry_at=? WHERE rowid=?",
                                 (now.timestamp() + 60, final["rowid"]))
                finally:
                    conn.execute("RELEASE resume_final")
            for row in conn.execute(query, params).fetchall():
                conn.execute("SAVEPOINT check_thread")
                try:
                    evaluate(conn, ledger, row, now)
                    conn.execute("UPDATE v2_thread_review_jobs SET retry_at=NULL,failures=0 WHERE thread_id=?",
                                 (row["thread_id"],))
                except status.SOURCE_ERRORS:
                    conn.execute("ROLLBACK TO check_thread")
                    delay = min(3600, 30 * 2**min(7, row["failures"]))
                    conn.execute("""UPDATE v2_thread_review_jobs SET failures=failures+1,retry_at=?,
                        reason=coalesce(reason,'unavailable') WHERE thread_id=?""",
                        (tags.timestamp(now + timedelta(seconds=delay)), row["thread_id"]))
                    log.warning("subsystem=thread_review action=check_unavailable thread=%s", row["thread_id"])
                finally:
                    conn.execute("RELEASE check_thread")
            return True

    def turns(conn):
        if not enabled(conn):
            return []
        return conn.execute("""SELECT stream,generation,started,ended FROM v2_thread_review_turns
            WHERE retry_at<=? ORDER BY ended LIMIT ?""", (now.timestamp(), PAGE)).fetchall()

    from thread_status_reminders import turn_ended
    for turn in await ledger.store.read_feature(turns):
        await turn_ended(ledger, *turn, resume=True)
    if await ledger.store.read_feature(pending) and await ledger.write(write):
        await ledger._notify_origins([], list_only=True)  # Review jobs change no message links or reading rights.
