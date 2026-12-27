"""Lane vacancies and the durable incident counter shared with thread staffing."""

from functools import partial
import json

from store_work_lanes import lane_executor_conn, open_accountable_lane_conn
import thread_subscription

PREFIX = "thread-help:lane-vacancy:"
ASSIGNMENT = "thread-help:assignment:"
desk_recipient = partial(thread_subscription._desk_recipient, filing_required=False)


def _incident(conn, lane):
    # Clear and park end this assignment. Neither starts a second incident
    # if the assignment had already been lost.
    sequence = conn.execute("""SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?
        AND operation IN ('opened','lead_set')""", (lane["accountable_thread_id"],)).fetchone()[0]
    if sequence is not None:
        base = f"{PREFIX}{lane['lane_id']}:{sequence}"
        return base, incident_id(conn, base)
    return None, None


def incident_id(conn, base):
    # A live seat can disappear again without changing its assignment. The
    # first notice counts observed recoveries, including across restarts.
    row = conn.execute("""SELECT json_extract(metadata,'$.vacancy_recoveries')
        FROM v2_outbound_notices WHERE notice_id=?""", (base,)).fetchone()
    return f"{base}:{row[0]}" if row and row[0] else base


def _body(lane):
    return (f"Work lane {lane['lane_id']} needs an executor. Assign a qualified lead to its accountable thread. "
            "The successor should check the recorded work and prior results before continuing.\n"
            f"agent-orch work-lane show {lane['lane_id']} --composite-stream-id {lane['stream_id']} --json")


def _changes(conn, stream, desk):
    for lane in conn.execute("""SELECT * FROM v2_assistant_composite_lanes
        WHERE stream_id=? AND accountable_thread_id IS NOT NULL
        AND work_state IN ('active','paused','blocked') ORDER BY lane_id""", (stream,)):
        base, identity = _incident(conn, lane)
        if not identity:
            continue
        staffed = bool(lane_executor_conn(conn, lane, retained=True))
        notified = conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (identity,)).fetchone()
        if staffed and notified:
            yield base, lane, True
        elif desk and not staffed and not notified:
            yield identity, lane, False


def advance(conn, base):
    conn.execute("""UPDATE v2_outbound_notices SET metadata=json_set(metadata,
        '$.vacancy_recoveries',coalesce(json_extract(metadata,'$.vacancy_recoveries'),0)+1)
        WHERE notice_id=?""", (base,))


def record_superseded(conn, notice):
    """The input check rolls back on refusal. Consume that incident at terminal settlement."""
    identity = notice["notice_id"]
    if not identity.startswith((PREFIX, ASSIGNMENT)) or notice["delivered_at"] or notice["tell_id"] != identity:
        return
    metadata = json.loads(notice["metadata"])
    if metadata.get("thread_work_prepared") or conn.execute(
            "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (identity,)).fetchone():
        return
    kind, stream, subject = metadata["thread_subject"]
    if kind == "thread_event" and identity.startswith(ASSIGNMENT):
        # The subject points to the binding event, even for a later recovery.
        event = conn.execute("SELECT thread_id FROM v2_thread_events WHERE sequence=?", (subject,)).fetchone()
        if not event:
            return
        base = f"{ASSIGNMENT}{event[0]}:{subject}"
        if incident_id(conn, base) == identity:
            advance(conn, base)
        return
    lane = open_accountable_lane_conn(conn, subject)
    if kind == "lane" and lane and lane["stream_id"] == stream:
        base, current = _incident(conn, lane)
        if current == identity:  # A staffed sweep or replacement may already have won.
            advance(conn, base)


async def tick(ledger):
    def has_work(conn):
        return next(_changes(conn, ledger.composite_stream, desk_recipient(conn, ledger.composite)), None)

    def schedule(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            desk = desk_recipient(conn, ledger.composite)
            for identity, lane, recovered in _changes(conn, ledger.composite_stream, desk):
                if recovered:
                    advance(conn, identity)
                else:
                    thread_subscription.notify(conn, identity, ("lane", ledger.composite_stream, lane["accountable_thread_id"]),
                                               desk, _body(lane), kind="thread_delivery",
                                               event=("notice", "lane_vacancy"), path="work_lane")

    if await ledger.store.read_feature(has_work):
        await ledger.write(schedule)


def check_input(ledger, owner, conn, tell_id, delivery):
    """Recheck vacancy at the durable pre-input boundary."""
    from outbound_notices import ensure_notice_marker
    from sessions import VerbError
    from thread_work_notice import MISSING, STALE, _notice

    notice = _notice(conn, tell_id)
    if (not ledger or not ledger.available or not notice or notice["lease_owner"] != owner
            or notice["delivered_at"] or notice["terminal_at"] or notice["tell_id"] != tell_id):
        raise VerbError(STALE, STALE, phase="not_started")
    metadata = json.loads(notice["metadata"])
    if metadata.get("thread_work_prepared") or conn.execute(
            "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)).fetchone():
        raise VerbError(MISSING, MISSING, phase="not_started")
    kind, stream, thread_id = metadata["thread_subject"]
    lane = open_accountable_lane_conn(conn, thread_id)
    target = delivery["to_stream_id"], delivery["notification_answer_generation"]
    if (kind != "lane" or lane is None or stream != ledger.composite_stream or lane["stream_id"] != stream
            or lane_executor_conn(conn, lane, retained=True)
            or _incident(conn, lane)[1] != tell_id or target != desk_recipient(conn, ledger.composite)
            or ensure_notice_marker(tell_id, _body(lane)) != notice["body"]):
        raise VerbError(STALE, STALE, phase="not_started")
    conn.execute("""UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.thread_work_prepared',1)
        WHERE notice_id=?""", (tell_id,))
