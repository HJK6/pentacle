"""Daemon-built chat publications by the verified lead of a thread."""

import logging
import re

from store_routing import _record_publication_conn, _routing_iso_now
import thread_leads
import thread_promises as promises
import thread_registry
import thread_tags as tags

log = logging.getLogger(__name__)


def writer(auth):
    stream, generation = auth.get("stream_id"), auth.get("session_generation")
    if (auth.get("token_verified") is not True or auth.get("scoped_principal")
            or auth.get("dot_principal") or not stream or not generation):
        raise ValueError("thread_lead_unverified")
    return {"stream_id": stream, "generation": generation}


def data_fields(args):
    # The transport strips client-supplied internal fields before adding auth.
    return {name: value for name, value in args.items() if name not in {"type", "request_id", "_auth_context"}}


def record(conn, *, stream, thread, writer, key, message, dispatch_id=None, message_id=None,
           state=None, classified_set=None, status=False, destination=None, stay_active_reason=None,
           promise_flags=None, store=None):
    """Store on the caller's transaction after it has checked authority."""
    kind = "status" if status or state == "acknowledged" else "prose"
    payload = {"composite_stream_id": stream, "publish_kind": kind, "message": message,
               "thread_id": thread["thread_id"], "published_by": writer}
    raw = {
        "assistant_composite": True, "publish_kind": kind, "dispatch_id": dispatch_id or "",
        "reply_to_message_id": message_id, "reply_to_question_id": None,
        "actor_stream_id": writer["stream_id"], "published_by": writer,
        "thread": {"id": thread["thread_id"], "title": thread["title"]},
        "attachment_ids": [], "evidence_refs": [],
    }
    if state is not None:
        raw["response_state"] = state
        payload.update(dispatch_id=dispatch_id, reply_to_message_id=message_id, reply_to_question_id=None,
                       response_state=state, attachment_ids=[], evidence_refs=[])
    if classified_set is not None:
        payload["classified_set"] = classified_set
    if stay_active_reason is not None:
        payload["stay_active_reason"] = stay_active_reason
    event = {
        "stream_id": stream, "provider": "composite", "kind": "ASSIST_TEXT", "text": message,
        "message_id": "publication:" + key, "reply_to_message_id": message_id, "reply_to_question_id": None,
        "publish_kind": kind, "attachments": [], "timestamp": _routing_iso_now(), "raw": raw,
    }
    action = None
    if promise_flags:
        owner = destination.composite if destination else stream
        payload, event, action = promises.prepare(
            conn, owner, key, payload, event, promise_flags, writer["stream_id"], writer["generation"], store=store)
    stored = _record_publication_conn(
        conn, stream_id=stream, publication_key=key, dispatch_id=dispatch_id or "",
        reply_to_message_id=message_id, reply_to_question_id=None, publish_kind=kind,
        attachment_ids=[], evidence_refs=[], canonical_payload=payload, event=event, destination=destination)
    if action:
        promises.commit(conn, stored, action, promise_flags, writer["stream_id"], writer["generation"], owner=owner)
    return stored


def post(conn, stream, args, auth, *, ledger=None):
    thread_registry.require_enabled(conn)
    fields = data_fields(args)
    flags = promises.fields(fields)
    direct_action = promises.requested(flags)
    if tags.setting(conn, tags.LEAD_PUBLISH_MODE) not in {"post", "reply"}:
        raise ValueError("thread_lead_publish_off")
    if direct_action and promises.enabled() and (fields.get("status") or promises.RETIRED_FIELDS.intersection(flags)):
        raise ValueError("thread_promise_direct_required")
    identity, key, message = (fields.get(name) for name in ("thread_id", "key", "message"))
    status = fields.get("status", False)
    if not isinstance(identity, str):
        raise ValueError("thread_post_invalid:thread_id")
    if not isinstance(key, str) or not re.fullmatch(r"\S{1,120}", key):
        raise ValueError("thread_post_invalid:key")
    if not isinstance(message, str) or not message:
        raise ValueError("thread_post_invalid:message")
    if not isinstance(status, bool):
        raise ValueError("thread_post_invalid:status")
    for field in fields:
        if field not in {"thread_id", "key", "message", "status"} | promises.REQUEST_FIELDS:
            raise ValueError("thread_post_invalid:" + field)

    thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    if thread is None:
        raise ValueError("thread_unregistered")
    if thread["state"] != "open":
        raise ValueError("thread_not_open")
    from thread_direct import audience
    if audience(conn, identity) is not None:
        raise ValueError("thread_direct_unauthorized")
    lead = writer(auth)
    if direct_action and promises.enabled():
        if not promises.handler(conn, lead["stream_id"], lead["generation"], identity):
            raise ValueError("thread_promise_unavailable")
    elif not thread_leads.lead_may_read(conn, lead["stream_id"], lead["generation"], identity):
        raise ValueError("thread_lead_unverified")
    destination = None
    if direct_action and tags.setting(conn, tags.LEGACY_CUTOFF) == "on":
        destination = promises.destination(conn, ledger, identity, key)
        stream = destination.stream
    try:
        stored = record(conn, stream=stream, thread=thread, writer=lead, key=f"thread-post:{identity}:{key}",
                        message=message, status=status, promise_flags=flags, destination=destination,
                        store=ledger.store if ledger is not None else None)
    except ValueError as exc:
        if str(exc) == "assistant_publication_idempotency_conflict":
            raise ValueError("thread_post_conflict") from exc
        raise
    tags.publication_effects(conn, stored, ["thread:" + identity], actor=lead["stream_id"],
                             generation=lead["generation"], is_ack=False, tags_present=True)
    return stored


async def fanout(composite, stored):
    """A retry can repair interrupted delivery without moving the preview."""
    event = stored["event"]
    if not stored["duplicate"]:
        composite._advance_summary(event)
    if composite.broadcast is not None:
        await composite.broadcast({"type": "chat.event", "event": event})
    await composite.refresh_activity()
    if (not stored["duplicate"] and event["raw"].get("response_state") == "final"
            and composite.reply_push is not None):
        try:
            await composite.reply_push(stream_id=event["stream_id"], message_id=event["message_id"], text=event["text"])
        except Exception:
            log.exception("reply push failed stream=%s", event["stream_id"])


def receipt(stored):
    return {name: stored[name] for name in ("publication_key", "event_id", "duplicate", *promises.RECEIPT) if name in stored}
