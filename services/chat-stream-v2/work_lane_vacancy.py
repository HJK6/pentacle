"""One durable desk notice per vacant lane staffing incident."""

from functools import partial
import json

from store_work_lanes import lane_executor_conn, open_accountable_lane_conn
import thread_subscription

PREFIX = "thread-help:lane-vacancy:"
desk_recipient = partial(thread_subscription._desk_recipient, filing_required=False)


def _incident(conn, lane):
    if lane_executor_conn(conn, lane, retained=True):
        return None
    # Clear and park end this assignment. Neither starts a second incident
    # if the assignment had already been lost.
    sequence = conn.execute("""SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?
        AND operation IN ('opened','lead_set')""", (lane["accountable_thread_id"],)).fetchone()[0]
    if sequence is not None:
        return f"{PREFIX}{lane['lane_id']}:{sequence}"


def _body(lane):
    return (f"Work lane {lane['lane_id']} needs an executor. Assign a qualified lead to its accountable thread. "
            "The successor should check the recorded work and prior results before continuing.\n"
            f"agent-orch work-lane show {lane['lane_id']} --composite-stream-id {lane['stream_id']} --json")


def _missing(conn, stream):
    for lane in conn.execute("""SELECT * FROM v2_assistant_composite_lanes
        WHERE stream_id=? AND accountable_thread_id IS NOT NULL
        AND work_state IN ('active','paused','blocked') ORDER BY lane_id""", (stream,)):
        identity = _incident(conn, lane)
        if identity and not conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (identity,)).fetchone():
            yield identity, lane


async def tick(ledger):
    def has_work(conn):
        return (desk_recipient(conn, ledger.composite)
                and next(_missing(conn, ledger.composite_stream), None))

    def schedule(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            desk = desk_recipient(conn, ledger.composite)
            if desk:
                for identity, lane in _missing(conn, ledger.composite_stream):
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
            or _incident(conn, lane) != tell_id or target != desk_recipient(conn, ledger.composite)
            or ensure_notice_marker(tell_id, _body(lane)) != notice["body"]):
        raise VerbError(STALE, STALE, phase="not_started")
    conn.execute("""UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.thread_work_prepared',1)
        WHERE notice_id=?""", (tell_id,))
