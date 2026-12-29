"""Custody of the original child-ready notice. Copies have their own dispatch rules."""
import json
import time

from sessions import VerbError


def input_pending(row, metadata):
    """Legacy reports can lose their tell receipt but still await proof at the original seat."""
    state = metadata.get("report_input")
    return state == "reserved" or (state is None and row["last_error"] == "submission_proof_pending")


def reserve(row, conn, tell_id, delivery):
    """Called inside the tell insert, after staging and before the first possible paste."""
    import store_lifecycle_authority as authority
    from store_assistant_binding import front_desk_aliases_conn
    from store_watch_wake import _live

    target = row["recipient_stream_id"]
    generation = delivery.get("notification_answer_generation")
    if (delivery["to_stream_id"] != target or not generation or not _live(conn, target, generation)
            or conn.execute("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)).fetchone()):
        raise VerbError("report_attempt_stale", "Parent or receipt changed during staging")
    # A former desk can still be a live pane. Only an unreserved notice can
    # follow a desk move, via the existing claim-time routing decision.
    desk = authority.configured(conn)
    if target in front_desk_aliases_conn(conn, desk):
        principal = authority.front_desk_principal(conn, desk)
        if not principal or (principal["stream_id"], principal["session_generation"]) != (target, generation):
            raise VerbError("report_attempt_stale", "Original report recipient is no longer the front desk")
    # Attempts may be refunded on a hold. Compare the claim token as well as the count.
    changed = conn.execute("""UPDATE v2_outbound_notices SET metadata=json_set(
            metadata,'$.report_input','reserved','$.report_reserved_at',?)
        WHERE notice_id=? AND tell_id=? AND recipient_stream_id=? AND kind='thread_delivery'
        AND lease_owner=? AND attempts=? AND lease_until>? AND terminal_at IS NULL AND delivered_at IS NULL
        AND metadata=? AND json_extract(metadata,'$.root_generation')=?
        AND json_extract(metadata,'$.report_input')='unreserved'""",
        (time.time(), row["notice_id"], tell_id, target, row["lease_owner"], row["attempts"], time.time(),
         row["metadata"], generation))
    if not changed.rowcount:
        raise VerbError("report_attempt_stale", "Report claim changed during staging")


# Leave a minute for the existing digest poll. Tell creation marks possible input;
# report creation can precede it by an arbitrarily long intentional hold.
WARN_AFTER_S = 120
WARNING_PREFIX = "report-unconfirmed:"


def uncertain(conn, now, *, unqueued=False):
    """The audit already lists terminal history. A digest still owes an
    unresolved warning when a long pre-input hold consumed the settle window.
    Only legacy attempts with pending or settled proof can use creation time
    in the absence of both clocks. An intent or a hold alone is insufficient.
    """
    return conn.execute("""SELECT n.notice_id,n.kind,n.recipient_stream_id,n.attempts,n.created_at,
            n.terminal_at,n.terminal_reason,'parent report delivery unconfirmed' AS last_error
        FROM v2_outbound_notices n LEFT JOIN v2_tell_deliveries t ON t.tell_id=n.tell_id
        WHERE n.delivered_at IS NULL AND n.kind='thread_delivery'
          AND (n.terminal_at IS NULL OR (:digest AND n.terminal_reason LIKE 'unproved_after_deadline%'))
          AND json_extract(n.metadata,'$.late_proof') IS NULL
          AND n.notice_id=n.tell_id AND n.notice_id GLOB 'child-report-ready-v2-*'
          AND json_extract(n.metadata,'$.report_id') IS NOT NULL
          AND coalesce(t.created_at, json_extract(n.metadata,'$.report_reserved_at'),
                CASE WHEN n.attempts>0 AND json_extract(n.metadata,'$.report_input') IS NULL
                  AND (n.last_error='submission_proof_pending' OR n.terminal_reason LIKE 'unproved_after_deadline%')
                THEN CAST(strftime('%s',n.created_at) AS INTEGER) END) <= :cutoff
          AND (t.tell_id IS NULL OR (json_extract(t.reply,'$.reply.submission_confirmed')=0
            AND json_extract(t.reply,'$.delivery.to_stream_id')=n.recipient_stream_id
            AND json_extract(t.reply,'$.delivery.notification_answer_generation')=json_extract(n.metadata,'$.root_generation')))
          AND (:digest=0 OR NOT EXISTS (SELECT 1 FROM v2_outbound_notices w WHERE w.notice_id=:prefix || n.notice_id))
        ORDER BY n.created_at""", {"cutoff": now - WARN_AFTER_S, "digest": unqueued, "prefix": WARNING_PREFIX})


def enqueue_warnings(conn, binding, now):
    from front_desk_digest import HELD_KIND
    from store_routing import _insert_outbound_notice_conn

    target, generation = binding
    # The digest writer owns the transaction and rechecks the binding.
    for row in uncertain(conn, now, unqueued=True).fetchall():
        notice = row["notice_id"]
        key = WARNING_PREFIX + notice
        _insert_outbound_notice_conn(conn, notice_id=key, tell_id=key, dedupe_key=key,
            kind=HELD_KIND, recipient_stream_id=target,
            body=f"Report notice {notice} to {row['recipient_stream_id']} is unconfirmed. Check the original report before acting.",
            metadata={"root_generation": generation, "report_warning": notice})


def withdraw(conn, tell_id):
    """Proof owns this transaction. Retire only an unattempted batch and free its other members."""
    from datetime import datetime
    from front_desk_digest import FrontDeskDigest
    from v2_runtime import iso_now

    key = WARNING_PREFIX + tell_id
    warning = conn.execute("SELECT metadata FROM v2_outbound_notices WHERE notice_id=? "
                           "AND (terminal_at IS NULL OR terminal_reason='folded_into_digest')", (key,)).fetchone()
    if warning is None:
        return
    metadata = json.loads(warning[0])
    batch = metadata.get("reserved_into_notice_id") or metadata.get("folded_into_notice_id")
    stamp = iso_now()
    if batch:
        draft = conn.execute("SELECT created_at,metadata FROM v2_outbound_notices WHERE notice_id=? "
                             "AND kind='lane_digest' AND delivered_at IS NULL AND terminal_at IS NULL", (batch,)).fetchone()
        if (draft is None or conn.execute("SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (batch,)).fetchone()
                or batch in FrontDeskDigest._attempts(conn, datetime.fromisoformat(draft[0]).timestamp() - 1)):
            return
        conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='report_warning_withdrawn',"
                     "lease_owner=NULL,lease_until=NULL WHERE notice_id=?", (stamp, batch))
        conn.executemany("""UPDATE v2_outbound_notices SET terminal_at=NULL,terminal_reason=NULL,
            metadata=json_remove(metadata,'$.reserved_into_notice_id','$.folded_into_notice_id')
            WHERE notice_id=? AND delivered_at IS NULL AND (
                (terminal_at IS NULL AND json_extract(metadata,'$.reserved_into_notice_id')=?) OR
                (terminal_reason='folded_into_digest' AND json_extract(metadata,'$.folded_into_notice_id')=?))""",
            [(member, batch, batch) for member in json.loads(draft[1])["member_notice_ids"]])
    conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='report_warning_withdrawn' "
                 "WHERE notice_id=?", (stamp, key))


def check_digest(row, conn, tell_id, delivery):
    """A deadline batch already staged must also lose to a withdrawal."""
    live = conn.execute("""SELECT 1 FROM v2_outbound_notices WHERE notice_id=? AND tell_id=?
        AND lease_owner=? AND attempts=? AND lease_until>? AND terminal_at IS NULL AND delivered_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?)""",
        (row["notice_id"], tell_id, row["lease_owner"], row["attempts"], time.time(), tell_id)).fetchone()
    if not live:
        raise VerbError("report_attempt_stale", "Digest changed during staging")
