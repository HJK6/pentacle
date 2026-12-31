"""Wake one current assignee from durable pending work. No second dispatch queue."""

import json
from datetime import datetime
from time import time

from thread_reply_duty import UNANSWERED_AFTER_SECONDS

from store_assistant_binding import _seat_conn
from store_routing import thread_route_id
import thread_composite
import thread_direct
import thread_duties
import thread_leads
import thread_record
import thread_registry
import thread_replace
import thread_staffing
import thread_subscription
import thread_work
import thread_tags as tags
import work_lane_vacancy

WORK = "thread-work:"
HELP = "thread-help:"
RESULT = "home-question:"
ASSIGNMENT = work_lane_vacancy.ASSIGNMENT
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


def _decision(conn, ledger, row, scan):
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
    if any(thread_duties.taken(conn, ledger.composite_stream, source, "operator_message", key) for source in {thread, effective}):
        return  # It passed to the desk at a finish and stays there. No agent may answer it.
    token = thread_route_id(key).removeprefix("thread-route-") + ":"

    def escalate(reason, episode):
        desk = thread_subscription._desk_recipient(conn, ledger.composite)
        # Keep the decision even without a desk. In particular, a refusal
        # must still reach terminal settlement when the desk is offline.
        action = ("Stop. Do not reroute this request." if reason == SECURITY else
                  "Review pending work and prior results before assigning a successor.")
        return HELP + token + str(episode), desk, f"Thread {thread} request {key} ({reason}). {action}"

    if row["error_code"] == SECURITY:
        return escalate(SECURITY, "security")
    if current["state"] != "open" or thread_replace.pending(conn, effective):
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
    # Independent of which pending request happened to be scanned first,
    # the staffing sweep owns one alert for the whole binding incident.
    if not lead or scan.problem(lead):
        return
    sequence = lead["assignment_sequence"]
    recipient = lead["stream_id"], lead["generation"]
    seat = _seat_conn(conn, recipient[0])
    if not seat or seat["pane_status"] != "pane_alive":
        return escalate("assignment_unavailable", sequence)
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
                    return escalate("unanswered", sequence)
        elif not previous["terminal_at"] and not previous["delivered_at"] and (
                previous["lease_owner"] or metadata.get("thread_work_prepared") or conn.execute(
                    "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?", (previous["tell_id"],)).fetchone()):
            return
    body = (f"Pending thread work. Check prior results before continuing any consequential action.\n"
            f"agent-orch thread-ledger thread read {thread} {key} --assignment-sequence {sequence} --json\n"
            "Use the returned dispatch_id to publish the final answer. For a temporary wake, "
            "include --stay-active-reason only if further work requires it.\n"
            f'agent-orch thread-ledger thread answer {thread} {key} --assignment-sequence {sequence} '
            '--dispatch-id "$dispatch_id" --message "$answer"')
    return identity, recipient, body


def schedule(conn, ledger, row, scan=None):
    decision = _decision(conn, ledger, row, scan or thread_staffing.Scan(conn, ledger))
    if not decision:
        return
    identity, recipient, body = decision
    if not recipient or _notice(conn, identity):
        return
    subject = ("operator_message", row["stream_id"], row["input_request_id"])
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
            scan = thread_staffing.Scan(conn, ledger)
            for step in scan.changes():
                step()
            last = conn.execute("""SELECT position,reply_state FROM v2_thread_filing_state
                WHERE source=? AND subject_stream=? AND subject_id=''""", (CURSOR, ledger.composite_stream)).fetchone()
            start, stop = last or (0, conn.execute(f"SELECT max(event_id) {pending}").fetchone()[0])
            rows = conn.execute(f"""SELECT {FIELDS} {pending} AND event_id>? AND event_id<=?
                ORDER BY event_id LIMIT ?""", (start, stop, PAGE + 1)).fetchall()
            for row in rows[:PAGE]:
                schedule(conn, ledger, row, scan)
            if len(rows) > PAGE:
                conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,reply_state,position)
                    VALUES (?,?,?,?) ON CONFLICT(source,subject_stream,subject_id) DO UPDATE
                    SET reply_state=excluded.reply_state,position=excluded.position""",
                    (CURSOR, ledger.composite_stream, stop, rows[PAGE - 1]["event_id"]))
            elif last:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=? AND subject_stream=?",
                             (CURSOR, ledger.composite_stream))

    def has_work(conn):
        return (conn.execute(f"SELECT 1 {pending} LIMIT 1").fetchone()
                or next(thread_staffing.Scan(conn, ledger).changes(), None))

    await thread_staffing.retry(ledger)
    if await ledger.store.read_feature(has_work):
        await ledger.write(visit)


def owns(identity):
    return identity.startswith((WORK, HELP, RESULT))


STALE = "thread_work_superseded"
MISSING = "thread_work_proof_missing"
STOPS = SECURITY_CODES | {STALE, MISSING}


def record_stop(conn, notice, code):
    # Use only typed refusal evidence, never a provider error string. Latch
    # on the pending source in the same transaction as terminal settlement.
    if code == STALE:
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
    scan = thread_staffing.Scan(conn, ledger)
    if tell_id.startswith(RESULT):
        import home_results
        decision = home_results.due_question(conn, ledger, key, tell_id)
    elif tell_id.startswith(ASSIGNMENT):
        event = conn.execute("SELECT thread_id FROM v2_thread_events WHERE sequence=?", (key,)).fetchone()
        decision = event and scan.notice(event[0])
    else:
        row = conn.execute(f"""SELECT {FIELDS} FROM {TABLE}
            WHERE route_id=? AND stream_id=? AND input_request_id=? AND {thread_record.OUTSTANDING}""",
            (thread_route_id(key), stream, key)).fetchone()
        decision = row and _decision(conn, ledger, row, scan)
    target = delivery["to_stream_id"], delivery["notification_answer_generation"]
    if (not decision or decision[:2] != (tell_id, target)
            or ensure_notice_marker(tell_id, decision[2]) != notice["body"]):
        code = SECURITY if decision and decision[0].endswith(":security") else STALE
        raise VerbError(code, code, phase="not_started")
    conn.execute("""UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.thread_work_prepared',1)
        WHERE notice_id=?""", (tell_id,))
