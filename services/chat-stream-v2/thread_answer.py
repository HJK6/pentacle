"""Read and settle one saved request under the current thread assignment."""

import json

import thread_composite as composite
import thread_direct
import thread_lead_publish as publish
import thread_leads
import thread_lifecycle
import thread_record as record
import thread_registry as registry
import thread_tags as tags
import thread_work
import thread_work_notice

READ = "thread.read.v2"
ANSWER = "thread.answer.v2"
STOP = "thread_work_security_refused"


def _source(conn, ledger, identity, key):
    composite._sources(conn, ledger, identity)
    assigned, _ = thread_work.owner(conn, identity, "request:" + key)
    if assigned != identity:
        composite._sources(conn, ledger, assigned)
    source = composite.ThreadSource(ledger, identity, key)
    saved = record.lookup(conn, key)
    if (not saved or saved["stream_id"] != source.stream or saved["dispatch_id"] != source.route_id
            or saved["input_request_id"] != key or saved["input_identity"] != key):
        raise ValueError("thread_request_not_found")
    return source, saved, assigned


def _request(conn, ledger, args, auth, *, final=False):
    writer = publish.writer(auth)
    fields = ("dispatch_id", "state", "message", "stay_active_reason") if final else ("limit", "after_key")
    identity, request = record._fields(args, "original_request_id", "assignment_sequence", *fields)
    key = thread_direct._key(args.get("original_request_id"))
    sequence = args.get("assignment_sequence")
    if request == key or type(sequence) is not int or not 0 < sequence <= record.SAFE_INTEGER:
        raise ValueError("thread_request_invalid")
    registry.require_enabled(conn)
    assignment = thread_leads.current_assignment(conn, identity, key, settling=final)
    if assignment != dict(writer, assignment_sequence=sequence) or not thread_leads.seat_active(conn, **writer):
        raise ValueError("thread_lead_unverified")
    source, saved, assigned = _source(conn, ledger, identity, key)
    if saved["error_code"] == STOP:
        raise ValueError(STOP)
    if saved["error_code"] == "dropped" or (not final and saved["answered_by_event_id"] is not None):
        raise ValueError("thread_request_settled")
    if final and saved["answered_by_event_id"] is None:
        effective = registry.canonical_thread_id(conn, assigned)
        if (thread_lifecycle.scheduled_deferral(conn, effective)
                and not thread_work_notice.authorized_attempt(conn, identity, key, assignment)):
            raise ValueError("thread_lead_unverified")
    result = dict(thread_id=identity, request_id=request, original_request_id=key,
                  assignment_sequence=sequence, dispatch_id=source.route_id)
    return source, saved, assignment, result, assigned


def confirm(conn, ledger, args, auth, entries):
    _request(conn, ledger, args, auth)
    # A stop may also have landed on a different request in this history page.
    for row in entries:
        if row["subject_kind"] == "operator_message" and conn.execute(
                f"SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=? AND error_code=?",
                (row["subject_stream"], row["subject_id"], STOP)).fetchone():
            raise ValueError("thread_ledger_source_unavailable")


def read(conn, ledger, args, auth):
    from server import WS_MAX_SIZE
    from thread_ledger import enrich_timeline, timeline_key, timeline_rows

    source, saved, assignment, result, assigned = _request(conn, ledger, args, auth)
    limit = args.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("thread_limit_invalid")
    if not composite._admission_proven(conn, saved, source):
        raise ValueError("thread_ledger_source_unavailable")
    rows = timeline_rows(conn, ("thread", assigned), limit=limit, after_key=args.get("after_key"),
                         actor=assignment["stream_id"], work=True)
    enrich_timeline(conn, ledger, rows, assigned, "seat", auth, True, byte_budget=WS_MAX_SIZE)
    return dict(result, state="saved", input=saved["body"], entries=rows, **record.media(conn, saved),
                next_key=timeline_key(rows[-1]) if rows else None)


