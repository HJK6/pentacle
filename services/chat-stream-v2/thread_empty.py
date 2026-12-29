"""The discussion check may finish a never-used New Chat. Uncertain evidence leaves it open."""

from store_assistant_binding import _seat_conn
from store_work_lanes import open_accountable_lane_conn
import thread_archive
import thread_chat
import thread_discussion
import thread_lifecycle as lifecycle
import thread_registry as registry
import thread_review
import thread_review_events as events
import thread_status
import thread_tags as tags


def opening(conn, identity):
    """Only the original picker assignment. Even a removed tag or earlier finish disqualifies it."""
    chat = thread_chat._plus_opening(conn, identity)
    if not chat or chat["initial_generation"] != chat["generation"]:
        return
    if conn.execute("""SELECT 1 FROM v2_thread_events WHERE thread_id=:id AND sequence>:assigned
            UNION ALL SELECT 1 FROM v2_thread_tags WHERE target_kind='thread' AND target_id=:id
            UNION ALL SELECT 1 FROM v2_thread_status_batches WHERE thread_id=:id
            UNION ALL SELECT 1 FROM v2_thread_work_tags WHERE origin=:id OR thread_id=:id
            UNION ALL SELECT 1 FROM v2_promise_threads WHERE thread_id=:id
            UNION ALL SELECT 1 FROM v2_thread_title_origins WHERE thread_id=:id AND digest IS NOT NULL
            LIMIT 1""", {"id": identity, "assigned": chat["sequence"] + 1}).fetchone():
        return
    if not thread_review._record(conn, identity) and not open_accountable_lane_conn(conn, identity):
        return chat


def require_empty(conn, ledger, identity, now, facts):
    """Inside the finish transaction, with agent, question and review state reserved."""
    import thread_staffing

    chat = opening(conn, identity)
    changed = ValueError("thread_revision_conflict")
    if (not chat or tags.instant(chat["created_at"]) + thread_discussion.INTERVAL > now
            or not events.visible(conn, ledger, identity) or thread_staffing.open_task(conn, identity)
            or facts["busy"] or facts["reports"] or registry.thread_source_ids(conn, identity) != [identity]):
        raise changed
    stream, generation = chat["stream_id"], chat["generation"]
    lead = dict(stream_id=stream, generation=generation)
    sessions = ledger.server.sessions
    seat = _seat_conn(conn, stream)
    live = sessions.live_row(stream)
    if (not thread_chat._visible_lead(conn, ledger.composite_stream, identity, lead)
            or not seat or seat.get("assigned_spec_id") or not live or live.get("session_generation") != generation
            or live.get("working") or not sessions._capture_is_idle(stream, seat)
            or sessions.chat_message_time(stream, generation)):
        raise changed
    with tags.open_questions(ledger.questions_path) as db:
        if db.execute("""SELECT 1 FROM agent_questions WHERE origin_thread_id=? OR producer_stream_id=? LIMIT 1""",
                      (identity, stream)).fetchone():
            raise changed
    # Include archived activity, even before the filer has attached it to this thread.
    for table in ("main.session_event_tail", tags.archived_event_table(conn)):
        if table and conn.execute(f"""SELECT 1 FROM {table} WHERE stream_id=?
                AND json_extract(event_json,'$.kind') IN ('USER','TELL','ASSIST_TEXT') LIMIT 1""", (stream,)).fetchone():
            raise changed
    if (tags.history_query(conn, f"SELECT 1 FROM {tags.RECEIPT_TABLE} WHERE to_stream_id=? LIMIT 1",
                           (stream,), receipt_stream=stream).fetchone()
            or tags.history_query(conn, f"SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? LIMIT 1",
                                  ("thread:" + identity,)).fetchone()
            or conn.execute("SELECT 1 FROM v2_outbound_notices WHERE recipient_stream_id=? LIMIT 1", (stream,)).fetchone()
            or conn.execute("SELECT 1 FROM v2_thread_public_appends WHERE thread_id=?", (identity,)).fetchone()
            or lifecycle.input_in_flight(conn, identity, strict=True)):
        raise changed
    lifecycle.check_pending(conn, ledger.composite_stream, identity)
    lifecycle.check_close(conn, identity, ledger.questions_path, None)


def collect(scan, chat, now):
    """Run only in the scan's write transaction. A later change invalidates the candidate."""
    identity = chat["thread_id"]
    try:
        revision = registry.revision(scan.conn, identity, scan.ledger.questions_path)
    except thread_status.SOURCE_ERRORS:
        return
    lead = dict(stream_id=chat["stream_id"], generation=chat["generation"])
    scan.empty_chats.append((identity, now, lead, revision))


async def expire(ledger, identity, now, lead, revision):
    def authorize(conn):
        return "desk", *events.binding(conn, ledger)

    key = "empty-chat-" + identity
    try:
        async with ledger.archive_lock:
            if await thread_archive.hold(ledger, lead["stream_id"], lead["generation"], identity):
                return
            intent = dict(thread_id=identity, request_id=thread_archive.PREFIX + key,
                          expected_lead=lead, expected_revision=revision,
                          reason="No messages in this chat for its first hour.")
            await lifecycle.close(ledger, intent, None, authorize=authorize, empty_at=now)
    except thread_status.SOURCE_ERRORS:
        return  # No pending finish to retry. The next discussion check starts afresh.
    await thread_archive.settle(ledger, key)
