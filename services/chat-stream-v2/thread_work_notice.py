"""Wake one current assignee from durable pending work. No second dispatch queue."""

import json
from datetime import datetime
from time import time

from thread_reply_duty import UNANSWERED_AFTER_SECONDS

from store_assistant_binding import _seat_conn
from store_routing import thread_route_id
import store_work_lanes
import thread_composite
import thread_direct
import thread_leads
import thread_record
import thread_registry
import thread_subscription
import thread_work
import thread_tags as tags

WORK = "thread-work:"
HELP = "thread-help:"
ASSIGNMENT = HELP + "assignment:"
SECURITY = "thread_work_security_refused"
SECURITY_CODES = frozenset({SECURITY, "thread_public_append_unauthorized", "thread_direct_unauthorized",
                            "thread_ledger_unauthorized"})
PAGE = 16
CURSOR = "thread_work_scan"
FIELDS = "stream_id,input_request_id,event_id,error_code"
TABLE = tags.ROUTE_TABLE


def _notice(conn, identity):
    return conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (identity,)).fetchone()


def _work_id(key, sequence):
    return WORK + thread_route_id(key).removeprefix("thread-route-") + f":{sequence:020d}"


def authorized_attempt(conn, thread, key, assignment):
    """The tell crossed its durable input fence for this request and recipient."""
    row = _notice(conn, _work_id(key, assignment["assignment_sequence"]))
    if not row or row["recipient_stream_id"] != assignment["stream_id"]:
        return False
    meta = json.loads(row["metadata"])
    return (meta.get("thread_work_prepared") == 1
            and meta.get("thread_subject") == ["operator_message", "thread:" + thread, key]
            and meta.get("root_generation") == assignment["generation"])