def _drop(conn, ledger, args, auth):
    actor = record.operator(ledger, auth)
    identity, request = record._fields(args, "original_request_id", "dispatch_id", "state", "reason")
    key = thread_direct._key(args.get("original_request_id"))
    if request == key:
        raise ValueError("thread_request_invalid")
    reason = record.text(args.get("reason")).strip()
    registry.require_enabled(conn)
    source, saved, _ = _source(conn, ledger, identity, key)
    if args.get("dispatch_id") != source.route_id:
        raise ValueError("thread_reply_invalid")
    if not composite._admission_proven(conn, saved, source):
        raise ValueError("thread_ledger_source_unavailable")

    result = dict(thread_id=identity, request_id=request, original_request_id=key,
                  dispatch_id=source.route_id, state="dropped")
    args = dict(args, reason=reason)
    if thread_lifecycle.replay(conn, identity, ANSWER, args, actor, None):
        return dict(result, duplicate=True)
    changed = conn.execute(f"""UPDATE {tags.ROUTE_TABLE} SET error_code='dropped',updated_at=?
        WHERE route_id=? AND {record.OUTSTANDING} AND error_code=?""", (tags.timestamp(), source.route_id, STOP))
    if changed.rowcount != 1:
        raise ValueError("thread_work_not_stopped")
    thread_lifecycle._write(conn, identity, "work_dropped", dict(result, reason=reason), actor, None,
                            action=ANSWER, args=args)
    record.settle_wake(conn, identity, saved["event_id"], actor, None)
    return dict(result, duplicate=False)


def answer(conn, ledger, args, auth):
    if args.get("state") == "dropped":
        return _drop(conn, ledger, args, auth)
    source, saved, assignment, result, assigned = _request(conn, ledger, args, auth, final=True)
    if args.get("state") != "final" or args.get("dispatch_id") != source.route_id:
        raise ValueError("thread_reply_invalid")
    message = record.text(args.get("message"))
    reason = args.get("stay_active_reason", "")
    if not isinstance(reason, str):
        raise ValueError("thread_reply_invalid")
    reason = record.text(reason.strip()) if reason.strip() else None
    if not composite._admission_proven(conn, saved, source):
        raise ValueError("thread_ledger_source_unavailable")
    key = "thread-answer-" + source.route_id
    if saved["answered_by_event_id"] is not None:
        # Retention may have moved the answer event out of the live tail.
        prior = conn.execute(f"""SELECT canonical_payload_json FROM {tags.PUBLICATION_TABLE}
            WHERE publication_key=? AND stream_id=? AND dispatch_id=? AND reply_to_message_id=?
              AND event_id=?""",
            (key, source.stream, source.route_id, source.key, saved["answered_by_event_id"])).fetchone()
        payload = json.loads(prior[0]) if prior else {}
        if (payload.get("published_by") != assignment or payload.get("message") != message
                or payload.get("response_state") != "final" or payload.get("stay_active_reason") != reason):
            raise ValueError("thread_reply_conflict")
        return dict(result, state="answered", publication_key=key, event_id=saved["answered_by_event_id"], duplicate=True)

    thread = conn.execute(registry.CURRENT + " AND t.thread_id=?", (source.composite, source.identity)).fetchone()
    effective = registry.canonical_thread_id(conn, assigned)
    current = thread if effective == source.identity else conn.execute(
        registry.CURRENT + " AND t.thread_id=?", (source.composite, effective)).fetchone()
    if not thread or not current or (current["state"] != "open"
                                    and not thread_lifecycle.scheduled_deferral(conn, effective)):
        raise ValueError("thread_transition_invalid")
    stored = publish.record(conn, stream=source.stream, thread=thread, writer=assignment, key=key,
                            message=message, dispatch_id=source.route_id, message_id=source.key,
                            state="final", destination=source, stay_active_reason=reason)
    if stored["duplicate"]:
        raise ValueError("thread_reply_conflict")
    # An answer belongs with its original request after Undo. An independent
    # post to the combined timeline still belongs to the destination.
    tags.apply_tag(conn, tags.publication_entry(conn, stored, event=stored["event"]),
                   ("thread", source.identity), "add", origin="publish", actor=assignment["stream_id"],
                   generation=assignment["generation"], preserve_source=True)
    changed = conn.execute(f"""UPDATE {tags.ROUTE_TABLE} SET answered_by_event_id=?,updated_at=?
        WHERE route_id=? AND {record.OUTSTANDING} AND error_code IS NOT ?""",
        (stored["event_id"], tags.timestamp(), source.route_id, STOP))
    if changed.rowcount != 1:
        raise ValueError("thread_reply_conflict")
    record.settle_wake(conn, source.identity, saved["event_id"], assignment["stream_id"],
                       assignment["generation"], stay_active_reason=reason)
    from thread_status_reminders import explicit_final

    explicit_final(conn, ledger, effective, assignment["stream_id"], assignment["generation"],
                   ("operator_message", source.stream, source.key), stored["event_id"])
    return dict(result, state="answered", **publish.receipt(stored))
