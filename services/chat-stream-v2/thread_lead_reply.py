"""The lead may answer exactly one delegated input, under its original dispatch."""

import json

import store_routing as routing
import thread_lead_publish as publish
import thread_leads
import thread_registry
import thread_reply_duty as duty
import thread_tags as tags


def _inputs(args):
    fields = publish.data_fields(args)
    for name in ("message_id", "state", "message"):
        if not isinstance(fields.get(name), str) or (name == "message" and not fields[name]):
            raise ValueError("thread_reply_invalid: " + name)
    if fields["state"] not in ("acknowledged", "final"):
        raise ValueError("thread_reply_invalid: state")
    extra = fields.keys() - {"message_id", "state", "message"}
    if extra:
        raise ValueError("thread_reply_invalid: " + min(extra))
    return fields["message_id"], fields["state"], fields["message"]


def reply(conn, ledger, args, auth):
    stream = ledger.composite_stream
    thread_registry.require_enabled(conn)
    if (tags.setting(conn, tags.LEAD_PUBLISH_MODE) != "reply"
            or not ledger.store._strict_publication_state_conn(conn, stream)["enabled"]):
        raise ValueError("thread_lead_publish_off")
    message_id, state, message = _inputs(args)
    decision = conn.execute("""SELECT thread_id FROM v2_thread_lead_deliveries
        WHERE stream_id=? AND message_id=? AND duty='lead'""", (stream, message_id)).fetchone()
    if not decision:
        raise ValueError("thread_reply_not_delegated")
    thread_id = decision["thread_id"]
    writer = publish.writer(auth)
    if not thread_leads.lead_may_read(conn, writer["stream_id"], writer["generation"], thread_id):
        raise ValueError("thread_lead_unverified")
    back = duty.returned(conn, stream, message_id)
    if back:
        raise ValueError("thread_reply_returned: " + back["reason"])
    route = conn.execute("""SELECT dispatch_id FROM v2_assistant_composite_routes
        WHERE stream_id=? AND input_identity=? AND delivery_state='landed'""", (stream, message_id)).fetchone()
    if not route:
        raise ValueError("thread_reply_route_failed")
    targets = tags.live_tags(conn, ("operator_message", stream, message_id))
    if not duty.matches(targets, thread_id):
        raise ValueError("thread_reply_retagged")

    dispatch = route["dispatch_id"]
    ack = state == "acknowledged"
    key = "publish:" + dispatch + (":ack" if ack else "")
    prior = conn.execute("SELECT canonical_payload_json FROM v2_assistant_composite_publications "
                         "WHERE publication_key=?", (key,)).fetchone()
    if prior:
        classified_set = json.loads(prior[0]).get("classified_set")
    elif routing._member_answered_conn(conn, stream, message_id):
        if ack:
            raise ValueError("thread_reply_already_answered")
        classified_set = None
    else:
        classified_set = routing._classified_set_digest([tags.tag_text(t) for t in targets])
    thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, thread_id)).fetchone()
    try:
        stored = publish.record(conn, stream=stream, thread=thread, writer=writer, key=key, message=message,
                                dispatch_id=dispatch, message_id=message_id, state=state, classified_set=classified_set)
    except ValueError as exc:
        if str(exc) == "assistant_publication_idempotency_conflict":
            raise ValueError("thread_reply_conflict") from exc
        raise
    if not stored["duplicate"]:
        entry = tags.publication_entry(conn, stored, event=stored["event"])
        tags.add_tags(conn, entry, targets, origin="publish", actor=writer["stream_id"], generation=writer["generation"])
        if not ack:
            from thread_status_reminders import explicit_final

            explicit_final(conn, ledger, thread_id, writer["stream_id"], writer["generation"],
                           ("operator_message", stream, message_id), stored["event_id"])
    return stored