def _decision(conn, ledger, row):
    """Compute the only admissible notice, both on scan and at the tell boundary."""
    thread = row["stream_id"].removeprefix("thread:")
    key = row["input_request_id"]
    if not tags.THREAD_ID.fullmatch(thread) or not isinstance(key, str) or not thread_direct.KEY.fullmatch(key):
        return
    assigned, _ = thread_work.owner(conn, thread, "request:" + key)
    effective = thread_registry.canonical_thread_id(conn, assigned)
    current = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?",
                           (ledger.composite_stream, effective)).fetchone()
    if not current or current["state"] not in {"open", "parked"}:
        return
    token = thread_route_id(key).removeprefix("thread-route-") + ":"

    def escalate(reason, episode):
        desk = thread_subscription._desk_recipient(conn, ledger.composite, filing_required=False)
        if reason in {"no_assignment", "assignment_lost"}:
            if store_work_lanes.open_accountable_lane_conn(conn, effective):
                return None
            # The incident belongs to the binding event, not whichever request
            # happened to reach the scan first.
            identity = f"{ASSIGNMENT}{effective}:{episode}"
            return identity, desk, (
                f"Thread {effective} needs an assignee. Check the assignment and arrange a successor. "
                "The successor must read pending requests and verify prior results before continuing.\n"
                f"agent-orch thread-ledger thread show {effective} --json")
        # Keep the decision even without a desk. In particular, a refusal
        # must still reach terminal settlement when the desk is offline.
        action = ("Stop. Do not reroute this request." if reason == SECURITY else
                  "Review pending work and prior results before assigning a successor.")
        return HELP + token + str(episode), desk, f"Thread {thread} request {key} ({reason}). {action}"

    if row["error_code"] == SECURITY:
        return escalate(SECURITY, "security")
    if current["state"] != "open":
        return
    try:
        thread_registry.require_enabled(conn)
        thread_composite._sources(conn, ledger, thread)
        if assigned != thread:
            thread_composite._sources(conn, ledger, assigned)
    except ValueError as exc:
        if str(exc) == "thread_public_append_unauthorized":
            conn.execute(f"UPDATE {TABLE} SET error_code=? WHERE route_id=? AND {thread_record.OUTSTANDING}",
                         (SECURITY, thread_route_id(key)))
            return escalate(SECURITY, "security")
        return escalate("audience_unavailable", "audience")
    try:
        lead = thread_leads.current_assignment(conn, thread, key)
    except thread_leads.ThreadLeadError:
        return escalate("assignment_unavailable", "binding")
    if not lead:
        episode = conn.execute("""SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?
            AND operation IN ('opened','lead_cleared','reopened','merge_undo_open')""", (effective,)).fetchone()[0]
        return escalate("no_assignment", episode)
    sequence = lead["assignment_sequence"]
    recipient = lead["stream_id"], lead["generation"]
    seat = _seat_conn(conn, recipient[0]) if thread_leads.seat_active(conn, *recipient) else None
    if not seat or seat["pane_status"] != "pane_alive" or seat.get("presumed_dead_at") or seat.get("offline_since_ts"):
        binding = thread_leads.current_assignment(conn, effective)
        return escalate("assignment_lost", binding["assignment_sequence"])
    if seat["provider"] not in {"claude", "codex"}:
        return escalate("provider_unavailable", sequence)
    identity = _work_id(key, sequence)
    # Zero-padded assignment sequences make the newest intent an indexed
    # seek. The outbound owner must settle a possible input before a new wake.
    previous = conn.execute("""SELECT * FROM v2_outbound_notices WHERE notice_id GLOB ?
        ORDER BY notice_id DESC LIMIT 1""", (WORK + token + "*",)).fetchone()
    if previous:
        metadata = json.loads(previous["metadata"])
        if previous["notice_id"] == identity:
            if previous["terminal_at"]:
                from account_pool_control import POOL_ERRORS
                code = metadata.get("terminal_transport_code")
                return escalate("provider_unavailable" if code in POOL_ERRORS else "delivery_failed", sequence)
            if previous["delivered_at"]:
                try:
                    delivered = datetime.fromisoformat(previous["delivered_at"]).timestamp()
                except (TypeError, ValueError, OverflowError, OSError):
                    return escalate("delivery_time_unavailable", sequence)
                if time() - delivered >= UNANSWERED_AFTER_SECONDS:
                    # Old escalations used the sequence in the id. Reuse the
                    # first exact envelope for this purpose across reassignments.
                    from outbound_notices import ensure_notice_marker
                    decision = escalate("unanswered", sequence)
                    for prior in conn.execute("""SELECT notice_id,body FROM v2_outbound_notices
                            WHERE notice_id GLOB ? ORDER BY rowid""", (HELP + token + "*",)):
                        if prior["body"] == ensure_notice_marker(prior["notice_id"], decision[2]):
                            return prior["notice_id"], decision[1], decision[2]
                    return decision
        elif not previous["terminal_at"] and not previous["delivered_at"] and (
                previous["lease_owner"] or metadata.get("thread_work_prepared") or conn.execute(
                    "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (previous["tell_id"],)).fetchone()):
            return
    # check_input compares these exact bytes on either side of a deploy, so a
    # queued wake would be superseded and escalated by any edit. Teach new
    # answer options through the read result or the docs, never this text.
    body = (f"Pending thread work. Check prior results before continuing any consequential action.\n"
            f"agent-orch thread-ledger thread read {thread} {key} --assignment-sequence {sequence} --json\n"
            "Use the returned dispatch_id to publish the final answer. For a temporary wake, "
            "include --stay-active-reason only if further work requires it.\n"
            f'agent-orch thread-ledger thread answer {thread} {key} --assignment-sequence {sequence} '
            '--dispatch-id "$dispatch_id" --message "$answer"')
    return identity, recipient, body


def _schedule(conn, ledger, row):
    decision = _decision(conn, ledger, row)
    if not decision:
        return
    identity, recipient, body = decision
    if not recipient:
        return
    if prior := _notice(conn, identity):
        # A transfer can supersede the desk escalation before input. Only
        # the typed pre-input refusal permits returning the same claim.
        if identity.startswith(HELP) and prior["terminal_reason"] == STALE:
            from answer_notices import _project
            meta = json.loads(prior["metadata"])
            reset = conn.execute("""UPDATE v2_outbound_notices SET terminal_at=NULL,terminal_reason=NULL,
                attempts=0,next_attempt_at=0,last_error=NULL,next_action=NULL
                WHERE notice_id=? AND lease_owner IS NULL AND delivered_at IS NULL
                AND json_extract(metadata,'$.terminal_transport_code')=?
                AND json_extract(metadata,'$.thread_work_prepared') IS NULL AND NOT EXISTS
                (SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?)""", (identity, STALE, identity))
            if reset.rowcount:
                meta.pop("terminal_transport_code")
                _project(conn, identity, "thread_delivery", recipient, body, meta, existing=prior)
        return
    subject = (("thread_event", "", identity.rsplit(":", 1)[1]) if identity.startswith(ASSIGNMENT)
               else ("operator_message", row["stream_id"], row["input_request_id"]))
    thread_subscription.notify(conn, identity, subject, recipient, body, kind="thread_delivery",
                               event=(subject[0], ""), path="thread_work")


def initialize(conn):
    # The per-thread pending index cannot seek globally by commit order.
    conn.execute(f"""CREATE INDEX IF NOT EXISTS idx_thread_work_due ON {TABLE}(event_id)
        WHERE {thread_record.OUTSTANDING}""")


async def tick(ledger):
    # Freeze each pass at its newest pending commit. Continuous arrivals
    # cannot prevent a revisit of earlier work after a change of assignment.
    pending = f"FROM {TABLE} INDEXED BY idx_thread_work_due WHERE {thread_record.OUTSTANDING}"

    def visit(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            last = conn.execute("""SELECT position,reply_state FROM v2_thread_filing_state
                WHERE source=? AND subject_stream=? AND subject_id=''""", (CURSOR, ledger.composite_stream)).fetchone()
            start, stop = last or (0, conn.execute(f"SELECT max(event_id) {pending}").fetchone()[0])
            rows = conn.execute(f"""SELECT {FIELDS} {pending} AND event_id>? AND event_id<=?
                ORDER BY event_id LIMIT ?""", (start, stop, PAGE + 1)).fetchall()
            for row in rows[:PAGE]:
                _schedule(conn, ledger, row)
            if len(rows) > PAGE:
                conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,reply_state,position)
                    VALUES (?,?,?,?) ON CONFLICT(source,subject_stream,subject_id) DO UPDATE
                    SET reply_state=excluded.reply_state,position=excluded.position""",
                    (CURSOR, ledger.composite_stream, stop, rows[PAGE - 1]["event_id"]))
            elif last:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=? AND subject_stream=?",
                             (CURSOR, ledger.composite_stream))

    if await ledger.store.read_feature(lambda conn: conn.execute(f"SELECT 1 {pending} LIMIT 1").fetchone()):
        await ledger.write(visit)


def owns(identity):
    return identity.startswith((WORK, HELP))


STALE = "thread_work_superseded"
MISSING = "thread_work_proof_missing"
STOPS = SECURITY_CODES | {STALE, MISSING}


def record_stop(conn, notice, code):
    # Use only typed refusal evidence, never a provider error string. Latch
    # on the pending source in the same transaction as terminal settlement.
    if code == STALE:
        import work_lane_vacancy
        work_lane_vacancy.record_superseded(conn, notice)
    elif code in SECURITY_CODES and notice["notice_id"].startswith(WORK):
        _, stream, key = json.loads(notice["metadata"])["thread_subject"]
        conn.execute(f"""UPDATE {TABLE} SET error_code=? WHERE route_id=? AND stream_id=?
            AND input_request_id=? AND {thread_record.OUTSTANDING}""",
            (SECURITY, thread_route_id(key), stream, key))


def check_input(ledger, owner, conn, tell_id, delivery):
    """Run under BEGIN IMMEDIATE with the existing, durable pre-input tell row."""
    from sessions import VerbError
    from outbound_notices import ensure_notice_marker

    notice = _notice(conn, tell_id)
    if (not ledger or not ledger.available or not notice or notice["lease_owner"] != owner
            or notice["delivered_at"] or notice["terminal_at"] or notice["tell_id"] != tell_id):
        raise VerbError(STALE, STALE, phase="not_started")
    meta = json.loads(notice["metadata"])
    if meta.get("thread_work_prepared") or conn.execute(
            "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (tell_id,)).fetchone():
        raise VerbError(MISSING, MISSING, phase="not_started")
    _, stream, key = meta["thread_subject"]
    if tell_id.startswith(ASSIGNMENT):
        # Any remaining request sustains this incident, even when the first
        # one was answered while its desk alert was waiting for delivery.
        event = conn.execute("SELECT thread_id FROM v2_thread_events WHERE sequence=?", (key,)).fetchone()
        sources = thread_registry.thread_source_ids(conn, event[0]) if event else []
        rows = thread_record.pending_rows(conn, sources, 0, 1, skip_stop=True)
        row = rows[0] if rows else None
    else:
        row = conn.execute(f"""SELECT {FIELDS} FROM {TABLE}
            WHERE route_id=? AND stream_id=? AND input_request_id=? AND {thread_record.OUTSTANDING}""",
            (thread_route_id(key), stream, key)).fetchone()
    decision = row and _decision(conn, ledger, row)
    target = delivery["to_stream_id"], delivery["notification_answer_generation"]
    if (not decision or decision[:2] != (tell_id, target)
            or ensure_notice_marker(tell_id, decision[2]) != notice["body"]):
        code = SECURITY if decision and decision[0].endswith(":security") else STALE
        raise VerbError(code, code, phase="not_started")
    conn.execute("""UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.thread_work_prepared',1)
        WHERE notice_id=?""", (tell_id,))
